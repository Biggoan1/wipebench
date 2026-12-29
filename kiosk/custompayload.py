#!/usr/bin/env python3
"""custompayload.py - AES-256 encrypted Windows Custom Payload builder & USB transfer helper.

Generates a pure-ASCII PowerShell 5.1 + Windows 11 Unattend.xml provisioning bundle
inside an AES-256-CBC (PBKDF2 200k) encrypted archive at:
  /srv/wipebench/images/payload/CustomPayload.tar.gz.enc

Zero plaintext is ever written to the Kiosk SSD (built in RAM/tmp, encrypted, verified, deleted).
Archive root folder is `CustomJohn/` for full backward compatibility with both legacy WinPE
`DellCleaner.ps1` and WipeBench 2.0 pure-Linux `winreimage.py`.
"""
import json, os, re, shutil, subprocess, sys, tempfile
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
    if not s or s in ("default", "custompayload", "customjohn"):
        return "default"
    return s[:48]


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


def _build_install_apps_ps1(winget_ids, ssh_pubkey, custom_ps, product_keys=None, install_openssh=False):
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


def build_encrypted_payload(cfg, passphrase, payload_name="", out_path=None, delete_plaintext=False, pay_dir=PAYLOAD_DIR):
    """Build custom provisioning payload in a temp dir, AES-256 encrypt to out_path, verify, and wipe temp dir."""
    pw = passphrase or ""
    if len(pw) < 4:
        raise RuntimeError("Passphrase must be at least 4 characters.")

    pname = _ascii(payload_name or cfg.get("payload_name") or "default").strip() or "default"
    if not out_path:
        out_path, slug = payload_path_for_id(pname, pay_dir=pay_dir)
    else:
        slug = slugify_payload_name(pname)

    wifi_ssid = _ascii(cfg.get("wifi_ssid") or "").strip()
    wifi_pass = _ascii(cfg.get("wifi_pass") or "")
    script_url = _ascii(cfg.get("script_url") or "").strip()
    extra_raw = _ascii(cfg.get("extra_winget_apps") or "")
    extra_apps = [x.strip() for x in re.split(r"[\s,;]+", extra_raw) if x.strip()]
    winget_apps = list(dict.fromkeys([str(x).strip() for x in (cfg.get("winget_apps") or []) if str(x).strip()] + extra_apps))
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

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="wb-custom-build-")
    tmp_enc = out_path + ".tmp"
    try:
        root = os.path.join(tmp_dir, ARCHIVE_FOLDER)
        os.makedirs(root, exist_ok=True)

        # Save builder config inside encrypted archive so user can unlock & re-edit later
        meta = {
            "schema": 2,
            "payload_id": slug,
            "payload_name": pname if slug != "default" else "Default Custom Payload",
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
            "install_openssh": install_openssh or bool(ssh_pubkey),
            "ssh_pubkey": ssh_pubkey,
            "product_keys": product_keys,
            "custom_ps": custom_ps,
        }
        with open(os.path.join(root, "payload-meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

        if wifi_ssid:
            wdir = os.path.join(root, "Wifi")
            os.makedirs(wdir, exist_ok=True)
            safe_w = re.sub(r"[^A-Za-z0-9._\-]+", "_", wifi_ssid).strip("_") or "wifi"
            with open(os.path.join(wdir, f"{safe_w}.xml"), "w", encoding="utf-8", newline="\r\n") as f:
                f.write(_build_wifi_xml(wifi_ssid, wifi_pass))

        with open(os.path.join(root, "Bootstrap.ps1"), "w", encoding="ascii") as f:
            f.write(_build_bootstrap_ps1(script_url, wifi_ssid))

        with open(os.path.join(root, "Install-Apps.ps1"), "w", encoding="ascii") as f:
            f.write(_build_install_apps_ps1(
                winget_apps, ssh_pubkey, custom_ps,
                product_keys=product_keys, install_openssh=install_openssh,
            ))

        with open(os.path.join(root, "Stage-Provisioning.ps1"), "w", encoding="ascii") as f:
            f.write(_build_stage_provisioning_ps1())

        with open(os.path.join(root, "unattend.xml"), "w", encoding="utf-8") as f:
            f.write(_build_unattend_xml(meta))

        openssl = shutil.which("openssl") or ("/usr/bin/openssl" if not IS_WINDOWS else None)
        env = os.environ.copy()
        env["WB_CUSTOM_PASS"] = pw
        if openssl and os.path.isfile(openssl):
            p1 = subprocess.Popen(
                ["tar", "-C", tmp_dir, "-czf", "-", ARCHIVE_FOLDER],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            p2 = subprocess.Popen(
                [openssl, "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt", "-pass", "env:WB_CUSTOM_PASS", "-out", tmp_enc],
                stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            p1.stdout.close()
            _, err2 = p2.communicate()
            _, err1 = p1.communicate()
            if p1.returncode != 0 or p2.returncode != 0:
                detail = (err2 or err1 or b"").decode("utf-8", "replace").strip()[:160]
                raise RuntimeError(f"Encryption failed: {detail}")
        elif IS_WINDOWS:
            # Pure built-in Windows tar.exe + .NET AES-256-CBC PBKDF2-SHA256 200k (100% OpenSSL Salted__ compatible)
            tar_gz = os.path.join(tmp_dir, "payload.tar.gz")
            subprocess.run(["tar.exe", "-C", tmp_dir, "-czf", tar_gz, ARCHIVE_FOLDER], check=True)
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
                "$in=[IO.File]::OpenRead($env:WB_ENC_IN); try { $in.CopyTo($cs) } finally { $in.Dispose() };"
                "$cs.FlushFinalBlock(); $cs.Dispose() } finally { $out.Dispose(); $aes.Dispose() }"
            )
            env["WB_ENC_IN"] = tar_gz
            env["WB_ENC_OUT"] = tmp_enc
            r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps_enc], capture_output=True, text=True, env=env)
            if r.returncode != 0:
                raise RuntimeError(f"Windows .NET encryption failed: {(r.stderr or r.stdout).strip()[:160]}")
        else:
            raise RuntimeError("openssl binary not found")

        if not IS_WINDOWS:
            os.chmod(tmp_enc, 0o600)
        os.replace(tmp_enc, out_path)
        sb.verify_custom_passphrase(pw, pay_dir=pay_dir, payload_id=slug)

        if delete_plaintext:
            plain = os.path.join(pay_dir, ARCHIVE_FOLDER)
            if os.path.isdir(plain):
                shutil.rmtree(plain, ignore_errors=True)

        return {
            "ok": True,
            "payload_id": slug,
            "payload_name": meta["payload_name"],
            "path": out_path,
            "size_kb": round(os.path.getsize(out_path) / 1024.0, 1),
            "wifi_ssid": wifi_ssid,
            "script_url": script_url,
            "winget_count": len(winget_apps),
            "install_openssh": meta["install_openssh"],
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if os.path.exists(tmp_enc):
            try:
                os.remove(tmp_enc)
            except OSError:
                pass


def load_encrypted_payload_meta(passphrase, payload_id="", pay_dir=PAYLOAD_DIR):
    """Decrypt ONLY payload-meta.json in memory so the UI can pre-fill an existing sealed payload."""
    sb.verify_custom_passphrase(passphrase, pay_dir=pay_dir, payload_id=payload_id)
    kind, path = sb._find_custom_payload(pay_dir, payload_id=payload_id)
    if kind != "encrypted":
        raise RuntimeError("No encrypted custom payload found.")
    openssl = shutil.which("openssl") or ("/usr/bin/openssl" if not IS_WINDOWS else None)
    env = os.environ.copy()
    env["WB_CUSTOM_PASS"] = passphrase
    if openssl and os.path.isfile(openssl):
        p1 = subprocess.Popen(
            [openssl, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-pass", "env:WB_CUSTOM_PASS", "-in", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
        p2 = subprocess.Popen(
            ["tar", "-xOzf", "-", f"{ARCHIVE_FOLDER}/payload-meta.json"],
            stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        p1.stdout.close()
        out, _ = p2.communicate(timeout=30)
        try:
            p1.terminate()
        except Exception:
            pass
        p1.wait(timeout=5)
        if p2.returncode != 0 or not out:
            raise RuntimeError("Passphrase valid, but this archive was sealed outside the UI Builder (no payload-meta.json to load).")
        return {"ok": True, "meta": json.loads(out.decode("utf-8"))}

    # Windows .NET fallback: decrypt stream into tar.exe -xOzf -
    tmp_gz = tempfile.mktemp(prefix="wb-meta-", suffix=".tar.gz")
    try:
        ps_dec = (
            "$ErrorActionPreference='Stop';"
            "$fs=[IO.File]::OpenRead($env:WB_DEC_IN); $hdr=New-Object byte[] 16; $null=$fs.Read($hdr,0,16);"
            "$salt=New-Object byte[] 8; [Array]::Copy($hdr,8,$salt,0,8);"
            "$kdf=New-Object Security.Cryptography.Rfc2898DeriveBytes([Text.Encoding]::UTF8.GetBytes($env:WB_CUSTOM_PASS),$salt,200000,[Security.Cryptography.HashAlgorithmName]::SHA256);"
            "$kiv=$kdf.GetBytes(48); $kdf.Dispose();"
            "$aes=[Security.Cryptography.Aes]::Create(); $aes.Mode=[Security.Cryptography.CipherMode]::CBC; $aes.Padding=[Security.Cryptography.PaddingMode]::PKCS7;"
            "$k=New-Object byte[] 32; $iv=New-Object byte[] 16; [Array]::Copy($kiv,0,$k,0,32); [Array]::Copy($kiv,32,$iv,0,16);"
            "$aes.Key=$k; $aes.IV=$iv;"
            "$cs=New-Object Security.Cryptography.CryptoStream($fs,$aes.CreateDecryptor(),[Security.Cryptography.CryptoStreamMode]::Read);"
            "$out=[IO.File]::Create($env:WB_DEC_OUT); try { $cs.CopyTo($out) } finally { $out.Dispose(); $cs.Dispose(); $fs.Dispose(); $aes.Dispose() }"
        )
        env["WB_DEC_IN"] = path
        env["WB_DEC_OUT"] = tmp_gz
        subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps_dec], check=True, env=env, capture_output=True)
        r = subprocess.run(["tar.exe", "-xOzf", tmp_gz, f"{ARCHIVE_FOLDER}/payload-meta.json"], capture_output=True)
        if r.returncode != 0 or not r.stdout:
            raise RuntimeError("Passphrase valid, but this archive has no payload-meta.json to load.")
        return {"ok": True, "meta": json.loads(r.stdout.decode("utf-8"))}
    finally:
        if os.path.isfile(tmp_gz):
            try:
                os.remove(tmp_gz)
            except OSError:
                pass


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
