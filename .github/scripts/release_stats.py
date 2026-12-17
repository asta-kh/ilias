#!/usr/bin/env python3
"""Download-Statistik der GitHub-Releases (läuft täglich im Workflow release-download-stats.yml).

GitHub liefert pro Release-Datei nur den Gesamtzähler `download_count`. Dieses Skript

  snapshot  hängt den heutigen Stand an snapshots.csv an (ein Snapshot pro Tag: ein erneuter
            Lauf am selben Tag ersetzt die Zeilen dieses Tages),
  report    berechnet daraus die Downloads pro Tag (Differenz zum vorherigen Snapshot) und
            schreibt STATS.md (optional eine Kurzfassung für $GITHUB_STEP_SUMMARY).

Eingabe für `snapshot` ist eine TSV-Datei „tag<TAB>datei<TAB>downloads“, z. B. aus
  gh api --paginate repos/OWNER/REPO/releases \\
    --jq '.[] | select(.draft | not) | .tag_name as $t | .assets[] | [$t, .name, .download_count] | @tsv'

Nur Standardbibliothek, damit es ohne pip install läuft.
"""
from __future__ import annotations

import argparse
import csv
import io
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Tuple

FIELDS = ["date", "release_tag", "asset_name", "download_count"]
Key = Tuple[str, str]  # (release_tag, asset_name)


# --------------------------------------------------------------------------- Snapshots

def read_rows(path: Path) -> List[dict]:
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return [r for r in csv.DictReader(f) if r.get("date")]


def write_rows(path: Path, rows: List[dict]) -> None:
    rows = sorted(rows, key=lambda r: (r["date"], r["release_tag"], r["asset_name"]))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    path.write_text(buf.getvalue(), encoding="utf-8")


def read_tsv(path: Path) -> List[Tuple[str, str, int]]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        tag, name, count = line.split("\t")
        out.append((tag, name, int(count)))
    return out


def cmd_snapshot(args) -> None:
    today = args.date or date.today().isoformat()
    assets = read_tsv(Path(args.input))
    if not assets:
        sys.exit("Keine Release-Dateien gefunden – Snapshot wird nicht geschrieben.")
    rows = [r for r in read_rows(Path(args.csv)) if r["date"] != today]  # gleicher Tag → ersetzen
    seen = set()
    for tag, name, count in assets:
        if (tag, name) in seen:  # doppelte Seiten bei --paginate o. Ä.
            continue
        seen.add((tag, name))
        rows.append({"date": today, "release_tag": tag, "asset_name": name, "download_count": str(count)})
    write_rows(Path(args.csv), rows)
    print(f"Snapshot {today}: {len(seen)} Dateien aus {len({t for t, _ in seen})} Releases.")


# --------------------------------------------------------------------------- Auswertung

def daily_deltas(rows: List[dict]) -> Tuple[Dict[str, Dict[Key, int]], Dict[Key, int], str]:
    """→ (Downloads je Tag und Datei, letzter bekannter Zähler je Datei, erster Messtag).

    Delta = Zähler minus Zähler beim vorherigen Snapshot derselben Datei. Taucht eine Datei neu auf
    (neues Release), zählt ihr ganzer Stand als Delta. Ausnahme: der allererste Messtag ist nur der
    Ausgangswert – sonst stünden dort alle Downloads seit Beginn als „ein Tag“. Fehlt eine Datei
    später (gelöscht), gibt es für sie einfach kein Delta mehr; negative Werte werden zu 0.
    """
    by_key: Dict[Key, List[Tuple[str, int]]] = defaultdict(list)
    for r in rows:
        by_key[(r["release_tag"], r["asset_name"])].append((r["date"], int(r["download_count"])))
    first_day = min((r["date"] for r in rows), default="")
    per_day: Dict[str, Dict[Key, int]] = defaultdict(dict)
    latest: Dict[Key, int] = {}
    for key, series in by_key.items():
        series.sort()
        prev = None
        for day, count in series:
            if prev is None:
                delta = 0 if day == first_day else count
            else:
                delta = max(0, count - prev)
            per_day[day][key] = delta
            prev = count
        latest[key] = series[-1][1]
    return per_day, latest, first_day


def version_key(tag: str):
    parts = []
    for p in tag.lstrip("vV").replace("-", ".").split("."):
        parts.append((0, int(p), "") if p.isdigit() else (1, 0, p))
    return parts


def build_report(rows: List[dict], today: str) -> Tuple[str, str]:
    """→ (STATS.md, Kurzfassung für die Actions-Zusammenfassung)."""
    per_day, latest, first_day = daily_deltas(rows)
    t = date.fromisoformat(today)
    since7, since30 = (t - timedelta(days=6)).isoformat(), (t - timedelta(days=29)).isoformat()

    releases = sorted({k[0] for k in latest}, key=version_key, reverse=True)
    total = defaultdict(int)
    last7 = defaultdict(int)
    last30 = defaultdict(int)
    for key, n in latest.items():
        total[key[0]] += n
    for day, deltas in per_day.items():
        for (tag, _), d in deltas.items():
            if day >= since30:
                last30[tag] += d
            if day >= since7:
                last7[tag] += d

    # Releases mit Downloads in den letzten 30 Tagen bekommen eine eigene Spalte, der Rest „Ältere“
    active = [r for r in releases if last30[r]][:6]
    days30 = [(t - timedelta(days=i)).isoformat() for i in range(30)]
    by_asset30 = defaultdict(int)
    for day, deltas in per_day.items():
        if day >= since30:
            for (_, name), d in deltas.items():
                by_asset30[name] += d

    out = io.StringIO()
    p = lambda s="": print(s, file=out)  # noqa: E731
    p("# Download-Statistik der Releases")
    p()
    p(f"Stand: {today} · Messung seit {first_day or '–'} · täglich automatisch aktualisiert.")
    p()
    p("Gezählt werden nur hochgeladene Release-Dateien (Programme und `SHA256SUMS.txt`). "
      "Die automatischen „Source code“-Archive zählt GitHub nicht – also auch keine Installationen über "
      "Plan B (Python). Jedes Update aus der App heraus lädt die Prüfsummen-Datei mit, "
      "`SHA256SUMS.txt` ist daher ein grober Anhaltspunkt für In-App-Updates.")
    p()
    p("## Pro Release")
    p()
    p("| Release | Gesamt | Letzte 7 Tage | Letzte 30 Tage |")
    p("|---|---:|---:|---:|")
    for r in releases:
        p(f"| {r} | {total[r]} | {last7[r]} | {last30[r]} |")
    p(f"| **Summe** | **{sum(total.values())}** | **{sum(last7.values())}** | **{sum(last30.values())}** |")
    p()
    p("## Pro Datei (alle Releases, letzte 30 Tage)")
    p()
    p("| Datei | Downloads |")
    p("|---|---:|")
    for name, n in sorted(by_asset30.items(), key=lambda kv: (-kv[1], kv[0])):
        p(f"| {name} | {n} |")
    if not by_asset30:
        p("| – | 0 |")
    p()
    p("## Downloads pro Tag (letzte 30 Tage)")
    p()
    if first_day >= since30:
        p(f"Der erste Messtag ({first_day}) ist der Ausgangswert und zeigt deshalb 0.")
        p()
    cols = active + (["Ältere"] if len(releases) > len(active) else [])
    p("| Datum | Gesamt | " + " | ".join(cols) + " |" if cols else "| Datum | Gesamt |")
    p("|---|---:|" + "---:|" * len(cols))
    for day in days30:
        if day < first_day:
            break
        deltas = per_day.get(day, {})
        tag_sum = defaultdict(int)
        for (tag, _), d in deltas.items():
            tag_sum[tag if tag in active else "Ältere"] += d
        cells = [str(tag_sum[c]) if day in per_day else "–" for c in cols]
        tot = str(sum(deltas.values())) if day in per_day else "–"
        p(f"| {day} | {tot} | " + " | ".join(cells) + " |" if cols else f"| {day} | {tot} |")
    p()
    p("„–“ = an diesem Tag gab es keinen Snapshot (die Downloads stecken dann im nächsten Tag).")

    summary = io.StringIO()
    s = lambda x="": print(x, file=summary)  # noqa: E731
    s(f"### Release-Downloads ({today})")
    s()
    s(f"Heute: **{sum(per_day.get(today, {}).values())}** · 7 Tage: **{sum(last7.values())}** · "
      f"30 Tage: **{sum(last30.values())}** · gesamt: **{sum(total.values())}**")
    s()
    s("| Release | Gesamt | 7 Tage | 30 Tage |")
    s("|---|---:|---:|---:|")
    for r in releases[:5]:
        s(f"| {r} | {total[r]} | {last7[r]} | {last30[r]} |")
    return out.getvalue(), summary.getvalue()


def cmd_report(args) -> None:
    rows = read_rows(Path(args.csv))
    today = args.date or max((r["date"] for r in rows), default=date.today().isoformat())
    md, summary = build_report(rows, today)
    Path(args.out).write_text(md, encoding="utf-8")
    print(f"{args.out} geschrieben.")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(summary)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("snapshot", help="heutigen Stand an snapshots.csv anhängen")
    a.add_argument("--input", required=True, help="TSV: tag, datei, downloads")
    a.add_argument("--csv", default="snapshots.csv")
    a.add_argument("--date", help="Datum (YYYY-MM-DD), Standard: heute")
    a.set_defaults(func=cmd_snapshot)
    b = sub.add_parser("report", help="STATS.md aus snapshots.csv erzeugen")
    b.add_argument("--csv", default="snapshots.csv")
    b.add_argument("--out", default="STATS.md")
    b.add_argument("--date", help="Stichtag (YYYY-MM-DD), Standard: letzter Snapshot")
    b.add_argument("--summary", help="Kurzfassung zusätzlich an diese Datei anhängen (z. B. $GITHUB_STEP_SUMMARY)")
    b.set_defaults(func=cmd_report)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
