# Installation auf Synology DSM 7.2+

[English](INSTALL-DSM.md) | **Deutsch**

## Voraussetzungen

- DSM 7.2 oder neuer, 64-Bit-CPU (Intel/AMD oder ARM). 32-Bit-Modelle werden abgelehnt.
- Apple-ID mit Zwei-Faktor-Authentifizierung und einem Apple-Gerät für den Code.
- *Erweiterter Datenschutz* (ADP) muss aus sein, *Zugriff auf iCloud-Daten im Web* an.

## 1. Paket wählen

Die Pakete hängen an den [Releases](https://github.com/jmcclane/snugport/releases), zusammen
mit einer Datei ihrer SHA-256-Prüfsummen. Sie lassen sich auch mit `packaging/build_spk.py`
bauen (siehe [README](../README.de.md#entwicklung)) und liegen danach in `dist/`.

| Datei | Für |
|---|---|
| `snugport-0.1.0-x86_64.spk` | Intel/AMD-Modelle (die meisten Plus-Modelle) |
| `snugport-0.1.0-aarch64.spk` | 64-Bit-ARM-Modelle (z. B. Realtek RTD1619B) |
| `snugport-0.1.0-noarch.spk` | Ausweichpaket mit beiden Laufzeiten, falls DSM die passende Datei als „nicht kompatibel“ ablehnt |

Den CPU-Typ zeigt *Systemsteuerung › Info-Center*.

## 2. Installieren

1. *Paket-Zentrum › Manuelle Installation*, Datei auswählen.
2. Die Warnung zum unbekannten Herausgeber bestätigen (jedes Fremdpaket zeigt sie).
3. Im Assistenten ein **Dashboard-Passwort** vergeben (mindestens 8 Zeichen).
4. Die Installation prüft sich selbst. Schlägt der Selbsttest fehl, bricht sie mit einer
   Meldung ab, statt ein kaputtes Paket zu hinterlassen.

Das Paket legt den gemeinsamen Ordner **`snugport`** an und gibt dem Paketbenutzer
`snugport` Schreibrechte darauf. Für andere Ordner: *Systemsteuerung › Gemeinsamer
Ordner › Bearbeiten › Berechtigungen*, oben „Interner Systembenutzer“ wählen,
`snugport` Lesen/Schreiben geben.

## 3. Einrichten

1. `http://<nas-ip>:8477` öffnen (oder das Symbol im DSM-Hauptmenü). Benutzer `admin`,
   Passwort aus dem Assistenten.
2. **Konfiguration:** Konto, Jobs und Benachrichtigungen im Formular anlegen. Die Ansicht
   *Erweitert (YAML)* zeigt dieselbe Konfiguration als Text; dort entspricht das Minimum:

   ```yaml
   accounts:
     - name: john
       apple_id: name@example.com
   photos:
     - name: fotos
       account: john
       target: /volume1/snugport/Fotos
   drive:
     - name: drive
       account: john
       target: /volume1/snugport/Drive
   notifications:
     - type: ntfy
       topic: ein-langes-geheimes-topic
   ```

3. **Übersicht › Anmelden:** Apple-Passwort eingeben, dann den 6-stelligen Code vom Gerät.
4. **Testlauf** je Job starten (unter *Mehr*): zeigt, was geladen würde, ohne etwas zu ändern.
5. **Testnachricht senden**, damit sicher ist, dass Alarme ankommen.

### Passwort merken oder nicht?

Standard: Das Apple-Passwort bleibt nur im Arbeitsspeicher. Nach einem Neustart läuft die
gespeicherte Sitzung weiter; erst wenn Apple sie beendet, sind Passwort und Code neu
einzugeben.

Mit `password_file: /pfad/zur/datei` beim Konto kann Snugport eine abgelaufene Kurzsitzung
selbst erneuern, solange Apple dem Gerät noch vertraut. Das spart Eingriffe, legt aber das
Passwort im Klartext auf das NAS. Die Datei muss für `snugport` lesbar sein.

### Bestehende Ordner übernehmen

Snugport kann in einen Ordner synchronisieren, den vorher ein anderes Werkzeug gefüllt hat, und
erkennt, was schon da ist. **Immer zuerst den Testlauf ansehen:** „übernommen“ heißt erkannt,
„neu“ heißt wird geladen.

**Fotos aus icloudpd.** Den Foto-Job so einstellen, wie icloudpd lief:

| icloudpd | Snugport |
|---|---|
| `--folder-structure "{:%Y/%m}"` | Ordnerstruktur „Jahr / Monat“ |
| Original und Bearbeitung nebeneinander als zwei Dateien | In der Ansicht *Erweitert (YAML)*: `one_visible_file: false` |
| `--size adjusted --size original` | Fassungen: Original und bearbeitete Fassung |
| `--live-photo-mov-filename-policy suffix` (Standard) | Name des Live-Photo-Videos: `IMG_1234_HEVC.MOV` |
| `--recent 500` | Umfang: nur die zuletzt hinzugefügten (500) oder die gesamte Mediathek |

Erkannt wird eine Datei an Ordner, Name und Größe. Dabei berücksichtigt Snugport zwei
Eigenheiten von icloudpd: JPEGs, die durch `--set-exif-datetime` um ein paar Bytes gewachsen
sind, und den Namen `IMG_1234-<Größe>.JPG` für ein zweites Foto gleichen Namens. Nicht erkannt
werden Dateien, deren Name Umlaute oder andere Sonderzeichen enthielt: icloudpd entfernt diese
Zeichen, Snugport behält sie; solche Fotos werden einmal zusätzlich geladen.

**Dateien aus rclone.** Den Datei-Job auf den bisherigen Ordner zeigen lassen. Gleiche Dateien
werden übernommen. Weicht eine vorhandene Datei ab (etwa nach einem abgebrochenen Transfer),
lädt Snugport die Fassung aus iCloud und verschiebt die vorhandene nach `.snugport-trash/`. Dateien,
die es in iCloud nicht mehr gibt, bleiben unangetastet, weil Snugport nur verwaltet, was es selbst
geladen oder übernommen hat. Ausschlussmuster des bisherigen Werkzeugs gehören ins Feld „Nicht
synchronisieren“.

Zwei Werkzeuge sollten nie gleichzeitig in denselben Ordner schreiben. Das bisherige Werkzeug
erst abschalten, wenn Snugport einige Tage fehlerfrei lief.

## Betrieb

- **HTTPS:** Das Dashboard spricht HTTP; für verschlüsselten Zugriff siehe
  [Dashboard über HTTPS](#dashboard-über-https). Port 8477 nicht ins Internet freigeben.
- **Anmeldung:** Ohne Haken bei „Angemeldet bleiben“ endet die Sitzung nach 12 Stunden oder
  mit dem Schließen des Browsers, mit Haken 30 Tage nach der letzten Nutzung. Nach fünf
  falschen Versuchen ist die Anmeldung gesperrt, zuerst eine Minute, bei weiteren Fehlversuchen
  bis zu 15 Minuten; eingerichtete Kanäle melden das.
- **Firewall:** Ist die DSM-Firewall aktiv, die Anwendung „Snugport“ erlauben.
- **Port:** 8477 ist im Paket fest verdrahtet (Symbol, Firewall-Regel). `ui.port` in der
  Konfiguration daher nicht ändern.
- **Sprache:** *Konfiguration › Kanäle und Überwachung › Sprache*, Deutsch oder Englisch. Sie
  gilt für das Dashboard, seine Meldungen und die Benachrichtigungen. Bereits protokollierte
  Ereignisse behalten ihre Sprache.
- **Daten des Pakets:** `/var/packages/snugport/var/` enthält `config.yaml`, `snugport.db`
  (Läufe, Ereignisse, Dateiliste, Sitzungen des Dashboards), `sessions/` (Apple-Sitzung),
  `ui_password` (das Dashboard-Passwort als Hash), `snugport.log`.
- **Aktualisieren:** neues `.spk` manuell installieren; Einstellungen, Sitzung und
  Dashboard-Passwort bleiben.
- **Dashboard-Passwort ändern:** im Dashboard unter *Konfiguration › Kanäle und Überwachung ›
  Zugang zum Dashboard*. Danach sind alle anderen Geräte abgemeldet. Ist das Passwort
  vergessen, per SSH (das hebt auch eine Sperre auf):

  ```bash
  sudo -u snugport /var/packages/snugport/target/bin/snugport set-ui-password
  ```

## Dashboard über HTTPS

Der Reverse Proxy von DSM nimmt die Verbindung verschlüsselt an und reicht sie im NAS an
Snugport weiter.

1. *Systemsteuerung › Anmeldeportal › Erweitert › Reverse Proxy › Erstellen*.
2. **Quelle:** Protokoll `HTTPS`, Hostname z. B. `snugport.<name>.synology.me` oder leer,
   ein freier Port (z. B. `8478`). **Ziel:** Protokoll `HTTP`, Hostname `localhost`, Port `8477`.
3. Unter *Sicherheit › Zertifikat › Einstellungen* dem neuen Eintrag ein gültiges Zertifikat
   zuweisen.
4. `https://<hostname>:<port>` öffnen und anmelden. Erst wenn das funktioniert:
5. Im Dashboard unter *Zugang zum Dashboard* **nur über HTTPS** einschalten und speichern.
   Der Browser sendet die Sitzung dann nie mehr unverschlüsselt; über `http://<nas-ip>:8477`
   ist keine Anmeldung mehr möglich.

Zurücknehmen, falls man sich ausgesperrt hat: in `/var/packages/snugport/var/config.yaml`
unter `ui:` die Zeile `https_only: true` entfernen und das Paket neu starten.

## Fehlersuche

```bash
sudo -u snugport /var/packages/snugport/target/bin/snugport selftest
```

```bash
sudo tail -n 50 /var/packages/snugport/var/snugport.log
```

```bash
sudo -u snugport /var/packages/snugport/target/bin/snugport check
```

| Symptom | Ursache und Abhilfe |
|---|---|
| „nicht kompatibel“ bei der Installation | Plattformname fehlt in der Paketliste: das `noarch`-Paket nehmen; der Plattformname steht in der Zeile `unique=` von `/etc.defaults/synoinfo.conf` und gehört dann in `VARIANTS` in `packaging/build_spk.py` |
| Paket startet nicht | Port 8477 belegt oder Konfiguration defekt; siehe `snugport.log` |
| Job „Fehlgeschlagen: übergeordneter Ordner existiert nicht“ | Zielpfad falsch oder Volume nicht eingehängt; Snugport legt bewusst keine Volumes an |
| Job „Löschbremse“ | In iCloud fehlen plötzlich viele Dateien. Prüfen, dann im Dashboard „Löschungen erlauben“ |
| Foto-Job „Fehlgeschlagen: Apple hat die Fotomediathek für den Webzugriff noch nicht vorbereitet“ | Die Fotos dieser Apple-ID wurden noch nie im Web geöffnet. Einmal mit dieser Apple-ID auf icloud.com „Fotos“ öffnen und den Lauf danach wiederholen |
| Kein Schreibzugriff | Dem Benutzer `snugport` Rechte auf den gemeinsamen Ordner geben |
| Banner „Konfigurationsdatei ungültig“ | Im Tab *Konfiguration* korrigieren; der Dienst läuft so lange ohne Jobs |
