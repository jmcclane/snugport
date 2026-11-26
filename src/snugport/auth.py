"""Per-account session monitoring.

States
------
unknown         not checked yet
ok              trusted session, usable
expiring_soon   usable, but the expected end of the trusted session is near
needs_password  session gone and no password available to renew it
needs_2fa       signed in, Apple wants a verification code
error           iCloud could not be reached several times in a row

The manager never retries a login on its own once Apple asks for a code:
repeated attempts would spam the trusted devices and can lock the account.
"""

from __future__ import annotations

import logging
import math
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Callable

from .config import AccountCfg, AuthCfg
from .i18n import tr
from .notify import Notifier
from .providers.base import AccountBusy, AuthRequired, AuthStatus, LoginFailed, Provider, ProviderError, short_error
from .state import State, iso, parse, utcnow

log = logging.getLogger("snugport.auth")

USABLE = ("ok", "expiring_soon")
PROBE_FAILURES_BEFORE_ERROR = 3
MIN_OBSERVED_LIFETIME_DAYS = 7  # shorter "lifetimes" are password changes, tests, ...


class AuthManager:
    busy_timeout = 3.0  # seconds a dashboard action waits for a running job

    def __init__(
        self,
        account: AccountCfg,
        provider: Provider,
        state: State,
        notifier: Notifier,
        cfg: AuthCfg,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.account = account
        self.provider = provider
        self.state = state
        self.notifier = notifier
        self.cfg = cfg
        self.clock = clock
        self.lock = threading.RLock()  # also serialises all provider use for this account
        self._password: str | None = None  # dashboard-entered, memory only
        self._probe_failures = 0
        self._renewing = False  # user asked for a new session: not an alarm
        # The stored state ("ok") describes the session files on disk. This process can
        # only use iCloud after it has loaded and validated them once - e.g. after a
        # restart or a package update.
        self.loaded = False

    @contextmanager
    def _hold(self):
        """Serialise use of the account; a running sync job holds the lock."""
        if not self.lock.acquire(timeout=self.busy_timeout):
            raise AccountBusy(tr("Für dieses Konto läuft gerade ein Sync. Bitte danach erneut versuchen."))
        try:
            yield
        finally:
            self.lock.release()

    # --- helpers ------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.account.name

    @property
    def row(self) -> dict[str, Any]:
        return self.state.account(self.name)

    @property
    def current(self) -> str:
        return self.row["state"]

    @property
    def usable(self) -> bool:
        return self.current in USABLE

    def _pw(self) -> str | None:
        return self._password or self.account.resolve_password()

    def lifetime_days(self) -> int:
        """How long a session is expected to last: what was observed for this
        account last time, otherwise the configured estimate."""
        return self.row["observed_lifetime_days"] or self.cfg.session_lifetime_days

    def expected_expiry(self) -> datetime | None:
        since = parse(self.row["trusted_since"])
        return since + timedelta(days=self.lifetime_days()) if since else None

    def days_left(self) -> int | None:
        exp = self.expected_expiry()
        return None if exp is None else math.ceil((exp - self.clock()).total_seconds() / 86400)

    def _key(self, what: str) -> str:
        return f"auth:{self.name}:{what}"

    def _set(self, new: str, detail: str = "") -> str:
        """Persist the state and notify on transitions / as reminders."""
        now = self.clock()
        old = self.current
        fields: dict[str, Any] = {"state": new, "detail": detail, "last_check": iso(now)}
        if new in USABLE:
            fields["last_ok"] = iso(now)
            self._login_error(None)
        expired = old in USABLE and new in ("needs_2fa", "needs_password") and not self._renewing
        if expired and (since := parse(self.row["trusted_since"])):
            lived = (now - since).days
            if lived >= MIN_OBSERVED_LIFETIME_DAYS:
                fields["observed_lifetime_days"] = lived  # sharpens the next early warning
                detail = (detail + " " + tr("Die Sitzung hielt {lived} Tage.", lived=lived)).strip()
        if new != old:
            fields["state_since"] = iso(now)
            self.state.event("info" if new in USABLE else "error", f"account:{self.name}", f"Status {old} -> {new}. {detail}".strip())
        self.state.update_account(self.name, **fields)

        who = f"{self.name} ({self.account.apple_id})"
        remind = timedelta(hours=self.cfg.reminder_interval_hours)
        if new in ("needs_2fa", "needs_password") and not self._renewing:
            what = tr("ein neuer Bestätigungscode (2FA)") if new == "needs_2fa" else tr("eine neue Anmeldung mit Passwort")
            self.notifier.send(
                "auth_required",
                tr("iCloud-Anmeldung nötig: {name}", name=self.name),
                (tr("Für {who} ist {what} erforderlich. Alle Sync-Jobs dieses Kontos pausieren, "
                    "bis die Anmeldung im Dashboard erneuert wurde.", who=who, what=what) + " " + detail).strip(),
                key=self._key("required"),
                min_interval=None if new != old else remind,
                account=self.name,
            )
        elif new == "error":
            self.notifier.send(
                "auth_error",
                tr("iCloud nicht erreichbar: {name}", name=self.name),
                tr("Die Sitzung von {who} konnte mehrfach nicht geprüft werden: {detail}", who=who, detail=detail),
                key=self._key("error"),
                min_interval=None if new != old else remind,
                account=self.name,
            )
        elif new == "expiring_soon":
            exp = self.expected_expiry()
            self.notifier.send(
                "auth_expiring",
                tr("iCloud-Sitzung läuft bald ab: {name}", name=self.name),
                tr("Die Sitzung von {who} läuft voraussichtlich in {days} Tagen ab ({date}). Jetzt im Dashboard "
                   "erneuern, um eine Sync-Pause zu vermeiden.", who=who, days=self.days_left(), date=exp.strftime(tr("%d.%m.%Y"))),
                key=self._key("expiring"),
                min_interval=remind,
                account=self.name,
            )
        alarmed = self.state.notif_last(self._key("required")) or self.state.notif_last(self._key("error"))
        if new in USABLE and old in ("needs_2fa", "needs_password", "error") and alarmed:
            self.notifier.send(
                "auth_restored",
                tr("iCloud-Anmeldung wieder in Ordnung: {name}", name=self.name),
                tr("{who} ist wieder angemeldet. Die Sync-Jobs laufen weiter.", who=who),
                account=self.name,
            )
            self.notifier.clear(self._key("required"))
            self.notifier.clear(self._key("error"))
        if new == "ok":
            self.notifier.clear(self._key("expiring"))
        return new

    def _login_error(self, exc: Exception | None) -> None:
        """Keep the reason a sign-in failed until one works: the dashboard shows the
        answer to a click only for seconds, and an expired session may be found hours later."""
        key = f"login_error:{self.name}"
        if exc is None:
            if self.state.setting(key):
                self.state.set_setting(key, "")
            return
        text = short_error(str(exc))
        self.state.set_setting(key, f"{iso(self.clock())}|{text}")
        self.state.event("error", f"account:{self.name}", tr("Anmeldung fehlgeschlagen: {text}", text=text))

    def _usable_state(self) -> str:
        if not self.row["trusted_since"]:
            # Session existed before Snugport tracked it; start the clock now.
            self.state.update_account(self.name, trusted_since=iso(self.clock()))
        left = self.days_left()
        if left is not None and left <= self.cfg.warn_days_before_expiry:
            return self._set("expiring_soon", tr("Voraussichtlich noch {left} Tage gültig.", left=left))
        return self._set("ok")

    def _from_status(self, st: AuthStatus, fresh_2fa: bool = False) -> str:
        if st.ok:
            if fresh_2fa:
                self.state.update_account(self.name, trusted_since=iso(self.clock()))
            return self._usable_state()
        # st.detail says why a stored session was not accepted - shown in the dashboard and the log
        if st.requires_2fa or (st.authenticated and not st.trusted):
            return self._set("needs_2fa", (tr("Apple verlangt einen Bestätigungscode.") + " " + st.detail).strip())
        return self._set("needs_password", (tr("Keine gültige Sitzung.") + " " + st.detail).strip())

    # --- operations ---------------------------------------------------------
    def check(self) -> str:
        """Probe the session; try one silent renewal if a password is available."""
        with self._hold():
            before = self.current
            try:
                st = self.provider.probe()
            except AuthRequired as exc:
                st = AuthStatus(detail=str(exc))
            except ProviderError as exc:
                self._probe_failures += 1
                log.warning("probe failed for %s (%d): %s", self.name, self._probe_failures, exc)
                if self._probe_failures >= PROBE_FAILURES_BEFORE_ERROR:
                    return self._set("error", str(exc))
                self.state.update_account(self.name, last_check=iso(self.clock()))
                return before
            self._probe_failures = 0
            self.loaded = True
            if st.ok:
                return self._from_status(st)
            # The short-lived session token can expire while the device trust
            # is still valid; then a password login succeeds without 2FA.
            # Only try that once, coming from a healthy state.
            if before in (*USABLE, "unknown", "error") and not st.requires_2fa and self._pw():
                try:
                    st = self.provider.login(self._pw())
                except LoginFailed as exc:
                    return self._set("needs_password", tr("Anmeldung abgelehnt: {error}", error=exc))
                except ProviderError as exc:
                    return self._set("error", str(exc))
            elif before == "needs_2fa" and not st.requires_2fa and not st.authenticated:
                # Still waiting for the code; keep the state (and remind).
                return self._set("needs_2fa", self.row["detail"])
            return self._from_status(st)

    def login(self, password: str | None = None) -> str:
        """Interactive sign-in from dashboard/CLI. Triggers the 2FA prompt.

        On a healthy account this is a deliberate renewal: the old session is
        dropped so that Apple asks for a code and a new trust period starts.
        """
        with self._hold():
            if password:
                self._password = password
            pw = self._pw()
            if not pw:
                raise LoginFailed(tr("Kein Passwort hinterlegt - bitte eingeben."))
            self._renewing = self.usable
            try:
                try:
                    st = self.provider.login(pw, fresh=self._renewing)
                except ProviderError as exc:
                    self._login_error(exc)
                    raise
                self._login_error(None)  # the password step worked, even if a code is still wanted
                self._probe_failures = 0
                self.loaded = True
                return self._from_status(st)
            except LoginFailed:
                self._password = None
                raise
            finally:
                self._renewing = False

    def submit_2fa(self, code: str) -> str:
        with self._hold():
            code = "".join(ch for ch in code if ch.isdigit())
            if len(code) != 6:
                raise LoginFailed(tr("Der Code muss 6 Ziffern haben."))
            try:
                st = self.provider.submit_2fa(code)
            except ProviderError as exc:
                self._login_error(exc)
                raise
            self._login_error(None)
            return self._from_status(st, fresh_2fa=True)

    def snapshot(self) -> dict[str, Any]:
        row = self.row
        failed_at, _, failed = self.state.setting(f"login_error:{self.name}").partition("|")
        return {
            "name": self.name,
            "apple_id": self.account.apple_id,
            "provider": self.account.provider,
            "state": row["state"],
            "detail": row["detail"],
            "state_since": row["state_since"],
            "last_check": row["last_check"],
            "last_ok": row["last_ok"],
            "trusted_since": row["trusted_since"],
            "expected_expiry": iso(self.expected_expiry()),
            "days_left": self.days_left(),
            "lifetime_days": self.lifetime_days(),
            "lifetime_observed": bool(row["observed_lifetime_days"]),
            "has_password": bool(self._pw()),
            "login_error": failed,
            "login_error_at": failed_at or None,
        }
