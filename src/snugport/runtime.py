"""Holds the running Service and swaps it when the configuration changes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import shutil
import threading
from pathlib import Path

from .config import Config, load_config, parse_config
from .i18n import tr
from .service import TICK_SECONDS, Service

log = logging.getLogger("snugport.runtime")


class Busy(Exception):
    pass


# --- dashboard password (stored as a salted scrypt hash) ----------------------
def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, salt, digest = stored.strip().split("$")
        if kind != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
        return hmac.compare_digest(got, bytes.fromhex(digest))
    except ValueError:
        return False


class Runtime:
    def __init__(self, config_path: str | Path):
        self.config_path = Path(config_path)
        self.lock = threading.Lock()
        self.config_error: str | None = None
        try:
            cfg = load_config(self.config_path, create=True)
        except Exception as exc:
            # A NAS service must come up even with a broken file, so that the
            # problem is visible and fixable in the dashboard.
            log.error("configuration %s is invalid, starting without jobs: %s", self.config_path, exc)
            self.config_error = f"{type(exc).__name__}: {exc}"
            cfg = Config(data_dir=os.environ.get("SNUGPORT_DATA_DIR") or self.config_path.parent)
        self.service = Service(cfg)

    # --- dashboard password -------------------------------------------------
    @property
    def password_file(self) -> Path:
        return self.service.cfg.data_dir / "ui_password"

    def set_ui_password(self, password: str) -> None:
        self.password_file.parent.mkdir(parents=True, exist_ok=True)
        self.password_file.write_text(hash_password(password) + "\n")
        self.password_file.chmod(0o600)
        # A new password ends every session and lifts a lock from wrong attempts.
        self.service.state.clear_sessions()
        self.service.state.set_setting("ui_login_fails", "0")
        self.service.state.set_setting("ui_login_locked_until", "")

    def ui_password_fixed(self) -> bool:
        """Set from outside (environment): the dashboard cannot change it."""
        return bool(self.service.cfg.ui.resolve_password())

    def ui_password_set(self) -> bool:
        return bool(self.service.cfg.ui.resolve_password()) or self.password_file.is_file()

    def check_ui_login(self, username: str, password: str) -> bool:
        ui = self.service.cfg.ui
        if not hmac.compare_digest(username.encode(), ui.username.encode()):
            return False
        env = ui.resolve_password()
        if env:
            return hmac.compare_digest(password.encode(), env.encode())
        return verify_password(password, self.password_file.read_text())

    # --- configuration ------------------------------------------------------
    def config_text(self) -> str:
        return self.config_path.read_text()

    def apply_config(self, text: str) -> None:
        """Validate, save (keeping a .bak) and switch to the new configuration."""
        cfg = parse_config(text, self.config_path.parent)  # raises on invalid input, nothing is changed then
        with self.lock:
            old = self.service
            if old.busy:
                raise Busy(tr("Es läuft gerade ein Sync-Job. Bitte nach dessen Ende erneut speichern."))
            if self.config_path.exists():
                shutil.copy2(self.config_path, self.config_path.with_name(self.config_path.name + ".bak"))
            tmp = self.config_path.with_name(self.config_path.name + ".tmp")
            tmp.write_text(text)
            tmp.chmod(0o600)
            os.replace(tmp, self.config_path)
            # Unchanged accounts keep their live session and typed-in password.
            same = {a.name for a in cfg.accounts
                    if a.name in old.auth and old.auth[a.name].account == a}
            # The old database handle is left to the garbage collector: requests
            # that are still being answered may hold the old service.
            new = Service(cfg, providers={n: old.providers[n] for n in same})
            for n in same:
                new.auth[n]._password = old.auth[n]._password
            self.service = new
            self.config_error = None
        log.info("configuration reloaded: %d account(s), %d job(s)", len(cfg.accounts), len(cfg.jobs))

    # --- scheduler ----------------------------------------------------------
    def _tick(self) -> None:
        with self.lock:
            self.service.tick(wait=False)

    async def loop(self) -> None:
        log.info("scheduler started")
        while True:
            try:
                await asyncio.to_thread(self._tick)
            except Exception:
                log.exception("scheduler tick crashed")
            await asyncio.sleep(TICK_SECONDS)
