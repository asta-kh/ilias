# Download-Statistik der Releases

GitHub zeigt pro Release-Datei nur einen Gesamtzähler (`download_count`), keinen Verlauf.
Deshalb speichert ein Workflow den Zählerstand jeden Tag und rechnet daraus die Downloads pro Tag aus.

## Wo sind die Zahlen?

Im Branch **`stats`** (enthält nur die Statistik, kein Programmcode):

- **[`STATS.md`](https://github.com/asta-kh/ilias/blob/stats/STATS.md)**: Gesamt-Downloads pro Release, die letzten
  7 und 30 Tage, Downloads pro Datei (Windows/Mac/Linux) und eine Tabelle der letzten 30 Tage.
- **[`snapshots.csv`](https://github.com/asta-kh/ilias/blob/stats/snapshots.csv)**: die Rohdaten
  (`date, release_tag, asset_name, download_count`), ein Snapshot pro Tag. Lässt sich z. B. in Excel öffnen.

Eine Kurzfassung steht außerdem in der Zusammenfassung jedes Laufs unter
**Actions → Release-Download-Statistik**.

## Wie funktioniert das?

- Workflow: [`.github/workflows/release-download-stats.yml`](workflows/release-download-stats.yml),
  läuft täglich um 03:17 UTC. Manuell starten: Actions → Release-Download-Statistik → „Run workflow“.
- Er holt alle Releases (ohne Entwürfe) mit `gh api` und übergibt die Zähler an
  [`.github/scripts/release_stats.py`](scripts/release_stats.py) (nur Python-Standardbibliothek):
  - `snapshot` hängt den heutigen Stand an `snapshots.csv` an. Läuft der Workflow am selben Tag nochmal,
    werden die Zeilen dieses Tages ersetzt, nicht verdoppelt.
  - `report` berechnet die Differenz zum vorherigen Snapshot und schreibt `STATS.md`.
- Committet wird nur, wenn sich etwas geändert hat. Der Branch `stats` wird beim ersten Lauf angelegt.

## Was wird (nicht) gezählt?

- Gezählt werden nur **hochgeladene Release-Dateien**: die Programme und `SHA256SUMS.txt`.
- Die automatisch erzeugten **„Source code“-Archive (zip/tar.gz) zählt GitHub nicht.** Installationen über
  Plan B (Python, lädt den Quellcode) tauchen deshalb nicht auf.
- Jedes Update aus der App heraus lädt `SHA256SUMS.txt` mit. Diese Zeile ist also ein grober Anhaltspunkt für
  In-App-Updates; die Programmdateien zählen Erstinstallationen **und** Updates zusammen.
- Ein Download ist keine Person: Wer zweimal installiert, zählt doppelt.

## Randfälle

- **Erster Messtag:** nur Ausgangswert (zeigt 0), sonst stünden alle Downloads seit Beginn an einem Tag.
- **Neues Release / neue Datei:** der ganze Zählerstand zählt als Downloads an dem Tag, an dem sie zum ersten Mal
  auftaucht.
- **Gelöschte Datei:** taucht einfach nicht mehr auf; es gibt keine negativen Werte (auch nicht, wenn eine Datei
  neu hochgeladen wird und ihr Zähler wieder bei 0 anfängt).
- **Ausgefallener Tag:** steht in der Tabelle als „–“; die Downloads dieses Tages landen im nächsten Snapshot.

## Lokal ausprobieren

```bash
gh api --paginate "repos/asta-kh/ilias/releases?per_page=100" \
  --jq '.[] | select(.draft | not) | .tag_name as $t | .assets[] | [$t, .name, .download_count] | @tsv' > assets.tsv
python3 .github/scripts/release_stats.py snapshot --input assets.tsv --csv snapshots.csv
python3 .github/scripts/release_stats.py report --csv snapshots.csv --out STATS.md
```
