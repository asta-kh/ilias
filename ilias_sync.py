#!/usr/bin/env python3
"""
ilias-sync – One-Way-Sync aller Dateien aus deinen Kursen auf myILIAS (KH Freiburg)
in ein lokales Verzeichnis. Lädt nur neue oder geänderte Dateien herunter.

Läuft auf macOS, Windows und Linux.

Befehle:
  ilias-sync                       Ohne Befehl: Einrichtung (falls nötig), dann Sync
  ilias-sync setup                 Zugangsdaten + Zielordner einrichten (Passwort -> Schlüsselbund
                                   bzw. Windows-Anmeldeinformationsverwaltung)
  ilias-sync courses               Gefundene Kurse/Gruppen auflisten
  ilias-sync sync [--dry-run] [--quick]  Synchronisieren (--quick: nur aktuelle Sitzungen)

Synchronisiert wird nur auf Knopfdruck (bzw. mit  ilias-sync sync ). Einen automatischen Sync im
Hintergrund gibt es seit 1.7.0 nicht mehr; eine von älteren Versionen eingerichtete Automatik
wird beim nächsten Start entfernt.
"""
from __future__ import annotations

import argparse
import filecmp
import getpass
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print("Fehlende Pakete. Bitte installieren:  pip3 install requests beautifulsoup4", file=sys.stderr)
    sys.exit(1)

# --------------------------------------------------------------------------- Konstanten

__version__ = "1.8.2"

BASE_URL = "https://myilias.kh-freiburg.de/"
CLIENT_ID = "kh-freiburg"
APP = "ilias-sync"
STATE_NAME = ".ilias-sync-state.json"
META_NAME = ".ilias-sync-meta.json"  # Sitzungstermine und letzte Änderungen (schreibt nur der Sync)

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = not (IS_WINDOWS or IS_MACOS)
FROZEN = getattr(sys, "frozen", False)  # als PyInstaller-Binary gestartet

if IS_WINDOWS:
    _roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    _local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    CONFIG_DIR = _roaming / APP
    DEBUG_DIR = _local / APP / "debug"
    LOG_FILE = _local / APP / f"{APP}.log"
elif IS_MACOS:
    CONFIG_DIR = Path.home() / ".config" / APP
    DEBUG_DIR = Path.home() / ".cache" / APP / "debug"
    LOG_FILE = Path.home() / "Library" / "Logs" / f"{APP}.log"
else:
    CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP
    DEBUG_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / APP / "debug"
    LOG_FILE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / APP / f"{APP}.log"
# Testmodus: eigener Konfigurationsordner, z. B.  ILIAS_SYNC_CONFIG_DIR=~/ilias-test/config ilias-sync
# → eigene Zugangsdaten/Zielordner/„gesehen“-Liste; kein App-Symbol.
TEST_DIR_ENV = "ILIAS_SYNC_CONFIG_DIR"
TEST_MODE = bool(os.environ.get(TEST_DIR_ENV))
if TEST_MODE:
    CONFIG_DIR = Path(os.environ[TEST_DIR_ENV]).expanduser().absolute()
CONFIG_FILE = CONFIG_DIR / "config.json"

KEYCHAIN_SERVICE = "ilias-sync-kh-freiburg"
LAUNCHD_LABEL = "de.kh-freiburg.ilias-sync"
# Nur noch zum Aufräumen: Orte der automatischen Syncs, die Versionen bis 1.6 eingerichtet haben
LAUNCHD_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
WIN_TASK_NAME = "ilias-sync"
SYSTEMD_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
PW_STORE = ("in der Windows-Anmeldeinformationsverwaltung" if IS_WINDOWS
            else "im macOS-Schlüsselbund" if IS_MACOS else "im System-Schlüsselbund")

AUTH_MODES = {
    "student": "Studenten AD",
    "mitarbeiter": "Mitarbeiter AD",
    "ilias": "ILIAS-Datenbank",
}

# Objekttypen, in die rekursiv hineingeschaut wird
CONTAINER_TYPES = {"fold", "grp", "sess"}
MAX_DEPTH = 20

VERBOSE = False
DEBUG = False


LOG_SINK = None  # gesetzt, solange das Sync-Fenster offen ist


def log(msg: str) -> None:
    if LOG_SINK:
        LOG_SINK(msg)
        return
    print(msg, flush=True)


def vlog(msg: str) -> None:
    if VERBOSE:
        print("  · " + msg, flush=True)


# --------------------------------------------------------------------------- Config / Schlüsselbund

def load_config() -> dict:
    if not CONFIG_FILE.exists():
        log("Noch nicht eingerichtet. Bitte zuerst ausführen:  ilias-sync setup")
        sys.exit(1)
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


# Unter macOS wird das Passwort über /usr/bin/security abgelegt: Der Schlüsselbund-Eintrag vertraut dann
# diesem Systemprogramm statt dem (unsignierten, bei jedem Update wechselnden) Binary – keine Rückfragen.
# Windows/Linux nutzen das keyring-Paket (Anmeldeinformationsverwaltung bzw. Secret Service).

def keychain_get(user: str) -> Optional[str]:
    env = os.environ.get("ILIAS_PASSWORD")
    if env:
        return env
    if IS_MACOS:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", user, "-w"],
            capture_output=True, text=True,
        )
        return r.stdout.rstrip("\n") if r.returncode == 0 else None
    try:
        import keyring
        return keyring.get_password(KEYCHAIN_SERVICE, user)
    except Exception as e:  # noqa
        vlog(f"Schlüsselbund nicht verfügbar: {e}")
        return None


def keychain_set(user: str, password: str) -> None:
    if IS_MACOS:
        subprocess.run(
            ["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", user, "-w", password],
            check=True, capture_output=True,
        )
        return
    import keyring
    keyring.set_password(KEYCHAIN_SERVICE, user, password)


# --------------------------------------------------------------------------- Hilfsfunktionen

def safe_name(name: str, max_len: int = 150) -> str:
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[\/\\:\*\?"<>\|\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    if not name:
        name = "unbenannt"
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name):  # unter Windows reserviert
        name = "_" + name
    if len(name) > max_len:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 8:
            name = stem[: max_len - len(ext) - 1].rstrip() + "." + ext
        else:
            name = name[:max_len].rstrip()
    return name


# ILIAS stellt Sitzungen als "Heute: Titel", "Gestern, 08:30 - 10:00: Titel" oder
# "21. Okt 2026, 08:30 - 10:00: Titel" dar. Relative Tage ändern sich täglich – lokal
# würde so jeden Tag ein neuer Ordner entstehen. Deshalb: festes ISO-Datum voranstellen.
_REL_DAYS = {"vorgestern": -2, "gestern": -1, "heute": 0, "morgen": 1, "übermorgen": 2,
             "yesterday": -1, "today": 0, "tomorrow": 1}
_MONTHS = {"jan": 1, "feb": 2, "mär": 3, "mrz": 3, "mar": 3, "apr": 4, "mai": 5, "may": 5,
           "jun": 6, "jul": 7, "aug": 8, "sep": 9, "okt": 10, "oct": 10, "nov": 11,
           "dez": 12, "dec": 12}
_TIME = r"\d{1,2}:\d{2}"
_DAY_REL = r"(?P<rel>vorgestern|gestern|heute|morgen|übermorgen|yesterday|today|tomorrow)"
_DAY_ABS = r"(?P<d>\d{1,2})\.\s*(?P<m>[A-Za-zÄÖÜäöü]{3,})\.?\s+(?P<y>\d{4})"
_DAY_NUM = r"(?P<nd>\d{1,2})\.(?P<nm>\d{1,2})\.(?P<ny>\d{4})"
# optional: ", 08:30 - 10:00" bzw. "08:30 - 22. Okt 2026, 10:00" (mehrtägig)
_TAIL = rf"(?:,?\s*(?P<start>{_TIME}))?(?:\s*-\s*(?:[^:]*?,\s*)?(?P<end>{_TIME}))?"
_SESSION_RE = re.compile(rf"^\s*(?:{_DAY_REL}|{_DAY_ABS}|{_DAY_NUM}){_TAIL}\s*:\s*(?P<title>.+)$",
                         re.IGNORECASE)


def parse_session(title: str, today: Optional[date] = None) -> Optional[dict]:
    """Sitzungstitel wie ILIAS ihn anzeigt → {day, start, end, title}; None, wenn kein Datum davorsteht.
    start/end sind "HH:MM" oder None (ganztägige Sitzung bzw. keine Uhrzeit angegeben)."""
    m = _SESSION_RE.match(title)
    if not m:
        return None
    try:
        if m.group("rel"):
            day = (today or date.today()) + timedelta(days=_REL_DAYS[m.group("rel").lower()])
        elif m.group("d"):
            mon = _MONTHS.get(m.group("m")[:3].lower())
            if not mon:
                return None
            day = date(int(m.group("y")), mon, int(m.group("d")))
        else:
            day = date(int(m.group("ny")), int(m.group("nm")), int(m.group("nd")))
    except ValueError:
        return None
    norm = lambda t: f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" if t else None  # noqa: E731
    return {"day": day, "start": norm(m.group("start")), "end": norm(m.group("end")),
            "title": m.group("title").strip()}


def stable_title(title: str, today: Optional[date] = None) -> str:
    """"Heute: X" / "21. Okt 2026, 08:30 - 10:00: X" → "2026-10-21 X"; sonst unverändert."""
    p = parse_session(title, today)
    return f"{p['day'].isoformat()} {p['title']}" if p else title


def ref_from_href(href: str) -> Optional[int]:
    for pat in (r"[?&]ref_id=(\d+)", r"goto\.php/[a-z]+/(\d+)", r"[?&]target=[a-z]+_(\d+)"):
        m = re.search(pat, href)
        if m:
            return int(m.group(1))
    return None


def type_from_href(href: str) -> Optional[str]:
    m = re.search(r"goto\.php/([a-z]+)/\d+", href) or re.search(r"[?&]target=([a-z]+)_\d+", href)
    if m:
        return m.group(1)
    if "cmd=sendfile" in href:
        return "file"
    return None


def type_from_icon(el) -> Optional[str]:
    if el is None:
        return None
    for img in el.find_all("img"):
        m = re.search(r"icon_([a-z]+)\.svg", img.get("src", ""))
        if m and m.group(1) not in ("custom", "checked", "alert"):
            return m.group(1)
    return None


def filename_from_cd(cd: Optional[str]) -> Optional[str]:
    if not cd:
        return None
    m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", cd)
    if m:
        return unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"([^"]+)"', cd) or re.search(r"filename\s*=\s*([^;]+)", cd)
    if m:
        raw = m.group(1).strip()
        try:  # requests dekodiert Header als latin-1
            return raw.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return raw
    return None


SIG_VERSION = "v2"
_PROP_DATE_RE = re.compile(rf"\b(?:{_DAY_REL}|{_DAY_ABS}|{_DAY_NUM})(?:,?\s*(?P<start>{_TIME}))?", re.IGNORECASE)


def _sig_core(props: str) -> List[str]:
    """Größe und Version – die Teile, die sich nicht mit dem Kalender ändern."""
    return (re.findall(r"\d+(?:[.,]\d+)?\s*(?:Bytes|KB|MB|GB|kB)", props)
            + [re.sub(r"\s+", " ", v) for v in re.findall(r"Version:?\s*\d+", props, flags=re.I)])


def file_signature(props: str, today: Optional[date] = None) -> str:
    """Aus den Eigenschaften (Größe, Version, Änderungsdatum) einen stabilen Änderungs-Fingerabdruck bauen.
    ILIAS zeigt das Datum relativ an („Heute, 13:47“ → morgen „Gestern, 13:47“ → dann „14. Dez 2026,
    13:47“). Das wird hier in ein festes Datum umgerechnet, sonst sähe die Datei jeden Tag „geändert“ aus."""
    parts = _sig_core(props)
    for m in _PROP_DATE_RE.finditer(props):
        p = parse_session(m.group(0) + ": x", today)
        if p:
            parts.append(p["day"].isoformat() + (f" {p['start']}" if p["start"] else ""))
    return f"{SIG_VERSION}|" + (" | ".join(parts) if parts else props)


def same_file_old_sig(old_sig: str, new_sig: str) -> bool:
    """Übergang von der alten Signatur (mit „Heute, …“) zur neuen: gleich, wenn Größe und Version
    übereinstimmen. Nur für Einträge ohne Versionspräfix und nur, wenn es überhaupt Größe/Version gibt."""
    if old_sig.startswith(SIG_VERSION + "|"):
        return False
    core = _sig_core(new_sig)
    return bool(core) and core == _sig_core(old_sig)


_SIZE_RE = re.compile(r"(\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?)\s*(Bytes|KB|kB|MB|GB)\b")
_SIZE_UNIT = {"bytes": 1, "kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3}


def size_from_props(props: str) -> int:
    """„pdf | 1,2 MB | …“ → ungefähre Größe in Bytes (ILIAS rundet; 0, wenn nicht angegeben)."""
    m = _SIZE_RE.search(props)
    if not m:
        return 0
    num = m.group(1)
    if "," in num or re.fullmatch(r"\d{1,3}(?:\.\d{3})+", num):  # deutsch: 1.234,5
        num = num.replace(".", "").replace(",", ".")
    return int(float(num) * _SIZE_UNIT[m.group(2).lower()])


def fmt_size(n: float) -> str:
    """Bytes → „1,8 GB“ / „350 MB“ / „12 KB“."""
    for unit, f in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if n >= f * 0.95:
            v = n / f
            txt = f"{v:.1f}" if v < 10 else f"{v:.0f}"
            return txt.replace(".", ",") + " " + unit
    return f"{int(n)} Bytes"


def folder_size(path: Path) -> int:
    """Platz, den die Dateien in einem Ordner belegen (ohne die eigenen Verwaltungsdateien)."""
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            if f in (STATE_NAME, META_NAME) or f.startswith(".ilias-"):
                continue
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def scan_course(il: "Ilias", course_ref: int) -> dict:
    """Kurs nur durchsehen (nichts herunterladen): wie viele Dateien, wie groß laut ILIAS?"""
    seen_refs: set = set()
    files: set = set()
    size = 0

    def walk(ref: int, depth: int) -> None:
        nonlocal size
        if ref in seen_refs or depth > MAX_DEPTH:
            return
        seen_refs.add(ref)
        for it in il.children(ref):
            if it.type == "file" and it.ref_id not in files:
                files.add(it.ref_id)
                size += size_from_props(it.props)
            elif it.type in CONTAINER_TYPES:
                walk(it.ref_id, depth + 1)
    walk(course_ref, 0)
    return {"size": size, "files": len(files), "sized_at": int(time.time())}


def ext_from_props(props: str) -> str:
    first = props.split("|")[0].strip().lower()
    return "." + first if re.fullmatch(r"[a-z0-9]{1,6}", first) else ""


def is_login_page(html: str) -> bool:
    return bool(re.search(r'type="password"', html)) and ("login" in html.lower() or "ilstartupgui" in html.lower())




# --------------------------------------------------------------------------- Parsing

@dataclass
class Item:
    type: str
    ref_id: int
    title: str
    url: str
    props: str


def parse_items(html: str, page_url: str) -> List[Item]:
    """Listeneinträge (Dateien, Ordner, Kurse ...) aus einer ILIAS-Seite extrahieren."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("#ilContentContainer") or soup.find("main") or soup
    items: Dict[int, Item] = {}

    # Klassische Container-Listen (Kurs-, Ordner-, Gruppenansicht)
    for li in root.select("div.il_ContainerListItem"):
        a = li.select_one("a.il_ContainerItemTitle") or li.select_one(".il_ContainerItemTitle a")
        if not a or not a.get("href"):
            continue
        href = urljoin(page_url, a["href"])
        ref = ref_from_href(href)
        if ref is None:
            continue
        outer = li.find_parent(class_=re.compile(r"ilContainerListItemOuter")) or li.parent
        typ = type_from_icon(outer) or type_from_href(href)
        props = " | ".join(p.get_text(" ", strip=True) for p in li.select(".il_ItemProperty"))
        if typ and ref not in items:
            items[ref] = Item(typ, ref, a.get_text(" ", strip=True), href, props)

    # Neuere UI-Komponenten (Dashboard / Mitgliedschaften in ILIAS 8/9)
    for it in root.select("div.il-item, div.il-std-item"):
        a = it.select_one(".il-item-title a")
        if not a or not a.get("href"):
            continue
        href = urljoin(page_url, a["href"])
        ref = ref_from_href(href)
        if ref is None or ref in items:
            continue
        typ = type_from_href(href) or type_from_icon(it)
        props = " | ".join(p.get_text(" ", strip=True) for p in it.select(".il-item-property-value"))
        if typ:
            items[ref] = Item(typ, ref, a.get_text(" ", strip=True), href, props)

    return list(items.values())


# --------------------------------------------------------------------------- ILIAS-Client

class LoginError(Exception):
    pass


class Ilias:
    def __init__(self, username: str, password: str, auth_mode: str):
        self.username = username
        self.password = password
        self.auth_mode = auth_mode
        self.s = requests.Session()
        self.s.headers["User-Agent"] = f"{APP}/{__version__} ({platform.system()})"
        self.logged_in = False

    def _dump(self, name: str, html: str) -> None:
        if DEBUG:
            DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            (DEBUG_DIR / f"{int(time.time()*1000)}_{safe_name(name, 60)}.html").write_text(html, encoding="utf-8")

    def login(self) -> None:
        r = self.s.get(urljoin(BASE_URL, f"login.php?client_id={CLIENT_ID}&cmd=force_login&lang=de"), timeout=30)
        self._dump("login_page", r.text)
        soup = BeautifulSoup(r.text, "html.parser")
        pw = soup.find("input", attrs={"type": "password"})
        if not pw:
            raise LoginError("Login-Formular nicht gefunden (Seitenstruktur geändert?)")
        form = pw.find_parent("form")
        action = urljoin(r.url, form.get("action") or r.url)

        data: Dict[str, str] = {}
        radios: Dict[str, list] = {}
        user_set = False
        for inp in form.find_all(["input", "select", "textarea"]):
            name = inp.get("name")
            if not name:
                continue
            t = (inp.get("type") or "text").lower()
            if t == "radio":
                radios.setdefault(name, []).append(inp)
            elif t in ("submit", "button", "image", "reset"):
                continue
            elif t == "checkbox":
                if inp.has_attr("checked"):
                    data[name] = inp.get("value", "on")
            elif t == "password":
                data[name] = self.password
            elif t in ("text", "email") and not user_set:
                data[name] = self.username
                user_set = True
            elif inp.name == "select":
                opt = inp.find("option", selected=True) or inp.find("option")
                data[name] = opt.get("value", "") if opt else ""
            else:
                data[name] = inp.get("value", "")

        # Anmeldungsart (Studenten AD / Mitarbeiter AD / ILIAS-Datenbank) wählen
        wanted = AUTH_MODES.get(self.auth_mode, self.auth_mode).lower()
        for name, opts in radios.items():
            chosen = None
            for o in opts:
                label = ""
                if o.get("id"):
                    lab = soup.find("label", attrs={"for": o["id"]})
                    label = lab.get_text(" ", strip=True) if lab else ""
                label = label or (o.parent.get_text(" ", strip=True) if o.parent else "")
                hay = label.lower()
                if wanted in hay or (self.auth_mode == "ilias" and "datenbank" in hay):
                    chosen = o
                    break
            chosen = chosen or next((o for o in opts if o.has_attr("checked")), opts[0])
            data[name] = chosen.get("value", "")
            vlog(f"Anmeldungsart: {chosen.get('value')}")

        btn = form.find(["button", "input"], attrs={"type": "submit"})
        if btn is not None and btn.get("name"):
            data[btn["name"]] = btn.get("value", "")

        r = self.s.post(action, data=data, timeout=30)
        self._dump("after_login", r.text)
        if is_login_page(r.text) and "logout" not in r.text.lower():
            raise LoginError("Anmeldung fehlgeschlagen – Benutzername, Passwort oder Anmeldungsart prüfen "
                             "(ilias-sync setup).")
        self.logged_in = True
        vlog("Angemeldet.")

    def get(self, url: str) -> requests.Response:
        if not self.logged_in:
            self.login()
        url = urljoin(BASE_URL, url)
        for attempt in range(3):
            try:
                r = self.s.get(url, timeout=60)
            except requests.RequestException as e:
                if attempt == 2:
                    raise
                vlog(f"Netzwerkfehler ({e}), neuer Versuch …")
                time.sleep(3)
                continue
            if "text/html" in r.headers.get("Content-Type", "") and is_login_page(r.text) \
                    and "logout" not in r.text.lower():
                vlog("Sitzung abgelaufen – melde neu an.")
                self.login()
                continue
            self._dump(url.split("/")[-1], r.text if "text/html" in r.headers.get("Content-Type", "") else "")
            return r
        return r

    @staticmethod
    def container_url(ref_id: int) -> str:
        return f"ilias.php?baseClass=ilrepositorygui&ref_id={ref_id}"

    def courses(self) -> List[Item]:
        pages = [
            "ilias.php?baseClass=ilmembershipoverviewgui",
            "ilias.php?baseClass=ilDashboardGUI&cmd=jumpToMemberships",
            "ilias.php?baseClass=ilDashboardGUI&cmd=show",
        ]
        found: Dict[int, Item] = {}
        for p in pages:
            r = self.get(p)
            for it in parse_items(r.text, r.url):
                if it.type in ("crs", "grp"):
                    found.setdefault(it.ref_id, it)
            if found:
                break
        return sorted(found.values(), key=lambda i: i.title.lower())

    def children(self, ref_id: int) -> List[Item]:
        r = self.get(self.container_url(ref_id))
        return parse_items(r.text, r.url)


# --------------------------------------------------------------------------- Sync

def course_entries(courses: List["Item"]) -> List[dict]:
    return [{"ref": c.ref_id, "title": c.title, "folder": safe_name(c.title)} for c in courses]


def merge_courses(old: List[dict], new: List[dict]) -> List[dict]:
    """Aktuelle Kursliste übernehmen, bekannte Größen (size/files) der Kurse behalten."""
    prev = {c.get("ref"): c for c in old}
    out = []
    for c in new:
        e = dict(prev.get(c["ref"], {}))
        e.update(c)
        out.append(e)
    return out


def load_meta(root: Path) -> dict:
    try:
        return json.loads((root / META_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_meta(root: Path, meta: dict) -> None:
    tmp = root / (META_NAME + ".tmp")
    tmp.write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, root / META_NAME)


SEEN_FILE = CONFIG_DIR / "gesehen.json"  # schreibt nur das Fenster


def load_seen() -> Dict[str, str]:
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_seen(seen: Dict[str, str]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen), encoding="utf-8")
    os.replace(tmp, SEEN_FILE)


WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def overview_data(root: Path, state: Dict[str, dict], meta: dict, seen: Dict[str, str],
                  now: Optional[float] = None, skip: Optional[set] = None, week_offset: int = 0) -> dict:
    """Alles, was das Übersichtsfenster zeigt – ohne Netz, nur aus den gespeicherten Daten."""
    import datetime as _dt
    now = time.time() if now is None else now
    now_dt = _dt.datetime.fromtimestamp(now)
    today = now_dt.date()
    files = []
    for key, st in state.items():
        rel = Path(st.get("path", ""))
        if not rel.parts:
            continue
        if skip and rel.parts[0] in skip:
            continue
        added = st.get("added")
        unseen = bool(added) and not st.get("bulk") \
            and seen.get(key) not in {v for v in (st.get("sig"), st.get("sig_prev")) if v}
        files.append({"key": key, "sig": st.get("sig"), "rel": rel.as_posix(), "path": root / rel,
                      "name": rel.name, "course": rel.parts[0],
                      "sub": "/".join(rel.parts[1:-1]), "added": added or 0,
                      "bulk": bool(st.get("bulk")), "unseen": unseen})

    # Diese Woche: Mo–So der laufenden Woche, am Wochenende schon die nächste
    monday = today - _dt.timedelta(days=today.weekday())
    if today.weekday() >= 5:
        monday += _dt.timedelta(days=7)
    monday += _dt.timedelta(days=7 * week_offset)  # im Fenster vor-/zurückgeblättert
    sunday = monday + _dt.timedelta(days=6)
    by_dir: Dict[str, list] = {}
    for f in files:
        by_dir.setdefault(f["rel"].rsplit("/", 1)[0], []).append(f)
    sessions = []
    for se in meta.get("sessions", []):
        try:
            day = _dt.date.fromisoformat(se["day"])
        except (KeyError, ValueError):
            continue
        if not (monday <= day <= sunday) or (skip and se.get("course") in skip):
            continue
        start = se.get("start") or "00:00"
        end = se.get("end") or "23:59"
        t0 = _dt.datetime.combine(day, _dt.time.fromisoformat(start))
        t1 = _dt.datetime.combine(day, _dt.time.fromisoformat(end))
        sfiles = [f for d, fs in by_dir.items() if d == se.get("dir") or d.startswith(se.get("dir", "") + "/")
                  for f in fs]
        sessions.append({**se, "date": day, "t0": t0, "t1": t1,
                         "status": "past" if t1 < now_dt else ("now" if t0 <= now_dt else "future"),
                         "files": sorted(sfiles, key=lambda f: f["name"].lower())})
    sessions.sort(key=lambda x: (x["t0"], x["course"]))
    nxt = next((x for x in sessions if x["status"] in ("now", "future")), None)
    if nxt and nxt["status"] == "future":
        nxt["status"] = "next"
    days = []
    for se in sessions:
        if not days or days[-1]["date"] != se["date"]:
            delta = (se["date"] - today).days
            label = {0: "Heute", 1: "Morgen", -1: "Gestern"}.get(delta, WEEKDAYS[se["date"].weekday()])
            days.append({"date": se["date"], "label": f"{label}, {se['date']:%d.%m.}", "sessions": []})
        days[-1]["sessions"].append(se)

    last_change = meta.get("last_change") or {}
    return {"files": files, "days": days, "week": (monday, sunday),
            "last_sync": meta.get("last_sync"), "last_change": last_change,
            "has_sessions": bool(meta.get("sessions"))}


def filter_new(data: dict, mode: str, now: Optional[float] = None, days: int = 7) -> Dict[str, list]:
    """Neue Dateien nach Kurs gruppiert; mode: 'unseen' | 'range' (letzte `days` Tage, 0 = alle) | 'last'.
    ('week' = 'range' mit 7 Tagen, für ältere Aufrufer.)"""
    now = time.time() if now is None else now
    keys = set(data["last_change"].get("keys", []))
    if mode == "week":
        mode, days = "range", 7
    pick = {
        "unseen": lambda f: f["unseen"],
        # „Alle“ zeigt auch die Dateien vom allerersten Sync, ein Zeitraum nur echte Neuzugänge
        "range": (lambda f: True) if days <= 0 else (lambda f: not f["bulk"] and f["added"] >= now - days * 86400),
        "last": lambda f: f["key"] in keys,
    }[mode]
    groups: Dict[str, list] = {}
    for f in sorted((f for f in data["files"] if pick(f)), key=lambda f: -f["added"]):
        groups.setdefault(f["course"], []).append(f)
    return groups


def open_path(path: Path) -> None:
    if IS_WINDOWS:
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["open" if IS_MACOS else "xdg-open", str(path)])


def reveal_path(path: Path) -> None:
    """Datei im Explorer/Finder markiert anzeigen (Linux: Ordner öffnen)."""
    if IS_WINDOWS:
        subprocess.Popen(f'explorer /select,"{path}"')
    elif IS_MACOS:
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])


class SyncCancelled(BaseException):
    """Sync wurde im Fenster abgebrochen (z. B. weil die Kursauswahl geändert wurde).
    BaseException, damit die „Fehler bei einer Datei → weiter“-Behandlung ihn nicht verschluckt."""


class Syncer:
    def __init__(self, ilias: Ilias, root: Path, dry_run: bool):
        self.cancel = None      # threading.Event – gesetzt = abbrechen
        self.progress = None    # Rückruf für die Fortschrittsanzeige im Fenster
        self.done_bytes = 0     # Größe (laut ILIAS) aller bisher bearbeiteten Dateien
        self._last_report = 0.0
        self.il = ilias
        self.root = root
        self.dry = dry_run
        self.state_file = root / STATE_NAME
        self.state: Dict[str, dict] = json.loads(self.state_file.read_text(encoding="utf-8")) \
            if self.state_file.exists() else {}
        self.visited: set = set()
        self.files_done: set = set()  # eine Datei kann z. B. als Sitzungsmaterial UND im Kurs auftauchen
        self.new: List[str] = []
        self.updated: List[str] = []
        self.errors: List[str] = []
        self.changed_keys: List[str] = []
        self.sessions: List[dict] = []
        self.course_stats: Dict[int, dict] = {}  # ref → {size, files} laut ILIAS (für die Kursauswahl)
        self.current_course: Optional[int] = None
        # Schnell-Sync: (von, bis) – in jedem Kurs nur die Startseite und die Sitzungen in diesem Zeitraum
        self.quick: Optional[Tuple[date, date]] = None
        # Allererster Sync: alles ist „neu“ – das soll nicht als hunderte ungelesene Dateien auftauchen
        self.initial = not self.state

    def save_state(self) -> None:
        if self.dry:
            return
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def owner_of(self, rel: str) -> Optional[str]:
        for ref, st in self.state.items():
            if st.get("path") == rel:
                return ref
        return None

    def remove_empty_dirs(self, d: Path) -> None:
        """Leere Ordner nach oben hin aufräumen (nur innerhalb des Sync-Ordners)."""
        try:
            while d != self.root and self.root in d.parents:
                junk = [p for p in d.iterdir() if p.name in (".DS_Store", "Thumbs.db", "desktop.ini")]
                if any(p not in junk for p in d.iterdir()):
                    return
                for p in junk:
                    p.unlink()
                d.rmdir()
                d = d.parent
        except OSError:
            pass

    def check(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise SyncCancelled()

    def report(self, force: bool = True, **info) -> None:
        if not self.progress:
            return
        now = time.time()
        if not force and now - self._last_report < 0.2:
            return
        self._last_report = now
        try:
            self.progress(dict(info, done=self.done_bytes))
        except Exception:  # noqa – Anzeige darf den Sync nie stören
            pass

    def sync_course(self, course: Item, idx: int = 1, total: int = 1) -> None:
        self.report(kind="course", idx=idx, n=total, title=course.title)
        log(f"▸ {course.title}")
        self.current_course = course.ref_id
        self.course_stats[course.ref_id] = {"size": 0, "files": 0}
        self.walk(course.ref_id, self.root / safe_name(course.title), 0)

    def walk(self, ref_id: int, local_dir: Path, depth: int) -> None:
        if ref_id in self.visited or depth > MAX_DEPTH:
            return
        self.visited.add(ref_id)
        try:
            children = self.il.children(ref_id)
        except Exception as e:  # noqa
            self.errors.append(f"{local_dir}: {e}")
            return
        used_names: Dict[str, int] = {}
        for it in children:
            self.check()
            if it.type == "file":
                self.sync_file(it, local_dir)
            elif it.type in CONTAINER_TYPES:
                name = safe_name(stable_title(it.title))
                if used_names.get(name, it.ref_id) != it.ref_id:
                    name = f"{name} ({it.ref_id})"
                used_names[name] = it.ref_id
                vlog(f"→ {it.type}: {it.title}")
                ps = parse_session(it.title) if it.type == "sess" else None
                if ps:
                    rel_dir = (local_dir / name).relative_to(self.root)
                    self.sessions.append({
                        "ref": it.ref_id, "course": rel_dir.parts[0], "title": ps["title"],
                        "day": ps["day"].isoformat(), "start": ps["start"], "end": ps["end"],
                        "dir": rel_dir.as_posix()})
                if self.quick and depth == 0 and not (ps and self.quick[0] <= ps["day"] <= self.quick[1]):
                    vlog(f"  (Schnell-Sync: übersprungen) {it.title}")
                    continue
                self.walk(it.ref_id, local_dir / name, depth + 1)

    def sync_file(self, it: Item, local_dir: Path) -> None:
        key = str(it.ref_id)
        if key in self.files_done:  # pro Sync nur einmal – sonst würde sie zwischen Ordnern hin- und herwandern
            return
        self.files_done.add(key)
        self.check()
        stats = self.course_stats.get(self.current_course or -1)
        fsize = size_from_props(it.props)
        if stats is not None:
            stats["size"] += fsize
            stats["files"] += 1
        self.done_bytes += fsize
        self.report(force=False, kind="file", name=it.title)
        sig = file_signature(it.props)
        st = self.state.get(key)
        if st and st.get("sig") != sig and same_file_old_sig(st.get("sig", ""), sig) \
                and (self.root / st["path"]).exists():
            st["sig_prev"], st["sig"] = st.get("sig"), sig  # alte Signatur übernehmen, nicht neu laden
            if not self.dry:
                self.save_state()
        if st and st.get("sig") == sig and (self.root / st["path"]).exists():
            old = self.root / st["path"]
            if old.parent == local_dir:
                vlog(f"unverändert: {st['path']}")
                return
            # Ordner wurde umbenannt (z. B. "Heute: …" → Datum) → Datei verschieben statt neu laden
            target = local_dir / old.name
            rel = str(target.relative_to(self.root))
            owner = self.owner_of(rel)
            if not target.exists() and (owner is None or owner == key):
                if self.dry:
                    log(f"  [verschoben] {st['path']} → {rel}")
                    return
                local_dir.mkdir(parents=True, exist_ok=True)
                os.replace(old, target)
                st["path"] = rel
                self.save_state()
                log(f"  → {rel}")
                self.remove_empty_dirs(old.parent)
                return
        if self.dry:
            label = "geändert" if st else "neu"
            log(f"  [{label}] {(local_dir / safe_name(it.title)).relative_to(self.root)}")
            return

        url = it.url if ("download" in it.url or "sendfile" in it.url) \
            else urljoin(BASE_URL, f"goto.php?target=file_{it.ref_id}_download&client_id={CLIENT_ID}")
        try:
            r = self.il.s.get(url, stream=True, timeout=120)
            if "text/html" in r.headers.get("Content-Type", "") and not r.headers.get("Content-Disposition"):
                r.close()
                self.il.login()
                r = self.il.s.get(url, stream=True, timeout=120)
                if "text/html" in r.headers.get("Content-Type", "") and not r.headers.get("Content-Disposition"):
                    raise RuntimeError("Download liefert eine Webseite statt einer Datei")
            r.raise_for_status()

            fname = filename_from_cd(r.headers.get("Content-Disposition")) or (it.title + ext_from_props(it.props))
            fname = safe_name(fname)
            target = local_dir / fname
            rel = str(target.relative_to(self.root))
            owner = self.owner_of(rel)
            if owner and owner != key:  # gleicher Name, anderes ILIAS-Objekt
                stem, ext = os.path.splitext(fname)
                target = local_dir / f"{stem} ({it.ref_id}){ext}"
                rel = str(target.relative_to(self.root))

            # Lokal bearbeitete Version nicht stillschweigend überschreiben
            if st:
                old = self.root / st["path"]
                if old.exists():
                    s = old.stat()
                    if int(s.st_mtime) != st.get("mtime") or s.st_size != st.get("size"):
                        backup = old.with_name(f"{old.stem} (lokal {time.strftime('%Y-%m-%d %H%M')}){old.suffix}")
                        old.rename(backup)
                        log(f"  ! lokale Änderung gesichert: {backup.name}")
                    elif old != target:
                        old.unlink()  # in ILIAS umbenannt/verschoben
                        self.remove_empty_dirs(old.parent)

            local_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=local_dir, prefix=".ilias-dl-")
            length = int(r.headers.get("Content-Length") or 0) or fsize
            got = 0
            self.report(kind="dl", name=fname, got=0, size=length)
            try:
                with os.fdopen(fd, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        self.check()
                        f.write(chunk)
                        got += len(chunk)
                        self.report(force=False, kind="dl", name=fname, got=got, size=length)
            except BaseException:
                r.close()
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            adopted = False
            if target.exists() and not (st and (self.root / st["path"]) == target):
                # Datei liegt schon da, gehört aber zu keinem Eintrag (z. B. Neuinstallation ohne
                # .ilias-sync-state.json): Inhalt vergleichen statt blind zu überschreiben.
                if filecmp.cmp(tmp, target, shallow=False):
                    os.remove(tmp)
                    adopted = True
                else:
                    backup = target.with_name(f"{target.stem} (lokal {time.strftime('%Y-%m-%d %H%M')}){target.suffix}")
                    target.rename(backup)
                    log(f"  ! vorhandene, abweichende Datei gesichert: {backup.name}")
            if not adopted:
                os.replace(tmp, target)
            s = target.stat()
            self.state[key] = {"path": rel, "sig": sig, "mtime": int(s.st_mtime), "size": s.st_size,
                               "title": it.title, "added": int(time.time())}
            if self.initial or adopted:
                self.state[key]["bulk"] = True
            self.save_state()
            if adopted:
                vlog(f"  = schon vorhanden: {rel}")
                return
            (self.updated if st else self.new).append(rel)
            self.changed_keys.append(key)
            log(f"  {'↻' if st else '+'} {rel}")
        except Exception as e:  # noqa
            self.errors.append(f"{it.title}: {e}")
            log(f"  ✗ {it.title}: {e}")


# --------------------------------------------------------------------------- Befehle

def make_client(cfg: dict) -> Ilias:
    pw = keychain_get(cfg["username"])
    if not pw:
        log(f"Kein Passwort {PW_STORE} gefunden. Bitte  ilias-sync setup  ausführen "
            "(oder Umgebungsvariable ILIAS_PASSWORD setzen).")
        sys.exit(1)
    return Ilias(cfg["username"], pw, cfg.get("auth_mode", "student"))


def filter_courses(cfg: dict, courses: List[Item]) -> List[Item]:
    inc = [re.compile(p, re.I) for p in cfg.get("include", [])]
    exc = [re.compile(p, re.I) for p in cfg.get("exclude", [])]
    skip = set(cfg.get("skip_courses", []))  # im Fenster abgewählte Kurse (ref_id)
    out = []
    for c in courses:
        if c.ref_id in skip:
            continue
        if inc and not any(p.search(c.title) for p in inc):
            continue
        if any(p.search(c.title) for p in exc):
            continue
        out.append(c)
    return out


def cmd_setup(_args) -> None:
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
    print("Einrichtung für myILIAS (KH Freiburg)\n")
    user = input(f"Anmeldename [{cfg.get('username', '')}]: ").strip() or cfg.get("username", "")
    print("Anmeldungsart:  1) Studenten AD   2) Mitarbeiter AD   3) ILIAS-Datenbank")
    default_mode = {"student": "1", "mitarbeiter": "2", "ilias": "3"}.get(cfg.get("auth_mode", "student"), "1")
    choice = input(f"Auswahl [{default_mode}]: ").strip() or default_mode
    mode = {"1": "student", "2": "mitarbeiter", "3": "ilias"}.get(choice, "student")
    pw = getpass.getpass(f"Passwort (wird {PW_STORE} gespeichert): ")
    default_dir = cfg.get("target_dir", str(Path.home() / "ILIAS"))
    target = input(f"Zielordner [{default_dir}]: ").strip() or default_dir
    target = str(Path(target).expanduser().resolve())

    print("\nTeste Anmeldung …")
    il = Ilias(user, pw, mode)
    try:
        il.login()
        courses = il.courses()
    except LoginError as e:
        print(f"✗ {e}")
        sys.exit(1)
    print(f"✓ Angemeldet – {len(courses)} Kurse/Gruppen gefunden.")

    try:
        keychain_set(user, pw)
    except Exception as e:  # noqa
        print(f"✗ Passwort konnte nicht gespeichert werden ({e}).\n"
              "  Alternativ das Passwort über die Umgebungsvariable ILIAS_PASSWORD übergeben.")
    cfg.update({"username": user, "auth_mode": mode, "target_dir": target})
    cfg.setdefault("include", [])
    cfg.setdefault("exclude", [])
    save_config(cfg)
    Path(target).mkdir(parents=True, exist_ok=True)
    print(f"\nGespeichert in {CONFIG_FILE}\nJetzt synchronisieren mit:  ilias-sync sync")


def cmd_courses(args) -> None:
    cfg = load_config()
    off, on = set(getattr(args, "aus", None) or []), set(getattr(args, "an", None) or [])
    if off or on:
        cfg["skip_courses"] = sorted((set(cfg.get("skip_courses", [])) | off) - on)
        save_config(cfg)
    il = make_client(cfg)
    courses = il.courses()
    active = {c.ref_id for c in filter_courses(cfg, courses)}
    for c in courses:
        mark = "✓" if c.ref_id in active else "–"
        print(f"{mark} [{c.type} {c.ref_id}] {c.title}")
    if not courses:
        print("Keine Kurse gefunden. Mit --debug ausführen und die HTML-Dateien prüfen.")


def cmd_termine(_args) -> None:
    """Nur lesen: welche Sitzungen (mit Datum/Uhrzeit) liefert ILIAS pro Kurs? Lädt keine Dateien."""
    cfg = load_config()
    il = make_client(cfg)
    courses = filter_courses(cfg, il.courses())
    total = timed = unparsed = with_sess = 0
    for c in courses:
        found: List[tuple] = []
        seen: set = set()
        stack = [(c.ref_id, 0)]
        while stack:
            ref, depth = stack.pop()
            if ref in seen or depth > MAX_DEPTH:
                continue
            seen.add(ref)
            try:
                kids = il.children(ref)
            except Exception as e:  # noqa
                print(f"  ✗ {c.title}: {e}")
                continue
            for it in kids:
                if it.type == "sess":
                    found.append((it, parse_session(it.title)))
                if it.type in CONTAINER_TYPES:
                    stack.append((it.ref_id, depth + 1))
        print(f"\n▸ {c.title}  –  {len(found)} Sitzung(en)")
        if found:
            with_sess += 1
        for it, p in sorted(found, key=lambda x: (x[1]["day"] if x[1] else date.max, x[0].title)):
            total += 1
            if p and p["start"]:
                timed += 1
            if not p:
                unparsed += 1
            when = (f"{'Mo Di Mi Do Fr Sa So'.split()[p['day'].weekday()]} {p['day']:%d.%m.%Y}  {p['start'] + '–' + (p['end'] or '?') if p['start'] else 'ohne Uhrzeit'}"
                    if p else "NICHT ERKANNT")
            print(f"    {when:<32} roh: {it.title!r}")
            if it.props:
                print(f"    {'':<32} Eigenschaften: {it.props!r}")
    print(f"\nZusammenfassung: {len(courses)} Kurse, davon {with_sess} mit Sitzungen; "
          f"{total} Sitzungen, {timed} mit Uhrzeit, {unparsed} nicht erkannt.")


QUICK_DAYS_BACK, QUICK_DAYS_AHEAD = 14, 7  # Schnell-Sync: Sitzungen der letzten 2 Wochen und der nächsten Woche


def run_sync(cfg: dict, dry_run: bool = False, cancel=None, progress=None, quick: bool = False):
    """Synchronisiert; gibt (neu, aktualisiert, Fehler) zurück und den Syncer für Mitteilungen.
    cancel: threading.Event zum Abbrechen; progress: Rückruf mit Fortschritts-Infos (für das Fenster)."""
    root = Path(cfg["target_dir"]).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    il = make_client(cfg)
    started = time.time()
    log(time.strftime("%Y-%m-%d %H:%M:%S") + (" – Schnell-Sync" if quick else " – Sync") + f" nach {root}"
        + (" (Probelauf)" if dry_run else ""))
    all_courses = il.courses()
    if not dry_run and all_courses:  # für die Kursauswahl im Fenster (ohne erneute Anmeldung)
        meta = load_meta(root)
        meta["courses"] = merge_courses(meta.get("courses", []), course_entries(all_courses))
        save_meta(root, meta)
    courses = filter_courses(cfg, all_courses)
    if not courses:
        log("Keine Kurse ausgewählt – nichts zu tun (Auswahl im Fenster unter „Kurse …“)."
            if all_courses else "Keine Kurse gefunden.")
        return 0, 0, 0
    syncer = Syncer(il, root, dry_run)
    syncer.cancel, syncer.progress = cancel, progress
    if quick:
        today = date.today()
        syncer.quick = (today - timedelta(days=QUICK_DAYS_BACK), today + timedelta(days=QUICK_DAYS_AHEAD))
        log(f"Nur Kursstartseiten und Sitzungen vom {syncer.quick[0]:%d.%m.} bis {syncer.quick[1]:%d.%m.} – "
            "Ordner ohne Datum werden übersprungen.")
    # Gesamtgröße der Auswahl (aus früheren Syncs/der Kursauswahl bekannt) → Fortschritt in Prozent
    known = {c.get("ref"): c.get("size") for c in load_meta(root).get("courses", [])}
    sizes = [known.get(c.ref_id) for c in courses]
    syncer.report(kind="start", n=len(courses), quick=quick,
                  total=sum(sizes) if sizes and all(z for z in sizes) and not quick else 0)
    for i, c in enumerate(courses, 1):
        syncer.sync_course(c, i, len(courses))
    n, u, e = len(syncer.new), len(syncer.updated), len(syncer.errors)
    if not dry_run:
        meta = load_meta(root)
        meta["last_sync"] = int(time.time())
        if quick:  # Sitzungen in übersprungenen Ordnern nicht vergessen – bis zum nächsten vollen Sync
            refs = {se["ref"] for se in syncer.sessions}
            meta["sessions"] = syncer.sessions + [se for se in meta.get("sessions", []) if se.get("ref") not in refs]
        else:
            meta["sessions"] = syncer.sessions
            meta["last_full_sync"] = int(time.time())
        now_ts = int(time.time())
        for c in meta.get("courses", []):
            if not quick and c.get("ref") in syncer.course_stats:  # Schnell-Sync sieht nur einen Teil
                c.update(syncer.course_stats[c["ref"]], sized_at=now_ts)
        if syncer.changed_keys and not syncer.initial:
            meta["last_change"] = {"at": int(time.time()), "keys": syncer.changed_keys}
        save_meta(root, meta)
    log(f"Fertig in {time.time() - started:.0f}s: {n} neu, {u} aktualisiert, {e} Fehler.")
    for err in syncer.errors:
        log(f"  Fehler: {err}")
    run_sync.last = syncer  # type: ignore[attr-defined]
    return n, u, e


def cmd_sync(args) -> None:
    if getattr(args, "notify", False):
        # Aufruf aus einer alten Hintergrund-Automatik (bis 1.6): nicht mehr syncen, sondern aufräumen
        remove_legacy_schedule(force=True)
        return
    cfg = load_config()
    try:
        run_sync(cfg, args.dry_run, quick=getattr(args, "quick", False))
    except LoginError as e:
        log(f"✗ {e}")
        sys.exit(1)


def self_command() -> List[str]:
    """Befehl, mit dem sich ilias-sync selbst aufruft (Binary oder Python-Skript)."""
    if FROZEN:
        if IS_WINDOWS and win_installed_exe().exists():
            return [str(win_installed_exe())]  # nicht die Datei im Download-Ordner
        return [str(Path(sys.executable).resolve())]
    return [str(Path(sys.executable).resolve()), str(Path(__file__).resolve())]


def remove_legacy_schedule(force: bool = False) -> bool:
    """Entfernt den automatischen Sync, den Versionen bis 1.6 eingerichtet haben (launchd-Job,
    Windows-Aufgabe bzw. systemd-Timer). Läuft beim Start einmal; danach merkt sich eine Markerdatei,
    dass nichts mehr zu tun ist. Gibt True zurück, wenn etwas entfernt wurde."""
    if TEST_MODE:
        return False
    marker = CONFIG_DIR / ".autosync-entfernt"
    if marker.exists() and not force:
        return False
    removed = False

    def write_marker() -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        marker.write_text("Automatischer Sync entfernt (ab 1.7.0 nur noch per Knopfdruck).\n", encoding="utf-8")
    try:
        if IS_MACOS:
            if LAUNCHD_PLIST.exists():
                LAUNCHD_PLIST.unlink(missing_ok=True)
                removed = True
                write_marker()
                vlog("Alter automatischer Sync entfernt.")
                # zuletzt: das Abmelden beendet einen gerade laufenden Job – evtl. diesen Prozess selbst
                r = subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"],
                                   capture_output=True)
                if r.returncode != 0:
                    subprocess.run(["launchctl", "remove", LAUNCHD_LABEL], capture_output=True)
                return True
        elif IS_WINDOWS:
            q = subprocess.run(["schtasks", "/Query", "/TN", WIN_TASK_NAME], capture_output=True,
                               creationflags=_no_window())
            if q.returncode == 0:
                subprocess.run(["schtasks", "/Delete", "/TN", WIN_TASK_NAME, "/F"], capture_output=True,
                               creationflags=_no_window())
                removed = True
        else:
            timer = SYSTEMD_DIR / f"{APP}.timer"
            service = SYSTEMD_DIR / f"{APP}.service"
            if timer.exists() or service.exists():
                if shutil.which("systemctl"):
                    subprocess.run(["systemctl", "--user", "disable", "--now", timer.name], capture_output=True)
                timer.unlink(missing_ok=True)
                service.unlink(missing_ok=True)
                if shutil.which("systemctl"):
                    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
                removed = True
        write_marker()
    except Exception as e:  # noqa – Aufräumen darf den Start nie verhindern
        vlog(f"Alter automatischer Sync konnte nicht entfernt werden: {e}")
    if removed:
        vlog("Alter automatischer Sync entfernt.")
    return removed


# --------------------------------------------------------------------------- Programmsymbol / App
MAC_APP = "ILIAS-Sync.app"


def asset_path(name: str) -> Optional[Path]:
    """Mitgelieferte Datei aus assets/ (im fertigen Programm von PyInstaller entpackt)."""
    base = Path(getattr(sys, "_MEIPASS", "")) if FROZEN else Path(__file__).resolve().parent
    p = base / "assets" / name
    return p if p.exists() else None


def _write_if_changed(path: Path, data: bytes, mode: Optional[int] = None) -> bool:
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mode is not None:
        path.chmod(mode)
    return True


def mac_app_path() -> Path:
    for base in (Path("/Applications"), Path.home() / "Applications"):
        if (base / MAC_APP).exists():
            return base / MAC_APP
    if os.access("/Applications", os.W_OK):
        return Path("/Applications") / MAC_APP
    return Path.home() / "Applications" / MAC_APP


def install_launcher() -> Optional[Path]:
    """Legt ein Programmsymbol an, damit man ILIAS-Sync ohne Terminal starten kann:
    macOS → „ILIAS-Sync“ im Ordner Programme (Launchpad/Spotlight), Linux → Eintrag im Anwendungsmenü.
    Unter Windows erledigt das die Selbstinstallation (Startmenü). Gibt den Pfad zurück (oder None)."""
    if TEST_MODE or IS_WINDOWS:
        return None
    cmd = " ".join(shlex.quote(a) for a in self_command())
    icon = asset_path("icon.icns" if IS_MACOS else "icon-256.png")
    if IS_MACOS:
        app = mac_app_path()
        c = app / "Contents"
        exe = c / "MacOS" / "ILIAS-Sync"
        if FROZEN:
            # Direkt auf das echte (universelle) Programm verweisen. Ein Shell-Skript an dieser Stelle hält
            # macOS auf Apple-Chips für ein Intel-Programm und will dann Rosetta installieren.
            real = Path(sys.executable).resolve()
            changed = not (exe.is_symlink() and os.readlink(exe) == str(real))
            if changed:
                if exe.is_symlink() or exe.exists():
                    exe.unlink()
                exe.parent.mkdir(parents=True, exist_ok=True)
                exe.symlink_to(real)
        else:
            if exe.is_symlink():
                exe.unlink()  # sonst würde unten durch den Link hindurch das Programm überschrieben
            changed = _write_if_changed(exe, f"#!/bin/bash\n# Startet ILIAS-Sync (Fenster)\nexec {cmd}\n".encode(),
                                        0o755)
        plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>ILIAS-Sync</string>
  <key>CFBundleDisplayName</key><string>ILIAS-Sync</string>
  <key>CFBundleIdentifier</key><string>{LAUNCHD_LABEL}.app</string>
  <key>CFBundleExecutable</key><string>ILIAS-Sync</string>
  <key>CFBundleIconFile</key><string>icon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>{__version__}</string>
  <key>LSMinimumSystemVersion</key><string>10.13</string>
  <key>LSArchitecturePriority</key><array><string>arm64</string><string>x86_64</string></array>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
"""
        changed |= _write_if_changed(c / "Info.plist", plist.encode())
        if icon:
            changed |= _write_if_changed(c / "Resources" / "icon.icns", icon.read_bytes())
        if changed:
            os.utime(app)  # Finder/Dock laden das Symbol neu
            lsreg = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework"
                     "/Support/lsregister")
            if Path(lsreg).exists():
                subprocess.run([lsreg, "-f", str(app)], capture_output=True)
        return app
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    icon_dst = data_home / "icons" / "hicolor" / "256x256" / "apps" / f"{APP}.png"
    if icon:
        _write_if_changed(icon_dst, icon.read_bytes())
    desktop = data_home / "applications" / f"{APP}.desktop"
    _write_if_changed(desktop, (
        "[Desktop Entry]\nType=Application\nName=ILIAS-Sync\n"
        "Comment=myILIAS-Kursdateien synchronisieren\n"
        f"Exec={cmd}\nIcon={icon_dst if icon else APP}\nTerminal=false\nCategories=Education;Network;\n"
    ).encode(), 0o755)
    return desktop


def cmd_schedule(_args) -> None:
    """Nur noch aus Kompatibilität: entfernt einen alten automatischen Sync."""
    removed = remove_legacy_schedule(force=True)
    print("Automatischer Sync entfernt." if removed else "Es ist kein automatischer Sync eingerichtet.")
    print("Synchronisiert wird nur noch per Knopf im Fenster oder mit:  ilias-sync sync")


def ask_yes(question: str, default: bool = True) -> bool:
    ans = input(f"{question} [{'J/n' if default else 'j/N'}]: ").strip().lower()
    return default if not ans else ans in ("j", "ja", "y", "yes")


def cmd_default(_args) -> None:
    """Ohne Befehl gestartet (z. B. per Doppelklick): beim ersten Mal einrichten, sonst einfach syncen."""
    sync_args = argparse.Namespace(dry_run=False, notify=False)
    if not CONFIG_FILE.exists():
        cmd_setup(_args)
        print()
        if not ask_yes("Jetzt synchronisieren?"):
            return
    cmd_sync(sync_args)


# --------------------------------------------------------------------------- Windows: Selbstinstallation

def win_install_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Programs" / APP


def win_installed_exe() -> Path:
    return win_install_dir() / f"{APP}.exe"


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def win_self_install() -> None:
    """Aus dem Download-Ordner gestartet → Programm an einen festen Ort kopieren, Startmenü- und
    Desktop-Verknüpfung anlegen und in den PATH aufnehmen. So kann die Download-Datei gelöscht
    werden, ohne dass die Verknüpfungen kaputtgehen. Eine neuere Version ersetzt die alte."""
    if not (IS_WINDOWS and FROZEN):
        return
    me = Path(sys.executable).resolve()
    dest = win_installed_exe()
    if os.path.normcase(str(me)) != os.path.normcase(str(dest.resolve() if dest.exists() else dest)):
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".new")
        try:
            shutil.copyfile(me, tmp)
            try:
                os.replace(tmp, dest)
            except OSError:
                # Die installierte Version läuft gerade (z. B. ein zweites Fenster): eine laufende
                # .exe kann man nicht überschreiben, aber umbenennen – sie wird beim nächsten Start gelöscht.
                old = dest.with_name(dest.name + ".old")
                try:
                    old.unlink()
                except OSError:
                    pass
                os.replace(dest, old)
                try:
                    os.replace(tmp, dest)
                except OSError:
                    os.replace(old, dest)  # zurückrollen
                    raise
        except OSError as e:
            vlog(f"Installation übersprungen: {e}")
            try:
                tmp.unlink()
            except OSError:
                pass
            if not dest.exists():
                return
        try:
            os.remove(str(dest) + ":Zone.Identifier")  # „aus dem Internet“-Markierung entfernen
        except OSError:
            pass
    ps = (
        "$w=New-Object -ComObject WScript.Shell;"
        "foreach($d in @([Environment]::GetFolderPath('Programs'),[Environment]::GetFolderPath('Desktop'))){"
        "if(-not $d){continue};$s=$w.CreateShortcut((Join-Path $d 'ILIAS-Sync.lnk'));"
        "$s.TargetPath=$env:ILS_EXE;$s.WorkingDirectory=$env:ILS_DIR;"
        "$s.Description='myILIAS-Kursdateien synchronisieren';$s.Save()}"
    )
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                   env=dict(os.environ, ILS_EXE=str(dest), ILS_DIR=str(dest.parent)),
                   creationflags=_no_window())
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as k:
            try:
                val, typ = winreg.QueryValueEx(k, "Path")
            except FileNotFoundError:
                val, typ = "", winreg.REG_EXPAND_SZ
            parts = [p for p in str(val).split(";") if p]
            d = os.path.normcase(str(dest.parent))
            if not any(os.path.normcase(p.rstrip("\\")) == d for p in parts):
                winreg.SetValueEx(k, "Path", 0, typ, ";".join(parts + [str(dest.parent)]))
                import ctypes
                ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x1A, 0, "Environment", 2, 3000, None)
    except Exception as e:  # noqa
        vlog(f"PATH nicht angepasst: {e}")


def win_owns_console() -> bool:
    """True, wenn das Konsolenfenster nur zu uns gehört (Doppelklick statt Aufruf aus PowerShell)."""
    try:
        import ctypes
        buf = (ctypes.c_uint * 4)()
        return ctypes.windll.kernel32.GetConsoleProcessList(buf, 4) <= 1
    except Exception:  # noqa
        return False


# --------------------------------------------------------------------------- Updates

GITHUB_REPO = "asta-kh/ilias"
GUIDE_URL = "https://asta-kh.de/ilias/"


class UpdateError(Exception):
    pass


def version_tuple(v: str) -> tuple:
    """„v1.10.0“ → (1, 10, 0); Unbekanntes → ()."""
    m = re.match(r"v?(\d+(?:\.\d+)*)", v.strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def update_asset() -> Optional[str]:
    """Name der Release-Datei für dieses System (None: kein fertiges Programm verfügbar)."""
    if IS_WINDOWS:
        return "ilias-sync-windows-x64.exe"
    if IS_MACOS:
        return "ilias-sync-macos"
    return "ilias-sync-linux-x64" if platform.machine().lower() in ("x86_64", "amd64") else None


def update_target() -> Path:
    """Die Programmdatei, die ersetzt wird (Windows: die installierte, nicht die im Download-Ordner)."""
    if IS_WINDOWS and win_installed_exe().exists():
        return win_installed_exe()
    return Path(sys.executable).resolve()


# Plan B (Windows mit Smart App Control): install-python.ps1 installiert ILIAS-Sync als Python-Paket in
# eine eigene Umgebung. Updates laufen dann per pip mit dem signierten Python – ohne neue .exe.
# Die Paketliste muss zu install-python.ps1 passen (nur Pakete ohne kompilierten Code!).
PLANB_DEPS = ["requests", "beautifulsoup4", "keyring", "sv-ttk"]


def planb_venv() -> Optional[Path]:
    """Python-Umgebung der Plan-B-Installation, wenn das Programm gerade daraus läuft (sonst None)."""
    if FROZEN or not IS_WINDOWS:
        return None
    venv = win_install_dir() / "venv"
    try:
        if os.path.normcase(str(Path(sys.prefix).resolve())) == os.path.normcase(str(venv.resolve())):
            return venv
    except OSError:
        pass
    return None


def check_update(timeout: float = 6) -> Optional[dict]:
    """Neuere Version auf GitHub? → {version, url, sums, page}; sonst None. Wirft bei Netzfehlern."""
    import requests
    r = requests.get(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest", timeout=timeout,
                     headers={"Accept": "application/vnd.github+json", "User-Agent": f"{APP}/{__version__}"})
    r.raise_for_status()
    rel = r.json()
    latest = str(rel.get("tag_name", ""))
    if not version_tuple(latest) or version_tuple(latest) <= version_tuple(__version__):
        return None
    if planb_venv():  # Quellcode des Release-Tags, keine fertigen Programme nötig
        return {"version": latest.lstrip("v"), "tag": latest, "pip": True,
                "page": rel.get("html_url") or GUIDE_URL}
    assets = {a.get("name"): a.get("browser_download_url") for a in rel.get("assets", [])}
    name = update_asset()
    if not name or name not in assets or "SHA256SUMS.txt" not in assets:
        return None  # Release wird noch gebaut bzw. kein Programm für dieses System
    return {"version": latest.lstrip("v"), "page": rel.get("html_url") or GUIDE_URL,
            "url": assets.get(name) if name else None, "sums": assets.get("SHA256SUMS.txt"), "asset": name}


def apply_update(info: dict) -> Path:
    """Neue Version laden, Prüfsumme gegen SHA256SUMS.txt der Release prüfen und die Programmdatei
    ersetzen. Gibt den Pfad des neuen Programms zurück."""
    import hashlib
    import requests
    if info.get("pip"):
        return apply_update_pip(info)
    if not FROZEN:
        raise UpdateError("Aus dem Quellcode gestartet – bitte mit  git pull  aktualisieren.")
    if not info.get("url") or not info.get("sums"):
        raise UpdateError("Für dieses System gibt es in der neuen Version kein fertiges Programm.")
    headers = {"User-Agent": f"{APP}/{__version__}"}
    sums = requests.get(info["sums"], timeout=30, headers=headers)
    sums.raise_for_status()
    want = None
    for line in sums.text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == info["asset"]:
            want = parts[0].lower()
    if not want:
        raise UpdateError("Keine Prüfsumme für die neue Version gefunden.")

    target = update_target()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".ilias-sync-update-")
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as f, requests.get(info["url"], stream=True, timeout=120, headers=headers) as r:
            r.raise_for_status()
            for chunk in r.iter_content(1 << 16):
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest() != want:
            raise UpdateError("Prüfsumme stimmt nicht – Download beschädigt. Bitte später nochmal versuchen.")
        os.chmod(tmp, 0o755)
        if IS_WINDOWS:
            # Eine laufende .exe lässt sich nicht überschreiben, aber umbenennen.
            old = target.with_name(target.name + ".old")
            try:
                old.unlink()
            except OSError:
                pass
            if target.exists():
                os.replace(target, old)
            try:
                os.replace(tmp, target)
            except OSError:
                os.replace(old, target)  # zurückrollen
                raise
        else:
            os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    log(f"Aktualisiert auf Version {info['version']}: {target}")
    return target


def apply_update_pip(info: dict) -> Path:
    """Plan B: neue Version per pip in die eigene Python-Umgebung installieren (wie install-python.ps1).
    Smart App Control lässt das zu, weil nur das signierte Python läuft und kein kompilierter Code
    dazukommt. Gibt pythonw.exe zurück (zum Neustart mit -m ilias_sync)."""
    venv = planb_venv()
    if not venv:
        raise UpdateError("Python-Installation nicht gefunden – bitte den Befehl aus Plan B nochmal ausführen.")
    py = venv / "Scripts" / "python.exe"
    base = [str(py), "-m", "pip", "install", "--disable-pip-version-check", "--no-warn-script-location",
            "--quiet"]

    def pip(args: List[str], what: str) -> None:
        r = subprocess.run(base + args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=dict(os.environ, PYTHONIOENCODING="utf-8"), creationflags=_no_window(),
                           timeout=900)
        if r.returncode != 0:
            vlog((r.stdout or "") + (r.stderr or ""))
            last = ((r.stderr or r.stdout or "").strip().splitlines() or [f"Code {r.returncode}"])[-1]
            raise UpdateError(f"{what} fehlgeschlagen: {last}")

    # charset-normalizer gibt es für Windows nur kompiliert → aus den Quellen als reines Python bauen
    pip(["--upgrade", "--no-binary", "charset-normalizer", *PLANB_DEPS], "Pakete aktualisieren")
    pip(["--force-reinstall", "--no-deps", f"https://github.com/{GITHUB_REPO}/archive/{info['tag']}.zip"],
        "ILIAS-Sync installieren")
    site = venv / "Lib" / "site-packages"
    binaries = sorted({p.name for p in site.rglob("*") if p.suffix.lower() in (".pyd", ".dll")})
    if binaries:
        log("Achtung: kompilierte Dateien in der Programmumgebung (" + ", ".join(binaries[:5]) +
            ") – Smart App Control könnte sie blockieren.")
    log(f"Aktualisiert auf Version {info['version']} (Python-Installation): {venv}")
    return venv / "Scripts" / "pythonw.exe"


def cleanup_old_update() -> None:
    """Windows: die beim Update umbenannte alte .exe beim nächsten Start wegräumen."""
    if IS_WINDOWS and FROZEN:
        for p in {update_target(), Path(sys.executable).resolve()}:
            try:
                p.with_name(p.name + ".old").unlink()
            except OSError:
                pass


def restart_program(exe: Path) -> None:
    """Neue Version mit Fenster starten (die aktuelle beendet sich danach selbst)."""
    if IS_WINDOWS:
        planb = exe.name.lower() == "pythonw.exe"  # Plan B: pythonw.exe -m ilias_sync
        subprocess.Popen([str(exe), "-m", "ilias_sync"] if planb else [str(exe)],
                         cwd=str(win_install_dir()) if planb else None,
                         env=dict(os.environ, **{GUI_CHILD_ENV: "1"}),
                         creationflags=_no_window() | getattr(subprocess, "DETACHED_PROCESS", 0))
    else:
        subprocess.Popen([str(exe)], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cmd_update(_args) -> None:
    print(f"Installiert: Version {__version__}")
    try:
        info = check_update()
    except Exception as e:  # noqa
        print(f"✗ Konnte nicht nach Updates suchen: {e}")
        sys.exit(1)
    if not info:
        print("✓ Das ist die neueste Version.")
        return
    print(f"Neue Version {info['version']} gefunden – wird geladen …")
    try:
        target = apply_update(info)
    except Exception as e:  # noqa
        print(f"✗ Update fehlgeschlagen: {e}\n  Von Hand: {GUIDE_URL}")
        sys.exit(1)
    print(f"✓ Aktualisiert: {target}")
    if IS_MACOS:
        print("  Fragt der Mac gleich nach dem Schlüsselbund: Mac-Passwort eingeben → „Immer erlauben“.")


# --------------------------------------------------------------------------- Einrichtungs- und Sync-Fenster

GUI_CHILD_ENV = "ILIAS_SYNC_GUI_CHILD"


def open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["open" if IS_MACOS else "xdg-open", str(path)])


def skipped_folders(cfg: dict, root: Path) -> set:
    """Ordnernamen der im Fenster abgewählten Kurse (für die Übersicht)."""
    skip = set(cfg.get("skip_courses", []))
    return {c["folder"] for c in load_meta(root).get("courses", []) if c.get("ref") in skip}


def system_dark_mode() -> bool:
    """Ist im Betriebssystem der dunkle Modus für Apps eingestellt? (nur Windows/macOS)"""
    try:
        if IS_WINDOWS:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
        if IS_MACOS:
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                               capture_output=True, text=True, timeout=3)
            return r.stdout.strip() == "Dark"
    except Exception:  # noqa
        pass
    return False


def apply_theme(root, style) -> dict:
    """Modernes Aussehen: Windows/Linux bekommen das Windows-11-Theme „Sun Valley“ (hell/dunkel
    wie im System), macOS behält das native Aqua. Gibt Farben/Schriften für eigene Elemente zurück."""
    import tkinter.font as tkfont
    dark = system_dark_mode()
    modern = False
    if not IS_MACOS:
        try:
            import sv_ttk
            sv_ttk.set_theme("dark" if dark else "light", root)
            # sv_ttk färbt bei jedem <<ThemeChanged>> (das Tk auch bei jedem „style configure“ auslöst)
            # per tk_setPalette alle vorhandenen Widgets um und überschreibt so unsere Label-Farben.
            # Deshalb die Farben einmal jetzt setzen und die Bindung danach entfernen.
            root.tk.call("configure_colors")
            root.tk.eval("bind [winfo class .] <<ThemeChanged>> {}")
            modern = True
        except Exception as e:  # noqa
            vlog(f"Sun-Valley-Theme nicht verfügbar: {e}")
            dark = False
    if modern and not IS_WINDOWS:
        # Segoe UI gibt es unter Linux nicht → eine vorhandene moderne Schrift nehmen
        fams = set(tkfont.families(root))
        fam = next((f for f in ("Inter", "Cantarell", "Ubuntu", "Noto Sans", "DejaVu Sans") if f in fams), None)
        if fam:
            for name in ("SunValleyCaptionFont", "SunValleyBodyFont", "SunValleyBodyLargeFont"):
                tkfont.nametofont(name).configure(family=fam)
            for name in ("SunValleyBodyStrongFont", "SunValleySubtitleFont", "SunValleyTitleFont"):
                tkfont.nametofont(name).configure(family=fam, weight="bold")
    if IS_WINDOWS and dark:
        try:  # dunkle Titelleiste (Windows 10 20H1+/11)
            import ctypes
            root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
            val = ctypes.c_int(1)
            for attr in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), 4) == 0:
                    break
        except Exception:  # noqa
            pass
    if modern:
        body = tkfont.nametofont("SunValleyBodyFont")
        bold = tkfont.nametofont("SunValleyBodyStrongFont")
        title = tkfont.nametofont("SunValleySubtitleFont")
        rowheight = 32
    else:
        if IS_WINDOWS:
            root.option_add("*Font", ("Segoe UI", 10))
        body = tkfont.nametofont("TkDefaultFont")
        bold = body.copy()
        bold.configure(weight="bold")
        title = body.copy()
        title.configure(size=max(15, abs(body.cget("size")) + 4), weight="bold")
        rowheight = 26
    root.option_add("*Menu.Font", body)
    if dark:
        pal = dict(fg="#ffffff", muted="#a7adb5", faint="#7d848d", error="#ff8a80", ok="#6ccb5f",
                   accent="#60cdff", border="#3a3a3a", field="#1c1c1c", banner="#4a3708")
    else:
        pal = dict(fg="#1c1c1c", muted="#5b6470", faint="#8a8f98", error="#b42318", ok="#15803d",
                   accent="#005fb8", border="#d0d5dd", field="#ffffff" if modern else "#fbfbfb",
                   banner="#fde68a")
    return dict(pal, modern=modern, dark=dark, body=body, bold=bold, title=title, rowheight=rowheight)


def run_gui() -> bool:
    """Fenster statt Terminal: beim ersten Mal Einrichtung, danach Sync mit Fortschritt.
    Gibt False zurück, wenn kein Tk verfügbar ist (dann normaler Textmodus)."""
    global LOG_SINK
    try:
        import queue
        import threading
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
        root = tk.Tk()
    except Exception as e:  # noqa
        vlog(f"Kein Fenster möglich: {e}")
        return False

    if not TEST_MODE:
        try:
            win_self_install()
        except Exception as e:  # noqa
            vlog(f"Selbstinstallation fehlgeschlagen: {e}")
        try:
            install_launcher()  # Mac: „ILIAS-Sync“ in Programme, Linux: Anwendungsmenü
        except Exception as e:  # noqa
            vlog(f"Programmsymbol konnte nicht angelegt werden: {e}")
        remove_legacy_schedule()

    events: "queue.Queue[tuple]" = queue.Queue()
    LOG_SINK = lambda msg: events.put(("log", msg))  # noqa: E731

    root.title("ILIAS-Sync (Testmodus)" if TEST_MODE else "ILIAS-Sync")
    icon_png = asset_path("icon-256.png")
    if icon_png:
        try:
            root._icon = tk.PhotoImage(file=str(icon_png))  # type: ignore[attr-defined]
            root.iconphoto(True, root._icon)  # type: ignore[attr-defined]  # Fenster/Taskleiste/Dock
        except Exception as e:  # noqa
            vlog(f"Symbol: {e}")
    root.resizable(False, False)
    style = ttk.Style(root)
    ui = apply_theme(root, style)
    style.configure("Title.TLabel", font=ui["title"])
    style.configure("Muted.TLabel", foreground=ui["muted"])
    style.configure("Error.TLabel", foreground=ui["error"])
    style.configure("Ok.TLabel", foreground=ui["ok"])
    style.configure("Banner.TFrame", background=ui["banner"])
    style.configure("Field.TLabel", background=ui["field"], foreground=ui["fg"])
    style.configure("FieldMuted.TLabel", background=ui["field"], foreground=ui["muted"])
    style.configure("Field.TCheckbutton", background=ui["field"])
    style.configure("Banner.TLabel", background=ui["banner"], foreground=ui["fg"], font=ui["bold"])
    if not ui["modern"]:
        style.configure("Accent.TButton", padding=(14, 6))
    # „Jetzt synchronisieren“ ist der wichtigste Knopf (es gibt keinen automatischen Sync mehr):
    # grün und fett, damit er sich auch von den anderen (blauen) Hauptknöpfen abhebt.
    # Rahmen-Element aus dem eingebauten Theme „clam“, weil es – anders als Sun Valley und Aqua –
    # beliebige Farben annimmt; so sieht der Knopf auf allen Systemen gleich aus.
    sync_style = "Accent.TButton"
    try:
        if IS_MACOS:
            # Aqua zeichnet das fremde clam-Element nicht (Knopf unsichtbar, nur klickbar) → dort
            # der native blaue Standardknopf (siehe main_button)
            raise RuntimeError("macOS: nativer Knopf")
        if ui["dark"]:
            c_bg, c_hover, c_press, c_off, c_fg = "#2ea043", "#3fb950", "#238636", "#3d4a40", "#ffffff"
        else:
            c_bg, c_hover, c_press, c_off, c_fg = "#16a34a", "#15803d", "#166534", "#a7c4b0", "#ffffff"
        style.element_create("Sync.border", "from", "clam", "Button.border")
        style.layout("Sync.TButton", [("Sync.border", {"sticky": "nsew", "border": "1", "children": [
            ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]})])
        style.configure("Sync.TButton", background=c_bg, foreground=c_fg, bordercolor=c_bg,
                        lightcolor=c_bg, darkcolor=c_bg, font=ui["bold"], padding=(18, 7), anchor="center")
        state_colors = [("disabled", c_off), ("pressed", c_press), ("active", c_hover)]
        style.map("Sync.TButton", background=state_colors, bordercolor=state_colors,
                  lightcolor=state_colors, darkcolor=state_colors,
                  foreground=[("disabled", "#eef2ef" if not ui["dark"] else "#9aa59d")])
        sync_style = "Sync.TButton"
    except Exception as e:  # noqa – dann eben der normale blaue Hauptknopf
        vlog(f"Eigener Sync-Knopf nicht möglich: {e}")

    def main_button(parent, **kw):
        """Hauptknopf: grün (Windows/Linux), auf dem Mac der native blaue Standardknopf."""
        b = ttk.Button(parent, style=sync_style, cursor="hand2", **kw)
        if IS_MACOS:
            try:
                b.configure(default="active")
            except tk.TclError:
                pass
        return b

    body = ttk.Frame(root, padding=22)
    body.grid(sticky="nsew")
    root.columnconfigure(0, weight=1)
    root.rowconfigure(0, weight=1)
    state = {"busy": False}

    ctl: Dict[str, object] = {}  # Rückrufe der gerade sichtbaren Übersicht (Log, Fortschritt, Ende)
    state.update(syncing=False, restart=False, log=[], prog=None, result=None, result_pending=False)
    cancel_ev = threading.Event()

    def clear() -> None:
        ctl.clear()
        for w in body.winfo_children():
            w.destroy()

    # ---------- Einrichtung
    def show_setup(cfg: dict) -> None:
        clear()
        root.resizable(False, False)
        root.minsize(1, 1)
        root.geometry("")
        body.columnconfigure(0, weight=0)
        body.rowconfigure(2, weight=0)
        ttk.Label(body, text="ILIAS-Sync einrichten", style="Title.TLabel").grid(columnspan=3, sticky="w")
        ttk.Label(body, style="Muted.TLabel", wraplength=440, justify="left",
                  text="Melde dich mit deinen myILIAS-Zugangsdaten an. Das Passwort wird nur "
                       f"auf diesem Computer gespeichert ({PW_STORE.split(' ', 2)[-1]}).").grid(
            columnspan=3, sticky="w", pady=(4, 16))

        user = tk.StringVar(value=cfg.get("username", ""))
        pw = tk.StringVar()
        labels = list(AUTH_MODES.values())
        mode = tk.StringVar(value=AUTH_MODES.get(cfg.get("auth_mode", "student"), labels[0]))
        default_dir = CONFIG_DIR.parent / "ILIAS" if TEST_MODE else Path.home() / "ILIAS"
        target = tk.StringVar(value=cfg.get("target_dir", str(default_dir)))
        has_pw = bool(cfg.get("username") and keychain_get(cfg["username"]))

        def row(r: int, text: str, widget, hint: str = "") -> None:
            ttk.Label(body, text=text).grid(row=r, column=0, sticky="w", pady=5, padx=(0, 12))
            widget.grid(row=r, column=1, columnspan=2 if not hint else 1, sticky="ew", pady=5)

        e_user = ttk.Entry(body, textvariable=user, width=38)
        row(2, "Anmeldename", e_user)
        e_pw = ttk.Entry(body, textvariable=pw, show="•", width=38)
        row(3, "Passwort", e_pw)
        if has_pw:
            ttk.Label(body, text="leer lassen = gespeichertes Passwort behalten", style="Muted.TLabel").grid(
                row=4, column=1, columnspan=2, sticky="w")
        cb = ttk.Combobox(body, textvariable=mode, values=labels, state="readonly", width=36)
        row(5, "Anmeldungsart", cb)
        ttk.Label(body, text="Studierende: „Studenten AD“", style="Muted.TLabel").grid(
            row=6, column=1, columnspan=2, sticky="w")
        e_dir = ttk.Entry(body, textvariable=target, width=30)
        ttk.Label(body, text="Speicherort").grid(row=7, column=0, sticky="w", pady=5)
        e_dir.grid(row=7, column=1, sticky="ew", pady=5)

        def pick() -> None:
            d = filedialog.askdirectory(parent=root, initialdir=str(Path(target.get()).expanduser().parent),
                                        title="Wohin sollen die ILIAS-Dateien?")
            if d:
                target.set(str(Path(d)))
        ttk.Button(body, text="Ändern …", command=pick).grid(row=7, column=2, padx=(6, 0), pady=5)
        if TEST_MODE:
            ttk.Label(body, style="Muted.TLabel", wraplength=440, justify="left",
                      text=f"Testmodus: Einstellungen liegen in {CONFIG_DIR}. "
                           "Dein normales ILIAS-Sync bleibt unberührt. Nimm einen leeren Testordner.").grid(
                row=8, column=0, columnspan=3, sticky="w", pady=(12, 0))

        status = ttk.Label(body, text="", wraplength=440, justify="left")
        status.grid(row=9, column=0, columnspan=3, sticky="w", pady=(14, 0))
        btn = ttk.Button(body, text="Speichern und starten", style="Accent.TButton")
        btn.grid(row=10, column=0, columnspan=3, sticky="e", pady=(14, 0))
        if CONFIG_FILE.exists():  # aus der Übersicht geöffnet → ohne Änderung zurück
            ttk.Button(body, text="Zurück", command=lambda: (not state["busy"]) and show_sync(start=False)).grid(
                row=10, column=0, columnspan=2, sticky="w", pady=(14, 0))

        def submit(*_a) -> None:
            if state["busy"]:
                return
            u = user.get().strip()
            p = pw.get() or (keychain_get(u) if has_pw and u == cfg.get("username") else "")
            if not u or not p:
                status.configure(text="Bitte Anmeldename und Passwort eingeben.", style="Error.TLabel")
                return
            m = next(k for k, v in AUTH_MODES.items() if v == mode.get())
            t = str(Path(target.get().strip() or Path.home() / "ILIAS").expanduser().resolve())
            state["busy"] = True
            btn.state(["disabled"])
            status.configure(text="Anmeldung wird geprüft …", style="Muted.TLabel")

            def work() -> None:
                try:
                    il = Ilias(u, p, m)
                    il.login()
                    courses = course_entries(il.courses())
                    events.put(("setup_ok", (u, p, m, t, courses)))
                except LoginError as e:
                    events.put(("setup_err", str(e)))
                except Exception as e:  # noqa
                    events.put(("setup_err", f"Keine Verbindung zu myILIAS ({e}). Internet prüfen?"))
            threading.Thread(target=work, daemon=True).start()

        btn.configure(command=submit)
        root.bind("<Return>", submit)
        (e_pw if user.get() else e_user).focus_set()

        def on_ok(data) -> None:
            u, p, m, t, courses = data
            state["busy"] = False
            try:
                keychain_set(u, p)
            except Exception as e:  # noqa
                status.configure(text=f"Passwort konnte nicht gespeichert werden: {e}", style="Error.TLabel")
                btn.state(["!disabled"])
                return
            new = dict(cfg)
            new.update({"username": u, "auth_mode": m, "target_dir": t})
            new.setdefault("include", [])
            new.setdefault("exclude", [])
            if any(new.get(k) != cfg.get(k) for k in ("username", "auth_mode", "target_dir")):
                state["cfg_dirty"] = True  # ein laufender Sync startet nach „Speichern“ mit den neuen Daten neu
            save_config(new)
            Path(t).mkdir(parents=True, exist_ok=True)
            if courses:
                meta = load_meta(Path(t))
                meta["courses"] = merge_courses(meta.get("courses", []), courses)
                save_meta(Path(t), meta)
            note = f"✓ Angemeldet – {len(courses)} Kurse gefunden."
            show_courses(note)

        def on_err(msg) -> None:
            state["busy"] = False
            btn.state(["!disabled"])
            status.configure(text="✗ " + msg, style="Error.TLabel")

        handlers["setup_ok"] = on_ok
        handlers["setup_err"] = on_err

    # ---------- Kursauswahl
    def show_courses(note: str = "", back: bool = False) -> None:
        clear()
        root.unbind("<Return>")
        root.resizable(False, True)
        root.minsize(1, 1)
        root.geometry("")
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        target = Path(cfg["target_dir"]).expanduser()
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        ttk.Label(body, text="Welche Kurse synchronisieren?", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(body, style="Muted.TLabel", wraplength=580, justify="left",
                  text="Neue Kurse (z. B. im nächsten Semester) werden automatisch mit synchronisiert. "
                       "Abgewählte Kurse werden nicht mehr geladen – schon geladene Dateien bleiben liegen.").grid(
            row=1, column=0, sticky="w", pady=(4, 12))

        # scrollbare Liste mit Häkchen
        outer = ttk.Frame(body)
        outer.grid(row=2, column=0, sticky="nsew")
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)
        canvas = tk.Canvas(outer, highlightthickness=1, highlightbackground=ui["border"], borderwidth=0,
                           background=ui["field"], width=580, height=320)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        inner = tk.Frame(canvas, background=ui["field"])
        inner_win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.columnconfigure(0, weight=1)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(inner_win, width=e.width))

        def wheel(e) -> None:
            if e.num == 4 or e.delta > 0:
                canvas.yview_scroll(-1, "units")
            else:
                canvas.yview_scroll(1, "units")
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            canvas.bind_all(seq, wheel)

        vars_: Dict[int, "tk.BooleanVar"] = {}
        all_box: Dict[str, object] = {}        # „Alle auswählen“-Häkchen (wird unten angelegt)
        save_box: list = []
        sizes: Dict[int, Optional[int]] = {}   # laut ILIAS; None = unbekannt / wird ermittelt
        local: Dict[int, int] = {}             # schon auf der Platte
        size_lbl: Dict[int, "ttk.Label"] = {}
        failed: set = set()
        skip = set(cfg.get("skip_courses", []))
        state["scan_gen"] = state.get("scan_gen", 0) + 1
        gen = state["scan_gen"]

        def size_text(ref: int) -> str:
            if sizes.get(ref) is not None:
                return "ca. " + fmt_size(sizes[ref])
            return "?" if ref in failed else "wird ermittelt …"

        def fill(courses: List[dict]) -> None:
            for w in inner.winfo_children():
                w.destroy()
            vars_.clear()
            if not courses:
                ttk.Label(inner, text="Keine Kurse gefunden.", style="Field.TLabel").grid(
                    sticky="w", padx=10, pady=8)
                return
            for i, c in enumerate(courses):
                ref = c["ref"]
                sizes[ref] = c.get("size")
                local[ref] = folder_size(target / c["folder"]) if (target / c["folder"]).is_dir() else 0
                v = tk.BooleanVar(value=ref not in skip)
                vars_[ref] = v
                v.trace_add("write", count)
                ttk.Checkbutton(inner, text=c["title"], variable=v, style="Field.TCheckbutton").grid(
                    row=i, column=0, sticky="w",
                    padx=(10, 6), pady=3)
                size_lbl[ref] = ttk.Label(inner, text=size_text(ref), style="FieldMuted.TLabel")
                size_lbl[ref].grid(row=i, column=1, sticky="e", padx=(6, 12))
            count()
            missing = [c["ref"] for c in courses if c.get("size") is None]
            if missing:
                scan(missing)

        status = ttk.Label(body, text="", style="Muted.TLabel", wraplength=580, justify="left")
        status.grid(row=3, column=0, sticky="w", pady=(8, 0))

        def count(*_a) -> None:
            chosen = [r for r, v in vars_.items() if v.get()]
            known = sum(sizes[r] or 0 for r in chosen)
            unknown = sum(1 for r in chosen if sizes.get(r) is None)
            txt = f"{len(chosen)} von {len(vars_)} Kursen ausgewählt"
            if chosen:
                txt += (" · zusammen " + ("mindestens " if unknown else "ca. ") + fmt_size(known)
                        + (f" ({unknown} Kurs{'e' if unknown != 1 else ''} noch offen)" if unknown else ""))
            left = sum(local[r] for r, v in vars_.items() if not v.get())
            if left:
                txt += (f"\nDazu kommen {fmt_size(left)} schon geladene Dateien abgewählter Kurse – "
                        "die bleiben liegen, bis du sie selbst löschst.")
            status.configure(text=txt, style="Muted.TLabel")
            if all_box:
                cb, av = all_box["cb"], all_box["var"]
                full = bool(vars_) and len(chosen) == len(vars_)
                av.set(1 if full else 0)  # type: ignore[attr-defined]
                cb.state(["alternate"] if chosen and not full else ["!alternate"])  # type: ignore[attr-defined]
                if vars_ and not chosen:
                    status.configure(text=txt + "\nKein Kurs ausgewählt – es wird nichts synchronisiert.",
                                     style="Error.TLabel")
            if save_box:
                save_box[0].configure(text="Speichern" if vars_ and not chosen
                                      else "Speichern und synchronisieren")

        def scan(refs: List[int]) -> None:
            """Größen unbekannter Kurse im Hintergrund ermitteln (nur Listen, keine Downloads)."""
            def work() -> None:
                try:
                    il = make_client(cfg)
                except BaseException:  # noqa – z. B. kein Passwort gespeichert
                    for r in refs:
                        events.put(("course_size", (r, None)))
                    return
                for r in refs:
                    if state.get("scan_gen") != gen:
                        return  # Kursauswahl wurde verlassen
                    try:
                        events.put(("course_size", (r, scan_course(il, r))))
                    except Exception as e:  # noqa
                        vlog(f"Größe von Kurs {r} nicht ermittelt: {e}")
                        events.put(("course_size", (r, None)))
            threading.Thread(target=work, daemon=True).start()

        def on_size(data) -> None:
            ref, stats = data
            if stats:
                meta = load_meta(target)
                for c in meta.get("courses", []):
                    if c.get("ref") == ref:
                        c.update(stats)
                save_meta(target, meta)
            if state.get("scan_gen") != gen or ref not in size_lbl or not size_lbl[ref].winfo_exists():
                return
            if stats:
                sizes[ref] = stats["size"]
            else:
                failed.add(ref)
            size_lbl[ref].configure(text=size_text(ref))
            count()
        handlers["course_size"] = on_size

        foot = ttk.Frame(body)
        foot.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        # „Alle auswählen“ wie in Finder/Explorer-Listen: Häkchen = alle, Strich = einige, leer = keine;
        # Klick bei „einige“ oder „keine“ wählt alle aus, Klick bei „alle“ wählt alle ab.
        all_v = tk.IntVar(value=0)

        def toggle_all() -> None:
            on = bool(all_v.get())
            for v in vars_.values():
                v.set(on)
        cb_all = ttk.Checkbutton(foot, text="Alle auswählen", variable=all_v, command=toggle_all)
        cb_all.pack(side="left")
        all_box["cb"], all_box["var"] = cb_all, all_v

        def save() -> None:
            if vars_ and not any(v.get() for v in vars_.values()):
                if not messagebox.askokcancel(
                        "Keine Kurse ausgewählt",
                        "Ohne ausgewählten Kurs wird nichts mehr synchronisiert. Schon geladene Dateien bleiben "
                        "liegen.\n\nNeue Kurse (z. B. im nächsten Semester) werden trotzdem automatisch mit "
                        "synchronisiert.", icon="warning", parent=root):
                    return
            new = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            old_skip = sorted(new.get("skip_courses", []))
            # nur bekannte Kurse ändern; Abwahlen von Kursen, die gerade nicht gelistet sind, bleiben erhalten
            keep = [r for r in new.get("skip_courses", []) if r not in vars_]
            new["skip_courses"] = sorted(keep + [r for r, v in vars_.items() if not v.get()])
            save_config(new)
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                canvas.unbind_all(seq)
            state["scan_gen"] += 1  # laufende Größenermittlung abbrechen
            # läuft gerade ein Sync und hat sich nichts geändert, muss er nicht neu starten
            if vars_ and not any(v.get() for v in vars_.values()):
                if state["syncing"]:
                    cancel_ev.set()  # laufenden Sync beenden, kein Neustart
                show_sync("Keine Kurse ausgewählt – es wird nichts synchronisiert. Ändern über „Kurse …“.",
                          start=False, note_style="Error.TLabel")
                return
            show_sync(note, start=(not state["syncing"] or new["skip_courses"] != old_skip
                                        or state.pop("cfg_dirty", False)))
        b_save = ttk.Button(foot, text="Speichern und synchronisieren", style="Accent.TButton", command=save)
        b_save.pack(side="right")
        save_box.append(b_save)
        if back:
            def go_back() -> None:
                for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                    canvas.unbind_all(seq)
                state["scan_gen"] += 1
                show_sync(start=False)
            ttk.Button(foot, text="Zurück", command=go_back).pack(side="right", padx=(0, 8))

        cached = load_meta(target).get("courses", [])
        if cached:
            fill(cached)
        else:
            status.configure(text="Kurse werden von myILIAS geladen …")

            def work() -> None:
                try:
                    il = make_client(cfg)
                    events.put(("courses", course_entries(il.courses())))
                except BaseException as e:  # noqa – auch SystemExit aus make_client
                    events.put(("courses_err", str(e) or "Anmeldung fehlgeschlagen"))
            threading.Thread(target=work, daemon=True).start()

        def on_courses(courses) -> None:
            meta = load_meta(target)
            meta["courses"] = merge_courses(meta.get("courses", []), courses)
            save_meta(target, meta)
            fill(meta["courses"])
        handlers["courses"] = on_courses
        handlers["courses_err"] = lambda msg: status.configure(
            text=f"✗ Kurse konnten nicht geladen werden: {msg}", style="Error.TLabel")
        root.update_idletasks()
        root.geometry("")

    # ---------- Übersicht: Diese Woche / Neu / Protokoll (Sync nur per Knopf)
    def show_sync(note: str = "", start: bool = True, note_style: str = "Ok.TLabel") -> None:
        clear()
        root.unbind("<Return>")
        root.resizable(True, True)
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        target = Path(cfg["target_dir"]).expanduser()
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)

        head = ttk.Frame(body)
        head.grid(row=0, column=0, sticky="ew")
        head.columnconfigure(0, weight=1)
        title = ttk.Label(head, text="ILIAS-Sync", style="Title.TLabel")
        title.grid(row=0, column=0, sticky="w")
        sub = ttk.Label(head, text=note, style="Muted.TLabel", wraplength=820, justify="left")
        sub.grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))
        hb = ttk.Frame(head)
        hb.grid(row=0, column=1, sticky="e")
        b_sync = main_button(hb, text="Jetzt synchronisieren")
        b_sync.pack(side="left")
        ttk.Button(hb, text="Ordner öffnen", command=lambda: open_folder(target)).pack(side="left", padx=(8, 0))
        ttk.Button(hb, text="Kurse …", command=lambda: show_courses(back=True)).pack(side="left", padx=(8, 0))
        ttk.Button(hb, text="Einstellungen …", command=lambda: show_setup(cfg)).pack(side="left", padx=(8, 0))
        prog = ttk.Frame(body)
        prog.grid(row=1, column=0, sticky="ew", pady=(10, 6))
        prog.columnconfigure(0, weight=1)
        bar = ttk.Progressbar(prog, mode="indeterminate", maximum=100)
        bar.grid(row=0, column=0, sticky="ew")
        prog_lbl = ttk.Label(prog, text="", style="Muted.TLabel")
        prog_lbl.grid(row=1, column=0, sticky="w", pady=(4, 0))

        # Update-Hinweis (wird nur eingeblendet, wenn es eine neuere Version gibt)
        banner = ttk.Frame(head, style="Banner.TFrame", padding=(12, 8))
        b_text = ttk.Label(banner, text="", style="Banner.TLabel")
        b_text.pack(side="left")
        b_later = ttk.Button(banner, text="Später")
        b_go = main_button(banner, text="Jetzt aktualisieren")
        b_later.pack(side="right")
        b_go.pack(side="right", padx=(0, 8))

        def hide_banner() -> None:
            state["update_hidden"] = True
            banner.grid_remove()

        def show_banner(info) -> None:
            state["update"] = info
            if not info:
                return
            root.title(("ILIAS-Sync (Testmodus)" if TEST_MODE else "ILIAS-Sync") + " – Update verfügbar")
            if not state.get("update_hidden"):
                b_text.configure(text=f"⬆  Neue Version {info['version']} ist da (du hast {__version__}).")
                banner.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
            if not state.get("update_dialog_done"):
                state["update_dialog_done"] = True  # einmal pro Programmstart
                update_dialog(info)

        def update_dialog(info) -> None:
            """Kaum zu übersehen: Fenster, das man erst beantworten muss, bevor es weitergeht."""
            dlg = tk.Toplevel(root)
            dlg.withdraw()
            dlg.title("Update verfügbar")
            dlg.transient(root)
            dlg.resizable(False, False)
            fr = ttk.Frame(dlg, padding=24)
            fr.pack(fill="both", expand=True)
            ttk.Label(fr, text=f"Neue Version {info['version']} ist da", style="Title.TLabel").pack(anchor="w")
            ttk.Label(fr, wraplength=380, justify="left",
                      text=f"Du hast Version {__version__}. Bitte aktualisiere jetzt – es dauert nur einen Moment. "
                           "Deine Dateien, Einstellungen und dein Passwort bleiben erhalten, "
                           "danach startet ILIAS-Sync neu.").pack(anchor="w", pady=(8, 18))
            btns = ttk.Frame(fr)
            btns.pack(fill="x")

            def later(*_a) -> None:
                dlg.grab_release()
                dlg.destroy()

            def go(*_a) -> None:
                later()
                do_update()
            b_now = main_button(btns, text="Jetzt aktualisieren", command=go)
            b_now.pack(side="right")
            ttk.Button(btns, text="Später", command=later).pack(side="right", padx=(0, 8))
            dlg.protocol("WM_DELETE_WINDOW", later)
            dlg.bind("<Escape>", later)
            dlg.bind("<Return>", go)
            dlg.update_idletasks()
            x = root.winfo_rootx() + max(0, (root.winfo_width() - dlg.winfo_reqwidth()) // 2)
            y = root.winfo_rooty() + max(0, (root.winfo_height() - dlg.winfo_reqheight()) // 3)
            dlg.geometry(f"+{x}+{y}")
            dlg.deiconify()
            dlg.lift()
            b_now.focus_set()
            try:
                dlg.grab_set()  # Hauptfenster gesperrt, bis der Dialog beantwortet ist
            except tk.TclError:
                pass

        def do_update() -> None:
            info = state.get("update")
            if not info:
                return
            if state["syncing"] or state["busy"]:
                b_text.configure(text="Bitte kurz warten, bis der Sync fertig ist – dann nochmal klicken.")
                return
            state["busy"] = True
            b_go.state(["disabled"])
            b_later.state(["disabled"])
            b_text.configure(text=f"Version {info['version']} wird geladen und geprüft …")

            def work() -> None:
                try:
                    events.put(("update_done", (True, apply_update(info))))
                except Exception as e:  # noqa
                    events.put(("update_done", (False, str(e))))
            threading.Thread(target=work, daemon=True).start()

        def on_update_done(res) -> None:
            ok, val = res
            if ok:
                b_text.configure(text="✓ Aktualisiert – das Programm startet neu …")
                try:
                    restart_program(val)
                except Exception as e:  # noqa
                    b_text.configure(text=f"✓ Aktualisiert. Bitte das Programm neu öffnen. ({e})")
                    state["busy"] = False
                    return
                root.after(600, root.destroy)
                return
            state["busy"] = False
            b_later.state(["!disabled"])
            b_go.state(["!disabled"])
            b_go.configure(text="Anleitung öffnen", command=lambda: __import__("webbrowser").open(GUIDE_URL))
            b_text.configure(text=f"✗ Update fehlgeschlagen: {val}")

        b_later.configure(command=hide_banner)
        b_go.configure(command=do_update)
        handlers["update_info"] = show_banner
        handlers["update_done"] = on_update_done
        if "update" in state:
            show_banner(state["update"])
        elif FROZEN or planb_venv() or os.environ.get("ILIAS_SYNC_UPDATE_CHECK"):
            state["update"] = None

            def check() -> None:
                try:
                    events.put(("update_info", check_update()))
                except Exception as e:  # noqa – offline o. Ä.: einfach kein Hinweis
                    vlog(f"Update-Prüfung fehlgeschlagen: {e}")
            threading.Thread(target=check, daemon=True).start()

        nb = ttk.Notebook(body)
        nb.grid(row=2, column=0, sticky="nsew")
        style.configure("Treeview", rowheight=ui["rowheight"])
        bold = ui["bold"]

        def make_tree(parent):
            frame = ttk.Frame(parent, padding=(0, 8, 0, 0))
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(1, weight=1)
            tv = ttk.Treeview(frame, columns=("where", "when"), selectmode="browse")
            tv.heading("#0", text="Name", anchor="w")
            tv.heading("where", text="Ort", anchor="w")
            tv.heading("when", text="", anchor="w")
            tv.column("#0", width=380, stretch=True)
            tv.column("where", width=230, stretch=True)
            tv.column("when", width=120, stretch=False)
            sb = ttk.Scrollbar(frame, orient="vertical", command=tv.yview)
            tv.configure(yscrollcommand=sb.set)
            tv.grid(row=1, column=0, sticky="nsew")
            sb.grid(row=1, column=1, sticky="ns")
            tv.tag_configure("unseen", font=bold)
            tv.tag_configure("group", font=bold)
            tv.tag_configure("past", foreground=ui["faint"])
            tv.tag_configure("now", foreground=ui["error"])
            tv.tag_configure("next", foreground=ui["accent"])
            tv.tag_configure("hint", foreground=ui["muted"])
            return frame, tv

        week_tab, week_tv = make_tree(nb)
        new_tab, new_tv = make_tree(nb)
        log_tab = ttk.Frame(nb, padding=(0, 8, 0, 0))
        nb.add(week_tab, text="Diese Woche")
        nb.add(new_tab, text="Neu")
        nb.add(log_tab, text="Protokoll")
        filt = tk.StringVar(value="unseen")
        ranges = {"7 Tage": 7, "14 Tage": 14, "30 Tage": 30, "Alle": 0}
        rng = tk.StringVar(value="7 Tage")
        fr = ttk.Frame(new_tab)
        fr.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Radiobutton(fr, text="Noch nicht geöffnet", value="unseen", variable=filt,
                        command=lambda: refresh()).pack(side="left", padx=(0, 14))
        ttk.Radiobutton(fr, text="Zeitraum:", value="range", variable=filt,
                        command=lambda: refresh()).pack(side="left", padx=(0, 4))
        rng_box = ttk.Combobox(fr, textvariable=rng, values=list(ranges), state="readonly", width=8)
        rng_box.pack(side="left", padx=(0, 14))

        def on_range(*_a) -> None:
            filt.set("range")
            rng_box.selection_clear()
            refresh()
        rng_box.bind("<<ComboboxSelected>>", on_range)
        ttk.Radiobutton(fr, text="Letzte Änderung", value="last", variable=filt,
                        command=lambda: refresh()).pack(side="left", padx=(0, 14))
        ttk.Button(fr, text="Alle als gesehen markieren", command=lambda: mark_all()).pack(side="left", padx=(10, 0))

        # Woche: blättern mit ◀ ▶, „Heute“ springt zurück
        state.setdefault("week_off", 0)
        wnav = ttk.Frame(week_tab)
        wnav.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        wnav.columnconfigure(3, weight=1)

        def go_week(delta: Optional[int]) -> None:
            state["week_off"] = 0 if delta is None else state["week_off"] + delta
            refresh()
        ttk.Button(wnav, text="◀", width=3, command=lambda: go_week(-1)).grid(row=0, column=0)
        b_today = ttk.Button(wnav, text="Heute", command=lambda: go_week(None))
        b_today.grid(row=0, column=1, padx=4)
        ttk.Button(wnav, text="▶", width=3, command=lambda: go_week(1)).grid(row=0, column=2)
        week_info = ttk.Label(wnav, text="", style="Muted.TLabel")
        week_info.grid(row=0, column=3, sticky="w", padx=(12, 0))

        box = tk.Text(log_tab, height=12, wrap="none", relief="flat", borderwidth=1, highlightthickness=1,
                      highlightbackground=ui["border"], background=ui["field"], foreground=ui["fg"],
                      insertbackground=ui["fg"], padx=8, pady=6,
                      font=("Consolas", 10) if IS_WINDOWS else "TkFixedFont")
        box.pack(fill="both", expand=True)
        box.configure(state="disabled")

        foot = ttk.Frame(body)
        foot.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(foot, text=f"Doppelklick öffnet · Rechtsklick: im Ordner zeigen · Version {__version__}"
                                 + (" · TESTMODUS" if TEST_MODE else ""),
                  style="Muted.TLabel").pack(side="left")
        ttk.Button(foot, text="Schließen", command=root.destroy).pack(side="right")
        ttk.Button(foot, text="Im Ordner zeigen", command=lambda: act("reveal")).pack(side="right", padx=(0, 8))
        ttk.Button(foot, text="Öffnen", command=lambda: act("open")).pack(side="right", padx=(0, 8))

        items: Dict[str, dict] = {}   # Treeview-ID → {"kind", "path", "file"}
        seen = load_seen()
        shown = {"data": None}

        def file_row(tv, parent, f, where: str, when: str) -> None:
            iid = tv.insert(parent, "end", text=("● " if f["unseen"] else "") + f["name"],
                            values=(where, when), tags=("unseen",) if f["unseen"] else ())
            items[iid] = {"kind": "file", "path": f["path"], "file": f}

        def when_txt(ts: int) -> str:
            if not ts:
                return ""
            d = time.localtime(ts)
            if time.strftime("%Y%m%d", d) == time.strftime("%Y%m%d"):
                return "heute " + time.strftime("%H:%M", d)
            return time.strftime("%d.%m. %H:%M", d)

        def refresh() -> None:
            sel = {"week": week_tv.selection(), "new": new_tv.selection()}
            try:
                st = json.loads((target / STATE_NAME).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                st = {}
            data = overview_data(target, st, load_meta(target), seen, skip=skipped_folders(cfg, target),
                                 week_offset=state["week_off"])
            shown["data"] = data
            for tv in (week_tv, new_tv):
                for iid in tv.get_children():
                    tv.delete(iid)
            items.clear()

            # Diese Woche
            mo, so = data["week"]
            off = state["week_off"]
            nb.tab(week_tab, text="Diese Woche" if off == 0 else "Woche")
            b_today.state(["disabled"] if off == 0 else ["!disabled"])
            week_info.configure(text=f"Sitzungen vom {mo:%d.%m.} bis {so:%d.%m.%Y} – "
                                     "Dateien, die Dozierende der Sitzung zugeordnet haben")
            focus = None
            for d in data["days"]:
                did = week_tv.insert("", "end", text=d["label"], open=True, tags=("group",))
                items[did] = {"kind": "none"}
                for se in d["sessions"]:
                    t = f"{se['start']}–{se['end']}" if se.get("start") else "ganztägig"
                    lab = {"now": "läuft gerade", "next": "als Nächstes"}.get(se["status"], "")
                    sid = week_tv.insert(did, "end", text=f"{t}   {se['title']}", values=(se["course"], lab),
                                         open=se["status"] != "past", tags=(se["status"],))
                    items[sid] = {"kind": "folder", "path": target / se["dir"]}
                    if se["status"] in ("now", "next") and not focus:
                        focus = sid
                    for f in se["files"]:
                        file_row(week_tv, sid, f, "", "neu" if f["unseen"] else "")
                    if not se["files"]:
                        hid = week_tv.insert(sid, "end", text="(noch keine Dateien)", tags=("hint",))
                        items[hid] = {"kind": "none"}
            if not data["days"]:
                msg = (("Diese Woche" if state["week_off"] == 0 else "In dieser Woche")
                       + " sind in deinen Kursen keine Sitzungen eingetragen."
                       if data["has_sessions"] else
                       "Noch keine Sitzungstermine bekannt – sie erscheinen nach dem nächsten Sync.")
                hid = week_tv.insert("", "end", text=msg, tags=("hint",))
                items[hid] = {"kind": "none"}
                hid = week_tv.insert("", "end", text="Neue Dateien aus allen Kursen: Reiter „Neu“.", tags=("hint",))
                items[hid] = {"kind": "none"}
            if focus:
                week_tv.see(focus)

            # Neu
            days_n = ranges.get(rng.get(), 7)
            groups = filter_new(data, filt.get(), days=days_n)
            unseen_n = sum(1 for f in data["files"] if f["unseen"])
            nb.tab(new_tab, text=f"Neu ({unseen_n})" if unseen_n else "Neu")
            for course, fs in sorted(groups.items(), key=lambda kv: -kv[1][0]["added"]):
                cid = new_tv.insert("", "end", text=course, values=("", f"{len(fs)} Datei(en)"),
                                    open=True, tags=("group",))
                items[cid] = {"kind": "folder", "path": target / course}
                for f in fs:
                    file_row(new_tv, cid, f, f["sub"] or "–", when_txt(f["added"]))
            if not groups:
                txt = {"unseen": "Alles gesehen – keine ungeöffneten neuen Dateien.",
                       "range": (f"In den letzten {days_n} Tagen kam nichts Neues dazu." if days_n
                                 else "Noch keine Dateien heruntergeladen."),
                       "last": "Noch keine Änderung seit der Einrichtung."}[filt.get()]
                hid = new_tv.insert("", "end", text=txt, tags=("hint",))
                items[hid] = {"kind": "none"}
            for tv, key in ((week_tv, "week"), (new_tv, "new")):
                keep = [i for i in sel[key] if tv.exists(i)]
                if keep:
                    tv.selection_set(keep)
            if not state["syncing"]:
                ls = data["last_sync"]
                fresh = bool(ls) and time.time() - ls < 30 * 60
                # Es gibt keinen automatischen Sync: „aktuell“ nur kurz nach einem Sync behaupten
                title.configure(text=(f"{unseen_n} neue Datei{'en' if unseen_n != 1 else ''}" if unseen_n
                                      else "Alles aktuell ✓" if fresh
                                      else "Noch nicht synchronisiert" if not ls
                                      else "Neue Dateien holen?"))
                if not sub.cget("text").startswith("✗"):
                    hint = "" if fresh else "Zum Aktualisieren auf „Jetzt synchronisieren“ klicken · "
                    last = f"Letzter Sync {when_txt(ls)} · " if ls else ""
                    sub.configure(text=f"{hint}{last}Ordner: {target} · "
                                       f"{fmt_size(folder_size(target))} belegt", style="Muted.TLabel")

        def mark(f: dict) -> None:
            if f["unseen"]:
                seen[f["key"]] = f["sig"]
                save_seen(seen)

        def mark_all() -> None:
            for f in (shown["data"] or {}).get("files", []):
                if f["unseen"]:
                    seen[f["key"]] = f["sig"]
            save_seen(seen)
            refresh()

        def current():
            tv = week_tv if nb.index(nb.select()) == 0 else new_tv
            sel = tv.selection()
            return items.get(sel[0]) if sel else None

        def act(how: str, it: Optional[dict] = None) -> None:
            it = it or current()
            if not it or it["kind"] == "none":
                return
            p = it["path"]
            try:
                if it["kind"] == "file":
                    if not p.exists():
                        sub.configure(text=f"✗ Datei nicht gefunden: {p.name} (wurde sie verschoben?)",
                                      style="Error.TLabel")
                        return
                    (open_path if how == "open" else reveal_path)(p)
                    mark(it["file"])
                    refresh()
                else:
                    open_folder(p)
            except Exception as e:  # noqa
                sub.configure(text=f"✗ Konnte nicht geöffnet werden: {e}", style="Error.TLabel")

        menu = tk.Menu(root, tearoff=0)
        menu.add_command(label="Öffnen", command=lambda: act("open"))
        menu.add_command(label="Im Ordner zeigen", command=lambda: act("reveal"))

        for tv in (week_tv, new_tv):
            tv.bind("<Double-1>", lambda e, tv=tv: act("open", items.get(tv.identify_row(e.y))))
            tv.bind("<Return>", lambda e: act("open"))

            def popup(e, tv=tv):
                row = tv.identify_row(e.y)
                if row:
                    tv.selection_set(row)
                    menu.tk_popup(e.x_root, e.y_root)
            tv.bind("<Button-3>", popup)
            tv.bind("<Button-2>" if IS_MACOS else "<Control-Button-1>", popup)

        def on_log(msg: str) -> None:
            box.configure(state="normal")
            box.insert("end", msg + "\n")
            box.see("end")
            box.configure(state="disabled")

        def show_progress(p: Optional[dict]) -> None:
            if not p:
                return
            title.configure(text="Schnell-Sync …" if p.get("quick") or state.get("quick") else "Synchronisiere …")
            if p.get("kind") in ("login", "restart"):
                if str(bar.cget("mode")) != "indeterminate":
                    bar.configure(mode="indeterminate")
                bar.start(12)
                prog_lbl.configure(text="Anmeldung bei myILIAS …" if p["kind"] == "login"
                                   else "Schnell-Sync startet gleich …" if p.get("quick")
                                   else "Auswahl geändert – der Sync startet gleich neu …")
                return
            if str(bar.cget("mode")) != "determinate":
                bar.stop()
                bar.configure(mode="determinate")
            n, idx, total = p.get("n") or 1, p.get("idx") or 1, p.get("total") or 0
            if total:
                pct = min(99.0, 100.0 * p.get("done", 0) / total)
            else:
                pct = 100.0 * (idx - 1) / n
            bar.configure(value=pct)
            txt = f"Kurs {idx} von {n}" + (f": {p['title']}" if p.get("title") else "")
            if total:
                txt = f"{pct:.0f} % · " + txt
            if p.get("kind") == "dl" and p.get("name"):
                txt += f"\nLädt {p['name']}" + (f" ({fmt_size(p.get('got', 0))} von {fmt_size(p['size'])})"
                                                if p.get("size") else "")
            elif p.get("name"):
                txt += f"\nPrüft {p['name']}"
            prog_lbl.configure(text=txt)

        def on_started() -> None:
            b_sync.state(["disabled"])
            prog.grid()
            show_progress(state["prog"])

        def on_done(res) -> None:
            bar.stop()
            prog.grid_remove()
            b_sync.state(["!disabled"])
            if res is None:  # abgebrochen
                sub.configure(text="Sync abgebrochen.", style="Muted.TLabel")
            elif isinstance(res, str):
                title.configure(text="Das hat nicht geklappt")
                sub.configure(text="✗ " + res + "  Über „Einstellungen …“ kannst du die Zugangsdaten prüfen.",
                              style="Error.TLabel")
                nb.select(log_tab)
            else:
                n, u, e = res
                sub.configure(text=f"{'Schnell-Sync' if state.get('quick') else 'Sync'} fertig: {n} neu, {u} aktualisiert"
                                   + (f", {e} Fehler (siehe Protokoll)" if e else "") + ".",
                              style="Error.TLabel" if e else "Ok.TLabel")
            refresh()

        ctl.update(log=on_log, progress=show_progress, started=on_started, done=on_done)
        b_sync.configure(command=begin_sync)

        # Versteckt: Rechtsklick auf „Jetzt synchronisieren“ → Schnell-Sync (bricht einen laufenden Sync ab)
        qmenu = tk.Menu(root, tearoff=0)
        def start_kind(quick: bool) -> None:
            if state["syncing"] and bool(state.get("quick")) == quick:
                return  # läuft schon genau so – nicht unnötig von vorn anfangen
            begin_sync(quick=quick)
        qmenu.add_command(label="Schnell-Sync (nur Sitzungen der letzten 2 Wochen und der nächsten Woche)",
                          command=lambda: start_kind(True))
        qmenu.add_command(label="Vollständiger Sync", command=lambda: start_kind(False))

        def quick_popup(e) -> str:
            qmenu.tk_popup(e.x_root, e.y_root)
            return "break"
        b_sync.bind("<Button-3>", quick_popup)
        b_sync.bind("<Button-2>" if IS_MACOS else "<Control-Button-1>", quick_popup)
        if IS_MACOS:
            b_sync.bind("<Control-Button-1>", quick_popup)
        for line in state["log"]:
            on_log(line)
        refresh()
        if note:
            sub.configure(text=note, style=note_style)
        root.minsize(760, 480)
        if state["syncing"]:
            on_started()
            if start:  # z. B. Kursauswahl geändert → laufenden Sync mit neuen Einstellungen neu starten
                begin_sync()
        else:
            prog.grid_remove()
            if state["result_pending"]:  # Sync ist fertig geworden, während ein anderer Bildschirm offen war
                state["result_pending"] = False
                on_done(state["result"])
            elif start:
                begin_sync()

    # ---------- Sync-Steuerung (unabhängig davon, welcher Bildschirm gerade offen ist)
    def begin_sync(quick: bool = False) -> None:
        if state["syncing"]:
            # läuft schon (z. B. Kursauswahl geändert) → abbrechen und danach mit den neuen Einstellungen neu starten
            state["restart"] = True
            state["restart_quick"] = quick
            cancel_ev.set()
            state["prog"] = {"kind": "restart", "quick": quick}
            if ctl.get("progress"):
                ctl["progress"](state["prog"])  # type: ignore[operator]
            return
        try:
            cfg_now = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        cancel_ev.clear()
        state.pop("cfg_dirty", None)
        state.update(syncing=True, quick=quick, log=[], prog={"kind": "login", "quick": quick},
                     result=None, result_pending=False)
        if ctl.get("started"):
            ctl["started"]()  # type: ignore[operator]

        def work() -> None:
            try:
                res = run_sync(cfg_now, cancel=cancel_ev, progress=lambda p: events.put(("progress", p)),
                               quick=quick)
            except SyncCancelled:
                res = None
                log("Sync abgebrochen.")
            except LoginError as e:
                res = f"Anmeldung fehlgeschlagen: {e}"
            except SystemExit:
                res = "Synchronisieren fehlgeschlagen (Details im Protokoll)."
            except Exception as e:  # noqa
                res = f"Fehler: {e}"
            events.put(("sync_done", res))
        threading.Thread(target=work, daemon=True).start()

    def h_log(msg: str) -> None:
        state["log"].append(msg)
        del state["log"][:-2000]
        if ctl.get("log"):
            ctl["log"](msg)  # type: ignore[operator]

    def h_progress(p: dict) -> None:
        cur = dict(state["prog"] or {})
        if p.get("kind") in ("course", "file"):
            cur.pop("got", None)
            cur.pop("size", None)
        if p.get("kind") == "course":
            cur.pop("name", None)
        cur.update(p)
        state["prog"] = cur
        if ctl.get("progress"):
            ctl["progress"](cur)  # type: ignore[operator]

    def h_done(res) -> None:
        state.update(syncing=False, prog=None)
        if state["restart"]:
            state["restart"] = False
            begin_sync(quick=state.pop("restart_quick", False))
            return
        if ctl.get("done"):
            ctl["done"](res)  # type: ignore[operator]
        else:
            state.update(result=res, result_pending=True)

    handlers: Dict[str, object] = {"log": h_log, "progress": h_progress, "sync_done": h_done}

    def pump() -> None:
        try:
            while True:
                kind, data = events.get_nowait()
                h = handlers.get(kind)
                if h:
                    try:
                        h(data)  # type: ignore[operator]
                    except Exception as e:  # noqa – z. B. Widget eines verlassenen Bildschirms
                        vlog(f"Fenster-Ereignis {kind}: {e}")
        except queue.Empty:
            pass
        root.after(80, pump)

    if CONFIG_FILE.exists():
        show_sync(start=False)  # synchronisiert wird erst auf Knopfdruck
    else:
        show_setup({})
    pump()
    root.update_idletasks()
    root.geometry(f"+{(root.winfo_screenwidth() - root.winfo_reqwidth()) // 2}"
                  f"+{max(0, (root.winfo_screenheight() - root.winfo_reqheight()) // 3)}")
    root.lift()
    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    root.mainloop()
    LOG_SINK = None
    return True


def setup_console(log_file: Optional[str]) -> None:
    if log_file:  # Aufrufe ohne Konsole (z. B. alte Automatik) schreiben direkt in eine Logdatei
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        f = open(log_file, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = f
        return
    for stream in (sys.stdout, sys.stderr):  # Windows-Konsolen sind oft nicht UTF-8 (✓, ▸, Umlaute)
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def selftest() -> None:
    """Für die Build-Pipeline: prüft, ob alle Abhängigkeiten im Binary stecken."""
    print(f"{APP} {__version__} auf {platform.system()} {platform.machine()}, Python {platform.python_version()}")
    print(f"requests {requests.__version__}, Konfiguration: {CONFIG_FILE}")
    d = date(2026, 10, 21)
    assert stable_title("Heute: X", d) == "2026-10-21 X"
    assert stable_title("Gestern, 08:30 - 10:00: X", d) == "2026-10-20 X"
    assert stable_title("21. Okt 2026, 08:30 - 10:00: X", d) == "2026-10-21 X"
    assert stable_title("Woche 3: X", d) == "Woche 3: X"
    s = parse_session("Morgen, 8:00 - 09:30: X", d)
    assert s and s["start"] == "08:00" and s["end"] == "09:30", s
    assert version_tuple("v1.10.0") > version_tuple("1.9.2"), "Versionsvergleich"
    if FROZEN:
        assert update_asset(), "kein Update-Programm für dieses System"
        print(f"Update-Datei: {update_asset()} → ersetzt {update_target()}")
    sig = file_signature("pdf | 1,2 MB | Version: 2 | Heute, 13:47", date(2026, 12, 15))
    assert sig == file_signature("pdf | 1,2 MB | Version: 2 | Gestern, 13:47", date(2026, 12, 16)) \
        == file_signature("pdf | 1,2 MB | Version: 2 | 15. Dez 2026, 13:47", date(2026, 12, 20)), sig
    if not IS_MACOS:
        import keyring
        backend = keyring.get_keyring()
        print(f"keyring-Backend: {type(backend).__module__}.{type(backend).__name__}")
        if IS_WINDOWS and not type(backend).__module__.startswith("keyring.backends.Windows"):
            sys.exit("Windows-Anmeldeinformationsverwaltung nicht verfügbar")
    try:  # Tcl/Tk muss im Programm stecken (Einrichtungs- und Übersichtsfenster)
        import tkinter
        tkinter.Tcl().eval("info patchlevel")
        print(f"Tk {tkinter.TkVersion} vorhanden")
    except Exception as e:  # noqa
        if not IS_LINUX:  # Linux: ohne Tk läuft alles im Textmodus weiter
            sys.exit(f"Tk fehlt: {e}")
        print(f"Tk fehlt ({e}) – nur Textmodus")
    for name in ("icon-256.png", "icon.icns"):  # Programmsymbol (Fenster, Mac-App)
        if FROZEN and not asset_path(name):
            sys.exit(f"Symbol {name} fehlt im Programm")
    print("Programmsymbol vorhanden" if asset_path("icon-256.png") else "Programmsymbol fehlt")
    if not IS_MACOS:  # modernes Theme muss samt Tcl-Dateien mitgepackt sein
        try:
            import sv_ttk
            theme = Path(sv_ttk.__file__).with_name("sv.tcl")
            assert theme.exists(), f"{theme} fehlt"
            print("Sun-Valley-Theme vorhanden")
        except Exception as e:  # noqa
            if IS_WINDOWS:
                sys.exit(f"Sun-Valley-Theme fehlt: {e}")
            print(f"Sun-Valley-Theme fehlt ({e}) – klassisches Aussehen")


def main() -> None:
    global VERBOSE, DEBUG
    cleanup_old_update()
    for stream in (sys.stdout, sys.stderr):  # schon vor argparse (--help) robust gegen Nicht-UTF-8-Konsolen
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog=APP, description="One-Way-Sync deiner myILIAS-Kursdateien (KH Freiburg).")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-v", "--verbose", action="store_true", help="ausführliche Ausgabe")
    p.add_argument("--debug", action="store_true", help=f"abgerufene HTML-Seiten nach {DEBUG_DIR} speichern")
    p.add_argument("--log-file", help=argparse.SUPPRESS)
    p.add_argument("--selftest", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--gui", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-gui", action="store_true", help="ohne Fenster, nur im Terminal")
    p.add_argument("--install-app", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_default)
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("setup", help="Zugangsdaten und Zielordner einrichten").set_defaults(func=cmd_setup)
    sub.add_parser("update", help="nach einer neuen Version suchen und installieren").set_defaults(func=cmd_update)
    pc = sub.add_parser("courses", help="Kurse anzeigen und an-/abwählen")
    pc.add_argument("--aus", type=int, nargs="+", metavar="ID", help="Kurs(e) nicht mehr synchronisieren")
    pc.add_argument("--an", type=int, nargs="+", metavar="ID", help="Kurs(e) wieder synchronisieren")
    pc.set_defaults(func=cmd_courses)
    sub.add_parser("termine", help="Sitzungstermine je Kurs prüfen (lädt nichts herunter)").set_defaults(
        func=cmd_termine)
    s = sub.add_parser("sync", help="Dateien synchronisieren")
    s.add_argument("-n", "--dry-run", action="store_true", help="nur anzeigen, nichts herunterladen")
    s.add_argument("-q", "--quick", action="store_true",
                   help="Schnell-Sync: nur Kursstartseiten und Sitzungen der letzten 2 Wochen/nächsten Woche")
    s.add_argument("--notify", action="store_true", help=argparse.SUPPRESS)  # nur alte Automatik (bis 1.6)
    s.set_defaults(func=cmd_sync)
    sc = sub.add_parser("schedule", help="alten automatischen Sync (bis 1.6) entfernen")
    sc.add_argument("--hours", type=float, help=argparse.SUPPRESS)  # ohne Wirkung, nur Kompatibilität
    sc.add_argument("--remove", action="store_true", help=argparse.SUPPRESS)
    sc.set_defaults(func=cmd_schedule)
    args = p.parse_args()
    VERBOSE, DEBUG = args.verbose, args.debug
    setup_console(args.log_file)
    if args.selftest:
        return selftest()
    if args.install_app:  # vom Installationsskript: Programmsymbol anlegen
        where = install_launcher()
        if where:
            print(f"Programmsymbol: {where}")
        return
    # Ohne Befehl gestartet (Doppelklick, Startmenü, „ilias-sync“ im Terminal): Fenster statt Text.
    # Ohne Bildschirm (z. B. per SSH) oder ohne Tk geht es automatisch im Textmodus weiter.
    if args.cmd is None and not args.no_gui:
        if IS_WINDOWS and FROZEN and not os.environ.get(GUI_CHILD_ENV) and win_owns_console():
            # Konsolenfenster loswerden: sich selbst ohne Konsole neu starten und beenden
            subprocess.Popen([sys.executable] + sys.argv[1:], env=dict(os.environ, **{GUI_CHILD_ENV: "1"}),
                             creationflags=_no_window(), close_fds=True)
            return
        if run_gui():
            return
    # Unter Windows schließt sich das Fenster nach einem Doppelklick sofort – Ausgabe stehen lassen.
    pause = IS_WINDOWS and args.cmd is None and not args.log_file and not os.environ.get(GUI_CHILD_ENV)
    try:
        args.func(args)
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        sys.exit(130)
    finally:
        if pause:
            try:
                input("\nEnter drücken zum Schließen …")
            except (EOFError, KeyboardInterrupt):
                pass


if __name__ == "__main__":
    main()
