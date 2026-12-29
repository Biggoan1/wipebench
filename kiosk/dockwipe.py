#!/usr/bin/env python3
"""dockwipe.py - Erase NVMe or SATA drives in the xiaobi Bi-MS02 JMicron USB dock.

Erase flow (fastest NIST 800-88 Purge first, automatic NIST 800-88 Clear overwrite fallback):
  1. NVMe drives via JMicron SG_IO passthrough:
       NVMe Sanitize (block erase) -> Sanitize (crypto erase) -> Format NVM (SES=1)
       => NIST 800-88 Purge (~5-15s; Format NVM logged as Clear)
  2. SATA SSDs supporting ATA Sanitize via JMicron SAT passthrough (hdparm):
       ATA Sanitize Block Erase -> ATA Sanitize Crypto Scramble
       => NIST 800-88 Purge (~15-60s)
       (Note: ATA Security Erase is NOT attempted over the JMicron USB bridge because
       the bridge drops SECURITY ERASE UNIT with sense errors.)
  3. Automatic fallback to nwipe (--autonuke --nogui --method=zero --verify=last --noblank)
     addressed by exact /dev/sdX path (never fragile BIOS index), saving full erasure
     logs to /var/lib/dockwipe/certificates/
       => NIST 800-88 Clear (1-pass zeroes + full read-back verify)

Every erase is verified with 65x 1 MB samples and appended to /var/lib/dockwipe/wipe-log.csv.
"""
import argparse, csv, glob, json, os, re, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/usr/local/sbin")
import jmnvme as j

IS_WINDOWS = (os.name == "nt")
_IMG_ROOT = os.environ.get("WIPEBENCH_IMAGES", r"C:\WipeBenchImages" if IS_WINDOWS else "/srv/wipebench/images")
LOG_DIR = os.path.join(_IMG_ROOT, "logs") if IS_WINDOWS else "/var/lib/dockwipe"
LOG = os.path.join(LOG_DIR, "wipe-log.csv")
CERT_DIR = os.path.join(LOG_DIR, "certificates")
ATA_TEMP_PASS = "WipeBench"
POLICY_PATHS = (
    [os.path.join(_IMG_ROOT, "config", "wipe-policy.json"), os.path.join(LOG_DIR, "wipe-policy.json")]
    if IS_WINDOWS
    else ["/etc/wipebench-kiosk/wipe-policy.json", os.path.join(LOG_DIR, "wipe-policy.json")]
)

OVERWRITE_METHODS = {
    "zero": {
        "nwipe_arg": "zero",
        "label": "NIST 800-88 Clear (1-pass zeros)",
        "short": "NIST Clear (zero)",
        "standard": "NIST 800-88 Clear",
        "passes": 1,
        "expect_zero": True,
    },
    "one": {
        "nwipe_arg": "one",
        "label": "1-Pass Ones (0xFF)",
        "short": "1-Pass Ones",
        "standard": "NIST 800-88 Clear (0xFF)",
        "passes": 1,
        "expect_zero": False,
    },
    "random": {
        "nwipe_arg": "random",
        "label": "1-Pass PRNG Random Stream",
        "short": "PRNG Random",
        "standard": "NIST 800-88 Clear (PRNG)",
        "passes": 1,
        "expect_zero": False,
    },
    "dodshort": {
        "nwipe_arg": "dodshort",
        "label": "DoD 5220.22-M Short (3-pass)",
        "short": "DoD 3-Pass",
        "standard": "DoD 5220.22-M (3-pass)",
        "passes": 3,
        "expect_zero": False,
    },
    "dod": {
        "nwipe_arg": "dod522022m",
        "label": "DoD 5220.22-M (7-pass)",
        "short": "DoD 7-Pass",
        "standard": "DoD 5220.22-M (7-pass)",
        "passes": 7,
        "expect_zero": False,
    },
    "ops2": {
        "nwipe_arg": "ops2",
        "label": "RCMP TSSIT OPS-II (7-pass)",
        "short": "RCMP OPS-II",
        "standard": "RCMP TSSIT OPS-II",
        "passes": 7,
        "expect_zero": False,
    },
    "gutmann": {
        "nwipe_arg": "gutmann",
        "label": "Gutmann (35-pass)",
        "short": "Gutmann 35-Pass",
        "standard": "Gutmann 35-pass",
        "passes": 35,
        "expect_zero": False,
    },
}

DEFAULT_WIPE_POLICY = {
    "firmware_purge_first": True,
    "overwrite_method": "zero",
    "verify_mode": "last",
}


def load_wipe_policy():
    """Load persisted wipe method policy (shared by Dock Wipe and WipeBench 2.0)."""
    pol = dict(DEFAULT_WIPE_POLICY)
    for p in POLICY_PATHS:
        if os.path.isfile(p):
            try:
                data = json.loads(open(p, "r", encoding="utf-8").read())
                if isinstance(data, dict):
                    if "firmware_purge_first" in data:
                        pol["firmware_purge_first"] = bool(data["firmware_purge_first"])
                    if data.get("overwrite_method") in OVERWRITE_METHODS:
                        pol["overwrite_method"] = data["overwrite_method"]
                    if data.get("verify_mode") in ("last", "all", "off"):
                        pol["verify_mode"] = data["verify_mode"]
                break
            except Exception:
                pass
    meta = OVERWRITE_METHODS[pol["overwrite_method"]]
    pol["method_label"] = meta["label"]
    pol["method_short"] = meta["short"]
    pol["method_standard"] = meta["standard"]
    pol["expect_zero"] = meta["expect_zero"]
    return pol


def save_wipe_policy(firmware_purge_first=True, overwrite_method="zero", verify_mode="last"):
    """Validate and persist wipe method policy to /etc/wipebench-kiosk/ (or /var/lib/dockwipe/ in Live mode)."""
    if overwrite_method not in OVERWRITE_METHODS:
        raise RuntimeError(f"Unsupported overwrite method: {overwrite_method}")
    if verify_mode not in ("last", "all", "off"):
        raise RuntimeError(f"Unsupported verify mode: {verify_mode}")
    payload = {
        "firmware_purge_first": bool(firmware_purge_first),
        "overwrite_method": overwrite_method,
        "verify_mode": verify_mode,
    }
    saved_to = None
    for p in POLICY_PATHS:
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp, p)
            saved_to = p
            break
        except OSError:
            continue
    if not saved_to:
        raise RuntimeError("Could not persist wipe-policy.json")
    out = load_wipe_policy()
    out["saved_to"] = saved_to
    return out

COLS = [
    "timestamp_utc", "host_vendor", "host_model", "host_serial", "device",
    "drive_model", "drive_serial", "size_bytes", "technique", "method",
    "standard", "result", "firmware", "duration_s", "nonzero_before",
    "nonzero_after", "read_errors_after", "percent_used", "power_on_hours",
    "bridge_usb_id", "note",
]


def dt(path):
    try:
        return open(path, "rb").read().rstrip(b"\0").decode("ascii", "replace").strip()
    except OSError:
        return ""


_WIN_HOST_CACHE = None

def host_info():
    global _WIN_HOST_CACHE
    if IS_WINDOWS:
        if _WIN_HOST_CACHE is None:
            try:
                ps = "$cs=Get-CimInstance Win32_ComputerSystem; $b=Get-CimInstance Win32_BIOS; ConvertTo-Json @($cs.Manufacturer,$cs.Model,$b.SerialNumber) -Compress"
                raw = subprocess.check_output(
                    ["powershell.exe", "-NoProfile", "-Command", ps],
                    text=True, stderr=subprocess.DEVNULL, timeout=8,
                ).strip()
                arr = json.loads(raw)
                _WIN_HOST_CACHE = (str(arr[0] or "Windows").strip(), str(arr[1] or "PC").strip(), str(arr[2] or "unknown").strip())
            except Exception:
                _WIN_HOST_CACHE = ("Windows", os.environ.get("COMPUTERNAME", "PC"), "unknown")
        return _WIN_HOST_CACHE
    vendor = dt("/sys/class/dmi/id/sys_vendor")
    model = dt("/sys/class/dmi/id/product_name")
    serial = dt("/sys/class/dmi/id/product_serial")
    if model or serial:
        return (vendor or "unknown"), (model or "unknown"), (serial or "unknown")
    return "Raspberry Pi", (dt("/proc/device-tree/model") or "unknown"), (dt("/proc/device-tree/serial-number") or "unknown")


def find_dock():
    """The single block device behind a JMicron bridge, or (None, None)."""
    if IS_WINDOWS:
        return (None, None)
    hits = []
    for p in sorted(glob.glob("/sys/block/sd*")):
        dev = "/dev/" + os.path.basename(p)
        vid, pid = j.usb_ids(dev)
        if vid == j.JMICRON_VID:
            try:
                if int(open(p + "/size").read()) > 0:
                    hits.append((dev, "%s:%s" % (vid, pid)))
            except (OSError, ValueError):
                pass
    if len(hits) > 1:
        raise RuntimeError(
            "more than one JMicron-bridged disk present (%s) - refusing to guess"
            % ", ".join(h[0] for h in hits)
        )
    return hits[0] if hits else (None, None)


def smart_nvme(fd):
    try:
        st, _, d = j.admin(fd, 0x02, nsid=0xFFFFFFFF, cdw10=0x02 | (127 << 16), data_in=512)
        if st:
            return "", ""
        return d[5], int.from_bytes(d[128:144], "little")
    except IOError:
        return "", ""


def _describe_sata_or_block(dev):
    """Identify a SATA or non-NVMe drive behind JMicron SAT via hdparm -I + smartctl -d sat."""
    out = subprocess.check_output(
        ["lsblk", "-J", "-b", "-d", "-o", "MODEL,SERIAL,SIZE,REV,ROTA", dev], text=True
    )
    b = (json.loads(out).get("blockdevices") or [{}])[0]
    model = (b.get("model") or "Unknown Dock Drive").strip()
    serial = (b.get("serial") or "").strip()
    fw = (b.get("rev") or "").strip()
    size = int(b.get("size") or 0)
    used, poh = "", ""

    sata_sanitize_block = False
    sata_sanitize_crypto = False
    sata_sec_erase = False
    sata_sec_enhanced = False
    sata_frozen = False
    sata_locked = False
    sata_erase_min = 0

    # 1. hdparm -I (works over JMicron SAT passthrough!)
    try:
        hd = subprocess.check_output(["hdparm", "-I", dev], text=True, stderr=subprocess.STDOUT, timeout=15)
        m = re.search(r"Model Number:\s*(.+)", hd)
        if m:
            model = m.group(1).strip()
        m = re.search(r"Serial Number:\s*(.+)", hd)
        if m:
            serial = m.group(1).strip()
        m = re.search(r"Firmware Revision:\s*(.+)", hd)
        if m:
            fw = m.group(1).strip()

        if "SANITIZE feature set" in hd:
            if "BLOCK_ERASE_EXT" in hd:
                sata_sanitize_block = True
            if "CRYPTO_SCRAMBLE_EXT" in hd:
                sata_sanitize_crypto = True

        sec_m = re.search(r"Security:(.*)", hd, re.S)
        if sec_m:
            sec = sec_m.group(1)
            sata_frozen = ("frozen" in sec) and ("not\tfrozen" not in sec) and ("not frozen" not in sec)
            sata_locked = ("locked" in sec) and ("not\tlocked" not in sec) and ("not locked" not in sec)
            # Auto-recover if a drive was left ATA-locked with our legacy temp password
            if sata_locked and not sata_frozen:
                try:
                    u = subprocess.run(
                        ["hdparm", "--user-master", "u", "--security-unlock", ATA_TEMP_PASS, dev],
                        capture_output=True, text=True, timeout=15,
                    )
                    if u.returncode == 0:
                        subprocess.run(
                            ["hdparm", "--user-master", "u", "--security-disable", ATA_TEMP_PASS, dev],
                            capture_output=True, text=True, timeout=15,
                        )
                        sata_locked = False
                except Exception:
                    pass
            sata_sec_enhanced = "supported: enhanced erase" in sec
            em = re.search(r"(\d+)min for SECURITY ERASE UNIT", sec)
            if em:
                sata_erase_min = int(em.group(1))
            if (not sata_frozen) and (not sata_locked) and (sata_erase_min <= 120):
                if "SECURITY ERASE UNIT" in sec:
                    sata_sec_erase = True
    except Exception:
        pass

    # 2. smartctl -d sat -i -A (reads SMART power-on hours & wear through JMicron bridge)
    for extra in (["-d", "sat"], []):
        try:
            sc = subprocess.check_output(
                ["smartctl"] + extra + ["-i", "-A", dev], text=True, stderr=subprocess.DEVNULL
            )
            if "Device Model:" in sc:
                m = re.search(r"Device Model:\s*(.+)", sc)
                if m:
                    model = m.group(1).strip()
                m = re.search(r"Serial Number:\s*(.+)", sc)
                if m:
                    serial = m.group(1).strip()
                m = re.search(r"Firmware Version:\s*(.+)", sc)
                if m:
                    fw = m.group(1).strip()
                m = re.search(r"Power_On_Hours.*?\s(\d+)\s*$", sc, re.M)
                if m:
                    poh = int(m.group(1))
                # Try common SSD wear attributes (Percent_Lifetime_Remain / Wear_Leveling_Count / Media_Wearout_Indicator)
                m = re.search(r"^\s*(?:177|231|233)\s+\S+\s+\S+\s+(\d+)\s+", sc, re.M)
                if m:
                    val = int(m.group(1))
                    if 0 <= val <= 100:
                        used = max(0, 100 - val)
                break
        except Exception:
            continue

    if not serial:
        serial = f"NOSERIAL-{os.path.basename(dev)}"

    ident = {
        "model": model,
        "serial": serial,
        "firmware": fw,
        "sanicap": 0,
        "oacs": 0,
        "nvme_passthrough": False,
        "sata_sanitize_block": sata_sanitize_block,
        "sata_sanitize_crypto": sata_sanitize_crypto,
        "sata_sec_erase": sata_sec_erase,
        "sata_sec_enhanced": sata_sec_enhanced,
        "sata_frozen": sata_frozen,
        "sata_locked": sata_locked,
        "sata_erase_min": sata_erase_min,
    }
    return ident, used, poh, size


def _is_sata_bridge_mode(dev):
    """Detect Bi-MS02 SATA bay ('SATA581') so we NEVER send JMicron NVMe 0xA1/0x80 CDBs to a SATA drive."""
    name = os.path.basename(dev)
    for p in (f"/sys/block/{name}/device/model", f"/sys/block/{name}/device/vpd_pg80"):
        try:
            raw = open(p, "rb").read().decode("ascii", "ignore").upper()
            if "SATA" in raw:
                return True
        except OSError:
            pass
    try:
        out = subprocess.check_output(["lsblk", "-dn", "-o", "MODEL,SERIAL", dev], text=True, timeout=5).upper()
        if "SATA" in out:
            return True
    except Exception:
        pass
    return False


def describe(dev, bridge):
    """Describe the drive in the dock (NVMe via JMicron passthrough, or SATA via SAT)."""
    if _is_sata_bridge_mode(dev):
        return _describe_sata_or_block(dev)
    try:
        fd = os.open(dev, os.O_RDWR)
        try:
            ident = j.identify(fd)
            ident["nvme_passthrough"] = True
            ident.update(
                sata_sanitize_block=False, sata_sanitize_crypto=False,
                sata_sec_erase=False, sata_sec_enhanced=False,
                sata_frozen=False, sata_locked=False, sata_erase_min=0,
            )
            used, poh = smart_nvme(fd)
            size = j.disk_size(fd)
            return ident, used, poh, size
        finally:
            os.close(fd)
    except Exception:
        return _describe_sata_or_block(dev)


def append_row(row):
    os.makedirs(LOG_DIR, exist_ok=True)
    new = not os.path.exists(LOG)
    with open(LOG, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        if new:
            w.writeheader()
        w.writerow(row)
        f.flush()
        os.fsync(f.fileno())


DESTROY_FAIL_THRESHOLD = 3
_ACTIVE_PROC = None
_CANCEL_REQUESTED = False


def usb_speed_mbps(dev):
    """Return negotiated USB link speed in Mbps (e.g. 480, 5000, 10000), or 0 if unknown."""
    try:
        name = os.path.basename(dev)
        p = os.path.realpath(f"/sys/block/{name}/device")
        while p and p != "/":
            sp = os.path.join(p, "speed")
            if os.path.isfile(sp):
                return int(float(open(sp).read().strip()))
            p = os.path.dirname(p)
    except Exception:
        pass
    return 0


def cancel_wipe():
    """Cancel an in-progress nwipe overwrite cleanly."""
    global _CANCEL_REQUESTED
    import signal
    _CANCEL_REQUESTED = True
    p = _ACTIVE_PROC
    if p is not None and p.poll() is None:
        try:
            p.send_signal(signal.SIGINT)
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        except Exception:
            pass
        return True
    return False


def read_log():
    if not os.path.exists(LOG):
        return []
    with open(LOG, newline="") as f:
        return list(csv.DictReader(f))


def drive_history_summary(serial):
    rows = [r for r in read_log() if r.get("drive_serial") == serial]
    wiped_ok = 0
    total_failures = 0
    fail_streak = 0
    destroy_logged = False
    for r in rows:
        res = (r.get("result") or "").strip()
        if res.startswith("success"):
            wiped_ok += 1
            fail_streak = 0
            destroy_logged = False
        elif res.startswith("DESTROY_REQUIRED"):
            destroy_logged = True
        elif res.startswith("FAILED"):
            total_failures += 1
            fail_streak += 1
            destroy_logged = False
    return {
        "wiped_ok": wiped_ok,
        "total_failures": total_failures,
        "fail_streak": fail_streak,
        "destroy_threshold": DESTROY_FAIL_THRESHOLD,
        "destroy_recommended": fail_streak >= DESTROY_FAIL_THRESHOLD,
        "destroy_logged": destroy_logged,
        "last_wipe": rows[-1]["timestamp_utc"] if rows else "",
        "last_result": rows[-1]["result"] if rows else "",
    }


def cmd_flag_destroy(expect_serial, note="Flagged for physical destruction by operator"):
    """Record a NIST 800-88 Rev. 1 Physical Destruction Required audit entry in wipe-log.csv."""
    dev, bridge = find_dock()
    if not dev:
        raise RuntimeError("No drive in the dock.")
    ident, used, poh, size = describe(dev, bridge)
    if expect_serial and ident["serial"] != expect_serial:
        raise RuntimeError(f"Dock now holds {ident['serial']}, not {expect_serial}.")
    hist = drive_history_summary(ident["serial"])
    hv, hm, hs = host_info()
    row = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host_vendor": hv, "host_model": hm, "host_serial": hs, "device": dev,
        "drive_model": ident["model"], "drive_serial": ident["serial"], "size_bytes": size,
        "technique": "Physical Destruction Required",
        "method": "destroy",
        "standard": "NIST 800-88 Destroy",
        "result": f"DESTROY_REQUIRED(flagged after {hist['fail_streak']} failed wipes)",
        "firmware": ident["firmware"], "duration_s": 0,
        "nonzero_before": "", "nonzero_after": "",
        "read_errors_after": "", "percent_used": used, "power_on_hours": poh,
        "bridge_usb_id": bridge, "note": note,
    }
    append_row(row)
    return row


def has_killdisk():
    """True if overwrite fallback (nwipe) is installed."""
    import shutil
    return bool(shutil.which("nwipe"))


def _diskstats_sectors(dev):
    name = os.path.basename(dev)
    try:
        for line in open("/proc/diskstats"):
            parts = line.split()
            if len(parts) >= 10 and parts[2] == name:
                return int(parts[5]), int(parts[9])  # read_sectors, write_sectors
    except OSError:
        pass
    return 0, 0


def _run_overwrite(dev, serial, size_bytes, progress=None, policy=None):
    """Run nwipe using configured overwrite method + verify mode on exact block device path."""
    global _ACTIVE_PROC, _CANCEL_REQUESTED
    import shutil
    nwipe_bin = shutil.which("nwipe")
    if not nwipe_bin:
        return False, "nwipe not installed"
    pol = policy or load_wipe_policy()
    mkey = pol.get("overwrite_method", "zero")
    meta = OVERWRITE_METHODS.get(mkey, OVERWRITE_METHODS["zero"])
    vmode = pol.get("verify_mode", "last")
    if vmode not in ("last", "all", "off"):
        vmode = "last"
    label = f"{meta['label']} ({'verify ' + vmode if vmode != 'off' else 'no verify'})"

    _CANCEL_REQUESTED = False
    os.makedirs(CERT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    safe_sn = re.sub(r"[^A-Za-z0-9._-]+", "_", serial or "drive")
    log_file = os.path.join(CERT_DIR, f"nwipe-{safe_sn}-{stamp}.log")

    r0, w0 = _diskstats_sectors(dev)
    passes = max(1, int(meta.get("passes", 1)))
    total_write_sec = max(1, (size_bytes // 512) * passes)
    total_verify_sec = max(1, (size_bytes // 512) * (passes if vmode == "all" else (1 if vmode == "last" else 0)))
    cmd = [
        nwipe_bin,
        "--autonuke",
        "--nogui",
        f"--method={meta['nwipe_arg']}",
        f"--verify={vmode}",
        "--noblank",
        f"--logfile={log_file}",
        dev,
    ]
    if progress:
        progress(label, f"starting {meta['short']} ({passes} pass{'es' if passes > 1 else ''})…", 2)

    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    _ACTIVE_PROC = p
    t_start = time.time()
    try:
        while True:
            rc = p.poll()
            if rc is not None:
                break
            time.sleep(2)
            r1, w1 = _diskstats_sectors(dev)
            dw = max(0, w1 - w0)
            dr = max(0, r1 - r0)
            elapsed = max(1.0, time.time() - t_start)
            if vmode == "off" or dw < total_write_sec * 0.98:
                wpct = min(100, int(100 * dw / total_write_sec))
                pct = max(2, int(wpct * (0.96 if vmode == "off" else 0.70)))
                mbps = round((dw * 512) / (1024 * 1024) / elapsed, 1)
                if progress:
                    progress(label, f"writing ({meta['short']}): {wpct}% ({mbps} MB/s)…", pct)
            else:
                vpct = min(100, int(100 * dr / total_verify_sec))
                pct = min(98, 70 + int(vpct * 0.28))
                if progress:
                    progress(label, f"verifying ({vmode}): {vpct}%…", pct)
    finally:
        _ACTIVE_PROC = None

    if _CANCEL_REQUESTED:
        return False, "CANCELLED"
    if rc == 0:
        return True, f"exit 0 (log {os.path.basename(log_file)})"
    return False, f"nwipe exit code {rc}"


def _can_read_lba0(dev):
    try:
        fd = os.open(dev, os.O_RDONLY)
        try:
            data = os.read(fd, 4096)
            return len(data) == 4096
        finally:
            os.close(fd)
    except OSError:
        return False


def _run_sata_sanitize(dev, kind, progress=None):
    """Run ATA Sanitize (block erase or crypto scramble) via hdparm and poll until idle AND readable."""
    flag = "--sanitize-block-erase" if kind == "block" else "--sanitize-crypto-scramble"
    label = "ATA Sanitize (block erase)" if kind == "block" else "ATA Sanitize (crypto scramble)"
    if progress:
        progress(label, "issuing ATA Sanitize command…", 10)
    r = subprocess.run(
        ["hdparm", "--yes-i-know-what-i-am-doing", flag, dev],
        capture_output=True, text=True, timeout=60,
    )
    time.sleep(3)
    saw_progress = False
    for i in range(600):  # up to 20 min max
        try:
            st = subprocess.run(["hdparm", "--sanitize-status", dev], capture_output=True, text=True, timeout=20)
            out = (st.stdout or "") + "\n" + (st.stderr or "")
        except subprocess.TimeoutExpired:
            if progress:
                progress(label, "drive busy erasing in firmware…", min(85, 20 + i * 2))
            time.sleep(3)
            continue
        if "SD2" in out or "In Process" in out or "in progress" in out.lower():
            saw_progress = True
            pm = re.search(r"(\d+(?:\.\d+)?)\s*%", out)
            pct = int(float(pm.group(1))) if pm else min(90, 20 + i * 3)
            if progress:
                progress(label, f"in progress ({pct}%)…", pct)
            time.sleep(2)
            continue
        if "SD3" in out or "SD4" in out or "Operation Failed" in out:
            return False, out.strip()[:120]
        if "SD0" in out or "Sanitize Idle" in out:
            # Must ALSO be readable (while sanitizing, reads fail with Sanitize In Progress)
            if _can_read_lba0(dev):
                return True, "SD0 Sanitize Idle"
            saw_progress = True
            if progress:
                progress(label, "waiting for drive to finish sanitize & come ready…", min(90, 30 + i * 3))
        time.sleep(2)
    return False, "ATA Sanitize timed out"


def _run_sata_security_erase(dev, enhanced=True, progress=None):
    """Run ATA Security Erase (Enhanced or Normal) via hdparm, always disarming password on failure."""
    label = "ATA Enhanced Security Erase" if enhanced else "ATA Security Erase"
    if progress:
        progress(label, "setting temporary ATA security password…", 15)
    r1 = subprocess.run(
        ["hdparm", "--user-master", "u", "--security-set-pass", ATA_TEMP_PASS, dev],
        capture_output=True, text=True, timeout=30,
    )
    if r1.returncode != 0:
        return False, f"security-set-pass failed: {(r1.stderr or r1.stdout).strip()[:100]}"
    try:
        flag = "--security-erase-enhanced" if enhanced else "--security-erase"
        if progress:
            progress(label, "erasing drive in firmware (typically 10-120s)…", 45)
        r2 = subprocess.run(
            ["hdparm", "--user-master", "u", flag, ATA_TEMP_PASS, dev],
            capture_output=True, text=True, timeout=7200,
        )
        if r2.returncode == 0:
            return True, "completed OK"
        # Clean up security password if erase failed
        subprocess.run(
            ["hdparm", "--user-master", "u", "--security-disable", ATA_TEMP_PASS, dev],
            capture_output=True, text=True, timeout=30,
        )
        return False, f"security-erase failed: {(r2.stderr or r2.stdout).strip()[:100]}"
    except Exception as e:
        subprocess.run(
            ["hdparm", "--user-master", "u", "--security-disable", ATA_TEMP_PASS, dev],
            capture_output=True, text=True, timeout=30,
        )
        return False, str(e)[:100]


def cmd_status():
    dev, bridge = find_dock()
    if not dev:
        print("No drive in the dock (or the dock is not connected).")
        return 1
    ident, used, poh, size = describe(dev, bridge)
    kind = "NVMe" if ident.get("nvme_passthrough") else (
        "SATA Purge-capable" if (ident.get("sata_sanitize_block") or ident.get("sata_sanitize_crypto") or ident.get("sata_sec_erase")) else "SATA/Block"
    )
    print("Dock drive : %s  %s (%s)" % (dev, bridge, kind))
    print("Model      : %s" % ident["model"])
    print("Serial     : %s" % ident["serial"])
    print("Size       : %.1f GB" % (size / 1e9))
    print("Wear       : %s%% used, %s power-on hours" % (used, poh))
    s = j.sample(dev, 64)
    print("Contents   : %d of %d sample points hold data" % (s["nonzero"], s["samples_1mb"]))
    prev = [r for r in read_log() if r["drive_serial"] == ident["serial"]]
    if prev:
        print("In the log : %d time(s), last %s -> %s" % (len(prev), prev[-1]["timestamp_utc"], prev[-1]["result"]))
    else:
        print("In the log : no")
    return 0


def cmd_log():
    rows = read_log()
    if not rows:
        print("Log is empty (%s)." % LOG)
        return 0
    print("%-20s  %-34s %-16s %8s  %-28s %s" % ("when (UTC)", "model", "serial", "GB", "technique", "result"))
    for r in rows:
        print("%-20s  %-34s %-16s %8.1f  %-28s %s" % (
            r["timestamp_utc"], r["drive_model"][:34], r["drive_serial"],
            int(r["size_bytes"] or 0) / 1e9, r["technique"][:28], r["result"]
        ))
    print("%d row(s), %d distinct drive(s) - %s" % (len(rows), len({r["drive_serial"] for r in rows}), LOG))
    return 0


def _verify_still_same_drive(dev, expected_serial):
    cur_dev, cur_bridge = find_dock()
    if not cur_dev or cur_dev != dev:
        raise RuntimeError("dock drive disappeared before erase - aborted")
    cur_ident, _, _, _ = describe(cur_dev, cur_bridge)
    if cur_ident["serial"] != expected_serial:
        raise RuntimeError(f"dock switched drives ({cur_ident['serial']} != {expected_serial}) - aborted")


def cmd_wipe(yes, note="", expect_serial=None, progress=None, force_killdisk=False):
    """Erase the dock drive (NVMe Purge -> SATA Purge -> nwipe Clear fallback) and log it."""
    dev, bridge = find_dock()
    if not dev:
        raise RuntimeError("No drive in the dock (or the dock is not connected).")
    ident, used, poh, size = describe(dev, bridge)
    if expect_serial and ident["serial"] != expect_serial:
        raise RuntimeError("the dock now holds %s, not %s - nothing erased" % (ident["serial"], expect_serial))

    before = j.sample(dev, 64)
    print("About to ERASE: %s  serial %s  %.1f GB  (%d of %d sample points hold data)" % (
        ident["model"], ident["serial"], size / 1e9, before["nonzero"], before["samples_1mb"]))
    if not yes:
        if input("Type YES to erase it: ").strip() != "YES":
            raise RuntimeError("aborted, nothing erased")

    t0 = time.time()
    pol = load_wipe_policy()
    use_firmware = pol["firmware_purge_first"] and (not force_killdisk)
    technique, method, result, standard = "none", "-", "FAILED(no erase succeeded)", "-"
    purged = False
    expect_zero = True

    # Phase 1: NVMe firmware Purge (Sanitize block -> Sanitize crypto -> Format NVM)
    if ident.get("nvme_passthrough") and use_firmware:
        plan = []
        if ident["sanicap"] & 2:
            plan.append(("NVMe Sanitize (block erase)", "sanitize", 2))
        if ident["sanicap"] & 1:
            plan.append(("NVMe Sanitize (crypto erase)", "sanitize", 4))
        if ident["oacs"] & 2:
            plan.append(("NVMe Format NVM (user data erase)", "format", 1))

        for name, kind, arg in plan:
            fd = os.open(dev, os.O_RDWR)
            try:
                if j.identify(fd)["serial"] != ident["serial"]:
                    raise RuntimeError("the dock switched drives - aborted, nothing erased")
                if kind == "sanitize":
                    st, _, _ = j.admin(fd, 0x84, cdw10=arg, timeout_s=60)
                    state = "?"
                    if st == 0:
                        for _ in range(3600):
                            time.sleep(2)
                            l = j.sanlog(fd)
                            state = l.get("state", "?")
                            print("  %s: %s %s%%" % (name, state, l.get("sprog_pct")))
                            if progress:
                                progress(name, state, l.get("sprog_pct"))
                            if state != "IN PROGRESS":
                                break
                    ok = st == 0 and state.startswith("completed OK")
                    why = "nvme status 0x%x, %s" % (st, state)
                else:
                    if progress:
                        progress(name, "running format…", 40)
                    st, _, _ = j.admin(fd, 0x80, nsid=0xFFFFFFFF, cdw10=arg << 9, timeout_s=900)
                    ok = st == 0
                    why = "nvme status 0x%x" % st
            except IOError as e:
                ok, why = False, str(e)[:80]
            finally:
                os.close(fd)
            technique = name
            if ok:
                purged = True
                # Match wipe_mixed.sh honesty standard: Sanitize = Purge, Format NVM = Clear
                result = "success"
                standard = "NIST 800-88 Purge" if kind == "sanitize" else "NIST 800-88 Clear"
                break
            result = "FAILED(%s)" % why
            print("  %s failed: %s" % (name, why))

    # Phase 2: SATA firmware Purge via JMicron SAT (ATA Sanitize only — JMicron USB drops ATA Security Erase)
    if (not purged) and (not ident.get("nvme_passthrough")) and use_firmware:
        sata_plan = []
        if ident.get("sata_sanitize_block"):
            sata_plan.append(("ATA Sanitize (block erase)", "san_block"))
        if ident.get("sata_sanitize_crypto"):
            sata_plan.append(("ATA Sanitize (crypto scramble)", "san_crypto"))

        for name, kind in sata_plan:
            _verify_still_same_drive(dev, ident["serial"])
            if kind == "san_block":
                ok, why = _run_sata_sanitize(dev, "block", progress=progress)
            else:
                ok, why = _run_sata_sanitize(dev, "crypto", progress=progress)
            technique = name
            if ok:
                # Wait up to 30s for drive to respond cleanly to reads after firmware erase
                chk = None
                for _ in range(10):
                    time.sleep(2)
                    chk = j.sample(dev, 64)
                    if chk["samples_1mb"] > 0 and chk["read_errors"] == 0:
                        break
                if chk and chk["samples_1mb"] > 0 and chk["nonzero"] == 0 and chk["read_errors"] == 0:
                    purged = True
                    result, standard = "success", "NIST 800-88 Purge"
                    break
                if chk and chk["samples_1mb"] > 0 and "crypto" in kind and chk["read_errors"] == 0:
                    purged = True
                    result, standard = "success(readback not zero after crypto erase)", "NIST 800-88 Purge"
                    break
                if chk and chk["read_errors"] > 0:
                    print(f"  {name} completed but drive returned read errors ({chk['read_errors']}) — stopping SATA attempts to avoid wedging USB bridge.")
                    result = f"FAILED(drive unreadable after {name} — replug dock and check)"
                    break
                print(f"  {name} finished but {chk['nonzero']}/{chk['samples_1mb']} samples still non-zero; trying next method...")
                result = f"FAILED(verify: {chk['nonzero']} non-zero)"
            else:
                print(f"  {name} failed: {why}")
                result = f"FAILED({why})"

    # Phase 3: Overwrite fallback (or primary when firmware_purge_first is disabled)
    if not purged:
        _verify_still_same_drive(dev, ident["serial"])
        mkey = pol["overwrite_method"]
        meta = OVERWRITE_METHODS[mkey]
        vmode = pol["verify_mode"]
        expect_zero = bool(meta["expect_zero"])
        print("  Running overwrite (%s, verify=%s) on %s ..." % (meta["label"], vmode, dev))
        ow_ok, ow_why = _run_overwrite(dev, ident["serial"], size, progress=progress, policy=pol)
        technique = f"Overwrite ({meta['label']}, verify={vmode})"
        method = f"{meta['nwipe_arg']}+verify:{vmode}"
        if ow_ok:
            result, standard = "success", meta["standard"]
        elif ow_why == "CANCELLED":
            result, standard = "CANCELLED(by operator)", "-"
        else:
            result, standard = f"FAILED(overwrite: {ow_why})", "-"

    time.sleep(2)
    if progress:
        progress(technique, "verifying readback (65x 1 MB)…", 95)
    after = j.sample(dev, 64) if result.startswith("success") else {"nonzero": "", "read_errors": ""}
    if result == "success" and (after["read_errors"] or (expect_zero and after["nonzero"])):
        if "crypto" in technique.lower() and not after["read_errors"]:
            result = "success(readback not zero after crypto erase)"
        else:
            result = "FAILED(verify: %s of %s samples non-zero, %s read errors)" % (
                after["nonzero"], after["samples_1mb"], after["read_errors"])
            standard = "-"

    hv, hm, hs = host_info()
    row = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host_vendor": hv, "host_model": hm, "host_serial": hs, "device": dev,
        "drive_model": ident["model"], "drive_serial": ident["serial"], "size_bytes": size,
        "technique": technique, "method": method, "standard": standard, "result": result,
        "firmware": ident["firmware"], "duration_s": round(time.time() - t0, 1),
        "nonzero_before": before["nonzero"], "nonzero_after": after["nonzero"],
        "read_errors_after": after["read_errors"], "percent_used": used, "power_on_hours": poh,
        "bridge_usb_id": bridge, "note": note,
    }
    append_row(row)
    os.system("partprobe %s 2>/dev/null || blockdev --rereadpt %s 2>/dev/null" % (dev, dev))
    print("%s  %s  ->  %s   (logged to %s)" % (ident["model"], ident["serial"], result, LOG))
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", nargs="?", default="wipe", choices=["wipe", "status", "log"])
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--killdisk", "--overwrite", dest="killdisk", action="store_true", help="Force nwipe NIST 800-88 Clear overwrite instead of firmware Purge")
    ap.add_argument("--note", default="")
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("run as root (sudo dockwipe)")
    try:
        if a.action == "status":
            sys.exit(cmd_status())
        if a.action == "log":
            sys.exit(cmd_log())
        row = cmd_wipe(a.yes, a.note, force_killdisk=a.killdisk)
        sys.exit(0 if row["result"].startswith("success") else 2)
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
