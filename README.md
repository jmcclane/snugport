# Snugport

iCloud Photos and Drive for your Synology NAS.

**English** | [Deutsch](README.de.md)

[![Tests](https://github.com/jmcclane/snugport/actions/workflows/tests.yml/badge.svg)](https://github.com/jmcclane/snugport/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)

Snugport downloads **iCloud Photos** and **iCloud Drive** to a Synology NAS. It runs as a
native **DSM 7.2+ package**, without Docker. Its focus is the Apple sign-in: Snugport checks the
session continuously, warns before it expires, reports at once when a new verification code is
needed, and shows everything in a dashboard.

> **Status: beta (0.1.0).** The package, its scripts and the sync logic are covered by automated
> tests (see [What is tested](#what-is-tested)). Photo sync and Drive sync have been run on a real
> DSM 7.4 system against a real Apple account. Other NAS models and DSM versions are unverified.
> Keep an independent backup of your data until you trust the setup.

## Features

- **Photos:** photos, videos and Live Photo videos, sorted into `year/month` folders. By default
  Snugport stores what the Photos app shows: the edited version if there is one, otherwise the
  original. The untouched original of an edited item and the RAW file of a RAW+JPEG pair can be
  kept as well (`versions`).
- **Gallery-friendly layout** (`one_visible_file`): one visible file per photo or video, so a
  gallery such as Synology Photos shows no doubles. Extra originals lie beside it with the
  ending `.original`, which galleries ignore. A Live Photo's still and video carry matching
  identifiers so that a gallery can show them as one item.
- **Drive** as a download mirror, including app folders such as Pages.
- **Deletions are your choice** per job (`on_remote_delete`): `keep` (stays on the NAS; default
  for photos), `trash` (moves to `.snugport-trash/`; default for Drive) or `delete`. A **delete
  guard** stops runs that would remove an unusual amount. A photo job with short runs follows
  deletions on its full runs only.
- **Deleted on the NAS stays deleted:** a photo removed from the folder by hand is not loaded
  again, even if it is edited in iCloud later (`redownload_missing` turns that around). The
  dashboard shows how many files the last full run found missing.
- **Changes in iCloud** to files already downloaded are detected and downloaded again. A
  corrected capture date moves a photo's files to the matching folder.
- **Short daily runs:** a photo job can look at the most recently added items only and still
  go through the whole library every few days (`recent`, `full_every_days`).
- **Several Apple accounts**, each with its own sign-in, schedule (interval or time of day),
  jobs, target folders and notification choices. A job can have a schedule of its own.
- **Existing folders can be taken over:** files already present, for example from icloudpd or
  rclone, are recognised by name, folder and size instead of being downloaded again.
- **Session monitoring:** hourly check without a sign-in attempt, early warning days before the
  expected expiry, immediate alert on expiry, daily reminder, all-clear. Snugport measures how
  long sessions really last and uses that for the next warning.
- **Notifications** by e-mail, DSM, ntfy, Telegram, Pushover, Discord or webhook: always for
  problems, optionally for every start and every successful run with its numbers.
- **Watchdog:** an alert when a job has had no successful run for 48 hours.
- **Dashboard** (port 8477): accounts, session age, jobs with live progress, a history of up
  to a year with each day's runs, events and a dry run. Automatic runs can be paused and a
  running job cancelled. Changes with a wider effect are named and confirmed before saving.
- **Sign-in page** with "stay signed in", sign-out, password change in the dashboard and a lock
  after repeated wrong attempts; HTTPS only if wanted.
- **German or English:** the language of the dashboard, of messages and of notifications is a
  setting (`language: en`), German being the default.
- **Configuration by form** (one tab per account) or as YAML in the advanced view. Both show
  the same configuration.

## Limitations

- Download only: no upload to iCloud and no two-way sync.
- Accounts with **Advanced Data Protection** are not supported.
- SMS-only two-factor authentication and security keys are not supported in the dashboard.
- Snugport uses the same unofficial web API as icloud.com, through
  [pyicloud](https://github.com/timlaing/pyicloud). Apple can change it at any time.

## Installation on the NAS

Full guide: [docs/INSTALL-DSM.md](docs/INSTALL-DSM.md). In short:

1. Download the package for your CPU from the
   [releases](https://github.com/jmcclane/snugport/releases): `…-x86_64.spk` (Intel/AMD) or
   `…-aarch64.spk` (ARM). The packages can also be built from source (see
   [Development](#development)).
2. In DSM open *Package Center › Manual Install*, select the file and set a dashboard password.
3. Open `http://<nas>:8477` (user `admin`), add an account and its jobs under *Configuration*,
   then sign in to Apple under *Overview*.

The dashboard starts in German. To switch to English, open *Konfiguration › Kanäle und
Überwachung › Sprache*, choose *English* and save with *Prüfen und speichern*.

## Try it without a NAS

The demo uses a simulated iCloud account and needs no Apple ID. Set up the environment as
described under [Development](#development), then run:

```bash
.venv/bin/python -m snugport -c demo/config.yaml serve
```

Open `http://localhost:8477`. The password of the demo account is `demo` and the verification
code is `123456`. "Simulate expiry" ("Ablauf simulieren" in German) shows the session monitoring
at work. For an English dashboard add the line `language: en` to `demo/config.yaml`.

## Development

Requires Python 3.12 or newer.

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

```bash
.venv/bin/python -m pytest
```

```bash
.venv/bin/python packaging/build_spk.py
```

```bash
.venv/bin/python packaging/vm/run_vm_test.py aarch64
```

The VM test needs `qemu` and installs the package in a throwaway virtual machine (Debian 12).

## What is tested

| Level | How | What it covers |
|---|---|---|
| Sync and sign-in logic | `tests/test_auth.py`, `tests/test_sync.py` with a simulated iCloud | States, reminders, early warning, trash, delete guard, path protection, scheduler |
| Dashboard and API | `tests/test_web.py` | Sign-in, sessions, lock after wrong attempts, CSRF protection, configuration editor, error cases |
| Languages | `tests/test_i18n.py` | Every text of the dashboard, the sign-in page and the service has an English one |
| pyicloud adapter | `tests/test_pyicloud_adapter.py` against the library's real classes, without network | Calls and signatures match the pinned pyicloud version |
| Package contents | `tests/test_spk.py` | Structure, INFO fields, CPU type of every binary, glibc requirement |
| Package scripts | `tests/test_scripts.py` in sh, bash and dash | Install, start/stop/status, port conflict, stale PID, upgrade |
| Runtime on Linux | `packaging/vm/` in qemu, x86_64 and aarch64 | Install as an unprivileged user, self-test, sync, notification, crash, restart, upgrade |

The tests run on GitHub Actions on every push: with Python 3.12 and exactly the bundled versions,
including a package build, and with Python 3.14 and current versions.

Not covered by automated tests: installation through the DSM Package Center and anything that
needs a real Apple account.

## Documentation

- [Installation on Synology DSM](docs/INSTALL-DSM.md)
- [Architecture](docs/ARCHITECTURE.md)

## License and disclaimer

[MIT](LICENSE). Snugport is not affiliated with Apple or Synology.
