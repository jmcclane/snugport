import time

import pytest
from fastapi.testclient import TestClient

from harbor.runtime import Runtime, hash_password, verify_password
from harbor.web import create_app

H = {"X-Requested-With": "harbor"}

CONFIG = """
data_dir: {tmp}/data
accounts:
  - {{name: ben, apple_id: demo@example.com, provider: fake}}
photos:
  - {{name: fotos, account: ben, target: {tmp}/photos, versions: [original], one_visible_file: false}}
drive:
  - {{name: drive, account: ben, target: {tmp}/drive}}
notifications:
  - {{type: log}}
"""


@pytest.fixture
def rt(tmp_path, monkeypatch):
    monkeypatch.delenv("HARBOR_UI_PASSWORD", raising=False)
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
    assert client.post("/api/accounts/ben/login", json={"password": "demo"}, headers=H).json() == {"state": "needs_2fa"}
    assert client.post("/api/accounts/ben/2fa", json={"code": "123456"}, headers=H).json() == {"state": "ok"}


def test_dashboard_and_status(client):
    assert "iCloud Harbor" in client.get("/").text
    s = client.get("/api/status").json()
    assert [a["name"] for a in s["accounts"]] == ["ben"]
    assert {j["name"] for j in s["jobs"]} == {"fotos", "drive"}
    assert s["ui_protected"] is False
    assert client.get("/healthz").json() == {"status": "up"}


def test_full_flow_login_sync_expiry(client, rt, tmp_path):
    # not signed in: job refuses to start
    assert client.post("/api/jobs/fotos/run", json={}, headers=H).status_code == 409
    assert client.post("/api/accounts/ben/login", json={"password": "wrong"}, headers=H).status_code == 400
    sign_in(client)
    assert client.post("/api/jobs/drive/run", json={}, headers=H).status_code == 202
    wait_idle(rt)
    assert (tmp_path / "drive/Notizen.txt").exists()
    s = client.get("/api/status").json()
    drive = next(j for j in s["jobs"] if j["name"] == "drive")
    assert drive["last_run"]["status"] == "ok" and drive["totals"]["count"] == 4
    assert s["healthy"]
    # session expires -> dashboard shows it
    assert client.post("/api/accounts/ben/simulate-expiry", json={}, headers=H).json()["state"] == "needs_2fa"
    s = client.get("/api/status").json()
    assert not s["healthy"] and s["problems"] == ["ben"]


def test_dry_run_via_api_changes_nothing(client, rt, tmp_path):
    sign_in(client)
    client.post("/api/jobs/fotos/run", json={"dry_run": True}, headers=H)
    wait_idle(rt)
    assert not (tmp_path / "photos").exists() or not any((tmp_path / "photos").rglob("*.HEIC"))
    assert client.get("/api/status").json()["runs"][0]["dry_run"] is True


def test_posts_require_csrf_header(client):
    assert client.post("/api/accounts/ben/check", json={}).status_code == 403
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
    assert client.get("/").status_code == 401
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/accounts/ben/check", json={}, headers=H).status_code == 401
    assert client.get("/api/status", auth=("admin", "falsch")).status_code == 401
    assert client.get("/api/status", auth=("root", "geheim-123")).status_code == 401
    assert client.get("/api/status", auth=("admin", "geheim-123")).json()["ui_protected"] is True
    assert client.get("/healthz").status_code == 200


def test_env_password_takes_precedence(client, monkeypatch):
    monkeypatch.setenv("HARBOR_UI_PASSWORD", "aus-der-umgebung")
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", auth=("admin", "aus-der-umgebung")).status_code == 200


# --- config editor ------------------------------------------------------------
def test_config_roundtrip_and_reload(client, rt, tmp_path):
    sign_in(client)
    c = client.get("/api/config").json()
    assert "provider: fake" in c["text"] and "accounts:" in c["example"]
    new = c["text"].replace("notifications:", f"  - {{name: drive2, account: ben, target: {tmp_path}/d2, remote_path: Dokumente}}\nnotifications:")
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
    assert client.get("/api/status").json()["accounts"][0]["name"] == "ben"


def test_starter_config_is_created(tmp_path, monkeypatch):
    monkeypatch.setenv("HARBOR_DATA_DIR", str(tmp_path / "var"))
    rt = Runtime(tmp_path / "var" / "config.yaml")
    assert rt.service.cfg.accounts == [] and rt.service.cfg.data_dir == tmp_path / "var"
    s = TestClient(create_app(rt, run_scheduler=False)).get("/api/status").json()
    assert s["healthy"] and s["jobs"] == []


def test_broken_config_file_does_not_prevent_startup(tmp_path, monkeypatch):
    monkeypatch.delenv("HARBOR_DATA_DIR", raising=False)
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
    auth = rt.service.auth["ben"]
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
        r = client.post("/api/accounts/ben/check", json={}, headers=H)
        assert r.status_code == 409 and "Sync" in r.json()["detail"]
        assert client.get("/api/status").status_code == 200  # the overview never blocks
    finally:
        release.set()
        t.join()


def test_synology_channel_calls_synodsmnotify_with_string_keys(tmp_path, monkeypatch):
    import os

    from harbor.config import NotifyChannel
    from harbor.notify import Notifier
    from harbor.state import State

    fake = tmp_path / "bin" / "synodsmnotify"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/args\n[ "$6" != "boom" ]\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    n = Notifier([NotifyChannel(type="synology")], State(":memory:"))
    assert n.send("auth_required", "Anmeldung nötig", "Konto ben braucht einen Code")[0].ok
    assert (tmp_path / "args").read_text().splitlines() == [
        "-c", "com.icloudharbor.app", "@administrators", "icloudharbor:app:app_name", "icloudharbor:notify:message",
        "Anmeldung nötig", "Konto ben braucht einen Code"]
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
    rt.service.providers["ben"].fail_downloads = True
    rt.service.providers["ben"].files["neu.txt"] = b"x"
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
    provider = rt.service.providers["ben"]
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
    rt.service.providers["ben"].fail_downloads = True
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

    from harbor.state import iso, utcnow

    st = rt.service.state
    st.clear_events()
    st._exec("INSERT INTO events (ts, level, scope, message) VALUES (?,?,?,?)", (iso(utcnow() - timedelta(days=91)), "info", "x", "alt"))
    st._exec("INSERT INTO events (ts, level, scope, message) VALUES (?,?,?,?)", (iso(utcnow() - timedelta(days=89)), "info", "x", "jung"))
    st.event("info", "x", "neu")
    assert [e["message"] for e in st.events()] == ["neu", "jung"]


def test_errors_shown_in_the_dashboard_are_also_in_the_service_log(client, rt, caplog):
    rt.service.providers["ben"].unreachable = True
    with caplog.at_level("WARNING", logger="harbor.web"):
        assert client.post("/api/accounts/ben/login", json={"password": "demo"}, headers=H).status_code == 502
        rt.service.providers["ben"].unreachable = False
        assert client.post("/api/accounts/ben/login", json={"password": "falsch"}, headers=H).status_code == 400
    assert "/api/accounts/ben/login: iCloud error: iCloud not reachable" in caplog.text
    assert "/api/accounts/ben/login: sign-in rejected: wrong password" in caplog.text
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
from harbor.config import form_to_text, parse_config, text_to_form  # noqa: E402

RICH = """
# my comment
accounts:
  - {name: ben, apple_id: ben@example.com}
  - {name: anna, apple_id: anna@example.com, provider: fake}
photos:
  - {name: fotos, account: ben, target: /volume1/x/Fotos, versions: [original, adjusted], on_remote_delete: trash}
  - {name: neu, account: anna, target: /volume1/x/Neu, recent: 50, include_videos: false}
drive:
  - {name: drive, account: ben, target: /volume1/x/Drive, remote_path: /Dokumente, interval_minutes: 15}
notifications:
  - {type: email, host: smtp.example.com, username: nas@example.com, password: "${SMTP_PASSWORD}", to: me@example.com,
     events: [sync_summary, sync_failed]}
  - {type: synology}
auth: {warn_days_before_expiry: 10}
"""


def test_form_shows_every_setting_with_defaults_filled_in():
    form = text_to_form(RICH)
    assert [a["name"] for a in form["accounts"]] == ["ben", "anna"]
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
    assert text.startswith("# iCloud Harbor")
    assert form_to_text(text_to_form("")).startswith("# iCloud Harbor") and "accounts: []" in form_to_text(text_to_form(""))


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
    monkeypatch.setenv("HARBOR_PORT", "9000")
    path = tmp_path / "config.yaml"
    path.write_text("ui: {port: \"${HARBOR_PORT}\"}\n")
    rt = Runtime(path)
    assert rt.service.cfg.ui.port == 9000
    c = TestClient(create_app(rt, run_scheduler=False)).get("/api/config").json()
    assert c["form"] is None and "port" in c["form_error"] and "${HARBOR_PORT}" in c["text"]


def test_test_notifications_reach_channels_with_any_event_filter(tmp_path):
    from harbor.config import NotifyChannel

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

    import harbor

    cfg = parse_config((Path(harbor.__file__).parent / "config.example.yaml").read_text(), tmp_path)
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
