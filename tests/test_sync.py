from datetime import datetime, timedelta, timezone

import pytest

from snugport.providers.base import AuthRequired, PhotoVersion, ProviderError, RemoteFile
from snugport.sync.common import safe_join


def files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


# --- photos -----------------------------------------------------------------
def test_photos_download_layout_and_incremental(env, tmp_path):
    env.sign_in()
    run = env.svc.run_job("fotos")
    assert run["status"] == "ok"
    # 24 assets, 4 of them Live Photos with an extra MOV (i = 0, 5, 10, 15; 20 is a video)
    assert run["stats"]["downloaded"] == 28
    got = files(tmp_path / "photos")
    assert "2026/01/IMG_1000.HEIC" in got and "2026/01/IMG_1000.MOV" in got
    assert not any(f.endswith(".part") for f in got)
    again = env.svc.run_job("fotos")
    assert again["stats"]["downloaded"] == 0 and again["stats"]["skipped"] == 28


def test_photos_are_append_only(env, tmp_path):
    env.sign_in()
    env.svc.run_job("fotos")
    env.provider.photos = env.provider.photos[:3]  # deleted in iCloud
    env.svc.run_job("fotos")
    assert len(files(tmp_path / "photos")) == 28


def test_photos_locally_deleted_file_is_not_redownloaded(env, tmp_path):
    env.sign_in()
    env.svc.run_job("fotos")
    gone = tmp_path / "photos/2026/01/IMG_1000.HEIC"
    gone.unlink()
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["downloaded"], stats["updated"]) == (0, 0) and not gone.exists()
    # ... unless the job is configured to restore missing files
    env.svc.jobs["fotos"].redownload_missing = True
    assert env.svc.run_job("fotos")["stats"]["updated"] == 1 and gone.exists()


def test_photos_name_collision_gets_suffix_and_existing_file_is_adopted(env, tmp_path):
    env.sign_in()
    p0, p1 = env.provider.photos[0], env.provider.photos[1]
    p1.filename, p1.created, p1.live_video_size = p0.filename, p0.created, None
    # a file from a previous tool (e.g. icloudpd) with the right size is taken over
    old = tmp_path / "photos/2026/02/IMG_1003.HEIC"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"x" * env.provider.photos[3].size)
    run = env.svc.run_job("fotos")
    assert run["stats"]["adopted"] == 1
    assert old.read_bytes().startswith(b"x")
    jan = [f for f in files(tmp_path / "photos") if f.startswith("2026/01/IMG_1000")]
    assert len(jan) == 3  # two different photos + one live video


def test_photos_dry_run_changes_nothing(env, tmp_path):
    env.sign_in()
    run = env.svc.run_job("fotos", dry_run=True)
    assert run["stats"]["downloaded"] == 28
    assert files(tmp_path / "photos") == []
    assert env.state.item_totals("fotos")["count"] == 0


def test_failing_downloads_abort_and_notify_then_recover(env):
    env.sign_in()
    env.provider.fail_downloads = True
    run = env.svc.run_job("fotos")
    assert run["status"] == "failed" and "in Folge" in run["error"]
    env.svc.run_job("fotos")
    assert env.events() == ["sync_failed"]  # second failure throttled
    env.provider.fail_downloads = False
    assert env.svc.run_job("fotos")["status"] == "ok"
    assert env.events() == ["sync_failed", "sync_recovered"]


def test_session_loss_during_run_flips_account_state(env):
    env.sign_in()
    env.provider.expire()
    run = env.svc.run_job("fotos")
    assert run["status"] == "auth"
    assert env.auth.current == "needs_2fa"
    assert env.events() == ["auth_required"]


# --- drive ------------------------------------------------------------------
def test_drive_mirror_ignore_update_and_trash(env, tmp_path):
    env.sign_in()
    root = tmp_path / "drive"
    assert env.svc.run_job("drive")["stats"]["downloaded"] == 4
    assert files(root) == ["Dokumente/Steuer/2025.pdf", "Dokumente/Vertrag.pdf", "Notizen.txt", "Projekte/plan.md"]

    env.provider.files["Notizen.txt"] = b"geaendert\n"
    del env.provider.files["Projekte/plan.md"]
    run = env.svc.run_job("drive")
    assert (run["stats"]["updated"], run["stats"]["trashed"]) == (1, 1)
    assert (root / "Notizen.txt").read_bytes() == b"geaendert\n"
    assert not (root / "Projekte/plan.md").exists()
    assert any(f.startswith(".snugport-trash/") and f.endswith("Projekte/plan.md") for f in files(root))
    again = env.svc.run_job("drive")["stats"]
    assert (again["trashed"], again["downloaded"], again["updated"]) == (0, 0, 0)


def test_drive_folders_that_are_ignored_as_a_whole_are_not_read(env, tmp_path):
    from snugport.sync.drive import _skipped

    assert _skipped("Projekte/.pio", [".pio"]) and _skipped("Projekte", ["Projekte/**"])
    assert not _skipped("Projekte", ["*.tmp", ".DS_Store", "Projekte/plan.md"])  # single files: the folder is still read
    env.sign_in()
    env.svc.cfg.drive[0].ignore.append("Steuer")
    asked = []
    listing = env.provider.iter_drive_files
    env.provider.iter_drive_files = lambda path, skip: listing(path, lambda folder: asked.append(folder) or skip(folder))
    env.svc.run_job("drive")
    assert files(tmp_path / "drive") == ["Dokumente/Vertrag.pdf", "Notizen.txt", "Projekte/plan.md"]
    assert "Dokumente/Steuer" in asked


def test_drive_names_lose_white_space_at_their_edges(env, tmp_path):
    """DSM renames a folder that ends in a space while it is being filled."""
    env.sign_in()
    root = tmp_path / "drive"
    env.provider.files = {"Family/Johanna /Fotos /a.zip": b"zip", "Family/Johanna /Laborwerte.pdf": b"pdf",
                          " vorn/ b.txt ": b"b", "mit Leerzeichen innen/c d.txt": b"c"}
    assert env.svc.run_job("drive")["stats"]["downloaded"] == 4
    assert files(root) == ["Family/Johanna/Fotos/a.zip", "Family/Johanna/Laborwerte.pdf",
                           "mit Leerzeichen innen/c d.txt", "vorn/b.txt"]
    again = env.svc.run_job("drive")["stats"]
    assert (again["skipped"], again["downloaded"], again["updated"]) == (4, 0, 0)
    del env.provider.files["Family/Johanna /Laborwerte.pdf"]  # the trash finds the file under its local name
    assert env.svc.run_job("drive")["stats"]["trashed"] == 1
    assert not (root / "Family/Johanna/Laborwerte.pdf").exists()


def test_drive_names_that_meet_after_trimming_stay_apart(env, tmp_path):
    env.sign_in()
    root = tmp_path / "drive"
    env.provider.files = {"a/x.txt": b"plain", "a /x.txt": b"spaced", "b/y.txt": b"lower", "b/Y.TXT": b"upper"}
    assert env.svc.run_job("drive")["stats"]["downloaded"] == 4
    assert (root / "a/x.txt").read_bytes() == b"plain"  # the unchanged name keeps its place
    assert (root / "a/x (2).txt").read_bytes() == b"spaced"
    assert sorted(p.read_bytes() for p in (root / "b").iterdir()) == [b"lower", b"upper"]  # DSM ignores case
    again = env.svc.run_job("drive")["stats"]
    assert (again["skipped"], again["downloaded"], again["updated"]) == (4, 0, 0)


def test_drive_file_recorded_under_its_untrimmed_name_is_taken_over(env, tmp_path):
    """State written before names were trimmed: the file DSM renamed in the meantime is
    not loaded again, and a later deletion in iCloud still finds it."""
    env.sign_in()
    root = tmp_path / "drive"
    env.provider.files = {"Johanna /x.pdf": b"pdf"}
    env.svc.run_job("drive")
    item = env.svc.state.items("drive")["Johanna /x.pdf"]
    env.svc.state.put_item("drive", "Johanna /x.pdf", item["etag"], "Johanna /x.pdf", item["size"])
    stats = env.svc.run_job("drive")["stats"]
    assert (stats["skipped"], stats["downloaded"], stats["updated"]) == (1, 0, 0)
    assert env.svc.state.items("drive")["Johanna /x.pdf"]["path"] == "Johanna/x.pdf"
    env.provider.files = {"other.txt": b"o"}
    assert env.svc.run_job("drive", allow_deletes=True)["stats"]["trashed"] == 1
    assert not (root / "Johanna/x.pdf").exists()


def test_drive_delete_brake_stops_run_without_changes(env, tmp_path):
    env.sign_in()
    env.provider.files = {f"doc{i:03d}.txt": b"x" for i in range(100)}
    env.svc.run_job("drive")
    env.provider.files = {}  # e.g. Apple returns an empty listing
    run = env.svc.run_job("drive")
    assert run["status"] == "blocked"
    assert len(files(tmp_path / "drive")) == 100
    assert env.events() == ["delete_brake"]
    forced = env.svc.run_job("drive", allow_deletes=True)
    assert forced["status"] == "ok" and forced["stats"]["trashed"] == 100


def test_remote_paths_cannot_escape_target(env, tmp_path):
    for bad in ("../evil.txt", "/etc/passwd", "a/../../b"):
        with pytest.raises(ProviderError):
            safe_join(tmp_path, bad)
    env.sign_in()
    env.provider.iter_drive_files = lambda *_: iter(
        [RemoteFile("../evil.txt", 1, datetime.now(timezone.utc), "e", handle="Notizen.txt")])
    assert env.svc.run_job("drive")["status"] == "failed"
    assert not (tmp_path / "evil.txt").exists()


# --- scheduler / watchdog ---------------------------------------------------
def test_scheduler_runs_due_jobs_and_pauses_without_auth(env):
    env.svc.tick()  # not signed in: nothing runs, one auth alert
    assert env.state.runs() == []
    assert env.events() == ["auth_required"]
    env.sign_in()
    env.svc.tick()
    assert {r["job"] for r in env.state.runs()} == {"fotos", "drive"}
    env.svc.tick()
    assert len(env.state.runs()) == 2  # not due again yet


def test_scheduler_does_not_hammer_apple_while_signed_out(env):
    probes = []
    original = env.provider.probe
    env.provider.probe = lambda: (probes.append(1), original())[1]
    for _ in range(6):
        env.svc.tick()
    assert len(probes) == 1  # next probe only after auth.check_interval_minutes
    env.clock.advance(minutes=61)
    env.svc.tick()
    assert len(probes) == 2


def test_watchdog_reports_silently_stale_job(env):
    env.svc.tick()
    env.sent.clear()
    env.clock.advance(hours=49)
    env.svc.tick()
    assert env.events().count("job_stale") == 2  # both jobs, default limit 48 h
    env.svc.tick()
    assert env.events().count("job_stale") == 2  # throttled


def test_missing_volume_is_an_error_and_nothing_is_created(env, tmp_path):
    env.sign_in()
    env.svc.jobs["drive"].target = tmp_path / "volume-not-mounted" / "share" / "Drive"
    run = env.svc.run_job("drive")
    assert run["status"] == "failed" and "existiert nicht" in run["error"]
    assert not (tmp_path / "volume-not-mounted").exists()
    assert env.events() == ["sync_failed"]


def test_live_progress_is_visible_while_a_job_runs(env):
    import threading

    env.sign_in()
    started, release = threading.Event(), threading.Event()
    original = env.provider.download_photo

    def slow(photo, dest, live_video=False):
        started.set()
        release.wait(5)
        original(photo, dest, live_video)

    env.provider.download_photo = slow
    t = env.svc.start_job("fotos")
    started.wait(5)
    job = next(j for j in env.svc.status()["jobs"] if j["name"] == "fotos")
    assert job["running"] and job["progress"]["seen"] == 1
    from snugport.service import JobBusy
    with pytest.raises(JobBusy):
        env.svc.start_job("fotos")
    release.set()
    t.join(10)
    job = next(j for j in env.svc.status()["jobs"] if j["name"] == "fotos")
    assert not job["running"] and job["progress"] is None and job["last_run"]["status"] == "ok"


def test_run_left_running_by_a_killed_process_is_marked_interrupted(tmp_path):
    from snugport.state import State

    db = tmp_path / "h.db"
    first = State(db)
    first.start_run("fotos")
    first.close()  # the process dies mid-run
    again = State(db)
    assert again.runs()[0]["status"] == "interrupted" and again.runs()[0]["finished"]


def test_recent_takes_the_newest_photos_although_icloud_lists_oldest_first(env, tmp_path):
    """Found on the real NAS: 'recent: 20' fetched the 20 oldest photos."""
    env.sign_in()
    assert next(env.provider.iter_photos(None, None)).filename == "IMG_1000.HEIC"  # oldest first by default
    env.svc.jobs["fotos"].recent = 3
    env.svc.run_job("fotos")
    got = {p.name for p in (tmp_path / "photos").rglob("*") if p.is_file()}
    assert got == {"IMG_1023.HEIC", "IMG_1022.HEIC", "IMG_1021.HEIC"}


# --- photo versions (like icloudpd --size) ------------------------------------
def names(root, prefix):
    return sorted(p.name for p in root.rglob(prefix + "*") if p.is_file())


def test_default_downloads_only_originals(env, tmp_path):
    env.sign_in()
    env.svc.run_job("fotos")
    assert names(tmp_path / "photos", "IMG_1002") == ["IMG_1002.HEIC"]
    assert names(tmp_path / "photos", "IMG_1003") == ["IMG_1003.HEIC"]
    assert (tmp_path / "photos/2026/01/IMG_1002.HEIC").stat().st_size == 2050  # the original, not the edit


def test_original_and_adjusted_side_by_side(env, tmp_path):
    env.sign_in()
    env.svc.jobs["fotos"].versions = ["original", "adjusted"]
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["downloaded"] == 29  # 28 + one edited photo
    assert names(tmp_path / "photos", "IMG_1002") == ["IMG_1002-adjusted.HEIC", "IMG_1002.HEIC"]
    assert (tmp_path / "photos/2026/01/IMG_1002-adjusted.HEIC").stat().st_size == 1500
    assert env.svc.run_job("fotos")["stats"]["downloaded"] == 0


def test_adjusted_only_takes_the_edit_and_falls_back_to_the_original(env, tmp_path):
    env.sign_in()
    env.svc.jobs["fotos"].versions = ["adjusted"]
    assert env.svc.run_job("fotos")["stats"]["downloaded"] == 28
    edited = tmp_path / "photos/2026/01/IMG_1002.HEIC"
    assert names(tmp_path / "photos", "IMG_1002") == ["IMG_1002.HEIC"] and edited.stat().st_size == 1500
    assert (tmp_path / "photos/2026/01/IMG_1001.HEIC").stat().st_size == 2049  # unedited -> original


def test_photo_edited_later_is_picked_up_without_losing_the_original(env, tmp_path):
    from snugport.providers.base import PhotoVersion

    env.sign_in()
    env.svc.jobs["fotos"].versions = ["adjusted"]
    env.svc.run_job("fotos")
    env.provider.photos[1].extra["adjusted"] = PhotoVersion("IMG_1001.HEIC", 1234, "adj-1")  # edited on the phone
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["downloaded"] == 1
    assert names(tmp_path / "photos", "IMG_1001") == ["IMG_1001-adjusted.HEIC", "IMG_1001.HEIC"]
    env.provider.photos[1].extra["adjusted"] = PhotoVersion("IMG_1001.HEIC", 1300, "adj-1b")  # edited again
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["downloaded"], stats["updated"]) == (0, 1)
    assert (tmp_path / "photos/2026/01/IMG_1001-adjusted.HEIC").stat().st_size == 1300


def test_raw_alternative(env, tmp_path):
    env.sign_in()
    env.svc.jobs["fotos"].versions = ["original", "alternative"]
    env.svc.run_job("fotos")
    assert names(tmp_path / "photos", "IMG_1003") == ["IMG_1003.DNG", "IMG_1003.HEIC"]


# --- photos: what happens when a photo is deleted in iCloud -------------------
def test_photos_trash_mode_moves_deleted_photos_with_their_live_video(env, tmp_path):
    env.sign_in()
    job = env.svc.jobs["fotos"]
    job.on_remote_delete = "trash"
    env.svc.run_job("fotos")
    env.provider.photos = [p for p in env.provider.photos if p.id != "asset-0000"]  # a Live Photo
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["trashed"], stats["deleted"]) == (2, 0)
    assert names(tmp_path / "photos/2026", "IMG_1000") == []
    # in the trash with an ending that keeps them out of a photo gallery
    assert names(tmp_path / "photos/.snugport-trash", "IMG_1000") == ["IMG_1000.HEIC.trashed", "IMG_1000.MOV.trashed"]
    assert env.svc.run_job("fotos")["stats"]["trashed"] == 0


def test_photos_delete_mode_removes_but_never_destroys_a_locally_changed_file(env, tmp_path):
    env.sign_in()
    env.svc.jobs["fotos"].on_remote_delete = "delete"
    env.svc.run_job("fotos")
    changed = tmp_path / "photos/2026/01/IMG_1001.HEIC"
    changed.write_bytes(b"edited on the NAS")
    env.provider.photos = [p for p in env.provider.photos if p.id not in ("asset-0001", "asset-0002")]
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["deleted"], stats["trashed"]) == (1, 1)
    assert not (tmp_path / "photos/2026/01/IMG_1002.HEIC").exists()
    assert not changed.exists()
    saved = list((tmp_path / "photos/.snugport-trash").rglob("IMG_1001.HEIC.trashed"))
    assert len(saved) == 1 and saved[0].read_bytes() == b"edited on the NAS"


def test_photos_delete_brake_and_filters_do_not_look_like_deletions(env, tmp_path):
    env.sign_in()
    job = env.svc.jobs["fotos"]
    job.on_remote_delete = "delete"
    env.svc.run_job("fotos")
    # turning videos off later must not delete the videos already downloaded
    job.include_videos = False
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["deleted"], stats["trashed"]) == (0, 0)
    assert len(names(tmp_path / "photos", "IMG_")) == 28
    # an empty answer from Apple trips the brake instead of wiping the archive
    env.provider.photos = []
    run = env.svc.run_job("fotos")
    assert run["status"] == "blocked" and len(names(tmp_path / "photos", "IMG_")) == 28
    assert env.svc.run_job("fotos", allow_deletes=True)["stats"]["deleted"] == 28


def test_drive_delete_mode(env, tmp_path):
    env.sign_in()
    env.svc.jobs["drive"].on_remote_delete = "delete"
    env.svc.run_job("drive")
    del env.provider.files["Notizen.txt"]
    assert env.svc.run_job("drive")["stats"]["deleted"] == 1
    assert not (tmp_path / "drive/Notizen.txt").exists() and not (tmp_path / "drive/.snugport-trash").exists()


def test_keep_mode_is_the_default_for_photos(env):
    assert env.svc.jobs["fotos"].on_remote_delete == "keep"


# --- routine notifications -----------------------------------------------------
def test_start_and_summary_are_opt_in(env):
    env.sign_in()
    env.svc.run_job("drive")
    assert env.events() == []  # by default an account reports problems only


def test_start_and_summary_for_every_real_run(tmp_path):
    from conftest import Env

    env = Env(tmp_path, accounts=[{"name": "home", "apple_id": "demo@example.com", "provider": "fake", "notify": ["*"]}])
    env.sign_in()
    env.svc.run_job("drive", dry_run=True)
    assert env.events() == []  # test runs stay quiet
    env.svc.run_job("drive")
    assert env.events() == ["sync_started", "sync_summary"]
    start, summary = env.sent
    assert "drive" in start["title"] and "home" in start["message"]
    assert start["message"] == "Drive · Konto home" and str(env.svc.jobs["drive"].target) not in start["message"]
    assert summary["message"] == "4 neu · 57 B · 0 s"  # short enough for a push: only what is not zero
    env.sent.clear()
    env.provider.fail_downloads = True
    env.provider.files["neu.txt"] = b"x"
    env.svc.run_job("drive")
    assert env.events() == ["sync_started", "sync_failed"]


def test_account_can_pick_single_events_and_a_channel_can_narrow_them(tmp_path):
    from conftest import Env

    account = {"name": "home", "apple_id": "demo@example.com", "provider": "fake", "notify": ["sync_summary", "sync_failed"]}
    env = Env(tmp_path, accounts=[account])
    env.sign_in()
    env.svc.run_job("fotos")
    assert env.events() == ["sync_summary"]  # no "started", although the channel would deliver it
    (tmp_path / "b").mkdir()
    narrow = Env(tmp_path / "b", accounts=[account],
                 notifications=[{"type": "webhook", "url": "http://hook.test/", "events": ["sync_failed"]}])
    narrow.sign_in()
    narrow.svc.run_job("fotos")
    assert narrow.events() == []


def test_each_account_decides_what_it_reports(tmp_path):
    from snugport.config import Config
    from snugport.providers.fake import FakeProvider
    from snugport.service import Service
    from snugport.state import State
    import httpx, json
    from snugport.notify import Notifier

    cfg = Config.model_validate({
        "data_dir": str(tmp_path / "data"),
        "accounts": [{"name": "home", "apple_id": "b@example.com", "provider": "fake", "notify": ["*"]},
                     {"name": "anna", "apple_id": "a@example.com", "provider": "fake", "notify": []}],
        "drive": [{"name": "home-drive", "account": "home", "target": str(tmp_path / "home")},
                  {"name": "anna-drive", "account": "anna", "target": str(tmp_path / "anna")}],
        "notifications": [{"type": "webhook", "url": "http://hook.test/"}],
    })
    sent = []
    state = State(":memory:")
    http = httpx.Client(transport=httpx.MockTransport(lambda r: (sent.append(json.loads(r.content)["title"]), httpx.Response(200))[1]))
    svc = Service(cfg, state, {"home": FakeProvider(), "anna": FakeProvider()}, Notifier(cfg.notifications, state, http=http))
    for name in ("home", "anna"):
        svc.auth[name].login("demo")
        svc.auth[name].submit_2fa("123456")
    sent.clear()
    svc.run_job("home-drive")
    svc.run_job("anna-drive")
    assert sent == ["Sync gestartet: home-drive", "Sync erfolgreich: home-drive"]


# --- schedule per account ---------------------------------------------------------
def test_jobs_follow_their_account_schedule_unless_they_set_their_own(tmp_path):
    from conftest import Env

    env = Env(tmp_path, accounts=[{"name": "home", "apple_id": "demo@example.com", "provider": "fake", "interval_minutes": 120}],
              drive=[{"name": "drive", "account": "home", "target": str(tmp_path / "drive"), "interval_minutes": 30}])
    env.sign_in()
    env.svc.tick()
    assert len(env.state.runs()) == 2
    st = {j["name"]: j["schedule"] for j in env.svc.status()["jobs"]}
    assert st == {"fotos": "alle 2 h", "drive": "alle 30 min"}
    env.clock.advance(minutes=31)
    env.svc.tick()
    assert [r["job"] for r in env.state.runs()].count("drive") == 2 and len(env.state.runs()) == 3
    env.clock.advance(minutes=90)  # 121 min after the first run
    env.svc.tick()
    assert [r["job"] for r in env.state.runs()].count("fotos") == 2


def test_daily_schedule_runs_once_a_day_at_the_given_local_time(tmp_path):
    from conftest import Env

    env = Env(tmp_path, accounts=[{"name": "home", "apple_id": "demo@example.com", "provider": "fake", "daily_at": "02:30"}])
    env.sign_in()
    start = env.clock.now.astimezone()
    env.svc.tick()  # first start runs right away
    assert len(env.state.runs()) == 2
    assert env.svc.status()["jobs"][0]["schedule"] == "täglich um 02:30"
    due = env.svc.next_due("fotos").astimezone()
    assert (due.hour, due.minute) == (2, 30) and start < due <= start + timedelta(days=1)
    env.clock.now = due - timedelta(minutes=1)
    env.svc.tick()
    assert len(env.state.runs()) == 2
    env.clock.now = due + timedelta(minutes=1)
    env.svc.tick()
    assert len(env.state.runs()) == 4
    nxt = env.svc.next_due("fotos").astimezone()
    assert (nxt.hour, nxt.minute) == (2, 30) and nxt.date() == (due + timedelta(days=1)).date()


def test_a_failed_run_waits_for_the_next_regular_time(tmp_path):
    """No retry of its own: the failure is reported, and the schedule stays what the settings say."""
    from conftest import Env

    env = Env(tmp_path, accounts=[{"name": "home", "apple_id": "demo@example.com", "provider": "fake", "daily_at": "02:30"}])
    env.sign_in()
    env.provider.fail_downloads = True
    assert env.svc.run_job("fotos")["status"] == "failed"
    started = datetime.fromisoformat(env.state.last_run("fotos")["started"]).astimezone()
    due = env.svc.next_due("fotos").astimezone()
    assert (due.hour, due.minute) == (2, 30) and started < due <= started + timedelta(days=1)
    env.clock.advance(minutes=45)
    env.svc.tick()
    assert [r["job"] for r in env.state.runs()].count("fotos") == 1  # not started again in between


def test_a_failed_run_at_an_interval_is_not_brought_forward(tmp_path):
    from conftest import Env

    env = Env(tmp_path, accounts=[{"name": "home", "apple_id": "demo@example.com", "provider": "fake", "interval_minutes": 120}])
    env.sign_in()
    env.provider.fail_downloads = True
    env.svc.run_job("fotos")
    started = datetime.fromisoformat(env.state.last_run("fotos")["started"])
    assert env.svc.next_due("fotos") == started + timedelta(minutes=120)


def test_a_job_can_have_a_time_of_day_of_its_own(tmp_path):
    from conftest import Env

    env = Env(tmp_path, accounts=[{"name": "home", "apple_id": "demo@example.com", "provider": "fake", "interval_minutes": 120}],
              drive=[{"name": "drive", "account": "home", "target": str(tmp_path / "drive"), "daily_at": "04:15"}])
    env.sign_in()
    env.svc.tick()
    jobs = {j["name"]: j["schedule"] for j in env.svc.status()["jobs"]}
    assert jobs == {"fotos": "alle 2 h", "drive": "täglich um 04:15"}
    due = env.svc.next_due("drive").astimezone()
    assert (due.hour, due.minute) == (4, 15)
    env.clock.now = due - timedelta(minutes=1)
    env.svc.tick()
    assert [r["job"] for r in env.state.runs()].count("drive") == 1
    env.clock.now = due + timedelta(minutes=1)
    env.svc.tick()
    assert [r["job"] for r in env.state.runs()].count("drive") == 2


def test_a_job_interval_overrides_the_time_of_day_of_its_account(tmp_path):
    from conftest import Env

    env = Env(tmp_path, accounts=[{"name": "home", "apple_id": "demo@example.com", "provider": "fake", "daily_at": "02:30"}],
              drive=[{"name": "drive", "account": "home", "target": str(tmp_path / "drive"), "interval_minutes": 30}])
    env.sign_in()
    env.svc.run_job("drive")
    started = datetime.fromisoformat(env.state.last_run("drive")["started"])
    assert env.svc.status()["jobs"][1]["schedule"] == "alle 30 min" and env.svc.next_due("drive") == started + timedelta(minutes=30)


def test_a_job_cannot_have_an_interval_and_a_time_of_day():
    import pytest
    from pydantic import ValidationError

    from snugport.config import parse_config

    base = "accounts:\n  - {name: a, apple_id: b}\ndrive:\n  - {name: d, account: a, target: /tmp/d, "
    with pytest.raises(ValidationError, match="not both"):
        parse_config(base + "interval_minutes: 30, daily_at: \"04:15\"}\n")
    assert parse_config(base + "daily_at: 4:15}\n".replace("4:15", "04:15")).jobs[0].daily_at == "04:15"
    assert parse_config(base + "daily_at: 13:15}\n").jobs[0].daily_at == "13:15"  # YAML's base-60 number


def test_email_channel_sends_a_proper_message(tmp_path, monkeypatch):
    import smtplib

    from snugport.config import NotifyChannel
    from snugport.notify import Notifier
    from snugport.state import State

    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def starttls(self):
            sent.append(("starttls",))

        def login(self, user, password):
            sent.append(("login", user, password))

        def send_message(self, msg):
            sent.append(("message", msg["Subject"], msg["From"], msg["To"], msg.get_content().strip()))

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    ch = NotifyChannel(type="email", host="smtp.example.com", port=587, username="nas@example.com",
                       password="pw", to="me@example.com")
    assert Notifier([ch], State(":memory:")).send("auth_required", "Anmeldung nötig", "Bitte Code eingeben")[0].ok
    assert sent == [("connect", "smtp.example.com", 587), ("starttls",), ("login", "nas@example.com", "pw"),
                    ("message", "[Snugport] Anmeldung nötig", "nas@example.com", "me@example.com",
                     "Bitte Code eingeben")]


# --- several Apple accounts ------------------------------------------------------
def test_two_accounts_sync_independently_into_their_own_folders(tmp_path):
    from snugport.config import Config
    from snugport.providers.fake import FakeProvider
    from snugport.service import Service
    from snugport.state import State

    cfg = Config.model_validate({
        "data_dir": str(tmp_path / "data"),
        "accounts": [{"name": "home", "apple_id": "home@example.com", "provider": "fake"},
                     {"name": "anna", "apple_id": "anna@example.com", "provider": "fake"}],
        "photos": [{"name": "home-fotos", "account": "home", "target": str(tmp_path / "home")},
                   {"name": "anna-fotos", "account": "anna", "target": str(tmp_path / "anna")}],
    })
    providers = {"home": FakeProvider("home@example.com", photos=5), "anna": FakeProvider("anna@example.com", photos=3)}
    svc = Service(cfg, State(":memory:"), providers)
    for name in ("home", "anna"):
        svc.auth[name].login("demo")
        svc.auth[name].submit_2fa("123456")
    providers["anna"].expire()  # one account losing its session must not stop the other
    svc.auth["anna"].check()
    svc.tick()
    runs = {r["job"]: r["status"] for r in svc.state.runs()}
    assert runs == {"home-fotos": "ok"}
    assert len([p for p in (tmp_path / "home").rglob("*.HEIC")]) + len([p for p in (tmp_path / "home").rglob("*.MOV")]) == 6
    assert not (tmp_path / "anna").exists()
    st = svc.status()
    assert {a["name"]: a["state"] for a in st["accounts"]} == {"home": "ok", "anna": "needs_2fa"}
    assert st["problems"] == ["anna"]
    svc.auth["anna"].submit_2fa("123456")
    svc.tick()
    assert len(list((tmp_path / "anna").rglob("*.HEIC"))) == 3


# --- drive: changes in iCloud replace the local copy ----------------------------
def test_changed_drive_file_replaces_local_copy_even_with_same_size_and_time(env, tmp_path):
    """Apple's change tag catches an edit that keeps size and timestamp."""
    from snugport.providers.base import RemoteFile

    env.sign_in()
    stamp = datetime(2026, 6, 1, tzinfo=timezone.utc)
    tag = {"v": "tag-1"}
    body = {"v": b"AAAA"}
    env.provider.iter_drive_files = lambda *_: iter([RemoteFile("a.txt", 4, stamp, f"4-{stamp.timestamp():.0f}|{tag['v']}", handle="a")])
    env.provider.download_drive_file = lambda f, dest: dest.write_bytes(body["v"])
    assert env.svc.run_job("drive")["stats"]["downloaded"] == 1
    assert env.svc.run_job("drive")["stats"]["skipped"] == 1
    tag["v"], body["v"] = "tag-2", b"BBBB"  # same size, same timestamp
    assert env.svc.run_job("drive")["stats"]["updated"] == 1
    assert (tmp_path / "drive/a.txt").read_bytes() == b"BBBB"


def test_state_recorded_before_change_tags_is_upgraded_not_redownloaded(env, tmp_path):
    from snugport.providers.base import RemoteFile

    env.sign_in()
    stamp = datetime(2026, 6, 1, tzinfo=timezone.utc)
    old = f"4-{stamp.timestamp():.0f}"
    env.provider.download_drive_file = lambda f, dest: dest.write_bytes(b"AAAA")
    env.provider.iter_drive_files = lambda *_: iter([RemoteFile("a.txt", 4, stamp, old, handle="a")])
    env.svc.run_job("drive")
    env.provider.iter_drive_files = lambda *_: iter([RemoteFile("a.txt", 4, stamp, old + "|tag-1", handle="a")])
    stats = env.svc.run_job("drive")["stats"]
    assert (stats["skipped"], stats["updated"]) == (1, 0)
    assert env.state.item("drive", "a.txt")["etag"] == old + "|tag-1"


def test_locally_edited_drive_file_is_saved_before_icloud_replaces_it(env, tmp_path):
    env.sign_in()
    env.svc.run_job("drive")
    local = tmp_path / "drive/Notizen.txt"
    local.write_bytes(b"auf dem NAS bearbeitet")
    env.provider.files["Notizen.txt"] = b"in iCloud bearbeitet\n"
    stats = env.svc.run_job("drive")["stats"]
    assert (stats["updated"], stats["trashed"]) == (1, 1)
    assert local.read_bytes() == b"in iCloud bearbeitet\n"
    saved = list((tmp_path / "drive/.snugport-trash").rglob("Notizen.txt"))
    assert len(saved) == 1 and saved[0].read_bytes() == b"auf dem NAS bearbeitet"
    assert env.state.item("drive", "Notizen.txt")["size"] == 21


# --- taking over folders written by icloudpd and rclone --------------------------
def test_icloudpd_folder_is_taken_over_without_downloading_again(env, tmp_path):
    """--size adjusted --size original, {:%Y/%m}, --live-photo-mov-filename-policy suffix, --set-exif-datetime"""
    env.sign_in()
    job = env.svc.jobs["fotos"]
    job.versions, job.live_photo_mov_name = ["original", "adjusted"], "suffix"
    root = tmp_path / "photos"
    for p in env.provider.photos:
        c = p.created.astimezone()
        folder = root / f"{c.year:04d}" / f"{c.month:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / p.filename).write_bytes(b"o" * p.size)
        if p.live_video_size:
            (folder / (p.filename.replace(".HEIC", "_HEVC.MOV"))).write_bytes(b"v" * p.live_video_size)
        if "adjusted" in p.extra:
            (folder / "IMG_1002-adjusted.HEIC").write_bytes(b"a" * p.extra["adjusted"].size)
    before = {f: f.stat().st_mtime_ns for f in root.rglob("*") if f.is_file()}
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["downloaded"], stats["adopted"], stats["failed"]) == (0, 29, 0)
    assert {f: f.stat().st_mtime_ns for f in root.rglob("*") if f.is_file()} == before  # nothing touched
    assert env.svc.run_job("fotos")["stats"]["skipped"] == 29


def test_jpeg_grown_by_icloudpd_exif_date_is_still_recognised(env, tmp_path):
    env.sign_in()
    photo = env.provider.photos[1]
    photo.filename, photo.size = "WhatsApp.JPG", 180_000
    target = tmp_path / "photos/2026/01/WhatsApp.JPG"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x" * (photo.size + 180))  # original plus an EXIF date block
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["adopted"] == 1 and target.stat().st_size == photo.size + 180
    assert [f.name for f in target.parent.glob("WhatsApp*")] == ["WhatsApp.JPG"]
    # a clearly different file of that name is not mistaken for it
    other = env.provider.photos[4]
    other.filename, other.size = "Anders.JPG", 200_000
    clash = tmp_path / "photos/2026/02/Anders.JPG"
    clash.write_bytes(b"y" * (other.size + 50_000))
    env.svc.jobs["fotos"].redownload_missing = False
    env.state.delete_item("fotos", other.id)
    assert env.svc.run_job("fotos")["stats"]["downloaded"] == 1
    assert clash.stat().st_size == other.size + 50_000 and len(list(clash.parent.glob("Anders*"))) == 2


def test_two_different_small_files_of_the_same_name_are_never_merged(env, tmp_path):
    """Found by fuzzing: a 757-byte photo adopted a 3212-byte file of the same name."""
    env.sign_in()
    photo = env.provider.photos[1]
    photo.filename, photo.size, photo.live_video_size = "IMG_0001.JPG", 757, None
    other = tmp_path / "photos/2026/01/IMG_0001.JPG"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"z" * 3212)
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["adopted"] == 0
    assert other.read_bytes() == b"z" * 3212 and len(list(other.parent.glob("IMG_0001*"))) == 2


def test_icloudpd_name_for_a_second_photo_of_the_same_name_is_recognised(env, tmp_path):
    env.sign_in()
    p0, p1 = env.provider.photos[0], env.provider.photos[1]
    p1.filename, p1.created = p0.filename, p0.created
    folder = tmp_path / "photos/2026/01"
    folder.mkdir(parents=True)
    (folder / "IMG_1000.HEIC").write_bytes(b"a" * p0.size)
    (folder / f"IMG_1000-{p1.size}.HEIC").write_bytes(b"b" * p1.size)  # icloudpd: name-size-dedup-with-suffix
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["adopted"] == 2
    assert sorted(f.name for f in folder.glob("IMG_1000*.HEIC")) == ["IMG_1000-2049.HEIC", "IMG_1000.HEIC"]


def test_rclone_folder_is_taken_over_and_differing_files_are_kept_in_the_trash(env, tmp_path):
    env.sign_in()
    root = tmp_path / "drive"
    (root / "Dokumente/Steuer").mkdir(parents=True)
    (root / "Dokumente/Vertrag.pdf").write_bytes(b"%PDF-demo-contract")      # identical copy from rclone
    (root / "Dokumente/Steuer/2025.pdf").write_bytes(b"half a transfer")     # differs
    (root / "nur-lokal.txt").write_bytes(b"deleted in iCloud long ago")       # rclone copy never deletes
    stats = env.svc.run_job("drive")["stats"]
    assert (stats["adopted"], stats["downloaded"], stats["trashed"]) == (1, 3, 1)
    assert (root / "Dokumente/Steuer/2025.pdf").read_bytes() == b"%PDF-demo-tax-2025"
    assert [f.read_bytes() for f in (root / ".snugport-trash").rglob("2025.pdf")] == [b"half a transfer"]
    assert (root / "nur-lokal.txt").exists()  # files Snugport never tracked are left alone
    env.svc.jobs["drive"].on_remote_delete = "delete"
    env.svc.run_job("drive")
    assert (root / "nur-lokal.txt").exists()


def test_a_folder_of_unreadable_files_does_not_stop_the_whole_run(env, tmp_path):
    """Like the bundle and shared files rclone kept failing on."""
    env.sign_in()
    env.provider.files = {f"Pigment/Bild{i:02d}.pigment": b"x" for i in range(12)} | {"gut.txt": b"ok"}
    original = env.provider.download_drive_file

    def flaky(f, dest):
        if f.path.startswith("Pigment/"):
            raise ProviderError("403 Forbidden")
        original(f, dest)

    env.provider.download_drive_file = flaky
    run = env.svc.run_job("drive")
    assert run["status"] == "partial" and run["stats"]["failed"] == 12 and run["stats"]["downloaded"] == 1
    assert (tmp_path / "drive/gut.txt").exists()
    # the next run tries the failed ones again
    env.provider.download_drive_file = original
    assert env.svc.run_job("drive")["stats"]["downloaded"] == 12


# --- found on the real NAS: package user without rights on an existing folder ------
def test_missing_folder_rights_are_reported_clearly_and_up_front(env, tmp_path):
    import os
    if os.geteuid() == 0:
        pytest.skip("root ignores permissions")
    env.sign_in()
    target = tmp_path / "drive"
    target.mkdir()
    target.chmod(0o111)  # traverse only, e.g. a home folder the package user was not given access to
    try:
        calls = []
        env.provider.iter_drive_files = lambda *_: calls.append(1) or iter([])
        for dry in (True, False):
            run = env.svc.run_job("drive", dry_run=dry)
            assert run["status"] == "failed" and "Keine Lese- und Schreibrechte" in run["error"] and str(target) in run["error"]
        assert calls == []  # iCloud is not even asked
    finally:
        target.chmod(0o755)
    assert env.svc.run_job("drive")["status"] == "ok"


def test_test_run_says_what_would_be_loaded_by_kind_with_examples(env, tmp_path):
    env.sign_in()
    job = env.svc.jobs["fotos"]
    job.versions = ["original", "adjusted", "alternative"]
    root = tmp_path / "photos"
    for p in env.provider.photos:  # an archive that has every still, but no Live Photo videos and no edits
        c = p.created.astimezone()
        folder = root / f"{c.year:04d}" / f"{c.month:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / p.filename).write_bytes(b"o" * p.size)
    stats = env.svc.run_job("fotos", dry_run=True)["stats"]
    assert stats["plan"] == {"live": 4, "adjusted": 1, "alternative": 1} and stats["adopted"] == 24
    assert stats["plan_examples"]["live"][0].endswith("IMG_1000.MOV") and len(stats["plan_examples"]["live"]) == 4
    assert stats["plan_examples"]["adjusted"] == ["2026/01/IMG_1002-adjusted.HEIC"]
    assert env.svc.run_job("fotos")["stats"]["plan"] == {}  # real runs carry no plan
    drive = env.svc.run_job("drive", dry_run=True)["stats"]
    assert drive["plan"] == {"file": 4} and "Notizen.txt" in drive["plan_examples"]["file"]


def test_job_waiting_for_another_job_of_its_account_is_shown_as_waiting(env):
    import threading

    env.sign_in()
    started, release = threading.Event(), threading.Event()
    original = env.provider.download_photo
    env.provider.download_photo = lambda *a, **k: (started.set(), release.wait(5), original(*a, **k))[2]
    first = env.svc.start_job("fotos")
    started.wait(5)
    second = env.svc.start_job("drive")
    jobs = {j["name"]: j for j in env.svc.status()["jobs"]}
    assert jobs["fotos"]["running"] and jobs["fotos"]["progress"] is not None
    assert jobs["drive"]["running"] and jobs["drive"]["progress"] is None  # queued: shown as waiting
    assert jobs["drive"]["waiting"] and not jobs["fotos"]["waiting"]
    release.set()
    first.join(10), second.join(10)
    assert {r["job"]: r["status"] for r in env.state.runs()} == {"fotos": "ok", "drive": "ok"}


# --- cancelling ------------------------------------------------------------------
def test_running_job_can_be_cancelled_and_keeps_what_it_has(env, tmp_path):
    import threading

    env.sign_in()
    env.svc.jobs["fotos"].on_remote_delete = "delete"
    env.svc.run_job("fotos")                      # a complete archive ...
    env.provider.photos[1].etag = "changed"       # ... then one photo changes, so the next run has work
    reached, release = threading.Event(), threading.Event()
    original = env.provider.download_photo
    env.provider.download_photo = lambda *a, **k: (reached.set(), release.wait(5), original(*a, **k))[2]
    t = env.svc.start_job("fotos")
    reached.wait(5)
    assert env.svc.cancel_job("fotos") is True
    release.set()
    t.join(10)
    run = env.state.runs("fotos", 1)[0]
    assert run["status"] == "cancelled" and run["stats"]["updated"] == 1  # the file in flight was finished
    assert run["stats"]["deleted"] == 0 and len(list((tmp_path / "photos").rglob("*.HEIC"))) == 21  # nothing removed
    assert env.events() == []  # stopping on purpose is not an alarm
    assert env.svc.cancel_job("fotos") is False  # nothing running any more
    assert not env.svc.status()["jobs"][0]["running"]
    # the next run is not held back by the cancellation and finishes the work
    env.provider.download_photo = original
    assert env.svc.run_job("fotos")["status"] == "ok"


def test_waiting_job_and_test_run_can_be_cancelled(env):
    import threading

    env.sign_in()
    reached, release = threading.Event(), threading.Event()
    original = env.provider.download_photo
    env.provider.download_photo = lambda *a, **k: (reached.set(), release.wait(5), original(*a, **k))[2]
    first = env.svc.start_job("fotos")
    reached.wait(5)
    second = env.svc.start_job("drive", dry_run=True)   # queued behind the photo job
    assert env.svc.cancel_job("drive") and env.svc.cancel_job("fotos")
    release.set()
    first.join(10), second.join(10)
    assert {r["job"]: r["status"] for r in env.state.runs()} == {"fotos": "cancelled", "drive": "cancelled"}


# --- found on the real NAS: icloudpd wrote IMG_1267.PNG, iCloud calls it IMG_1267.png ---
def test_existing_file_whose_name_differs_only_in_case_is_recognised(env, tmp_path):
    env.sign_in()
    photos = env.provider.photos
    photos[1].filename, photos[4].filename = "IMG_1267.png", "Clip.MP4"
    jan, feb = tmp_path / "photos/2026/01", tmp_path / "photos/2026/02"
    jan.mkdir(parents=True), feb.mkdir(parents=True)
    (jan / "IMG_1267.PNG").write_bytes(b"p" * photos[1].size)   # icloudpd: extension from the file type
    (feb / "Clip.mp4").write_bytes(b"c" * photos[4].size)       # and videos as iCloud named them
    stats = env.svc.run_job("fotos", dry_run=True)["stats"]
    assert stats["adopted"] == 2 and "IMG_1267.png" not in str(stats["plan_examples"])
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["adopted"] == 2
    assert sorted(f.name for f in jan.glob("IMG_1267*")) == ["IMG_1267.PNG"]  # kept under its on-disk name, no twin
    assert sorted(f.name for f in feb.glob("[Cc]lip*")) == ["Clip.mp4"]
    assert env.state.item("fotos", photos[1].id)["path"] == "2026/01/IMG_1267.PNG"
    assert env.svc.run_job("fotos")["stats"]["downloaded"] == 0


def test_case_twin_with_other_content_is_not_mistaken(env, tmp_path):
    env.sign_in()
    photo = env.provider.photos[1]
    photo.filename = "Scan.jpg"
    jan = tmp_path / "photos/2026/01"
    jan.mkdir(parents=True)
    (jan / "Scan.JPG").write_bytes(b"x" * (photo.size + 90_000))  # another picture
    env.svc.run_job("fotos")
    assert len(list(jan.glob("Scan*"))) + len(list(jan.glob("scan*"))) >= 2
    assert (jan / "Scan.JPG").stat().st_size == photo.size + 90_000


# --- found on the real NAS: two photos of the same name in a folder that does not exist yet ---
@pytest.mark.parametrize("dry_run", [True, False])
def test_two_new_photos_with_the_same_name_in_one_folder(env, tmp_path, dry_run):
    env.sign_in()
    p0, p1, p2 = env.provider.photos[:3]
    for p in (p1, p2):
        p.filename, p.created, p.live_video_size = "IMAG0001.JPG", p0.created, None
    run = env.svc.run_job("fotos", dry_run=dry_run)
    assert run["status"] == "ok", run["error"]
    names = sorted(f.name for f in (tmp_path / "photos").rglob("IMAG0001*"))
    if dry_run:
        assert names == [] and run["stats"]["plan"]["original"] == 24
        planned = [e for e in run["stats"]["plan_examples"]["original"] if "IMAG0001" in e]
        assert len(planned) == 2 and planned[0] != planned[1]
    else:
        assert len(names) == 2 and "IMAG0001.JPG" in names  # the second one gets a distinguishing suffix


def test_failed_download_does_not_break_the_next_photo_of_the_same_name(env, tmp_path):
    env.sign_in()
    p0, p1, p2 = env.provider.photos[:3]
    for p in (p1, p2):
        p.filename, p.created, p.live_video_size = "IMAG0001.JPG", p0.created, None
    original = env.provider.download_photo
    env.provider.download_photo = lambda photo, dest, **k: (_ for _ in ()).throw(ProviderError("503")) if photo.id == p1.id else original(photo, dest, **k)
    run = env.svc.run_job("fotos")
    assert run["status"] == "partial" and run["stats"]["failed"] == 1
    env.provider.download_photo = original
    assert env.svc.run_job("fotos")["status"] == "ok"
    assert len(list((tmp_path / "photos").rglob("IMAG0001*"))) == 2


# --- found on the real NAS: icloudpd names a Live Photo's video after the photo, not after the still's file ---
def test_live_video_of_a_still_with_size_suffix_is_recognised(env, tmp_path):
    env.sign_in()
    photos = env.provider.photos
    a, b = photos[0], photos[1]                      # two different photos called IMG_1905 in one month
    for p, size, live in ((a, 1_856_615, 3_251_066), (b, 1_639_393, 1_409_952)):
        p.filename, p.created, p.size, p.live_video_size = "IMG_1905.JPG", a.created, size, live
    folder = tmp_path / "photos/2026/01"
    folder.mkdir(parents=True)
    for name, size in (("IMG_1905.JPG", 1_856_615), ("IMG_1905.MOV", 3_251_066),
                       ("IMG_1905-1639393.JPG", 1_639_393), ("IMG_1905-1409952.MOV", 1_409_952)):
        (folder / name).write_bytes(b"x" * size)     # exactly what icloudpd left behind
    stats = env.svc.run_job("fotos", dry_run=True)["stats"]
    assert stats["adopted"] == 4 and not any("IMG_1905" in e for ex in stats["plan_examples"].values() for e in ex)
    env.svc.run_job("fotos")
    assert sorted(f.name for f in folder.glob("IMG_1905*")) == [
        "IMG_1905-1409952.MOV", "IMG_1905-1639393.JPG", "IMG_1905.JPG", "IMG_1905.MOV"]
    assert env.state.item("fotos", b.id + ":live")["path"] == "2026/01/IMG_1905-1409952.MOV"
    assert env.state.item("fotos", a.id + ":live")["path"] == "2026/01/IMG_1905.MOV"


def test_plan_examples_are_a_sample_over_the_whole_run():
    from snugport.sync.common import PLAN_EXAMPLES, new_stats, note_plan

    stats = new_stats()
    for i in range(5000):
        note_plan(stats, "original", f"{2000 + i // 250}/IMG_{i}.JPG")
    examples = stats["plan_examples"]["original"]
    assert stats["plan"]["original"] == 5000 and len(examples) == PLAN_EXAMPLES
    assert len({e.split("/")[0] for e in examples}) >= 8  # spread over many folders, not just the first


# --- found on the real NAS: the schedule started real runs while the setup was still being tested ---
def test_automatic_runs_can_be_held_and_manual_runs_still_work(env, tmp_path):
    env.sign_in()
    env.svc.set_paused(True)
    env.svc.tick()
    assert env.state.runs() == [] and env.svc.status()["paused"] is True
    assert env.svc.run_job("drive", dry_run=True)["status"] == "ok"   # test runs by hand
    assert env.svc.run_job("drive")["status"] == "ok"                  # and real runs by hand
    env.clock.advance(hours=100)
    env.svc.tick()
    assert [r["job"] for r in env.state.runs()].count("fotos") == 0
    assert env.events() == []  # no "job has not run for days" alarm while held on purpose
    env.svc.set_paused(False)
    env.svc.tick()
    assert [r["job"] for r in env.state.runs()].count("fotos") == 1


def test_hold_survives_a_restart(tmp_path):
    from snugport.config import Config
    from snugport.service import Service
    from snugport.state import State

    cfg = Config.model_validate({"data_dir": str(tmp_path), "accounts": [{"name": "a", "apple_id": "a@b", "provider": "fake"}]})
    first = Service(cfg, State(tmp_path / "h.db"))
    assert first.paused is False
    first.set_paused(True)
    first.state.close()
    assert Service(cfg, State(tmp_path / "h.db")).paused is True


def test_status_says_whether_a_running_or_waiting_job_is_a_test_run(env):
    import threading

    from snugport.service import JobBusy

    env.sign_in()
    reached, release = threading.Event(), threading.Event()
    original = env.provider.download_drive_file
    env.provider.download_drive_file = lambda *a, **k: (reached.set(), release.wait(5), original(*a, **k))[2]
    real = env.svc.start_job("drive")
    reached.wait(5)
    test = env.svc.start_job("fotos", dry_run=True)
    jobs = {j["name"]: j for j in env.svc.status()["jobs"]}
    assert jobs["drive"]["running_dry"] is False and jobs["fotos"]["running_dry"] is True
    with pytest.raises(JobBusy, match="echter Lauf"):
        env.svc.start_job("drive", dry_run=True)
    with pytest.raises(JobBusy, match="Testlauf"):
        env.svc.start_job("fotos")
    release.set()
    real.join(10), test.join(10)
    assert all(j["running_dry"] is None for j in env.svc.status()["jobs"])


# --- found on the real NAS: icloudpd's EXIF rewrite shrank IMG_0165.JPG from 68645 to 66089 bytes,
#     so it downloaded the photo again as IMG_0165-68645.JPG - which shrank the same way ---
def test_icloudpd_copy_named_with_the_icloud_size_is_recognised_whatever_its_size_on_disk(env, tmp_path):
    env.sign_in()
    photo = env.provider.photos[1]
    photo.filename, photo.size, photo.live_video_size = "IMG_0165.JPG", 68_645, None
    folder = tmp_path / "photos/2026/01"
    folder.mkdir(parents=True)
    (folder / "IMG_0165.JPG").write_bytes(b"x" * 66_089)
    (folder / "IMG_0165-68645.JPG").write_bytes(b"x" * 66_089)
    stats = env.svc.run_job("fotos", dry_run=True)["stats"]
    assert not any("IMG_0165" in e for ex in stats["plan_examples"].values() for e in ex)
    env.svc.run_job("fotos")
    assert sorted(f.name for f in folder.glob("IMG_0165*")) == ["IMG_0165-68645.JPG", "IMG_0165.JPG"]  # no third copy
    assert env.state.item("fotos", photo.id)["path"] == "2026/01/IMG_0165-68645.JPG"


def test_size_in_the_name_does_not_excuse_a_completely_different_file(env, tmp_path):
    env.sign_in()
    photo, clip = env.provider.photos[1], env.provider.photos[2]
    photo.filename, photo.size, photo.live_video_size = "IMG_0165.JPG", 68_645, None
    clip.filename, clip.size, clip.live_video_size = "IMG_0200.HEIC", 50_000, None
    folder = tmp_path / "photos/2026/01"
    folder.mkdir(parents=True)
    (folder / "IMG_0165-68645.JPG").write_bytes(b"x" * 900_000)   # far off: not that photo
    (folder / "IMG_0200-50000.HEIC").write_bytes(b"x" * 49_000)   # not a JPEG: must match exactly
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["adopted"] == 0
    assert (folder / "IMG_0165.JPG").stat().st_size == 68_645 and (folder / "IMG_0200.HEIC").stat().st_size == 50_000


# --- found on the real NAS: after every package update jobs failed with
#     "Webservice not available: ckdatabasews" until the user signed in again ---
def _restart(env):
    """A new process: same database and session on disk, nothing loaded in memory yet."""
    from snugport.service import Service

    env.provider.loaded = False
    env.svc = Service(env.cfg, env.state, {"home": env.provider}, env.notifier, env.clock)
    env.auth = env.svc.auth["home"]
    return env.svc


def test_manual_run_right_after_a_restart_loads_the_stored_session_first(env):
    env.sign_in()
    env.svc.run_job("drive")
    svc = _restart(env)
    assert svc.auth["home"].current == "ok" and not svc.auth["home"].loaded  # looks signed in, but nothing is loaded
    run = svc.run_job("fotos", dry_run=True)   # the user clicks "Testlauf" a second after the update
    assert run["status"] == "ok", run["error"]
    assert env.events() == []  # and nobody is asked for a code


def test_scheduler_loads_the_session_on_its_first_pass_after_a_restart(env):
    env.sign_in()
    env.svc.tick()
    svc = _restart(env)
    probes = []
    original = env.provider.probe
    env.provider.probe = lambda: (probes.append(1), original())[1]
    svc.tick()            # the last check was seconds ago - it still must not be skipped
    assert probes == [1] and svc.auth["home"].loaded
    svc.tick()
    assert probes == [1]  # afterwards the normal interval applies again


def test_restart_while_icloud_is_unreachable_says_so_instead_of_a_cryptic_error(env):
    env.sign_in()
    svc = _restart(env)
    env.provider.unreachable = True
    with pytest.raises(AuthRequired, match="nicht erreichbar"):
        svc.run_job("fotos")
    env.provider.unreachable = False
    assert svc.run_job("fotos")["status"] == "ok"


def test_session_really_gone_after_a_restart_is_reported_as_such(env):
    env.sign_in()
    svc = _restart(env)
    env.auth._password = None
    env.provider.expire()
    with pytest.raises(AuthRequired):
        svc.run_job("fotos")
    assert svc.auth["home"].current in ("needs_password", "needs_2fa") and env.events() == ["auth_required"]


# --- a run of hundreds of GB: throttling and sessions that drop -------------------
def test_throttling_ends_the_run_at_once_and_the_next_run_continues(env, tmp_path):
    from snugport.providers.base import Throttled

    env.sign_in()
    original, calls = env.provider.download_photo, []

    def throttled(photo, dest, **k):
        calls.append(photo.id)
        if len(calls) > 5:
            raise Throttled("Apple drosselt gerade die Zugriffe.")
        original(photo, dest, **k)

    env.provider.download_photo = throttled
    run = env.svc.run_job("fotos")
    assert run["status"] == "failed" and "drosselt" in run["error"]
    assert len(calls) == 6 and run["stats"]["downloaded"] == 5  # stopped at the first refusal, not 20 files later
    env.provider.download_photo = original
    again = env.svc.run_job("fotos")
    assert again["status"] == "ok" and again["stats"]["skipped"] == 5 and again["stats"]["downloaded"] == 23


def test_session_dropping_mid_run_is_renewed_and_the_run_carries_on(env, tmp_path):
    env.sign_in()
    env.provider.trust_valid = True      # device still trusted: a password login needs no code
    original, calls = env.provider.download_photo, []

    def flaky(photo, dest, **k):
        calls.append(1)
        if len(calls) == 8:
            env.provider.expire()         # Apple ends the web session in the middle of the run
            raise AuthRequired("Invalid global session")
        original(photo, dest, **k)

    env.provider.download_photo = flaky
    run = env.svc.run_job("fotos")
    assert run["status"] == "ok", run["error"]
    assert len([f for f in (tmp_path / "photos").rglob("*") if f.is_file()]) == 28
    assert env.events() == []  # handled silently, nobody is alarmed


def test_session_that_cannot_be_renewed_mid_run_stops_and_alerts(env):
    env.sign_in()
    env.auth._password = None
    original, calls = env.provider.download_photo, []

    def gone(photo, dest, **k):
        calls.append(1)
        if len(calls) == 3:
            env.provider.expire()
            raise AuthRequired("Invalid global session")
        original(photo, dest, **k)

    env.provider.download_photo = gone
    run = env.svc.run_job("fotos")
    assert run["status"] == "auth" and env.events() == ["auth_required"]


# --- one visible file per photo: verified on the NAS that Synology ignores "*.original" ---
def _browse(env, tmp_path, **extra):
    job = env.svc.jobs["fotos"]
    job.versions, job.one_visible_file = ["original", "adjusted", "alternative"], True
    for k, v in extra.items():
        setattr(job, k, v)
    return tmp_path / "photos"


def _names(root):
    return sorted(str(f.relative_to(root)) for f in root.rglob("*") if f.is_file())


def test_one_visible_file_per_photo_and_nothing_is_lost(env, tmp_path):
    env.sign_in()
    main = _browse(env, tmp_path)
    run = env.svc.run_job("fotos")
    assert run["status"] == "ok" and run["stats"]["downloaded"] == 30  # 24 + 4 live + 1 edit + 1 RAW
    names = _names(main)
    visible = [n for n in names if not n.endswith(".original")]
    # what a gallery shows: every photo exactly once, no "-adjusted" twins, Live videos beside their still
    assert len(visible) == 28 and not any("adjusted" in n for n in names)
    assert "2026/01/IMG_1000.HEIC" in visible and "2026/01/IMG_1000.MOV" in visible
    assert (main / "2026/01/IMG_1002.HEIC").stat().st_size == 1500   # what the Photos app shows: the edit
    # kept right beside it, hidden from the gallery: the untouched original and the RAW twin
    assert [n for n in names if n.endswith(".original")] == ["2026/01/IMG_1002.HEIC.original", "2026/02/IMG_1003.DNG.original"]
    assert (main / "2026/01/IMG_1002.HEIC.original").stat().st_size == 2050
    again = env.svc.run_job("fotos")["stats"]
    assert (again["downloaded"], again["updated"], again["skipped"]) == (0, 0, 30)


def test_photo_edited_later_swaps_places_in_the_same_folder(env, tmp_path):
    from snugport.providers.base import PhotoVersion

    env.sign_in()
    main = _browse(env, tmp_path)
    env.svc.run_job("fotos")
    assert (main / "2026/01/IMG_1001.HEIC").stat().st_size == 2049
    env.provider.photos[1].extra["adjusted"] = PhotoVersion("IMG_1001.HEIC", 1234, "adj-1")   # cropped on the phone
    plan = env.svc.run_job("fotos", dry_run=True)["stats"]
    assert plan["plan"] == {"adjusted": 1} and (main / "2026/01/IMG_1001.HEIC").stat().st_size == 2049  # a test run renames nothing
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["downloaded"], stats["hidden"]) == (1, 1)
    assert (main / "2026/01/IMG_1001.HEIC").stat().st_size == 1234            # the edit is what you browse now
    assert (main / "2026/01/IMG_1001.HEIC.original").stat().st_size == 2049   # the original is kept beside it
    assert len([n for n in _names(main) if not n.endswith(".original")]) == 28
    again = env.svc.run_job("fotos")["stats"]
    assert (again["downloaded"], again.get("hidden", 0), again["updated"]) == (0, 0, 0)


def test_trashed_photos_do_not_show_up_in_the_gallery(env, tmp_path):
    env.sign_in()
    main = _browse(env, tmp_path, on_remote_delete="trash")
    env.svc.run_job("fotos")
    env.provider.photos = [p for p in env.provider.photos if p.id != "asset-0002"]   # the edited photo
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["trashed"] == 2
    assert not list((main / "2026").rglob("IMG_1002*"))
    trashed = _names(main / ".snugport-trash")
    # Synology indexes dot-folders too, so trashed files carry an ending it ignores -
    # and the edit and its original keep distinct names
    assert [n.split("/", 1)[1] for n in trashed] == ["2026/01/IMG_1002.HEIC.original.trashed", "2026/01/IMG_1002.HEIC.trashed"]
    sizes = sorted((main / ".snugport-trash" / n).stat().st_size for n in trashed)
    assert sizes == [1500, 2050]  # both versions are really there, none overwrote the other


def test_drive_trash_keeps_plain_names(env, tmp_path):
    env.sign_in()
    env.svc.run_job("drive")
    del env.provider.files["Notizen.txt"]
    env.svc.run_job("drive")
    assert [f.name for f in (tmp_path / "drive/.snugport-trash").rglob("*") if f.is_file()] == ["Notizen.txt"]


def test_trash_never_overwrites_what_it_already_holds(env, tmp_path):
    from snugport.sync.common import remove_gone, new_stats

    env.sign_in()
    job = env.svc.jobs["drive"]
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    stats = new_stats()
    for content in (b"first", b"second"):
        (root / "a/x.txt").write_bytes(content)
        remove_gone(job, env.state, {"a/x.txt": {"path": "a/x.txt", "size": -1}}, stats, dry_run=False)
    kept = sorted(f.read_bytes() for f in (root / ".snugport-trash").rglob("*") if f.is_file())
    assert kept == [b"first", b"second"]


# --- found on the real NAS: several Live Photos all called "lp_image" got unrelated suffixes
#     for still and video (lp_image_97c79d.HEIC / lp_image_0e54bf.MOV) ---
def test_same_named_live_photos_keep_still_and_video_together(env, tmp_path):
    from snugport.providers.base import PhotoVersion

    env.sign_in()
    main = _browse(env, tmp_path)
    photos = env.provider.photos
    for i, p in enumerate(photos[:4]):   # four different received Live Photos, one of them edited
        p.filename, p.created, p.size, p.live_video_size, p.is_video = "lp_image.HEIC", photos[0].created, 500_000 + i, 800_000 + i, False
        p.extra = {}
    photos[2].extra["adjusted"] = PhotoVersion("lp_image.HEIC", 400_000, "adj")
    photos[2].extra["adjusted_live"] = PhotoVersion("lp_image.MOV", 700_000, "adjlive")
    env.svc.run_job("fotos")
    files = [f.name for f in (main / "2026/01").iterdir() if f.is_file() and f.name.startswith("lp_image")]
    stems = {}
    for f in files:
        stems.setdefault(f.split(".")[0], []).append(f[len(f.split(".")[0]):])
    assert len(stems) == 4, stems                               # four assets, four name stems
    assert "lp_image" in stems                                   # the first keeps the plain name
    for stem, endings in stems.items():
        assert ".HEIC" in endings and ".MOV" in endings, (stem, endings)   # still and video always share the stem
    edited = [s_ for s_, e in stems.items() if ".HEIC.original" in e]
    assert len(edited) == 1 and sorted(stems[edited[0]]) == [".HEIC", ".HEIC.original", ".MOV", ".MOV.original"]
    again = env.svc.run_job("fotos")["stats"]
    assert (again["downloaded"], again["updated"], again.get("hidden", 0)) == (0, 0, 0)


def test_one_visible_file_layout_survives_a_lost_database(env, tmp_path):
    """Reinstalling the package must not turn every existing file into a duplicate."""
    from snugport.service import Service
    from snugport.state import State

    env.sign_in()
    main = _browse(env, tmp_path)
    env.svc.run_job("fotos")
    before = _names(main)
    fresh = Service(env.cfg, State(":memory:"), {"home": env.provider}, env.notifier, env.clock)
    job = fresh.jobs["fotos"]
    job.versions, job.one_visible_file = ["original", "adjusted", "alternative"], True
    fresh.state.update_account("home", state="ok")
    stats = fresh.run_job("fotos")["stats"]
    assert (stats["downloaded"], stats["adopted"]) == (0, 30)
    assert _names(main) == before


# --- defaults ------------------------------------------------------------------
def _default_job(tmp_path, **extra):
    from conftest import Env

    env = Env(tmp_path, photos=[{"name": "fotos", "account": "home", "target": str(tmp_path / "photos"), **extra}])
    env.sign_in()
    return env


def test_by_default_only_what_the_photos_app_shows_is_loaded(tmp_path):
    env = _default_job(tmp_path)
    job = env.svc.jobs["fotos"]
    assert (job.versions, job.one_visible_file, job.live_photo_mov_name) == (["adjusted"], True, "original")
    stats = env.svc.run_job("fotos")["stats"]
    names = _names(tmp_path / "photos")
    assert stats["downloaded"] == 28 and len(names) == 28           # one per asset plus Live videos, nothing else
    assert not any(n.endswith(".original") for n in names)
    assert (tmp_path / "photos/2026/01/IMG_1002.HEIC").stat().st_size == 1500   # the edit
    assert (tmp_path / "photos/2026/01/IMG_1001.HEIC").stat().st_size == 2049   # unedited: the original
    assert "2026/01/IMG_1000.MOV" in names                          # Live video named like its still


def test_option_to_also_keep_originals_hidden(tmp_path):
    env = _default_job(tmp_path, versions=["adjusted", "original"])
    env.svc.run_job("fotos")
    names = _names(tmp_path / "photos")
    assert [n for n in names if n.endswith(".original")] == ["2026/01/IMG_1002.HEIC.original"]
    assert len(names) == 29


def test_option_to_also_keep_raw_twins_hidden(tmp_path):
    env = _default_job(tmp_path, versions=["adjusted", "original", "alternative"])
    env.svc.run_job("fotos")
    hidden = [n for n in _names(tmp_path / "photos") if n.endswith(".original")]
    assert hidden == ["2026/01/IMG_1002.HEIC.original", "2026/02/IMG_1003.DNG.original"]


def test_originals_option_switched_on_later_adds_only_the_missing_originals(tmp_path):
    env = _default_job(tmp_path)
    env.svc.run_job("fotos")
    env.svc.jobs["fotos"].versions = ["adjusted", "original"]
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["downloaded"], stats["skipped"]) == (1, 28)
    assert (tmp_path / "photos/2026/01/IMG_1002.HEIC.original").stat().st_size == 2050


# --- edited Live Photos: iCloud keeps a second Live video that belongs to the edit ---
def _edited_live(env, with_video=True):
    """Make IMG_1000 (a Live Photo, original video 4096 bytes) an edited one."""
    from snugport.providers.base import PhotoVersion

    photo = env.provider.photos[0]
    photo.extra["adjusted"] = PhotoVersion("IMG_1000.HEIC", 1500, "adj-0")
    if with_video:
        photo.extra["adjusted_live"] = PhotoVersion("IMG_1000.MOV", 3000, "adjlive-0")


def test_edited_live_photo_gets_the_video_that_belongs_to_the_edit(tmp_path):
    env = _default_job(tmp_path)
    _edited_live(env)
    stats = env.svc.run_job("fotos")["stats"]
    names = _names(tmp_path / "photos")
    assert stats["downloaded"] == 28 and len(names) == 28 and not any(n.endswith(".original") for n in names)
    assert (tmp_path / "photos/2026/01/IMG_1000.HEIC").stat().st_size == 1500
    assert (tmp_path / "photos/2026/01/IMG_1000.MOV").stat().st_size == 3000   # pairs with the edited still
    assert env.svc.run_job("fotos")["stats"]["downloaded"] == 0


def test_original_live_video_is_kept_hidden_when_originals_are_wanted(tmp_path):
    env = _default_job(tmp_path, versions=["adjusted", "original"])
    _edited_live(env)
    env.svc.run_job("fotos")
    main = tmp_path / "photos/2026/01"
    assert (main / "IMG_1000.MOV").stat().st_size == 3000
    assert (main / "IMG_1000.MOV.original").stat().st_size == 4096
    assert (main / "IMG_1000.HEIC.original").stat().st_size == 2048


def test_live_photo_edited_later_swaps_still_and_video(tmp_path):
    env = _default_job(tmp_path)
    env.svc.run_job("fotos")
    main = tmp_path / "photos/2026/01"
    assert (main / "IMG_1000.MOV").stat().st_size == 4096
    _edited_live(env)                        # edited on the phone after its first sync
    plan = env.svc.run_job("fotos", dry_run=True)["stats"]
    assert plan["plan"] == {"adjusted": 1, "live": 1} and (main / "IMG_1000.MOV").stat().st_size == 4096   # a test run renames nothing
    # the preview names the files as the real run will: the old ones make way
    assert plan["plan_examples"] == {"adjusted": ["2026/01/IMG_1000.HEIC"], "live": ["2026/01/IMG_1000.MOV"]}
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["downloaded"], stats["hidden"]) == (2, 2)
    assert (main / "IMG_1000.MOV").stat().st_size == 3000
    assert (main / "IMG_1000.MOV.original").stat().st_size == 4096   # already loaded, so kept rather than deleted
    again = env.svc.run_job("fotos")["stats"]
    assert (again["downloaded"], again.get("hidden", 0), again["updated"]) == (0, 0, 0)


def test_edit_that_made_a_still_of_a_live_photo_shows_no_video(tmp_path):
    """Markup (drawing on the photo) turns a Live Photo into a still: iCloud has an edited
    picture but no edited video. The Photos app shows one still; so does the folder."""
    env = _default_job(tmp_path)
    _edited_live(env, with_video=False)
    env.svc.run_job("fotos")
    assert _names(tmp_path / "photos/2026/01")[:1] == ["IMG_1000.HEIC"] and not list((tmp_path / "photos").rglob("IMG_1000.MOV*"))


def test_its_original_video_is_kept_hidden_when_originals_are_wanted(tmp_path):
    env = _default_job(tmp_path, versions=["adjusted", "original"])
    _edited_live(env, with_video=False)
    env.svc.run_job("fotos")
    main = tmp_path / "photos/2026/01"
    assert not (main / "IMG_1000.MOV").exists() and (main / "IMG_1000.MOV.original").stat().st_size == 4096


# --- Synology keeps a per-file cache in @eaDir and does not re-read a file replaced under the
# --- same name (measured on DSM 7.4.1) - unless that cache entry is gone, or the file is newer.
def _swap(tmp_path, cache_removable=True, monkeypatch=None):
    from datetime import datetime, timezone
    from snugport.sync import common

    dest = tmp_path / "2026/11/IMG_1.MOV"
    cache = dest.parent / "@eaDir" / dest.name
    cache.mkdir(parents=True)
    (cache / "SYNOINDEX_MEDIA_INFO").write_text("what Synology read from the file that was here before")
    (dest.parent / "@eaDir" / "IMG_2.MOV").mkdir()
    if not cache_removable:
        monkeypatch.setattr(common.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    taken = datetime(2026, 11, 12, 20, 56, tzinfo=timezone.utc)
    common.fetch(lambda tmp: tmp.write_bytes(b"new"), dest, 3, taken)
    return dest, cache, taken


def test_replacing_a_file_clears_what_synology_remembered_about_it(tmp_path):
    dest, cache, taken = _swap(tmp_path)
    assert dest.read_bytes() == b"new" and not cache.exists()
    assert (dest.parent / "@eaDir" / "IMG_2.MOV").is_dir()          # other files' entries stay
    assert dest.stat().st_mtime == taken.timestamp()                # the capture date as usual


def test_if_that_is_not_allowed_the_file_keeps_todays_date_so_synology_notices(tmp_path, monkeypatch):
    dest, cache, taken = _swap(tmp_path, cache_removable=False, monkeypatch=monkeypatch)
    assert dest.read_bytes() == b"new" and cache.exists()
    assert dest.stat().st_mtime > taken.timestamp() + 3600


# --- download addresses that lapsed (HTTP 410) ---------------------------------------
def test_lapsed_download_addresses_make_the_run_list_again_and_finish(env, tmp_path):
    """On a long run every download can start to answer 410, which used to end the run
    at 20 failures in a row although a restarted run carried on. The run lists again by itself."""
    env.sign_in()
    env.provider.stale_until_listing = 1  # the addresses of the first listing are no good
    run = env.svc.run_job("fotos")
    assert run["status"] == "ok" and run["error"] == ""
    assert env.provider.listings == 2
    stats = run["stats"]
    assert (stats["downloaded"], stats["failed"], stats["errors"]) == (28, 0, [])
    assert stats["seen"] == 24  # counted once, not once per listing
    assert any("410" in e["message"] and "neu aufgelistet" in e["message"] for e in env.state.events())


def test_files_loaded_before_the_new_listing_are_not_counted_as_unchanged(env):
    env.sign_in()
    late = {p.id for p in env.provider.photos[10:]}
    env.provider.stale_until_listing, env.provider.stale_ids = 1, late
    stats = env.svc.run_job("fotos")["stats"]
    assert env.provider.listings == 2 and stats["downloaded"] == 28 and stats["skipped"] == 0
    assert env.svc.run_job("fotos")["stats"]["skipped"] == 28


def test_a_single_lapsed_address_is_one_failed_file(env):
    env.sign_in()
    env.provider.stale_until_listing, env.provider.stale_ids = 99, {"asset-0001"}
    run = env.svc.run_job("fotos")
    assert run["status"] == "partial" and run["stats"]["failed"] == 1 and env.provider.listings == 1
    assert "410" in run["stats"]["errors"][0]


def test_addresses_that_stay_lapsed_end_the_run_after_two_new_listings(env):
    env.sign_in()
    env.provider.stale_until_listing = 99
    run = env.svc.run_job("fotos")
    assert run["status"] == "failed" and "410" in run["error"]
    assert env.provider.listings == 3 and run["stats"]["downloaded"] == 0


# --- what a failed run leaves behind --------------------------------------------------
def test_a_failed_run_is_written_to_the_service_log(env, caplog):
    env.sign_in()
    env.provider.fail_downloads = True
    with caplog.at_level("ERROR", logger="snugport.service"):
        env.svc.run_job("fotos")
    text = caplog.text
    assert "job fotos ended as failed" in text and "Downloads in Folge fehlgeschlagen" in text
    assert "IMG_1000.HEIC: download failed (simulated)" in text  # the first single errors, too


def test_a_failed_run_leaves_the_place_of_the_error_in_the_service_log(env, caplog):
    env.sign_in()

    def listing(*_, **__):
        try:
            raise ValueError("refused by the service")
        except ValueError as exc:
            raise ProviderError("Bad Request (400)") from exc

    env.provider.iter_photos = listing
    with caplog.at_level("ERROR", logger="snugport.service"):
        assert env.svc.run_job("fotos")["status"] == "failed"
    assert "Traceback" in caplog.text and "in listing" in caplog.text and "refused by the service" in caplog.text


def test_push_texts_are_short(env):
    from snugport.service import _fmt_duration, _summary

    assert _summary({"downloaded": 10288, "bytes": 84.2 * 1024 ** 3, "seconds": 11520, "skipped": 80273}) == \
        "10.288 neu · 84.2 GB · 3 h 12 min"
    assert _summary({"seconds": 1700}) == "Keine Änderungen · 28 min"
    assert [_fmt_duration(s) for s in (5, 59, 60, 3599, 3600)] == ["5 s", "59 s", "1 min", "1 h 0 min", "1 h 0 min"]


def test_failure_push_does_not_carry_a_whole_page(env):
    env.sign_in()
    original = env.provider.iter_drive_files

    def broken(*_):
        raise ProviderError("<html><head><title>Error</title></head><body>" + "x" * 5000 + "</body></html>")

    env.provider.iter_drive_files = broken
    env.svc.run_job("drive")
    env.provider.iter_drive_files = original
    failed = [m for m in env.sent if m["event"] == "sync_failed"][0]
    assert len(failed["message"]) <= 200 and "<" not in failed["message"]


def test_short_error_keeps_plain_text_and_strips_pages():
    from snugport.providers.base import short_error

    assert short_error("421 Invalid global session") == "421 Invalid global session"
    page = "PyiCloudAPIResponseException: <!DOCTYPE html><html><head><style>b{}</style><script>var a=1</script>" \
           "<title>Sign in</title></head><body><h1>Bad&nbsp;Gateway</h1></body></html> (502)"
    assert short_error(page) == "PyiCloudAPIResponseException: Sign in Bad\xa0Gateway (502)".replace("\xa0", " ")
    assert len(short_error("x" * 1000)) == 300 and short_error("x" * 1000).endswith("…")


# --- a capture date changed in iCloud -------------------------------------------------
from datetime import datetime, timezone  # noqa: E402


def _files(root):
    return sorted(str(f.relative_to(root)) for f in root.rglob("*") if f.is_file())


def test_a_corrected_capture_date_moves_all_files_of_the_asset(env, tmp_path):
    env.sign_in()
    root = tmp_path / "photos"
    env.svc.run_job("fotos")
    assert (root / "2026/01/IMG_1000.HEIC").exists() and (root / "2026/01/IMG_1000.MOV").exists()  # a Live Photo
    env.provider.photos[0].created = datetime(2024, 3, 10, 12, 0, tzinfo=timezone.utc)
    run = env.svc.run_job("fotos")
    assert run["status"] == "ok" and run["stats"]["moved"] == 2 and run["stats"]["downloaded"] == 0
    assert (root / "2024/03/IMG_1000.HEIC").exists() and (root / "2024/03/IMG_1000.MOV").exists()
    assert not (root / "2026/01/IMG_1000.HEIC").exists() and not (root / "2026/01/IMG_1000.MOV").exists()
    assert (root / "2024/03/IMG_1000.HEIC").stat().st_mtime == datetime(2024, 3, 10, 12, 0, tzinfo=timezone.utc).timestamp()
    assert (root / "2026/01/IMG_1001.HEIC").exists()  # the folder's other photos stay
    again = env.svc.run_job("fotos")["stats"]
    assert (again["moved"], again["downloaded"], again["skipped"]) == (0, 0, 28)


def test_a_folder_left_empty_by_a_move_is_removed_even_with_a_gallery_cache_in_it(env, tmp_path):
    env.sign_in()
    root = tmp_path / "photos"
    env.svc.run_job("fotos")
    march = root / "2026/03"
    assert len(_files(march)) == 3  # two assets, one of them a Live Photo
    (march / "@eaDir/IMG_1005.HEIC").mkdir(parents=True)
    (march / "@eaDir/IMG_1005.HEIC/SYNOINDEX_MEDIA_INFO").write_text("old")
    for i in (5, 6):
        env.provider.photos[i].created = datetime(2020, 7, 1 + i, tzinfo=timezone.utc)
    env.svc.run_job("fotos")
    assert not march.exists() and (root / "2026").is_dir()
    assert len(_files(root / "2020/07")) == 3


def test_a_date_change_within_the_same_folder_only_sets_the_file_date(env, tmp_path):
    env.sign_in()
    env.svc.run_job("fotos")
    new = datetime(2026, 1, 20, 8, 0, tzinfo=timezone.utc)
    env.provider.photos[1].created = new
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["moved"] == 0 and (tmp_path / "photos/2026/01/IMG_1001.HEIC").stat().st_mtime == new.timestamp()


def test_a_taken_name_in_the_new_folder_gives_all_files_of_the_asset_the_same_distinguisher(env, tmp_path):
    env.sign_in()
    root = tmp_path / "photos"
    env.provider.photos[12].filename = "IMG_1000.HEIC"  # another photo of the same name, in June
    env.svc.run_job("fotos")
    theirs = (root / "2026/06/IMG_1000.HEIC").read_bytes()
    env.provider.photos[0].created = datetime(2026, 6, 2, tzinfo=timezone.utc)
    assert env.svc.run_job("fotos")["stats"]["moved"] == 2
    moved = sorted(f.name for f in (root / "2026/06").iterdir() if f.name.startswith("IMG_1000_"))
    assert len(moved) == 2 and moved[0].rsplit(".", 1)[0] == moved[1].rsplit(".", 1)[0]  # still and video still pair
    assert {m.rsplit(".", 1)[1] for m in moved} == {"HEIC", "MOV"}
    assert (root / "2026/06/IMG_1000.HEIC").read_bytes() == theirs  # the other photo was not touched
    assert env.svc.run_job("fotos")["stats"]["downloaded"] == 0


def test_items_stored_before_dates_were_kept_get_the_date_noted_and_are_not_moved(env, tmp_path):
    env.sign_in()
    root = tmp_path / "photos"
    env.svc.run_job("fotos")
    env.state._exec("UPDATE items SET created = NULL")  # like an archive built by an earlier version
    env.provider.photos[0].created = datetime(2024, 3, 10, tzinfo=timezone.utc)
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["moved"] == 0 and (root / "2026/01/IMG_1000.HEIC").exists()
    assert all(it["created"] for it in env.state.items("fotos").values())
    env.provider.photos[0].created = datetime(2023, 5, 1, tzinfo=timezone.utc)  # from now on a change is seen
    assert env.svc.run_job("fotos")["stats"]["moved"] == 2
    assert (root / "2023/05/IMG_1000.HEIC").exists()


def test_a_file_deleted_before_dates_were_kept_is_loaded_again_into_the_folder_of_its_corrected_date(env, tmp_path):
    env.sign_in()
    root = tmp_path / "photos"
    env.svc.run_job("fotos")
    env.state._exec("UPDATE items SET created = NULL")
    (root / "2026/01/IMG_1001.HEIC").unlink()
    env.provider.photos[1].created = datetime(2019, 2, 3, tzinfo=timezone.utc)
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["moved"], stats["downloaded"], stats["updated"]) == (0, 0, 0) and not (root / "2019").exists()
    assert (root / "2026/01/IMG_1000.HEIC").exists()  # files that are there stay where they are
    env.svc.jobs["fotos"].redownload_missing = True
    env.svc.run_job("fotos")
    assert (root / "2019/02/IMG_1001.HEIC").exists() and not (root / "2026/01/IMG_1001.HEIC").exists()


def test_a_changed_folder_setting_does_not_reshuffle_the_archive(env, tmp_path):
    env.sign_in()
    env.svc.run_job("fotos")
    before = _files(tmp_path / "photos")
    env.svc.jobs["fotos"].folder_template = "{year}/{month}/{day}"
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["moved"] == 0 and stats["downloaded"] == 0 and _files(tmp_path / "photos") == before


def test_a_file_deleted_on_the_nas_comes_back_in_the_new_folder_only_if_asked_for(env, tmp_path):
    env.sign_in()
    root = tmp_path / "photos"
    env.svc.run_job("fotos")
    (root / "2026/01/IMG_1001.HEIC").unlink()
    env.provider.photos[1].created = datetime(2019, 2, 3, tzinfo=timezone.utc)
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["moved"], stats["downloaded"], stats["updated"]) == (0, 0, 0)
    assert not (root / "2019").exists()  # what was deleted locally stays deleted
    env.svc.jobs["fotos"].redownload_missing = True
    env.svc.run_job("fotos")
    assert (root / "2019/02/IMG_1001.HEIC").exists() and not (root / "2026/01/IMG_1001.HEIC").exists()


def test_a_test_run_announces_moves_without_moving(env, tmp_path):
    env.sign_in()
    env.svc.run_job("fotos")
    before = _files(tmp_path / "photos")
    env.provider.photos[0].created = datetime(2024, 3, 10, tzinfo=timezone.utc)
    run = env.svc.run_job("fotos", dry_run=True)
    assert run["stats"]["moved"] == 2 and _files(tmp_path / "photos") == before
    assert env.svc.run_job("fotos")["stats"]["moved"] == 2  # the real run still has it to do


def test_one_visible_file_layout_moves_edit_original_and_raw_together(tmp_path):
    from conftest import Env

    env = Env(tmp_path, photos=[{"name": "fotos", "account": "home", "target": str(tmp_path / "photos"),
                                 "versions": ["adjusted", "original", "alternative"]}])
    env.sign_in()
    root = tmp_path / "photos"
    env.svc.run_job("fotos")
    assert (root / "2026/01/IMG_1002.HEIC").exists() and (root / "2026/01/IMG_1002.HEIC.original").exists()  # edited
    assert (root / "2026/02/IMG_1003.DNG.original").exists()  # RAW twin
    for i in (2, 3):
        env.provider.photos[i].created = datetime(2021, 9, 9, tzinfo=timezone.utc)
    run = env.svc.run_job("fotos")
    assert run["status"] == "ok" and run["stats"]["moved"] == 4 and run["stats"]["downloaded"] == 0
    assert _files(root / "2021/09") == ["IMG_1002.HEIC", "IMG_1002.HEIC.original", "IMG_1003.DNG.original", "IMG_1003.HEIC"]
    assert env.svc.run_job("fotos")["stats"]["downloaded"] == 0


# --- newest assets day by day, the whole library now and then --------------------------
def _recent_env(tmp_path, **job):
    from conftest import Env

    return Env(tmp_path, photos=[{"name": "fotos", "account": "home", "target": str(tmp_path / "photos"),
                                  "versions": ["original"], "one_visible_file": False, "recent": 5, **job}])


def test_a_job_for_the_newest_assets_goes_through_everything_every_few_days(tmp_path):
    env = _recent_env(tmp_path, full_every_days=7)
    env.sign_in()
    first = env.svc.run_job("fotos")["stats"]
    assert first["full"] and first["seen"] == 24  # never done before: the first run is a full one
    env.clock.advance(days=1)
    short = env.svc.run_job("fotos")["stats"]
    assert not short["full"] and short["seen"] == 5
    env.clock.advance(days=5)
    assert not env.svc.run_job("fotos")["stats"]["full"]
    env.clock.advance(days=1)
    assert env.svc.full_due(env.svc.jobs["fotos"])
    assert env.svc.run_job("fotos")["stats"]["full"]
    assert not env.svc.full_due(env.svc.jobs["fotos"])


def test_only_a_full_run_notices_an_edit_of_an_old_photo(tmp_path):
    env = _recent_env(tmp_path, full_every_days=7)
    env.sign_in()
    env.svc.run_job("fotos")
    env.provider.photos[0].etag = "edited"  # the oldest photo
    env.clock.advance(days=1)
    assert env.svc.run_job("fotos")["stats"]["updated"] == 0
    assert env.svc.run_job("fotos", full=True)["stats"]["updated"] == 2  # by hand; still and Live video


def test_without_an_interval_the_whole_library_is_only_gone_through_by_hand(tmp_path):
    env = _recent_env(tmp_path)
    env.sign_in()
    assert env.svc.run_job("fotos")["stats"]["seen"] == 5 and env.svc.last_full("fotos") is None
    env.clock.advance(days=400)
    assert not env.svc.full_due(env.svc.jobs["fotos"]) and not env.svc.run_job("fotos")["stats"]["full"]
    assert env.svc.run_job("fotos", full=True)["stats"]["seen"] == 24 and env.svc.last_full("fotos") == env.clock()


def test_a_test_run_or_a_failed_run_does_not_count_as_the_full_run(tmp_path):
    env = _recent_env(tmp_path, full_every_days=7)
    env.sign_in()
    assert env.svc.run_job("fotos", dry_run=True)["stats"]["full"] and env.svc.last_full("fotos") is None
    env.provider.fail_downloads = True
    assert env.svc.run_job("fotos")["status"] == "failed" and env.svc.last_full("fotos") is None
    env.provider.fail_downloads = False
    assert env.svc.run_job("fotos")["stats"]["full"] and env.svc.last_full("fotos") is not None


def test_a_job_for_the_whole_library_is_always_a_full_run(env):
    env.sign_in()
    assert env.svc.run_job("fotos")["stats"]["full"] and env.svc.last_full("fotos") == env.clock()
    assert not env.svc.full_due(env.svc.jobs["fotos"])


def test_the_start_message_says_when_a_run_goes_through_everything(tmp_path):
    env = _recent_env(tmp_path, full_every_days=7)
    env.cfg.accounts[0].notify = ["*"]
    env.sign_in()
    env.svc.run_job("fotos")
    env.clock.advance(days=1)
    env.svc.run_job("fotos")
    starts = [m["message"] for m in env.sent if m["event"] == "sync_started"]
    assert starts == ["Fotos · Konto home · vollständiger Abgleich", "Fotos · Konto home"]


# --- progress ---------------------------------------------------------------------------
def test_a_run_knows_how_many_assets_it_is_about_to_look_at(env, tmp_path):
    env.sign_in()
    assert env.svc.run_job("fotos")["stats"]["total"] == 24
    env.svc.jobs["fotos"].recent = 5
    assert env.svc.run_job("fotos")["stats"]["total"] == 5
    env.svc.jobs["fotos"].recent, env.svc.jobs["fotos"].albums = None, ["Urlaub"]
    assert env.svc.run_job("fotos")["stats"]["total"] == 6
    env.provider.count_photos = lambda library, album: None  # iCloud does not say
    assert env.svc.run_job("fotos")["stats"]["total"] is None
    drive = env.svc.run_job("drive")["stats"]  # a Drive job knows it once the folders are read
    assert drive["total"] == drive["seen"] > 0


def test_an_archive_from_an_earlier_version_opens_and_gets_the_date_column(tmp_path):
    import sqlite3

    from snugport.state import State

    path = tmp_path / "snugport.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE items (job TEXT NOT NULL, key TEXT NOT NULL, etag TEXT NOT NULL, path TEXT NOT NULL,"
               " size INTEGER NOT NULL, updated TEXT NOT NULL, PRIMARY KEY (job, key))")
    db.execute("INSERT INTO items VALUES ('fotos', 'A', 'e', '2026/01/a.jpg', 3, '2026-01-01T00:00:00+00:00')")
    db.commit()
    db.close()
    st = State(path)
    assert st.item("fotos", "A")["created"] is None
    st.put_item("fotos", "A:live", "e", "2026/01/a.mov", 4, "2026-01-05T09:30:00+00:00")
    st.put_item("fotos", "AB", "e", "2026/01/ab.jpg", 4)  # another asset whose id starts the same
    assert sorted(it["key"] for it in st.asset_items("fotos", "A")) == ["A", "A:live"]
    State(path)  # opening it again does not try to add the column twice


# --- deletions: on the NAS and in iCloud -------------------------------------------------
def test_a_file_deleted_on_the_nas_stays_deleted_when_the_photo_changes_in_icloud(env, tmp_path):
    env.sign_in()
    env.svc.run_job("fotos")
    gone = tmp_path / "photos/2026/01/IMG_1001.HEIC"
    gone.unlink()
    env.provider.photos[1].etag = "v2-1"  # changed in iCloud
    stats = env.svc.run_job("fotos")["stats"]
    assert (stats["downloaded"], stats["updated"]) == (0, 0) and not gone.exists()
    # the switch brings it back, in its current form
    env.svc.jobs["fotos"].redownload_missing = True
    assert env.svc.run_job("fotos")["stats"]["updated"] == 1 and gone.exists()


def test_an_edit_of_a_photo_deleted_on_the_nas_is_not_loaded(tmp_path):
    from conftest import Env

    env = Env(tmp_path, photos=[{"name": "fotos", "account": "home", "target": str(tmp_path / "photos")}])
    env.sign_in()
    env.svc.run_job("fotos")
    (tmp_path / "photos/2026/01/IMG_1001.HEIC").unlink()  # the whole asset: it has just this file
    kept = env.provider.photos[4]
    for photo in (env.provider.photos[1], kept):  # both edited on the phone afterwards
        photo.extra["adjusted"] = PhotoVersion(photo.filename, 1234, "adj-new")
    stats = env.svc.run_job("fotos")["stats"]
    assert names(tmp_path / "photos", "IMG_1001") == []
    # the photo that is still there gets its edit as usual, its original steps aside
    assert names(tmp_path / "photos", "IMG_1004") == ["IMG_1004.HEIC", "IMG_1004.HEIC.original"] and stats["downloaded"] == 1
    assert (tmp_path / "photos/2026/02/IMG_1004.HEIC").stat().st_size == 1234


def test_a_full_run_counts_files_missing_on_the_nas_and_the_stock_leaves_them_out(env, tmp_path):
    env.sign_in()
    first = env.svc.run_job("fotos")["stats"]
    job = lambda: env.svc.status()["jobs"][0]
    assert first["missing"] == 0 and job()["missing"] == 0
    count, size = job()["totals"]["count"], job()["totals"]["bytes"]
    gone = tmp_path / "photos/2026/01/IMG_1001.HEIC"
    lost = gone.stat().st_size
    gone.unlink()
    assert env.svc.run_job("fotos")["stats"]["missing"] == 1
    assert job()["missing"] == 1 and job()["totals"] == {"count": count - 1, "bytes": size - lost}
    # a run over the newest assets does not look, and keeps what the last full run found
    env.svc.jobs["fotos"].recent = 3
    assert "missing" not in env.svc.run_job("fotos")["stats"] and job()["missing"] == 1
    # loaded again: nothing is missing any more
    env.svc.jobs["fotos"].recent, env.svc.jobs["fotos"].redownload_missing = None, True
    assert env.svc.run_job("fotos")["stats"]["missing"] == 0 and job()["totals"]["count"] == count


def test_deletions_in_icloud_are_followed_on_full_runs_only(tmp_path):
    env = _recent_env(tmp_path, full_every_days=7, on_remote_delete="trash")
    env.sign_in()
    env.svc.run_job("fotos")  # the first run is a full one
    old = tmp_path / "photos/2026/01/IMG_1001.HEIC"
    env.provider.photos = [p for p in env.provider.photos if p.id != "asset-0001"]
    env.clock.advance(days=1)
    short = env.svc.run_job("fotos")["stats"]
    # the short run sees the newest five only: everything else is "not listed", not "deleted"
    assert not short["full"] and short["trashed"] == 0 and old.exists()
    env.clock.advance(days=6)
    full = env.svc.run_job("fotos")["stats"]
    assert full["full"] and full["trashed"] == 1 and not old.exists()
    assert names(tmp_path / "photos/.snugport-trash", "IMG_1001") == ["IMG_1001.HEIC.trashed"]


def test_the_delete_guard_also_holds_on_the_full_run_of_a_short_job(tmp_path):
    env = _recent_env(tmp_path, full_every_days=7, on_remote_delete="delete", max_delete_count=2)
    env.sign_in()
    env.svc.run_job("fotos")  # the first run is a full one
    env.provider.photos = env.provider.photos[10:]
    result = env.svc.run_job("fotos", full=True)
    assert result["status"] != "ok" and "fehlen in iCloud" in result["error"]
    assert (tmp_path / "photos/2026/01/IMG_1001.HEIC").exists()


def test_a_file_gone_on_the_nas_and_in_icloud_is_forgotten_not_counted_as_missing(env, tmp_path):
    env.sign_in()
    env.svc.run_job("fotos")
    job = lambda: env.svc.status()["jobs"][0]
    count = job()["totals"]["count"]
    env.provider.photos = [p for p in env.provider.photos if p.id not in ("asset-0001", "asset-0002")]
    (tmp_path / "photos/2026/01/IMG_1001.HEIC").unlink()
    stats = env.svc.run_job("fotos")["stats"]
    assert stats["missing"] == 0 and job()["missing"] == 0 and job()["totals"]["count"] == count - 1
    # the other photo deleted in iCloud is kept, file and entry (on_remote_delete: keep)
    assert (tmp_path / "photos/2026/01/IMG_1002.HEIC").exists() and env.state.item("fotos", "asset-0002")
    assert env.state.item("fotos", "asset-0001") is None


def test_job_that_is_only_just_starting_is_not_shown_as_waiting(env):
    env.sign_in()
    env.svc._running.add("drive")  # claimed, the run has not begun to count yet, and no other job is at work
    job = next(j for j in env.svc.status()["jobs"] if j["name"] == "drive")
    assert job["running"] and job["progress"] is None and not job["waiting"]


def test_drive_job_shows_its_progress(env):
    import threading

    env.sign_in()
    started, release = threading.Event(), threading.Event()
    original = env.provider.download_drive_file
    env.provider.download_drive_file = lambda *a, **k: (started.set(), release.wait(5), original(*a, **k))[2]
    t = env.svc.start_job("drive")
    started.wait(5)
    progress = next(j for j in env.svc.status()["jobs"] if j["name"] == "drive")["progress"]
    files = progress["total"]
    assert files > 1 and progress["listed"] == files and progress["seen"] == 1  # at the first of them
    release.set()
    t.join(10)
    stats = env.state.runs("drive", 1)[0]["stats"]
    assert stats["seen"] == stats["total"] == files
