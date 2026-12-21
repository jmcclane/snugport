# Installation on Synology DSM 7.2+

**English** | [Deutsch](INSTALL-DSM.de.md)

The dashboard starts in German and can be switched to English (step 3). This guide uses the
English labels.

## Requirements

- DSM 7.2 or newer and a 64-bit CPU (Intel/AMD or ARM). 32-bit models are rejected.
- An Apple ID with two-factor authentication and an Apple device that receives the code.
- *Advanced Data Protection* must be off and *Access iCloud Data on the Web* must be on.

## 1. Choose the package

The packages are attached to the [releases](https://github.com/jmcclane/snugport/releases),
together with a file of their SHA-256 checksums. They can also be built with
`packaging/build_spk.py` (see [README](../README.md#development)) and are then found in `dist/`.

| File | For |
|---|---|
| `snugport-0.1.0-x86_64.spk` | Intel/AMD models (most Plus models) |
| `snugport-0.1.0-aarch64.spk` | 64-bit ARM models (for example Realtek RTD1619B) |
| `snugport-0.1.0-noarch.spk` | Fallback package with both runtimes, in case DSM rejects the matching file as "not compatible" |

*Control Panel › Info Center* shows the CPU type.

## 2. Install

1. Open *Package Center › Manual Install* and select the file.
2. Confirm the warning about the unknown publisher (every third-party package shows it).
3. Set a **dashboard password** in the wizard (at least 8 characters).
4. The installation tests itself. If the self-test fails, it aborts with a message instead of
   leaving a broken package behind.

The package creates the shared folder **`snugport`** and gives the package user
`snugport` write access to it. For other folders: *Control Panel › Shared Folder › Edit ›
Permissions*, select "System internal user" at the top and give `snugport` read/write
access.

## 3. Set up

1. Open `http://<nas-ip>:8477` (or the icon in the DSM main menu). The user is `admin`, the
   password is the one from the wizard.
2. **English:** open *Konfiguration › Kanäle und Überwachung › Sprache*, choose *English* and
   save with *Prüfen und speichern*. The dashboard, its messages and the notifications are
   English from then on.
3. **Configuration:** create the account, jobs and notifications in the form. The view
   *Advanced (YAML)* shows the same configuration as text. The minimum looks like this:

   ```yaml
   accounts:
     - name: john
       apple_id: name@example.com
   photos:
     - name: photos
       account: john
       target: /volume1/snugport/Photos
   drive:
     - name: drive
       account: john
       target: /volume1/snugport/Drive
   notifications:
     - type: ntfy
       topic: a-long-secret-topic
   ```

4. **Overview › Sign in:** enter the Apple password, then the six-digit code from the device.
5. Start a **Dry run** for each job (under *More*). It shows what would be downloaded without
   changing anything.
6. Use **Send test message** to make sure alerts arrive.

### Storing the password or not

By default the Apple password is kept in memory only. After a restart the stored session
continues; password and code have to be entered again only when Apple ends the session.

With `password_file: /path/to/file` on the account, Snugport can renew an expired short session
by itself while Apple still trusts the session. That saves manual steps but puts the password
on the NAS in plain text. The file must be readable by `snugport`.

### Taking over existing folders

Snugport can sync into a folder that another tool filled before, and it recognises what is
already there. **Always look at the dry run first:** "adopted" means recognised, "new" means it
will be downloaded.

**Photos from icloudpd.** Set up the photo job the way icloudpd ran:

| icloudpd | Snugport |
|---|---|
| `--folder-structure "{:%Y/%m}"` | Folder structure "Year / month" |
| original and edit side by side as two files | In the view *Advanced (YAML)*: `one_visible_file: false` |
| `--size adjusted --size original` | Versions: original and edited version |
| `--live-photo-mov-filename-policy suffix` (default) | Name of the Live Photo video: `IMG_1234_HEVC.MOV` |
| `--recent 500` | Scope: only the most recently added (500) or the whole library |

A file is recognised by folder, name and size. Snugport allows for two icloudpd peculiarities:
JPEGs that grew by a few bytes through `--set-exif-datetime`, and the name
`IMG_1234-<size>.JPG` for a second photo with the same name. Files whose name contained
umlauts or other special characters are not recognised: icloudpd removes these characters,
Snugport keeps them, so such photos are downloaded once more.

**Files from rclone.** Point the Drive job at the existing folder. Identical files are taken
over. If an existing file differs (for example after an interrupted transfer), Snugport downloads
the version from iCloud and moves the existing one to `.snugport-trash/`. Files that no longer
exist in iCloud are left alone, because Snugport only manages what it downloaded or took over
itself. Exclude patterns of the previous tool belong in the field "Do not sync".

Two tools should never write to the same folder at the same time. Switch the previous tool off
only after Snugport has run without errors for a few days.

## Operation

- **HTTPS:** the dashboard speaks HTTP; for encrypted access see
  [Dashboard over HTTPS](#dashboard-over-https). Do not expose port 8477 to the internet.
- **Signing in:** without "stay signed in" a session ends after 12 hours or when the browser
  is closed, with it 30 days after the last use. After five wrong attempts the sign-in is
  locked, for one minute at first and up to 15 minutes on further wrong attempts; configured
  channels report it.
- **Firewall:** if the DSM firewall is active, allow the application "Snugport".
- **Port:** 8477 is fixed in the package (icon, firewall rule). Do not change `ui.port` in the
  configuration.
- **Language:** *Configuration › Channels and monitoring › Language*. It applies to the
  dashboard, its messages and the notifications. Events already logged keep their language.
- **Package data:** `/var/packages/snugport/var/` holds `config.yaml`, `snugport.db` (runs,
  events, file list, dashboard sessions), `sessions/` (Apple session), `ui_password` (the
  dashboard password as a hash) and `snugport.log`.
- **Updating:** install the new `.spk` manually. Settings, session and dashboard password are
  kept.
- **Changing the dashboard password:** in the dashboard under *Configuration › Channels and
  monitoring › Dashboard access*. All other devices are signed out afterwards. If the
  password is forgotten, via SSH (this also lifts a lock):

  ```bash
  sudo -u snugport /var/packages/snugport/target/bin/snugport set-ui-password
  ```

## Dashboard over HTTPS

DSM's reverse proxy accepts the encrypted connection and passes it on to Snugport inside the NAS.

1. *Control Panel › Login Portal › Advanced › Reverse Proxy › Create*.
2. **Source:** protocol `HTTPS`, a hostname such as `snugport.<your-name>.synology.me` or empty,
   a free port (for example `8478`). **Destination:** protocol `HTTP`, hostname `localhost`,
   port `8477`.
3. Under *Security › Certificate › Settings*, assign a valid certificate to the new entry.
4. Open `https://<hostname>:<port>` and sign in. Only once that works:
5. In the dashboard, under *Dashboard access*, turn on **HTTPS only** and save. The
   browser then never sends the session unencrypted; signing in via `http://<nas-ip>:8477`
   is no longer possible.

To undo it after locking yourself out: remove the line `https_only: true` under `ui:` in
`/var/packages/snugport/var/config.yaml` and restart the package.

## Troubleshooting

```bash
sudo -u snugport /var/packages/snugport/target/bin/snugport selftest
```

```bash
sudo tail -n 50 /var/packages/snugport/var/snugport.log
```

```bash
sudo -u snugport /var/packages/snugport/target/bin/snugport check
```

| Symptom | Cause and remedy |
|---|---|
| "Not compatible" during installation | The platform name is missing from the package's list: use the `noarch` package. The platform name is in the line `unique=` of `/etc.defaults/synoinfo.conf` and then belongs in `VARIANTS` in `packaging/build_spk.py` |
| Package does not start | Port 8477 is in use or the configuration is broken; see `snugport.log` |
| Job "Failed": "The parent folder of … does not exist" | Wrong target path or volume not mounted; Snugport deliberately does not create volumes |
| Job "Delete guard" | Many files are suddenly missing in iCloud. Check, then choose "Allow deletions" in the dashboard |
| Photo job "Failed": "Apple has not prepared the photo library for web access yet" | The photos of this Apple ID have never been opened on the web. Open Photos on icloud.com once with this Apple ID, then repeat the run |
| No write access | Give the user `snugport` permissions on the shared folder |
| Banner "The configuration file is invalid" | Correct it in the tab *Configuration*; until then the service runs without jobs |
