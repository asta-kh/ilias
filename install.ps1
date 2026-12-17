# ilias-sync für Windows installieren (PowerShell):
#   irm https://raw.githubusercontent.com/haucky/ilias-sync/main/install.ps1 | iex
#
# Lädt das fertige Programm von der neuesten GitHub-Release nach
# %LOCALAPPDATA%\Programs\ilias-sync und nimmt den Ordner in den PATH auf. Kein Python nötig.
#
# Ist Smart App Control aktiv, blockiert Windows die unsignierte .exe komplett. Das erkennt das
# Skript (PowerShell läuft dann im "Constrained Language Mode", oder die .exe startet nicht) und
# wechselt automatisch zur Installation über Python (install-python.ps1).

function Install-IliasSync {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'   # macht Invoke-WebRequest deutlich schneller

    $repo  = 'haucky/ilias-sync'
    $asset = 'ilias-sync-windows-x64.exe'
    $dir   = Join-Path $env:LOCALAPPDATA 'Programs\ilias-sync'
    $exe   = Join-Path $dir 'ilias-sync.exe'
    $planB = "https://raw.githubusercontent.com/$repo/main/install-python.ps1"

    function Use-PlanB($reason) {
        Write-Host $reason -ForegroundColor Yellow
        Write-Host 'ILIAS-Sync wird stattdessen mit Python installiert ...'
        Write-Host ''
        $ErrorActionPreference = 'Continue'
        Invoke-RestMethod -UseBasicParsing -Uri $planB | Invoke-Expression
    }

    # Smart App Control (bzw. eine andere App-Steuerung) setzt PowerShell in den Constrained Language Mode:
    # dann würde die .exe ohnehin blockiert, und die .NET-/COM-Aufrufe unten gingen auch nicht.
    if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') {
        Use-PlanB 'Smart App Control ist aktiv - das fertige Programm wuerde blockiert.'
        return
    }

    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    Write-Host "Lade $asset ..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $tmp = "$exe.download"
    try {
        Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/$repo/releases/latest/download/$asset" -OutFile $tmp
    } catch {
        Remove-Item -Force -ErrorAction SilentlyContinue $tmp
        Write-Host "Download fehlgeschlagen: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host "Bitte pruefen, ob es unter https://github.com/$repo/releases eine Version mit '$asset' gibt."
        Write-Host 'Blockiert evtl. ein Virenscanner/Firewall den Download? Dann die .exe dort manuell herunterladen.'
        return
    }
    Move-Item -Force $tmp $exe
    Unblock-File $exe

    # Startet die .exe ueberhaupt? (Smart App Control im Pruefmodus, Virenscanner o. Ae. koennen sie blockieren)
    $ver = $null
    try {
        $ver = & $exe --version 2>$null
        if ($LASTEXITCODE -ne 0) { $ver = $null }
    } catch { $ver = $null }
    if (-not $ver) {
        Use-PlanB 'Das fertige Programm wurde von Windows blockiert.'
        return
    }

    # Startmenue-Eintrag – Doppelklick richtet beim ersten Mal ein und oeffnet danach die Uebersicht
    $lnk = Join-Path ([Environment]::GetFolderPath('Programs')) 'ILIAS-Sync.lnk'
    $sc = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
    $sc.TargetPath = $exe
    $sc.WorkingDirectory = $dir
    $sc.Description = 'myILIAS-Kursdateien synchronisieren'
    $sc.Save()

    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (-not (($userPath -split ';') -contains $dir)) {
        [Environment]::SetEnvironmentVariable('Path', ($userPath.TrimEnd(';') + ";$dir").TrimStart(';'), 'User')
        $env:Path += ";$dir"
    }

    Write-Host "OK - installiert: $exe ($ver)" -ForegroundColor Green
    Write-Host 'Startmenue: "ILIAS-Sync" (Doppelklick = einrichten bzw. Uebersicht mit "Jetzt synchronisieren")'
    Write-Host 'Oder im Terminal:  ilias-sync'
}

Install-IliasSync
