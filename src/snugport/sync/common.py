from __future__ import annotations

import os
import random
import shutil
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable

from ..i18n import tr
from ..providers.base import ProviderError, StaleLinks

TRASH = ".snugport-trash"
# Ending for files a photo gallery must not show. Verified on DSM 7.4: Synology indexes
# IMG_1.HEIC, IMG_1.DNG and even dot-folders, but not IMG_1.HEIC.original.
HIDDEN = ".original"
TRASHED = ".trashed"  # same idea for files in the trash; distinct, so IMG_1.HEIC and IMG_1.HEIC.original cannot collide
BRAKE_PERCENT_MIN_ITEMS = 20  # the percentage rule is meaningless for tiny folders
# A dead connection must stop a run, a folder of unreadable files must not:
# rclone users know shared or bundle files that fail one after the other.
MAX_CONSECUTIVE_FAILURES = 20
MAX_REPORTED_ERRORS = 20
# Download addresses come with the listing and lapse (HTTP 410). One such answer is a
# failed file; several in a row mean the listing is too old, and a fresh one has helped.
MAX_STALE_IN_A_ROW = 3
MAX_RELISTS = 2


class Cancelled(Exception):
    """The user stopped the run. What was transferred so far stays."""


class DeleteBrake(Exception):
    """A run would remove suspiciously many local files; nothing was changed."""


def new_stats() -> dict:
    return {"seen": 0, "downloaded": 0, "updated": 0, "adopted": 0, "skipped": 0, "moved": 0,
            "trashed": 0, "deleted": 0, "failed": 0, "bytes": 0, "errors": [],
            # test runs only: what would be loaded, per kind, with a few example paths
            "plan": {}, "plan_examples": {}}


PLAN_EXAMPLES = 30


def note_plan(stats: dict, kind: str, rel: str) -> None:
    """Count a planned transfer and keep a random sample of paths spread over the
    whole run (the first ones alone would all come from the oldest folder)."""
    n = stats["plan"][kind] = stats["plan"].get(kind, 0) + 1
    examples = stats["plan_examples"].setdefault(kind, [])
    if len(examples) < PLAN_EXAMPLES:
        examples.append(rel)
    else:
        slot = random.randrange(n)
        if slot < PLAN_EXAMPLES:
            examples[slot] = rel


def check_delete_brake(job, gone: int, known: int, allow_deletes: bool) -> None:
    """Stop a run that would remove suspiciously much, before anything changes."""
    if not gone or job.on_remote_delete == "keep" or allow_deletes:
        return
    too_many = gone > job.max_delete_count
    too_much = known >= BRAKE_PERCENT_MIN_ITEMS and gone * 100 > job.max_delete_percent * known
    if too_many or too_much:
        raise DeleteBrake(
            tr("{gone} von {known} Dateien fehlen in iCloud. Lauf gestoppt, nichts wurde verändert. "
               "Wenn das beabsichtigt ist: Job im Dashboard mit 'Löschungen erlauben' starten.", gone=gone, known=known)
        )


def remove_gone(job, state, gone: dict[str, dict], stats: dict, dry_run: bool) -> None:
    """Apply ``on_remote_delete`` to items (state key -> state row) that iCloud no longer has.

    keep:   the file stays, only the bookkeeping entry goes.
    trash:  moved to <target>/.snugport-trash/<run>/.
    delete: removed - unless it was changed locally since the download; a
            changed file is never destroyed, it goes to the trash instead.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for key, item in sorted(gone.items()):
        src = safe_join(job.target, item["path"])
        if job.on_remote_delete != "keep" and src.is_file():
            unchanged = src.stat().st_size == item["size"]
            hard = job.on_remote_delete == "delete" and unchanged
            stats["deleted" if hard else "trashed"] += 1
            if dry_run:
                continue
            if hard:
                src.unlink()
            else:
                # Photo folders are usually watched by a gallery (Synology Photos indexes even
                # dot-folders): the extra ending keeps trashed pictures out of it.
                hide = TRASHED if getattr(job, "kind", "") == "photos" else ""
                dst = safe_join(job.target / TRASH / stamp, item["path"] + hide)
                dst.parent.mkdir(parents=True, exist_ok=True)
                n = 1
                while dst.exists():  # the trash must never overwrite what it already holds
                    n += 1
                    dst = dst.with_name(f"{dst.name}.{n}")
                shutil.move(str(src), str(dst))
        if not dry_run:
            state.delete_item(job.name, key)


def safe_join(root: Path, rel: str) -> Path:
    """Join a remote-controlled relative path, refusing anything that escapes root."""
    parts = PurePosixPath(rel).parts
    if not parts or any(p in ("..", "/") or "\x00" in p for p in parts) or PurePosixPath(rel).is_absolute():
        raise ProviderError(f"unsafe remote path: {rel!r}")
    return root.joinpath(*parts)


def fetch(download: Callable[[Path], None], dest: Path, size: int, mtime: datetime | None) -> int:
    """Download to ``<dest>.part``, verify the size, then move into place."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        download(tmp)
        got = tmp.stat().st_size
        if size and got != size:
            raise ProviderError(f"size mismatch for {dest.name}: expected {size}, got {got}")
        noticed = _forget_synology_cache(dest)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    if mtime and noticed:
        os.utime(dest, (mtime.timestamp(), mtime.timestamp()))
    return got


def _forget_synology_cache(dest: Path) -> bool:
    """Make Synology re-read a file that is about to be replaced under the same name.

    DSM keeps what it read from a file in ``@eaDir/<name>/`` and trusts that entry for
    whatever lies at the path later, unless the file is newer than the entry (measured on
    DSM 7.4.1: an edited Live video put in place of the original one kept the old
    identifier and was not paired). Removing the entry makes it read the new file.
    Returns False if the entry could not be removed; the caller then leaves the file
    its current date, which Synology notices as well.
    """
    entry = dest.parent / "@eaDir" / dest.name
    if not entry.is_dir():
        return True
    try:
        shutil.rmtree(entry)
        return True
    except OSError:
        return False


def forget_synology_cache(path: Path) -> bool:
    """See ``_forget_synology_cache``; for callers that move files themselves."""
    return _forget_synology_cache(path)


def prune_empty(root: Path, folder: Path) -> None:
    """Remove ``folder`` and its parents below ``root`` once nothing but Synology's
    own ``@eaDir`` is left in them."""
    while folder != root and root in folder.parents:
        try:
            if set(os.listdir(folder)) - {"@eaDir"}:
                return
            shutil.rmtree(folder)
        except OSError:
            return
        folder = folder.parent


class FailureTracker:
    """Counts per-file failures and aborts a run that is clearly broken."""

    def __init__(self, stats: dict):
        self.stats = stats
        self.streak = 0
        self._stale: list[str] = []  # error lines of the lapsed-address failures in a row

    def ok(self) -> None:
        self.streak = 0
        self._stale = []

    def stale(self, what: str, exc: StaleLinks) -> None:
        """A download address had lapsed. Raises ``exc`` once it is clear that the whole
        listing is too old; the failures counted on the way there are taken back, because
        the caller lists again and retries those files."""
        if len(self._stale) + 1 >= MAX_STALE_IN_A_ROW:
            self.stats["failed"] -= len(self._stale)
            self.stats["errors"] = [e for e in self.stats["errors"] if e not in self._stale]
            self.ok()
            raise exc
        line = f"{what}: {exc}"
        self.fail(what, exc, _stale=True)
        self._stale.append(line)

    def fail(self, what: str, exc: Exception, _stale: bool = False) -> None:
        if not _stale:
            self._stale = []
        self.stats["failed"] += 1
        self.streak += 1
        if len(self.stats["errors"]) < MAX_REPORTED_ERRORS:
            self.stats["errors"].append(f"{what}: {exc}")
        if self.streak >= MAX_CONSECUTIVE_FAILURES:
            raise ProviderError(tr("{count} Downloads in Folge fehlgeschlagen, zuletzt {what}: {error}", count=self.streak, what=what, error=exc))
