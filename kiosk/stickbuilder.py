#!/usr/bin/env python3
"""stickbuilder.py - Native Linux WipeBench USB stick builder & driver syncer.

Builds bootable GPT WipeBench sticks identical in layout to Build-WipeBenchUSB.ps1:
  P1  2 GiB  FAT32  WINPE          (winpe/ + patched BPB vol serial + WIPEBENCH_USB.lock)
  P2  8 GiB  raw    ext4 image     (dd from linux-part.img or linux-part.img.outside)
  P3  rest   NTFS   WIPEBENCHNTFS  (sources/install.wim, Tools/, Drivers/, WIPEBENCH_USB.lock)

Safety gates:
  - Refuses any disk hosting /, /boot, or /boot/efi
  - Refuses non-USB disks (TRAN != usb)
  - Refuses the JMicron Bi-MS02 wipe dock (VID 152d) so you never format a dock drive
"""
import hashlib, json, os, re, shutil, socket, subprocess, sys, tempfile, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import brand as br
import jmnvme as j
import netmanager as nm
import version as wbver

IS_WINDOWS = (os.name == "nt")
_DEFAULT_IMG_ROOT = r"C:\WipeBenchImages" if IS_WINDOWS else "/srv/wipebench/images"
_DEFAULT_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if IS_WINDOWS else "/srv/wipebench/repo"
IMAGE_ROOT = os.environ.get("WIPEBENCH_IMAGES", _DEFAULT_IMG_ROOT)
REPO_ROOT = os.environ.get("WIPEBENCH_REPO", _DEFAULT_REPO_ROOT)
WORK_DIR = os.environ.get("WIPEBENCH_WORK", os.path.join(IMAGE_ROOT, "work") if IS_WINDOWS else "/srv/wipebench/work")
GITHUB_RELEASES_API = os.environ.get(
    "WIPEBENCH_RELEASE_API",
    "https://api.github.com/repos/Biggoan1/wipebench/releases/latest",
)
_UA = "WipeBench-Kiosk/3.0"


def _run(cmd, log_cb=None, check=True):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines = []
    for line in p.stdout:
        line = line.rstrip("\r\n")
        if line:
            lines.append(line)
            if log_cb:
                log_cb(line)
    rc = p.wait()
    if check and rc != 0:
        raise RuntimeError(f"Command failed (rc={rc}): {' '.join(cmd)}\n" + "\n".join(lines[-10:]))
    return rc, "\n".join(lines)


def _boot_disks():
    """Return set of parent disk names (e.g. {'nvme0n1'}) backing /, /boot, /boot/efi."""
    protected = set()
    try:
        out = subprocess.check_output(
            ["lsblk", "-J", "-o", "NAME,PKNAME,MOUNTPOINT,TYPE"], text=True
        )
        data = json.loads(out)
    except Exception:
        return protected

    def walk(nodes, top_disk=None):
        for n in nodes:
            disk = n["name"] if n.get("type") == "disk" else top_disk
            mp = n.get("mountpoint") or ""
            if mp in ("/", "/boot", "/boot/efi") or mp.startswith("/boot/"):
                if disk:
                    protected.add(disk)
            if n.get("children"):
                walk(n["children"], disk)

    walk(data.get("blockdevices", []))
    return protected


def _read_ext4_version(part_dev):
    """Read (VERSION, BUILD) from /opt/wipebench-station/version.py inside an unmounted ext4 partition via debugfs."""
    dbg = shutil.which("debugfs") or ("/usr/sbin/debugfs" if os.path.isfile("/usr/sbin/debugfs") else None)
    if not dbg or not part_dev:
        return "", ""
    try:
        r = subprocess.run(
            [dbg, "-R", "cat /opt/wipebench-station/version.py", part_dev],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode != 0 or not r.stdout:
            return "", ""
        mv = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', r.stdout, re.M)
        mb = re.search(r'^BUILD\s*=\s*["\']([^"\']+)["\']', r.stdout, re.M)
        return (mv.group(1) if mv else ""), (mb.group(1) if mb else "")
    except Exception:
        return "", ""


def _read_lock_from_part(part_dev):
    """Best-effort read of WIPEBENCH_USB.lock from P1 (FAT32) without leaving anything mounted."""
    if not part_dev:
        return {}
    # If already mounted somewhere, read directly
    try:
        mp = subprocess.check_output(["findmnt", "-n", "-o", "TARGET", part_dev], text=True, stderr=subprocess.DEVNULL).strip()
        if mp:
            lp = os.path.join(mp, "WIPEBENCH_USB.lock")
            if os.path.isfile(lp):
                return json.loads(open(lp, "r", encoding="utf-8-sig").read())
            return {}
    except Exception:
        pass
    mnt = tempfile.mkdtemp(prefix="wb-chk-")
    try:
        r = subprocess.run(["mount", "-o", "ro", part_dev, mnt], capture_output=True, timeout=8)
        if r.returncode == 0:
            lp = os.path.join(mnt, "WIPEBENCH_USB.lock")
            if os.path.isfile(lp):
                return json.loads(open(lp, "r", encoding="utf-8-sig").read())
    except Exception:
        pass
    finally:
        subprocess.run(["umount", mnt], capture_output=True, check=False)
        shutil.rmtree(mnt, ignore_errors=True)
    return {}


_P3_INSPECT_CACHE = {}
_P3_INSPECT_TTL_S = 30.0


def _inspect_p3_dir(root_dir):
    """Inspect a mounted WipeBench P3 (WIPEBENCHNTFS) root for branding, Wi-Fi SSIDs, custom payload, WIM, and drivers."""
    info = {
        "stick_brand": "",
        "stick_wifi": [],
        "stick_has_custom": False,
        "stick_custom_name": "",
        "stick_has_wim": False,
        "stick_driver_packs": None,
        "stick_generic_only": False,
    }
    if not root_dir or not os.path.isdir(root_dir):
        return info
    try:
        bp = os.path.join(root_dir, "Branding", "brand.json")
        if os.path.isfile(bp):
            b = json.loads(open(bp, "r", encoding="utf-8-sig").read())
            info["stick_brand"] = str(b.get("org_name") or b.get("app_title") or "").strip()
    except Exception:
        pass
    try:
        wp = os.path.join(root_dir, "Wifi", "stick-wifi.json")
        if os.path.isfile(wp):
            w = json.loads(open(wp, "r", encoding="utf-8-sig").read())
            info["stick_wifi"] = [str(n.get("ssid") or "").strip() for n in (w.get("networks") or []) if str(n.get("ssid") or "").strip()]
    except Exception:
        pass
    cdir = os.path.join(root_dir, "CustomJohn")
    if os.path.isdir(cdir):
        info["stick_has_custom"] = True
        try:
            mp = os.path.join(cdir, "payload-meta.json")
            if os.path.isfile(mp):
                m = json.loads(open(mp, "r", encoding="utf-8-sig").read())
                info["stick_custom_name"] = str(m.get("payload_name") or "").strip()
        except Exception:
            pass
    info["stick_has_wim"] = os.path.isfile(os.path.join(root_dir, "sources", "install.wim"))
    ddir = os.path.join(root_dir, "Drivers")
    if os.path.isdir(ddir):
        try:
            packs = [e.name for e in os.scandir(ddir) if e.is_dir() and not e.name.startswith(".")]
            info["stick_driver_packs"] = len(packs)
            if len(packs) == 0 and os.path.isdir(os.path.join(ddir, ".generic")):
                info["stick_generic_only"] = True
        except Exception:
            pass
    return info


def _read_stick_p3_contents(part_dev, cache_key, job_running=False, force=False):
    """Best-effort read-only inspection of P3 (WIPEBENCHNTFS) on Linux without leaving anything mounted."""
    empty = {
        "stick_brand": "", "stick_wifi": [], "stick_has_custom": False,
        "stick_custom_name": "", "stick_has_wim": False,
        "stick_driver_packs": None, "stick_generic_only": False,
    }
    if not part_dev or job_running:
        return _P3_INSPECT_CACHE.get(cache_key, (0.0, empty))[1]
    now = time.time()
    if (not force) and cache_key in _P3_INSPECT_CACHE:
        ts, cached = _P3_INSPECT_CACHE[cache_key]
        if (now - ts) < _P3_INSPECT_TTL_S:
            return cached
    try:
        mp = subprocess.check_output(["findmnt", "-n", "-o", "TARGET", part_dev], text=True, stderr=subprocess.DEVNULL).strip()
        if mp:
            res = _inspect_p3_dir(mp)
            _P3_INSPECT_CACHE[cache_key] = (now, res)
            return res
    except Exception:
        pass
    mnt = tempfile.mkdtemp(prefix="wb-p3chk-")
    try:
        r = subprocess.run(["mount", "-t", "ntfs-3g", "-o", "ro", part_dev, mnt], capture_output=True, timeout=8)
        if r.returncode != 0:
            r = subprocess.run(["mount", "-o", "ro", part_dev, mnt], capture_output=True, timeout=8)
        if r.returncode == 0:
            res = _inspect_p3_dir(mnt)
            _P3_INSPECT_CACHE[cache_key] = (now, res)
            return res
    except Exception:
        pass
    finally:
        subprocess.run(["umount", mnt], capture_output=True, check=False)
        shutil.rmtree(mnt, ignore_errors=True)
    return empty


def _win_disk_num(dev):
    """Extract integer disk number from '\\\\.\\PhysicalDrive2' or '2'."""
    m = re.search(r"(\d+)$", str(dev or "").strip())
    if not m:
        raise ValueError(f"Invalid Windows disk identifier: {dev!r}")
    return int(m.group(1))


def _win_list_disks():
    """List Windows physical disks with safety classification, WipeBench lock status, and SMART wear."""
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$out=@();"
        "foreach($d in (Get-Disk | Sort-Object Number)){"
        "  $parts=@(Get-Partition -DiskNumber $d.Number | Sort-Object PartitionNumber);"
        "  $labels=@(); $p1l=''; $p3l='';"
        "  foreach($p in $parts){"
        "    if($p.DriveLetter){"
        "      $v=Get-Volume -DriveLetter $p.DriveLetter;"
        "      if($v -and $v.FileSystemLabel){ $labels+=$v.FileSystemLabel }"
        "      if($p.PartitionNumber -eq 1){ $p1l=$p.DriveLetter }"
        "      if($p.PartitionNumber -ge 3 -and -not $p3l){ $p3l=$p.DriveLetter }"
        "    }"
        "  }"
        "  $lock=$null;"
        "  foreach($dl in @($p1l,$p3l)){"
        "    if($dl -and (Test-Path ($dl+':\\WIPEBENCH_USB.lock'))){"
        "      try{ $lock=(Get-Content ($dl+':\\WIPEBENCH_USB.lock') -Raw | ConvertFrom-Json) }catch{}"
        "      if($lock){ break }"
        "    }"
        "  }"
        "  $wear=$null; $poh=$null; $temp=$null;"
        "  $sbrand=''; $swifi=@(); $scust=$false; $scustn=''; $swim=$false; $sdrv=$null; $sgen=$false;"
        "  if($p3l){"
        "    $r3=$p3l+':\\';"
        "    if(Test-Path ($r3+'Branding\\brand.json')){ try{ $b=(Get-Content ($r3+'Branding\\brand.json') -Raw | ConvertFrom-Json); $sbrand=$(if($b.org_name){[string]$b.org_name}elseif($b.app_title){[string]$b.app_title}else{''}) }catch{} }"
        "    if(Test-Path ($r3+'Wifi\\stick-wifi.json')){ try{ $w=(Get-Content ($r3+'Wifi\\stick-wifi.json') -Raw | ConvertFrom-Json); $swifi=@($w.networks | ForEach-Object { [string]$_.ssid } | Where-Object { $_ }) }catch{} }"
        "    if(Test-Path ($r3+'CustomJohn')){ $scust=$true; if(Test-Path ($r3+'CustomJohn\\payload-meta.json')){ try{ $m=(Get-Content ($r3+'CustomJohn\\payload-meta.json') -Raw | ConvertFrom-Json); if($m.payload_name){ $scustn=[string]$m.payload_name } }catch{} } }"
        "    $swim=[bool](Test-Path ($r3+'sources\\install.wim'));"
        "    if(Test-Path ($r3+'Drivers')){ $dp=@(Get-ChildItem ($r3+'Drivers') -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -notlike '.*' }); $sdrv=$dp.Count; if($sdrv -eq 0 -and (Test-Path ($r3+'Drivers\\.generic'))){ $sgen=$true } }"
        "  }"
        "  if($d.BusType -eq 'USB' -and -not $d.IsBoot -and -not $d.IsSystem){"
        "    $pd=Get-PhysicalDisk | Where-Object { $_.DeviceId -eq [string]$d.Number } | Select-Object -First 1;"
        "    if($pd){ $rc=$pd | Get-StorageReliabilityCounter; if($rc){ $wear=$rc.Wear; $poh=$rc.PowerOnHours; $temp=$rc.Temperature } }"
        "  }"
        "  $out+=[pscustomobject]@{"
        "    num=[int]$d.Number; path=('\\\\.\\PhysicalDrive'+$d.Number); name=('Disk'+$d.Number);"
        "    size_bytes=[int64]$d.Size; bus=[string]$d.BusType; model=[string]$d.FriendlyName;"
        "    serial=[string]$d.SerialNumber; is_boot=[bool]($d.IsBoot -or $d.IsSystem);"
        "    labels=@($labels); p1_letter=[string]$p1l; p3_letter=[string]$p3l;"
        "    lock_ver=$(if($lock.kiosk_version){[string]$lock.kiosk_version}else{''});"
        "    lock_build=$(if($lock.kiosk_build){[string]$lock.kiosk_build}else{''});"
        "    lock_sha=$(if($lock.linux_sha256){[string]$lock.linux_sha256}else{''});"
        "    lock_var=$(if($lock.variant){[string]$lock.variant}else{''});"
        "    stick_brand=$sbrand; stick_wifi=@($swifi); stick_has_custom=$scust; stick_custom_name=$scustn;"
        "    stick_has_wim=$swim; stick_driver_packs=$sdrv; stick_generic_only=$sgen;"
        "    wear=$wear; poh=$poh; temp=$temp;"
        "  }"
        "};"
        "ConvertTo-Json -InputObject @($out) -Depth 4 -Compress"
    )
    raw = subprocess.check_output(
        ["powershell.exe", "-NoProfile", "-Command", ps],
        text=True, stderr=subprocess.DEVNULL, timeout=20,
    ).strip()
    arr = json.loads(raw) if raw else []
    if isinstance(arr, dict):
        arr = [arr]

    mf_path = os.path.join(IMAGE_ROOT, "wipebench-image.json")
    kiosk_sha = ""
    if os.path.isfile(mf_path):
        try:
            kiosk_sha = (json.loads(open(mf_path, "r", encoding="utf-8-sig").read()).get("linux_sha256") or "").strip().upper()
        except Exception:
            pass

    disks = []
    for item in arr:
        size = int(item.get("size_bytes") or 0)
        if size <= 0:
            continue
        bus = (item.get("bus") or "").lower()
        is_boot = bool(item.get("is_boot"))
        is_usb = (bus == "usb")
        labels = [str(x) for x in (item.get("labels") or []) if x]
        is_wb = ("WIPEBENCHNTFS" in labels) or ("WB_EFI" in labels) or ("WINPE" in labels) or bool(item.get("lock_ver") or item.get("lock_sha"))
        eligible = is_usb and (not is_boot) and size >= 20 * (1024 ** 3)
        reason = ""
        if is_boot:
            reason = "PROTECTED (boot/system disk)"
        elif not is_usb:
            reason = f"PROTECTED (not USB: {bus or 'internal'})"
        elif size < 20 * (1024 ** 3):
            reason = "Too small (< 20 GB)"
        sver = (item.get("lock_ver") or "").strip()
        sbuild = (item.get("lock_build") or "").strip()
        ssha = (item.get("lock_sha") or "").strip().upper()
        up_to_date = bool(is_wb) and (
            (bool(sver) and sver == wbver.VERSION and sbuild == wbver.BUILD)
            or (bool(kiosk_sha) and bool(ssha) and ssha == kiosk_sha)
        )
        disks.append({
            "name": f"Disk {item['num']}",
            "disk_number": int(item["num"]),
            "path": item["path"],
            "size_bytes": size,
            "size_gb": round(size / 1e9, 1),
            "tran": bus or "internal",
            "vendor": "",
            "model": (item.get("model") or "").strip(),
            "serial": (item.get("serial") or "").strip(),
            "nvme_model": "",
            "nvme_serial": "",
            "percent_used": int(item["wear"]) if item.get("wear") is not None else None,
            "power_on_hours": int(item["poh"]) if item.get("poh") is not None else None,
            "temperature_c": int(item["temp"]) if item.get("temp") is not None else None,
            "available_spare": None,
            "usb_id": "",
            "is_boot": is_boot,
            "is_dock": False,
            "is_usb": is_usb,
            "is_wipebench": is_wb,
            "stick_version": sver,
            "stick_build": sbuild,
            "stick_sha256": ssha,
            "stick_variant": (item.get("lock_var") or "").strip(),
            "stick_brand": (item.get("stick_brand") or "").strip(),
            "stick_wifi": [str(x).strip() for x in (item.get("stick_wifi") or []) if str(x).strip()],
            "stick_has_custom": bool(item.get("stick_has_custom")),
            "stick_custom_name": (item.get("stick_custom_name") or "").strip(),
            "stick_has_wim": bool(item.get("stick_has_wim")),
            "stick_driver_packs": int(item["stick_driver_packs"]) if item.get("stick_driver_packs") is not None else None,
            "stick_generic_only": bool(item.get("stick_generic_only")),
            "p1_letter": item.get("p1_letter") or "",
            "p3_letter": item.get("p3_letter") or "",
            "kiosk_version": wbver.VERSION,
            "kiosk_build": wbver.BUILD,
            "linux_up_to_date": up_to_date,
            "eligible": eligible,
            "reason": reason,
            "labels": labels,
        })
    return disks


def _find_build_ps1():
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (
        os.path.join(REPO_ROOT, "tools", "Build-WipeBenchUSB.ps1"),
        os.path.join(os.path.dirname(here), "tools", "Build-WipeBenchUSB.ps1"),
        os.path.join(here, "tools", "Build-WipeBenchUSB.ps1"),
    ):
        if os.path.isfile(cand):
            return cand
    raise RuntimeError("Build-WipeBenchUSB.ps1 not found under repo tools/")


def _run_win_build_ps1(args, env_extra=None, log_cb=None, progress_cb=None):
    ps1 = _find_build_ps1()
    cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1] + args
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    lines = []
    pct = 10
    for line in p.stdout:
        s = line.rstrip("\r\n")
        if not s:
            continue
        lines.append(s)
        if log_cb:
            log_cb(s)
        m = re.match(r"^\[(\d+[a-z]?)\]\s+(.+)", s)
        if m and progress_cb:
            step_lbl = m.group(2)
            step_map = {"1": 12, "2": 28, "3": 52, "4": 68, "4b": 88, "5": 96}
            pct = step_map.get(m.group(1).lower(), min(95, pct + 10))
            progress_cb(pct, step_lbl)
    rc = p.wait()
    if rc != 0:
        raise RuntimeError(f"Build-WipeBenchUSB.ps1 failed (exit {rc}): " + " | ".join(lines[-5:]))
    return "\n".join(lines)


def inspect_stick(dev, variant="standard"):
    """Compare an existing WipeBench USB stick's Linux version + SHA-256 against this Kiosk's latest image."""
    mf_name = "wipebench-image.outside.json" if variant == "outside" else "wipebench-image.json"
    mf_path = os.path.join(IMAGE_ROOT, mf_name)
    mf = json.loads(open(mf_path, "r", encoding="utf-8-sig").read()) if os.path.isfile(mf_path) else {}

    if IS_WINDOWS:
        disks = {d["path"]: d for d in _win_list_disks()}
        d = disks.get(dev)
        if not d:
            raise RuntimeError(f"Disk {dev} not found")
        stick_ver = d.get("stick_version", "")
        stick_build = d.get("stick_build", "")
        stick_variant = d.get("stick_variant", "")
        stick_sha = d.get("stick_sha256", "")
    else:
        out = subprocess.check_output(["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,FSTYPE,LABEL,TYPE", dev], text=True)
        devs = json.loads(out).get("blockdevices") or []
        parts = (devs[0].get("children") if devs else None) or [b for b in devs if b.get("type") == "part"]
        p1 = parts[0]["path"] if len(parts) >= 1 else ""
        p2 = parts[1]["path"] if len(parts) >= 2 else ""
        stick_ver, stick_build = _read_ext4_version(p2)
        lock = _read_lock_from_part(p1)
        stick_variant = (lock.get("variant") or "").strip()
        stick_sha = (lock.get("linux_sha256") or "").strip().upper()
    kiosk_sha = (mf.get("linux_sha256") or "").strip().upper()
    kiosk_ver = wbver.VERSION
    kiosk_build = wbver.BUILD

    ver_match = bool(stick_ver) and (stick_ver == kiosk_ver) and (stick_build == kiosk_build)
    variant_match = (not stick_variant) or (stick_variant == variant)
    sha_match = (not kiosk_sha) or (not stick_sha) or (stick_sha == kiosk_sha)
    up_to_date = ver_match and variant_match and sha_match

    if up_to_date:
        summary = f"Up to date — stick has v{stick_ver} (build {stick_build}, {variant})"
    elif stick_ver:
        vnote = f", variant {stick_variant}→{variant}" if (stick_variant and stick_variant != variant) else ""
        summary = f"Update available — stick has v{stick_ver} ({stick_build}{vnote}), Kiosk has v{kiosk_ver} ({kiosk_build})"
    else:
        summary = f"Update available — stick version unknown/older, Kiosk has v{kiosk_ver} ({kiosk_build})"

    return {
        "dev": dev,
        "variant": variant,
        "stick_variant": stick_variant,
        "stick_version": stick_ver,
        "stick_build": stick_build,
        "stick_sha256": stick_sha,
        "kiosk_version": kiosk_ver,
        "kiosk_build": kiosk_build,
        "kiosk_sha256": kiosk_sha,
        "up_to_date": up_to_date,
        "summary": summary,
    }


_SMART_CACHE = {}
_SMART_TTL_S = 60.0


def _disk_has_mounts(disk_entry, path):
    """Return True if disk or any of its partitions is currently mounted (lsblk + /proc/mounts)."""
    if disk_entry.get("mountpoint"):
        return True
    for c in disk_entry.get("children") or []:
        if c.get("mountpoint"):
            return True
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                src = line.split(" ", 1)[0]
                if src == path or src.startswith(path):
                    rest = src[len(path):]
                    if not rest or rest[0].isdigit() or rest.startswith("p"):
                        return True
    except OSError:
        pass
    return False


def _parse_smart_json(data):
    """Extract NVMe/SATA health metrics + real drive model/serial from smartctl -j JSON."""
    out = {}
    if not isinstance(data, dict):
        return out
    model = (data.get("model_name") or "").strip()
    serial = (data.get("serial_number") or "").strip()
    if model:
        out["nvme_model"] = model
    if serial:
        out["nvme_serial"] = serial

    nv = data.get("nvme_smart_health_information_log")
    if isinstance(nv, dict) and nv:
        if nv.get("percentage_used") is not None:
            out["percent_used"] = int(nv["percentage_used"])
        if nv.get("power_on_hours") is not None:
            out["power_on_hours"] = int(nv["power_on_hours"])
        if nv.get("temperature") is not None:
            out["temperature_c"] = int(nv["temperature"])
        if nv.get("available_spare") is not None:
            out["available_spare"] = int(nv["available_spare"])
        return out

    # SATA SSD fallback over SAT passthrough
    ata_table = ((data.get("ata_smart_attributes") or {}).get("table")) or []
    for attr in ata_table:
        aname = (attr.get("name") or "").strip()
        if aname in ("Percentage_Used_Endurance", "Percent_Lifetime_Used"):
            raw_v = (attr.get("raw") or {}).get("value")
            if raw_v is not None and 0 <= int(raw_v) <= 255:
                out["percent_used"] = int(raw_v)
                break
        if aname in ("Percent_Lifetime_Remain", "Media_Wearout_Indicator", "SSD_Life_Left", "Wear_Leveling_Count"):
            val = attr.get("value")
            if val is not None and 0 <= int(val) <= 100:
                out["percent_used"] = max(0, min(100, 100 - int(val)))
                break
    poh = (data.get("power_on_time") or {}).get("hours")
    if poh is not None:
        out["power_on_hours"] = int(poh)
    temp = (data.get("temperature") or {}).get("current")
    if temp is not None:
        out["temperature_c"] = int(temp)
    return out


def _probe_usb_smart(path, vid, cache_key, disk_mounted=False, job_running=False, force=False):
    """Read SMART wear/health for an IDLE, UNMOUNTED USB disk.

    Hard UAS safety rule: Realtek RTL9210B-CG aborts its UAS queue if vendor passthrough
    CDBs collide with active I/O. Never call smartctl while a job is running or any
    partition on this disk is mounted; return cached data instead.
    """
    now = time.time()
    cached = _SMART_CACHE.get(cache_key)
    if job_running or disk_mounted:
        return dict(cached[1]) if cached else {}
    if cached and (not force) and (now - cached[0] < _SMART_TTL_S):
        return dict(cached[1])
    smartctl = shutil.which("smartctl") or "/usr/sbin/smartctl"
    if not os.path.exists(smartctl):
        return {}

    v = (vid or "").lower()
    if v == "0bda":
        dtypes = ["sntrealtek"]
    elif v == "174c":
        dtypes = ["sntasmedia", "sat"]
    elif v == "152d":
        dtypes = ["sntjmicron", "sat"]
    else:
        dtypes = ["sat"]

    parsed = {}
    for dt in dtypes:
        try:
            r = subprocess.run(
                [smartctl, "-d", dt, "-A", "-i", "-j", path],
                capture_output=True, text=True, timeout=4,
            )
            if not (r.stdout or "").strip():
                continue
            data = json.loads(r.stdout)
            cand = _parse_smart_json(data)
            if cand.get("percent_used") is not None or cand.get("nvme_model"):
                parsed = cand
                break
        except Exception:
            continue
    _SMART_CACHE[cache_key] = (now, parsed)
    return dict(parsed)


def list_disks(job_running=False, force_smart=False):
    """List block disks with safety classification and idle-only SMART health for Build Stick."""
    if IS_WINDOWS:
        return _win_list_disks()
    protected = _boot_disks()
    out = subprocess.check_output(
        ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TRAN,MODEL,SERIAL,RM,MOUNTPOINT,TYPE,FSTYPE,LABEL,VENDOR"],
        text=True,
    )
    data = json.loads(out)
    disks = []
    for d in data.get("blockdevices", []):
        if d.get("type") != "disk":
            continue
        name = d["name"]
        size = int(d.get("size") or 0)
        if size == 0:
            continue
        path = d["path"]
        tran = (d.get("tran") or "").lower()
        vid, pid = j.usb_ids(path) if name.startswith("sd") else (None, None)
        is_boot = name in protected
        is_dock = (vid == j.JMICRON_VID)
        is_usb = (tran == "usb")
        children = d.get("children") or []
        labels = [c.get("label") or "" for c in children]
        is_wipebench = ("WIPEBENCHNTFS" in labels) or ("WB_EFI" in labels) or ("WINPE" in labels)
        disk_mounted = _disk_has_mounts(d, path)
        stick_ver, stick_build = "", ""
        linux_up_to_date = False
        p3_info = {
            "stick_brand": "", "stick_wifi": [], "stick_has_custom": False,
            "stick_custom_name": "", "stick_has_wim": False,
            "stick_driver_packs": None, "stick_generic_only": False,
        }
        if is_wipebench and is_usb and (not is_boot) and (not is_dock) and len(children) >= 2 and (not job_running):
            p2_path = children[1].get("path") or ""
            stick_ver, stick_build = _read_ext4_version(p2_path)
            linux_up_to_date = bool(stick_ver) and (stick_ver == wbver.VERSION) and (stick_build == wbver.BUILD)
            if len(children) >= 3:
                p3_path = children[2].get("path") or ""
                p3_ck = (p3_path, size, (d.get("serial") or "").strip())
                p3_info = _read_stick_p3_contents(p3_path, p3_ck, job_running=job_running, force=force_smart)
        eligible = is_usb and (not is_boot) and (not is_dock) and size >= 20 * (1024 ** 3)
        smart = {}
        if eligible and name.startswith("sd"):
            ck = (path, size, vid or "", pid or "", (d.get("serial") or "").strip())
            smart = _probe_usb_smart(
                path, vid, ck,
                disk_mounted=disk_mounted,
                job_running=job_running,
                force=force_smart,
            )
        reason = ""
        if is_boot:
            reason = "PROTECTED (boot/system disk)"
        elif is_dock:
            reason = f"PROTECTED (Bi-MS02 wipe dock {vid}:{pid})"
        elif not is_usb:
            reason = f"PROTECTED (not USB: {tran or 'internal'})"
        elif size < 20 * (1024 ** 3):
            reason = "Too small (< 20 GB)"
        disks.append({
            "name": name,
            "path": path,
            "size_bytes": size,
            "size_gb": round(size / 1e9, 1),
            "tran": tran or "internal",
            "vendor": (d.get("vendor") or "").strip(),
            "model": (d.get("model") or "").strip(),
            "serial": (d.get("serial") or "").strip(),
            "nvme_model": smart.get("nvme_model", ""),
            "nvme_serial": smart.get("nvme_serial", ""),
            "percent_used": smart.get("percent_used"),
            "power_on_hours": smart.get("power_on_hours"),
            "temperature_c": smart.get("temperature_c"),
            "available_spare": smart.get("available_spare"),
            "usb_id": f"{vid}:{pid}" if vid else "",
            "is_boot": is_boot,
            "is_dock": is_dock,
            "is_usb": is_usb,
            "is_wipebench": is_wipebench,
            "stick_version": stick_ver,
            "stick_build": stick_build,
            "stick_brand": p3_info["stick_brand"],
            "stick_wifi": p3_info["stick_wifi"],
            "stick_has_custom": p3_info["stick_has_custom"],
            "stick_custom_name": p3_info["stick_custom_name"],
            "stick_has_wim": p3_info["stick_has_wim"],
            "stick_driver_packs": p3_info["stick_driver_packs"],
            "stick_generic_only": p3_info["stick_generic_only"],
            "kiosk_version": wbver.VERSION,
            "kiosk_build": wbver.BUILD,
            "linux_up_to_date": linux_up_to_date,
            "eligible": eligible,
            "reason": reason,
            "labels": [l for l in labels if l],
        })
    return disks


def _load_payload_names(pay_dir):
    """Load optional slug -> exact display name map (non-secret labels only)."""
    p = os.path.join(pay_dir, "CustomPayloads", ".names.json")
    if os.path.isfile(p):
        try:
            d = json.loads(open(p, "r", encoding="utf-8").read())
            if isinstance(d, dict):
                return {str(k).lower(): str(v).strip() for k, v in d.items() if str(v).strip()}
        except Exception:
            pass
    return {}


def list_custom_payloads(pay_dir=None):
    """Return all available custom payloads (root legacy + named payload/CustomPayloads/*.tar.gz.enc)."""
    pay = pay_dir or os.path.join(IMAGE_ROOT, "payload")
    names = _load_payload_names(pay)
    out = []
    has_root_enc = False
    for enc_name in ("CustomPayload.tar.gz.enc", "CustomJohn.tar.gz.enc"):
        ep = os.path.join(pay, enc_name)
        if os.path.isfile(ep):
            has_root_enc = True
            out.append({
                "id": "default",
                "name": names.get("default") or "Default Custom Payload",
                "filename": enc_name,
                "path": ep,
                "encrypted": True,
                "size_kb": round(os.path.getsize(ep) / 1024.0, 1),
            })
            break
    cdir = os.path.join(pay, "CustomPayloads")
    if os.path.isdir(cdir):
        for fn in sorted(os.listdir(cdir), key=str.lower):
            if not fn.endswith(".tar.gz.enc"):
                continue
            ep = os.path.join(cdir, fn)
            if not os.path.isfile(ep):
                continue
            slug = fn[:-len(".tar.gz.enc")]
            label = names.get(slug.lower()) or slug.replace("-", " ").replace("_", " ").strip().title() or slug
            out.append({
                "id": slug,
                "name": label,
                "filename": fn,
                "path": ep,
                "encrypted": True,
                "size_kb": round(os.path.getsize(ep) / 1024.0, 1),
            })
    plain = os.path.join(pay, "CustomJohn")
    if (not has_root_enc) and os.path.isdir(plain):
        out.append({
            "id": "plaintext",
            "name": "CustomJohn (plaintext)",
            "filename": "CustomJohn/",
            "path": plain,
            "encrypted": False,
            "size_kb": 0,
        })
    return out


def _find_custom_payload(pay_dir=None, payload_id=""):
    """Locate a specific (or default) custom payload: returns ('encrypted'|'plaintext'|'none', path)."""
    items = list_custom_payloads(pay_dir)
    if not items:
        return "none", ""
    pid = (payload_id or "").strip().lower()
    if pid:
        for it in items:
            if it["id"].lower() == pid or it["filename"].lower() == pid:
                return ("encrypted" if it["encrypted"] else "plaintext"), it["path"]
        return "none", ""
    first = items[0]
    return ("encrypted" if first["encrypted"] else "plaintext"), first["path"]


def verify_custom_passphrase(passphrase, pay_dir=None, payload_id=""):
    """Verify passphrase against encrypted custom payload in ~30ms without writing plaintext to disk."""
    kind, path = _find_custom_payload(pay_dir, payload_id=payload_id)
    if kind == "none":
        raise RuntimeError(f"Custom payload '{payload_id or 'default'}' not found on this Kiosk.")
    if kind == "plaintext":
        return {"ok": True, "encrypted": False, "path": path}
    if not (passphrase or ""):
        raise RuntimeError("Passphrase is required for encrypted custom payload.")
    openssl = shutil.which("openssl") or ("/usr/bin/openssl" if not IS_WINDOWS else None)
    if IS_WINDOWS and (not openssl or not os.path.isfile(openssl)):
        ps_chk = (
            "$ErrorActionPreference='Stop';"
            "$fs=[IO.File]::OpenRead($env:WB_CHK_PATH);"
            "try {"
            "  $hdr=New-Object byte[] 16; if($fs.Read($hdr,0,16) -ne 16){ throw 'Truncated' };"
            "  if([Text.Encoding]::ASCII.GetString($hdr,0,8) -ne 'Salted__'){ throw 'Bad header' };"
            "  $salt=New-Object byte[] 8; [Array]::Copy($hdr,8,$salt,0,8);"
            "  $kdf=New-Object Security.Cryptography.Rfc2898DeriveBytes([Text.Encoding]::UTF8.GetBytes($env:WB_CUSTOM_PASS),$salt,200000,[Security.Cryptography.HashAlgorithmName]::SHA256);"
            "  $kiv=$kdf.GetBytes(48); $kdf.Dispose();"
            "  $aes=[Security.Cryptography.Aes]::Create(); $aes.Mode=[Security.Cryptography.CipherMode]::CBC; $aes.Padding=[Security.Cryptography.PaddingMode]::PKCS7;"
            "  $k=New-Object byte[] 32; $iv=New-Object byte[] 16; [Array]::Copy($kiv,0,$k,0,32); [Array]::Copy($kiv,32,$iv,0,16);"
            "  $aes.Key=$k; $aes.IV=$iv;"
            "  $cs=New-Object Security.Cryptography.CryptoStream($fs,$aes.CreateDecryptor(),[Security.Cryptography.CryptoStreamMode]::Read);"
            "  $gz=New-Object IO.Compression.GZipStream($cs,[IO.Compression.CompressionMode]::Decompress);"
            "  $tb=New-Object byte[] 512; $g=0; while($g -lt 512){ $n=$gz.Read($tb,$g,512-$g); if($n -le 0){ break }; $g+=$n };"
            "  if($g -lt 512 -or [Text.Encoding]::ASCII.GetString($tb,257,5) -ne 'ustar'){ throw 'Bad passphrase' };"
            "  Write-Output 'OK'"
            "} finally { $fs.Dispose() }"
        )
        env = os.environ.copy()
        env["WB_CUSTOM_PASS"] = passphrase
        env["WB_CHK_PATH"] = path
        r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps_chk], capture_output=True, text=True, env=env)
        if r.returncode != 0 or "OK" not in (r.stdout or ""):
            raise RuntimeError("Incorrect custom payload passphrase.")
        return {"ok": True, "encrypted": True, "first_entry": "CustomJohn/"}
    env = os.environ.copy()
    env["WB_CUSTOM_PASS"] = passphrase
    p1 = subprocess.Popen(
        [openssl, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-pass", "env:WB_CUSTOM_PASS", "-in", path],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
    )
    p2 = subprocess.Popen(
        ["tar", "-tzf", "-"],
        stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    p1.stdout.close()
    first = b""
    try:
        first = p2.stdout.readline()
    finally:
        for proc in (p2, p1):
            try:
                proc.terminate()
            except Exception:
                pass
        for proc in (p2, p1):
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    if not first or not first.strip():
        raise RuntimeError("Incorrect custom payload passphrase.")
    return {"ok": True, "encrypted": True, "first_entry": first.decode("utf-8", "replace").strip()}


def _stage_custom_payload(pay_dir, dst_root, passphrase="", payload_id="", log_cb=None):
    """Copy or stream-decrypt optional custom payload directly onto the USB stick's P3 root."""
    kind, path = _find_custom_payload(pay_dir, payload_id=payload_id)
    if kind == "none":
        if log_cb:
            log_cb("No custom payload present on this Kiosk — skipping.")
        return False
    if kind == "plaintext":
        if log_cb:
            log_cb("Copying CustomJohn/...")
        _copy_tree(path, os.path.join(dst_root, "CustomJohn"), log_cb=log_cb)
        return True
    # Encrypted: stream openssl directly into tar on the USB stick (zero plaintext on Kiosk SSD)
    verify_custom_passphrase(passphrase, pay_dir=pay_dir, payload_id=payload_id)
    if log_cb:
        log_cb(f"Decrypting {os.path.basename(path)} directly onto USB stick...")
    openssl = shutil.which("openssl") or "/usr/bin/openssl"
    env = os.environ.copy()
    env["WB_CUSTOM_PASS"] = passphrase
    p1 = subprocess.Popen(
        [openssl, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-pass", "env:WB_CUSTOM_PASS", "-in", path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    p2 = subprocess.Popen(
        ["tar", "--no-same-owner", "--no-same-permissions", "-xzf", "-", "-C", dst_root],
        stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    p1.stdout.close()
    _, err2 = p2.communicate()
    _, err1 = p1.communicate()
    if p1.returncode != 0 or p2.returncode != 0:
        detail = (err1 or err2 or b"").decode("utf-8", "replace").strip()[:160]
        raise RuntimeError(f"Failed to decrypt/extract custom payload: {detail or 'bad passphrase or archive'}")
    if log_cb:
        log_cb("Encrypted custom payload extracted cleanly to USB stick.")
    return True


def list_variants():
    """Read wipebench-image*.json manifests and inspect available payload components."""
    out = []
    for variant, fname in [("standard", "wipebench-image.json"), ("outside", "wipebench-image.outside.json")]:
        mp = os.path.join(IMAGE_ROOT, fname)
        if not os.path.isfile(mp):
            continue
        mf = json.loads(open(mp, "r", encoding="utf-8-sig").read())
        img_path = os.path.join(IMAGE_ROOT, mf["linux_image"])
        out.append({
            "variant": variant,
            "version": mf.get("version", ""),
            "captured_utc": mf.get("captured_utc", ""),
            "amended_utc": mf.get("amended_utc", ""),
            "note": mf.get("variant_note", "Standard WipeBench image (full Linux + drivers)"),
            "linux_image": mf["linux_image"],
            "linux_image_present": os.path.isfile(img_path),
            "linux_part_bytes": int(mf.get("linux_part_bytes", 8589934592)),
            "winpe_vol_serial": mf.get("winpe_vol_serial", ""),
            "manifest_path": mp,
        })
    pay = os.path.join(IMAGE_ROOT, "payload")
    efi_dir = os.path.join(IMAGE_ROOT, "efi")
    winpe = os.path.join(IMAGE_ROOT, "winpe")
    has_efi = os.path.isdir(os.path.join(efi_dir, "EFI")) or os.path.isdir(os.path.join(winpe, "EFI"))
    drv = os.path.join(pay, "Drivers")
    gen = os.path.join(drv, ".generic")
    custom_list = list_custom_payloads(pay)
    cust_kind, _ = _find_custom_payload(pay)
    wim = os.path.join(pay, "sources", "install.wim")
    return {
        "image_root": IMAGE_ROOT,
        "variants": out,
        "has_efi": has_efi,
        "has_winpe": has_efi,
        "has_install_wim": os.path.isfile(wim),
        "install_wim_gb": round(os.path.getsize(wim) / 1e9, 2) if os.path.isfile(wim) else 0,
        "has_drivers": os.path.isdir(drv),
        "has_generic": os.path.isdir(gen),
        "has_custom": len(custom_list) > 0,
        "custom_encrypted": cust_kind == "encrypted",
        "custom_payloads": custom_list,
        "brand_profiles": br.list_profiles(),
        "stick_wifi": nm.load_stick_wifi(mask_psk=True),
    }


def _stage_efi_boot(mnt1, mf, log_cb=None):
    """Copy pure-GRUB UEFI boot tree (EFI/Boot + boot/grub, zero WinPE) onto P1."""
    efi_dir = os.path.join(IMAGE_ROOT, mf.get("efi_dir", "efi"))
    if not os.path.isdir(os.path.join(efi_dir, "EFI")):
        efi_dir = os.path.join(IMAGE_ROOT, mf.get("winpe_dir", "winpe"))
    if not os.path.isdir(os.path.join(efi_dir, "EFI")):
        if log_cb:
            log_cb("WARN: No efi/ boot tree found in image root — P1 may not boot!")
        return
    for sub in ("EFI/Boot", "boot/grub"):
        src = os.path.join(efi_dir, sub)
        if os.path.isdir(src):
            dst = os.path.join(mnt1, sub)
            os.makedirs(dst, exist_ok=True)
            _copy_tree(
                src, dst,
                excludes=["$RECYCLE.BIN", "System Volume Information", "*.bak", "*.bak-*", "*.sad", "*.old", "*.orig"],
                log_cb=log_cb,
            )
    eb_cfg = os.path.join(mnt1, "EFI", "Boot", "grub.cfg")
    os.makedirs(os.path.dirname(eb_cfg), exist_ok=True)
    with open(eb_cfg, "w", encoding="utf-8") as f:
        f.write(
            "if ! search --no-floppy --label --set=root WB_EFI ; then\n"
            "  search --no-floppy --label --set=root WINPE\n"
            "fi\n"
            "set prefix=($root)/boot/grub\n"
            "configfile $prefix/grub.cfg\n"
        )
    kiosk_grub = os.path.join(os.path.dirname(os.path.abspath(__file__)), "grub.cfg")
    if os.path.isfile(kiosk_grub):
        dst_grub = os.path.join(mnt1, "boot", "grub", "grub.cfg")
        os.makedirs(os.path.dirname(dst_grub), exist_ok=True)
        shutil.copy2(kiosk_grub, dst_grub)
    if log_cb:
        log_cb("Pure-GRUB UEFI boot tree (EFI/Boot + boot/grub, zero WinPE) staged on P1.")


def _stage_branding(mnt3, apply_brand=False, brand_profile="", remove_if_none=False, log_cb=None):
    """Copy selected organization branding profile to P3/Branding/, or remove when generic on upgrade."""
    pid = (brand_profile or "").strip() or ("active" if apply_brand else "")
    dst = os.path.join(mnt3, "Branding")
    if not pid or pid.lower() in ("none", "generic"):
        if remove_if_none and os.path.isdir(dst):
            shutil.rmtree(dst, ignore_errors=True)
            if log_cb:
                log_cb("Removed existing organization branding (stick is now generic).")
        return False
    pdir = br.get_profile_dir(pid)
    if not pdir:
        if log_cb:
            log_cb(f"Branding profile '{pid}' not found or generic — skipping.")
        return False
    if os.path.isdir(dst):
        shutil.rmtree(dst, ignore_errors=True)
    os.makedirs(dst, exist_ok=True)
    for fn in ("brand.json", "logo.png", "logo.mime"):
        p = os.path.join(pdir, fn)
        if os.path.isfile(p):
            shutil.copy2(p, os.path.join(dst, fn))
    cfg = br._load_dir(pdir)
    if log_cb:
        log_cb(f"Organization branding '{cfg.get('org_name') or pid}' staged to P3/Branding/.")
    return True


def _stage_stick_wifi(mnt3, include_wifi=False, remove_if_false=False, log_cb=None):
    """Copy saved Boot Stick Wi-Fi config (stick-wifi.json) to P3/Wifi/, or remove when unchecked on upgrade."""
    dst_dir = os.path.join(mnt3, "Wifi")
    dst_file = os.path.join(dst_dir, "stick-wifi.json")
    if not include_wifi:
        if remove_if_false and os.path.isfile(dst_file):
            try:
                os.remove(dst_file)
                if os.path.isdir(dst_dir) and not os.listdir(dst_dir):
                    os.rmdir(dst_dir)
                if log_cb:
                    log_cb("Removed Boot Stick Wi-Fi config from stick.")
            except OSError:
                pass
        return False
    src = nm.stick_wifi_path()
    info = nm.load_stick_wifi(mask_psk=True)
    if not os.path.isfile(src) or not info.get("count"):
        if log_cb:
            log_cb("Boot Stick Wi-Fi requested but no networks are saved — skipping.")
        return False
    os.makedirs(dst_dir, exist_ok=True)
    shutil.copy2(src, dst_file)
    if log_cb:
        ssids = ", ".join(n["ssid"] for n in info["networks"])
        log_cb(f"Staged Boot Stick Wi-Fi ({info['count']} network(s): {ssids}) -> P3/Wifi/stick-wifi.json")
    return True


def _patch_fat32_serial(part_dev, hex_serial, log_cb=None):
    """Patch exact 4-byte FAT32 volume serial at BPB 0x43..0x46 in sectors 0 and 6 (matches Build-WipeBenchUSB.ps1)."""
    raw = bytes.fromhex(hex_serial.strip())
    if len(raw) != 4:
        raise ValueError(f"Expected 8 hex chars for winpe_vol_serial, got {hex_serial!r}")
    fd = os.open(part_dev, os.O_RDWR)
    try:
        for sec in (0, 6):
            os.lseek(fd, sec * 512, os.SEEK_SET)
            buf = bytearray(os.read(fd, 512))
            buf[0x43:0x47] = raw
            os.lseek(fd, sec * 512, os.SEEK_SET)
            os.write(fd, bytes(buf))
        os.fsync(fd)
    finally:
        os.close(fd)
    if log_cb:
        log_cb(f"Patched FAT32 volume serial on {part_dev} -> {hex_serial} (sectors 0 & 6)")


def _write_lock(root_dir, partition, mf, variant, drivers_mode, skip_payload, include_custom):
    lock_path = os.path.join(root_dir, "WIPEBENCH_USB.lock")
    drv_dir = os.path.join(root_dir, "Drivers")
    packs = None
    skus = None
    cat = None
    if os.path.isdir(drv_dir):
        packs = sum(
            1 for e in os.listdir(drv_dir)
            if not e.startswith(".") and os.path.isdir(os.path.join(drv_dir, e))
        )
        si = os.path.join(drv_dir, "sku-index.json")
        if os.path.isfile(si):
            try:
                jdata = json.loads(open(si, "r", encoding="utf-8-sig").read())
                skus = len(jdata.get("skus", {}))
                cat = jdata.get("catalog_version")
            except Exception:
                pass
    manifest = {
        "product": "WipeBench USB - do not wipe this disk.",
        "partition": partition,
        "built_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "built_by": f"root@{socket.gethostname()}",
        "variant": variant,
        "kiosk_version": wbver.VERSION,
        "kiosk_build": wbver.BUILD,
        "linux_sha256": (mf.get("linux_sha256") or "").upper(),
        "image_version": mf.get("version", ""),
        "image_captured": mf.get("captured_utc", ""),
        "image_amended_utc": mf.get("amended_utc", ""),
        "driver_packs": packs,
        "sku_entries": skus,
        "catalog_version": cat,
        "skip_drivers": drivers_mode == "skip",
        "generic_only": drivers_mode == "generic",
        "skip_payload": bool(skip_payload),
        "custom_included": bool(include_custom),
    }
    with open(lock_path, "w", encoding="ascii") as f:
        json.dump(manifest, f, indent=2)


def _unmount_disk(dev, log_cb=None):
    out = subprocess.check_output(["lsblk", "-ln", "-o", "PATH,MOUNTPOINT", dev], text=True)
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].strip():
            if log_cb:
                log_cb(f"Unmounting {parts[0]} ({parts[1].strip()})")
            subprocess.run(["umount", "-f", parts[0]], check=False)


def _part_path(dev, num):
    return f"{dev}p{num}" if dev[-1].isdigit() else f"{dev}{num}"


def _dir_bytes(path):
    try:
        out = subprocess.check_output(["du", "-sb", path], text=True, stderr=subprocess.DEVNULL)
        return int(out.split()[0])
    except Exception:
        return 0


def _copy_tree(src, dst, excludes=None, delete=False, log_cb=None, progress_cb=None, pct_start=None, pct_end=None, label=None):
    os.makedirs(dst, exist_ok=True)
    cmd = ["rsync", "-rlt", "--no-perms", "--no-owner", "--no-group"]
    if delete:
        cmd.append("--delete")
    for ex in (excludes or []):
        cmd.extend(["--exclude", ex])
    if not (progress_cb and pct_start is not None and pct_end is not None and label):
        cmd.extend([src.rstrip("/") + "/", dst.rstrip("/") + "/"])
        _run(cmd, log_cb=log_cb)
        return

    total_b = _dir_bytes(src)
    total_gb = total_b / (1024 ** 3)
    t0 = time.time()

    if delete:
        # Delta sync onto an existing destination: stream copied file byte counts
        cmd.append("--out-format=%l")
        cmd.extend([src.rstrip("/") + "/", dst.rstrip("/") + "/"])
        progress_cb(pct_start, f"{label}: checking against {total_gb:.1f} GB library...")
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        done_b = 0
        files = 0
        last_t = t0
        err_tail = []
        for line in p.stdout:
            s = line.strip()
            if s.isdigit():
                done_b += int(s)
                files += 1
            elif s:
                err_tail.append(s)
                if len(err_tail) > 10:
                    err_tail.pop(0)
            now = time.time()
            if now - last_t >= 1.5:
                last_t = now
                el = max(1.0, now - t0)
                mbps = round(done_b / (1024 * 1024) / el, 1)
                frac = min(0.99, done_b / total_b) if total_b > 0 else 0.0
                cur_pct = int(pct_start + frac * (pct_end - pct_start))
                progress_cb(
                    cur_pct,
                    f"{label}: {done_b / (1024 ** 3):.2f} GB updated ({files} files, {mbps} MB/s)",
                )
        p.wait()
        if p.returncode != 0:
            raise RuntimeError(f"rsync failed (exit {p.returncode}): {' | '.join(err_tail[-3:])}")
        progress_cb(pct_end, f"{label}: complete ({done_b / (1024 ** 3):.2f} GB updated, {files} files)")
        return

    # Fresh copy onto an empty destination: poll filesystem used-space delta (no pipe buffer deadlock)
    cmd.extend([src.rstrip("/") + "/", dst.rstrip("/") + "/"])
    used0 = shutil.disk_usage(dst).used
    with tempfile.TemporaryFile(mode="w+") as errf:
        p = subprocess.Popen(cmd, stdout=errf, stderr=subprocess.STDOUT, text=True)
        while p.poll() is None:
            time.sleep(2)
            used1 = shutil.disk_usage(dst).used
            done_b = max(0, used1 - used0)
            if total_b > 0:
                done_b = min(done_b, total_b)
                frac = done_b / total_b
                cur_pct = int(pct_start + frac * (pct_end - pct_start))
                el = max(1.0, time.time() - t0)
                mbps = round(done_b / (1024 * 1024) / el, 1)
                progress_cb(
                    cur_pct,
                    f"{label}: {done_b / (1024 ** 3):.1f} GB / {total_gb:.1f} GB ({int(frac * 100)}%, {mbps} MB/s)",
                )
        if p.returncode != 0:
            errf.seek(0)
            out = errf.read()
            raise RuntimeError(f"rsync failed (exit {p.returncode}): {out[-200:]}")
    if total_b > 0:
        progress_cb(pct_end, f"{label}: {total_gb:.1f} GB / {total_gb:.1f} GB (100%)")


def build_stick(dev, variant="standard", drivers_mode="full", include_custom=False,
                custom_payload="", custom_passphrase="", skip_payload=False, apply_brand=False, brand_profile="", include_wifi=False, log_cb=None, progress_cb=None):
    """Partition, format, flash Linux image, copy pure-GRUB EFI & payload onto a USB stick."""
    t0 = time.time()
    def log(msg):
        if log_cb:
            log_cb(msg)
    def prog(pct, step):
        if progress_cb:
            progress_cb(pct, step)

    use_custom = bool(custom_payload) or bool(include_custom)
    cp_id = custom_payload or ("default" if include_custom else "")
    bp_id = (brand_profile or "").strip() or ("active" if apply_brand else "")

    if IS_WINDOWS:
        dnum = _win_disk_num(dev)
        args = ["-DiskNumber", str(dnum), "-ImageRoot", IMAGE_ROOT, "-Force"]
        if variant and variant != "standard":
            args += ["-Variant", variant]
        if drivers_mode == "skip":
            args.append("-SkipDrivers")
        elif drivers_mode == "generic":
            args.append("-GenericDriversOnly")
        if skip_payload:
            args.append("-SkipPayload")
        env_extra = {}
        if use_custom and not skip_payload:
            verify_custom_passphrase(custom_passphrase, payload_id=cp_id)
            kind, cpath = _find_custom_payload(payload_id=cp_id)
            args.append("-IncludeCustom")
            if kind == "encrypted" and cpath:
                args += ["-CustomPayloadFile", cpath]
            if custom_passphrase:
                env_extra["WB_CUSTOM_PASS"] = custom_passphrase
        if bp_id:
            bdir = br.get_profile_dir(bp_id)
            if bdir:
                args += ["-ApplyBrand", "-BrandDir", bdir]
        if include_wifi and os.path.isfile(nm.stick_wifi_path()) and nm.load_stick_wifi(mask_psk=True).get("count"):
            args += ["-WifiConfigFile", nm.stick_wifi_path()]
        prog(5, f"Launching Build-WipeBenchUSB.ps1 on Disk {dnum}…")
        _run_win_build_ps1(args, env_extra=env_extra, log_cb=log, progress_cb=prog)
        elapsed = round(time.time() - t0, 1)
        prog(100, f"Build complete in {elapsed}s")
        return {"dev": dev, "variant": variant, "drivers_mode": drivers_mode, "elapsed_s": elapsed}

    disks = {d["path"]: d for d in list_disks()}
    if dev not in disks:
        raise RuntimeError(f"Disk {dev} not found")
    d = disks[dev]
    if not d["eligible"]:
        raise RuntimeError(f"Refusing {dev}: {d['reason']}")

    mf_name = "wipebench-image.outside.json" if variant == "outside" else "wipebench-image.json"
    mf_path = os.path.join(IMAGE_ROOT, mf_name)
    if not os.path.isfile(mf_path):
        raise RuntimeError(f"Manifest not found: {mf_path}")
    mf = json.loads(open(mf_path, "r", encoding="utf-8-sig").read())
    linux_img = os.path.join(IMAGE_ROOT, mf["linux_image"])
    linux_bytes = int(mf.get("linux_part_bytes", 8589934592))
    if not os.path.isfile(linux_img):
        raise RuntimeError(f"Linux image missing: {linux_img}")

    pay_dir_pre = os.path.join(IMAGE_ROOT, mf.get("payload_dir", "payload"))
    if use_custom and not skip_payload:
        verify_custom_passphrase(custom_passphrase, pay_dir=pay_dir_pre, payload_id=cp_id)

    linux_mib = (linux_bytes + 1024 * 1024 - 1) // (1024 * 1024)
    p1_start = 1
    p1_end = 1 + 512  # 512 MiB pure-GRUB EFI partition (no WinPE!)
    p2_end = p1_end + linux_mib

    log(f"=== Building WipeBench ({variant}) on {dev} ({d['model']} {d['size_gb']} GB) ===")
    log(f"Options: drivers={drivers_mode}, custom={include_custom}, brand={apply_brand}, skip_payload={skip_payload}")

    prog(5, "Partitioning GPT (512 MiB EFI + 8 GiB Linux + NTFS)")
    _unmount_disk(dev, log_cb=log)
    _run(["wipefs", "-a", dev], log_cb=log)
    _run([
        "parted", "-s", dev,
        "mklabel", "gpt",
        "mkpart", "WB_EFI", "fat32", f"{p1_start}MiB", f"{p1_end}MiB",
        "set", "1", "esp", "on",
        "mkpart", "linux", "ext4", f"{p1_end}MiB", f"{p2_end}MiB",
        "mkpart", "WIPEBENCHNTFS", "ntfs", f"{p2_end}MiB", "100%",
        "set", "3", "msftdata", "on",
    ], log_cb=log)
    _run(["partprobe", dev], check=False)
    _run(["udevadm", "settle"], check=False)
    time.sleep(1)

    p1, p2, p3 = _part_path(dev, 1), _part_path(dev, 2), _part_path(dev, 3)

    prog(12, "Formatting P1 (FAT32 WB_EFI) & P3 (NTFS)")
    _run(["mkfs.vfat", "-F", "32", "-n", "WB_EFI", p1], log_cb=log)
    _run(["mkfs.ntfs", "-Q", "-L", "WIPEBENCHNTFS", p3], log_cb=log)

    prog(20, f"Flashing {mf['linux_image']} (8 GiB raw) -> {p2}")
    log(f"Writing {linux_img} -> {p2} (8 GiB)...")
    _run(["dd", f"if={linux_img}", f"of={p2}", "bs=4M", "conv=fsync"], log_cb=log)
    log("Linux ext4 partition written and synced.")

    mnt1 = tempfile.mkdtemp(prefix="wb-p1-")
    mnt3 = tempfile.mkdtemp(prefix="wb-p3-")
    try:
        prog(45, "Copying pure-GRUB UEFI boot files to P1")
        _run(["mount", p1, mnt1], log_cb=log)
        _stage_efi_boot(mnt1, mf, log_cb=log)
        _write_lock(mnt1, "efi", mf, variant, drivers_mode, skip_payload, include_custom)

        prog(55, "Mounting P3 (WIPEBENCHNTFS)")
        _run(["mount", "-t", "ntfs-3g", p3, mnt3], log_cb=log)

        if not skip_payload:
            pay_dir = os.path.join(IMAGE_ROOT, mf.get("payload_dir", "payload"))
            src_dir = os.path.join(pay_dir, "sources")
            if os.path.isdir(src_dir):
                prog(60, "Copying install.wim (sources/)")
                log("Copying payload/sources/ (install.wim)...")
                _copy_tree(src_dir, os.path.join(mnt3, "sources"), log_cb=log)

            # Copy Tools/ + guides from repo
            tools_src = os.path.join(REPO_ROOT, "tools")
            if os.path.isdir(tools_src):
                prog(68, "Copying WipeBench Tools/")
                tools_dst = os.path.join(mnt3, "Tools")
                os.makedirs(tools_dst, exist_ok=True)
                for fn in os.listdir(tools_src):
                    if fn.endswith((".ps1", ".sh")) and ".bak" not in fn:
                        shutil.copy2(os.path.join(tools_src, fn), os.path.join(tools_dst, fn))
                for doc in ("WipeBench-Operator-Guide.md", "README.md"):
                    dp = os.path.join(REPO_ROOT, doc)
                    if os.path.isfile(dp):
                        shutil.copy2(dp, os.path.join(tools_dst, doc))
                log("Tools/ populated on P3.")

            # Copy Kiosk installer bundle (allows any WipeBench stick to install a WipeBench Kiosk from GRUB)
            kiosk_src = os.path.join(pay_dir, "Kiosk")
            if os.path.isdir(kiosk_src):
                prog(70, "Copying WipeBench Kiosk installer bundle")
                log("Copying payload/Kiosk/ (for GRUB 'Install WipeBench Kiosk')...")
                _copy_tree(kiosk_src, os.path.join(mnt3, "Kiosk"), log_cb=log)
                log("Kiosk/ bundle populated on P3.")

            # Copy Drivers according to mode
            drv_src = os.path.join(pay_dir, "Drivers")
            drv_dst = os.path.join(mnt3, "Drivers")
            if drivers_mode == "full" and os.path.isdir(drv_src):
                prog(72, "Copying FULL Drivers library…")
                log("Copying full Drivers/ library...")
                _copy_tree(
                    drv_src, drv_dst, excludes=["$RECYCLE.BIN", "System Volume Information"],
                    log_cb=log, progress_cb=prog, pct_start=72, pct_end=92, label="Copying Drivers",
                )
                log("Full Drivers/ copy complete.")
            elif drivers_mode == "generic" and os.path.isdir(os.path.join(drv_src, ".generic")):
                prog(72, "Copying .generic fallback drivers (light stick)")
                log("Copying Drivers/.generic/ + metadata (light stick)...")
                os.makedirs(drv_dst, exist_ok=True)
                _copy_tree(os.path.join(drv_src, ".generic"), os.path.join(drv_dst, ".generic"), log_cb=log)
                for meta in ("sku-index.json", "match-rules.json"):
                    mp = os.path.join(drv_src, meta)
                    if os.path.isfile(mp):
                        shutil.copy2(mp, os.path.join(drv_dst, meta))
                log("Generic drivers copy complete.")
            else:
                log("Drivers skipped by request.")

            if use_custom:
                prog(92, f"Staging Custom Payload ({cp_id})")
                _stage_custom_payload(pay_dir, mnt3, passphrase=custom_passphrase, payload_id=cp_id, log_cb=log)

        _stage_branding(mnt3, apply_brand=bool(bp_id), brand_profile=bp_id, remove_if_none=True, log_cb=log)
        _stage_stick_wifi(mnt3, include_wifi=include_wifi, remove_if_false=True, log_cb=log)

        _write_lock(mnt3, "payload", mf, variant, drivers_mode, skip_payload, use_custom)
        prog(96, "Syncing and unmounting partitions")
        _run(["sync"], check=False)
    finally:
        subprocess.run(["umount", mnt1], check=False)
        subprocess.run(["umount", mnt3], check=False)
        shutil.rmtree(mnt1, ignore_errors=True)
        shutil.rmtree(mnt3, ignore_errors=True)

    elapsed = round(time.time() - t0, 1)
    prog(100, f"Build complete in {elapsed}s")
    log(f"=== SUCCESS: WipeBench ({variant}) built on {dev} in {elapsed}s ===")
    return {"dev": dev, "variant": variant, "drivers_mode": drivers_mode, "elapsed_s": elapsed}


def sync_drivers_to_stick(dev, drivers_mode="full", log_cb=None, progress_cb=None):
    """Mirror master Drivers/ (or .generic/ only) onto an existing WipeBench stick's P3."""
    t0 = time.time()
    def log(msg):
        if log_cb:
            log_cb(msg)
    def prog(pct, step):
        if progress_cb:
            progress_cb(pct, step)

    if IS_WINDOWS:
        dnum = _win_disk_num(dev)
        args = ["-DiskNumber", str(dnum), "-ImageRoot", IMAGE_ROOT, "-SyncDriversOnly", "-Force"]
        if drivers_mode == "generic":
            args.append("-GenericDriversOnly")
        prog(10, f"Syncing drivers ({drivers_mode}) to Disk {dnum}…")
        _run_win_build_ps1(args, log_cb=log, progress_cb=prog)
        elapsed = round(time.time() - t0, 1)
        prog(100, f"Drivers synced in {elapsed}s")
        return {"dev": dev, "drivers_mode": drivers_mode, "elapsed_s": elapsed}

    disks = {d["path"]: d for d in list_disks()}
    if dev not in disks:
        raise RuntimeError(f"Disk {dev} not found")
    d = disks[dev]
    if not d["eligible"]:
        raise RuntimeError(f"Refusing {dev}: {d['reason']}")

    # Locate NTFS payload partition (usually P3)
    out = subprocess.check_output(["lsblk", "-J", "-o", "NAME,PATH,FSTYPE,LABEL,TYPE", dev], text=True)
    devs = json.loads(out).get("blockdevices") or []
    parts = (devs[0].get("children") if devs else None) or [b for b in devs if b.get("type") == "part"]
    ntfs_part = None
    for p in parts:
        if (p.get("label") or "") == "WIPEBENCHNTFS" or (p.get("fstype") or "").lower() == "ntfs":
            ntfs_part = p["path"]
            break
    if not ntfs_part:
        raise RuntimeError(f"No WIPEBENCHNTFS partition found on {dev}")

    _unmount_disk(dev, log_cb=log)
    mnt3 = tempfile.mkdtemp(prefix="wb-sync-")
    try:
        prog(10, f"Mounting {ntfs_part}")
        _run(["mount", "-t", "ntfs-3g", ntfs_part, mnt3], log_cb=log)
        if not os.path.isfile(os.path.join(mnt3, "WIPEBENCH_USB.lock")):
            raise RuntimeError(f"{ntfs_part} has no WIPEBENCH_USB.lock - refusing to touch non-WipeBench disk!")

        drv_src = os.path.join(IMAGE_ROOT, "payload", "Drivers")
        drv_dst = os.path.join(mnt3, "Drivers")
        os.makedirs(drv_dst, exist_ok=True)
        if drivers_mode == "generic":
            prog(25, "Syncing .generic drivers to stick")
            log(f"Mirroring .generic drivers -> {ntfs_part}/Drivers/.generic ...")
            _copy_tree(os.path.join(drv_src, ".generic"), os.path.join(drv_dst, ".generic"), delete=True, log_cb=log)
            for meta in ("sku-index.json", "match-rules.json"):
                mp = os.path.join(drv_src, meta)
                if os.path.isfile(mp):
                    shutil.copy2(mp, os.path.join(drv_dst, meta))
        else:
            prog(25, "Mirroring FULL Drivers/ to stick")
            log(f"Mirroring master Drivers/ -> {ntfs_part}/Drivers/ ...")
            _copy_tree(
                drv_src, drv_dst, excludes=["$RECYCLE.BIN", "System Volume Information"], delete=True,
                log_cb=log, progress_cb=prog, pct_start=25, pct_end=94, label="Syncing Drivers",
            )

        prog(95, "Syncing & unmounting")
        _run(["sync"], check=False)
    finally:
        subprocess.run(["umount", mnt3], check=False)
        shutil.rmtree(mnt3, ignore_errors=True)

    elapsed = round(time.time() - t0, 1)
    prog(100, f"Drivers synced in {elapsed}s")
    log(f"=== SUCCESS: Synced drivers ({drivers_mode}) to {dev} in {elapsed}s ===")
    return {"dev": dev, "drivers_mode": drivers_mode, "elapsed_s": elapsed}


def upgrade_stick(dev, variant="standard", drivers_mode="full", include_wim=False, include_kiosk=True,
                  include_custom=False, custom_payload="", custom_passphrase="", force_p2=False, apply_brand=False, brand_profile="", include_wifi=False, log_cb=None, progress_cb=None):
    """Upgrade an existing WipeBench USB stick in-place (P1 EFI/GRUB + P2 Linux + P3 Tools/Kiosk/Drivers) while preserving Evidence/."""
    t0 = time.time()
    def log(msg):
        if log_cb:
            log_cb(msg)
    def prog(pct, step):
        if progress_cb:
            progress_cb(pct, step)

    use_custom = bool(custom_payload) or bool(include_custom)
    cp_id = custom_payload or ("default" if include_custom else "")
    bp_id = (brand_profile or "").strip() or ("active" if apply_brand else "")

    if IS_WINDOWS:
        dnum = _win_disk_num(dev)
        args = ["-DiskNumber", str(dnum), "-ImageRoot", IMAGE_ROOT, "-UpgradeInPlace", "-Force"]
        if variant and variant != "standard":
            args += ["-Variant", variant]
        if drivers_mode == "skip":
            args.append("-SkipDrivers")
        elif drivers_mode == "generic":
            args.append("-GenericDriversOnly")
        if include_wim:
            args.append("-IncludeWimOnUpgrade")
        if force_p2:
            args.append("-ForceLinuxFlash")
        env_extra = {}
        if use_custom:
            verify_custom_passphrase(custom_passphrase, payload_id=cp_id)
            kind, cpath = _find_custom_payload(payload_id=cp_id)
            args.append("-IncludeCustom")
            if kind == "encrypted" and cpath:
                args += ["-CustomPayloadFile", cpath]
            if custom_passphrase:
                env_extra["WB_CUSTOM_PASS"] = custom_passphrase
        if bp_id:
            bdir = br.get_profile_dir(bp_id)
            if bdir:
                args += ["-ApplyBrand", "-BrandDir", bdir]
        if include_wifi and os.path.isfile(nm.stick_wifi_path()) and nm.load_stick_wifi(mask_psk=True).get("count"):
            args += ["-WifiConfigFile", nm.stick_wifi_path()]
        prog(5, f"Upgrading WipeBench stick on Disk {dnum}…")
        _run_win_build_ps1(args, env_extra=env_extra, log_cb=log, progress_cb=prog)
        elapsed = round(time.time() - t0, 1)
        prog(100, f"Upgrade complete in {elapsed}s")
        return {"dev": dev, "variant": variant, "drivers_mode": drivers_mode, "elapsed_s": elapsed}

    disks = {d["path"]: d for d in list_disks()}
    if dev not in disks:
        raise RuntimeError(f"Disk {dev} not found")
    d = disks[dev]
    if not d["eligible"]:
        raise RuntimeError(f"Refusing {dev}: {d['reason']}")

    mf_name = "wipebench-image.outside.json" if variant == "outside" else "wipebench-image.json"
    mf_path = os.path.join(IMAGE_ROOT, mf_name)
    if not os.path.isfile(mf_path):
        raise RuntimeError(f"Manifest not found: {mf_path}")
    mf = json.loads(open(mf_path, "r", encoding="utf-8-sig").read())
    linux_img = os.path.join(IMAGE_ROOT, mf["linux_image"])
    linux_bytes = int(mf.get("linux_part_bytes", 8589934592))
    if not os.path.isfile(linux_img):
        raise RuntimeError(f"Linux image missing: {linux_img}")

    out = subprocess.check_output(["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,FSTYPE,LABEL,TYPE", dev], text=True)
    devs = json.loads(out).get("blockdevices") or []
    parts = (devs[0].get("children") if devs else None) or [b for b in devs if b.get("type") == "part"]
    if len(parts) < 3:
        raise RuntimeError(f"{dev} does not have the 3-partition WipeBench layout (WINPE + Linux + WIPEBENCHNTFS). Use BUILD NEW STICK instead.")

    p1 = parts[0]["path"]
    p2 = parts[1]["path"]
    p2_bytes = int(parts[1].get("size") or 0)
    p3 = parts[2]["path"]
    if p2_bytes < linux_bytes:
        raise RuntimeError(f"P2 ({p2}) is {p2_bytes // (1024**2)} MiB, smaller than {linux_bytes // (1024**2)} MiB Linux image. Use BUILD NEW STICK.")

    pay_dir_pre = os.path.join(IMAGE_ROOT, mf.get("payload_dir", "payload"))
    if use_custom:
        verify_custom_passphrase(custom_passphrase, pay_dir=pay_dir_pre, payload_id=cp_id)

    log(f"=== Upgrading existing WipeBench stick {dev} ({d['model']} {d['size_gb']} GB) ===")
    log(f"Variant={variant}, drivers={drivers_mode}, include_wim={include_wim}, include_kiosk={include_kiosk} (Evidence/ preserved)")

    _unmount_disk(dev, log_cb=log)

    # Verify it really is a WipeBench stick before touching P2
    mnt1 = tempfile.mkdtemp(prefix="wb-up1-")
    mnt3 = tempfile.mkdtemp(prefix="wb-up3-")
    try:
        prog(5, "Verifying existing WipeBench stick layout")
        _run(["mount", p1, mnt1], log_cb=log)
        _run(["mount", "-t", "ntfs-3g", p3, mnt3], log_cb=log)
        has_lock = os.path.isfile(os.path.join(mnt1, "WIPEBENCH_USB.lock")) or os.path.isfile(os.path.join(mnt3, "WIPEBENCH_USB.lock"))
        has_labels = ("WB_EFI" in (d.get("labels") or [])) or ("WINPE" in (d.get("labels") or [])) or ("WIPEBENCHNTFS" in (d.get("labels") or []))
        if not (has_lock or has_labels):
            raise RuntimeError(f"{dev} has no WIPEBENCH_USB.lock or WB_EFI/WIPEBENCHNTFS labels — refusing to upgrade non-WipeBench disk!")

        # Check existing stick Linux version & SHA-256 before reflashing 8 GiB P2
        existing_lock = {}
        for lp in (os.path.join(mnt1, "WIPEBENCH_USB.lock"), os.path.join(mnt3, "WIPEBENCH_USB.lock")):
            if os.path.isfile(lp):
                try:
                    existing_lock = json.loads(open(lp, "r", encoding="utf-8-sig").read())
                    break
                except Exception:
                    pass
        stick_ver, stick_build = _read_ext4_version(p2)
        stick_var = (existing_lock.get("variant") or "").strip()
        stick_sha = (existing_lock.get("linux_sha256") or "").strip().upper()
        kiosk_sha = (mf.get("linux_sha256") or "").strip().upper()
        p2_current = (
            (not force_p2)
            and bool(stick_ver)
            and (stick_ver == wbver.VERSION)
            and (stick_build == wbver.BUILD)
            and ((not stick_var) or (stick_var == variant))
            and ((not kiosk_sha) or (not stick_sha) or (stick_sha == kiosk_sha))
        )
        log(f"Version check: stick={stick_ver or 'unknown'} ({stick_build or '-'}) vs Kiosk=v{wbver.VERSION} ({wbver.BUILD})")

        # 1. Update P1 (pure-GRUB UEFI boot tree, removing legacy WinPE bloat if present)
        prog(15, "Updating P1 (pure-GRUB UEFI boot + HiDPI menu)")
        _stage_efi_boot(mnt1, mf, log_cb=log)
        for legacy in ("sources", "SMS", "DellCleaner.ps1", "SurfaceDataEraser.ps1", "bootmgr", "bootmgr.efi"):
            lp_old = os.path.join(mnt1, legacy)
            if os.path.isdir(lp_old):
                shutil.rmtree(lp_old, ignore_errors=True)
            elif os.path.isfile(lp_old):
                try:
                    os.remove(lp_old)
                except OSError:
                    pass
        _write_lock(mnt1, "efi", mf, variant, drivers_mode, False, include_custom)
        subprocess.run(["umount", mnt1], check=True)

        # 2. Reflash P2 (Linux Live/Install Kiosk + nwipe engine) — skip 8 GiB dd if already current!
        if p2_current:
            prog(58, f"P2 already at latest (v{stick_ver}) — skipping 8 GiB reflash")
            log(f"P2 Linux image already matches latest v{stick_ver} ({stick_build}, sha256={kiosk_sha[:12]}...) — skipping 8 GiB reflash.")
        else:
            prog(30, f"Reflashing P2 ({mf['linux_image']}, 8 GiB)")
            log(f"Flashing {linux_img} -> {p2} ...")
            _run(["dd", f"if={linux_img}", f"of={p2}", "bs=4M", "conv=fsync"], log_cb=log)
            log("P2 Linux partition upgraded.")

        # 3. Update P3 (Tools/, Kiosk/, optional install.wim, and Drivers/ — NEVER touching Evidence/)
        pay_dir = os.path.join(IMAGE_ROOT, mf.get("payload_dir", "payload"))
        tools_src = os.path.join(REPO_ROOT, "tools")
        if os.path.isdir(tools_src):
            prog(60, "Updating P3 Tools/")
            tools_dst = os.path.join(mnt3, "Tools")
            os.makedirs(tools_dst, exist_ok=True)
            for fn in os.listdir(tools_src):
                if fn.endswith((".ps1", ".sh")) and ".bak" not in fn:
                    shutil.copy2(os.path.join(tools_src, fn), os.path.join(tools_dst, fn))
            log("P3 Tools/ updated.")

        if include_kiosk:
            kiosk_src = os.path.join(pay_dir, "Kiosk")
            if os.path.isdir(kiosk_src):
                prog(66, "Updating P3 Kiosk/ offline installer bundle")
                log("Updating P3 Kiosk/ bundle...")
                _copy_tree(kiosk_src, os.path.join(mnt3, "Kiosk"), delete=True, log_cb=log)
                log("P3 Kiosk/ updated.")

        if include_wim:
            src_dir = os.path.join(pay_dir, "sources")
            if os.path.isdir(src_dir):
                prog(72, "Updating P3 sources/install.wim")
                log("Updating P3 sources/install.wim...")
                _copy_tree(src_dir, os.path.join(mnt3, "sources"), log_cb=log)

        drv_src = os.path.join(pay_dir, "Drivers")
        drv_dst = os.path.join(mnt3, "Drivers")
        if drivers_mode == "full" and os.path.isdir(drv_src):
            prog(76, "Syncing FULL Drivers/ to P3 (Evidence/ untouched)")
            log("Syncing full Drivers/ -> P3/Drivers/ ...")
            _copy_tree(
                drv_src, drv_dst, excludes=["$RECYCLE.BIN", "System Volume Information"], delete=True,
                log_cb=log, progress_cb=prog, pct_start=76, pct_end=95, label="Syncing Drivers",
            )
        elif drivers_mode == "generic" and os.path.isdir(os.path.join(drv_src, ".generic")):
            prog(80, "Syncing .generic Drivers/ to P3")
            os.makedirs(drv_dst, exist_ok=True)
            _copy_tree(os.path.join(drv_src, ".generic"), os.path.join(drv_dst, ".generic"), delete=True, log_cb=log)
            for meta in ("sku-index.json", "match-rules.json"):
                mp = os.path.join(drv_src, meta)
                if os.path.isfile(mp):
                    shutil.copy2(mp, os.path.join(drv_dst, meta))

        if use_custom:
            prog(94, f"Staging Custom Payload ({cp_id})")
            _stage_custom_payload(pay_dir, mnt3, passphrase=custom_passphrase, payload_id=cp_id, log_cb=log)

        _stage_branding(mnt3, apply_brand=bool(bp_id), brand_profile=bp_id, remove_if_none=True, log_cb=log)
        _stage_stick_wifi(mnt3, include_wifi=include_wifi, remove_if_false=True, log_cb=log)

        _write_lock(mnt3, "payload", mf, variant, drivers_mode, False, use_custom)
        prog(96, "Syncing and unmounting")
        _run(["sync"], check=False)
    finally:
        subprocess.run(["umount", mnt1], check=False)
        subprocess.run(["umount", mnt3], check=False)
        shutil.rmtree(mnt1, ignore_errors=True)
        shutil.rmtree(mnt3, ignore_errors=True)

    elapsed = round(time.time() - t0, 1)
    prog(100, f"Upgrade complete in {elapsed}s")
    log(f"=== SUCCESS: Upgraded WipeBench stick {dev} ({variant}) in {elapsed}s ===")
    return {"dev": dev, "variant": variant, "drivers_mode": drivers_mode, "elapsed_s": elapsed}


def _decode_wsl_bytes(b):
    if not b:
        return ""
    if b"\x00" in b:
        return b.decode("utf-16-le", errors="ignore").replace("\x00", "").strip()
    return b.decode("utf-8", errors="ignore").strip()


def wsl_status():
    """Inspect Windows WSL2 state, BIOS virtualization readiness, and pending servicing reboot."""
    if not IS_WINDOWS:
        return {"available": False, "installed": False, "virt_disabled": False, "reboot_pending": False, "note": ""}

    wsl = r"C:\Program Files\WSL\wsl.exe" if os.path.isfile(r"C:\Program Files\WSL\wsl.exe") else (shutil.which("wsl.exe") or shutil.which("wsl"))
    installed = os.path.isfile(r"C:\Program Files\WSL\wsl.exe")
    virt_disabled = False
    reboot_pending = False
    distros = []

    try:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending"):
                reboot_pending = True
        except OSError:
            pass
    except Exception:
        pass

    if wsl:
        try:
            r = subprocess.run([wsl, "-l", "-q"], capture_output=True, timeout=6)
            txt = _decode_wsl_bytes(r.stdout)
            if r.returncode == 0 and txt:
                distros = [
                    ln.strip() for ln in txt.splitlines()
                    if ln.strip() and not ln.strip().lower().startswith("docker-desktop") and "has no installed" not in ln.lower()
                ]
                if distros:
                    installed = True
        except Exception:
            pass
        try:
            rv = subprocess.run([wsl, "--version"], capture_output=True, timeout=6)
            if rv.returncode == 0:
                installed = True
        except Exception:
            pass
        try:
            rs = subprocess.run([wsl, "--status"], capture_output=True, timeout=6)
            stxt = (_decode_wsl_bytes(rs.stdout) + "\n" + _decode_wsl_bytes(rs.stderr)).lower()
            if "virtualization is not enabled" in stxt or "enablevirtualization" in stxt:
                virt_disabled = True
        except Exception:
            pass

    available = installed and (len(distros) > 0) and (not virt_disabled)
    note = ""
    if installed and virt_disabled:
        note = "WSL2 installed, but BIOS virtualization (AMD SVM Mode / Intel VT-x) is disabled — enable in UEFI/BIOS and reboot for local builds (prebuilt GitHub Releases still work without WSL2)."
        if reboot_pending:
            note += " A Windows reboot is also pending."
    elif installed and not distros:
        if reboot_pending:
            note = "WSL2 installed (Windows reboot pending). Reboot and run 'wsl --install -d Debian' for local builds, or use Download Latest from GitHub Releases."
        else:
            note = "WSL2 installed with no Linux distro in this admin profile — run 'wsl --install -d Debian' for local builds, or use Download Latest from GitHub Releases."
    return {
        "available": available,
        "installed": installed,
        "virt_disabled": virt_disabled,
        "reboot_pending": reboot_pending,
        "note": note,
    }


def wsl_available():
    """Return True if WSL2 is installed, BIOS virtualization is enabled, and a usable Linux distro exists."""
    return bool(wsl_status()["available"])


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _github_latest_release():
    req = urllib.request.Request(
        GITHUB_RELEASES_API,
        headers={"User-Agent": _UA, "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        rel = json.loads(resp.read().decode("utf-8"))
    assets = {a["name"]: a for a in (rel.get("assets") or [])}
    return {
        "tag": rel.get("tag_name", ""),
        "name": rel.get("name", ""),
        "published_at": (rel.get("published_at") or "")[:10],
        "html_url": rel.get("html_url", ""),
        "assets": {
            k: {
                "name": k,
                "url": v.get("browser_download_url", ""),
                "size_mb": round(int(v.get("size") or 0) / (1024 * 1024), 1),
                "size_bytes": int(v.get("size") or 0),
            }
            for k, v in assets.items()
        },
    }


def linux_image_status(check_remote=False):
    """Inspect local Linux OS image + pure-GRUB EFI tree, WSL availability, and optional latest GitHub Release."""
    mf_path = os.path.join(IMAGE_ROOT, "wipebench-image.json")
    img_path = os.path.join(IMAGE_ROOT, "linux-part.img")
    efi_ok = os.path.isdir(os.path.join(IMAGE_ROOT, "efi", "EFI", "Boot"))
    mf = {}
    if os.path.isfile(mf_path):
        try:
            mf = json.loads(open(mf_path, "r", encoding="utf-8-sig").read())
        except Exception:
            pass
    ws = wsl_status() if IS_WINDOWS else {"available": False, "installed": False, "virt_disabled": False, "reboot_pending": False, "note": ""}
    out = {
        "image_root": IMAGE_ROOT,
        "has_linux_img": os.path.isfile(img_path),
        "linux_img_gb": round(os.path.getsize(img_path) / (1024 ** 3), 2) if os.path.isfile(img_path) else 0,
        "has_efi": efi_ok,
        "version": mf.get("version", ""),
        "linux_sha256": (mf.get("linux_sha256") or "")[:16],
        "amended_utc": mf.get("amended_utc") or mf.get("captured_utc") or "",
        "is_windows": IS_WINDOWS,
        "wsl_available": ws["available"],
        "wsl_installed": ws["installed"],
        "wsl_virt_disabled": ws["virt_disabled"],
        "wsl_reboot_pending": ws["reboot_pending"],
        "wsl_note": ws["note"],
        "remote": None,
    }
    if check_remote:
        try:
            out["remote"] = _github_latest_release()
        except Exception as e:
            out["remote_error"] = str(e)
    return out


def download_linux_release(log_cb=None, progress_cb=None):
    """Download & verify clean generic linux-part.img + efi/ from the latest WipeBench GitHub Release."""
    def log(m):
        if log_cb:
            log_cb(m)
    def prog(pct, step):
        if progress_cb:
            progress_cb(pct, step)

    prog(4, "Querying latest WipeBench GitHub Release…")
    rel = _github_latest_release()
    assets = rel["assets"]
    log(f"Latest release: {rel['tag']} ({rel['name']}, published {rel['published_at']})")

    img_asset = None
    for cand in ("linux-part.img.tar.zst", "linux-part.img.zst", "linux-part.img.gz", "linux-part.img"):
        if cand in assets:
            img_asset = assets[cand]
            break
    if not img_asset:
        raise RuntimeError(f"Release {rel['tag']} has no linux-part.img* asset yet.")

    os.makedirs(WORK_DIR, exist_ok=True)
    os.makedirs(IMAGE_ROOT, exist_ok=True)
    stage = tempfile.mkdtemp(prefix="wb-ghrel-", dir=WORK_DIR)
    try:
        def _dl(asset, pct_lo, pct_hi, label):
            dest = os.path.join(stage, asset["name"])
            req = urllib.request.Request(asset["url"], headers={"User-Agent": _UA})
            total = asset["size_bytes"]
            got = 0
            last_p = pct_lo
            log(f"Downloading {asset['name']} ({asset['size_mb']} MB)...")
            with urllib.request.urlopen(req, timeout=180) as resp:
                total = int(resp.headers.get("Content-Length") or total or 0)
                with open(dest, "wb") as f:
                    while True:
                        chunk = resp.read(2 * 1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        if total > 0:
                            p = pct_lo + int((pct_hi - pct_lo) * got / total)
                            if p >= last_p + 2:
                                last_p = p
                                prog(p, f"{label}: {round(got/1e6,1)} / {round(total/1e6,1)} MB")
            return dest

        sums = {}
        if "SHA256SUMS.txt" in assets:
            prog(6, "Downloading SHA256SUMS.txt…")
            sp = _dl(assets["SHA256SUMS.txt"], 6, 8, "SHA256SUMS.txt")
            for ln in open(sp, "r", encoding="utf-8", errors="ignore"):
                parts = ln.strip().split()
                if len(parts) >= 2:
                    sums[parts[1].lstrip("*")] = parts[0].upper()

        img_dl = _dl(img_asset, 10, 68, f"Downloading {img_asset['name']}")
        efi_dl = _dl(assets["efi.tar.gz"], 68, 74, "Downloading efi.tar.gz") if "efi.tar.gz" in assets else None
        mf_dl = _dl(assets["wipebench-image.json"], 74, 76, "Downloading manifest") if "wipebench-image.json" in assets else None

        prog(77, "Verifying SHA-256 checksums…")
        for fp in filter(None, [img_dl, efi_dl, mf_dl]):
            fn = os.path.basename(fp)
            expected = sums.get(fn)
            if expected:
                got = _sha256_file(fp)
                if got != expected:
                    raise RuntimeError(f"SHA-256 mismatch for {fn}! Expected {expected[:16]}, got {got[:16]}")
                log(f"SHA-256 verified OK: {fn} ({got[:16]}...)")

        prog(82, f"Extracting {img_asset['name']} -> linux-part.img…")
        out_img = os.path.join(IMAGE_ROOT, "linux-part.img")
        tmp_img = os.path.join(stage, "linux-part.img")
        iname = img_asset["name"].lower()
        tar_bin = "tar.exe" if IS_WINDOWS else "tar"
        if iname.endswith(".tar.zst"):
            cmd = [tar_bin, "-xf", img_dl, "-C", stage] if IS_WINDOWS else [tar_bin, "--zstd", "-xf", img_dl, "-C", stage]
            _run(cmd, log_cb=log)
        elif iname.endswith(".zst"):
            if shutil.which("zstd"):
                _run(["zstd", "-d", "-f", img_dl, "-o", tmp_img], log_cb=log)
            else:
                raise RuntimeError("zstd binary required to decompress raw .zst image")
        elif iname.endswith(".gz"):
            import gzip
            with gzip.open(img_dl, "rb") as src_f, open(tmp_img, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f, 4 * 1024 * 1024)
        else:
            shutil.move(img_dl, tmp_img)

        if not os.path.isfile(tmp_img):
            raise RuntimeError("Decompression did not produce linux-part.img")
        if "linux-part.img" in sums:
            got_raw = _sha256_file(tmp_img)
            if got_raw != sums["linux-part.img"]:
                raise RuntimeError(f"Extracted linux-part.img SHA-256 mismatch! Got {got_raw[:16]}")
            log(f"Extracted linux-part.img SHA-256 OK ({got_raw[:16]}...)")
        shutil.move(tmp_img, out_img)

        if efi_dl:
            prog(92, "Extracting pure-GRUB efi/ boot tree…")
            efi_stage = os.path.join(stage, "efi_extract")
            os.makedirs(efi_stage, exist_ok=True)
            _run([tar_bin, "-xzf", efi_dl, "-C", efi_stage], log_cb=log)
            src_efi = os.path.join(efi_stage, "efi") if os.path.isdir(os.path.join(efi_stage, "efi", "EFI")) else efi_stage
            dst_efi = os.path.join(IMAGE_ROOT, "efi")
            if os.path.isdir(dst_efi):
                shutil.rmtree(dst_efi)
            shutil.move(src_efi, dst_efi)
            log(f"Installed pure-GRUB boot tree -> {dst_efi}")

        if mf_dl:
            shutil.copy2(mf_dl, os.path.join(IMAGE_ROOT, "wipebench-image.json"))
        else:
            mf = {
                "version": rel["tag"].lstrip("v"),
                "captured_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "linux_image": "linux-part.img",
                "linux_part_bytes": os.path.getsize(out_img),
                "linux_sha256": _sha256_file(out_img),
                "efi_dir": "efi",
                "payload_dir": "payload",
            }
            with open(os.path.join(IMAGE_ROOT, "wipebench-image.json"), "w", encoding="utf-8") as f:
                json.dump(mf, f, indent=2)

        prog(100, f"Installed WipeBench Linux image {rel['tag']}")
        log(f"=== SUCCESS: Downloaded & verified WipeBench Linux image ({rel['tag']}) ===")
        return linux_image_status(check_remote=False)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def build_linux_wsl(log_cb=None, progress_cb=None):
    """Build a fresh clean generic linux-part.img locally via tools/build-linux-image.sh (WSL2 on Windows or native Linux)."""
    def log(m):
        if log_cb:
            log_cb(m)
    def prog(pct, step):
        if progress_cb:
            progress_cb(pct, step)

    script = os.path.join(REPO_ROOT, "tools", "build-linux-image.sh")
    if not os.path.isfile(script):
        raise RuntimeError(f"tools/build-linux-image.sh not found at {script}")

    os.makedirs(IMAGE_ROOT, exist_ok=True)
    if IS_WINDOWS:
        ws = wsl_status()
        if ws["virt_disabled"]:
            raise RuntimeError("WSL2 is installed, but BIOS hardware virtualization (AMD SVM Mode / Intel VT-x) is disabled. Enable virtualization in UEFI/BIOS and reboot — or click Download Latest to fetch the prebuilt Linux image from GitHub Releases without WSL2.")
        if not ws["available"]:
            if ws["installed"] and ws["reboot_pending"]:
                raise RuntimeError("WSL2 is installed, but a Windows reboot is pending. Reboot Windows and run 'wsl --install -d Debian', or click Download Latest from GitHub Releases.")
            if ws["installed"]:
                raise RuntimeError("WSL2 is installed, but no Linux distro is registered in this admin profile. Run 'wsl --install -d Debian', or click Download Latest from GitHub Releases.")
            raise RuntimeError("WSL2 with a Linux distro is not installed. Run Start-WipeBenchKiosk.ps1 to install WSL2, or use Download Latest from GitHub Release instead.")
        def _to_wsl(p):
            ap = os.path.abspath(p).replace("\\", "/")
            m = re.match(r"^([A-Za-z]):/(.*)$", ap)
            return f"/mnt/{m.group(1).lower()}/{m.group(2)}" if m else ap
        wsl_script = _to_wsl(script)
        wsl_out = _to_wsl(IMAGE_ROOT)
        prog(5, "Starting local Debian 13 Linux image build inside WSL2…")
        log(f"Running inside WSL2: bash {wsl_script} --out {wsl_out}")
        cmd = ["wsl.exe", "-u", "root", "--", "bash", wsl_script, "--out", wsl_out]
    else:
        prog(5, "Starting local Debian 13 Linux image build…")
        cmd = ["bash", script, "--out", IMAGE_ROOT]

    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    tail = []
    pct = 10
    for line in p.stdout:
        s = line.rstrip("\r\n")
        if not s:
            continue
        tail.append(s)
        if len(tail) > 15:
            tail.pop(0)
        log(s)
        if s.startswith("===") or s.startswith("["):
            pct = min(94, pct + 8)
            prog(pct, s.strip("= ").strip()[:80])
    rc = p.wait()
    if rc != 0:
        raise RuntimeError(f"Linux image build failed (exit {rc}): " + " | ".join(tail[-4:]))
    prog(100, "Local Linux OS image build complete!")
    return linux_image_status(check_remote=False)


if __name__ == "__main__":
    import pprint
    pprint.pprint({"disks": list_disks(), "variants": list_variants()})
