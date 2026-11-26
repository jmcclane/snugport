# Architektur

[English](ARCHITECTURE.md) | **Deutsch**

Dieses Dokument beschreibt, wie Snugport aufgebaut ist und warum.

## Überblick

Snugport ist ein einzelner Python-Dienst. Er hält eine Sitzung pro Apple-Konto, startet Sync-Jobs
nach Zeitplan, hält in einer SQLite-Datenbank fest, was er getan hat, und liefert ein Dashboard
aus.

```
┌───────────────────────── snugport ─────────────────────────┐
│  Web-Dashboard / JSON-API (FastAPI)       CLI              │
│        │                                  │                │
│  ┌─────▼──────────── Dienst / Zeitplaner ─▼─────────────┐  │
│  │  AuthManager      Sync-Jobs           Watchdog       │  │
│  │  (Zustands-       ├ Fotos             (Job veraltet) │  │
│  │   automat)        └ Drive                            │  │
│  └─────┬──────────────────┬──────────────────┬──────────┘  │
│   Provider             Zustand (SQLite)   Benachrichtigung │
│   ├ pyicloud           Läufe, Ereignisse, E-Mail, DSM,     │
│   └ fake (Demo/Tests)  Dateien, Sitzung   ntfy, Telegram,  │
│                                           Pushover, ...    │
└────────────────────────────────────────────────────────────┘
```

| Modul | Aufgabe |
|---|---|
| `snugport/service.py` | Zeitplaner, Ausführung der Jobs, Watchdog |
| `snugport/auth.py` | Sitzungszustand pro Konto, Erneuerung, Warnungen |
| `snugport/sync/photos.py`, `snugport/sync/drive.py` | Die beiden Job-Arten |
| `snugport/sync/common.py` | Downloads, Pfadschutz, Papierkorb, Löschbremse |
| `snugport/providers/` | Zugriff auf iCloud hinter einer Schnittstelle (`base.py`) |
| `snugport/state.py` | SQLite: Läufe, Ereignisse, bekannte Dateien, Sitzungen des Dashboards |
| `snugport/notify.py` | Benachrichtigungskanäle |
| `snugport/web.py`, `snugport/dashboard.html`, `snugport/login.html` | JSON-API, das Dashboard als einzelne Seite und seine Anmeldeseite |
| `snugport/runtime.py` | Hält den laufenden Dienst, tauscht ihn beim Speichern der Konfiguration, Dashboard-Passwort |
| `snugport/i18n.py`, `snugport/messages_en.json`, `snugport/ui_en.json` | Englische Texte des Dienstes und der Seiten |
| `snugport/config.py` | Konfigurationsmodell (YAML) |

## Entwurfsentscheidungen

**Natives DSM-Paket mit eigener Laufzeit.** Das Paket bringt ein eigenständiges CPython und alle
Abhängigkeiten als Binär-Wheels mit. Es braucht weder Docker noch ein Python aus einer anderen
Paketquelle und läuft als unprivilegierter Paketbenutzer `snugport`. Es gibt ein Paket pro
CPU-Familie (x86_64, aarch64), wie Synology es für Binärpakete verlangt, dazu ein universelles
Ausweichpaket.

**pyicloud hinter einer Provider-Schnittstelle.** Apple bietet keine offizielle Schnittstelle;
jedes Werkzeug dieser Art spricht die private Web-Schnittstelle von icloud.com an. Snugport nutzt
[pyicloud](https://github.com/timlaing/pyicloud), weil es aktiv gepflegt wird und Fotos, Drive
und die Anmeldevarianten in einer Sitzung abdeckt. Alle Aufrufe laufen über
`providers/pyicloud_provider.py`; der übrige Code kennt nur die Schnittstelle in
`providers/base.py`. Ein zweiter Provider, `fake`, simuliert iCloud für die Demo und die Tests.
Ändert Apple die Schnittstelle, genügt meist, die festgelegte Version in
`packaging/requirements.lock` anzuheben und das Paket neu zu bauen.

**SQLite als einziger Zustand.** Läufe, Ereignisse und die Liste der bekannten Dateien liegen in
einer Datenbankdatei im Datenverzeichnis des Pakets. Die Apple-Sitzung wird daneben gespeichert.

**Anmeldung am Dashboard mit Sitzungen.** Das Dashboard hat einen Benutzer und ein Passwort, das
als gesalzener Hash gespeichert ist. Die Anmeldung setzt ein Sitzungs-Cookie; die Sitzungen
liegen als Hash in der Datenbank und überleben einen Neustart. Wiederholte Fehlversuche sperren
die Anmeldung für eine wachsende Zeit.

**Deutsch geschrieben, für Englisch nachgeschlagen.** Die Texte des Dienstes und der Seiten
stehen deutsch im Code. Mit `language: en` werden sie in einer Tabelle nachgeschlagen; ein Text
ohne Eintrag erscheint deutsch statt gar nicht. Ein Test prüft, dass jeder Text einen Eintrag hat.

## Anmeldung und Sitzungsüberwachung

Zustände pro Konto: `ok` → `expiring_soon` → `needs_2fa` / `needs_password` / `error`.

- **Aktive Prüfung** alle 60 Minuten (einstellbar) ohne neuen Anmeldeversuch, damit keine
  Bestätigungscodes an Geräte geschickt werden.
- **Drei Stufen der Erneuerung**, von unauffällig bis manuell:
  1. das gespeicherte Sitzungstoken (kein Passwort nötig, geschieht automatisch),
  2. eine Passwort-Anmeldung ohne Code, solange Apple der Sitzung noch vertraut (nur wenn ein
     Passwort verfügbar ist),
  3. Passwort und Bestätigungscode im Dashboard.
- **Nie mehr als ein automatischer Versuch.** Verlangt Apple einen Code, wartet Snugport auf den
  Nutzer. Wiederholte Versuche würden Geräte mit Codes fluten und können das Konto sperren.
- **Vorwarnung** `warn_days_before_expiry` Tage vor dem erwarteten Ablauf. Apple veröffentlicht
  die Lebensdauer einer Sitzung nicht. Snugport beginnt mit `session_lifetime_days` und misst
  dann, wie lange eine Sitzung tatsächlich hielt; dieser Wert gilt ab dem nächsten Zyklus.
- **Bewusste Erneuerung** beendet die alte Sitzung, damit Apple einen Code verlangt und eine
  neue Vertrauensperiode zu einem selbst gewählten Zeitpunkt beginnt.
- **Sofortmeldung** bei einem Zustandswechsel, **Erinnerung** alle 24 Stunden, **Entwarnung**
  nach der Erneuerung.
- **Jobs pausieren**, solange ein Konto nicht angemeldet ist. Der Watchdog meldet zusätzlich
  einen Job, der zu lange keinen erfolgreichen Lauf hatte.
- Das Apple-Passwort liegt nur im Arbeitsspeicher (oder wird auf ausdrücklichen Wunsch aus
  `password_file` gelesen), nie in der Datenbank.

## Sicherheit beim Sync

- **Fotos** bleiben standardmäßig erhalten: Wird ein Foto in iCloud gelöscht, bleibt es lokal
  bestehen (`on_remote_delete: keep`).
- **Drive** verschiebt in iCloud gelöschte Dateien standardmäßig in einen Papierkorb
  (`.snugport-trash/`), statt sie zu entfernen.
- **Namen in Drive** bleiben, wie sie in iCloud heißen, bis auf Leerraum am Anfang oder Ende
  eines Ordner- oder Dateinamens. DSM benennt einen solchen Ordner um, während er gefüllt wird,
  deshalb lässt Snugport diesen Leerraum weg. Namen, die dadurch gleich werden, unterscheidet
  ein ` (2)`.
- **Löschbremse:** Ein Lauf stoppt, wenn er mehr als 10 % der Dateien oder mehr als 50 Dateien
  entfernen würde (beides einstellbar).
- **Auf dem NAS gelöscht bleibt gelöscht:** Ein von Hand aus dem Zielordner entferntes Foto
  wird nicht erneut geladen, außer der Job verlangt es (`redownload_missing`).
- **Testlauf** für jeden Job: zeigt, was geschehen würde, ohne etwas zu ändern.
- **Atomare Downloads:** Eine Datei wird nach `<name>.part` geschrieben, ihre Größe geprüft und
  erst dann an ihren Platz verschoben.
- **Pfadschutz:** Namen aus iCloud können keine Dateien außerhalb des Zielordners eines Jobs
  ablegen.

## Ablage der Fotos

Mit `one_visible_file` (Standard) enthält ein Zielordner eine sichtbare Datei pro Foto oder
Video: die bearbeitete Fassung, falls es eine gibt, sonst das Original. Das Original einer
bearbeiteten Aufnahme und die RAW-Datei eines RAW+JPEG-Paars liegen mit der Endung `.original`
daneben. Fotogalerien wie Synology Photos erfassen normale Mediendateien, ignorieren aber
Dateien mit unbekannter Endung. So erscheint nichts doppelt, und nichts geht verloren.

Ein Live Photo besteht aus einem Standbild und einem Video. Galerien führen beide über eine
Kennung zusammen, die in beiden Dateien steht. Bei einem bearbeiteten Live Photo lädt Snugport
das Video, das zum bearbeiteten Standbild gehört, damit das Paar weiterhin zusammenpasst.

Ersetzt Snugport eine Datei unter demselben Namen, entfernt es vorher Synologys Cache-Eintrag zu
dieser Datei (`@eaDir/<name>/`). Andernfalls zeigt DSM weiterhin an, was es aus der alten Datei
gelesen hat.

## Nicht im Umfang

- Upload in die Fotomediathek und Zwei-Wege-Sync.
- Konten mit Erweitertem Datenschutz (Advanced Data Protection).
