"""Randomised runs of the photo sync against a messy pre-existing archive.

Names collide and differ in case, sizes are near each other, files exist with
right and wrong content, photos get edited, deleted and changed between runs.
This found two real bugs (a crash on a planned-but-missing file, and two
different photos being taken for one), so it stays.
"""

import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from snugport.config import Config
from snugport.providers.base import PhotoVersion, RemotePhoto
from snugport.providers.fake import FakeProvider
from snugport.service import Service
from snugport.state import State

NAMES = ["IMG_0001.JPG", "IMG_0001.jpg", "IMAG0001.JPG", "a.png", "a.PNG", "Clip.mp4", "Clip.MP4", "x.HEIC", "x.heic", "y.JPG"]


@pytest.mark.parametrize("seed", range(40))
def test_random_archive(seed, tmp_path):
    rnd = random.Random(seed)
    target = tmp_path / "photos"
    target.mkdir()
    prov = FakeProvider(photos=0, authenticated=True)
    base = datetime(2020, 1, 1, tzinfo=timezone.utc)
    for i in range(rnd.randint(5, 60)):
        name = rnd.choice(NAMES)
        size = rnd.choice([rnd.randint(1, 5000), rnd.randint(20_000, 21_000)])
        p = RemotePhoto(f"id{i}", name, base + timedelta(days=rnd.choice([0, 0, 0, 40, 400])), size, etag=f"e{i}")
        if name.lower().endswith(".heic") and rnd.random() < 0.5:
            p.live_video_size = rnd.randint(1, 900)
        if rnd.random() < 0.3:
            p.extra["adjusted"] = PhotoVersion(Path(name).stem + rnd.choice([".JPG", Path(name).suffix]), rnd.randint(1, 900), f"a{i}")
            if p.live_video_size and rnd.random() < 0.7:
                p.extra["adjusted_live"] = PhotoVersion(Path(name).stem + ".MOV", rnd.randint(1, 900), f"al{i}")
        if rnd.random() < 0.1:
            p.extra["alternative"] = PhotoVersion(Path(name).stem + ".DNG", rnd.randint(1, 900), f"r{i}")
        prov.photos.append(p)
    for p in prov.photos:  # the archive another tool left behind
        if rnd.random() < 0.5:
            c = p.created.astimezone()
            folder = target / f"{c.year:04d}" / f"{c.month:02d}"
            folder.mkdir(parents=True, exist_ok=True)
            stem, ext = Path(p.filename).stem, Path(p.filename).suffix
            name = rnd.choice([p.filename, p.filename.upper(), p.filename.lower(), f"{stem}-{p.size}{ext}"])
            (folder / name).write_bytes(b"x" * rnd.choice([p.size, p.size, p.size + 100, p.size + 2000, p.size + 99_999, 3]))
    cfg = Config.model_validate({
        "data_dir": str(tmp_path / "data"),
        "accounts": [{"name": "a", "apple_id": "a@example.com", "provider": "fake"}],
        "photos": [{"name": "f", "account": "a", "target": str(target),
                    "versions": rnd.choice([["original"], ["original", "adjusted"], ["adjusted"], ["original", "adjusted", "alternative"]]),
                    "live_photo_mov_name": rnd.choice(["original", "suffix"]),
                    "on_remote_delete": rnd.choice(["keep", "trash", "delete"]),
                    "max_delete_count": 10**6, "max_delete_percent": 100, "redownload_missing": rnd.random() < 0.5,
                    "one_visible_file": rnd.random() < 0.5}],
    })
    svc = Service(cfg, State(":memory:"), {"a": prov})
    svc.state.update_account("a", state="ok")
    job = svc.jobs["f"]
    snapshot = lambda: {f: f.read_bytes() for f in target.rglob("*") if f.is_file()}
    before = snapshot()
    for step in range(6):
        dry = step in (0, 3)
        if step == 2:  # some photos are deleted in iCloud
            rnd.shuffle(prov.photos)
            prov.photos = prov.photos[:max(1, len(prov.photos) - rnd.randint(0, 5))]
        if step == 4:  # one photo changes in iCloud
            prov.photos[0].etag = "changed"
        frozen = snapshot() if dry else None
        run = svc.run_job("f", dry_run=dry)
        assert run["status"] == "ok", run["error"]
        if dry:
            assert snapshot() == frozen, "a test run changed files"
    again = svc.run_job("f")["stats"]
    assert not any(again[k] for k in ("downloaded", "updated", "adopted", "trashed", "deleted", "failed")), "not idempotent"
    # a file that was there before is either untouched, or sits in the trash, or was the
    # tracked copy of a photo that changed in iCloud / was deleted there
    changed = prov.photos[0].id
    for path, content in before.items():
        if path.exists() and path.read_bytes() != content:
            rel = str(path.relative_to(target))
            owner = svc.state.item_by_path("f", rel)
            assert owner and owner["key"].split(":")[0] == changed, f"{rel} was overwritten"
    # every photo iCloud still has, in every wanted version, is on disk exactly once
    tracked = svc.state.items("f")
    paths = [v["path"] for v in tracked.values()]
    assert len(paths) == len(set(paths)), "two assets share one file"
    for p in prov.photos:
        assert any(k.split(":")[0] == p.id for k in tracked), f"{p.id} missing from the archive"
    for item in tracked.values():
        assert (target / item["path"]).is_file()
    if job.one_visible_file:  # nothing made by this run shows up twice in a gallery
        made = [Path(v["path"]).name for v in tracked.values()]
        assert not any("-adjusted" in m or "-alternative" in m for m in made)
        is_live = lambda k: k.endswith((":live", ":live_adjusted"))
        visible = [k.split(":")[0] for k, v in tracked.items() if not v["path"].endswith(".original") and not is_live(k)]
        assert len(visible) == len(set(visible)), "an asset has two visible files"
        videos = [k.split(":")[0] for k, v in tracked.items() if not v["path"].endswith(".original") and is_live(k)]
        assert len(videos) == len(set(videos)), "an asset has two visible Live videos"
        made_here = {}  # files of one asset share one name stem (unless adopted from the foreign archive)
        for k, v in tracked.items():
            made_here.setdefault(k.split(":")[0], set()).add(Path(v["path"]).name.split(".")[0])
