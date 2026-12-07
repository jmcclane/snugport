import time

import pytest
from fastapi.testclient import TestClient

from snugport.runtime import Runtime, hash_password, verify_password
from snugport.web import create_app

H = {"X-Requested-With": "snugport"}

CONFIG = """
data_dir: {tmp}/data
accounts:
  - {{name: home, apple_id: demo@example.com, provider: fake}}
photos:
  - {{name: fotos, account: home, target: {tmp}/photos, versions: [original], one_visible_file: false}}
drive:
  - {{name: drive, account: home, target: {tmp}/drive}}
notifications:
  - {{type: log}}
"""


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.delenv("SNUGPORT_UI_PASSWORD", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG.format(tmp=tmp_path))
    return Runtime(path)


@pytest.fixture
def client(rt):
    return TestClient(create_app(rt, run_scheduler=False))


def wait_idle(rt, timeout=5):
    end = time.time() + timeout
    while rt.service.busy and time.time() < end:
        time.sleep(0.02)
    assert not rt.service.busy


def sign_in(client):
    assert client.post("/api/accounts/home/login", json={"password": "demo"}, headers=H).json() == {"state": "needs_2fa"}
    assert client.post("/api/accounts/home/2fa", json={"code": "123456"}, headers=H).json() == {"state": "ok"}


def test_dashboard_and_status(client):
    assert "Snugport" in client.get("/").text
    s = client.get("/api/status").json()
    assert [a["name"] for a in s["accounts"]] == ["home"]
    assert {j["name"] for j in s["jobs"]} == {"fotos", "drive"}
    assert s["ui_protected"] is False
    assert client.get("/healthz").json() == {"status": "up"}


def test_full_flow_login_sync_expiry(client, rt, tmp_path):
    # not signed in: job refuses to start
    assert client.post("/api/jobs/fotos/run", json={}, headers=H).status_code == 409
    assert client.post("/api/accounts/home/login", json={"password": "wrong"}, headers=H).status_code == 400
    sign_in(client)
    assert client.post("/api/jobs/drive/run", json={}, headers=H).status_code == 202
    wait_idle(rt)
    assert (tmp_path / "drive/Notizen.txt").exists()
    s = client.get("/api/status").json()
    drive = next(j for j in s["jobs"] if j["name"] == "drive")
    assert drive["last_run"]["status"] == "ok" and drive["totals"]["count"] == 4
    assert s["healthy"]
    # session expires -> dashboard shows it
    assert client.post("/api/accounts/home/simulate-expiry", json={}, headers=H).json()["state"] == "needs_2fa"
    s = client.get("/api/status").json()
    assert not s["healthy"] and s["problems"] == ["home"]


def test_dry_run_via_api_changes_nothing(client, rt, tmp_path):
    sign_in(client)
    client.post("/api/jobs/fotos/run", json={"dry_run": True}, headers=H)
    wait_idle(rt)
    assert not (tmp_path / "photos").exists() or not any((tmp_path / "photos").rglob("*.HEIC"))
    assert client.get("/api/status").json()["runs"][0]["dry_run"] is True


def test_posts_require_csrf_header(client):
    assert client.post("/api/accounts/home/check", json={}).status_code == 403
    assert client.post("/api/notify/test", json={}).status_code == 403


def test_unknown_names_are_404(client):
    assert client.post("/api/accounts/nope/check", json={}, headers=H).status_code == 404
    assert client.post("/api/jobs/nope/run", json={}, headers=H).status_code == 404


def test_notify_test_reports_deliveries(client):
    r = client.post("/api/notify/test", json={}, headers=H).json()
    assert r == {"deliveries": [{"channel": "log", "ok": True, "error": ""}]}


# --- dashboard password -------------------------------------------------------
def test_password_hash_roundtrip():
    h = hash_password("geheim-123")
    assert "geheim" not in h
    assert verify_password("geheim-123", h) and not verify_password("falsch", h)
    assert not verify_password("x", "garbage")


def test_ui_password_protects_everything_but_healthz(client, rt):
    rt.set_ui_password("geheim-123")
    assert oct(rt.password_file.stat().st_mode & 0o777) == "0o600"
    # the dashboard leads to the sign-in page, the API answers 401
    r = client.get("/", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert "Anmelden" in client.get("/login").text
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/accounts/home/check", json={}, headers=H).status_code == 401
    assert client.get("/api/status", auth=("admin", "geheim-123")).status_code == 401  # no Basic auth any more
    assert _sign_in(client, password="falsch").status_code == 401
    assert _sign_in(client, username="root").status_code == 401
    assert client.post("/api/login", json={"username": "admin", "password": "geheim-123"}).status_code == 403  # CSRF header
    assert _sign_in(client).status_code == 200
    assert client.get("/api/status").json()["ui_protected"] is True
    assert "<title>Snugport</title>" in client.get("/").text
    assert client.get("/login", follow_redirects=False).status_code == 303  # signed in: straight to the dashboard
    assert client.get("/healthz").status_code == 200


def test_env_password_takes_precedence(client, monkeypatch):
    monkeypatch.setenv("SNUGPORT_UI_PASSWORD", "aus-der-umgebung")
    assert client.get("/api/status").status_code == 401
    assert _sign_in(client, password="aus-der-umgebung").status_code == 200
    s = client.get("/api/status").json()
    assert s["ui_password_fixed"] is True
    # ... and cannot be changed in the dashboard then
    r = client.post("/api/password", json={"old": "aus-der-umgebung", "new": "ganz-neu-123"}, headers=H)
    assert r.status_code == 400 and "SNUGPORT_UI_PASSWORD" in r.json()["detail"]


def _sign_in(client, username="admin", password="geheim-123", remember=False):
    return client.post("/api/login", json={"username": username, "password": password, "remember": remember}, headers=H)


def _cookie(response):
    return response.headers["set-cookie"].lower()


def test_session_cookie_is_protected_and_ends_on_sign_out(client, rt):
    rt.set_ui_password("geheim-123")
    r = _sign_in(client)
    assert "httponly" in _cookie(r) and "samesite=strict" in _cookie(r)
    assert "max-age" not in _cookie(r) and "secure" not in _cookie(r)  # ends with the browser; plain http allowed
    assert "geheim" not in str(rt.service.state._all("SELECT * FROM sessions"))
    token = client.cookies["snugport_session"]
    assert token not in str(rt.service.state._all("SELECT * FROM sessions"))  # only its hash is kept
    assert client.post("/api/logout", json={}, headers=H).status_code == 200
    assert client.get("/api/status").status_code == 401
    client.cookies.set("snugport_session", token)  # a copied cookie is worthless after sign-out
    assert client.get("/api/status").status_code == 401


def test_a_session_lasts_twelve_hours_or_thirty_days_from_the_last_use(client, rt):
    from datetime import datetime, timedelta, timezone

    now = [datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)]
    rt.service.clock = lambda: now[0]
    rt.set_ui_password("geheim-123")
    _sign_in(client)
    now[0] += timedelta(hours=11, minutes=59)
    assert client.get("/api/status").status_code == 200
    now[0] += timedelta(minutes=2)
    assert client.get("/api/status").status_code == 401
    # "stay signed in": 30 days, counted from the last use
    r = _sign_in(client, remember=True)
    assert "max-age=2592000" in _cookie(r)
    now[0] += timedelta(days=29)
    assert client.get("/api/status").status_code == 200
    now[0] += timedelta(days=29)
    assert client.get("/api/status").status_code == 200
    now[0] += timedelta(days=31)
    assert client.get("/api/status").status_code == 401


def test_sessions_survive_a_restart(client, rt, tmp_path):
    rt.set_ui_password("geheim-123")
    _sign_in(client)
    again = TestClient(create_app(Runtime(rt.config_path), run_scheduler=False))
    again.cookies.set("snugport_session", client.cookies["snugport_session"])
    assert again.get("/api/status").status_code == 200


def test_wrong_passwords_lock_the_sign_in_and_send_one_message(client, rt):
    from datetime import datetime, timedelta, timezone

    now = [datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)]
    rt.service.clock = rt.service.notifier.clock = lambda: now[0]
    sent = []
    rt.service.notifier.send = lambda event, title, body, **kw: sent.append((event, body))
    rt.set_ui_password("geheim-123")
    for _ in range(4):
        assert _sign_in(client, password="falsch").status_code == 401
    assert _sign_in(client).status_code == 200  # four wrong ones are forgiven
    for _ in range(4):
        _sign_in(client, password="falsch")
    assert not sent
    r = _sign_in(client, password="falsch")
    assert r.status_code == 401 and "1 min gesperrt" in r.json()["detail"]
    assert [e for e, _ in sent] == ["ui_lockout"]
    # locked: even the right password is refused, and nothing is counted
    assert _sign_in(client).status_code == 429
    now[0] += timedelta(seconds=61)
    assert "2 min gesperrt" in _sign_in(client, password="falsch").json()["detail"]  # the lock doubles ...
    for _ in range(6):
        now[0] += timedelta(minutes=16)
        r = _sign_in(client, password="falsch")
    assert "15 min gesperrt" in r.json()["detail"]  # ... up to 15 minutes
    now[0] += timedelta(minutes=16)
    assert _sign_in(client).status_code == 200
    assert _sign_in(client, password="falsch").status_code == 401 and "gesperrt" not in _sign_in(client, password="falsch").json()["detail"]


def test_changing_the_password_ends_all_other_sessions(client, rt):
    rt.set_ui_password("geheim-123")
    other = TestClient(create_app(rt, run_scheduler=False))
    _sign_in(client), _sign_in(other)
    change = lambda **body: client.post("/api/password", json=body, headers=H)
    assert "bisherige" in change(old="falsch", new="ganz-neu-123").json()["detail"]
    assert "mindestens 8" in change(old="geheim-123", new="kurz").json()["detail"]
    assert other.get("/api/status").status_code == 200
    assert change(old="geheim-123", new="ganz-neu-123").status_code == 200
    assert client.get("/api/status").status_code == 200  # this browser stays signed in
    assert other.get("/api/status").status_code == 401
    assert _sign_in(other).status_code == 401 and _sign_in(other, password="ganz-neu-123").status_code == 200


def test_a_first_password_can_be_set_in_the_dashboard(client, rt):
    assert client.get("/api/status").json()["ui_protected"] is False
    assert client.post("/api/password", json={"new": "erstes-passwort"}, headers=H).status_code == 200
    assert client.get("/api/status").json()["ui_protected"] is True  # signed in right away
    assert TestClient(create_app(rt, run_scheduler=False)).get("/api/status").status_code == 401


def test_https_only_marks_the_cookie_secure_and_refuses_plain_http(client, rt):
    rt.set_ui_password("geheim-123")
    rt.service.cfg.ui.https_only = True
    r = _sign_in(client)
    assert r.status_code == 400 and "HTTPS" in r.json()["detail"]
    r = client.post("/api/login", json={"username": "admin", "password": "geheim-123"},
                    headers={**H, "X-Forwarded-Proto": "https"})
    assert r.status_code == 200 and "secure" in _cookie(r)


# --- config editor ------------------------------------------------------------
def test_config_roundtrip_and_reload(client, rt, tmp_path):
    sign_in(client)
    c = client.get("/api/config").json()
    assert "provider: fake" in c["text"] and "accounts:" in c["example"]
    new = c["text"].replace("notifications:", f"  - {{name: drive2, account: home, target: {tmp_path}/d2, remote_path: Dokumente}}\nnotifications:")
    assert client.post("/api/config", json={"text": new}, headers=H).json() == {"saved": True}
    s = client.get("/api/status").json()
    assert {j["name"] for j in s["jobs"]} == {"fotos", "drive", "drive2"}
    # the unchanged account keeps its session across the reload
    assert s["accounts"][0]["state"] == "ok"
    assert (tmp_path / "config.yaml.bak").exists()
    client.post("/api/jobs/drive2/run", json={}, headers=H)
    wait_idle(rt)
    assert sorted(p.name for p in (tmp_path / "d2").rglob("*.pdf")) == ["2025.pdf", "Vertrag.pdf"]


@pytest.mark.parametrize("bad, needle", [
    ("accounts: [", "YAML"),
    ("- just a list", "mapping"),
    ("accounts: []\nphotos:\n  - {name: x, account: missing, target: /tmp/x}", "unknown account"),
    ("accounts:\n  - {name: a, apple_id: b, provider: nope}", "provider"),
    ("notifications:\n  - {type: ntfy, events: [bogus]}", "bogus"),
    ("accounts:\n  - {name: a, apple_id: b}\nphotos:\n  - {name: p, account: a, target: /tmp/p, recent: 5, albums: [X]}",
     "cannot be combined"),
    ("accounts:\n  - {name: a, apple_id: b}\nphotos:\n  - {name: p, account: a, target: /tmp/p, albums: [X], on_remote_delete: delete}",
     "whole library"),
    ("accounts:\n  - {name: a, apple_id: b}\nphotos:\n  - {name: p, account: a, target: /tmp/p, versions: [huge]}",
     "versions"),
    ("accounts:\n  - {name: a, apple_id: b, daily_at: \"25:00\"}", "daily_at"),
    ("accounts:\n  - {name: a, apple_id: b, notify: [nonsense]}", "nonsense"),
])
def test_invalid_config_is_rejected_and_nothing_changes(client, rt, bad, needle):
    before = rt.config_text()
    r = client.post("/api/config", json={"text": bad}, headers=H)
    assert r.status_code == 400 and needle in r.json()["detail"]
    assert rt.config_text() == before
    assert client.get("/api/status").json()["accounts"][0]["name"] == "home"


def test_starter_config_is_created(tmp_path, monkeypatch):
    monkeypatch.setenv("SNUGPORT_DATA_DIR", str(tmp_path / "var"))
    rt = Runtime(tmp_path / "var" / "config.yaml")
    assert rt.service.cfg.accounts == [] and rt.service.cfg.data_dir == tmp_path / "var"
    s = TestClient(create_app(rt, run_scheduler=False)).get("/api/status").json()
    assert s["healthy"] and s["jobs"] == []


def test_broken_config_file_does_not_prevent_startup(tmp_path, monkeypatch):
    monkeypatch.delenv("SNUGPORT_DATA_DIR", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text("accounts: [\n")
    rt = Runtime(path)
    client = TestClient(create_app(rt, run_scheduler=False))
    s = client.get("/api/status").json()
    assert s["jobs"] == [] and "ParserError" in s["config_error"]
    assert client.get("/api/config").json()["text"] == "accounts: [\n"  # the broken text stays editable
    assert client.post("/api/config", json={"text": "accounts: []\n"}, headers=H).status_code == 200
    assert client.get("/api/status").json()["config_error"] is None
    assert rt.service.cfg.data_dir == tmp_path


def test_busy_account_answers_409_instead_of_hanging(client, rt):
    import threading

    sign_in(client)
    auth = rt.service.auth["home"]
    auth.busy_timeout = 0.05
    holding, release = threading.Event(), threading.Event()

    def job():
        with auth.lock:
            holding.set()
            release.wait(5)

    t = threading.Thread(target=job)
    t.start()
    holding.wait(5)
    try:
        r = client.post("/api/accounts/home/check", json={}, headers=H)
        assert r.status_code == 409 and "Sync" in r.json()["detail"]
        assert client.get("/api/status").status_code == 200  # the overview never blocks
    finally:
        release.set()
        t.join()


def test_synology_channel_calls_synodsmnotify_with_string_keys(tmp_path, monkeypatch):
    import os

    from snugport.config import NotifyChannel
    from snugport.notify import Notifier
    from snugport.state import State

    fake = tmp_path / "bin" / "synodsmnotify"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/args\n[ "$6" != "boom" ]\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    n = Notifier([NotifyChannel(type="synology")], State(":memory:"))
    assert n.send("auth_required", "Anmeldung nötig", "Konto home braucht einen Code")[0].ok
    assert (tmp_path / "args").read_text().splitlines() == [
        "-c", "com.snugport.app", "@administrators", "snugport:app:app_name", "snugport:notify:message",
        "Anmeldung nötig", "Konto home braucht einen Code"]
    failed = n.send("test", "boom", "x")[0]
    assert not failed.ok and "synodsmnotify failed" in failed.error
    monkeypatch.setenv("PATH", "/nonexistent")
    assert "not found" in n.send("test", "t", "b")[0].error


def test_history_aggregates_runs_per_day_and_job(client, rt):
    sign_in(client)
    for job in ("fotos", "drive"):
        client.post(f"/api/jobs/{job}/run", json={}, headers=H)
        wait_idle(rt)
    client.post("/api/jobs/drive/run", json={"dry_run": True}, headers=H)  # test runs are not history
    wait_idle(rt)
    rt.service.providers["home"].fail_downloads = True
    rt.service.providers["home"].files["neu.txt"] = b"x"
    client.post("/api/jobs/drive/run", json={}, headers=H)
    wait_idle(rt)
    h = client.get("/api/history?days=7").json()
    assert h["jobs"] == ["fotos", "drive"] and len(h["days"]) == 7
    assert all(d["jobs"] == {} for d in h["days"][:-1])
    today = h["days"][-1]["jobs"]
    assert {k: today["fotos"][k] for k in ("files", "bytes", "runs", "failed")} == {"files": 28, "bytes": 65842, "runs": 1, "failed": 0}
    assert {k: today["drive"][k] for k in ("files", "bytes", "runs", "failed")} == {"files": 4, "bytes": 57, "runs": 2, "failed": 1}
    assert not today["fotos"]["last_failed"] and today["drive"]["last_failed"]
    assert today["drive"]["last"] > today["fotos"]["last"]  # which run was the day's last one, over all jobs
    assert len(client.get("/api/history?days=9999").json()["days"]) == 366


def test_history_tells_good_runs_from_bad_ones_and_a_day_that_ended_well(client, rt):
    """Two failed runs and then a good one must not look like a failed day."""
    sign_in(client)
    provider = rt.service.providers["home"]
    provider.fail_downloads = True
    client.post("/api/jobs/drive/run", json={}, headers=H)
    wait_idle(rt)
    provider.fail_downloads = False
    client.post("/api/jobs/drive/run", json={}, headers=H)
    wait_idle(rt)
    day = client.get("/api/history?days=1").json()["days"][0]["jobs"]["drive"]
    assert (day["runs"], day["failed"], day["last_failed"]) == (2, 1, False)
    assert (day["files"], day["files_failed"]) == (4, 4)  # 4 could not be loaded by the first run, 4 arrived with the second

    provider.files["neu.txt"] = b"x"
    original = provider.download_drive_file
    provider.download_drive_file = lambda f, dest: (_ for _ in ()).throw(OSError("disk")) if f.path == "neu.txt" else original(f, dest)
    provider.files["auch-neu.txt"] = b"yy"
    client.post("/api/jobs/drive/run", json={}, headers=H)
    wait_idle(rt)
    day = client.get("/api/history?days=1").json()["days"][0]["jobs"]["drive"]
    # the file that arrived counts as arrived although its run did not end well; the other one could not be loaded
    assert (day["files"], day["files_failed"], day["failed"], day["last_failed"]) == (5, 5, 2, True)


def test_a_run_that_broke_off_late_still_counts_what_it_brought(client, rt):
    """A run that fails after hours and tens of thousands of files must not turn its whole day into a warning."""
    sign_in(client)
    st = rt.service.state
    run_id = st.start_run("fotos")
    st.finish_run(run_id, "failed", {"downloaded": 71503, "failed": 20}, "20 Downloads in Folge fehlgeschlagen")
    day = client.get("/api/history?days=1").json()["days"][0]["jobs"]["fotos"]
    today = client.get("/api/history?days=1").json()["days"][0]
    assert (day["files"], day["files_failed"], day["failed"], day["last_failed"]) == (71503, 20, 1, True)
    # the day's runs are listed for a closer look, without the long lists a run keeps
    (run,) = today["runs"]
    assert (run["job"], run["status"], run["error"]) == ("fotos", "failed", "20 Downloads in Folge fehlgeschlagen")
    assert run["stats"] == {"downloaded": 71503, "failed": 20} and run["started"] and run["finished"]


def test_history_lists_runs_without_their_error_lists(client, rt):
    sign_in(client)
    rt.service.providers["home"].fail_downloads = True
    client.post("/api/jobs/drive/run", json={}, headers=H)
    wait_idle(rt)
    (run,) = client.get("/api/history?days=1").json()["days"][0]["runs"]
    assert run["stats"]["failed"] == 4 and not {"errors", "plan", "plan_examples"} & set(run["stats"])


def test_a_run_the_user_stopped_is_not_a_failed_run(client, rt):
    sign_in(client)
    run_id = rt.service.state.start_run("drive")
    rt.service.state.finish_run(run_id, "cancelled", {"downloaded": 3}, "Vom Benutzer abgebrochen.")
    day = client.get("/api/history?days=1").json()["days"][0]["jobs"]["drive"]
    assert (day["files"], day["files_failed"], day["failed"], day["last_failed"]) == (3, 0, 0, False)


def test_clearing_the_log_leaves_the_history_and_the_other_way_round(client, rt):
    sign_in(client)
    for _ in range(3):
        client.post("/api/jobs/drive/run", json={}, headers=H)
        wait_idle(rt)
    assert client.post("/api/events/clear").status_code == 403  # like every change: not from a foreign page
    assert client.post("/api/events/clear", headers=H).json() == {"ok": True}
    s = client.get("/api/status").json()
    assert s["events"] == [] and len(s["runs"]) == 3
    assert client.get("/api/history?days=1").json()["days"][0]["jobs"]["drive"]["runs"] == 3

    last_success = s["jobs"][1]["last_success"]
    assert client.post("/api/history/clear", headers=H).json() == {"ok": True}
    s = client.get("/api/status").json()
    assert client.get("/api/history?days=1").json()["days"][0]["jobs"] == {}
    # what the schedule and the watchdog read stays: the job's last run
    assert len(s["runs"]) == 1 and s["jobs"][1]["last_success"] == last_success
    assert [e["message"] for e in s["events"]] == ["Verlauf gelöscht."]
    client.post("/api/jobs/drive/run", json={}, headers=H)
    wait_idle(rt)
    assert client.get("/api/history?days=1").json()["days"][0]["jobs"]["drive"]["runs"] == 1  # new runs count again


def test_clearing_the_history_keeps_a_running_run_and_the_last_good_one(rt):
    st = rt.service.state
    good = st.start_run("drive"); st.finish_run(good, "ok", {})
    bad = st.start_run("drive"); st.finish_run(bad, "failed", {})
    old = st.start_run("fotos"); st.finish_run(old, "ok", {})
    running = st.start_run("fotos")
    rt.service.clear_history()
    assert {r["id"] for r in st.runs()} == {good, bad, old, running}
    extra = st.start_run("drive"); st.finish_run(extra, "failed", {})
    rt.service.clear_history()
    assert {r["id"] for r in st.runs()} == {good, extra, old, running}


def test_events_older_than_90_days_are_dropped(rt):
    from datetime import timedelta

    from snugport.state import iso, utcnow

    st = rt.service.state
    st.clear_events()
    st._exec("INSERT INTO events (ts, level, scope, message) VALUES (?,?,?,?)", (iso(utcnow() - timedelta(days=91)), "info", "x", "alt"))
    st._exec("INSERT INTO events (ts, level, scope, message) VALUES (?,?,?,?)", (iso(utcnow() - timedelta(days=89)), "info", "x", "jung"))
    st.event("info", "x", "neu")
    assert [e["message"] for e in st.events()] == ["neu", "jung"]


def test_errors_shown_in_the_dashboard_are_also_in_the_service_log(client, rt, caplog):
    rt.service.providers["home"].unreachable = True
    with caplog.at_level("WARNING", logger="snugport.web"):
        assert client.post("/api/accounts/home/login", json={"password": "demo"}, headers=H).status_code == 502
        rt.service.providers["home"].unreachable = False
        assert client.post("/api/accounts/home/login", json={"password": "falsch"}, headers=H).status_code == 400
    assert "/api/accounts/home/login: iCloud error: iCloud not reachable" in caplog.text
    assert "/api/accounts/home/login: sign-in rejected: wrong password" in caplog.text
    assert client.get("/api/status").json()["accounts"][0]["login_error"] == "wrong password"


def test_a_full_run_can_be_started_from_the_dashboard(client, rt):
    sign_in(client)
    job = rt.service.jobs["fotos"]
    job.recent = 5
    client.post("/api/jobs/fotos/run", json={}, headers=H)
    wait_idle(rt)
    j = client.get("/api/status").json()["jobs"][0]
    assert (j["recent"], j["full_every_days"], j["last_full"], j["full_due"]) == (5, None, None, False)
    assert j["last_run"]["stats"]["seen"] == 5
    client.post("/api/jobs/fotos/run", json={"full": True}, headers=H)
    wait_idle(rt)
    j = client.get("/api/status").json()["jobs"][0]
    assert j["last_run"]["stats"]["seen"] == 24 and j["last_run"]["stats"]["total"] == 24 and j["last_full"]


# --- form view <-> YAML -----------------------------------------------------------
from snugport.config import form_to_text, parse_config, text_to_form  # noqa: E402

RICH = """
# my comment
accounts:
  - {name: home, apple_id: home@example.com}
  - {name: anna, apple_id: anna@example.com, provider: fake}
photos:
  - {name: fotos, account: home, target: /volume1/x/Fotos, versions: [original, adjusted], on_remote_delete: trash}
  - {name: neu, account: anna, target: /volume1/x/Neu, recent: 50, include_videos: false}
drive:
  - {name: drive, account: home, target: /volume1/x/Drive, remote_path: /Dokumente, interval_minutes: 15}
notifications:
  - {type: email, host: smtp.example.com, username: nas@example.com, password: "${SMTP_PASSWORD}", to: me@example.com,
     events: [sync_summary, sync_failed]}
  - {type: synology}
auth: {warn_days_before_expiry: 10}
"""


def test_form_shows_every_setting_with_defaults_filled_in():
    form = text_to_form(RICH)
    assert [a["name"] for a in form["accounts"]] == ["home", "anna"]
    fotos = form["photos"][0]
    assert (fotos["versions"], fotos["on_remote_delete"], fotos["folder_template"], fotos["interval_minutes"]) == (
        ["original", "adjusted"], "trash", "{year}/{month}", None)
    assert (form["accounts"][0]["interval_minutes"], form["accounts"][0]["daily_at"]) == (360, None)
    assert form["drive"][0]["ignore"] == [".DS_Store", "*.tmp"]
    assert form["auth"] == {"check_interval_minutes": 60, "session_lifetime_days": 60, "warn_days_before_expiry": 10,
                            "reminder_interval_hours": 24}
    assert form["notifications"][1]["events"] == ["*"]
    assert form["accounts"][0]["notify"] == ["auth_required", "auth_expiring", "auth_restored", "auth_error",
                                             "sync_failed", "sync_recovered", "job_stale", "delete_brake"]
    assert form["data_dir"] is None


def test_form_never_reveals_or_bakes_in_secrets(monkeypatch):
    monkeypatch.setenv("SMTP_PASSWORD", "streng-geheim")
    form = text_to_form(RICH)
    assert form["notifications"][0]["password"] == "${SMTP_PASSWORD}"
    text = form_to_text(form)
    assert "${SMTP_PASSWORD}" in text and "streng-geheim" not in text
    assert parse_config(text).notifications[0].opt("password") == "streng-geheim"  # still resolved at run time


def test_yaml_to_form_to_yaml_means_the_same_configuration(tmp_path):
    text = form_to_text(text_to_form(RICH))
    assert parse_config(text, tmp_path) == parse_config(RICH, tmp_path)
    assert text_to_form(text) == text_to_form(RICH)  # stable: a second round trip changes nothing
    assert form_to_text(text_to_form(text)) == text


def test_generated_yaml_is_minimal_and_readable():
    text = form_to_text(text_to_form(RICH))
    assert "data_dir" not in text and "folder_template" not in text and "max_delete" not in text  # defaults omitted
    assert "interval_minutes: 15" in text and "recent: 50" in text and "include_videos: false" in text
    assert "warn_days_before_expiry: 10" in text and "check_interval_minutes" not in text
    assert "- type: synology\n" in text and "kind:" not in text
    assert text.startswith("# Snugport")
    assert form_to_text(text_to_form("")).startswith("# Snugport") and "accounts: []" in form_to_text(text_to_form(""))


def test_explicit_data_dir_survives_the_form(tmp_path):
    form = text_to_form(f"data_dir: {tmp_path}/state\naccounts: []\n")
    assert form["data_dir"] == f"{tmp_path}/state"
    assert f"data_dir: {tmp_path}/state" in form_to_text(form)


def test_form_change_is_reflected_in_yaml_and_back(client, rt, tmp_path):
    form = client.get("/api/config").json()["form"]
    assert form["photos"][0]["name"] == "fotos"
    # tick a checkbox and pick a select in the form ...
    form["photos"][0]["versions"] = ["original", "adjusted"]
    form["drive"][0]["on_remote_delete"] = "delete"
    form["notifications"].append({"type": "email", "host": "smtp.example.com", "to": "me@example.com", "events": ["*"]})
    text = client.post("/api/config/to-text", json={"form": form}, headers=H).json()["text"]
    # ... and the advanced view shows exactly that
    assert "versions:\n  - original\n  - adjusted" in text and "on_remote_delete: delete" in text and "host: smtp.example.com" in text
    assert rt.config_text() != text  # nothing saved yet
    # edit the YAML by hand ...
    text = text.replace("on_remote_delete: delete", "on_remote_delete: keep\n  interval_minutes: 30")
    back = client.post("/api/config/to-form", json={"text": text}, headers=H).json()["form"]
    # ... and the form shows it
    assert (back["drive"][0]["on_remote_delete"], back["drive"][0]["interval_minutes"]) == ("keep", 30)
    assert back["photos"][0]["versions"] == ["original", "adjusted"]
    # saving from the form writes the YAML file and activates it
    assert client.post("/api/config", json={"form": back}, headers=H).json() == {"saved": True}
    assert "interval_minutes: 30" in rt.config_text()
    assert rt.service.jobs["drive"].interval_minutes == 30 and rt.service.jobs["fotos"].versions == ["original", "adjusted"]
    assert client.get("/api/config").json()["form"] == back


def test_invalid_form_or_yaml_cannot_switch_views_or_be_saved(client, rt):
    before = rt.config_text()
    form = client.get("/api/config").json()["form"]
    form["photos"][0]["account"] = "gibt-es-nicht"
    for url in ("/api/config/to-text", "/api/config"):
        r = client.post(url, json={"form": form}, headers=H)
        assert r.status_code == 400 and "unknown account" in r.json()["detail"]
    r = client.post("/api/config/to-form", json={"text": "accounts: ["}, headers=H)
    assert r.status_code == 400 and "YAML" in r.json()["detail"]
    r = client.post("/api/config/to-form", json={"text": "photos:\n  - {name: p, account: x, target: /t, recent: 5, albums: [A]}"}, headers=H)
    assert r.status_code == 400
    assert rt.config_text() == before


def test_file_the_form_cannot_represent_is_offered_in_advanced_mode_only(tmp_path, monkeypatch):
    monkeypatch.setenv("SNUGPORT_PORT", "9000")
    path = tmp_path / "config.yaml"
    path.write_text("ui: {port: \"${SNUGPORT_PORT}\"}\n")
    rt = Runtime(path)
    assert rt.service.cfg.ui.port == 9000
    c = TestClient(create_app(rt, run_scheduler=False)).get("/api/config").json()
    assert c["form"] is None and "port" in c["form_error"] and "${SNUGPORT_PORT}" in c["text"]


def test_test_notifications_reach_channels_with_any_event_filter(tmp_path):
    from snugport.config import NotifyChannel

    assert NotifyChannel(type="log", events=["sync_failed"]).wants("test")
    assert not NotifyChannel(type="log", events=["sync_failed"]).wants("sync_summary")


def test_unquoted_yaml_time_is_understood():
    cfg = parse_config("accounts:\n  - {name: a, apple_id: b, daily_at: 13:15}\n")
    assert cfg.accounts[0].daily_at == "13:15"
    assert parse_config("accounts:\n  - {name: a, apple_id: b, daily_at: \"02:30\"}\n").accounts[0].daily_at == "02:30"
    text = form_to_text(text_to_form("accounts:\n  - {name: a, apple_id: b, daily_at: 13:15}\n"))
    assert parse_config(text).accounts[0].daily_at == "13:15"


def test_example_configuration_is_valid(tmp_path):
    from pathlib import Path

    import snugport

    cfg = parse_config((Path(snugport.__file__).parent / "config.example.yaml").read_text(), tmp_path)
    assert cfg.accounts[0].interval_minutes == 360 and cfg.photos[0].interval_minutes is None


def test_cancel_endpoint(client, rt):
    sign_in(client)
    assert client.post("/api/jobs/fotos/cancel", json={}, headers=H).status_code == 409  # not running
    assert client.post("/api/jobs/nope/cancel", json={}, headers=H).status_code == 404
    assert client.post("/api/jobs/fotos/cancel", json={}).status_code == 403


def test_scheduler_can_be_held_from_the_dashboard(client, rt):
    assert client.get("/api/status").json()["paused"] is False
    assert client.post("/api/scheduler", json={"paused": True}).status_code == 403
    assert client.post("/api/scheduler", json={"paused": True}, headers=H).json() == {"paused": True}
    assert client.get("/api/status").json()["paused"] is True
    assert client.post("/api/scheduler", json={"paused": False}, headers=H).json() == {"paused": False}


def test_the_command_line_asks_for_a_new_password_twice(rt, monkeypatch, capsys):
    import getpass
    import sys

    from snugport.__main__ import main

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    typed = iter(["neues-passwort", "vertippt-passwort"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt: next(typed))
    assert main(["-c", str(rt.config_path), "set-ui-password"]) == 1
    assert "stimmen nicht überein" in capsys.readouterr().err and not rt.ui_password_set()
    typed = iter(["neues-passwort", "neues-passwort"])
    assert main(["-c", str(rt.config_path), "set-ui-password"]) == 0
    assert rt.check_ui_login("admin", "neues-passwort")


def test_the_user_name_can_be_changed_in_the_configuration(client, rt):
    rt.set_ui_password("geheim-123")
    _sign_in(client)
    form = client.get("/api/config").json()["form"]
    form["ui"]["username"] = ""
    assert client.post("/api/config", json={"form": form}, headers=H).status_code == 400
    form["ui"]["username"] = "kapitaen"
    assert client.post("/api/config", json={"form": form}, headers=H).status_code == 200
    assert client.get("/api/status").json()["ui_user"] == "kapitaen"  # the session goes on
    other = TestClient(create_app(rt, run_scheduler=False))
    assert _sign_in(other).status_code == 401
    assert _sign_in(other, username="kapitaen").status_code == 200
