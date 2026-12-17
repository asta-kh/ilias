# ilias-sync fuer Windows ueber Python installieren (ohne die .exe):
#   irm https://raw.githubusercontent.com/haucky/ilias-sync/main/install-python.ps1 | iex
#
# Fuer Rechner, auf denen Smart App Control die unsignierte ilias-sync-windows-x64.exe blockiert.
# Statt der .exe laeuft das Programm hier mit dem (von der Python Software Foundation signierten)
# Python aus einer eigenen Umgebung unter %LOCALAPPDATA%\Programs\ilias-sync\venv.
#
# - Fehlt Python, wird es per winget fuer diesen Benutzer installiert (keine Admin-Rechte noetig).
# - Pakete mit kompiliertem Code werden vermieden (charset-normalizer wird als reines Python gebaut),
#   weil Smart App Control auch unsignierte DLLs/.pyd-Dateien blockiert.
# - Verknuepfungen zeigen auf pythonw.exe -m ilias_sync, nicht auf die von pip erzeugte
#   (unsignierte) ilias-sync.exe.
# - Laeuft auch im "Constrained Language Mode", in den Smart App Control PowerShell versetzt:
#   nur Cmdlets und externe Programme, keine .NET- oder COM-Aufrufe.
# - Python aus dem Microsoft Store wird uebersprungen (leitet Schreibzugriffe auf AppData teils um).
# - Nach der Installation wird geprueft, ob doch kompilierte Dateien (.pyd/.dll) in der Umgebung liegen.
# - Updates: ab 1.7.0 per blauer Leiste im Fenster (ilias_sync.apply_update_pip macht dasselbe per pip);
#   nochmal ausfuehren = ebenfalls auf die neueste Version aktualisieren.
# - Die Paketliste unten muss zu PLANB_DEPS in ilias_sync.py passen.
# - Einstellungen nur innerhalb der Funktion: das Skript laeuft per "iex" in der Sitzung des Nutzers.

function Install-IliasSyncPython {
    $ErrorActionPreference = 'Continue'   # Exitcodes werden einzeln geprueft
    $ProgressPreference = 'SilentlyContinue'
    $repo  = 'haucky/ilias-sync'
    $guide = 'https://haucky.github.io/ilias-sync/#sac'
    $dir   = Join-Path $env:LOCALAPPDATA 'Programs\ilias-sync'
    $venv  = Join-Path $dir 'venv'
    $vpy   = Join-Path $venv 'Scripts\python.exe'
    $vpyw  = Join-Path $venv 'Scripts\pythonw.exe'
    $pipArgs = @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-warn-script-location', '--quiet')

    function Fail($msg) {
        Write-Host ''
        Write-Host $msg -ForegroundColor Red
        Write-Host "Hilfe: $guide"
    }

    # Gibt den echten Pfad von python.exe zurueck, wenn Python >= 3.10 mit tkinter und venv vorhanden ist
    # und es nicht das Python aus dem Microsoft Store ist.
    function Test-Python($cmd, $pre) {
        $out = $null
        try {
            $out = & $cmd @pre -c "import sys, tkinter, venv; print(sys.executable if sys.version_info >= (3, 10) else '')" 2>$null
        } catch { return $null }
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        $p = ([string]($out | Select-Object -Last 1)).Trim()
        if ($p -like '*\WindowsApps\*') { return $null }   # Store-Python
        if ($p -and (Test-Path $p)) { return $p }
        return $null
    }

    # Python312 vor Python39: nach der Versionsnummer sortieren, nicht nach dem Text
    function Get-PyMinor($f) {
        if ($f.Directory.Name -match '^Python3(\d+)') { return [int]$Matches[1] }
        return 0
    }

    function Find-Python {
        if (Get-Command py -ErrorAction SilentlyContinue) {
            $p = Test-Python 'py' @('-3')
            if ($p) { return $p }
        }
        $found = @()
        $found += Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe') -ErrorAction SilentlyContinue
        if ($env:ProgramFiles) {
            $found += Get-ChildItem -Path (Join-Path $env:ProgramFiles 'Python3*\python.exe') -ErrorAction SilentlyContinue
        }
        foreach ($f in ($found | Sort-Object -Property { Get-PyMinor $_ } -Descending)) {
            $p = Test-Python $f.FullName @()
            if ($p) { return $p }
        }
        # "python" kann auch der Platzhalter sein, der nur den Microsoft Store oeffnet – Test-Python faellt dann durch.
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd) {
            $p = Test-Python $cmd.Source @()
            if ($p) { return $p }
        }
        return $null
    }

    # Aeltere Windows-10-PowerShell spricht sonst evtl. kein TLS 1.2 (geht nur ausserhalb des Constrained Language Mode).
    if ($ExecutionContext.SessionState.LanguageMode -eq 'FullLanguage') {
        try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072 } catch { }
    }

    Write-Host 'ILIAS-Sync wird mit Python installiert ...'

    # 1) Python finden oder installieren
    $base = Find-Python
    if (-not $base) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            Fail ("Python wurde nicht gefunden und kann nicht automatisch installiert werden (winget fehlt).`n" +
                  "Bitte Python von https://www.python.org/downloads/ installieren und diesen Befehl danach nochmal ausfuehren.")
            return
        }
        Write-Host 'Python wird installiert (einmalig, dauert 1-2 Minuten) ...'
        & winget install --id Python.Python.3.12 --exact --scope user --silent --accept-package-agreements --accept-source-agreements
        $base = Find-Python
        if (-not $base) {
            Fail ("Python konnte nicht installiert werden.`n" +
                  "Bitte Python von https://www.python.org/downloads/ installieren und diesen Befehl danach nochmal ausfuehren.")
            return
        }
    }
    Write-Host "Python: $base"

    # 2) Eigene Programmumgebung (venv) anlegen bzw. reparieren
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    if (Test-Path $vpy) {
        & $vpy -c "import tkinter" 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Host 'Vorhandene Programmumgebung ist kaputt (z. B. Python deinstalliert) - wird neu angelegt ...'
            Remove-Item -Recurse -Force $venv -ErrorAction SilentlyContinue
        }
    }
    if (-not (Test-Path $vpy)) {
        Write-Host 'Programmumgebung wird angelegt ...'
        & $base -m venv $venv
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $vpy)) {
            Fail 'Die Programmumgebung konnte nicht angelegt werden.'
            return
        }
    }

    # 3) Neueste Version ermitteln
    $ref = 'main'
    try {
        $rel = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/$repo/releases/latest"
        if ($rel.tag_name) { $ref = $rel.tag_name }
    } catch { }

    # 4) Abhaengigkeiten (nur reines Python) und ILIAS-Sync selbst installieren
    Write-Host "ILIAS-Sync ($ref) wird geladen ..."
    & $vpy @pipArgs --upgrade --no-binary charset-normalizer requests beautifulsoup4 keyring sv-ttk
    if ($LASTEXITCODE -ne 0) {
        Fail 'Die benoetigten Pakete konnten nicht installiert werden. Internetverbindung pruefen und nochmal versuchen.'
        return
    }
    & $vpy @pipArgs --force-reinstall --no-deps "https://github.com/$repo/archive/$ref.zip"
    if ($LASTEXITCODE -ne 0) {
        Fail 'ILIAS-Sync konnte nicht installiert werden. Internetverbindung pruefen und nochmal versuchen.'
        return
    }
    & $vpy -m ilias_sync --version
    if ($LASTEXITCODE -ne 0) {
        Fail 'ILIAS-Sync wurde installiert, startet aber nicht.'
        return
    }

    # Smart App Control blockiert unsignierte .pyd/.dll. Bisher braucht ILIAS-Sync keine; bringt eine
    # neue Version einer Abhaengigkeit doch welche mit, soll das hier auffallen statt still zu scheitern.
    $site = Join-Path $venv 'Lib\site-packages'
    $bin = @(Get-ChildItem -Path $site -Recurse -Include '*.pyd', '*.dll' -ErrorAction SilentlyContinue)
    if ($bin.Count -gt 0) {
        Write-Host ''
        Write-Host ('Achtung: kompilierte Dateien in der Programmumgebung gefunden (' + (($bin | Select-Object -ExpandProperty Name) -join ', ') + ').') -ForegroundColor Yellow
        Write-Host 'Unter Smart App Control werden sie evtl. blockiert. Falls ILIAS-Sync nicht startet, bitte ein Issue schreiben:' -ForegroundColor Yellow
        Write-Host "https://github.com/$repo/issues/new" -ForegroundColor Yellow
    }

    # 5) Programmsymbol und Verknuepfungen (Startmenue + Desktop) - per Python, weil COM hier gesperrt sein kann
    $ico = Join-Path $dir 'icon.ico'
    try {
        Invoke-WebRequest -UseBasicParsing -Uri "https://raw.githubusercontent.com/$repo/$ref/assets/icon.ico" -OutFile $ico -ErrorAction Stop
    } catch { }
    $helper = Join-Path $dir 'make_shortcuts.py'
    Set-Content -Path $helper -Encoding ASCII -Value @'
# Legt ILIAS-Sync.lnk im Startmenue und auf dem Desktop an - ueber die Windows-Shell (IShellLinkW),
# aufgerufen per ctypes. So stimmen auch Pfade mit Umlauten, und PowerShell-COM wird nicht gebraucht.
import ctypes
import os
import winreg
from ctypes import HRESULT, POINTER, WINFUNCTYPE, byref, c_void_p, wintypes

pyw, work, ico = os.environ["ILS_PYW"], os.environ["ILS_DIR"], os.environ.get("ILS_ICO", "")
ole32 = ctypes.OleDLL("ole32")


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


def guid(s):
    g = GUID()
    ole32.CLSIDFromString(ctypes.c_wchar_p(s), byref(g))
    return g


def call(obj, index, argtypes, *args):
    """Methode Nr. index aus der vtable eines COM-Objekts aufrufen (wirft OSError bei Fehler-HRESULT)."""
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
    return WINFUNCTYPE(HRESULT, c_void_p, *argtypes)(vtbl[index])(obj, *args)


CLSID_ShellLink = guid("{00021401-0000-0000-C000-000000000046}")
IID_IShellLinkW = guid("{000214F9-0000-0000-C000-000000000046}")
IID_IPersistFile = guid("{0000010B-0000-0000-C000-000000000046}")
W = wintypes.LPCWSTR


def make_link(lnk):
    link = c_void_p()
    ole32.CoCreateInstance(byref(CLSID_ShellLink), None, 1, byref(IID_IShellLinkW), byref(link))
    call(link, 20, [W], pyw)                         # SetPath
    call(link, 11, [W], "-m ilias_sync")             # SetArguments
    call(link, 9, [W], work)                         # SetWorkingDirectory
    call(link, 7, [W], "myILIAS-Kursdateien synchronisieren")  # SetDescription
    if ico and os.path.exists(ico):
        call(link, 17, [W, ctypes.c_int], ico, 0)    # SetIconLocation
    pf = c_void_p()
    call(link, 0, [POINTER(GUID), POINTER(c_void_p)], byref(IID_IPersistFile), byref(pf))  # QueryInterface
    call(pf, 6, [W, wintypes.BOOL], lnk, True)       # IPersistFile::Save


def folder(name, fallback):
    key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return os.path.expandvars(winreg.QueryValueEx(k, name)[0])
    except OSError:
        return fallback


ole32.CoInitialize(None)
ok = False
for d in (folder("Programs", os.path.join(os.environ["APPDATA"], r"Microsoft\Windows\Start Menu\Programs")),
          folder("Desktop", os.path.join(os.environ["USERPROFILE"], "Desktop"))):
    if not os.path.isdir(d):
        continue
    lnk = os.path.join(d, "ILIAS-Sync.lnk")
    try:
        make_link(lnk)
        ok = True
        print("Verknuepfung: " + lnk)
    except Exception as e:  # noqa
        print("Verknuepfung nicht angelegt (" + lnk + "): " + str(e))
if not ok:
    print("Starten ohne Verknuepfung: " + pyw + " -m ilias_sync")
'@
    $env:ILS_PYW = $vpyw
    $env:ILS_DIR = $dir
    $env:ILS_ICO = $ico
    & $vpy $helper
    Remove-Item Env:ILS_PYW, Env:ILS_DIR, Env:ILS_ICO -ErrorAction SilentlyContinue

    # 6) Automatischen Sync einer aelteren Installation entfernen. Den gibt es ab 1.7.0 nicht mehr, und die
    #    Aufgabe wuerde sonst alle 2 Stunden die (blockierte) .exe starten.
    & schtasks /Query /TN ilias-sync 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        & schtasks /Delete /TN ilias-sync /F 2>$null | Out-Null
        Write-Host 'Alter automatischer Sync entfernt (synchronisiert wird jetzt per Knopf im Fenster).'
    }

    Write-Host ''
    Write-Host 'OK - ILIAS-Sync ist installiert.' -ForegroundColor Green
    Write-Host 'Startmenue oder Desktop: "ILIAS-Sync". Neue Versionen bietet das Fenster selbst an (blaue Leiste).'
    Start-Process -FilePath $vpyw -ArgumentList @('-m', 'ilias_sync') -WorkingDirectory $dir
}

Install-IliasSyncPython
