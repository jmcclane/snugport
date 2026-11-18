"""End-to-end check against the running, installed service.

Runs inside the test VM with the *bundled* interpreter and only the standard
library plus the bundled packages - so it also proves those import and work.
Usage: e2e.py <phase> <dashboard password> <share folder>
"""

import json
import os
import pwd
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PHASE, PASSWORD, SHARE = sys.argv[1], sys.argv[2], Path(sys.argv[3])
BASE = "http://127.0.0.1:8477"
SESSION = None  # the session cookie, once signed in
HOOK_PORT = 18999
hooks: list[dict] = []


def sign_in(password=PASSWORD):
    """Sign in to the dashboard. Returns the HTTP status; keeps the session cookie on success."""
    global SESSION
    req = urllib.request.Request(BASE + "/api/login", json.dumps({"username": "admin", "password": password}).encode(),
                                 {"Content-Type": "application/json", "X-Requested-With": "harbor"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            SESSION = r.headers["Set-Cookie"].split(";")[0]
            return r.status
    except urllib.error.HTTPError as exc:
        return exc.code


def call(path, body=None, auth=True):
    headers = {"Cookie": SESSION} if auth and SESSION else {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers |= {"Content-Type": "application/json", "X-Requested-With": "harbor"}
    try:
        with urllib.request.urlopen(urllib.request.Request(BASE + path, data, headers), timeout=30) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def wait(what, cond, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        got = cond()
        if got:
            return got
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}; webhooks so far: {[h['event'] for h in hooks]}")


def status():
    code, s = call("/api/status")
    assert code == 200, (code, s)
    return s


def job(name):
    return next(j for j in status()["jobs"] if j["name"] == name)


class Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        hooks.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


def phase1():
    wait("service to answer", lambda: _up(), 60)
    assert call("/api/status", auth=None)[0] == 401, "dashboard must require the password"
    assert "Anmelden" in call("/", auth=None)[1], "without a session the sign-in page is shown"
    assert sign_in("falsch") == 401
    assert sign_in() == 200
    s = status()
    assert s["accounts"] == [] and s["ui_protected"] is True
    assert "<title>iCloud Harbor</title>" in call("/")[1]

    threading.Thread(target=HTTPServer(("127.0.0.1", HOOK_PORT), Hook).serve_forever, daemon=True).start()
    config = f"""
accounts:
  - {{name: demo, apple_id: demo@example.com, provider: fake}}
auth: {{check_interval_minutes: 1}}
photos:
  - {{name: fotos, account: demo, target: {SHARE}/Fotos}}
drive:
  - {{name: drive, account: demo, target: {SHARE}/Drive}}
notifications:
  - {{type: webhook, url: "http://127.0.0.1:{HOOK_PORT}/"}}
"""
    assert call("/api/config", {"text": "accounts: ["})[0] == 400, "invalid YAML must be rejected"
    code, res = call("/api/config", {"text": config})
    assert code == 200, res
    # the scheduler notices the missing sign-in on its own and alerts
    wait("auth_required webhook", lambda: any(h["event"] == "auth_required" for h in hooks), 60)
    assert call("/api/jobs/fotos/run", {})[0] == 409

    assert call("/api/accounts/demo/login", {"password": "demo"})[1] == {"state": "needs_2fa"}
    assert call("/api/accounts/demo/2fa", {"code": "123456"})[1] == {"state": "ok"}
    wait("auth_restored webhook", lambda: any(h["event"] == "auth_restored" for h in hooks), 20)

    # the scheduler starts both jobs by itself
    wait("first sync", lambda: all((job(n)["last_run"] or {}).get("status") == "ok" for n in ("fotos", "drive")), 90)
    assert job("fotos")["totals"]["count"] == 28 and job("drive")["totals"]["count"] == 4
    files = [f for f in SHARE.rglob("*") if f.is_file()]
    assert len(files) == 32, len(files)
    uid = pwd.getpwnam(os.environ.get("HARBOR_E2E_USER", "icloudharbor")).pw_uid
    assert all(f.stat().st_uid == uid for f in files), "synced files must belong to the package user"
    assert (SHARE / "Fotos/2026/01/IMG_1000.HEIC").stat().st_size == 2048
    assert status()["healthy"]

    assert call("/api/accounts/demo/simulate-expiry", {})[1]["state"] == "needs_2fa"
    wait("second auth_required webhook", lambda: sum(h["event"] == "auth_required" for h in hooks) >= 2, 20)
    s = status()
    assert not s["healthy"] and s["problems"] == ["demo"]
    assert call("/api/jobs/drive/run", {})[0] == 409

    tls()


def tls():
    """Outbound HTTPS with the bundled OpenSSL and CA bundle (needs internet)."""
    import requests

    try:
        r = requests.get("https://www.apple.com/", timeout=20)
        print(f"    outbound HTTPS works (apple.com -> {r.status_code})")
    except requests.exceptions.SSLError as exc:
        raise AssertionError(f"TLS verification failed: {exc}")
    except requests.exceptions.RequestException as exc:
        print(f"    WARNING: no internet in the test VM, HTTPS not checked ({type(exc).__name__})")


def phase2():
    wait("service to answer", lambda: _up(), 60)
    assert call("/api/status", auth=None)[0] == 401
    assert sign_in() == 200
    s = status()
    assert [a["name"] for a in s["accounts"]] == ["demo"]
    assert job("fotos")["totals"]["count"] == 28 and job("drive")["totals"]["count"] == 4
    assert job("fotos")["last_success"], "run history must survive a restart"
    # the demo session lives in memory only, so after a restart it must be flagged, not ignored
    wait("account flagged", lambda: status()["problems"] == ["demo"], 60)


def _up():
    try:
        return call("/healthz", auth=None)[0] == 200
    except OSError:
        return False


if __name__ == "__main__":
    assert os.geteuid() != 0, "must run as the package user"
    {"1": phase1, "2": phase2}[PHASE]()
