"""Dashboard + JSON API."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ValidationError

from .config import form_to_text, parse_config, text_to_form
from .providers.base import AccountBusy, LoginFailed, ProviderError
from .providers.fake import FakeProvider
from .runtime import Busy, Runtime
from .service import JobBusy

HERE = Path(__file__).parent
log = logging.getLogger("harbor.web")


class LoginBody(BaseModel):
    password: str | None = None


class CodeBody(BaseModel):
    code: str


class RunBody(BaseModel):
    dry_run: bool = False
    allow_deletes: bool = False
    full: bool = False  # photo job set to its newest assets: go through the whole library this once


class PauseBody(BaseModel):
    paused: bool


class ConfigBody(BaseModel):
    text: str | None = None  # YAML (advanced mode) ...
    form: dict | None = None  # ... or the settings from the form


def _config_errors(fn):
    """Run a config conversion; turn every kind of invalid input into a 400 with a readable message."""
    try:
        return fn()
    except yaml.YAMLError as exc:
        raise HTTPException(400, f"YAML-Fehler: {exc}")
    except ValidationError as exc:
        lines = [f"{'.'.join(str(p) for p in e['loc']) or 'config'}: {e['msg']}" for e in exc.errors()]
        raise HTTPException(400, "Ungültige Konfiguration:\n" + "\n".join(lines))
    except ValueError as exc:
        raise HTTPException(400, f"Ungültige Konfiguration: {exc}")


def create_app(rt: Runtime, run_scheduler: bool = True) -> FastAPI:
    basic = HTTPBasic(auto_error=False)
    good_login: set[str] = set()  # digests of verified credentials (scrypt is slow by design)

    def guard(creds: HTTPBasicCredentials | None = Depends(basic)) -> None:
        if not rt.ui_password_set():
            return
        if creds:
            digest = hashlib.sha256(f"{creds.username}\0{creds.password}".encode()).hexdigest()
            if digest in good_login:
                return
            if rt.check_ui_login(creds.username, creds.password):
                good_login.clear()
                good_login.add(digest)
                return
            time.sleep(1)  # slow down password guessing
        raise HTTPException(401, "Anmeldung erforderlich", {"WWW-Authenticate": 'Basic realm="iCloud Harbor"'})

    def csrf(x_requested_with: str | None = Header(None)) -> None:
        # A custom header forces a CORS preflight, so other sites cannot
        # trigger actions through the browser's cached credentials.
        if x_requested_with != "harbor":
            raise HTTPException(403, "missing X-Requested-With header")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(rt.loop()) if run_scheduler else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="iCloud Harbor", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    read = [Depends(guard)]
    write = [Depends(guard), Depends(csrf)]

    def mgr(name: str):
        if name not in rt.service.auth:
            raise HTTPException(404, f"Konto '{name}' nicht gefunden")
        return rt.service.auth[name]

    @app.exception_handler(LoginFailed)
    async def _login_failed(request: Request, exc: LoginFailed):
        log.warning("%s %s: sign-in rejected: %s", request.method, request.url.path, exc)
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(AccountBusy)
    async def _busy(_: Request, exc: AccountBusy):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ProviderError)
    async def _provider_error(request: Request, exc: ProviderError):
        log.warning("%s %s: iCloud error: %s", request.method, request.url.path, exc)
        return JSONResponse({"detail": f"iCloud-Fehler: {exc}"}, status_code=502)

    @app.get("/healthz")
    def healthz():
        return {"status": "up"}

    @app.get("/", response_class=HTMLResponse, dependencies=read)
    def index():
        return (HERE / "dashboard.html").read_text(encoding="utf-8")

    @app.get("/api/status", dependencies=read)
    def status():
        return {**rt.service.status(), "ui_protected": rt.ui_password_set(), "config_error": rt.config_error}

    @app.get("/api/history", dependencies=read)
    def history(days: int = 30):
        return rt.service.history(max(1, min(days, 366)))

    @app.post("/api/history/clear", dependencies=write)
    def history_clear():
        rt.service.clear_history()
        return {"ok": True}

    @app.post("/api/events/clear", dependencies=write)
    def events_clear():
        rt.service.state.clear_events()
        return {"ok": True}

    @app.post("/api/accounts/{name}/check", dependencies=write)
    def check(name: str):
        return {"state": mgr(name).check()}

    @app.post("/api/accounts/{name}/login", dependencies=write)
    def login(name: str, body: LoginBody):
        return {"state": mgr(name).login(body.password)}

    @app.post("/api/accounts/{name}/2fa", dependencies=write)
    def two_factor(name: str, body: CodeBody):
        return {"state": mgr(name).submit_2fa(body.code)}

    @app.post("/api/accounts/{name}/simulate-expiry", dependencies=write)
    def simulate_expiry(name: str):
        m = mgr(name)
        if not isinstance(m.provider, FakeProvider):
            raise HTTPException(400, "Nur für Demo-Konten verfügbar")
        m.provider.expire()
        return {"state": m.check()}

    @app.post("/api/jobs/{name}/run", status_code=202, dependencies=write)
    def run(name: str, body: RunBody):
        svc = rt.service
        if name not in svc.jobs:
            raise HTTPException(404, f"Job '{name}' nicht gefunden")
        if not svc.auth[svc.jobs[name].account].usable:
            raise HTTPException(409, "Konto ist nicht angemeldet - bitte zuerst die Anmeldung erneuern.")
        try:
            svc.start_job(name, dry_run=body.dry_run, allow_deletes=body.allow_deletes, full=body.full)
        except JobBusy as exc:
            raise HTTPException(409, str(exc))
        return {"started": True}

    @app.post("/api/jobs/{name}/cancel", dependencies=write)
    def cancel(name: str):
        if name not in rt.service.jobs:
            raise HTTPException(404, f"Job '{name}' nicht gefunden")
        if not rt.service.cancel_job(name):
            raise HTTPException(409, "Job läuft nicht")
        return {"cancelling": True}

    @app.post("/api/scheduler", dependencies=write)
    def scheduler(body: PauseBody):
        rt.service.set_paused(body.paused)
        return {"paused": rt.service.paused}

    @app.post("/api/notify/test", dependencies=write)
    def notify_test():
        res = rt.service.notifier.send("test", "Testnachricht", "iCloud Harbor kann Benachrichtigungen senden.")
        return {"deliveries": [r.__dict__ for r in res]}

    @app.get("/api/config", dependencies=read)
    def get_config():
        text = rt.config_text()
        try:
            form, form_error = text_to_form(text), None
        except Exception as exc:  # e.g. a ${PLACEHOLDER} in a number field: advanced mode only
            form, form_error = None, f"{type(exc).__name__}: {exc}"
        return {"path": str(rt.config_path), "text": text, "form": form, "form_error": form_error,
                "example": (HERE / "config.example.yaml").read_text(encoding="utf-8")}

    @app.post("/api/config/to-text", dependencies=write)
    def config_to_text(body: ConfigBody):
        """Form -> YAML, without saving (switching to the advanced view)."""
        text = _config_errors(lambda: form_to_text(body.form or {}))
        _config_errors(lambda: parse_config(text, rt.config_path.parent))
        return {"text": text}

    @app.post("/api/config/to-form", dependencies=write)
    def config_to_form(body: ConfigBody):
        """YAML -> form, without saving (switching back from the advanced view)."""
        return {"form": _config_errors(lambda: text_to_form(body.text or ""))}

    @app.post("/api/config", dependencies=write)
    def put_config(body: ConfigBody):
        text = body.text if body.form is None else _config_errors(lambda: form_to_text(body.form))
        try:
            _config_errors(lambda: rt.apply_config(text or ""))
        except Busy as exc:
            raise HTTPException(409, str(exc))
        return {"saved": True}

    return app
