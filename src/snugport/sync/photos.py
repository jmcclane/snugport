"""iCloud Photos -> NAS folder. By default an append-only archive; with
``on_remote_delete`` it mirrors deletions (trash or delete)."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
from pathlib import Path, PurePosixPath

from ..config import PhotosJob
from ..i18n import tr
from ..providers.base import AuthRequired, Provider, ProviderError, RemotePhoto, StaleLinks, Throttled
from ..state import State, iso
from .common import (HIDDEN, MAX_RELISTS, Cancelled, FailureTracker, check_delete_brake, fetch, forget_synology_cache,
                     new_stats, note_plan, prune_empty, remove_gone, safe_join)

log = logging.getLogger("snugport.sync")

_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _clean(name: str) -> str:
    return _BAD.sub("_", name).strip(". ") or "unnamed"


def _folder(job: PhotosJob, photo: RemotePhoto, album: str | None) -> str:
    c = photo.created.astimezone()
    return job.folder_template.format(
        year=f"{c.year:04d}", month=f"{c.month:02d}", day=f"{c.day:02d}", album=_clean(album or "")
    ).strip("/")


# icloudpd --set-exif-datetime adds a capture date to JPEGs that have none, which grows the
# file by a small EXIF block. Kept tight on purpose: two different photos of the same name
# must not be taken for one another, or one of them would silently never be downloaded.
EXIF_SLACK = 1024
EXIF_MIN_SIZE = 20_000  # a real photo; for tiny files a few hundred bytes are no "small" difference


# A file icloudpd named IMG_1-<size>.JPG carries the iCloud size in its name, which
# identifies the photo. Its size on disk may differ by more, in either direction:
# rewriting the EXIF block has been seen to shrink files by several KB.
NAMED_SIZE_SLACK = 64 * 1024


def _same_file(dest: Path, size: int, named_by_size: bool = False) -> bool:
    """Is the file on disk this asset? Same size - or, for a JPEG, a size that
    icloudpd's EXIF date rewrite explains."""
    if not dest.is_file():
        return False  # only planned (test run), or its download failed
    local = dest.stat().st_size
    if local == size:
        return True
    if dest.suffix.lower() not in (".jpg", ".jpeg"):
        return False
    if named_by_size:
        return abs(local - size) <= NAMED_SIZE_SLACK
    return size >= EXIF_MIN_SIZE and 0 < local - size <= EXIF_SLACK


class _Folders:
    """Remembers what is in each target folder, to find a file whose name differs
    only in case (iCloud says "clip.mp4", another tool wrote "clip.MP4")."""

    def __init__(self, job: PhotosJob):
        self.job, self.cache = job, {}
        self.freed: set[str] = set()  # test run: paths the real run would free by hiding the file there

    def spellings(self, folder: str, name: str) -> list[str]:
        """The on-disk spellings of ``name`` in ``folder``, the exact one first."""
        names = self.cache.get(folder)
        if names is None:
            names = self.cache[folder] = {}
            try:
                for entry in os.listdir(safe_join(self.job.target, folder) if folder else self.job.target):
                    names.setdefault(entry.lower(), []).append(entry)
            except OSError:
                pass
        found = names.get(name.lower(), [])
        return sorted(found, key=lambda n: n != name)

    def remove(self, folder: str, name: str) -> None:
        found = self.spellings(folder, name) and self.cache[folder][name.lower()]
        if name in found:
            found.remove(name)

    def add(self, folder: str, name: str) -> None:
        self.spellings(folder, name)
        self.cache[folder].setdefault(name.lower(), []).append(name)


def _tag(key: str) -> str:
    """Short, stable distinguisher for an asset; the same for all of its files."""
    return hashlib.sha1(key.split(":")[0].encode()).hexdigest()[:6]


def _place(job: PhotosJob, state: State, key: str, folder: str, name: str, size: int, folders: _Folders) -> tuple[str, bool]:
    """Pick the relative path for an asset. Returns (path, adopt_existing).

    A file that already sits there, matches and is not claimed by another
    asset is adopted instead of downloaded again - this is what lets an
    existing icloudpd folder be taken over.
    """
    stem, suffix = PurePosixPath(name).stem, PurePosixPath(name).suffix
    rel_of = lambda n: str(PurePosixPath(folder) / n) if folder else n
    # 1. the plain name; 2. icloudpd's name for a second asset of the same name: IMG_1-<size>.JPG
    for candidate, named_by_size in ((name, False), (f"{stem}-{size}{suffix}", True)):
        for actual in folders.spellings(folder, candidate):
            rel = rel_of(actual)
            if state.item_by_path(job.name, rel) is None and _same_file(safe_join(job.target, rel), size, named_by_size):
                return rel, True
    if not folders.spellings(folder, name) and (rel_of(name) in folders.freed
                                                or state.item_by_path(job.name, rel_of(name)) is None):
        folders.add(folder, name)
        return rel_of(name), False
    new = f"{stem}_{_tag(key)}{suffix}"
    folders.add(folder, new)
    return rel_of(new), False


def sync_photos(job: PhotosJob, provider: Provider, state: State, dry_run: bool = False,
                stats: dict | None = None, allow_deletes: bool = False, stop=lambda: False, full: bool = False) -> dict:
    """``full``: go through the whole library even though the job is set to its newest assets only."""
    stats = new_stats() if stats is None else stats
    track = FailureTracker(stats)
    recent = None if full else job.recent
    stats["full"] = recent is None
    total = sum(provider.count_photos(job.library, album) or 0 for album in job.albums or [None])
    stats["total"] = (min(total, recent) if total else recent) if recent else total or None  # for the progress display
    again = 0  # files this run already transferred; a second listing meets them as "unchanged"
    for relist in range(MAX_RELISTS + 1):
        try:
            seen = _listing(job, provider, state, stats, track, dry_run, stop, recent)
            break
        except StaleLinks as exc:
            # Several downloads in a row got "410 Gone": the addresses from this listing have
            # lapsed. A new listing brings new ones, just as a restarted run would get.
            if relist == MAX_RELISTS:
                raise ProviderError(tr("Download-Adressen auch nach {count} neuen Listen abgelaufen: {error}", count=MAX_RELISTS, error=exc)) from exc
            log.warning("job %s: download addresses lapsed (HTTP 410), listing the library again", job.name)
            state.event("info", f"job:{job.name}", tr("Download-Adressen abgelaufen (HTTP 410). Die Mediathek wird neu "
                                                      "aufgelistet, der Lauf geht weiter."))
            again = stats["downloaded"] + stats["updated"] + stats["adopted"]
            stats["seen"] = stats["skipped"] = 0
    stats["skipped"] = max(0, stats["skipped"] - again)

    if stats["full"] and job.on_remote_delete != "keep":
        # Only a complete listing can tell "deleted" from "not listed": a run over the newest
        # assets leaves deletions to the next full one. (Config validation rules out albums.)
        known = state.items(job.name)
        gone = {k: v for k, v in known.items() if k.split(":")[0] not in seen}
        check_delete_brake(job, len(gone), len(known), allow_deletes)
        remove_gone(job, state, gone, stats, dry_run)
    elif stats["full"] and not job.albums and not dry_run:
        # Kept although gone from iCloud - but a file that is gone here as well can never
        # come back, so its entry goes: "missing" below counts what could still be loaded.
        for key, it in state.items(job.name).items():
            if key.split(":")[0] not in seen and not safe_join(job.target, it["path"]).is_file():
                state.delete_item(job.name, key)
    if stats["full"]:
        # Files that were removed from the folder by hand. Looked up on full runs only:
        # it takes one disk access per file.
        missing = [it for it in state.items(job.name).values() if not safe_join(job.target, it["path"]).is_file()]
        stats["missing"], stats["missing_bytes"] = len(missing), sum(it["size"] for it in missing)
    return stats


def _listing(job, provider, state, stats, track, dry_run, stop, recent) -> set[str]:
    """Go through the library once. Returns the ids of all assets iCloud listed."""
    seen: set[str] = set()
    folders = _Folders(job)
    dates: list[tuple[str, str]] = []  # capture dates to note for items stored before they were kept
    try:
        for album in job.albums or [None]:
            for i, photo in enumerate(provider.iter_photos(job.library, album, newest_first=bool(recent))):
                if stop():
                    raise Cancelled()  # before deletions are evaluated: a partial listing proves nothing
                if recent and i >= recent:
                    break
                if photo.id in seen:
                    continue
                seen.add(photo.id)  # before any filter: "filtered out" must never look like "deleted"
                if photo.is_video and not job.include_videos:
                    continue
                stats["seen"] += 1
                folder = _folder(job, photo, album)
                _follow_date(job, state, stats, track, dry_run, photo, folder, folders, dates)
                _asset(job, provider, state, stats, track, dry_run, photo, folder, folders)
                if len(dates) >= 500:
                    state.set_created(job.name, dates)
                    dates.clear()
    finally:
        state.set_created(job.name, dates)
    return seen


def _follow_date(job, state, stats, track, dry_run, photo: RemotePhoto, folder: str, folders: _Folders, dates: list) -> None:
    """Move an asset's files when its capture date was changed in iCloud.

    The folder is derived from the date, so a corrected date belongs in another folder.
    Compared is the date the files were filed under, not the folder: a changed folder
    setting or time zone must not reshuffle a whole archive. Items stored before the
    date was kept only get it noted.
    """
    created = iso(photo.created)
    items = state.asset_items(job.name, photo.id)
    if all(it["created"] == created for it in items):
        return
    when = photo.created.timestamp()
    rel = lambda n: str(PurePosixPath(folder) / n) if folder else n
    home = lambda it: "" if "/" not in it["path"] else str(PurePosixPath(it["path"]).parent)
    if all(it["created"] in (None, created) for it in items):
        # Dates not kept yet. A file that is gone from another folder can still be pointed at
        # the right one - nothing on disk changes, and if it is loaded again it lands there.
        gone = [it for it in items if it["created"] is None and home(it) != folder
                and not safe_join(job.target, it["path"]).is_file()]
        if not dry_run:
            dates.extend((it["key"], created) for it in items if it["created"] is None and it not in gone)
        if not gone:
            return
        items = gone
    moving = [it for it in items if home(it) != folder]
    names = {it["key"]: PurePosixPath(it["path"]).name for it in moving}
    if any(folders.spellings(folder, n) or state.item_by_path(job.name, rel(n)) for n in names.values()):
        # A name is taken there: all files of the asset get its distinguisher, so they still belong together.
        names = {key: _with_tag(n, photo.id) for key, n in names.items()}
    if dry_run:
        stats["moved"] += sum(safe_join(job.target, it["path"]).is_file() for it in moving)
        return
    for it in items:
        src = safe_join(job.target, it["path"])
        new = rel(names[it["key"]]) if it in moving else it["path"]
        dst = safe_join(job.target, new)
        try:
            if src.is_file():
                if dst != src:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    forget_synology_cache(src)
                    forget_synology_cache(dst)
                    os.replace(src, dst)
                    prune_empty(job.target, src.parent)
                    stats["moved"] += 1
                os.utime(dst, (when, when))
        except OSError as exc:
            track.fail(PurePosixPath(it["path"]).name, exc)
            continue
        if dst != src:
            folders.remove(home(it), PurePosixPath(it["path"]).name)
            folders.add(folder, names[it["key"]])
        # also when the file is gone: should it be loaded again, it belongs in the new folder
        state.move_item(job.name, it["key"], new, created)


def _with_tag(name: str, asset: str) -> str:
    hidden = HIDDEN if name.endswith(HIDDEN) else ""
    core = PurePosixPath(name[:-len(hidden)] if hidden else name)
    return f"{core.stem}_{_tag(asset)}{core.suffix}{hidden}"


def _asset(job, provider, state, stats, track, dry_run, photo: RemotePhoto, folder: str, folders: _Folders) -> None:
    """Sync the files of one asset that the job's ``versions`` ask for.

    Two layouts, both in one folder tree:
    - side by side (default, like icloudpd): original and edit as two pictures, the
      edit named IMG_1-adjusted.JPG where the names would clash;
    - one visible file (``one_visible_file``): see ``_asset_one_visible``.
    """
    if job.one_visible_file:
        return _asset_one_visible(job, provider, state, stats, track, dry_run, photo, folder, folders)
    name = _clean(photo.filename)
    adjusted = photo.extra.get("adjusted") if "adjusted" in job.versions else None
    alternative = photo.extra.get("alternative") if "alternative" in job.versions else None
    # Like icloudpd: "adjusted" means the edited photo, or the original if it was never edited.
    want_original = "original" in job.versions or ("adjusted" in job.versions and adjusted is None)
    original_rel = None
    if want_original or state.item(job.name, photo.id):
        original_rel = _one(job, provider, state, stats, track, dry_run, photo, photo.id, folder, name,
                            photo.size, photo.etag, {}, folders)
    for kind, version in (("adjusted", adjusted), ("alternative", alternative)):
        if version is None:
            continue
        vname = _clean(version.filename)
        if vname.lower() == name.lower() and original_rel:  # same name as the original next to it
            vname = f"{PurePosixPath(vname).stem}-{kind}{PurePosixPath(vname).suffix}"
        _one(job, provider, state, stats, track, dry_run, photo, f"{photo.id}:{kind}", folder, vname,
             version.size, version.etag, {"version": kind}, folders)
    if photo.live_video_size and job.live_photo_videos:
        # Named after the photo's own name, not after the still's file on disk: that is
        # how icloudpd does it (IMG_1.MOV, or IMG_1-<video size>.MOV when the name is taken),
        # even where the still itself got a size suffix.
        stem = PurePosixPath(name).stem
        if job.live_photo_mov_name == "suffix" and PurePosixPath(name).suffix.lower() == ".heic":
            stem += "_HEVC"
        _one(job, provider, state, stats, track, dry_run, photo, photo.id + ":live", folder, stem + ".MOV",
             photo.live_video_size, photo.etag, {"live_video": True}, folders)


def _asset_one_visible(job, provider, state, stats, track, dry_run, photo: RemotePhoto, folder: str, folders: _Folders) -> None:
    """Layout for folders a photo gallery shows.

    The folder shows exactly one still or video per asset - what the Photos app
    shows: the edit, else the original - plus the Live Photo video. The original of
    an edited asset and the RAW twin lie right beside it with the ending ".original"
    (IMG_1.HEIC.original), which galleries ignore. Nothing is lost.

    All files of one asset share one name stem, so they visibly belong together
    and a gallery can pair still and Live video. Where another asset already uses
    the name (several received pictures are all called "lp_image"), the whole
    asset gets the same short distinguisher: lp_image_97c79d.HEIC / .MOV.
    """
    name = _clean(photo.filename)
    ext = PurePosixPath(name).suffix
    adjusted = photo.extra.get("adjusted") if "adjusted" in job.versions else None
    alternative = photo.extra.get("alternative") if "alternative" in job.versions else None
    want_original = "original" in job.versions or adjusted is None or state.item(job.name, photo.id) is not None
    live = photo.live_video_size if job.live_photo_videos else None
    # The Live video of the edit carries the edited still's content identifier - what
    # Synology Photos pairs the two by. The original video only matches the original still.
    adjusted_live = photo.extra.get("adjusted_live") if live and adjusted is not None else None
    keys = (photo.id, f"{photo.id}:adjusted", f"{photo.id}:alternative", f"{photo.id}:live", f"{photo.id}:live_adjusted")
    # An edit without an edited video (Markup) made a still of the Live Photo: the original
    # video is then no longer shown, like the original still.
    want_original_live = live and ("original" in job.versions or adjusted is None
                                   or state.item(job.name, keys[3]) is not None)

    def files(stem: str) -> list[tuple]:
        """(state key, file name, size, etag, download options) for every file of the asset."""
        out = []
        if adjusted is not None:
            out.append((keys[1], stem + PurePosixPath(_clean(adjusted.filename)).suffix, adjusted.size, adjusted.etag,
                        {"version": "adjusted"}))
        if want_original:
            out.append((keys[0], stem + ext + (HIDDEN if adjusted is not None else ""), photo.size, photo.etag, {}))
        if alternative is not None:
            out.append((keys[2], stem + PurePosixPath(_clean(alternative.filename)).suffix + HIDDEN, alternative.size,
                        alternative.etag, {"version": "alternative"}))
        if adjusted_live is not None:
            out.append((keys[4], stem + ".MOV", adjusted_live.size, adjusted_live.etag,
                        {"live_video": True, "version": "adjusted"}))
        if want_original_live:
            out.append((keys[3], stem + ".MOV" + (HIDDEN if adjusted is not None else ""), live, photo.etag,
                        {"live_video": True}))
        return out

    def free(file_name: str, size: int) -> bool:
        """Can this asset use the name: unused, already its own, or its own file left by an earlier run?"""
        for actual in folders.spellings(folder, file_name):
            rel = str(PurePosixPath(folder) / actual) if folder else actual
            owner = state.item_by_path(job.name, rel)
            if owner is not None and owner["key"] in keys:
                continue
            if owner is None and _same_file(safe_join(job.target, rel), size):
                continue
            return False
        return True

    # Keep the stem the asset already has on disk; otherwise its own name if every file
    # can have it, else the name plus the asset's distinguisher.
    stem = None
    for key in keys:
        item = state.item(job.name, key)
        if item:
            base = PurePosixPath(item["path"]).name
            stem = PurePosixPath(base[:-len(HIDDEN)] if base.endswith(HIDDEN) else base).stem
            break
    if stem is None:
        stem = PurePosixPath(name).stem
        if not all(free(n, size) for _, n, size, _, _ in files(stem)):
            stem = f"{stem}_{_tag(photo.id)}"
    plan = files(stem)
    if adjusted is not None and want_original:
        _hide(job, state, stats, dry_run, photo.id, folder, stem + ext + HIDDEN, folders)  # edited after its first sync
    if adjusted is not None and want_original_live:
        _hide(job, state, stats, dry_run, keys[3], folder, stem + ".MOV" + HIDDEN, folders)
    for key, file_name, size, etag, how in plan:
        _one(job, provider, state, stats, track, dry_run, photo, key, folder, file_name, size, etag, how, folders)


def _hide(job, state, stats, dry_run, key, folder, hidden_name, folders) -> None:
    """One-visible-file layout: an original that is shown in the folder gets the hidden
    ending once the photo has an edit, which then takes its place."""
    item = state.item(job.name, key)
    if not item or item["path"].endswith(HIDDEN):
        return
    src = safe_join(job.target, item["path"])
    if not src.is_file():
        return
    if dry_run:  # move nothing, but let the plan use the name that will be free
        folders.remove(folder, PurePosixPath(item["path"]).name)
        folders.freed.add(item["path"])
        return
    rel, _ = _place(job, state, key, folder, hidden_name, -1, folders)  # size -1: never adopt, just find a free name
    shutil.move(str(src), str(safe_join(job.target, rel)))
    folders.remove(folder, PurePosixPath(item["path"]).name)  # the plain name is free for the edit now
    state.put_item(job.name, key, item["etag"], rel, item["size"], item["created"])
    stats["hidden"] = stats.get("hidden", 0) + 1


def _removed_here(job, state, asset: str, item: dict | None) -> bool:
    """Was this file, or the whole asset it would join, deleted from the folder by hand?

    What someone removed stays removed, also when the photo is edited in iCloud later:
    neither a changed file nor a new one of the same asset (the edit) is loaded then.
    """
    if item:
        return not safe_join(job.target, item["path"]).exists()
    items = state.asset_items(job.name, asset)
    return bool(items) and not any(safe_join(job.target, it["path"]).exists() for it in items)


def _one(job, provider, state, stats, track, dry_run, photo, key, folder, name, size, etag, how, folders) -> str | None:
    etag = f"{etag}:{size}"
    item = state.item(job.name, key)
    if item and item["etag"] == etag:
        if not job.redownload_missing or safe_join(job.target, item["path"]).exists():
            stats["skipped"] += 1
            return item["path"]
    elif not job.redownload_missing and _removed_here(job, state, photo.id, item):
        stats["skipped"] += 1
        return item["path"] if item else None
    adopt = False
    if item:
        rel = item["path"]
    else:
        rel, adopt = _place(job, state, key, folder, name, size, folders)
    if dry_run:
        stats["adopted" if adopt else "downloaded"] += 1
        stats["bytes"] += 0 if adopt else size
        if not adopt:
            note_plan(stats, "live" if how.get("live_video") else how.get("version", "original"), rel)
        return rel
    if adopt:
        state.put_item(job.name, key, etag, rel, safe_join(job.target, rel).stat().st_size, iso(photo.created))
        stats["adopted"] += 1
        return rel
    try:
        got = fetch(lambda tmp: provider.download_photo(photo, tmp, **how), safe_join(job.target, rel), size,
                    photo.created)
    except (AuthRequired, Throttled):
        raise
    except StaleLinks as exc:
        track.stale(name, exc)
        return None
    except (ProviderError, OSError) as exc:
        track.fail(name, exc)
        return None
    track.ok()
    state.put_item(job.name, key, etag, rel, got, iso(photo.created))
    stats["updated" if item else "downloaded"] += 1
    stats["bytes"] += got
    return rel
