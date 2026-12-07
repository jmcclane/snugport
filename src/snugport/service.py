"""Ties everything together: auth checks, job runs, scheduling, watchdog."""

from __future__ import annotations

import getpass
import logging
import os
import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from . import __version__, i18n
from .auth import AuthManager
from .config import Config, DriveJob, PhotosJob
from .i18n import tr
from .notify import Notifier
from .providers import Provider, make_provider
from .providers.base import AuthRequired, ProviderError, short_error
from .state import State, iso, parse, utcnow
from .sync import Cancelled, DeleteBrake, sync_drive, sync_photos
from .sync.common import new_stats

log = logging.getLogger("snugport.service")

GOOD = ("ok", "partial")
FAIL_THROTTLE = timedelta(hours=6)
STALE_THROTTLE = timedelta(hours=24)
TICK_SECONDS = 20


def _fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _fmt_count(n: int) -> str:
    return f"{n:,}" if i18n.language == "en" else f"{n:,}".replace(",", ".")


def _fmt_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} s"
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def _summary(stats: dict) -> str:
    """What a run did, for a push message: only what is not zero."""
    parts = [f"{_fmt_count(stats[k])} {label}" for k, label in (
        ("downloaded", tr("neu")), ("updated", tr("aktualisiert")), ("adopted", tr("übernommen")), ("moved", tr("verschoben")),
        ("trashed", tr("in den Papierkorb")), ("deleted", tr("gelöscht"))) if stats.get(k)]
    if stats.get("bytes"):
        parts.append(_fmt_bytes(stats["bytes"]))
    return " · ".join([*(parts or [tr("Keine Änderungen")]), _fmt_duration(stats.get("seconds", 0))])


class JobBusy(Exception):
    pass


class Service:
    def __init__(
        self,
        cfg: Config,
        state: State | None = None,
        providers: dict[str, Provider] | None = None,
        notifier: Notifier | None = None,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.cfg = cfg
        i18n.set_language(cfg.language)
        self.clock = clock
        self.state = state or State(cfg.data_dir / "snugport.db")
        self.notifier = notifier or Notifier(cfg.notifications, self.state, clock=clock)
        self.notifier.accounts = {a.name: a for a in cfg.accounts}
        self.providers = {a.name: (providers or {}).get(a.name) or make_provider(a, cfg.data_dir)
                          for a in cfg.accounts}
        self.auth = {
            a.name: AuthManager(a, self.providers[a.name], self.state, self.notifier, cfg.auth, clock)
            for a in cfg.accounts
        }
        self.jobs = {j.name: j for j in cfg.jobs}
        self.started = clock()
        self._running: set[str] = set()
        self.progress: dict[str, dict] = {}  # live stats of running jobs
        self._cancel: set[str] = set()  # jobs the user asked to stop
        self._dry: dict[str, bool] = {}  # running/waiting job -> is it a test run
        self._guard = threading.Lock()

    # --- jobs ---------------------------------------------------------------
    def _claim(self, name: str, dry_run: bool = False) -> None:
        with self._guard:
            if name in self._running:
                kind = tr("ein Testlauf") if self._dry.get(name) else tr("ein echter Lauf")
                raise JobBusy(tr("Für '{name}' läuft oder wartet bereits {kind}.", name=name, kind=kind))
            self._running.add(name)
            self._dry[name] = dry_run

    # Automatic runs can be held in the dashboard, e.g. while a new setup is still being
    # tried out with test runs. Survives restarts. Manual runs and test runs still work.
    @property
    def paused(self) -> bool:
        return self.state.setting("scheduler_paused") == "1"

    def set_paused(self, paused: bool) -> None:
        self.state.set_setting("scheduler_paused", "1" if paused else "0")
        self.state.event("info", "scheduler", tr("Automatische Läufe angehalten.") if paused else tr("Automatische Läufe fortgesetzt."))

    def run_job(self, name: str, dry_run: bool = False, allow_deletes: bool = False, full: bool = False) -> dict[str, Any]:
        """Run one job now (blocking). Returns the finished run record.
        ``full``: a photo job set to its newest assets goes through the whole library this once."""
        self._claim(name, dry_run)
        return self._run_claimed(name, dry_run, allow_deletes, full)

    def start_job(self, name: str, dry_run: bool = False, allow_deletes: bool = False, full: bool = False) -> threading.Thread:
        """Run one job in a background thread. Raises JobBusy if it is already running."""
        self._claim(name, dry_run)

        def work() -> None:
            try:
                self._run_claimed(name, dry_run, allow_deletes, full)
            except AuthRequired as exc:
                self.state.event("error", f"job:{name}", tr("Nicht gestartet: {error}", error=exc))
            except Exception as exc:
                log.exception("job %s could not be started", name)
                self.state.event("error", f"job:{name}", tr("Nicht gestartet: {error}", error=exc))

        t = threading.Thread(target=work, name=f"job-{name}", daemon=True)
        t.start()
        return t

    def cancel_job(self, name: str) -> bool:
        """Ask a running or waiting job to stop. It ends after the file it is working on."""
        with self._guard:
            if name not in self._running:
                return False
            self._cancel.add(name)
            return True

    def _stock(self, name: str) -> dict[str, Any]:
        """What is in the folder: the files Snugport knows, less those found missing on the last full run."""
        totals = self.state.item_totals(name)
        missing, missing_bytes = map(int, self.state.setting(f"missing:{name}", "0 0").split())
        missing = min(missing, totals["count"])
        return {"missing": missing,
                "totals": {"count": totals["count"] - missing, "bytes": max(0, totals["bytes"] - missing_bytes)}}

    def last_full(self, name: str) -> datetime | None:
        """When a photo job last went through the whole library and finished."""
        return parse(self.state.setting(f"last_full:{name}"))

    def full_due(self, job: PhotosJob | DriveJob) -> bool:
        """Is it time for a photo job that looks at its newest assets only to go through everything?"""
        if not isinstance(job, PhotosJob) or not job.recent or not job.full_every_days:
            return False
        last = self.last_full(job.name)
        return last is None or self.clock() - last >= timedelta(days=job.full_every_days)

    def _run_claimed(self, name: str, dry_run: bool, allow_deletes: bool, full: bool = False) -> dict[str, Any]:
        job = self.jobs[name]
        auth = self.auth[job.account]
        try:
            with auth.lock:  # one iCloud session per account -> one job at a time
                if (not auth.usable or not auth.loaded) and auth.check() not in ("ok", "expiring_soon"):
                    raise AuthRequired(tr("Konto '{account}' ist nicht angemeldet ({state}).", account=job.account, state=auth.current))
                if not auth.loaded:
                    raise AuthRequired(tr("Die Sitzung von '{account}' konnte nicht geladen werden: "
                                          "iCloud ist gerade nicht erreichbar.", account=job.account))
                return self._execute(job, auth, dry_run, allow_deletes, full)
        finally:
            with self._guard:
                self._running.discard(name)
                self._cancel.discard(name)

    def _execute(self, job: PhotosJob | DriveJob, auth: AuthManager, dry_run: bool, allow_deletes: bool,
                 full: bool = False) -> dict:
        full = full or self.full_due(job)
        run_id = self.state.start_run(job.name, dry_run, self.clock())
        prev = self.state.runs(job.name, 2)
        prev_status = prev[1]["status"] if len(prev) > 1 else None
        stats = self.progress[job.name] = new_stats()
        status, error, cause = "ok", "", None
        stop = lambda: job.name in self._cancel
        began = self.clock()
        if not dry_run:
            self.notifier.send("sync_started", tr("Sync gestartet: {name}", name=job.name),
                               f"{tr('Fotos') if isinstance(job, PhotosJob) else 'Drive'} · " + tr("Konto {account}", account=job.account)
                               + (" · " + tr("vollständiger Abgleich") if full and getattr(job, "recent", None) else ""),
                               account=job.account)
        try:
            if not job.target.parent.is_dir():
                # e.g. volume not mounted: creating it would fill the system partition
                raise OSError(tr("Der übergeordnete Ordner von {target} existiert nicht (Volume nicht eingehängt?).", target=job.target))
            job.target.mkdir(exist_ok=True)
            if not os.access(job.target, os.R_OK | os.W_OK | os.X_OK):
                # Checked up front: otherwise every single download fails with the same error.
                raise OSError(
                    tr("Keine Lese- und Schreibrechte auf {target}. Der Dienst läuft als Benutzer "
                       "'{user}'; dieser braucht Lesen/Schreiben auf dem Ordner.", target=job.target, user=getpass.getuser()))
            for attempt in (1, 2):
                try:
                    if isinstance(job, PhotosJob):
                        sync_photos(job, auth.provider, self.state, dry_run, stats, allow_deletes, stop, full)
                    else:
                        sync_drive(job, auth.provider, self.state, dry_run, allow_deletes, stats, stop)
                    break
                except AuthRequired:
                    # Sessions can drop in the middle of a long run. Renew silently once
                    # (stored token, or password if available) and carry on where it stopped;
                    # everything transferred so far is already recorded.
                    if attempt == 2 or auth.check() not in ("ok", "expiring_soon"):
                        raise
                    self.state.event("info", f"job:{job.name}", tr("Sitzung während des Laufs erneuert, Lauf wird fortgesetzt."))
            if stats["failed"]:
                status, error = "partial", tr("{count} Dateien fehlgeschlagen", count=stats["failed"])
        except Cancelled:
            status, error = "cancelled", tr("Vom Benutzer abgebrochen.")
        except AuthRequired as exc:
            status, error = "auth", str(exc)
        except DeleteBrake as exc:
            status, error = "blocked", str(exc)
        except (ProviderError, OSError) as exc:
            status, error, cause = "failed", str(exc), exc
        except Exception as exc:  # keep the scheduler alive, but make it visible
            log.exception("job %s crashed", job.name)
            status, error = "failed", f"{type(exc).__name__}: {exc}"
        self.progress.pop(job.name, None)
        stats["seconds"] = round((self.clock() - began).total_seconds())
        if stats.get("full") and status in GOOD and not dry_run:
            self.state.set_setting(f"last_full:{job.name}", iso(self.clock()))
            self.state.set_setting(f"missing:{job.name}", f"{stats.get('missing', 0)} {stats.get('missing_bytes', 0)}")
        self.state.finish_run(run_id, status, stats, error, self.clock())
        self.state.event("info" if status in (*GOOD, "cancelled") else "error", f"job:{job.name}",
                         (tr("Lauf {status}.", status=status + (" " + tr("(Testlauf)") if dry_run else "")) + " " + error).strip())
        if status not in ("ok", "cancelled"):
            # The dashboard's data is a database; the service log is what remains readable without it.
            # The traceback names the request that was refused; the message alone often does not.
            log.error("job %s ended as %s%s after %s s: %s%s", job.name, status, " (dry run)" if dry_run else "",
                      stats["seconds"], error, "".join(f"\n  {e}" for e in stats.get("errors", [])[:5]), exc_info=cause)
        self._after_run(job, auth, status, error, stats, prev_status, dry_run)
        return self.state.runs(job.name, 1)[0]

    def _after_run(self, job, auth, status, error, stats, prev_status, dry_run) -> None:
        key = f"sync:{job.name}:failed"
        if status == "auth":
            auth.check()  # flips the account state and sends the auth alert
        elif status == "blocked":
            self.notifier.send("delete_brake", tr("Löschbremse ausgelöst: {name}", name=job.name), error,
                               key=f"sync:{job.name}:brake", min_interval=FAIL_THROTTLE, account=job.account)
        elif status == "failed" or status == "partial":
            detail = "; ".join(stats.get("errors", [])[:3])
            self.notifier.send("sync_failed", tr("Sync fehlgeschlagen: {name}", name=job.name),
                               short_error(f"{error}{' - ' + detail if detail else ''}", 200), key=key,
                               min_interval=FAIL_THROTTLE, account=job.account)
        if status == "ok" and not dry_run:
            if self.state.notif_last(key) or prev_status in ("failed", "partial", "blocked"):
                self.notifier.send("sync_recovered", tr("Sync läuft wieder: {name}", name=job.name),
                                   tr("Der letzte Lauf war erfolgreich."), account=job.account)
            self.notifier.clear(f"sync:{job.name}:")
            self.notifier.send("sync_summary", tr("Sync erfolgreich: {name}", name=job.name), _summary(stats), account=job.account)

    def _schedule(self, job) -> tuple[str | None, int]:
        """(time of day, minutes): the job's own schedule, else its account's. A time of day wins."""
        if job.daily_at or job.interval_minutes:
            return job.daily_at, job.interval_minutes or 0
        acct = self.cfg.account(job.account)
        return acct.daily_at, acct.interval_minutes

    def schedule_text(self, job) -> str:
        daily_at, minutes = self._schedule(job)
        if daily_at:
            return tr("täglich um {time}", time=daily_at)
        return tr("alle {hours} h", hours=minutes // 60) if minutes % 60 == 0 else tr("alle {minutes} min", minutes=minutes)

    def next_due(self, name: str) -> datetime | None:
        """When the scheduler will start the job next (None = disabled).

        The schedule is the account's (an interval, or a daily time), unless the
        job sets its own. A failed run changes nothing about it: the next one starts
        at the next regular time, and whoever wants it sooner starts it by hand.
        """
        job = self.jobs[name]
        if not job.enabled:
            return None
        last = self.state.last_run(name, include_dry=False)
        if not last:
            return self.started
        started = parse(last["started"])
        daily_at, minutes = self._schedule(job)
        if daily_at:
            local = started.astimezone()
            hour, minute = map(int, daily_at.split(":"))
            due = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            return due if due > local else due + timedelta(days=1)
        return started + timedelta(minutes=minutes)

    # --- periodic work --------------------------------------------------------
    def check_auth_if_due(self) -> None:
        every = timedelta(minutes=self.cfg.auth.check_interval_minutes)
        for mgr in self.auth.values():
            last = parse(mgr.row["last_check"])
            if mgr.loaded and last is not None and self.clock() - last < every:
                continue  # (a freshly started process always loads the stored session first)
            if not mgr.lock.acquire(blocking=False):
                continue  # a job of this account is running; it reports auth loss itself
            try:
                mgr.check()
            except Exception:
                log.exception("auth check for %s crashed", mgr.name)
            finally:
                mgr.lock.release()

    def watchdog(self) -> None:
        """Alert when a job has silently stopped succeeding."""
        limit = timedelta(hours=self.cfg.stale_after_hours)
        for job in self.jobs.values():
            if not job.enabled or self.paused:
                continue
            good = [r for r in (self.state.last_run(job.name, s, include_dry=False) for s in GOOD) if r]
            ref = max((parse(r["finished"]) for r in good), default=None)
            if ref is None:
                first = self.state._all("SELECT MIN(started) AS s FROM runs WHERE job=?", (job.name,))[0]["s"]
                ref = parse(first) or self.started
            age = self.clock() - ref
            if age > limit:
                self.notifier.send(
                    "job_stale", tr("Job ohne erfolgreichen Lauf: {name}", name=job.name),
                    tr("'{name}' hatte seit {days} Tagen {hours} Stunden keinen erfolgreichen Lauf. Kontostatus: {state}.",
                       name=job.name, days=age.days, hours=age.seconds // 3600, state=self.auth[job.account].current),
                    key=f"stale:{job.name}", min_interval=STALE_THROTTLE, account=job.account)
            else:
                self.notifier.clear(f"stale:{job.name}")

    def tick(self, wait: bool = True) -> None:
        """One scheduler pass. Due jobs run in their own threads so that a
        long sync of one account never delays checks for the others."""
        self.check_auth_if_due()
        now = self.clock()
        threads = []
        for name, job in ({} if self.paused else self.jobs).items():
            due = self.next_due(name)
            if due is None or due > now or name in self._running or not self.auth[job.account].usable:
                continue
            try:
                threads.append(self.start_job(name))
            except JobBusy:
                pass
        if wait:
            for t in threads:
                t.join()
        self.watchdog()

    # --- dashboard ------------------------------------------------------------
    def clear_history(self) -> None:
        """Empty the history chart and the list of runs (see ``State.clear_runs`` for what stays)."""
        self.state.clear_runs()
        self.state.set_setting("history_cleared", str(max((r["id"] for r in self.state.runs(limit=1)), default=0)))
        self.state.event("info", "history", tr("Verlauf gelöscht."))

    def history(self, days: int = 30) -> dict[str, Any]:
        """Per local calendar day and job: files transferred, bytes, runs, failed runs."""
        today = self.clock().astimezone().date()
        dates = [today - timedelta(days=n) for n in range(days - 1, -1, -1)]
        table = {d.isoformat(): {} for d in dates}
        listed: dict[str, list] = {d.isoformat(): [] for d in dates}  # the day's runs, for a closer look
        start = datetime.combine(dates[0], datetime.min.time()).astimezone()
        cleared = int(self.state.setting("history_cleared") or 0)  # runs up to this one were cleared from the chart
        for run in self.state.runs_since(start):
            day = parse(run["started"]).astimezone().date().isoformat()
            if day not in table or run["status"] == "running" or run["id"] <= cleared:
                continue
            cell = table[day].setdefault(run["job"], {"files": 0, "files_failed": 0, "bytes": 0, "runs": 0, "failed": 0,
                                                      "last": 0, "last_failed": False})
            stats = run["stats"]
            # A run the user stopped is not a failure. One where only some files failed is.
            failed = run["status"] not in ("ok", "cancelled")
            # What arrived counts as arrived, however the run ended: one that breaks off
            # after hours has still done its work. Only files that could not be loaded differ.
            cell["files"] += stats.get("downloaded", 0) + stats.get("updated", 0)
            cell["files_failed"] += stats.get("failed", 0)
            cell["bytes"] += stats.get("bytes", 0)
            cell["runs"] += 1
            cell["failed"] += failed
            cell["last"], cell["last_failed"] = run["id"], failed  # runs come in order: the day's last one wins
            listed[day].append({"id": run["id"], "job": run["job"], "started": run["started"], "finished": run["finished"],
                                "status": run["status"], "error": run["error"],
                                "stats": {k: v for k, v in stats.items() if k not in ("errors", "plan", "plan_examples")}})
        return {"jobs": list(self.jobs),
                "days": [{"date": d, "jobs": jobs, "runs": listed[d]} for d, jobs in table.items()]}

    @property
    def busy(self) -> bool:
        return bool(self._running)

    def status(self) -> dict[str, Any]:
        jobs = []
        for name, job in self.jobs.items():
            last = self.state.last_run(name)
            good = [r for r in (self.state.last_run(name, s, include_dry=False) for s in GOOD) if r]
            jobs.append({
                "name": name,
                "kind": job.kind,
                "account": job.account,
                "target": str(job.target),
                "enabled": job.enabled,
                "schedule": self.schedule_text(job),
                "running": name in self._running,
                # claimed, but another job of its account is at work: one iCloud session, one job at a time
                "waiting": name in self._running and name not in self.progress and any(
                    other in self.progress and self.jobs[other].account == job.account for other in self._running),
                "running_dry": self._dry.get(name, False) if name in self._running else None,
                "progress": self.progress.get(name),
                "blocked_by_auth": not self.auth[job.account].usable,
                "next_due": iso(self.next_due(name)),
                "recent": getattr(job, "recent", None),
                "full_every_days": getattr(job, "full_every_days", None),
                "last_full": iso(self.last_full(name)),
                "full_due": self.full_due(job),
                "last_run": last,
                "last_success": max((r["finished"] for r in good), default=None),
                **self._stock(name),
            })
        accounts = [m.snapshot() for m in self.auth.values()]
        problems = [a["name"] for a in accounts if a["state"] not in ("ok", "expiring_soon", "unknown")]
        problems += [j["name"] for j in jobs if j["last_run"] and j["last_run"]["status"] in ("failed", "blocked")]
        return {
            "version": __version__,
            "now": iso(self.clock()),
            "started": iso(self.started),
            "paused": self.paused,
            "healthy": not problems,
            "problems": problems,
            "accounts": accounts,
            "jobs": jobs,
            "channels": [{"name": c.name or c.type, "type": c.type, "events": c.events} for c in self.cfg.notifications],
            "events": self.state.events(60),
            "runs": self.state.runs(limit=25),
        }
