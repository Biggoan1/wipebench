#!/usr/bin/env python3
"""custompayload.py - AES-256 encrypted Windows Custom Payload builder & USB transfer helper.

Generates a pure-ASCII PowerShell 5.1 + Windows 11 Unattend.xml provisioning bundle
inside an AES-256-CBC (PBKDF2 200k) encrypted archive at:
  /srv/wipebench/images/payload/CustomPayload.tar.gz.enc

Zero plaintext is ever written to the Kiosk SSD (built in RAM/tmp, encrypted, verified, deleted).
Archive root folder is `CustomJohn/` for full backward compatibility with both legacy WinPE
`DellCleaner.ps1` and WipeBench 2.0 pure-Linux `winreimage.py`.
"""
import io, json, os, re, shutil, subprocess, sys, tarfile, tempfile, xml.etree.ElementTree as ET
from contextlib import contextmanager
from xml.sax.saxutils import escape as xml_esc

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stickbuilder as sb
import usbexport as ue

IS_WINDOWS = (os.name == "nt")
_DEFAULT_IMG_ROOT = r"C:\WipeBenchImages" if IS_WINDOWS else "/srv/wipebench/images"
IMAGE_ROOT = os.environ.get("WIPEBENCH_IMAGES", _DEFAULT_IMG_ROOT)
PAYLOAD_DIR = os.path.join(IMAGE_ROOT, "payload")
CUSTOM_DIR = os.path.join(PAYLOAD_DIR, "CustomPayloads")
DEFAULT_ENC_PATH = os.path.join(PAYLOAD_DIR, "CustomPayload.tar.gz.enc")
ARCHIVE_FOLDER = "CustomJohn"

WINGET_CATALOG = [
    {"id": "Google.Chrome", "label": "Google Chrome"},
    {"id": "7zip.7zip", "label": "7-Zip"},
    {"id": "Git.Git", "label": "Git"},
    {"id": "Microsoft.VisualStudioCode", "label": "VS Code"},
    {"id": "VideoLAN.VLC", "label": "VLC Media Player"},
    {"id": "Microsoft.PowerToys", "label": "PowerToys"},
    {"id": "Microsoft.WindowsTerminal", "label": "Windows Terminal"},
    {"id": "Notepad++.Notepad++", "label": "Notepad++"},
    {"id": "Tailscale.Tailscale", "label": "Tailscale"},
    {"id": "AdamGell.CMTraceOpen", "label": "CMTrace Open"},
]


def slugify_payload_name(name):
    s = re.sub(r"[^a-z0-9\-_]+", "-", _ascii(name).strip().lower()).strip("-_")
    if not s or s in ("default", "default-custom-payload"):
        return "default"
    return s[:48]


def _names_map_path(pay_dir=PAYLOAD_DIR):
    return os.path.join(pay_dir, "CustomPayloads", ".names.json")


def _update_payload_name_map(pay_dir, set_slug=None, set_name=None, remove_slug=None):
    p = _names_map_path(pay_dir)
    data = {}
    if os.path.isfile(p):
        try:
            raw = json.loads(open(p, "r", encoding="utf-8").read())
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    if remove_slug:
        for k in list(data.keys()):
            if k.lower() == str(remove_slug).lower():
                data.pop(k, None)
    if set_slug and set_name:
        data[str(set_slug).lower()] = str(set_name).strip()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, p)


def payload_path_for_id(payload_id, pay_dir=PAYLOAD_DIR):
    slug = slugify_payload_name(payload_id)
    if slug == "default":
        return os.path.join(pay_dir, "CustomPayload.tar.gz.enc"), "default"
    return os.path.join(pay_dir, "CustomPayloads", f"{slug}.tar.gz.enc"), slug


def delete_custom_payload(payload_id, pay_dir=PAYLOAD_DIR):
    kind, path = sb._find_custom_payload(pay_dir, payload_id=payload_id)
    if kind != "encrypted" or not os.path.isfile(path):
        raise RuntimeError(f"Encrypted payload '{payload_id}' not found.")
    os.remove(path)
    _update_payload_name_map(pay_dir, remove_slug=payload_id)
    return {"ok": True, "deleted": payload_id}


def _ascii(s):
    return (s or "").encode("ascii", "ignore").decode("ascii")


def _ps_sq(s):
    """Single-quoted PowerShell literal."""
    return "'" + _ascii(s).replace("'", "''") + "'"


def _build_wifi_xml(ssid, key):
    ssid_a = _ascii(ssid).strip()
    key_a = _ascii(key)
    ssid_hex = ssid_a.encode("ascii").hex().upper()
    if key_a:
        sec = f"""\t\t<security>
\t\t\t<authEncryption>
\t\t\t\t<authentication>WPA2PSK</authentication>
\t\t\t\t<encryption>AES</encryption>
\t\t\t\t<useOneX>false</useOneX>
\t\t\t</authEncryption>
\t\t\t<sharedKey>
\t\t\t\t<keyType>passPhrase</keyType>
\t\t\t\t<protected>false</protected>
\t\t\t\t<keyMaterial>{xml_esc(key_a)}</keyMaterial>
\t\t\t</sharedKey>
\t\t</security>"""
    else:
        sec = """\t\t<security>
\t\t\t<authEncryption>
\t\t\t\t<authentication>open</authentication>
\t\t\t\t<encryption>none</encryption>
\t\t\t\t<useOneX>false</useOneX>
\t\t\t</authEncryption>
\t\t</security>"""
    return f"""<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
\t<name>{xml_esc(ssid_a)}</name>
\t<SSIDConfig>
\t\t<SSID>
\t\t\t<hex>{ssid_hex}</hex>
\t\t\t<name>{xml_esc(ssid_a)}</name>
\t\t</SSID>
\t</SSIDConfig>
\t<connectionType>ESS</connectionType>
\t<connectionMode>auto</connectionMode>
\t<MSM>
{sec}
\t</MSM>
</WLANProfile>
"""


def _build_bootstrap_ps1(script_url, wifi_ssid):
    url_a = _ascii(script_url).strip()
    ssid_a = _ascii(wifi_ssid).strip()
    lines = [
        "# WipeBench Custom Payload Bootstrapper (PowerShell 5.1, pure ASCII)",
        "$ErrorActionPreference = 'Continue'",
        "$LogDir = 'C:\\Distrib\\Logs'",
        "New-Item -ItemType Directory -Force -Path $LogDir | Out-Null",
        "$Log = Join-Path $LogDir 'bootstrap.log'",
        "function Log($m) { $t = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'; \"$t $m\" | Tee-Object -FilePath $Log -Append }",
        "Log '=== WipeBench Custom Bootstrap starting ==='",
        "",
        "# Import any staged Wi-Fi profiles first",
        "$WifiDir = 'C:\\Windows\\Setup\\Scripts\\Wifi'",
        "if (Test-Path $WifiDir) {",
        "  Get-ChildItem -Path $WifiDir -Filter '*.xml' | ForEach-Object {",
        "    Log (\"Importing Wi-Fi profile: \" + $_.Name)",
        "    & netsh wlan add profile filename=\"$($_.FullName)\" user=all | Out-Null",
        "  }",
    ]
    if ssid_a:
        lines.append(f"  & netsh wlan connect name={_ps_sq(ssid_a)} | Out-Null")
    lines.append("}")
    lines.append("")

    if url_a:
        lines += [
            f"$RemoteUrl = {_ps_sq(url_a)}",
            "$LocalFallback = 'C:\\Distrib\\Scripts\\Install-Apps.ps1'",
            "$Downloaded = 'C:\\Distrib\\Scripts\\Remote-Bootstrap.ps1'",
            "Log (\"Waiting up to 180s for Internet to fetch: \" + $RemoteUrl)",
            "$Ok = $false",
            "for ($i = 0; $i -lt 36; $i++) {",
            "  try {",
            "    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12",
            "    Invoke-WebRequest -Uri $RemoteUrl -OutFile $Downloaded -UseBasicParsing -TimeoutSec 15",
            "    if ((Test-Path $Downloaded) -and ((Get-Item $Downloaded).Length -gt 10)) { $Ok = $true; break }",
            "  } catch {",
            "    Log (\"Attempt \" + ($i + 1) + \": \" + $_.Exception.Message)",
        ]
        if ssid_a:
            lines.append(f"    if (($i % 4) -eq 2) {{ & netsh wlan connect name={_ps_sq(ssid_a)} | Out-Null }}")
        lines += [
            "    Start-Sleep -Seconds 5",
            "  }",
            "}",
            "if ($Ok) {",
            "  Log 'Downloaded remote script OK; executing...'",
            "  & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Downloaded",
            "} else {",
            "  Log 'Remote download timed out; running local Install-Apps.ps1 fallback.'",
            "  if (Test-Path $LocalFallback) {",
            "    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $LocalFallback",
            "  }",
            "}",
        ]
    else:
        lines += [
            "$LocalScript = 'C:\\Distrib\\Scripts\\Install-Apps.ps1'",
            "if (Test-Path $LocalScript) {",
            "  Log 'Running local Install-Apps.ps1...'",
            "  & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $LocalScript",
            "}",
        ]
    lines.append("Log '=== WipeBench Custom Bootstrap finished ==='")
    return "\r\n".join(lines) + "\r\n"


def _clean_win_key(k):
    """Sanitize a 25-char Windows product key (letters, digits, dashes only)."""
    s = re.sub(r"[^A-Za-z0-9\-]", "", _ascii(k).strip()).upper()
    return s[:29]


def _build_install_apps_ps1(winget_ids, ssh_pubkey, custom_ps, product_keys=None, install_openssh=False, install_pwsh7=False):
    ids = [re.sub(r"[^A-Za-z0-9.\-+_]", "", _ascii(x)) for x in (winget_ids or []) if x]
    ids = list(dict.fromkeys([x for x in ids if x]))
    pub_lines = [ln.strip() for ln in _ascii(ssh_pubkey).replace("\r\n", "\n").splitlines() if ln.strip()]
    pub = "\r\n".join(pub_lines)
    do_ssh = bool(install_openssh) or bool(pub_lines)
    cps = _ascii(custom_ps).strip()
    pkeys = {k: _clean_win_key(v) for k, v in (product_keys or {}).items() if _clean_win_key(v)}
    lines = [
        "# WipeBench Custom Payload Provisioner (PowerShell 5.1, pure ASCII)",
        "$ErrorActionPreference = 'Continue'",
        "$LogDir = 'C:\\Distrib\\Logs'",
        "New-Item -ItemType Directory -Force -Path $LogDir | Out-Null",
        "$Log = Join-Path $LogDir 'install-apps.log'",
        "function Log($m) { $t = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'; \"$t $m\" | Tee-Object -FilePath $Log -Append }",
        "Log '=== Install-Apps starting ==='",
    ]
    if pkeys:
        ed_map = [
            ("Professional", pkeys.get("pro", "")),
            ("ProfessionalWorkstation", pkeys.get("pro_ws", "")),
            ("Core", pkeys.get("home", "")),
            ("CoreSingleLanguage", pkeys.get("home", "")),
            ("Enterprise", pkeys.get("enterprise", "")),
            ("Education", pkeys.get("education", "")),
        ]
        entries = [f"  {_ps_sq(ed)} = {_ps_sq(val)}" for ed, val in ed_map if val]
        if entries:
            lines += [
                "# Windows Activation (edition-matched product key)",
                "$EditionKeys = @{",
                *entries,
                "}",
                "try {",
                "  $Ed = (Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion' -Name EditionID -ErrorAction SilentlyContinue).EditionID",
                "  Log ('Detected Windows EditionID: ' + $Ed)",
                "  if ($Ed -and $EditionKeys.ContainsKey($Ed)) {",
                "    $K = $EditionKeys[$Ed]",
                "    $Tail = if ($K.Length -ge 5) { $K.Substring($K.Length - 5) } else { '*****' }",
                "    Log ('Installing Windows product key ending in ' + $Tail + '...')",
                "    & cscript //nologo C:\\Windows\\System32\\slmgr.vbs /ipk $K 2>&1 | Tee-Object -FilePath $Log -Append | Out-Null",
                "    Log 'Activating Windows online (slmgr /ato)...'",
                "    & cscript //nologo C:\\Windows\\System32\\slmgr.vbs /ato 2>&1 | Tee-Object -FilePath $Log -Append | Out-Null",
                "  } else {",
                "    Log 'No custom product key configured for this edition (leaving firmware/digital license).'",
                "  }",
                "} catch {",
                "  Log ('Windows activation error: ' + $_.Exception.Message)",
                "}",
            ]
    if ids:
        arr = ", ".join(_ps_sq(x) for x in ids)
        lines += [
            f"$Apps = @({arr})",
            "$Winget = Get-Command winget -ErrorAction SilentlyContinue",
            "if ($Winget) {",
            "  foreach ($id in $Apps) {",
            "    Log (\"Installing winget package: \" + $id)",
            "    & winget install --id $id --exact --silent --accept-package-agreements --accept-source-agreements 2>&1 | Tee-Object -FilePath $Log -Append | Out-Null",
            "  }",
            "} else {",
            "  Log 'winget not available yet; skipping winget installs.'",
            "}",
        ]
    if install_pwsh7:
        lines += [
            "# Install PowerShell 7 system-wide into C:\\Program Files\\PowerShell\\7 (MSI if offered, else official x64 ZIP + Machine PATH)",
            "Log 'Installing PowerShell 7 (System)...'",
            "try {",
            "  $PwshDir = 'C:\\Program Files\\PowerShell\\7'",
            "  $PwshExe = Join-Path $PwshDir 'pwsh.exe'",
            "  if (Test-Path $PwshExe) {",
            "    Log ('PowerShell 7 already installed at ' + $PwshExe)",
            "  } else {",
            "    $SysDone = $false",
            "    try {",
            "      [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12",
            "      $Rel = Invoke-RestMethod 'https://api.github.com/repos/PowerShell/PowerShell/releases/latest' -TimeoutSec 20",
            "      $MsiAsset = $Rel.assets | Where-Object { $_.name -like 'PowerShell-*-win-x64.msi' } | Select-Object -First 1",
            "      $ZipAsset = $Rel.assets | Where-Object { $_.name -like 'PowerShell-*-win-x64.zip' } | Select-Object -First 1",
            "      if ($MsiAsset -and $MsiAsset.browser_download_url) {",
            "        $TmpMsi = 'C:\\Windows\\Temp\\PowerShell7-win-x64.msi'",
            "        Log ('Downloading ' + $MsiAsset.name + '...')",
            "        Invoke-WebRequest -Uri $MsiAsset.browser_download_url -OutFile $TmpMsi -UseBasicParsing -TimeoutSec 180",
            "        $p = Start-Process -FilePath 'msiexec.exe' -ArgumentList @('/i', $TmpMsi, '/qn', '/norestart', 'ADD_EXPLORER_CONTEXT_MENU_OPENPOWERSHELL=1', 'ADD_FILE_CONTEXT_MENU_RUNPOWERSHELL=1', 'ENABLE_PSREMOTING=1', 'REGISTER_MANIFEST=1', 'USE_MU=1', 'ENABLE_MU=1') -Wait -PassThru",
            "        Remove-Item $TmpMsi -Force -ErrorAction SilentlyContinue",
            "        if ($p.ExitCode -eq 0 -or $p.ExitCode -eq 3010) { $SysDone = $true; Log ('Installed PowerShell 7 MSI (exit ' + $p.ExitCode + ').') }",
            "        else { Log ('PowerShell 7 MSI exit code: ' + $p.ExitCode) }",
            "      } elseif ($ZipAsset -and $ZipAsset.browser_download_url) {",
            "        $TmpZip = 'C:\\Windows\\Temp\\PowerShell7-win-x64.zip'",
            "        Log ('Downloading ' + $ZipAsset.name + ' (PowerShell 7.7+ system ZIP)...')",
            "        Invoke-WebRequest -Uri $ZipAsset.browser_download_url -OutFile $TmpZip -UseBasicParsing -TimeoutSec 180",
            "        New-Item -ItemType Directory -Force -Path $PwshDir | Out-Null",
            "        Expand-Archive -Path $TmpZip -DestinationPath $PwshDir -Force",
            "        Remove-Item $TmpZip -Force -ErrorAction SilentlyContinue",
            "        if (Test-Path $PwshExe) {",
            "          $curPath = [Environment]::GetEnvironmentVariable('Path', 'Machine')",
            "          if ($curPath -notlike ('*' + $PwshDir + '*')) {",
            "            [Environment]::SetEnvironmentVariable('Path', ($curPath.TrimEnd(';') + ';' + $PwshDir), 'Machine')",
            "          }",
            "          $SysDone = $true",
            "          Log ('Installed PowerShell 7 system-wide -> ' + $PwshExe)",
            "        }",
            "      }",
            "    } catch {",
            "      Log ('GitHub PowerShell 7 install failed, trying winget machine scope: ' + $_.Exception.Message)",
            "    }",
            "    if (-not $SysDone) {",
            "      $Wg = Get-Command winget -ErrorAction SilentlyContinue",
            "      if ($Wg) {",
            "        & winget install --id Microsoft.PowerShell --source winget --scope machine --exact --silent --accept-package-agreements --accept-source-agreements 2>&1 | Tee-Object -FilePath $Log -Append | Out-Null",
            "      }",
            "    }",
            "  }",
            "} catch {",
            "  Log ('PowerShell 7 install error: ' + $_.Exception.Message)",
            "}",
        ]
    if do_ssh:
        lines += [
            "# Install & configure OpenSSH Server (Win32-OpenSSH GitHub release, FoD fallback) + fleet SSH key(s)",
            "Log 'Configuring OpenSSH Server (sshd)...'",
            "try {",
            "  $SshdSvc = Get-Service -Name sshd -ErrorAction SilentlyContinue",
            "  if (-not $SshdSvc) {",
            "    try {",
            "      [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12",
            "      $Rel = Invoke-RestMethod 'https://api.github.com/repos/PowerShell/Win32-OpenSSH/releases/latest' -TimeoutSec 20",
            "      $Asset = $Rel.assets | Where-Object { $_.name -eq 'OpenSSH-Win64.zip' } | Select-Object -First 1",
            "      $ZipUrl = if ($Asset) { $Asset.browser_download_url } else { 'https://github.com/PowerShell/Win32-OpenSSH/releases/latest/download/OpenSSH-Win64.zip' }",
            "      $TmpZip = 'C:\\Windows\\Temp\\OpenSSH-Win64.zip'",
            "      $TmpDir = 'C:\\Windows\\Temp\\OpenSSH-Extract'",
            "      Invoke-WebRequest -Uri $ZipUrl -OutFile $TmpZip -UseBasicParsing -TimeoutSec 60",
            "      if (Test-Path $TmpDir) { Remove-Item $TmpDir -Recurse -Force }",
            "      Expand-Archive -Path $TmpZip -DestinationPath $TmpDir -Force",
            "      $Inner = Get-ChildItem $TmpDir -Directory | Select-Object -First 1",
            "      $SshDst = 'C:\\Program Files\\OpenSSH'",
            "      New-Item -ItemType Directory -Force -Path $SshDst | Out-Null",
            "      Copy-Item -Path (Join-Path $Inner.FullName '*') -Destination $SshDst -Recurse -Force",
            "      & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $SshDst 'install-sshd.ps1') | Out-Null",
            "      Remove-Item $TmpZip, $TmpDir -Recurse -Force -ErrorAction SilentlyContinue",
            "      Log 'Installed Win32-OpenSSH from GitHub.'",
            "    } catch {",
            "      Log ('Win32-OpenSSH GitHub install failed, trying Windows FoD: ' + $_.Exception.Message)",
            "      Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0 -ErrorAction SilentlyContinue | Out-Null",
            "    }",
            "  }",
            "  Set-Service -Name sshd -StartupType Automatic -ErrorAction SilentlyContinue",
            "  Start-Service -Name sshd -ErrorAction SilentlyContinue",
            "  New-ItemProperty -Path 'HKLM:\\SOFTWARE\\OpenSSH' -Name DefaultShell -Value 'C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe' -PropertyType String -Force -ErrorAction SilentlyContinue | Out-Null",
            "  New-NetFirewallRule -Name 'WipeBench-OpenSSH-In' -DisplayName 'OpenSSH Server (sshd)' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 -Profile Any -ErrorAction SilentlyContinue | Out-Null",
        ]
        if pub_lines:
            lines += [
                "  $PubKey = " + _ps_sq(pub),
                "  $KeyPath = 'C:\\ProgramData\\ssh\\administrators_authorized_keys'",
                "  New-Item -ItemType Directory -Force -Path 'C:\\ProgramData\\ssh' | Out-Null",
                "  [IO.File]::WriteAllText($KeyPath, $PubKey + \"`r`n\", [Text.UTF8Encoding]::new($false))",
                "  & icacls $KeyPath /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null",
                f"  Log 'Installed {len(pub_lines)} authorized SSH key(s) -> administrators_authorized_keys.'",
            ]
        lines += [
            "  Log 'OpenSSH Server configured OK.'",
            "} catch {",
            "  Log ('OpenSSH setup error: ' + $_.Exception.Message)",
            "}",
        ]
    if cps:
        lines += [
            "# Custom PowerShell commands",
            "Log 'Running custom PowerShell commands...'",
            "try {",
            cps.replace("\r\n", "\n").replace("\n", "\r\n"),
            "} catch {",
            "  Log ('Custom PS error: ' + $_.Exception.Message)",
            "}",
        ]
    lines.append("Log '=== Install-Apps finished ==='")
    return "\r\n".join(lines) + "\r\n"


def _build_stage_provisioning_ps1():
    """WinPE-compatible staging helper (matches DellCleaner.ps1 Invoke-CustomJohnStaging)."""
    return "\r\n".join([
        "param(",
        "  [Parameter(Mandatory=$true)][string]$SourceDir,",
        "  [string]$TargetRoot = 'C:'",
        ")",
        "$ErrorActionPreference = 'Stop'",
        "$ScriptsDst = Join-Path $TargetRoot 'Distrib\\Scripts'",
        "$WifiDst = Join-Path $TargetRoot 'Windows\\Setup\\Scripts\\Wifi'",
        "$PantherDst = Join-Path $TargetRoot 'Windows\\Panther'",
        "New-Item -ItemType Directory -Force -Path $ScriptsDst, $WifiDst, $PantherDst | Out-Null",
        "foreach ($f in @('Bootstrap.ps1', 'Install-Apps.ps1')) {",
        "  $src = Join-Path $SourceDir $f",
        "  if (Test-Path $src) { Copy-Item -Force $src (Join-Path $ScriptsDst $f) }",
        "}",
        "$WifiSrc = Join-Path $SourceDir 'Wifi'",
        "if (Test-Path $WifiSrc) {",
        "  Get-ChildItem -Path $WifiSrc -Filter '*.xml' | ForEach-Object {",
        "    Copy-Item -Force $_.FullName (Join-Path $WifiDst $_.Name)",
        "  }",
        "}",
        "$UnattendSrc = Join-Path $SourceDir 'unattend.xml'",
        "if (Test-Path $UnattendSrc) {",
        "  Copy-Item -Force $UnattendSrc (Join-Path $PantherDst 'Unattend.xml')",
        "}",
        "exit 0",
    ]) + "\r\n"


def _build_unattend_xml(cfg):
    tz = _ascii(cfg.get("timezone") or "Eastern Standard Time").strip() or "Eastern Standard Time"
    cname = re.sub(r"[^A-Za-z0-9\-]", "", _ascii(cfg.get("computer_name") or ""))[:15]
    skip_oobe = bool(cfg.get("skip_oobe", True))
    local_user = re.sub(r"[^A-Za-z0-9._\-]", "", _ascii(cfg.get("local_user") or ""))[:20]
    local_pass = _ascii(cfg.get("local_pass") or "")
    has_bootstrap = bool(
        _ascii(cfg.get("script_url")).strip()
        or cfg.get("winget_apps")
        or bool(cfg.get("install_pwsh7"))
        or bool(cfg.get("install_openssh"))
        or _ascii(cfg.get("ssh_pubkey")).strip()
        or _ascii(cfg.get("custom_ps")).strip()
        or _ascii(cfg.get("wifi_ssid")).strip()
        or any(_clean_win_key(v) for v in (cfg.get("product_keys") or {}).values())
    )

    comp_xml = f"      <ComputerName>{xml_esc(cname)}</ComputerName>\n" if cname else "      <ComputerName>*</ComputerName>\n"

    oobe_xml = ""
    if skip_oobe or local_user or has_bootstrap:
        oobe_parts = []
        oobe_parts.append(
            "    <component name=\"Microsoft-Windows-Shell-Setup\" processorArchitecture=\"amd64\" "
            "publicKeyToken=\"31bf3856ad364e35\" language=\"neutral\" versionScope=\"nonSxS\" "
            "xmlns:wcm=\"http://schemas.microsoft.com/WMIConfig/2002/State\">"
        )
        if skip_oobe:
            oobe_parts.append(
                "      <OOBE>\n"
                "        <HideEULAPage>true</HideEULAPage>\n"
                "        <HideLocalAccountScreen>true</HideLocalAccountScreen>\n"
                "        <HideOEMRegistrationScreen>true</HideOEMRegistrationScreen>\n"
                "        <HideOnlineAccountScreens>true</HideOnlineAccountScreens>\n"
                "        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>\n"
                "        <ProtectYourPC>3</ProtectYourPC>\n"
                "      </OOBE>"
            )
        if local_user:
            pw_xml = (
                f"            <Password><Value>{xml_esc(local_pass)}</Value><PlainText>true</PlainText></Password>\n"
                if local_pass else
                "            <Password><Value></Value><PlainText>true</PlainText></Password>\n"
            )
            oobe_parts.append(
                "      <UserAccounts>\n"
                "        <LocalAccounts>\n"
                "          <LocalAccount wcm:action=\"add\">\n"
                f"{pw_xml}"
                f"            <Name>{xml_esc(local_user)}</Name>\n"
                f"            <DisplayName>{xml_esc(local_user)}</DisplayName>\n"
                "            <Group>Administrators</Group>\n"
                "          </LocalAccount>\n"
                "        </LocalAccounts>\n"
                "      </UserAccounts>\n"
                "      <AutoLogon>\n"
                "        <Enabled>true</Enabled>\n"
                "        <LogonCount>1</LogonCount>\n"
                f"        <Username>{xml_esc(local_user)}</Username>\n"
                f"        <Password><Value>{xml_esc(local_pass)}</Value><PlainText>true</PlainText></Password>\n"
                "      </AutoLogon>"
            )
        if has_bootstrap:
            oobe_parts.append(
                "      <FirstLogonCommands>\n"
                "        <SynchronousCommand wcm:action=\"add\">\n"
                "          <Order>1</Order>\n"
                "          <Description>WipeBench Custom Payload Bootstrap</Description>\n"
                "          <CommandLine>powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\Distrib\\Scripts\\Bootstrap.ps1</CommandLine>\n"
                "        </SynchronousCommand>\n"
                "      </FirstLogonCommands>"
            )
        oobe_parts.append("    </component>")
        oobe_xml = "\n  <settings pass=\"oobeSystem\">\n" + "\n".join(oobe_parts) + "\n  </settings>\n"

    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<unattend xmlns="urn:schemas-microsoft-com:unattend">\n'
        '  <settings pass="specialize">\n'
        '    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" '
        'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">\n'
        f'{comp_xml}'
        f'      <TimeZone>{xml_esc(tz)}</TimeZone>\n'
        '    </component>\n'
        '    <component name="Microsoft-Windows-Deployment" processorArchitecture="amd64" '
        'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS" '
        'xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">\n'
        '      <RunSynchronous>\n'
        '        <RunSynchronousCommand wcm:action="add">\n'
        '          <Order>1</Order>\n'
        '          <Description>WipeBench Driver Install (pnputil)</Description>\n'
        '          <Path>cmd /c C:\\Windows\\Setup\\Scripts\\InstallDrivers.cmd</Path>\n'
        '        </RunSynchronousCommand>\n'
        '      </RunSynchronous>\n'
        '    </component>\n'
        '  </settings>'
        f'{oobe_xml}'
        '</unattend>\n'
    )


_MANAGED_FILES_LOWER = {
    "payload-meta.json",
    "bootstrap.ps1",
    "install-apps.ps1",
    "stage-provisioning.ps1",
    "unattend.xml",
    "autounattend.xml",
    "scripts/bootstrap.ps1",
    "scripts/install-apps.ps1",
}


def _rel_in_archive(member_name):
    """Strip leading ./ and top-level CustomJohn/ (or Custom*/) folder from a tar member path."""
    s = (member_name or "").replace("\\", "/").lstrip("/")
    while s.startswith("./"):
        s = s[2:]
    s = s.rstrip("/")
    if not s:
        return ""
    parts = s.split("/", 1)
    if parts[0].lower() in ("customjohn", "custompayload", "custom"):
        return parts[1] if len(parts) > 1 else ""
    return s


def _is_managed_rel(rel_path):
    r = (rel_path or "").strip("/").lower()
    if not r:
        return True
    if r in _MANAGED_FILES_LOWER:
        return True
    if r == "wifi" or (r.startswith("wifi/") and r.endswith(".xml")):
        return True
    return False


@contextmanager
def _open_decrypted_stream(enc_path, passphrase):
    """Stream-decrypt an OpenSSL AES-256-CBC (PBKDF2-SHA256 200k) file without writing plaintext to disk."""
    openssl = shutil.which("openssl") or ("/usr/bin/openssl" if not IS_WINDOWS else None)
    env = os.environ.copy()
    env["WB_CUSTOM_PASS"] = passphrase or ""
    if openssl and os.path.isfile(openssl):
        proc = subprocess.Popen(
            [openssl, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-pass", "env:WB_CUSTOM_PASS", "-in", enc_path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
    elif IS_WINDOWS:
        env["WB_DEC_IN"] = enc_path
        ps_dec = (
            "$ErrorActionPreference='Stop';"
            "$fs=[IO.File]::OpenRead($env:WB_DEC_IN);"
            "$hdr=New-Object byte[] 16; if($fs.Read($hdr,0,16) -ne 16){ throw 'Truncated' };"
            "$salt=New-Object byte[] 8; [Array]::Copy($hdr,8,$salt,0,8);"
            "$kdf=New-Object Security.Cryptography.Rfc2898DeriveBytes([Text.Encoding]::UTF8.GetBytes($env:WB_CUSTOM_PASS),$salt,200000,[Security.Cryptography.HashAlgorithmName]::SHA256);"
            "$kiv=$kdf.GetBytes(48); $kdf.Dispose();"
            "$aes=[Security.Cryptography.Aes]::Create(); $aes.Mode=[Security.Cryptography.CipherMode]::CBC; $aes.Padding=[Security.Cryptography.PaddingMode]::PKCS7;"
            "$k=New-Object byte[] 32; $iv=New-Object byte[] 16; [Array]::Copy($kiv,0,$k,0,32); [Array]::Copy($kiv,32,$iv,0,16);"
            "$aes.Key=$k; $aes.IV=$iv;"
            "$cs=New-Object Security.Cryptography.CryptoStream($fs,$aes.CreateDecryptor(),[Security.Cryptography.CryptoStreamMode]::Read);"
            "$out=[Console]::OpenStandardOutput();"
            "try { $cs.CopyTo($out); $out.Flush() } finally { $cs.Dispose(); $fs.Dispose(); $aes.Dispose() }"
        )
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-Command", ps_dec],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
    else:
        raise RuntimeError("openssl binary not found")
    try:
        yield proc.stdout
    finally:
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


@contextmanager
def _open_encrypted_sink(out_path, passphrase):
    """Stream-encrypt stdin into an OpenSSL AES-256-CBC (PBKDF2-SHA256 200k) file with zero plaintext on disk."""
    openssl = shutil.which("openssl") or ("/usr/bin/openssl" if not IS_WINDOWS else None)
    env = os.environ.copy()
    env["WB_CUSTOM_PASS"] = passphrase or ""
    if openssl and os.path.isfile(openssl):
        proc = subprocess.Popen(
            [openssl, "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt", "-pass", "env:WB_CUSTOM_PASS", "-out", out_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
    elif IS_WINDOWS:
        env["WB_ENC_OUT"] = out_path
        ps_enc = (
            "$ErrorActionPreference='Stop';"
            "$pw=[Text.Encoding]::UTF8.GetBytes($env:WB_CUSTOM_PASS);"
            "$salt=New-Object byte[] 8; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($salt);"
            "$kdf=New-Object Security.Cryptography.Rfc2898DeriveBytes($pw,$salt,200000,[Security.Cryptography.HashAlgorithmName]::SHA256);"
            "$kiv=$kdf.GetBytes(48); $kdf.Dispose();"
            "$aes=[Security.Cryptography.Aes]::Create(); $aes.Mode=[Security.Cryptography.CipherMode]::CBC; $aes.Padding=[Security.Cryptography.PaddingMode]::PKCS7;"
            "$k=New-Object byte[] 32; $iv=New-Object byte[] 16; [Array]::Copy($kiv,0,$k,0,32); [Array]::Copy($kiv,32,$iv,0,16);"
            "$aes.Key=$k; $aes.IV=$iv;"
            "$out=[IO.File]::Create($env:WB_ENC_OUT);"
            "try { $hdr=[Text.Encoding]::ASCII.GetBytes('Salted__'); $out.Write($hdr,0,8); $out.Write($salt,0,8);"
            "$cs=New-Object Security.Cryptography.CryptoStream($out,$aes.CreateEncryptor(),[Security.Cryptography.CryptoStreamMode]::Write);"
            "$in=[Console]::OpenStandardInput(); $in.CopyTo($cs);"
            "$cs.FlushFinalBlock(); $cs.Dispose() } finally { $out.Dispose(); $aes.Dispose() }"
        )
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-Command", ps_enc],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
    else:
        raise RuntimeError("openssl binary not found")
    try:
        yield proc.stdin
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        err = proc.stderr.read() if proc.stderr else b""
        if proc.stdout:
            proc.stdout.read()
        proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"Encryption failed: {(err or b'').decode('utf-8', 'replace').strip()[:160]}")
    except Exception:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass
        raise


def _xml_local(tag):
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parse_legacy_archive_texts(texts, payload_id="default", preserved_extras=None):
    """Best-effort parser converting externally-sealed CustomJohn XML/PS1 files into UI builder meta."""
    slug = slugify_payload_name(payload_id)
    meta = {
        "schema": 2,
        "payload_id": slug,
        "payload_name": "Default Custom Payload" if slug == "default" else payload_id,
        "wifi_ssid": "",
        "wifi_pass": "",
        "script_url": "",
        "winget_apps": [],
        "extra_winget_apps": "",
        "skip_oobe": True,
        "local_user": "",
        "local_pass": "",
        "computer_name": "",
        "timezone": "Eastern Standard Time",
        "install_pwsh7": False,
        "install_openssh": False,
        "ssh_pubkey": "",
        "product_keys": {"pro": "", "pro_ws": "", "home": "", "enterprise": "", "education": ""},
        "custom_ps": "",
        "preserved_extras": list(preserved_extras or []),
    }

    # 1. Parse unattend.xml / autounattend.xml
    for key in ("unattend.xml", "autounattend.xml"):
        raw = texts.get(key)
        if not raw:
            continue
        try:
            root = ET.fromstring(raw.lstrip("\ufeff").strip())
            for elem in root.iter():
                t = _xml_local(elem.tag)
                val = (elem.text or "").strip()
                if t == "timezone" and val:
                    meta["timezone"] = val
                elif t == "computername" and val and val != "*":
                    meta["computer_name"] = val[:15]
                elif t == "hideeulapage" and val:
                    meta["skip_oobe"] = (val.lower() == "true")
                elif t == "localaccount":
                    uname = ""
                    upass = ""
                    for ch in elem:
                        ct = _xml_local(ch.tag)
                        if ct == "name" and (ch.text or "").strip():
                            uname = ch.text.strip()
                        elif ct == "password":
                            for pch in ch:
                                if _xml_local(pch.tag) == "value" and pch.text:
                                    upass = pch.text
                    if uname and not meta["local_user"]:
                        meta["local_user"] = uname
                        if upass:
                            meta["local_pass"] = upass
                elif t == "autologon" and not meta["local_user"]:
                    for ch in elem:
                        ct = _xml_local(ch.tag)
                        if ct == "username" and (ch.text or "").strip():
                            meta["local_user"] = ch.text.strip()
                        elif ct == "password":
                            for pch in ch:
                                if _xml_local(pch.tag) == "value" and pch.text and not meta["local_pass"]:
                                    meta["local_pass"] = pch.text
                elif t == "productkey":
                    for ch in elem:
                        if _xml_local(ch.tag) == "key" and (ch.text or "").strip():
                            k = _clean_win_key(ch.text)
                            if k and not meta["product_keys"]["pro"]:
                                meta["product_keys"]["pro"] = k
        except Exception:
            pass
        break

    # 2. Parse Wi-Fi profile XML (under Wifi/*.xml or any WLANProfile XML)
    for rel, raw in texts.items():
        if not rel.endswith(".xml") or "wlanprofile" not in raw.lower():
            continue
        try:
            root = ET.fromstring(raw.lstrip("\ufeff").strip())
            ssid = ""
            wpass = ""
            for elem in root.iter():
                t = _xml_local(elem.tag)
                val = (elem.text or "").strip()
                if t == "ssid":
                    for ch in elem:
                        if _xml_local(ch.tag) == "name" and (ch.text or "").strip():
                            ssid = ch.text.strip()
                elif t == "name" and not ssid and val:
                    ssid = val
                elif t == "keymaterial" and val:
                    wpass = val
            if ssid:
                meta["wifi_ssid"] = ssid
                meta["wifi_pass"] = wpass
                break
        except Exception:
            pass

    # 3. Parse Bootstrap.ps1 for remote script URL
    boot_txt = texts.get("bootstrap.ps1") or texts.get("scripts/bootstrap.ps1") or ""
    if boot_txt:
        m = re.search(r"""(?:\$RemoteUrl|\$ScriptUrl|\$Url)\s*=\s*['"](https?://[^'"]+)['"]""", boot_txt, re.I)
        if not m:
            m = re.search(r"""(https?://raw\.githubusercontent\.com/[^\s'"]+\.ps1)""", boot_txt, re.I)
        if not m:
            m = re.search(r"""Invoke-WebRequest[^\r\n]*?-Uri\s+['"](https?://[^'"]+)['"]""", boot_txt, re.I)
        if m:
            meta["script_url"] = m.group(1).strip()

    # 4. Parse Install-Apps.ps1 for Winget IDs, OpenSSH, SSH keys, and EditionKeys
    apps_txt = texts.get("install-apps.ps1") or texts.get("scripts/install-apps.ps1") or ""
    if apps_txt:
        found_ids = []
        m_arr = re.search(r"\$Apps\s*=\s*@\(([^)]*)\)", apps_txt, re.I | re.S)
        if m_arr:
            for q in re.findall(r"""['"]([A-Za-z0-9][A-Za-z0-9.\-+_]+\.[A-Za-z0-9.\-+_]+)['"]""", m_arr.group(1)):
                if q not in found_ids:
                    found_ids.append(q)
        for q in re.findall(r"""winget\s+install[^\r\n]*?(?:--id|-e\s+--id)\s+['"]?([A-Za-z0-9][A-Za-z0-9.\-+_]+\.[A-Za-z0-9.\-+_]+)['"]?""", apps_txt, re.I):
            if q not in found_ids:
                found_ids.append(q)
        meta["winget_apps"] = found_ids

        if re.search(r"(Win32-OpenSSH|OpenSSH\.Server|install-sshd\.ps1|Set-Service[^\r\n]*sshd)", apps_txt, re.I):
            meta["install_openssh"] = True
        if re.search(r"(PowerShell-.*-win-x64\.msi|Microsoft\.PowerShell|Program Files\\PowerShell\\7)", apps_txt, re.I):
            meta["install_pwsh7"] = True

        ssh_keys = []
        for k in re.findall(r"(ssh-(?:ed25519|rsa|ecdsa-sha2-nistp\d+)\s+[A-Za-z0-9+/=]{24,}(?:\s+[A-Za-z0-9._@+\-]+)?)", apps_txt):
            k_clean = k.strip()
            if k_clean not in ssh_keys:
                ssh_keys.append(k_clean)
        if ssh_keys:
            meta["ssh_pubkey"] = "\n".join(ssh_keys)
            meta["install_openssh"] = True

        ed_lookup = {
            "professional": "pro",
            "professionalworkstation": "pro_ws",
            "core": "home",
            "enterprise": "enterprise",
            "education": "education",
        }
        for ed_name, pkey in re.findall(r"""['"](ProfessionalWorkstation|Professional|Core|Enterprise|Education)['"]\s*=\s*['"]([A-Za-z0-9\-]{10,29})['"]""", apps_txt, re.I):
            slot = ed_lookup.get(ed_name.lower())
            if slot and not meta["product_keys"][slot]:
                meta["product_keys"][slot] = _clean_win_key(pkey)

    return meta


def _add_bytes_to_tar(tf, arcname, data_bytes, mode=0o644):
    ti = tarfile.TarInfo(name=arcname)
    ti.size = len(data_bytes)
    ti.mode = mode
    ti.mtime = int(os.path.getmtime(__file__))
    tf.addfile(ti, io.BytesIO(data_bytes))


def build_encrypted_payload(
    cfg, passphrase, payload_name="", out_path=None, delete_plaintext=False,
    pay_dir=PAYLOAD_DIR, preserve_from_id="", preserve_passphrase="",
    rename_from_id="", keep_extras=True,
):
    """Build custom provisioning payload and stream-encrypt (AES-256) with zero plaintext on disk.

    If preserving from an existing sealed archive (e.g. CustomJohn with personal Drivers/),
    streams every non-UI-managed file/folder straight into the new encrypted archive losslessly
    when keep_extras=True. If rename_from_id points to a different file, removes the old archive
    only after the new archive is written and passphrase-verified.
    """
    pw = passphrase or ""
    if len(pw) < 4:
        raise RuntimeError("Passphrase must be at least 4 characters.")

    pname = _ascii(payload_name or cfg.get("payload_name") or "Default Custom Payload").strip() or "Default Custom Payload"
    if not out_path:
        out_path, slug = payload_path_for_id(pname, pay_dir=pay_dir)
    else:
        slug = slugify_payload_name(pname)

    # Locate optional source archive to preserve non-managed files (e.g. CustomJohn/Drivers/)
    src_preserve_path = ""
    src_preserve_pw = preserve_passphrase or pw
    if keep_extras:
        if preserve_from_id:
            pkind, ppath = sb._find_custom_payload(pay_dir, payload_id=preserve_from_id)
            if pkind == "encrypted" and os.path.isfile(ppath):
                src_preserve_path = ppath
        elif os.path.isfile(out_path):
            # Overwriting an existing archive with the same passphrase? Check if it decrypts so we never drop extras.
            try:
                sb.verify_custom_passphrase(src_preserve_pw, pay_dir=pay_dir, payload_id=slug)
                src_preserve_path = out_path
            except Exception:
                src_preserve_path = ""

    old_rename_path = ""
    old_rename_slug = ""
    if rename_from_id:
        rkind, rpath = sb._find_custom_payload(pay_dir, payload_id=rename_from_id)
        if rkind == "encrypted" and os.path.isfile(rpath) and os.path.abspath(rpath) != os.path.abspath(out_path):
            old_rename_path = rpath
            old_rename_slug = rename_from_id

    wifi_ssid = _ascii(cfg.get("wifi_ssid") or "").strip()
    wifi_pass = _ascii(cfg.get("wifi_pass") or "")
    script_url = _ascii(cfg.get("script_url") or "").strip()
    extra_raw = _ascii(cfg.get("extra_winget_apps") or "")
    extra_apps = [x.strip() for x in re.split(r"[\s,;]+", extra_raw) if x.strip()]
    winget_apps = list(dict.fromkeys([str(x).strip() for x in (cfg.get("winget_apps") or []) if str(x).strip()] + extra_apps))
    install_pwsh7 = bool(cfg.get("install_pwsh7", False))
    install_openssh = bool(cfg.get("install_openssh", False))
    ssh_pubkey = _ascii(cfg.get("ssh_pubkey") or "").strip()
    custom_ps = _ascii(cfg.get("custom_ps") or "")
    raw_keys = cfg.get("product_keys") or {}
    product_keys = {
        "pro": _clean_win_key(raw_keys.get("pro") or ""),
        "pro_ws": _clean_win_key(raw_keys.get("pro_ws") or ""),
        "home": _clean_win_key(raw_keys.get("home") or ""),
        "enterprise": _clean_win_key(raw_keys.get("enterprise") or ""),
        "education": _clean_win_key(raw_keys.get("education") or ""),
    }
    preserved_extras_hint = (cfg.get("preserved_extras") if isinstance(cfg.get("preserved_extras"), list) else []) if keep_extras else []

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp_enc = out_path + ".tmp"
    preserved_files = 0
    preserved_bytes = 0
    try:
        # Save builder config FIRST inside encrypted archive so future unlocks read it in <200ms
        meta = {
            "schema": 2,
            "payload_id": slug,
            "payload_name": pname,
            "wifi_ssid": wifi_ssid,
            "wifi_pass": wifi_pass,
            "script_url": script_url,
            "winget_apps": winget_apps,
            "extra_winget_apps": extra_raw.strip(),
            "skip_oobe": bool(cfg.get("skip_oobe", True)),
            "local_user": _ascii(cfg.get("local_user") or "").strip(),
            "local_pass": _ascii(cfg.get("local_pass") or ""),
            "computer_name": _ascii(cfg.get("computer_name") or "").strip(),
            "timezone": _ascii(cfg.get("timezone") or "Eastern Standard Time").strip(),
            "install_pwsh7": install_pwsh7,
            "install_openssh": install_openssh or bool(ssh_pubkey),
            "ssh_pubkey": ssh_pubkey,
            "product_keys": product_keys,
            "custom_ps": custom_ps,
            "preserved_extras": preserved_extras_hint,
        }

        # Use fast gzip level 1 when streaming huge pre-compressed driver archives (>50 MB)
        comp_lvl = 1 if (src_preserve_path and os.path.getsize(src_preserve_path) > 50 * 1024 * 1024) else 6

        with _open_encrypted_sink(tmp_enc, pw) as enc_stdin:
            with tarfile.open(fileobj=enc_stdin, mode="w|gz", compresslevel=comp_lvl) as out_tf:
                # 1. Write payload-meta.json FIRST for instant future unlock
                _add_bytes_to_tar(out_tf, f"{ARCHIVE_FOLDER}/payload-meta.json", json.dumps(meta, indent=2).encode("utf-8"))

                # 2. Write UI-managed provisioning files
                if wifi_ssid:
                    safe_w = re.sub(r"[^A-Za-z0-9._\-]+", "_", wifi_ssid).strip("_") or "wifi"
                    _add_bytes_to_tar(out_tf, f"{ARCHIVE_FOLDER}/Wifi/{safe_w}.xml", _build_wifi_xml(wifi_ssid, wifi_pass).encode("utf-8"))

                _add_bytes_to_tar(out_tf, f"{ARCHIVE_FOLDER}/Bootstrap.ps1", _build_bootstrap_ps1(script_url, wifi_ssid).encode("ascii"))
                _add_bytes_to_tar(
                    out_tf,
                    f"{ARCHIVE_FOLDER}/Install-Apps.ps1",
                    _build_install_apps_ps1(
                        winget_apps, ssh_pubkey, custom_ps,
                        product_keys=product_keys, install_openssh=install_openssh,
                        install_pwsh7=install_pwsh7,
                    ).encode("ascii"),
                )
                _add_bytes_to_tar(out_tf, f"{ARCHIVE_FOLDER}/Stage-Provisioning.ps1", _build_stage_provisioning_ps1().encode("ascii"))
                _add_bytes_to_tar(out_tf, f"{ARCHIVE_FOLDER}/unattend.xml", _build_unattend_xml(meta).encode("utf-8"))

                # 3. Stream-copy any non-managed files/folders (e.g. CustomJohn/Drivers/PRIME_X570-PRO)
                if src_preserve_path:
                    with _open_decrypted_stream(src_preserve_path, src_preserve_pw) as dec_stdout:
                        with tarfile.open(fileobj=dec_stdout, mode="r|gz") as in_tf:
                            for member in in_tf:
                                rel = _rel_in_archive(member.name)
                                if not rel or _is_managed_rel(rel):
                                    continue
                                new_ti = tarfile.TarInfo(name=f"{ARCHIVE_FOLDER}/{rel}")
                                new_ti.type = member.type
                                new_ti.mode = member.mode
                                new_ti.mtime = member.mtime
                                new_ti.size = member.size if member.isfile() else 0
                                new_ti.linkname = member.linkname
                                if member.isfile():
                                    fobj = in_tf.extractfile(member)
                                    out_tf.addfile(new_ti, fobj)
                                    preserved_files += 1
                                    preserved_bytes += member.size
                                else:
                                    out_tf.addfile(new_ti)

        if not IS_WINDOWS:
            os.chmod(tmp_enc, 0o600)
        os.replace(tmp_enc, out_path)
        sb.verify_custom_passphrase(pw, pay_dir=pay_dir, payload_id=slug)

        # Persist exact display label and clean up old file if renamed
        renamed_from = ""
        if old_rename_path and os.path.isfile(old_rename_path):
            try:
                os.remove(old_rename_path)
                renamed_from = old_rename_slug
            except OSError:
                pass
        _update_payload_name_map(pay_dir, set_slug=slug, set_name=pname, remove_slug=renamed_from or None)

        if delete_plaintext:
            plain = os.path.join(pay_dir, ARCHIVE_FOLDER)
            if os.path.isdir(plain):
                shutil.rmtree(plain, ignore_errors=True)

        return {
            "ok": True,
            "payload_id": slug,
            "payload_name": meta["payload_name"],
            "renamed_from": renamed_from,
            "path": out_path,
            "size_kb": round(os.path.getsize(out_path) / 1024.0, 1),
            "size_mb": round(os.path.getsize(out_path) / (1024.0 * 1024.0), 2),
            "wifi_ssid": wifi_ssid,
            "script_url": script_url,
            "winget_count": len(winget_apps),
            "install_pwsh7": meta["install_pwsh7"],
            "install_openssh": meta["install_openssh"],
            "preserved_files": preserved_files,
            "preserved_mb": round(preserved_bytes / (1024.0 * 1024.0), 1),
        }
    finally:
        if os.path.exists(tmp_enc):
            try:
                os.remove(tmp_enc)
            except OSError:
                pass


def load_encrypted_payload_meta(passphrase, payload_id="", pay_dir=PAYLOAD_DIR):
    """Decrypt payload metadata in memory so the UI can edit BOTH UI-built and externally-sealed archives (e.g. CustomJohn)."""
    sb.verify_custom_passphrase(passphrase, pay_dir=pay_dir, payload_id=payload_id)
    kind, path = sb._find_custom_payload(pay_dir, payload_id=payload_id)
    if kind != "encrypted":
        raise RuntimeError("No encrypted custom payload found.")

    texts = {}
    extra_buckets = {}
    extra_total_bytes = 0
    with _open_decrypted_stream(path, passphrase) as dec_stdout:
        with tarfile.open(fileobj=dec_stdout, mode="r|gz") as tf:
            for member in tf:
                rel = _rel_in_archive(member.name)
                if not rel:
                    continue
                rl = rel.lower()
                # Fast path: UI-built archives store payload-meta.json FIRST
                if rl == "payload-meta.json" and member.isfile() and member.size <= 512 * 1024:
                    raw = tf.extractfile(member).read().decode("utf-8", "replace")
                    meta = json.loads(raw)
                    extras = meta.get("preserved_extras") or []
                    return {
                        "ok": True,
                        "meta": meta,
                        "imported_legacy": False,
                        "preserved_extras": extras,
                        "extra_total_mb": round(sum(e.get("mb", 0) for e in extras if isinstance(e, dict)), 1),
                    }
                # Collect small text files for legacy CustomJohn auto-import
                if member.isfile():
                    if _is_managed_rel(rel):
                        if member.size <= 512 * 1024 and rl.endswith((".xml", ".ps1", ".txt", ".json")):
                            fobj = tf.extractfile(member)
                            if fobj:
                                texts[rl] = fobj.read().decode("utf-8-sig", "replace")
                    else:
                        top = rel.split("/", 1)[0] + ("/" if "/" in rel else "")
                        b = extra_buckets.setdefault(top, {"name": top, "files": 0, "bytes": 0})
                        b["files"] += 1
                        b["bytes"] += member.size
                        extra_total_bytes += member.size

    preserved_extras = [
        {"name": v["name"], "files": v["files"], "mb": round(v["bytes"] / (1024.0 * 1024.0), 1)}
        for v in sorted(extra_buckets.values(), key=lambda x: -x["bytes"])
    ]
    meta = _parse_legacy_archive_texts(texts, payload_id=payload_id or "default", preserved_extras=preserved_extras)
    return {
        "ok": True,
        "meta": meta,
        "imported_legacy": True,
        "preserved_extras": preserved_extras,
        "extra_total_mb": round(extra_total_bytes / (1024.0 * 1024.0), 1),
    }


def export_enc_to_usb(part_dev, payload_id="", pay_dir=PAYLOAD_DIR):
    """Copy sealed custom payload .enc onto a removable USB drive cleanly."""
    kind, src = sb._find_custom_payload(pay_dir, payload_id=payload_id)
    if kind != "encrypted":
        raise RuntimeError("No encrypted custom payload found on this Kiosk to export.")
    enc_fname = os.path.basename(src)
    targets = {t["path"]: t for t in ue.list_usb_targets()}
    if part_dev not in targets:
        raise RuntimeError(f"USB partition {part_dev} not found or not eligible.")
    if IS_WINDOWS:
        dst = os.path.join(targets[part_dev]["mountpoint"], enc_fname)
        shutil.copy2(src, dst)
        return {"ok": True, "dest": dst, "filename": enc_fname, "size_mb": round(os.path.getsize(src) / (1024 * 1024), 2)}
    mnt = tempfile.mkdtemp(prefix="wb-enc-exp-")
    try:
        fstype = (targets[part_dev].get("fstype") or "").lower()
        if fstype == "ntfs":
            subprocess.run(["mount", "-t", "ntfs-3g", part_dev, mnt], check=True)
        else:
            subprocess.run(["mount", part_dev, mnt], check=True)
        dst = os.path.join(mnt, enc_fname)
        shutil.copy2(src, dst)
        subprocess.run(["sync"], check=False)
        return {"ok": True, "dest": dst, "filename": enc_fname, "size_mb": round(os.path.getsize(src) / (1024 * 1024), 2)}
    finally:
        subprocess.run(["umount", mnt], check=False)
        shutil.rmtree(mnt, ignore_errors=True)


def import_enc_from_usb(part_dev, pay_dir=PAYLOAD_DIR):
    """Import CustomPayload.tar.gz.enc (or CustomJohn.tar.gz.enc) from a removable USB drive."""
    targets = {t["path"]: t for t in ue.list_usb_targets()}
    if part_dev not in targets:
        raise RuntimeError(f"USB partition {part_dev} not found or not eligible.")
    os.makedirs(pay_dir, exist_ok=True)
    if IS_WINDOWS:
        mnt = targets[part_dev]["mountpoint"]
        found = ""
        for name in ("CustomPayload.tar.gz.enc", "CustomJohn.tar.gz.enc"):
            cand = os.path.join(mnt, name)
            if os.path.isfile(cand):
                found = cand
                break
        if not found:
            raise RuntimeError("No CustomPayload.tar.gz.enc found in root of that USB drive.")
        dst = os.path.join(pay_dir, "CustomPayload.tar.gz.enc")
        shutil.copy2(found, dst)
        return {"ok": True, "src": os.path.basename(found), "size_mb": round(os.path.getsize(dst) / (1024 * 1024), 2)}
    mnt = tempfile.mkdtemp(prefix="wb-enc-imp-")
    try:
        fstype = (targets[part_dev].get("fstype") or "").lower()
        if fstype == "ntfs":
            subprocess.run(["mount", "-t", "ntfs-3g", "-o", "ro", part_dev, mnt], check=True)
        else:
            subprocess.run(["mount", "-o", "ro", part_dev, mnt], check=True)
        found = ""
        for name in ("CustomPayload.tar.gz.enc", "CustomJohn.tar.gz.enc"):
            cand = os.path.join(mnt, name)
            if os.path.isfile(cand):
                found = cand
                break
        if not found:
            raise RuntimeError("No CustomPayload.tar.gz.enc found in root of that USB drive.")
        dst = os.path.join(pay_dir, "CustomPayload.tar.gz.enc")
        tmp = dst + ".tmp"
        shutil.copy2(found, tmp)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
        subprocess.run(["sync"], check=False)
        return {"ok": True, "src": os.path.basename(found), "size_mb": round(os.path.getsize(dst) / (1024 * 1024), 2)}
    finally:
        subprocess.run(["umount", mnt], check=False)
        shutil.rmtree(mnt, ignore_errors=True)
