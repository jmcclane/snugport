# Snugport

iCloud Fotos und Drive für das Synology-NAS.

[English](README.md) | **Deutsch**

[![Tests](https://github.com/jmcclane/snugport/actions/workflows/tests.yml/badge.svg)](https://github.com/jmcclane/snugport/actions/workflows/tests.yml)
[![Lizenz: MIT](https://img.shields.io/badge/Lizenz-MIT-blue)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)

Snugport lädt **iCloud Fotos** und **iCloud Drive** auf ein Synology-NAS. Es läuft als
natives **DSM‑7.2+-Paket**, ohne Docker. Der Schwerpunkt liegt auf der Apple-Anmeldung: Snugport
prüft die Sitzung laufend, warnt vor dem Ablauf, meldet sofort, wenn ein neuer Bestätigungscode
nötig ist, und zeigt alles in einem Dashboard.

> **Status: Beta (0.1.0).** Paket, Skripte und Sync-Logik sind durch automatisierte Tests
> abgedeckt (siehe [Was getestet ist](#was-getestet-ist)). Foto-Sync und Drive-Sync liefen auf einem
> echten DSM‑7.4-System gegen ein echtes Apple-Konto. Andere NAS-Modelle und DSM-Versionen sind
> ungeprüft. Bis das Vertrauen in die Einrichtung da ist, sollte eine unabhängige Sicherung der
> Daten bestehen.

## Funktionen

- **Fotos:** Fotos, Videos und Live-Photo-Videos, sortiert in Ordner nach `Jahr/Monat`.
  Standardmäßig speichert Snugport, was die Fotos-App zeigt: die bearbeitete Fassung, falls es
  eine gibt, sonst das Original. Das unveränderte Original bearbeiteter Aufnahmen und die
  RAW-Datei eines RAW+JPEG-Paars lassen sich zusätzlich aufbewahren (`versions`).
- **Galerie-freundliche Ablage** (`one_visible_file`): eine sichtbare Datei pro Foto oder Video,
  damit eine Galerie wie Synology Photos keine Doppelten zeigt. Zusätzliche Originale liegen
  mit der Endung `.original` daneben, die Galerien ignorieren. Standbild und Video eines Live
  Photos tragen passende Kennungen, damit eine Galerie sie als einen Eintrag zeigen kann.
- **Drive** als Download-Spiegel, einschließlich App-Ordnern wie Pages.
- **Löschungen sind wählbar** pro Job (`on_remote_delete`): `keep` (bleibt auf dem NAS; Standard
  bei Fotos), `trash` (wandert nach `.snugport-trash/`; Standard bei Drive) oder `delete`. Eine
  **Löschbremse** stoppt Läufe, die auffällig viel entfernen würden. Ein Foto-Job mit kurzen
  Läufen vollzieht Löschungen nur bei seinen vollständigen Abgleichen nach.
- **Auf dem NAS gelöscht bleibt gelöscht:** Ein von Hand aus dem Ordner entferntes Foto wird
  nicht erneut geladen, auch wenn es später in iCloud bearbeitet wird (`redownload_missing`
  kehrt das um). Das Dashboard zeigt, wie viele Dateien beim letzten vollständigen Abgleich
  fehlten.
- **Änderungen in iCloud** an schon geladenen Dateien werden erkannt und neu geladen. Ein
  korrigiertes Aufnahmedatum verschiebt die Dateien eines Fotos in den passenden Ordner.
- **Kurze tägliche Läufe:** Ein Foto-Job kann nur die zuletzt hinzugefügten Aufnahmen prüfen
  und trotzdem alle paar Tage die ganze Mediathek abgleichen (`recent`, `full_every_days`).
- **Mehrere Apple-Konten**, jedes mit eigener Anmeldung, eigenem Zeitplan (Abstand oder
  Uhrzeit), eigenen Jobs, Zielordnern und eigener Auswahl der Benachrichtigungen. Ein Job kann
  einen eigenen Zeitplan haben.
- **Bestehende Ordner lassen sich übernehmen:** Vorhandene Dateien, etwa aus icloudpd oder
  rclone, werden an Name, Ordner und Größe erkannt und nicht neu geladen.
- **Sitzungsüberwachung:** stündliche Prüfung ohne Anmeldeversuch, Vorwarnung Tage vor dem
  erwarteten Ablauf, Sofortmeldung beim Ablauf, tägliche Erinnerung, Entwarnung. Snugport misst,
  wie lange Sitzungen tatsächlich halten, und nutzt das für die nächste Vorwarnung.
- **Benachrichtigungen** per E-Mail, DSM, ntfy, Telegram, Pushover, Discord oder Webhook: immer
  bei Problemen, auf Wunsch auch bei jedem Start und bei jedem erfolgreichen Lauf mit Zahlen.
- **Watchdog:** Meldung, wenn ein Job 48 Stunden lang keinen erfolgreichen Lauf hatte.
- **Dashboard** (Port 8477): Konten, Sitzungsalter, Jobs mit Live-Fortschritt, Verlauf über
  bis zu ein Jahr mit den Läufen jedes Tages, Ereignisse und Testlauf. Automatische Läufe lassen
  sich anhalten, ein laufender Job abbrechen. Änderungen mit größerer Wirkung werden vor dem
  Speichern benannt und bestätigt.
- **Anmeldeseite** mit „Angemeldet bleiben“, Abmelden, Passwortwechsel im Dashboard und einer
  Sperre nach wiederholten Fehlversuchen; auf Wunsch nur über HTTPS.
- **Deutsch oder Englisch:** Die Sprache von Dashboard, Meldungen und Benachrichtigungen ist
  eine Einstellung (`language: en`), Standard ist Deutsch.
- **Konfiguration per Formular** (ein Tab pro Konto) oder als YAML in der erweiterten Ansicht.
  Beide zeigen dieselbe Konfiguration.

## Einschränkungen

- Nur Download: kein Upload nach iCloud und kein Zwei-Wege-Sync.
- Konten mit **Erweitertem Datenschutz** (Advanced Data Protection) werden nicht unterstützt.
- Zwei-Faktor-Anmeldung nur per SMS und Sicherheitsschlüssel werden im Dashboard nicht
  unterstützt.
- Snugport nutzt über [pyicloud](https://github.com/timlaing/pyicloud) dieselbe inoffizielle
  Web-Schnittstelle wie icloud.com. Apple kann sie jederzeit ändern.

## Installation auf dem NAS

Ausführliche Anleitung: [docs/INSTALL-DSM.de.md](docs/INSTALL-DSM.de.md). Kurzfassung:

1. Das zur CPU passende Paket von den
   [Releases](https://github.com/jmcclane/snugport/releases) laden: `…-x86_64.spk` (Intel/AMD)
   oder `…-aarch64.spk` (ARM). Die Pakete lassen sich auch aus den Quellen bauen (siehe
   [Entwicklung](#entwicklung)).
2. In DSM *Paket-Zentrum › Manuelle Installation* öffnen, die Datei auswählen und ein
   Dashboard-Passwort vergeben.
3. `http://<nas>:8477` öffnen (Benutzer `admin`), unter *Konfiguration* Konto und Jobs
   eintragen, dann unter *Übersicht* bei Apple anmelden.

## Ohne NAS ausprobieren

Die Demo nutzt ein simuliertes iCloud-Konto und braucht keine Apple-ID. Umgebung wie unter
[Entwicklung](#entwicklung) einrichten, dann starten:

```bash
.venv/bin/python -m snugport -c demo/config.yaml serve
```

`http://localhost:8477` öffnen. Das Passwort des Demo-Kontos ist `demo`, der Bestätigungscode
`123456`. „Ablauf simulieren“ zeigt die Sitzungsüberwachung in Aktion.

## Entwicklung

Voraussetzung ist Python 3.12 oder neuer.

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

Der VM-Test braucht `qemu` und installiert das Paket in einer Wegwerf-VM (Debian 12).

## Was getestet ist

| Ebene | Wie | Was abgedeckt ist |
|---|---|---|
| Sync- und Anmeldelogik | `tests/test_auth.py`, `tests/test_sync.py` mit simuliertem iCloud | Zustände, Erinnerungen, Vorwarnung, Papierkorb, Löschbremse, Pfadschutz, Zeitplanung |
| Dashboard und API | `tests/test_web.py` | Anmeldung, Sitzungen, Sperre nach Fehlversuchen, CSRF-Schutz, Konfigurationseditor, Fehlerfälle |
| Sprachen | `tests/test_i18n.py` | Jeder Text von Dashboard, Anmeldeseite und Dienst hat eine englische Entsprechung |
| pyicloud-Anbindung | `tests/test_pyicloud_adapter.py` gegen die echten Klassen der Bibliothek, ohne Netz | Aufrufe und Signaturen passen zur festgelegten pyicloud-Version |
| Paketinhalt | `tests/test_spk.py` | Aufbau, INFO-Felder, CPU-Typ jeder Binärdatei, glibc-Bedarf |
| Paketskripte | `tests/test_scripts.py` in sh, bash und dash | Installation, Start/Stop/Status, Portkonflikt, verwaiste PID, Upgrade |
| Laufzeit unter Linux | `packaging/vm/` in qemu, x86_64 und aarch64 | Installation als unprivilegierter Nutzer, Selbsttest, Sync, Benachrichtigung, Absturz, Neustart, Upgrade |

Die Tests laufen bei jedem Push auf GitHub Actions: mit Python 3.12 und genau den gebündelten
Versionen, einschließlich Paketbau, sowie mit Python 3.14 und aktuellen Versionen.

Nicht durch automatisierte Tests abgedeckt: die Installation über das DSM-Paket-Zentrum und
alles, was ein echtes Apple-Konto braucht.

## Dokumentation

- [Installation auf Synology DSM](docs/INSTALL-DSM.de.md)
- [Architektur](docs/ARCHITECTURE.de.md)

## Lizenz und Abgrenzung

[MIT](LICENSE). Snugport ist nicht mit Apple oder Synology verbunden.
