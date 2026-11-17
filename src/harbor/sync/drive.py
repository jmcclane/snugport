"""iCloud Drive -> NAS folder (download mirror).

What happens to files removed in iCloud is the job's ``on_remote_delete``
(keep, trash, delete). A delete brake stops runs that would remove too much,
e.g. when Apple returns an empty listing.
"""

from __future__ import annotations

import fnmatch
from pathlib import PurePosixPath

from ..config import DriveJob
from ..providers.base import AuthRequired, Provider, ProviderError, Throttled
from ..state import State
from .common import Cancelled, FailureTracker, check_delete_brake, fetch, new_stats, note_plan, remove_gone, safe_join



def _ignored(path: str, patterns: list[str]) -> bool:
    parts = PurePosixPath(path).parts
    return any(fnmatch.fnmatch(path, p) or any(fnmatch.fnmatch(part, p) for part in parts) for p in patterns)


class _Trash:
    """A job view that always uses the trash, for local copies about to be replaced."""

    on_remote_delete = "trash"

    def __init__(self, job: DriveJob):
        self.target, self.name = job.target, job.name


def sync_drive(
    job: DriveJob, provider: Provider, state: State, dry_run: bool = False, allow_deletes: bool = False,
    stats: dict | None = None, stop=lambda: False,
) -> dict:
    stats = new_stats() if stats is None else stats
    track = FailureTracker(stats)
    remote = {}
    for f in provider.iter_drive_files(job.remote_path):
        if stop():
            raise Cancelled()
        if not _ignored(f.path, job.ignore):
            remote[f.path] = f
    known = state.items(job.name)
    stats["seen"] = len(remote)

    gone = {k: v for k, v in known.items() if k not in remote}
    check_delete_brake(job, len(gone), len(known), allow_deletes)

    for path, f in sorted(remote.items()):
        if stop():
            raise Cancelled()
        item = known.get(path)
        dest = safe_join(job.target, path)
        if item and dest.exists() and (item["etag"] == f.etag or f.etag.startswith(item["etag"] + "|")):
            if item["etag"] != f.etag and not dry_run:  # recorded before Apple's change tag was tracked
                state.put_item(job.name, path, f.etag, path, item["size"])
            stats["skipped"] += 1
            continue
        if not item and dest.exists() and dest.stat().st_size == f.size:
            if not dry_run:
                state.put_item(job.name, path, f.etag, path, f.size)
            stats["adopted"] += 1
            continue
        kind = "updated" if item else "downloaded"
        if dry_run:
            stats[kind] += 1
            stats["bytes"] += f.size
            note_plan(stats, "replace" if dest.is_file() else "file", path)
            continue
        if dest.is_file() and (item is None or dest.stat().st_size != item["size"]):
            # iCloud wins, but a local file that Harbor did not write itself - edited
            # on the NAS, or left by another tool with different content - is never destroyed.
            remove_gone(_Trash(job), state, {path: item or {"path": path, "size": -1}}, stats, dry_run=False)
        try:
            # No size check: bundles ("packages") are delivered as a zip that differs
            # from the listed size. Truncated transfers already fail in the HTTP layer.
            got = fetch(lambda tmp, f=f: provider.download_drive_file(f, tmp), dest, 0, f.modified)
        except (AuthRequired, Throttled):
            raise
        except (ProviderError, OSError) as exc:
            track.fail(path, exc)
            continue
        track.ok()
        state.put_item(job.name, path, f.etag, path, got)
        stats[kind] += 1
        stats["bytes"] += got

    remove_gone(job, state, gone, stats, dry_run)
    return stats
