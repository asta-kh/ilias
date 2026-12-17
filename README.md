# ilias-sync

Lädt auf Knopfdruck alle Dateien aus deinen Kursen auf **myILIAS (KH Freiburg)** in einen Ordner auf
deinem Rechner – und danach nur noch, was neu ist oder sich geändert hat.

Läuft unter **Windows**, **macOS** und **Linux**. Python wird nicht benötigt.

👉 **Einfache Schritt-für-Schritt-Anleitung (ohne Technikkenntnisse):** https://asta-kh.de/ilias/

## Installation

### Windows

PowerShell öffnen (Startmenü → „PowerShell“) und einfügen:

```powershell
irm https://raw.githubusercontent.com/asta-kh/ilias/main/install.ps1 | iex
```

Danach gibt es im Startmenü **ILIAS-Sync**. Beim ersten Start wird die Anmeldung eingerichtet,
danach öffnet sich die Übersicht mit dem Knopf **„Jetzt synchronisieren“**.

**Smart App Control** (neuere Windows-11-Rechner) blockiert die unsignierte `.exe` komplett. Dann
installiert dieser Befehl ILIAS-Sync stattdessen über das (signierte) Python von python.org –
`install.ps1` wechselt in dem Fall auch selbst dorthin:

```powershell
irm https://raw.githubusercontent.com/asta-kh/ilias/main/install-python.ps1 | iex
```

Updates kommen auch hier über die Leiste im Fenster (per `pip` mit dem signierten Python, ohne neue `.exe`);
alternativ den Befehl nochmal ausführen.

### macOS / Linux

Terminal öffnen und einfügen:

```bash
curl -fsSL https://raw.githubusercontent.com/asta-kh/ilias/main/install.sh | bash
```

Danach gibt es auf dem Mac die App **ILIAS-Sync** (Programme / Launchpad / Spotlight), unter Linux einen
Eintrag im Anwendungsmenü – das Terminal wird danach nicht mehr gebraucht.

### Manuell herunterladen

Alternativ das passende Programm unter
[Releases](https://github.com/asta-kh/ilias/releases/latest) herunterladen:

| System                         | Datei                         |
|--------------------------------|-------------------------------|
| Windows                        | `ilias-sync-windows-x64.exe`  |
| macOS (Apple-Chip und Intel)   | `ilias-sync-macos`            |
| Linux                          | `ilias-sync-linux-x64`        |

Die Programme sind (noch) nicht signiert, deshalb warnt das System beim manuellen Download:

- **Windows:** „Der Computer wurde durch Windows geschützt“ → *Weitere Informationen* → *Trotzdem ausführen*.
- **macOS:** Im Terminal einmalig
  `xattr -d com.apple.quarantine ~/Downloads/ilias-sync-macos && chmod +x ~/Downloads/ilias-sync-macos`
  ausführen.

Mit den Installationsbefehlen oben entfallen diese Warnungen.

## Benutzung

```
ilias-sync setup               # Anmeldename, Anmeldungsart („Studenten AD“), Passwort, Zielordner (Standard: ~/ILIAS)
ilias-sync sync                # synchronisieren
ilias-sync courses             # gefundene Kurse anzeigen
ilias-sync sync --dry-run      # nur anzeigen, was heruntergeladen würde
ilias-sync sync --quick        # Schnell-Sync: nur Kursstartseiten + Sitzungen der letzten 2 Wochen/nächsten Woche
ilias-sync update              # auf die neueste Version aktualisieren
```

Synchronisiert wird nur auf Knopfdruck – im Fenster mit **„Jetzt synchronisieren“**, im Terminal mit
`ilias-sync sync`. Einen automatischen Sync im Hintergrund gibt es seit 1.7.0 nicht mehr; eine von
älteren Versionen eingerichtete Automatik (launchd, Aufgabenplanung, systemd-Timer) entfernt das
Programm beim nächsten Start selbst (von Hand: `ilias-sync schedule --remove`).

`ilias-sync` ohne Befehl öffnet ein Fenster: beim ersten Mal die Einrichtung, danach die Übersicht
mit den Reitern **Diese Woche** (Sitzungen Mo–So mit ihren Dateien) und **Neu** (neue Dateien pro Kurs,
● = noch nicht geöffnet). `ilias-sync --no-gui` arbeitet rein im Terminal.
`ilias-sync termine` zeigt, wie die Sitzungstermine erkannt wurden.
Während des Syncs zeigt ein Fortschrittsbalken, welcher Kurs und welche Datei gerade dran sind;
„Kurse …“ und „Einstellungen …“ bleiben bedienbar (nach einer Änderung startet der Sync neu).

### Testmodus (isoliert ausprobieren)

Mit eigenem Konfigurationsordner läuft eine zweite, völlig getrennte Einrichtung – die normale
Installation und ihr Zielordner bleiben unberührt:

```bash
mkdir -p ~/ilias-test && cd ~/ilias-test
curl -fL -o ilias-sync https://github.com/asta-kh/ilias/releases/latest/download/ilias-sync-macos && chmod +x ilias-sync
ILIAS_SYNC_CONFIG_DIR=~/ilias-test/config ./ilias-sync
```

Als Speicherort ist dann `~/ilias-test/ILIAS` vorgeschlagen. Im Testmodus wird keine App
angelegt. Aufräumen: `rm -rf ~/ilias-test`.

- Das Passwort liegt sicher im **macOS-Schlüsselbund** bzw. in der
  **Windows-Anmeldeinformationsverwaltung** (Linux: Secret Service / GNOME-Schlüsselbund).
  Alternativ kann es über die Umgebungsvariable `ILIAS_PASSWORD` übergeben werden.
- Lokal bearbeitete Dateien werden nie stillschweigend überschrieben, sondern als
  „… (lokal DATUM)“ gesichert.
- Sitzungen, die ILIAS als „Heute: …“, „Gestern: …“ oder „21. Okt 2026, 08:30 - 10:00: …“
  anzeigt, landen in festen Ordnern wie `2026-10-21 …` – chronologisch sortiert und ohne
  täglich neuen Ordner. Ältere „Heute_ …“-Ordner werden beim nächsten Sync automatisch umgezogen.
- Kurse auswählen: im Fenster über **„Kurse …“** (Häkchen), im Terminal mit
  `ilias-sync courses` (Liste mit IDs), `ilias-sync courses --aus ID …` bzw. `--an ID …`.
  Neue Kurse sind automatisch dabei. Die Auswahl zeigt die Größe jedes Kurses (laut ILIAS)
  und die Summe; das Fenster zeigt den belegten Platz des ILIAS-Ordners. Zusätzlich geht ein
  Filter über `include`/`exclude` (reguläre Ausdrücke auf den Kursnamen) in der Konfigurationsdatei:
  - macOS/Linux: `~/.config/ilias-sync/config.json`
  - Windows: `%APPDATA%\ilias-sync\config.json`
- Geladen werden ILIAS-Objekte vom Typ *Datei* (auch Videos als Datei), nicht aber
  Mediacasts, Opencast, Lernmodule, Wikis, Foren, Tests oder Weblinks.

## Updates

Ab 1.5.0 prüft das Fenster beim Öffnen, ob es auf GitHub eine neuere Release gibt, und bietet
„Jetzt aktualisieren“ an (ab 1.7.1 als Dialog beim Öffnen plus gelbe Leiste). Bei der Python-Installation über `install-python.ps1` (Windows mit
Smart App Control) installiert das Update stattdessen den Quellcode des Release-Tags per `pip` in die
eigene Umgebung – nur reines Python, damit Smart App Control nichts blockiert. Die neue Datei wird gegen `SHA256SUMS.txt` der Release geprüft und
ersetzt dann die installierte Programmdatei (Windows: die laufende `.exe` wird dafür umbenannt
und beim nächsten Start gelöscht).
Im Terminal: `ilias-sync update`.

## Für Entwickler

Aus dem Quellcode starten:

```bash
pip install -r requirements.txt
python ilias_sync.py --help
```

oder als Befehl installieren: `pipx install git+https://github.com/asta-kh/ilias`.

### Neue Version veröffentlichen

1. `__version__` in `ilias_sync.py` erhöhen, z. B. auf `1.2.0`, und committen.
2. Tag setzen und pushen:
   ```bash
   git tag v1.2.0 && git push origin v1.2.0
   ```
3. GitHub Actions ([`.github/workflows/release.yml`](.github/workflows/release.yml)) baut die
   Programme für alle Systeme und legt automatisch eine Release mit den Downloads an.

Bei jedem Push und Pull Request werden die Programme ebenfalls gebaut und getestet; sie liegen
dann als Artefakte am jeweiligen Workflow-Lauf.

### Download-Statistik

Ein täglicher Workflow speichert die Download-Zahlen der Releases im Branch `stats`
([`STATS.md`](https://github.com/asta-kh/ilias/blob/stats/STATS.md)). Wie das funktioniert:
[`.github/release-stats.md`](.github/release-stats.md).
