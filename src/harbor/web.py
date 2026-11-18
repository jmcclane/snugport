"""Dashboard + JSON API."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import yaml
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ValidationError

from .config import form_to_text, parse_config, text_to_form
from .i18n import tr
from .providers.base import AccountBusy, LoginFailed, ProviderError
from .providers.fake import FakeProvider
from .runtime import Busy, Runtime
from .service import JobBusy
from .state import iso, parse

HERE = Path(__file__).parent
log = logging.getLogger("harbor.web")


COOKIE = "harbor_session"
SESSION = timedelta(hours=12)       # and no longer than the browser stays open
REMEMBERED = timedelta(days=30)     # "stay signed in": counted from the last use
FAILS_BEFORE_LOCK = 5
LOCK_FIRST, LOCK_MAX = timedelta(minutes=1), timedelta(minutes=15)
MIN_PASSWORD = 8


class LoginBody(BaseModel):
    password: str | None = None


class UiLoginBody(BaseModel):
    username: str = ""
    password: str = ""
    remember: bool = False


class PasswordBody(BaseModel):
    old: str = ""
    new: str = ""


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
        raise HTTPException(400, tr("YAML-Fehler: {error}", error=exc))
    except ValidationError as exc:
        lines = [f"{'.'.join(str(p) for p in e['loc']) or 'config'}: {e['msg']}" for e in exc.errors()]
        raise HTTPException(400, tr("Ungültige Konfiguration:") + "\n" + "\n".join(lines))
    except ValueError as exc:
        raise HTTPException(400, tr("Ungültige Konfiguration:") + f" {exc}")


def create_app(rt: Runtime, run_scheduler: bool = True) -> FastAPI:
    def now():
        return rt.service.clock()

    def key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def set_cookie(response: Response, token: str, remember: bool) -> None:
        response.set_cookie(COOKIE, token, max_age=int(REMEMBERED.total_seconds()) if remember else None,
                            httponly=True, samesite="strict", secure=rt.service.cfg.ui.https_only, path="/")

    def start_session(response: Response, remember: bool) -> None:
        token = secrets.token_urlsafe(32)
        rt.service.state.add_session(key(token), now() + (REMEMBERED if remember else SESSION), remember)
        set_cookie(response, token, remember)

    def signed_in(request: Request, response: Response | None = None) -> bool:
        if not rt.ui_password_set():
            return True
        token = request.cookies.get(COOKIE)
        row = rt.service.state.session(key(token)) if token else None
        if not row or parse(row["expires"]) <= now():
            return False
        if row["remember"] and response is not None and now() + REMEMBERED - parse(row["expires"]) > timedelta(hours=1):
            rt.service.state.extend_session(row["token"], now() + REMEMBERED)  # 30 days from the last use
            set_cookie(response, token, True)
        return True

    def guard(request: Request, response: Response) -> None:
        if not signed_in(request, response):
            raise HTTPException(401, tr("Anmeldung erforderlich"))

    def locked_for() -> int:
        """Seconds until the next sign-in attempt is allowed (0 = now)."""
        until = parse(rt.service.state.setting("ui_login_locked_until") or None)
        return math.ceil((until - now()).total_seconds()) if until and until > now() else 0

    def wrong_login() -> None:
        state = rt.service.state
        fails = int(state.setting("ui_login_fails", "0")) + 1
        state.set_setting("ui_login_fails", str(fails))
        if fails < FAILS_BEFORE_LOCK:
            return
        lock = min(LOCK_MAX, LOCK_FIRST * 2 ** (fails - FAILS_BEFORE_LOCK))
        state.set_setting("ui_login_locked_until", iso(now() + lock))
        minutes = int(lock.total_seconds() // 60)
        log.warning("dashboard sign-in locked for %d min after %d wrong attempts", minutes, fails)
        rt.service.notifier.send("ui_lockout", tr("Dashboard: Anmeldung gesperrt"),
                                 tr("{fails} falsche Anmeldeversuche in Folge. Die Anmeldung ist für {minutes} min gesperrt.",
                                    fails=fails, minutes=minutes),
                                 key="ui_lockout", min_interval=timedelta(minutes=30))

    def csrf(x_requested_with: str | None = Header(None)) -> None:
        # A custom header forces a CORS preflight, so other sites cannot
        # trigger actions through the browser's session.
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
            raise HTTPException(404, tr("Konto '{name}' nicht gefunden", name=name))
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
        return JSONResponse({"detail": tr("iCloud-Fehler: {error}", error=exc)}, status_code=502)

    @app.get("/healthz")
    def healthz():
        return {"status": "up"}

    def page(name: str) -> str:
        # The pages are written in German; for English they get the table their texts are looked up in.
        html = (HERE / name).read_text(encoding="utf-8")
        if rt.service.cfg.language == "en":
            table = (HERE / "ui_en.json").read_text(encoding="utf-8").replace("</", "<\\/")
            html = html.replace('<html lang="de">', '<html lang="en">', 1).replace("EN = /*EN*/{};", f"EN = {table};", 1)
        return html

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, response: Response):
        if not signed_in(request, response):
            return RedirectResponse("/login", 303)
        return page("dashboard.html")

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if signed_in(request):
            return RedirectResponse("/", 303)
        return page("login.html")

    @app.post("/api/login", dependencies=[Depends(csrf)])
    def ui_login(body: UiLoginBody, request: Request, response: Response):
        if not rt.ui_password_set():
            return {"ok": True}
        ui = rt.service.cfg.ui
        if ui.https_only and "https" not in (request.url.scheme, request.headers.get("x-forwarded-proto")):
            raise HTTPException(400, tr("Die Anmeldung ist nur über HTTPS möglich (Einstellung „nur über HTTPS“)."))
        wait = locked_for()
        if wait:
            raise HTTPException(429, tr("Zu viele Fehlversuche. Nächster Versuch in {minutes} min.", minutes=(wait + 59) // 60))
        if not rt.check_ui_login(body.username, body.password):
            wrong_login()
            wait = locked_for()
            raise HTTPException(401, tr("Benutzername oder Passwort falsch.") + (
                " " + tr("Die Anmeldung ist jetzt für {minutes} min gesperrt.", minutes=(wait + 59) // 60) if wait else ""))
        rt.service.state.set_setting("ui_login_fails", "0")
        start_session(response, body.remember)
        return {"ok": True}

    @app.post("/api/logout", dependencies=[Depends(csrf)])
    def ui_logout(request: Request, response: Response):
        token = request.cookies.get(COOKIE)
        if token:
            rt.service.state.delete_session(key(token))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.post("/api/password", dependencies=write)
    def ui_password(body: PasswordBody, response: Response):
        if rt.ui_password_fixed():
            raise HTTPException(400, tr("Das Passwort ist über die Umgebungsvariable {name} festgelegt und lässt sich "
                                        "hier nicht ändern.", name=rt.service.cfg.ui.password_env))
        if len(body.new) < MIN_PASSWORD:
            raise HTTPException(400, tr("Das neue Passwort braucht mindestens {count} Zeichen.", count=MIN_PASSWORD))
        if rt.ui_password_set():
            wait = locked_for()
            if wait:
                raise HTTPException(429, tr("Zu viele Fehlversuche. Nächster Versuch in {minutes} min.", minutes=(wait + 59) // 60))
            if not rt.check_ui_login(rt.service.cfg.ui.username, body.old):
                wrong_login()
                raise HTTPException(400, tr("Das bisherige Passwort stimmt nicht."))
        rt.set_ui_password(body.new)  # ends all sessions ...
        start_session(response, False)  # ... this browser gets a new one
        rt.service.state.event("info", "ui", tr("Passwort des Dashboards geändert. Alle anderen Sitzungen sind beendet."))
        return {"ok": True}

    @app.get("/api/status", dependencies=read)
    def status():
        return {**rt.service.status(), "ui_protected": rt.ui_password_set(), "ui_password_fixed": rt.ui_password_fixed(),
                "ui_user": rt.service.cfg.ui.username, "config_error": rt.config_error}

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
            raise HTTPException(400, tr("Nur für Demo-Konten verfügbar"))
        m.provider.expire()
        return {"state": m.check()}

    @app.post("/api/jobs/{name}/run", status_code=202, dependencies=write)
    def run(name: str, body: RunBody):
        svc = rt.service
        if name not in svc.jobs:
            raise HTTPException(404, tr("Job '{name}' nicht gefunden", name=name))
        if not svc.auth[svc.jobs[name].account].usable:
            raise HTTPException(409, tr("Konto ist nicht angemeldet - bitte zuerst die Anmeldung erneuern."))
        try:
            svc.start_job(name, dry_run=body.dry_run, allow_deletes=body.allow_deletes, full=body.full)
        except JobBusy as exc:
            raise HTTPException(409, str(exc))
        return {"started": True}

    @app.post("/api/jobs/{name}/cancel", dependencies=write)
    def cancel(name: str):
        if name not in rt.service.jobs:
            raise HTTPException(404, tr("Job '{name}' nicht gefunden", name=name))
        if not rt.service.cancel_job(name):
            raise HTTPException(409, tr("Job läuft nicht"))
        return {"cancelling": True}

    @app.post("/api/scheduler", dependencies=write)
    def scheduler(body: PauseBody):
        rt.service.set_paused(body.paused)
        return {"paused": rt.service.paused}

    @app.post("/api/notify/test", dependencies=write)
    def notify_test():
        res = rt.service.notifier.send("test", tr("Testnachricht"), tr("iCloud Harbor kann Benachrichtigungen senden."))
        return {"deliveries": [r.__dict__ for r in res]}

    @app.get("/api/config", dependencies=read)
    def get_config():
        text = rt.config_text()
        try:
            form, form_error = text_to_form(text), None
        except Exception as exc:  # e.g. a ${PLACEHOLDER} in a number field: advanced mode only
            form, form_error = None, f"{type(exc).__name__}: {exc}"
        return {"path": str(rt.config_path), "text": text, "form": form, "form_error": form_error,
                "example": (HERE / ("config.example.en.yaml" if rt.service.cfg.language == "en" else "config.example.yaml")).read_text(encoding="utf-8")}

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
