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


def _skipped(folder: str, patterns: list[str]) -> bool:
    """Whether everything below this folder is ignored anyway, so that it need not be read."""
    name = PurePosixPath(folder).name
    return any(fnmatch.fnmatch(name, p) or (p.endswith("*") and fnmatch.fnmatch(folder + "/", p)) for p in patterns)


def _local_paths(remote: list[str]) -> dict[str, str]:
    """Where each remote file goes below the target.

    Names keep what iCloud calls them, except for white space at the start or end of a
    folder or file name: DSM renames such a folder on its own while it is being filled
    (to the name without it or, once that exists, to "..._WhiteSpaceConflict"), which
    breaks the download in progress and scatters the rest. Two remote files that end up
    with the same name this way - or that differ only by case, which DSM does not tell
    apart either - are kept apart with " (2)", " (3)", ...
    """
    local, taken = {}, set()
    plain = {path: "/".join(part.strip() or "_" for part in path.split("/")) for path in remote}
    for path in sorted(remote, key=lambda p: (plain[p] != p, p)):  # unchanged names keep their place
        rel, n = plain[path], 1
        while rel.casefold() in taken:
            n += 1
            name = PurePosixPath(plain[path])
            rel = str(name.with_name(f"{name.stem} ({n}){name.suffix}"))
        taken.add(rel.casefold())
        local[path] = rel
    return local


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
    for f in provider.iter_drive_files(job.remote_path, lambda folder: _skipped(folder, job.ignore)):
        if stop():
            raise Cancelled()
        if not _ignored(f.path, job.ignore):
            remote[f.path] = f
            stats["listed"] = len(remote)  # for the progress display while the folders are still being read
    known = state.items(job.name)
    stats["total"] = len(remote)

    gone = {k: v for k, v in known.items() if k not in remote}
    check_delete_brake(job, len(gone), len(known), allow_deletes)

    local = _local_paths(list(remote))
    for path, f in sorted(remote.items()):
        if stop():
            raise Cancelled()
        stats["seen"] += 1
        item = known.get(path)
        rel = local[path]
        dest = safe_join(job.target, rel)
        if item and dest.exists() and (item["etag"] == f.etag or f.etag.startswith(item["etag"] + "|")):
            # recorded before Apple's change tag was tracked, or under a name DSM has changed since
            if (item["etag"] != f.etag or item["path"] != rel) and not dry_run:
                state.put_item(job.name, path, f.etag, rel, item["size"])
            stats["skipped"] += 1
            continue
        if not item and dest.exists() and dest.stat().st_size == f.size:
            if not dry_run:
                state.put_item(job.name, path, f.etag, rel, f.size)
            stats["adopted"] += 1
            continue
        kind = "updated" if item else "downloaded"
        if dry_run:
            stats[kind] += 1
            stats["bytes"] += f.size
            note_plan(stats, "replace" if dest.is_file() else "file", rel)
            continue
        if dest.is_file() and (item is None or dest.stat().st_size != item["size"]):
            # iCloud wins, but a local file that Snugport did not write itself - edited
            # on the NAS, or left by another tool with different content - is never destroyed.
            remove_gone(_Trash(job), state, {path: {"size": -1, **(item or {}), "path": rel}}, stats, dry_run=False)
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
        state.put_item(job.name, path, f.etag, rel, got)
        stats[kind] += 1
        stats["bytes"] += got

    remove_gone(job, state, gone, stats, dry_run)
    return stats
