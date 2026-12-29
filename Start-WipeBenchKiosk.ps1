<#
.SYNOPSIS
  Launch WipeBench 3.0 Kiosk natively on Windows (Windows PowerShell 5.1 & PowerShell 7+ pwsh, pure ASCII).

.DESCRIPTION
  Runs the exact same WipeBench Kiosk web UI (:8080) as the Linux appliance on Windows:
    - Checks for Python 3.10+. If missing or older, offers to install/upgrade Python 3.12
      via winget OR perform an isolated portable bin install into <RepoRoot>\bin\python\.
    - Checks for WSL2 and optionally offers to install it (only needed if you want to build
      custom Linux OS images locally instead of downloading prebuilt GitHub Releases).
    - Self-elevates to Administrator for raw USB stick partitioning/flashing and DISM WIM export.
    - Starts kiosk\station-web.py and opens Microsoft Edge/Chrome in clean --app Kiosk window.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\Start-WipeBenchKiosk.ps1
  powershell -ExecutionPolicy Bypass -File .\Start-WipeBenchKiosk.ps1 -ImageRoot D:\WipeBenchImages
  powershell -ExecutionPolicy Bypass -File .\Start-WipeBenchKiosk.ps1 -NonInteractive -NoBrowser
#>
[CmdletBinding()]
param(
    [string]$ImageRoot = "C:\WipeBenchImages",
    [int]$Port = 8080,
    [string]$ListenHost = "127.0.0.1",
    [switch]$InstallPythonWinget,
    [switch]$InstallPythonPortable,
    [switch]$InstallWSL,
    [switch]$SkipWSLCheck,
    [switch]$NonInteractive,
    [switch]$NoBrowser,
    [switch]$NoElevate
)

$ErrorActionPreference = 'Stop'
$RepoRoot = $PSScriptRoot
$KioskPy = Join-Path $RepoRoot "kiosk\station-web.py"
$PortablePyDir = Join-Path $RepoRoot "bin\python"
$PortablePyZipUrl = "https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip"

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

if (-not (Test-Path $KioskPy)) {
    throw "Cannot find $KioskPy. Run Start-WipeBenchKiosk.ps1 from the WipeBench repository root."
}

Say "======================================================================" Cyan
Say "   WIPEBENCH 3.0 KIOSK LAUNCHER (PowerShell $($PSVersionTable.PSVersion))" Cyan
Say "======================================================================" Cyan

# 1. Self-elevate unless -NoElevate was passed, and automatically hand off from 5.1 to PowerShell 7 (pwsh.exe) when installed
$psExe = Get-PsHostExe
$wantPwshHandoff = ($PSVersionTable.PSEdition -ne 'Core') -and ($psExe -like '*pwsh.exe')
$needElevate = (-not $NoElevate) -and (-not (Test-IsAdmin))
if ($needElevate -or $wantPwshHandoff) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"",
                 '-ImageRoot', "`"$ImageRoot`"", '-Port', $Port, '-ListenHost', $ListenHost)
    if ($InstallPythonWinget)   { $argList += '-InstallPythonWinget' }
    if ($InstallPythonPortable) { $argList += '-InstallPythonPortable' }
    if ($InstallWSL)            { $argList += '-InstallWSL' }
    if ($SkipWSLCheck)          { $argList += '-SkipWSLCheck' }
    if ($NonInteractive)        { $argList += '-NonInteractive' }
    if ($NoBrowser)             { $argList += '-NoBrowser' }
    if ($NoElevate)             { $argList += '-NoElevate' }
    if ($needElevate) {
        Say "Requesting Administrator elevation via $(Split-Path $psExe -Leaf) (needed for USB partitioning, raw Linux flash, and DISM)..." Yellow
        Start-Process -FilePath $psExe -Verb RunAs -ArgumentList $argList
    } else {
        Say "Launching in PowerShell 7 ($psExe)..." Cyan
        $rawArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath,
                     '-ImageRoot', $ImageRoot, '-Port', "$Port", '-ListenHost', $ListenHost)
        if ($InstallPythonWinget)   { $rawArgs += '-InstallPythonWinget' }
        if ($InstallPythonPortable) { $rawArgs += '-InstallPythonPortable' }
        if ($InstallWSL)            { $rawArgs += '-InstallWSL' }
        if ($SkipWSLCheck)          { $rawArgs += '-SkipWSLCheck' }
        if ($NonInteractive)        { $rawArgs += '-NonInteractive' }
        if ($NoBrowser)             { $rawArgs += '-NoBrowser' }
        if ($NoElevate)             { $rawArgs += '-NoElevate' }
        & $psExe @rawArgs
    }
    return
}

# 2. Python 3.10+ detection, winget install/upgrade, or portable bin install
function Get-PythonCandidate {
    $cands = New-Object System.Collections.Generic.List[string]
    $localBin = Join-Path $PortablePyDir "python.exe"
    if (Test-Path $localBin) { $cands.Add($localBin) }
    foreach ($name in @('python.exe', 'python3.exe')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and ($cmd.Source -notlike '*\WindowsApps\*')) {
            $cands.Add($cmd.Source)
        }
    }
    foreach ($root in @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python'),
        'C:\Users\*\AppData\Local\Programs\Python',
        (Join-Path $env:ProgramFiles 'Python*'),
        'C:\Python3*'
    )) {
        Get-ChildItem -Path $root -Filter 'python.exe' -Recurse -Depth 2 -ErrorAction SilentlyContinue |
            ForEach-Object { $cands.Add($_.FullName) }
    }
    $best = $null
    $seen = @{}
    foreach ($exe in $cands) {
        if ($seen.ContainsKey($exe.ToLower())) { continue }
        $seen[$exe.ToLower()] = $true
        try {
            $verOut = & $exe -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null
            if ($verOut -match '^(\d+)\.(\d+)\.(\d+)$') {
                $v = [version]$verOut.Trim()
                if (-not $best -or $v -gt $best.Version) {
                    $best = [pscustomobject]@{ Path = $exe; Version = $v }
                }
            }
        } catch { }
    }
    return $best
}

function Install-PortablePython {
    Say "Installing isolated portable Python 3.12 into $PortablePyDir ..." Cyan
    New-Item -ItemType Directory -Path $PortablePyDir -Force | Out-Null
    $zipPath = Join-Path $env:TEMP "wipebench-python-embed.zip"
    Invoke-WebDownload -Uri $PortablePyZipUrl -OutFile $zipPath
    Expand-Archive -Path $zipPath -DestinationPath $PortablePyDir -Force
    Remove-Item $zipPath -Force -ErrorAction SilentlyContinue
    # Enable site/sys.path imports in python312._pth
    $pth = Get-ChildItem -Path $PortablePyDir -Filter 'python*._pth' | Select-Object -First 1
    if ($pth) {
        $txt = Get-Content $pth.FullName -Raw
        $txt = $txt -replace '#import site', 'import site'
        Set-Content -Path $pth.FullName -Value $txt -Encoding ASCII
    }
    $exe = Join-Path $PortablePyDir "python.exe"
    if (-not (Test-Path $exe)) { throw "Portable Python extraction did not produce $exe" }
    Say "Portable Python installed OK: $exe" Green
    return $exe
}

function Test-WingetRunnable([string]$ExePath) {
    if (-not $ExePath -or -not (Test-Path $ExePath)) { return $false }
    try {
        $null = & $ExePath --version 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Get-WingetExe {
    $cmd = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($cmd -and (Test-WingetRunnable $cmd.Source)) { return $cmd.Source }

    $ap = Get-AppxPackage -Name Microsoft.DesktopAppInstaller -ErrorAction SilentlyContinue |
        Sort-Object Version -Descending | Select-Object -First 1
    if ($ap -and $ap.InstallLocation) {
        $cand = Join-Path $ap.InstallLocation 'winget.exe'
        if (Test-WingetRunnable $cand) { return $cand }
    }

    # When UAC elevates to a different admin account (over-the-shoulder UAC),
    # Microsoft.DesktopAppInstaller may be installed for the console user but not
    # yet registered in the elevated admin's profile (causing PATH miss / Access Denied).
    try {
        Add-AppxPackage -RegisterByFamilyName -MainPackage Microsoft.DesktopAppInstaller_8wekyb3d8bbwe -ErrorAction SilentlyContinue
    } catch { }

    $alias = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\winget.exe'
    if (Test-WingetRunnable $alias) { return $alias }
    $cmd = Get-Command winget.exe -ErrorAction SilentlyContinue
    if ($cmd -and (Test-WingetRunnable $cmd.Source)) { return $cmd.Source }
    $ap = Get-AppxPackage -Name Microsoft.DesktopAppInstaller -ErrorAction SilentlyContinue |
        Sort-Object Version -Descending | Select-Object -First 1
    if ($ap -and $ap.InstallLocation) {
        $cand = Join-Path $ap.InstallLocation 'winget.exe'
        if (Test-WingetRunnable $cand) { return $cand }
    }
    return $null
}

function Install-WingetPython {
    $wgExe = Get-WingetExe
    if (-not $wgExe) {
        Say "winget.exe is not available on this Windows host. Falling back to isolated portable Python install." Yellow
        return (Install-PortablePython)
    }
    Say "Installing Python 3.12 via winget ($wgExe)..." Cyan
    & $wgExe install -e --id Python.Python.3.12 --source winget --scope machine --silent --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne -1978335212) {
        & $wgExe install -e --id Python.Python.3.12 --source winget --silent --accept-source-agreements --accept-package-agreements
    }
    # Refresh PATH from registry
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
    $found = Get-PythonCandidate
    if ($found -and $found.Version -ge [version]'3.10.0') {
        Say "Python $($found.Version) ready at $($found.Path)" Green
        return $found.Path
    }
    Say "winget install did not expose Python 3.10+ immediately; using portable bin install." Yellow
    return (Install-PortablePython)
}

$pyInfo = Get-PythonCandidate
$pythonExe = $null
$minPy = [version]'3.10.0'

if ($pyInfo -and $pyInfo.Version -ge $minPy) {
    $pythonExe = $pyInfo.Path
    Say "[OK] Python $($pyInfo.Version) detected: $pythonExe" Green
} elseif ($pyInfo) {
    Say "[WARN] Older Python $($pyInfo.Version) detected at $($pyInfo.Path) (WipeBench Kiosk recommends Python 3.10+)." Yellow
    if ($InstallPythonWinget) {
        $pythonExe = Install-WingetPython
    } elseif ($InstallPythonPortable) {
        $pythonExe = Install-PortablePython
    } elseif ($NonInteractive) {
        $pythonExe = Install-PortablePython
    } else {
        Say "  [1] Upgrade to Python 3.12 via winget (Recommended)" White
        Say "  [2] Keep system Python untouched; install isolated portable Python 3.12 in bin\python\" White
        Say "  [3] Continue with Python $($pyInfo.Version)" Gray
        $pick = Read-Host "Choose [1/2/3] (default 1)"
        if ($pick -eq '2') { $pythonExe = Install-PortablePython }
        elseif ($pick -eq '3') { $pythonExe = $pyInfo.Path }
        else { $pythonExe = Install-WingetPython }
    }
} else {
    Say "[INFO] Python 3.10+ is not installed." Yellow
    if ($InstallPythonPortable) {
        $pythonExe = Install-PortablePython
    } elseif ($InstallPythonWinget -or $NonInteractive) {
        $pythonExe = Install-WingetPython
    } else {
        Say "  [1] Install Python 3.12 via winget (Recommended)" White
        Say "  [2] Isolated portable bin install into $PortablePyDir (no system changes)" White
        Say "  [3] Cancel" Gray
        $pick = Read-Host "Choose [1/2/3] (default 1)"
        if ($pick -eq '3') { return }
        elseif ($pick -eq '2') { $pythonExe = Install-PortablePython }
        else { $pythonExe = Install-WingetPython }
    }
}

# 3. Optional WSL2 check (only needed for building custom Linux OS images locally)
function Get-WslState {
    $distros = @()
    $wslVer = ''
    $installed = $false
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # 1. Machine-wide filesystem & Uninstall registry check (works across UAC profiles and MSIX sandboxes)
        $wslExe = $null
        $pfWsl = Join-Path $env:ProgramFiles 'WSL\wsl.exe'
        if (Test-Path $pfWsl) {
            $installed = $true
            $wslExe = $pfWsl
        } else {
            $cmd = Get-Command wsl.exe -ErrorAction SilentlyContinue
            if ($cmd -and $cmd.Source) { $wslExe = $cmd.Source }
        }
        try {
            $uninst = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
                                       'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue |
                      Where-Object { $_.DisplayName -like '*Windows Subsystem for Linux*' } | Select-Object -First 1
            if ($uninst) {
                $installed = $true
                if ($uninst.DisplayVersion) { $wslVer = "WSL version: $($uninst.DisplayVersion)" }
            }
        } catch { }

        # 2. Scan loaded HKEY_USERS Lxss hives (catches console user's WSL distros when elevated under another admin account)
        try {
            Get-ChildItem 'Registry::HKEY_USERS' -ErrorAction SilentlyContinue | ForEach-Object {
                $lx = Join-Path $_.PSPath 'Software\Microsoft\Windows\CurrentVersion\Lxss'
                if (Test-Path $lx) {
                    Get-ChildItem $lx -ErrorAction SilentlyContinue | ForEach-Object {
                        $dn = (Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue).DistributionName
                        if ($dn -and $dn -notlike 'docker-desktop*' -and ($distros -notcontains $dn)) {
                            $distros += $dn
                            $installed = $true
                        }
                    }
                }
            }
        } catch { }

        # 3. Query wsl.exe directly (with Continue so native stderr never throws under Stop)
        $virtDisabled = $false
        if ($wslExe) {
            try {
                $raw = & $wslExe -l -q 2>&1
                if ($LASTEXITCODE -eq 0) {
                    $found = @($raw | ForEach-Object { ("$_" -replace "`0", '').Trim() } | Where-Object { $_ -and $_ -notlike 'docker-desktop*' -and $_ -notmatch 'has no installed' })
                    foreach ($d in $found) {
                        if ($distros -notcontains $d) { $distros += $d }
                    }
                    if ($found.Count -gt 0) { $installed = $true }
                }
            } catch { }
            try {
                $vraw = & $wslExe --version 2>&1
                if ($LASTEXITCODE -eq 0) {
                    $installed = $true
                    $first = @($vraw | ForEach-Object { ("$_" -replace "`0", '').Trim() } | Where-Object { $_ }) | Select-Object -First 1
                    if ($first -and $first -match 'WSL') { $wslVer = $first }
                }
            } catch { }
            try {
                $sraw = (& $wslExe --status 2>&1 | Out-String) -replace "`0", ''
                if ($sraw -match 'virtualization is not enabled|enablevirtualization') {
                    $virtDisabled = $true
                }
            } catch { }
        }

        # 4. Check firmware virtualization (AMD SVM / Intel VT-x) and pending Windows servicing reboot
        if (-not $virtDisabled) {
            try {
                $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
                $cpu = Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($cs -and (-not $cs.HypervisorPresent) -and $cpu -and ($cpu.VirtualizationFirmwareEnabled -eq $false)) {
                    $virtDisabled = $true
                }
            } catch { }
        }
        $rebootPending = (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending')
    } finally {
        $ErrorActionPreference = $prevEap
    }
    return [pscustomobject]@{
        Installed     = $installed
        HasDistro     = ($distros.Count -gt 0)
        Version       = $wslVer
        Distros       = $distros
        VirtEnabled   = (-not $virtDisabled)
        RebootPending = $rebootPending
    }
}

if (-not $SkipWSLCheck) {
    $wslState = Get-WslState
    if ($wslState.Installed -and (-not $wslState.VirtEnabled)) {
        $vNote = if ($wslState.Version) { " ($($wslState.Version))" } else { '' }
        Say "[WARN] WSL2 detected$vNote, but BIOS hardware virtualization (AMD SVM Mode / Intel VT-x) is DISABLED." Yellow
        Say "       Enable SVM Mode or Intel VT-x in UEFI/BIOS and reboot to use local WSL2 image builds." Yellow
        if ($wslState.RebootPending) {
            Say "       Note: A Windows servicing reboot is also pending on this machine." Yellow
        }
        Say "       (Optional: you can still build sticks without WSL2 using prebuilt GitHub Releases in the Kiosk UI.)" Gray
    } elseif ($wslState.HasDistro) {
        Say "[OK] WSL2 ready ($($wslState.Distros -join ', ')) - local Linux image builds enabled." Green
    } elseif ($wslState.Installed) {
        $vNote = if ($wslState.Version) { " ($($wslState.Version))" } else { '' }
        $rNote = if ($wslState.RebootPending) { ' A Windows reboot is pending.' } else { '' }
        Say "[OK] WSL2 detected$vNote.$rNote (Using prebuilt GitHub Releases; run 'wsl --install -d Debian' if you also want local Linux image builds.)" Green
    } else {
        if ($InstallWSL) {
            Say "Installing WSL2 (Debian)..." Cyan
            & wsl.exe --install -d Debian
            Say "WSL2 install initiated. Reboot Windows if prompted to finish WSL2 setup." Yellow
        } elseif (-not $NonInteractive) {
            Say "[INFO] WSL2 is not installed (OPTIONAL)." Gray
            Say "       You can download prebuilt Linux images from GitHub Releases directly inside the Kiosk UI." Gray
            $ans = Read-Host "Install WSL2 (Debian) now for local Linux image builds? [y/N]"
            if ($ans -match '^[Yy]') {
                & wsl.exe --install -d Debian
                Say "WSL2 install initiated. A reboot may be required before 'Build via WSL2' works." Yellow
            }
        }
    }
}

# 4. Prepare ImageRoot directories & environment
New-Item -ItemType Directory -Path $ImageRoot -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $ImageRoot 'payload\sources') -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $ImageRoot 'payload\Drivers') -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $ImageRoot 'branding') -Force | Out-Null

$env:WIPEBENCH_IMAGES = $ImageRoot
$env:WIPEBENCH_REPO = $RepoRoot
$env:WIPEBENCH_BRAND_DIR = (Join-Path $ImageRoot 'branding')

$url = "http://${ListenHost}:${Port}"

# Check if Kiosk is already running on this port
$alreadyRunning = $false
try {
    $null = Invoke-RestMethod -Uri "$url/api/system" -TimeoutSec 2 -ErrorAction Stop
    $alreadyRunning = $true
    Say "[OK] WipeBench Kiosk is already running at $url" Green
} catch { }

$serverProc = $null
if (-not $alreadyRunning) {
    Say "Starting WipeBench Kiosk server ($url) with ImageRoot=$ImageRoot ..." Cyan
    $logOut = Join-Path $ImageRoot "kiosk-server.log"
    $logErr = Join-Path $ImageRoot "kiosk-server.err.log"
    $serverProc = Start-Process -FilePath $pythonExe `
        -ArgumentList @("`"$KioskPy`"", "--host", $ListenHost, "--port", "$Port") `
        -WorkingDirectory $RepoRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $logOut `
        -RedirectStandardError $logErr `
        -PassThru

    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $sys = Invoke-RestMethod -Uri "$url/api/system" -TimeoutSec 2 -ErrorAction Stop
            Say "[OK] WipeBench Kiosk $($sys.version_str) listening at $url (PID $($serverProc.Id))" Green
            $ready = $true
            break
        } catch { }
    }
    if (-not $ready) {
        Say "ERROR: Kiosk server failed to start. Check $logErr" Red
        if (Test-Path $logErr) { Get-Content $logErr -Tail 20 }
        throw "WipeBench Kiosk failed to start on $url"
    }
}

# 5. Open Edge / Chrome in clean --app Kiosk window
if (-not $NoBrowser) {
    $browser = $null
    foreach ($cand in @(
        (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'),
        (Join-Path $env:ProgramFiles 'Microsoft\Edge\Application\msedge.exe'),
        (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Google\Chrome\Application\chrome.exe')
    )) {
        if ($cand -and (Test-Path $cand)) { $browser = $cand; break }
    }
    if ($browser) {
        Say "Opening Kiosk UI window via $(Split-Path $browser -Leaf)..." Cyan
        Start-Process -FilePath $browser -ArgumentList @("--app=$url", "--window-size=1360,860")
    } else {
        Start-Process $url
    }
}
