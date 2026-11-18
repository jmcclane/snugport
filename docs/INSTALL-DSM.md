# Installation on Synology DSM 7.2+

**English** | [Deutsch](INSTALL-DSM.de.md)

The dashboard starts in German and can be switched to English (step 3). This guide uses the
English labels.

## Requirements

- DSM 7.2 or newer and a 64-bit CPU (Intel/AMD or ARM). 32-bit models are rejected.
- An Apple ID with two-factor authentication and an Apple device that receives the code.
- *Advanced Data Protection* must be off and *Access iCloud Data on the Web* must be on.

## 1. Choose the package

The packages are built with `packaging/build_spk.py` (see [README](../README.md#development))
and are then found in `dist/`.

| File in `dist/` | For |
|---|---|
| `icloudharbor-0.1.0-x86_64.spk` | Intel/AMD models (most Plus models) |
| `icloudharbor-0.1.0-aarch64.spk` | 64-bit ARM models (for example Realtek RTD1619B) |
| `icloudharbor-0.1.0-noarch.spk` | Fallback package with both runtimes, in case DSM rejects the matching file as "not compatible" |

*Control Panel › Info Center* shows the CPU type.

## 2. Install

1. Open *Package Center › Manual Install* and select the file.
2. Confirm the warning about the unknown publisher (every third-party package shows it).
3. Set a **dashboard password** in the wizard (at least 8 characters).
4. The installation tests itself. If the self-test fails, it aborts with a message instead of
   leaving a broken package behind.

The package creates the shared folder **`icloud-harbor`** and gives the package user
`icloudharbor` write access to it. For other folders: *Control Panel › Shared Folder › Edit ›
Permissions*, select "System internal user" at the top and give `icloudharbor` read/write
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
       target: /volume1/icloud-harbor/Photos
   drive:
     - name: drive
       account: john
       target: /volume1/icloud-harbor/Drive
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

With `password_file: /path/to/file` on the account, Harbor can renew an expired short session
by itself while Apple still trusts the session. That saves manual steps but puts the password
on the NAS in plain text. The file must be readable by `icloudharbor`.

### Taking over existing folders

Harbor can sync into a folder that another tool filled before, and it recognises what is
already there. **Always look at the dry run first:** "adopted" means recognised, "new" means it
will be downloaded.

**Photos from icloudpd.** Set up the photo job the way icloudpd ran:

| icloudpd | Harbor |
|---|---|
| `--folder-structure "{:%Y/%m}"` | Folder structure "Year / month" |
| original and edit side by side as two files | In the view *Advanced (YAML)*: `one_visible_file: false` |
| `--size adjusted --size original` | Versions: original and edited version |
| `--live-photo-mov-filename-policy suffix` (default) | Name of the Live Photo video: `IMG_1234_HEVC.MOV` |
| `--recent 500` | Scope: only the most recently added (500) or the whole library |

A file is recognised by folder, name and size. Harbor allows for two icloudpd peculiarities:
JPEGs that grew by a few bytes through `--set-exif-datetime`, and the name
`IMG_1234-<size>.JPG` for a second photo with the same name. Files whose name contained
umlauts or other special characters are not recognised: icloudpd removes these characters,
Harbor keeps them, so such photos are downloaded once more.

**Files from rclone.** Point the Drive job at the existing folder. Identical files are taken
over. If an existing file differs (for example after an interrupted transfer), Harbor downloads
the version from iCloud and moves the existing one to `.harbor-trash/`. Files that no longer
exist in iCloud are left alone, because Harbor only manages what it downloaded or took over
itself. Exclude patterns of the previous tool belong in the field "Do not sync".

Two tools should never write to the same folder at the same time. Switch the previous tool off
only after Harbor has run without errors for a few days.

## Operation

- **HTTPS:** the dashboard speaks HTTP; for encrypted access see
  [Dashboard over HTTPS](#dashboard-over-https). Do not expose port 8477 to the internet.
- **Signing in:** without "stay signed in" a session ends after 12 hours or when the browser
  is closed, with it 30 days after the last use. After five wrong attempts the sign-in is
  locked, for one minute at first and up to 15 minutes on further wrong attempts; configured
  channels report it.
- **Firewall:** if the DSM firewall is active, allow the application "iCloud Harbor".
- **Port:** 8477 is fixed in the package (icon, firewall rule). Do not change `ui.port` in the
  configuration.
- **Language:** *Configuration › Channels and monitoring › Language*. It applies to the
  dashboard, its messages and the notifications. Events already logged keep their language.
- **Package data:** `/var/packages/icloudharbor/var/` holds `config.yaml`, `harbor.db` (runs,
  events, file list, dashboard sessions), `sessions/` (Apple session), `ui_password` (the
  dashboard password as a hash) and `harbor.log`.
- **Updating:** install the new `.spk` manually. Settings, session and dashboard password are
  kept.
- **Changing the dashboard password:** in the dashboard under *Configuration › Channels and
  monitoring › Dashboard access*. All other devices are signed out afterwards. If the
  password is forgotten, via SSH (this also lifts a lock):

  ```bash
  sudo -u icloudharbor /var/packages/icloudharbor/target/bin/harbor set-ui-password
  ```

## Dashboard over HTTPS

DSM's reverse proxy accepts the encrypted connection and passes it on to Harbor inside the NAS.

1. *Control Panel › Login Portal › Advanced › Reverse Proxy › Create*.
2. **Source:** protocol `HTTPS`, a hostname such as `harbor.<your-name>.synology.me` or empty,
   a free port (for example `8478`). **Destination:** protocol `HTTP`, hostname `localhost`,
   port `8477`.
3. Under *Security › Certificate › Settings*, assign a valid certificate to the new entry.
4. Open `https://<hostname>:<port>` and sign in. Only once that works:
5. In the dashboard, under *Dashboard access*, turn on **HTTPS only** and save. The
   browser then never sends the session unencrypted; signing in via `http://<nas-ip>:8477`
   is no longer possible.

To undo it after locking yourself out: remove the line `https_only: true` under `ui:` in
`/var/packages/icloudharbor/var/config.yaml` and restart the package.

## Troubleshooting

```bash
sudo -u icloudharbor /var/packages/icloudharbor/target/bin/harbor selftest
```

```bash
sudo tail -n 50 /var/packages/icloudharbor/var/harbor.log
```

```bash
sudo -u icloudharbor /var/packages/icloudharbor/target/bin/harbor check
```

| Symptom | Cause and remedy |
|---|---|
| "Not compatible" during installation | The platform name is missing from the package's list: use the `noarch` package. The platform name is in the line `unique=` of `/etc.defaults/synoinfo.conf` and then belongs in `VARIANTS` in `packaging/build_spk.py` |
| Package does not start | Port 8477 is in use or the configuration is broken; see `harbor.log` |
| Job "Failed": "The parent folder of … does not exist" | Wrong target path or volume not mounted; Harbor deliberately does not create volumes |
| Job "Delete guard" | Many files are suddenly missing in iCloud. Check, then choose "Allow deletions" in the dashboard |
| No write access | Give the user `icloudharbor` permissions on the shared folder |
| Banner "The configuration file is invalid" | Correct it in the tab *Configuration*; until then the service runs without jobs |
