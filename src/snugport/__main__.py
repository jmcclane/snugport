"""Command line: snugport serve | check | run | login | notify-test | set-ui-password | selftest."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys

from .i18n import tr
from .providers.base import ProviderError
from .runtime import Runtime


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="snugport", description="iCloud Photos + Drive sync for NAS")
    p.add_argument("-c", "--config", default=os.environ.get("SNUGPORT_CONFIG", "/config/config.yaml"))
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run scheduler and dashboard")
    sub.add_parser("check", help="check all account sessions and print the status")
    r = sub.add_parser("run", help="run one job now")
    r.add_argument("job")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--allow-deletes", action="store_true")
    lg = sub.add_parser("login", help="sign in to an account interactively (password + 2FA code)")
    lg.add_argument("account")
    sub.add_parser("notify-test", help="send a test notification to every channel")
    sub.add_parser("set-ui-password", help="set the dashboard password (read from stdin)")
    sub.add_parser("selftest", help="verify that the runtime and all dependencies work on this machine")
    args = p.parse_args(argv)

    if args.cmd == "selftest":
        from .selftest import run

        return run()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    # httpx logs full request URLs at INFO; a Telegram URL contains the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    rt = Runtime(args.config)
    svc, cfg = rt.service, rt.service.cfg

    if args.cmd == "serve":
        import uvicorn

        from .web import create_app

        if not rt.ui_password_set():
            logging.getLogger("snugport").warning("The dashboard has no password. Run 'snugport set-ui-password'.")
        ready = cfg.data_dir / "snugport.ready"  # tells the service script that the port is really open
        ready.unlink(missing_ok=True)

        class Server(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets)
                if self.started:
                    ready.write_text(str(os.getpid()))

        try:
            Server(uvicorn.Config(create_app(rt), host=cfg.ui.host, port=cfg.ui.port, log_level="warning")).run()
        finally:
            ready.unlink(missing_ok=True)
        return 0
    try:
        if args.cmd == "set-ui-password":
            typed = sys.stdin.isatty()
            pw = getpass.getpass(tr("Neues Passwort: ")) if typed else sys.stdin.readline().rstrip("\n")
            if len(pw) < 8:
                print(tr("Fehler: Das Passwort braucht mindestens 8 Zeichen."), file=sys.stderr)
                return 1
            if typed and getpass.getpass(tr("Neues Passwort wiederholen: ")) != pw:
                print(tr("Fehler: Die beiden Eingaben stimmen nicht überein. Das Passwort wurde nicht geändert."), file=sys.stderr)
                return 1
            rt.set_ui_password(pw)
            return 0
        if args.cmd == "check":
            for m in svc.auth.values():
                m.check()
                print(json.dumps(m.snapshot(), indent=2, ensure_ascii=False))
            return 0 if all(m.usable for m in svc.auth.values()) else 2
        if args.cmd == "run":
            run = svc.run_job(args.job, dry_run=args.dry_run, allow_deletes=args.allow_deletes)
            print(json.dumps(run, indent=2, ensure_ascii=False))
            return 0 if run["status"] in ("ok", "partial") else 1
        if args.cmd == "login":
            m = svc.auth[args.account]
            state = m.login(None if m.account.resolve_password() else getpass.getpass(tr("Apple-ID-Passwort: ")))
            if state == "needs_2fa":
                state = m.submit_2fa(input(tr("6-stelliger Code vom Apple-Gerät: ")))
            print(f"Status: {state}")
            return 0 if m.usable else 2
        if args.cmd == "notify-test":
            for d in svc.notifier.send("test", tr("Testnachricht"), tr("Snugport kann Benachrichtigungen senden.")):
                print(f"{d.channel}: {'ok' if d.ok else tr('FEHLER') + ' ' + d.error}")
            return 0
    except (ProviderError, KeyError) as exc:
        print(tr("Fehler: {error}", error=exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
