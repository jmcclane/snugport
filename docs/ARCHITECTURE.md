# Architecture

**English** | [Deutsch](ARCHITECTURE.de.md)

This document describes how Snugport is built and why.

## Overview

Snugport is a single Python service. It holds one session per Apple account, runs sync jobs on a
schedule, records what it did in a SQLite database and serves a dashboard.

```
┌───────────────────────── snugport ─────────────────────────┐
│  Web dashboard / JSON API (FastAPI)       CLI              │
│        │                                  │                │
│  ┌─────▼──────────── Service / scheduler ─▼─────────────┐  │
│  │  AuthManager      Sync jobs           Watchdog       │  │
│  │  (state machine)  ├ Photos            (stale jobs)   │  │
│  │                   └ Drive                            │  │
│  └─────┬──────────────────┬──────────────────┬──────────┘  │
│   Provider             State (SQLite)     Notifier         │
│   ├ pyicloud           runs, events,      e-mail, DSM,     │
│   └ fake (demo/tests)  files, session     ntfy, Telegram,  │
│                                           Pushover, ...    │
└────────────────────────────────────────────────────────────┘
```

| Module | Role |
|---|---|
| `snugport/service.py` | Scheduler, job execution, watchdog |
| `snugport/auth.py` | Session state per account, renewal, warnings |
| `snugport/sync/photos.py`, `snugport/sync/drive.py` | The two job types |
| `snugport/sync/common.py` | Downloads, path safety, trash, delete guard |
| `snugport/providers/` | Access to iCloud behind one interface (`base.py`) |
| `snugport/state.py` | SQLite: runs, events, known files, dashboard sessions |
| `snugport/notify.py` | Notification channels |
| `snugport/web.py`, `snugport/dashboard.html`, `snugport/login.html` | JSON API, the single-page dashboard and its sign-in page |
| `snugport/runtime.py` | Holds the running service, swaps it when the configuration is saved, dashboard password |
| `snugport/i18n.py`, `snugport/messages_en.json`, `snugport/ui_en.json` | English texts of the service and of the pages |
| `snugport/config.py` | Configuration model (YAML) |

## Design decisions

**Native DSM package with its own runtime.** The package ships a standalone CPython and all
dependencies as binary wheels. It needs neither Docker nor a Python from another package source,
and runs as the unprivileged package user `snugport`. There is one package per CPU family
(x86_64, aarch64), as Synology requires for binary packages, plus a universal fallback package.

**pyicloud behind a provider interface.** Apple offers no official API; every tool of this kind
talks to the private web API of icloud.com. Snugport uses
[pyicloud](https://github.com/timlaing/pyicloud) because it is actively maintained and covers
photos, Drive and the sign-in variants in one session. All calls go through
`providers/pyicloud_provider.py`; the rest of the code only knows the interface in
`providers/base.py`. A second provider, `fake`, simulates iCloud for the demo and the tests.
When Apple changes the API, updating usually means raising the pinned version in
`packaging/requirements.lock` and rebuilding the package.

**SQLite as the only state.** Runs, events and the list of known files live in one database
file in the package's data directory. The Apple session is stored next to it.

**Dashboard sign-in with sessions.** The dashboard has one user and a password, stored as a
salted hash. Signing in sets a session cookie; the sessions are kept in the database as hashes
and survive a restart. Repeated wrong attempts lock the sign-in for a growing time.

**Written in German, looked up for English.** The texts of the service and of the pages are
German in the code. With `language: en` they are looked up in a table, and a text without an
entry appears in German rather than not at all. A test checks that every text has an entry.

## Sign-in and session monitoring

States per account: `ok` → `expiring_soon` → `needs_2fa` / `needs_password` / `error`.

- **Active check** every 60 minutes (configurable) without a new sign-in attempt, so no
  verification codes are pushed to devices.
- **Three levels of renewal**, from silent to manual:
  1. the stored session token (no password needed, happens automatically),
  2. a password sign-in without a code while Apple still trusts the session (only if a password
     is available),
  3. password and verification code in the dashboard.
- **Never more than one automatic attempt.** If Apple asks for a code, Snugport waits for the
  user. Repeated attempts would flood devices with codes and can lock the account.
- **Early warning** `warn_days_before_expiry` days before the expected expiry. Apple does not
  publish the session lifetime. Snugport starts with `session_lifetime_days` and then measures
  how long a session really lasted; that value applies from the next cycle on.
- **Deliberate renewal** ends the old session so that Apple asks for a code and a new trust
  period starts at a time of the user's choosing.
- **Immediate alert** on a state change, a **reminder** every 24 hours, an **all-clear** after
  renewal.
- **Jobs pause** while an account is not signed in. The watchdog additionally reports a job
  that has had no successful run for too long.
- The Apple password is kept in memory only (or, by explicit choice, read from
  `password_file`), never in the database.

## Sync safety

- **Photos** are kept by default: deleting a photo in iCloud does not delete it locally
  (`on_remote_delete: keep`).
- **Drive** mirrors deletions into a trash folder (`.snugport-trash/`) by default instead of
  removing files.
- **Drive names** are kept as they are in iCloud, except for white space at the start or end
  of a folder or file name. DSM renames such a folder while it is being filled, so Snugport
  leaves that white space out. Names that meet this way are told apart with ` (2)`.
- **Delete guard:** a run stops if it would remove more than 10 % of the files or more than 50
  files (both configurable).
- **Deleted on the NAS stays deleted:** a photo removed from the target folder by hand is not
  downloaded again unless the job says so (`redownload_missing`).
- **Dry run** for every job: shows what would happen without changing anything.
- **Atomic downloads:** a file is written to `<name>.part`, its size is checked, and only then
  is it moved into place.
- **Path protection:** names from iCloud cannot place files outside the job's target folder.

## Photo layout

With `one_visible_file` (the default) a target folder holds one visible file per photo or
video: the edited version if there is one, otherwise the original. The original of an edited
item and the RAW file of a RAW+JPEG pair are stored beside it with the ending `.original`.
Photo galleries such as Synology Photos index normal media files but ignore files with an
unknown ending, so nothing is shown twice and nothing is lost.

A Live Photo consists of a still and a video. Galleries pair the two by an identifier stored in
both files. For an edited Live Photo, Snugport downloads the video that belongs to the edited
still, so that the pair still matches.

When Snugport replaces a file under the same name, it removes Synology's per-file cache entry
(`@eaDir/<name>/`) first. Otherwise DSM keeps showing what it read from the old file.

## Out of scope

- Upload into the photo library and two-way sync.
- Accounts with Advanced Data Protection.
