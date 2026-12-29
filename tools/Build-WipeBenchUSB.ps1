<#
.SYNOPSIS
  Build, upgrade, or sync a WipeBench 3.0 USB stick from Windows (PowerShell 5.1, pure ASCII).

.DESCRIPTION
  Zero-WinPE 3-partition GPT stick builder for Windows (used directly or via WipeBench Kiosk UI):
      P1  FAT32  512 MiB  "WB_EFI"         pure-GRUB UEFI boot (EFI\Boot + boot\grub + WIPEBENCH_USB.lock)
      P2  raw    8 GiB    Debian 13 ext4   restored byte-for-byte from linux-part.img
      P3  NTFS   rest     "WIPEBENCHNTFS"  sources\install.wim, Drivers\, Tools\, optional Branding\ & Custom

  Modes:
    Default            : Wipe target USB disk, partition GPT, flash Linux, copy EFI + payload
    -UpgradeInPlace    : Update existing stick (P1 EFI + P2 Linux if changed + P3 Tools/Drivers), preserving Evidence\
    -SyncDriversOnly   : Mirror master Drivers\ (or .generic\) onto an existing WipeBench stick

.EXAMPLE
  .\tools\Build-WipeBenchUSB.ps1 -DiskNumber 2 -ImageRoot C:\WipeBenchImages
  .\tools\Build-WipeBenchUSB.ps1 -DiskNumber 2 -ImageRoot C:\WipeBenchImages -UpgradeInPlace -Force
  .\tools\Build-WipeBenchUSB.ps1 -DiskNumber 2 -ImageRoot C:\WipeBenchImages -SyncDriversOnly -Force

.NOTES
  Run elevated. Refuses boot/system disks and non-USB disks unless -AllowInternalDisk is passed.
#>
[CmdletBinding()]
param(
    [int]$DiskNumber = -1,
    [Parameter(Mandatory)][string]$ImageRoot,
    [int]$EfiSizeMB = 512,
    [string]$EfiLabel = "WB_EFI",
    [string]$PayloadLabel = "WIPEBENCHNTFS",
    [switch]$UpgradeInPlace,
    [switch]$SyncDriversOnly,
    [switch]$ForceLinuxFlash,
    [switch]$IncludeWimOnUpgrade,
    [switch]$SkipPayload,
    [switch]$SkipDrivers,
    [switch]$GenericDriversOnly,
    [switch]$IncludeCustom,
    [string]$CustomPayloadFile = "",
    [string]$CustomFolder = "CustomJohn",
    [string]$CustomPassphrase = "",
    [switch]$ApplyBrand,
    [string]$BrandDir = "",
    [string]$WifiConfigFile = "",
    [string]$Variant = "",
    [switch]$AllowInternalDisk,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path $PSScriptRoot -Parent

function Say([string]$m, [string]$c = 'Gray') { Write-Host $m -ForegroundColor $c }
function Step($n, [string]$m) { Write-Host "`n[$n] $m" -ForegroundColor Cyan }

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this from an elevated PowerShell session."
}

# Read Kiosk version.py if present so WIPEBENCH_USB.lock records exact kiosk_version/build
$KioskVersion = "3.0.0"
$KioskBuild = ""
$verPy = Join-Path $RepoRoot "kiosk\version.py"
if (Test-Path $verPy) {
    $vtxt = Get-Content $verPy -Raw
    if ($vtxt -match 'VERSION\s*=\s*["'']([^"'']+)["'']') { $KioskVersion = $Matches[1] }
    if ($vtxt -match 'BUILD\s*=\s*["'']([^"'']+)["'']')   { $KioskBuild   = $Matches[1] }
}

# ---------- manifest ----------
$manifestName = if ($Variant) { "wipebench-image.$Variant.json" } else { "wipebench-image.json" }
$manifestPath = Join-Path $ImageRoot $manifestName
$mf = $null
$linuxImg = ""
[int64]$linuxBytes = 8589934592
if (-not $SyncDriversOnly) {
    if (-not (Test-Path $manifestPath)) { throw "No $manifestName in $ImageRoot - download the Linux OS image in Kiosk UI first." }
    $mf = Get-Content $manifestPath -Raw | ConvertFrom-Json
    $linuxImg = Join-Path $ImageRoot $mf.linux_image
    if (-not (Test-Path $linuxImg)) { throw "Linux image '$($mf.linux_image)' missing from $ImageRoot." }
    $linuxBytes = [int64]$mf.linux_part_bytes
    Say "Image set: version $($mf.version), Linux=$($mf.linux_image)$(if ($Variant) { " (variant '$Variant')" })" Gray
}

# ---------- encrypted custom payload helpers (OpenSSL AES-256-CBC PBKDF2-SHA256 200k) ----------
function Find-CustomEncArchive {
    param([string]$PayDir)
    foreach ($n in @('CustomPayload.tar.gz.enc', 'CustomJohn.tar.gz.enc')) {
        $p = Join-Path $PayDir $n
        if (Test-Path $p) { return $p }
    }
    return $null
}

function Invoke-CustomEncCrypt {
    param([string]$EncPath, [string]$Passphrase, [string]$ExtractTo = "")
    if ([string]::IsNullOrEmpty($Passphrase)) { throw "Passphrase is required to unlock $(Split-Path $EncPath -Leaf)." }
    $pwBytes = [Text.Encoding]::UTF8.GetBytes($Passphrase)
    $fs = [IO.File]::OpenRead($EncPath)
    $aes = $null; $dec = $null; $cs = $null
    try {
        $hdr = New-Object byte[] 16
        if ($fs.Read($hdr, 0, 16) -ne 16) { throw "Encrypted archive is truncated." }
        if ([Text.Encoding]::ASCII.GetString($hdr, 0, 8) -ne 'Salted__') { throw "Archive is not OpenSSL Salted__ format." }
        $salt = New-Object byte[] 8
        [Array]::Copy($hdr, 8, $salt, 0, 8)
        $kdf = New-Object System.Security.Cryptography.Rfc2898DeriveBytes($pwBytes, $salt, 200000, [System.Security.Cryptography.HashAlgorithmName]::SHA256)
        $keyIv = $kdf.GetBytes(48)
        $kdf.Dispose()
        $aes = [System.Security.Cryptography.Aes]::Create()
        $aes.Mode = [System.Security.Cryptography.CipherMode]::CBC
        $aes.Padding = [System.Security.Cryptography.PaddingMode]::PKCS7
        $key = New-Object byte[] 32; $iv = New-Object byte[] 16
        [Array]::Copy($keyIv, 0, $key, 0, 32)
        [Array]::Copy($keyIv, 32, $iv, 0, 16)
        $aes.Key = $key; $aes.IV = $iv
        $dec = $aes.CreateDecryptor()
        $cs = New-Object System.Security.Cryptography.CryptoStream($fs, $dec, [System.Security.Cryptography.CryptoStreamMode]::Read)

        if ([string]::IsNullOrEmpty($ExtractTo)) {
            $gz = New-Object IO.Compression.GZipStream($cs, [IO.Compression.CompressionMode]::Decompress)
            try {
                $tbuf = New-Object byte[] 512
                $got = 0
                while ($got -lt 512) {
                    $r = $gz.Read($tbuf, $got, 512 - $got)
                    if ($r -le 0) { break }
                    $got += $r
                }
                $magic = [Text.Encoding]::ASCII.GetString($tbuf, 257, 5)
                if ($got -lt 512 -or $magic -ne 'ustar') { throw "Incorrect custom payload passphrase." }
            } catch {
                throw "Incorrect custom payload passphrase."
            } finally {
                try { $gz.Dispose() } catch { }
            }
            return
        }

        $tarExe = Join-Path $env:SystemRoot 'System32\tar.exe'
        if (-not (Test-Path $tarExe)) { throw "tar.exe not found at $tarExe" }
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $tarExe
        $psi.Arguments = "-xzf - -C `"$ExtractTo`""
        $psi.UseShellExecute = $false
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardError = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        try {
            $cs.CopyTo($proc.StandardInput.BaseStream)
        } finally {
            $proc.StandardInput.BaseStream.Close()
        }
        $err = $proc.StandardError.ReadToEnd()
        $proc.WaitForExit()
        if ($proc.ExitCode -ne 0) { throw "Failed to decrypt/extract custom payload (tar exit $($proc.ExitCode)): $err" }
    } finally {
        if ($cs)  { try { $cs.Dispose()  } catch { } }
        if ($dec) { try { $dec.Dispose() } catch { } }
        if ($aes) { try { $aes.Dispose() } catch { } }
        $fs.Dispose()
    }
}

function Stage-PureGrubEfi {
    param([string]$EfiDriveLetter)
    $efiSrc = Join-Path $ImageRoot "efi"
    if (-not (Test-Path (Join-Path $efiSrc "EFI\Boot"))) {
        $efiSrc = Join-Path $ImageRoot "winpe"
    }
    if (-not (Test-Path (Join-Path $efiSrc "EFI\Boot"))) {
        Say "  WARN: No efi\EFI\Boot found in $ImageRoot - download Linux OS image in Kiosk UI." Yellow
        return
    }
    foreach ($sub in @('EFI\Boot', 'boot\grub')) {
        $s = Join-Path $efiSrc $sub
        if (Test-Path $s) {
            $d = "${EfiDriveLetter}:\$sub"
            New-Item -ItemType Directory -Path $d -Force | Out-Null
            robocopy $s $d /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP `
                /XD '$RECYCLE.BIN' 'System Volume Information' `
                /XF '*.bak' '*.bak-*' '*.sad' '*.old' '*.orig' 'err.txt' | Out-Null
        }
    }
    # Write label-searching EFI\Boot\grub.cfg (WB_EFI primary, WINPE legacy fallback)
    $ebCfg = "${EfiDriveLetter}:\EFI\Boot\grub.cfg"
    $ebContent = @(
        "if ! search --no-floppy --label --set=root WB_EFI ; then",
        "  search --no-floppy --label --set=root WINPE",
        "fi",
        "set prefix=(`$root)/boot/grub",
        "configfile `$prefix/grub.cfg"
    ) -join "`n"
    [IO.File]::WriteAllText($ebCfg, $ebContent + "`n", [Text.Encoding]::ASCII)

    # Copy latest zero-WinPE kiosk\grub.cfg
    $kGrub = Join-Path $RepoRoot "kiosk\grub.cfg"
    if (Test-Path $kGrub) {
        New-Item -ItemType Directory -Path "${EfiDriveLetter}:\boot\grub" -Force | Out-Null
        Copy-Item -Path $kGrub -Destination "${EfiDriveLetter}:\boot\grub\grub.cfg" -Force
    }
    # Remove any legacy WinPE bloat if upgrading an older stick
    foreach ($legacy in @('sources', 'SMS', 'DellCleaner.ps1', 'SurfaceDataEraser.ps1', 'bootmgr', 'bootmgr.efi')) {
        $lp = "${EfiDriveLetter}:\$legacy"
        if (Test-Path $lp) { Remove-Item -Path $lp -Recurse -Force -ErrorAction SilentlyContinue }
    }
    Say "  Pure-GRUB UEFI boot tree staged on ${EfiDriveLetter}:\ (zero WinPE)." Green
}

function Stage-Branding {
    param([string]$PayDriveLetter)
    $dstDir = "${PayDriveLetter}:\Branding"
    if (-not $ApplyBrand) {
        if (Test-Path $dstDir) {
            Remove-Item -Path $dstDir -Recurse -Force -ErrorAction SilentlyContinue
            Say "  Removed existing organization branding (stick is now generic)." Yellow
        }
        return
    }
    $srcDir = if ($BrandDir) { $BrandDir } elseif ($env:WIPEBENCH_BRAND_DIR) { $env:WIPEBENCH_BRAND_DIR } else { Join-Path $ImageRoot "branding" }
    if (-not (Test-Path $srcDir)) {
        Say "  -ApplyBrand specified but $srcDir does not exist - skipping." Yellow
        return
    }
    if (Test-Path $dstDir) { Remove-Item -Path $dstDir -Recurse -Force -ErrorAction SilentlyContinue }
    New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
    $copied = 0
    foreach ($fn in @('brand.json', 'logo.png', 'logo.mime', 'logo.meta.json')) {
        $sp = Join-Path $srcDir $fn
        if (Test-Path $sp) {
            Copy-Item -Path $sp -Destination (Join-Path $dstDir $fn) -Force
            $copied++
        }
    }
    if ($copied -gt 0) { Say "  Organization branding ($copied file(s)) staged to $dstDir." Green }
}

function Stage-StickWifi {
    param([string]$PayDriveLetter)
    $dstDir = "${PayDriveLetter}:\Wifi"
    $dstFile = Join-Path $dstDir "stick-wifi.json"
    if (-not $WifiConfigFile -or -not (Test-Path $WifiConfigFile)) {
        if (Test-Path $dstFile) {
            Remove-Item -Path $dstFile -Force -ErrorAction SilentlyContinue
            if ((Test-Path $dstDir) -and (@(Get-ChildItem -Path $dstDir -Force -ErrorAction SilentlyContinue).Count -eq 0)) {
                Remove-Item -Path $dstDir -Force -ErrorAction SilentlyContinue
            }
            Say "  Removed Boot Stick Wi-Fi profile from stick." Yellow
        }
        return
    }
    New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
    Copy-Item -Path $WifiConfigFile -Destination $dstFile -Force
    Say "  Boot Stick Wi-Fi config staged to $dstFile." Green
}

function Write-StickManifest {
    param([string]$Root, [string]$Partition)
    $lock = $Root.TrimEnd('\') + '\WIPEBENCH_USB.lock'
    try {
        $drv = $Root.TrimEnd('\') + '\Drivers'
        $packs = $null; $skus = $null; $cat = $null
        if (Test-Path $drv) {
            $packs = @(Get-ChildItem $drv -Directory -ErrorAction SilentlyContinue |
                       Where-Object { $_.Name -notlike ".*" }).Count
            $si = $drv + '\sku-index.json'
            if (Test-Path $si) {
                $j = Get-Content $si -Raw | ConvertFrom-Json
                $skus = @($j.skus.PSObject.Properties).Count
                $cat  = $j.catalog_version
            }
        }
        ([ordered]@{
            product         = 'WipeBench USB - do not wipe this disk.'
            partition       = $Partition
            built_utc       = (Get-Date).ToUniversalTime().ToString('s') + 'Z'
            built_by        = "$env:USERNAME@$env:COMPUTERNAME"
            variant         = $(if ($Variant) { $Variant } else { 'standard' })
            kiosk_version   = $KioskVersion
            kiosk_build     = $KioskBuild
            image_version   = $(if ($mf) { [string]$mf.version } else { '' })
            image_captured  = $(if ($mf) { [string]$mf.captured_utc } else { '' })
            linux_sha256    = $(if ($mf -and $mf.linux_sha256) { ([string]$mf.linux_sha256).ToUpper() } else { '' })
            driver_packs    = $packs
            sku_entries     = $skus
            catalog_version = $cat
            skip_drivers    = [bool]$SkipDrivers
            generic_only    = [bool]$GenericDriversOnly
            skip_payload    = [bool]$SkipPayload
            custom_included = [bool]$IncludeCustom
        } | ConvertTo-Json -Depth 4) | Set-Content $lock -Encoding ASCII
    } catch {
        'WipeBench USB - do not wipe this disk.' | Set-Content $lock -Encoding ASCII
    }
}

function Write-RawLinuxPartition {
    param([int]$DiskNum, [int64]$OffsetBytes, [string]$ImgPath, [int64]$MaxBytes, [bool]$Compressed = $false)
    $dst = New-Object IO.FileStream("\\.\PhysicalDrive$DiskNum", [IO.FileMode]::Open, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
    try {
        $null = $dst.Seek($OffsetBytes, [IO.SeekOrigin]::Begin)
        $fileIn = New-Object IO.FileStream($ImgPath, [IO.FileMode]::Open, [IO.FileAccess]::Read)
        $in = if ($Compressed) { New-Object IO.Compression.GZipStream($fileIn, [IO.Compression.CompressionMode]::Decompress) } else { $fileIn }
        try {
            $chunk = 8388608
            $buf = New-Object byte[] $chunk
            [int64]$done = 0
            $sw = [Diagnostics.Stopwatch]::StartNew()
            while ($true) {
                $n = $in.Read($buf, 0, $chunk)
                if ($n -le 0) { break }
                if (($done + $n) -gt $MaxBytes) { $n = [int]($MaxBytes - $done) }
                if ($n -le 0) { break }
                $dst.Write($buf, 0, $n)
                $done += $n
                if ($done % (1GB) -lt $chunk) {
                    Say ("  flashed {0:N1} / {1:N1} GB..." -f ($done / 1GB), ($MaxBytes / 1GB)) Gray
                }
            }
            $dst.Flush()
            Say ("  wrote {0:N2} GB in {1:N0}s" -f ($done / 1GB), $sw.Elapsed.TotalSeconds) Green
        } finally { $in.Dispose(); if ($Compressed) { $fileIn.Dispose() } }
    } finally { $dst.Dispose() }
}

function Copy-ToolsAndDocs {
    param([string]$PayDriveLetter)
    $toolsDst = "${PayDriveLetter}:\Tools"
    New-Item -ItemType Directory -Path $toolsDst -Force | Out-Null
    Get-ChildItem $PSScriptRoot -File | Where-Object { $_.Extension -in '.ps1', '.sh' -and $_.Name -notlike '*.bak*' } |
        Copy-Item -Destination $toolsDst -Force
    $launcher = Join-Path $RepoRoot "Start-WipeBenchKiosk.ps1"
    if (Test-Path $launcher) { Copy-Item $launcher $toolsDst -Force }
    foreach ($doc in @('WipeBench-Operator-Guide.md', 'README.md')) {
        $src = Join-Path $RepoRoot $doc
        if (Test-Path $src) { Copy-Item $src $toolsDst -Force }
    }
    $howto = Join-Path $RepoRoot 'HOW-TO-WipeBench.md'
    if (Test-Path $howto) { Copy-Item $howto "${PayDriveLetter}:\HOW-TO-WipeBench.md" -Force }
    Say "  Tools/ updated (PowerShell .ps1 + docs, zero .cmd)." Green
}

function Sync-DriversTree {
    param([string]$PayDir, [string]$PayDriveLetter, [bool]$Mirror = $false)
    $drvSrc = Join-Path $PayDir "Drivers"
    if (-not (Test-Path $drvSrc)) { Say "  no master Drivers\ directory found - skipping." Yellow; return }
    $modeFlag = if ($Mirror) { "/MIR" } else { "/E" }
    if ($GenericDriversOnly) {
        $genSrc = Join-Path $drvSrc ".generic"
        if (Test-Path $genSrc) {
            New-Item -ItemType Directory -Path "${PayDriveLetter}:\Drivers\.generic" -Force | Out-Null
            robocopy $genSrc "${PayDriveLetter}:\Drivers\.generic" $modeFlag /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
            if ($LASTEXITCODE -ge 8) { throw "robocopy failed copying .generic drivers ($LASTEXITCODE)" }
            foreach ($mfFile in @('sku-index.json', 'match-rules.json', 'custom-vendors.json')) {
                $sp = Join-Path $drvSrc $mfFile
                if (Test-Path $sp) { Copy-Item $sp "${PayDriveLetter}:\Drivers\$mfFile" -Force }
            }
            Say "  Generic fallback drivers (.generic\) synced." Green
        } else {
            Say "  WARN: no Drivers\.generic found." Yellow
        }
    } else {
        New-Item -ItemType Directory -Path "${PayDriveLetter}:\Drivers" -Force | Out-Null
        robocopy $drvSrc "${PayDriveLetter}:\Drivers" $modeFlag /R:1 /W:1 /NFL /NDL /NJH /NJS /NP `
            /XD '$RECYCLE.BIN' 'System Volume Information' | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "robocopy failed syncing Drivers ($LASTEXITCODE)" }
        Say "  Full Drivers\ library synced." Green
    }
}

# ---------- target selection ----------
if ($DiskNumber -lt 0) {
    Say "`n=== Available disks ===" Cyan
    Get-Disk | Sort-Object Number | Select-Object Number, FriendlyName, BusType,
        @{n = "SizeGB"; e = { [math]::Round($_.Size / 1GB, 1) } }, IsBoot, IsSystem | Format-Table -AutoSize
    $ans = Read-Host "Target USB disk number (q to quit)"
    if ($ans -eq 'q') { return }
    $DiskNumber = [int]$ans
}
$disk = Get-Disk -Number $DiskNumber
if ($disk.IsBoot -or $disk.IsSystem) { throw "Disk $DiskNumber is the boot/system disk - refusing." }
if ($disk.BusType -ne 'USB' -and -not $AllowInternalDisk) {
    throw "Disk $DiskNumber is $($disk.BusType), not USB. Pass -AllowInternalDisk to override."
}

$payDir = Join-Path $ImageRoot $(if ($mf -and $mf.payload_dir) { $mf.payload_dir } else { "payload" })

# ---------- MODE A: SYNC DRIVERS ONLY ----------
if ($SyncDriversOnly) {
    Step 1 "Locating WipeBench NTFS partition on Disk $DiskNumber"
    $parts = @(Get-Partition -DiskNumber $DiskNumber | Sort-Object PartitionNumber)
    $payPart = $parts | Where-Object { $_.DriveLetter -and (Test-Path ($_.DriveLetter + ':\WIPEBENCH_USB.lock')) } | Select-Object -Last 1
    if (-not $payPart) { throw "No WIPEBENCH_USB.lock found on Disk $DiskNumber - refusing to sync drivers onto non-WipeBench disk." }
    $payLetter = $payPart.DriveLetter
    Step 2 "Syncing Drivers to ${payLetter}:\Drivers"
    Sync-DriversTree -PayDir $payDir -PayDriveLetter $payLetter -Mirror $true
    Say "`nDriver sync COMPLETE on Disk $DiskNumber (${payLetter}:\)." Green
    return
}

# Pre-flight custom passphrase verification BEFORE touching the disk
$customEncPath = $null
$resolvedCustomPass = $CustomPassphrase
if ([string]::IsNullOrEmpty($resolvedCustomPass) -and -not [string]::IsNullOrEmpty($env:WB_CUSTOM_PASS)) {
    $resolvedCustomPass = $env:WB_CUSTOM_PASS
}
if ($IncludeCustom -and -not $SkipPayload) {
    if ($CustomPayloadFile -and (Test-Path $CustomPayloadFile)) {
        $customEncPath = $CustomPayloadFile
    } else {
        $customEncPath = Find-CustomEncArchive -PayDir $payDir
    }
    if ($customEncPath) {
        if ([string]::IsNullOrEmpty($resolvedCustomPass)) {
            $sec = Read-Host "Enter passphrase for $(Split-Path $customEncPath -Leaf)" -AsSecureString
            $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
            try { $resolvedCustomPass = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr) }
            finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
        }
        Say "Verifying passphrase for $(Split-Path $customEncPath -Leaf)..." Cyan
        Invoke-CustomEncCrypt -EncPath $customEncPath -Passphrase $resolvedCustomPass
        Say "  Passphrase verified." Green
    }
}

# ---------- MODE B: UPGRADE EXISTING STICK IN PLACE ----------
if ($UpgradeInPlace) {
    Step 1 "Verifying existing WipeBench 3-partition stick on Disk $DiskNumber"
    $parts = @(Get-Partition -DiskNumber $DiskNumber | Sort-Object PartitionNumber)
    if ($parts.Count -lt 3) { throw "Disk $DiskNumber has $($parts.Count) partition(s); expected 3. Use full Build instead." }
    $pe = $parts[0]; $lx = $parts[1]; $pay = $parts[2]
    if (-not $pe.DriveLetter) { $pe | Add-PartitionAccessPath -AssignDriveLetter -ErrorAction SilentlyContinue; $pe = Get-Partition -DiskNumber $DiskNumber -PartitionNumber $pe.PartitionNumber }
    if (-not $pay.DriveLetter) { $pay | Add-PartitionAccessPath -AssignDriveLetter -ErrorAction SilentlyContinue; $pay = Get-Partition -DiskNumber $DiskNumber -PartitionNumber $pay.PartitionNumber }
    $peLetter = $pe.DriveLetter; $payLetter = $pay.DriveLetter
    if (-not $peLetter -or -not $payLetter) { throw "Could not obtain drive letters for P1/P3." }
    if (-not (Test-Path "${peLetter}:\WIPEBENCH_USB.lock") -and -not (Test-Path "${payLetter}:\WIPEBENCH_USB.lock")) {
        throw "No WIPEBENCH_USB.lock found on Disk $DiskNumber - refusing to upgrade non-WipeBench disk."
    }
    if ($lx.Size -lt $linuxBytes) { throw "P2 is smaller than linux-part.img; run full Build instead." }

    $existingLock = $null
    foreach ($lp in @("${peLetter}:\WIPEBENCH_USB.lock", "${payLetter}:\WIPEBENCH_USB.lock")) {
        if (Test-Path $lp) { try { $existingLock = Get-Content $lp -Raw | ConvertFrom-Json; break } catch { } }
    }
    $stickSha = if ($existingLock -and $existingLock.linux_sha256) { ([string]$existingLock.linux_sha256).ToUpper() } else { "" }
    $kioskSha = if ($mf -and $mf.linux_sha256) { ([string]$mf.linux_sha256).ToUpper() } else { "" }
    $p2Current = (-not $ForceLinuxFlash) -and $stickSha -and $kioskSha -and ($stickSha -eq $kioskSha)

    Step 2 "Updating P1 (${peLetter}:) pure-GRUB UEFI boot tree"
    Stage-PureGrubEfi -EfiDriveLetter $peLetter
    Write-StickManifest -Root "${peLetter}:\" -Partition "efi"

    if ($p2Current) {
        Step 3 "P2 Linux image already matches latest SHA ($($kioskSha.Substring(0,12))...) - skipping 8 GiB flash"
    } else {
        Step 3 "Flashing updated Linux OS image -> P2"
        Write-RawLinuxPartition -DiskNum $DiskNumber -OffsetBytes ([int64]$lx.Offset) -ImgPath $linuxImg -MaxBytes $linuxBytes -Compressed ([bool]$mf.compressed)
    }

    Step 4 "Updating P3 (${payLetter}:) Tools, Drivers, Branding (Evidence\ preserved)"
    Copy-ToolsAndDocs -PayDriveLetter $payLetter
    if ($IncludeWimOnUpgrade -and (Test-Path (Join-Path $payDir "sources"))) {
        New-Item -ItemType Directory -Path "${payLetter}:\sources" -Force | Out-Null
        robocopy (Join-Path $payDir "sources") "${payLetter}:\sources" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        Say "  sources\install.wim updated." Green
    }
    if (-not $SkipDrivers) {
        Sync-DriversTree -PayDir $payDir -PayDriveLetter $payLetter -Mirror $true
    }
    if ($IncludeCustom) {
        if ($customEncPath) {
            Invoke-CustomEncCrypt -EncPath $customEncPath -Passphrase $resolvedCustomPass -ExtractTo "${payLetter}:\"
            Say "  Encrypted custom payload staged." Green
        } elseif (Test-Path (Join-Path $payDir $CustomFolder)) {
            robocopy (Join-Path $payDir $CustomFolder) "${payLetter}:\$CustomFolder" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        }
    }
    Stage-Branding -PayDriveLetter $payLetter
    Stage-StickWifi -PayDriveLetter $payLetter
    Write-StickManifest -Root "${payLetter}:\" -Partition "payload"
    Say "`nUpgrade COMPLETE on Disk $DiskNumber (Evidence\ preserved)." Green
    return
}

# ---------- MODE C: FULL FRESH BUILD ----------
$efiBytes = [int64]$EfiSizeMB * 1MB
$needBytes = $efiBytes + $linuxBytes + 8GB
if ($disk.Size -lt $needBytes) {
    throw "Disk is $([math]::Round($disk.Size/1GB,1)) GB; need at least $([math]::Round($needBytes/1GB,1)) GB."
}

Say "`nTARGET: Disk $DiskNumber - $($disk.FriendlyName), $([math]::Round($disk.Size/1GB,1)) GB, $($disk.BusType)" Yellow
Say "Everything on this disk will be destroyed." Red
if (-not $Force) {
    if ((Read-Host "Type ERASE to continue") -ne 'ERASE') { Say "Aborted." Yellow; return }
}

Step 1 "Partitioning GPT (512 MiB WB_EFI + 8 GiB Linux + WIPEBENCHNTFS)"
Set-Disk -Number $DiskNumber -IsOffline $false -ErrorAction SilentlyContinue
Set-Disk -Number $DiskNumber -IsReadOnly $false -ErrorAction SilentlyContinue
Get-Disk -Number $DiskNumber | Get-Partition -ErrorAction SilentlyContinue |
    Remove-Partition -Confirm:$false -ErrorAction SilentlyContinue
try {
    Clear-Disk -Number $DiskNumber -RemoveData -RemoveOEM -Confirm:$false -ErrorAction Stop
} catch {
    Say "  Clear-Disk fallback via diskpart clean..." DarkYellow
    "select disk $DiskNumber`nclean`nconvert gpt`nexit" | diskpart.exe | Out-Null
    Start-Sleep -Seconds 2
}
Update-HostStorageCache
$dChk = Get-Disk -Number $DiskNumber
if ($dChk.PartitionStyle -ne 'GPT') {
    Initialize-Disk -Number $DiskNumber -PartitionStyle GPT -ErrorAction SilentlyContinue
}
$p1 = New-Partition -DiskNumber $DiskNumber -Size $efiBytes -AssignDriveLetter
Format-Volume -Partition $p1 -FileSystem FAT32 -NewFileSystemLabel $EfiLabel -Force -Confirm:$false | Out-Null
$lx = New-Partition -DiskNumber $DiskNumber -Size $linuxBytes
$p3 = New-Partition -DiskNumber $DiskNumber -UseMaximumSize -AssignDriveLetter
Format-Volume -Partition $p3 -FileSystem NTFS -NewFileSystemLabel $PayloadLabel -Force -Confirm:$false | Out-Null

Update-HostStorageCache; Start-Sleep -Milliseconds 600
$parts = @(Get-Partition -DiskNumber $DiskNumber | Sort-Object PartitionNumber)
if ($parts.Count -lt 3) { throw "Expected 3 partitions after partitioning, found $($parts.Count)." }
$pe = $parts[0]; $lx = $parts[1]; $pay = $parts[2]
$peLetter = $pe.DriveLetter; $payLetter = $pay.DriveLetter
if (-not $peLetter -or -not $payLetter) { throw "P1/P3 have no drive letters." }
Say "  P1 ${peLetter}: FAT32 ($EfiLabel, $EfiSizeMB MiB) | P2 raw $([math]::Round($lx.Size/1GB,1)) GB (Linux) | P3 ${payLetter}: NTFS ($PayloadLabel)" Green

Step 2 "Flashing Linux/ext4 partition (8 GiB)"
Write-RawLinuxPartition -DiskNum $DiskNumber -OffsetBytes ([int64]$lx.Offset) -ImgPath $linuxImg -MaxBytes $linuxBytes -Compressed ([bool]$mf.compressed)

Step 3 "Copying pure-GRUB UEFI boot tree (zero WinPE)"
Stage-PureGrubEfi -EfiDriveLetter $peLetter
Write-StickManifest -Root "${peLetter}:\" -Partition "efi"

Step 4 "Copying payload (install.wim, Drivers, Branding)"
if (-not $SkipPayload -and (Test-Path $payDir)) {
    $srcDir = Join-Path $payDir "sources"
    if (Test-Path $srcDir) {
        New-Item -ItemType Directory -Path "${payLetter}:\sources" -Force | Out-Null
        robocopy $srcDir "${payLetter}:\sources" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        Say "  sources\install.wim copied." Green
    }
    $kioskDir = Join-Path $payDir "Kiosk"
    if (Test-Path $kioskDir) {
        New-Item -ItemType Directory -Path "${payLetter}:\Kiosk" -Force | Out-Null
        robocopy $kioskDir "${payLetter}:\Kiosk" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        Say "  Kiosk\ offline installer bundle copied." Green
    }
    if (-not $SkipDrivers) {
        Sync-DriversTree -PayDir $payDir -PayDriveLetter $payLetter -Mirror $false
    } else {
        Say "  -SkipDrivers: skipping Drivers\." Yellow
    }
    if ($IncludeCustom) {
        if ($customEncPath) {
            Say "  Decrypting $(Split-Path $customEncPath -Leaf) directly onto ${payLetter}:\ (zero plaintext on host)..." Cyan
            Invoke-CustomEncCrypt -EncPath $customEncPath -Passphrase $resolvedCustomPass -ExtractTo "${payLetter}:\"
            Say "  Encrypted custom payload extracted cleanly." Green
        } elseif (Test-Path (Join-Path $payDir $CustomFolder)) {
            robocopy (Join-Path $payDir $CustomFolder) "${payLetter}:\$CustomFolder" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
        }
    }
} elseif ($SkipPayload) {
    Say "  -SkipPayload: skipping Windows install.wim, Drivers, and Custom Payload." Yellow
}
Stage-Branding -PayDriveLetter $payLetter
Stage-StickWifi -PayDriveLetter $payLetter
Write-StickManifest -Root "${payLetter}:\" -Partition "payload"

Step "4b" "Copying WipeBench tools & docs"
if (-not $SkipPayload) { Copy-ToolsAndDocs -PayDriveLetter $payLetter }

Step 5 "Verification"
$final = Get-Partition -DiskNumber $DiskNumber | Select-Object PartitionNumber, DriveLetter,
    @{n = "SizeGB"; e = { [math]::Round($_.Size / 1GB, 1) } }
$final | Format-Table -AutoSize
$ok = (Test-Path "${peLetter}:\EFI\Boot\bootx64.efi") -and (Test-Path "${peLetter}:\boot\grub\grub.cfg") -and ($lx.Size -ge $linuxBytes)
Say ("Build {0}: Disk $DiskNumber is a WipeBench 3.0 stick (zero WinPE)." -f $(if ($ok) { "COMPLETE" } else { "finished WITH WARNINGS" })) $(if ($ok) { "Green" } else { "Yellow" })
