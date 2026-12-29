<#
.SYNOPSIS
  One-line Windows installer and launcher for WipeBench 3.0 Kiosk.

.DESCRIPTION
  Compatible with both Windows PowerShell 5.1 (powershell.exe) and PowerShell 7+ (pwsh.exe).
  Designed to run directly via:
    irm https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.ps1 | iex

  What it does:
    1. Self-elevates to Administrator using your current PowerShell host (pwsh or powershell).
    2. Clones (or updates) https://github.com/Biggoan1/wipebench into C:\WipeBench
       (override via $env:WIPEBENCH_DIR; falls back to GitHub ZIP download if git is absent).
    3. Creates a Public Desktop shortcut ("WipeBench Kiosk").
    4. Launches Start-WipeBenchKiosk.ps1 (Python 3.10+ via winget or portable bin, optional WSL2,
       and opens the Kiosk UI in Edge/Chrome).
#>
[CmdletBinding()]
param(
    [string]$InstallDir = $(if ($env:WIPEBENCH_DIR) { $env:WIPEBENCH_DIR } else { "C:\WipeBench" }),
    [string]$ImageRoot  = $(if ($env:WIPEBENCH_IMAGES) { $env:WIPEBENCH_IMAGES } else { "C:\WipeBenchImages" }),
    [string]$Branch     = "main",
    [switch]$NoLaunch,
    [switch]$NoElevate
)

$ErrorActionPreference = 'Stop'
$RepoUrl = "https://github.com/Biggoan1/wipebench.git"
$ZipUrl  = "https://github.com/Biggoan1/wipebench/archive/refs/heads/$Branch.zip"
$RawSelf = "https://raw.githubusercontent.com/Biggoan1/wipebench/$Branch/install.ps1"

function Say([string]$Msg, [string]$Color = 'Gray') {
    Write-Host $Msg -ForegroundColor $Color
}

function Test-PsRunnable([string]$ExePath) {
    if (-not $ExePath -or -not (Test-Path $ExePath)) { return $false }
    try {
        $null = & $ExePath -NoProfile -Command 'exit 0' 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Get-PsHostExe {
    # 1. Machine-wide PowerShell 7 (MSI or system ZIP in Program Files\PowerShell\7)
    $sysPwsh = Join-Path $env:ProgramFiles 'PowerShell\7\pwsh.exe'
    if (Test-Path $sysPwsh) { return $sysPwsh }
    # 2. Current user's PowerShell 7 (supports PowerShell 7.7+ MSIX App Execution Alias)
    $pw = Get-Command pwsh.exe -ErrorAction SilentlyContinue
    if ($pw -and $pw.Source -and (Test-PsRunnable $pw.Source)) { return $pw.Source }
    $alias = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\pwsh.exe'
    if (Test-PsRunnable $alias) { return $alias }
    # 3. Built-in Windows PowerShell 5.1 fallback
    $winPs = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (Test-Path $winPs) { return $winPs }
    return 'powershell.exe'
}

function Get-PublicShortcutPsExe {
    # Public Desktop shortcuts must never point into a specific user's AppData\WindowsApps folder.
    # If only MSIX pwsh is installed, launch powershell.exe which Start-WipeBenchKiosk.ps1 upgrades to pwsh.exe for the active user.
    $sysPwsh = Join-Path $env:ProgramFiles 'PowerShell\7\pwsh.exe'
    if (Test-Path $sysPwsh) { return $sysPwsh }
    $winPs = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if (Test-Path $winPs) { return $winPs }
    return 'powershell.exe'
}

function Invoke-WebDownload([string]$Uri, [string]$OutFile) {
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch { }
    $iwr = @{ Uri = $Uri; OutFile = $OutFile; TimeoutSec = 120 }
    if ($PSVersionTable.PSEdition -ne 'Core') {
        $iwr['UseBasicParsing'] = $true
    }
    Invoke-WebRequest @iwr
}

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $pr = New-Object Security.Principal.WindowsPrincipal($id)
    return $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

Say "======================================================================" Cyan
Say "   WIPEBENCH 3.0 WINDOWS INSTALLER (PowerShell $($PSVersionTable.PSVersion))" Cyan
Say "======================================================================" Cyan

# 1. Self-elevate cleanly AND prefer PowerShell 7 (pwsh.exe) if available (supports file and 'irm ... | iex' execution)
$psExe = Get-PsHostExe
$wantPwshHandoff = ($PSVersionTable.PSEdition -ne 'Core') -and ($psExe -like '*pwsh.exe')
$needElevate = (-not $NoElevate) -and (-not (Test-IsAdmin))
if ($needElevate -or $wantPwshHandoff) {
    $scriptFile = $PSCommandPath
    if (-not $scriptFile -or -not (Test-Path $scriptFile)) {
        $scriptFile = Join-Path $env:TEMP "wipebench-install.ps1"
        Say "Downloading installer script for $(Split-Path $psExe -Leaf) launch..." Yellow
        Invoke-WebDownload -Uri $RawSelf -OutFile $scriptFile
    }
    $argList = @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$scriptFile`"",
        '-InstallDir', "`"$InstallDir`"",
        '-ImageRoot', "`"$ImageRoot`"",
        '-Branch', "`"$Branch`""
    )
    if ($NoLaunch) { $argList += '-NoLaunch' }
    if ($needElevate) {
        Say "Requesting Administrator elevation via $(Split-Path $psExe -Leaf)..." Yellow
        Start-Process -FilePath $psExe -Verb RunAs -ArgumentList $argList
    } else {
        Say "Switching to PowerShell 7 ($psExe)..." Cyan
        $rawArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $scriptFile,
                     '-InstallDir', $InstallDir, '-ImageRoot', $ImageRoot, '-Branch', $Branch)
        if ($NoLaunch) { $rawArgs += '-NoLaunch' }
        & $psExe @rawArgs
    }
    return
}

# 2. Clone or update WipeBench repository (git if installed, else GitHub ZIP archive)
$git = Get-Command git.exe -ErrorAction SilentlyContinue
if ($git -and (Test-Path (Join-Path $InstallDir ".git"))) {
    Say "Updating existing WipeBench checkout in $InstallDir ..." Cyan
    Push-Location $InstallDir
    try {
        & git.exe fetch origin $Branch
        & git.exe checkout -f $Branch
        & git.exe reset --hard "origin/$Branch"
    } finally {
        Pop-Location
    }
} elseif ($git -and -not (Test-Path $InstallDir)) {
    Say "Cloning WipeBench into $InstallDir ..." Cyan
    & git.exe clone --branch $Branch $RepoUrl $InstallDir
} else {
    Say "Downloading WipeBench ($Branch) ZIP archive from GitHub..." Cyan
    $tmpZip = Join-Path $env:TEMP "wipebench-$Branch.zip"
    $tmpDir = Join-Path $env:TEMP "wipebench-extract-$([guid]::NewGuid().ToString('N').Substring(0,8))"
    try {
        Invoke-WebDownload -Uri $ZipUrl -OutFile $tmpZip
        Expand-Archive -Path $tmpZip -DestinationPath $tmpDir -Force
        $inner = Get-ChildItem -Path $tmpDir -Directory | Select-Object -First 1
        if (-not $inner) { throw "Downloaded WipeBench archive was empty." }
        New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
        # Mirror repo files while preserving any local bin\python\ portable runtime
        $rc = Start-Process -FilePath 'robocopy.exe' -ArgumentList @(
            "`"$($inner.FullName)`"", "`"$InstallDir`"", '/E', '/R:2', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS'
        ) -NoNewWindow -Wait -PassThru
        if ($rc.ExitCode -ge 8) { throw "robocopy failed with exit code $($rc.ExitCode)" }
    } finally {
        Remove-Item $tmpZip, $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$launcher = Join-Path $InstallDir "Start-WipeBenchKiosk.ps1"
if (-not (Test-Path $launcher)) {
    throw "Install failed: $launcher not found after download."
}
Say "[OK] WipeBench installed at $InstallDir" Green

# 3. Create Public Desktop shortcut ("WipeBench Kiosk") using pwsh if available, else powershell.exe
try {
    $desktop = [Environment]::GetFolderPath('CommonDesktopDirectory')
    if (-not $desktop -or -not (Test-Path $desktop)) {
        $desktop = [Environment]::GetFolderPath('Desktop')
    }
    $lnkPath = Join-Path $desktop "WipeBench Kiosk.lnk"
    $shortcutPs = Get-PublicShortcutPsExe
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = $shortcutPs
    $sc.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`" -ImageRoot `"$ImageRoot`""
    $sc.WorkingDirectory = $InstallDir
    $sc.Description = "Launch WipeBench 3.0 Kiosk UI"
    $sc.IconLocation = "$env:SystemRoot\System32\imageres.dll,30"
    $sc.Save()
    Say "[OK] Desktop shortcut created: $lnkPath" Green
} catch {
    Say "[WARN] Could not create Desktop shortcut: $($_.Exception.Message)" Yellow
}

# 4. Launch WipeBench Kiosk (handles Python 3.10+, optional WSL2, and opens browser)
if (-not $NoLaunch) {
    Say "Launching WipeBench 3.0 Kiosk..." Cyan
    & $launcher -ImageRoot $ImageRoot
}
