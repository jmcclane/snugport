"""Notification fan-out with per-channel event filters and throttling."""

from __future__ import annotations

import logging
import os
import shutil
import smtplib
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Callable

import httpx

from .config import NotifyChannel
from .i18n import tr
from .state import State, utcnow

log = logging.getLogger("harbor.notify")

DSM_PACKAGE = "icloudharbor"  # INFO "package"
DSM_APP = "com.icloudharbor.app"  # INFO "dsmappname"

# event -> (level, ntfy priority 1-5, pushover priority)
SEVERITY = {
    "auth_required": ("error", 5, 1),
    "auth_error": ("error", 4, 0),
    "auth_expiring": ("warning", 4, 0),
    "auth_restored": ("info", 3, 0),
    "sync_failed": ("error", 4, 0),
    "sync_recovered": ("info", 3, 0),
    "sync_summary": ("info", 2, -1),
    "sync_started": ("info", 2, -1),
    "job_stale": ("warning", 4, 0),
    "delete_brake": ("warning", 4, 0),
    "ui_lockout": ("warning", 4, 0),
    "test": ("info", 3, 0),
}


@dataclass
class Delivery:
    channel: str
    ok: bool
    error: str = ""


class Notifier:
    def __init__(
        self,
        channels: list[NotifyChannel],
        state: State,
        http: httpx.Client | None = None,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.channels = channels
        self.state = state
        self.http = http or httpx.Client(timeout=15)
        self.clock = clock
        self.accounts: dict = {}  # name -> AccountCfg; decides what each account reports

    def send(
        self,
        event: str,
        title: str,
        body: str,
        key: str | None = None,
        min_interval: timedelta | None = None,
        account: str | None = None,
    ) -> list[Delivery]:
        """Send to every channel subscribed to ``event``.

        With ``key`` and ``min_interval`` the same alert is not repeated more
        often than the interval (used for reminders).
        """
        now = self.clock()
        if account in self.accounts and not self.accounts[account].wants(event):
            return []
        if key and min_interval:
            last = self.state.notif_last(key)
            if last and now - last < min_interval:
                return []
        level = SEVERITY.get(event, ("info", 3, 0))[0]
        self.state.event(level, "notify", f"{title} - {body}")
        results = []
        for ch in self.channels:
            if not ch.wants(event):
                continue
            label = ch.name or ch.type
            try:
                self._deliver(ch, event, title, body)
                results.append(Delivery(label, True))
            except Exception as exc:  # one broken channel must not block the others
                log.warning("notification via %s failed: %s", label, exc)
                self.state.event("error", "notify", tr("Kanal '{label}' fehlgeschlagen: {error}", label=label, error=exc))
                results.append(Delivery(label, False, str(exc)))
        if key:
            self.state.notif_mark(key, now)
        return results

    def clear(self, key_prefix: str) -> None:
        self.state.notif_clear(key_prefix)

    # --- channel implementations -------------------------------------------
    def _deliver(self, ch: NotifyChannel, event: str, title: str, body: str) -> None:
        level, prio, po_prio = SEVERITY.get(event, ("info", 3, 0))
        match ch.type:
            case "log":
                log.info("[%s] %s: %s", event, title, body)
            case "ntfy":
                payload = {
                    "topic": ch.opt("topic"),
                    "title": title,
                    "message": body,
                    "priority": prio,
                    "tags": [{"error": "rotating_light", "warning": "warning"}.get(level, "white_check_mark")],
                }
                if ch.opt("click"):
                    payload["click"] = ch.opt("click")
                headers = {"Authorization": f"Bearer {ch.opt('token')}"} if ch.opt("token") else {}
                self._post(ch.opt("server", "https://ntfy.sh"), json=payload, headers=headers)
            case "telegram":
                self._post(
                    f"https://api.telegram.org/bot{ch.opt('bot_token')}/sendMessage",
                    json={"chat_id": ch.opt("chat_id"), "text": f"{title}\n\n{body}"},
                )
            case "pushover":
                self._post(
                    "https://api.pushover.net/1/messages.json",
                    data={
                        "token": ch.opt("app_token"),
                        "user": ch.opt("user_key"),
                        "title": title,
                        "message": body,
                        "priority": po_prio,
                    },
                )
            case "discord":
                self._post(ch.opt("webhook_url"), json={"content": f"**{title}**\n{body}"})
            case "webhook":
                self._post(
                    ch.opt("url"),
                    json={"event": event, "level": level, "title": title, "message": body,
                          "time": self.clock().isoformat(timespec="seconds")},
                    headers=ch.opt("headers") or {},
                )
            case "email":
                msg = EmailMessage()
                msg["Subject"] = f"[iCloud Harbor] {title}"
                msg["From"] = ch.opt("from") or ch.opt("username")
                msg["To"] = ch.opt("to")
                msg.set_content(body)
                port = int(ch.opt("port", 587))
                cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
                with cls(ch.opt("host"), port, timeout=20) as smtp:
                    if port != 465 and ch.opt("starttls", True):
                        smtp.starttls()
                    if ch.opt("username"):
                        smtp.login(ch.opt("username"), ch.opt("password", ""))
                    smtp.send_message(msg)
            case "synology":
                # DSM 7 takes string keys that it looks up in the package's
                # ui/texts/<lang>/strings; title and body fill {0} and {1}.
                tool = shutil.which("synodsmnotify", path=f"/usr/syno/bin:{os.environ.get('PATH', '')}")
                if not tool:
                    raise RuntimeError("synodsmnotify not found (only available in the DSM package)")
                done = subprocess.run(
                    [tool, "-c", DSM_APP, ch.opt("recipients", "@administrators"),
                     f"{DSM_PACKAGE}:app:app_name", f"{DSM_PACKAGE}:notify:message", title, body],
                    capture_output=True, text=True, timeout=20)
                if done.returncode != 0:
                    raise RuntimeError(f"synodsmnotify failed: {done.stderr.strip() or done.returncode}")

    def _post(self, url: str | None, **kwargs) -> None:
        if not url:
            raise ValueError("channel is missing its URL / token options")
        self.http.post(url, **kwargs).raise_for_status()
