#!/usr/bin/env python3
"""pcwipe.py - WipeBench 2.0 Pure-Linux Internal-PC Wipe & Windows 11 Reimage Engine.

Zero-WinPE single-boot automation for Dell, Surface, Panasonic, and generic UEFI PCs:
  1. Detects hardware via DMI (vendor, model, serial, SystemSKU) and internal non-USB disks
     (strictly refuses the booted WipeBench USB stick and any USB-attached drive).
  2. Resolves matching driver pack from Drivers/sku-index.json -> match-rules.json -> .generic/.
  3. On Dell hardware: runs cctk to clear BIOS password (if private helper present) and
     forces storage controller to AHCI/NVMe (--EmbSataRaid=AhciNvme / Ahci) to prevent
     Intel VMD INACCESSIBLE_BOOT_DEVICE BSODs.
  4. Erases every internal disk following NIST SP 800-88 Rev. 1:
       - NVMe: nvme sanitize (block/crypto = Purge) -> nvme format -s1 (Clear) -> nwipe zero+verify (Clear)
       - SATA: hdparm --sanitize-block-erase (Purge) -> nwipe zero+verify (Clear)
     Verifies 65x 1 MB zero read-back and appends audit rows to wipe-log.csv.
  5. Reimages Windows 11 directly from Linux via winreimage.py (ZERO WinPE reboot):
       - Panasonic Toughbooks automatically default to Wipe-Only (no Windows reimage).
       - Workstations (Precision / Pro Max / Xeon) get Index 9 (Pro for Workstations); others Index 5 (Pro).
       - Stages matched model drivers into C:\\Windows\\Setup\\Drivers\\ + Unattend.xml specialize pnputil.
       - Generates UEFI BCD system store + registers UEFI NVRAM boot entry.
"""
import csv, fnmatch, json, os, re, shutil, struct, subprocess, time
try:
    import fcntl
except ImportError:
    fcntl = None  # Windows host (pcwipe only runs on Linux live USB)

import dockwipe as dw
import drivermanager as dm
import jmnvme as jm
import winreimage as wr

IMAGE_ROOT = os.environ.get("WIPEBENCH_IMAGES", "/srv/wipebench/images")
PAYLOAD_DIR = os.path.join(IMAGE_ROOT, "payload")
DRIVERS_DIR = os.path.join(PAYLOAD_DIR, "Drivers")
WIM_PATH = os.path.join(PAYLOAD_DIR, "sources", "install.wim")
CCTK_BIN = "/opt/dell/dcc/cctk"
BIOS_CLEAR_SCRIPT = "/opt/wipebench/bios_clear.sh"


def _dmi(name):
    try:
        v = open(f"/sys/class/dmi/id/{name}", "r", errors="ignore").read().strip()
        if v.lower() in ("to be filled by o.e.m.", "default string", "not specified", "none", ""):
            return ""
        return v
    except OSError:
        return ""


def is_usb_booted():
    """True when the running OS root / is hosted on a USB stick (WipeBench 2.0 boot mode)."""
    try:
        src = subprocess.check_output(["findmnt", "-n", "-o", "SOURCE", "/"], text=True).strip()
        pk = subprocess.check_output(["lsblk", "-no", "PKNAME", src], text=True).strip().splitlines()[0]
        tran = subprocess.check_output(["lsblk", "-dn", "-o", "TRAN", f"/dev/{pk}"], text=True).strip().lower()
        return tran == "usb"
    except Exception:
        return False


def boot_mode_from_cmdline():
    """Return ('v2auto' | 'v2wipeonly' | 'kiosk' | 'installed') from /proc/cmdline + boot media."""
    try:
        cmd = open("/proc/cmdline", "r").read()
    except OSError:
        cmd = ""
    if "wipebench.v2auto" in cmd:
        return "v2auto"
    if "wipebench.v2wipeonly" in cmd or "wipebench.wipeonly" in cmd:
        return "v2wipeonly"
    if "wipebench.kiosk" in cmd:
        return "kiosk"
    if is_usb_booted():
        return "kiosk"
    return "installed"


def _boot_disks():
    """Disks hosting /, /boot, /boot/efi, or /mnt/wb-* (NEVER erase!)."""
    out = subprocess.check_output(["lsblk", "-J", "-o", "NAME,PATH,MOUNTPOINT,TYPE"], text=True)
    data = json.loads(out)
    protected = set()

    def walk(nodes, top=None):
        for n in nodes:
            disk = n["path"] if n.get("type") == "disk" else top
            mp = n.get("mountpoint") or ""
            if mp in ("/", "/boot", "/boot/efi") or mp.startswith("/mnt/wb-"):
                if disk:
                    protected.add(disk)
            if n.get("children"):
                walk(n["children"], disk)

    walk(data.get("blockdevices", []))
    return protected


def _resolve_wim_edition(is_ws, wim_path=WIM_PATH):
    """Resolve target Windows 11 edition by name from install.wim (never breaks on index shifts).
    Workstations prefer 'Windows 11 Pro for Workstations' and fall back cleanly to 'Windows 11 Pro'.
    """
    editions = {}
    if wim_path and os.path.isfile(wim_path) and shutil.which("wimlib-imagex"):
        try:
            out = subprocess.check_output(["wimlib-imagex", "info", wim_path], text=True, stderr=subprocess.DEVNULL)
            cur_idx = None
            for line in out.splitlines():
                s = line.strip()
                if s.startswith("Index:"):
                    try:
                        cur_idx = int(s.split(":", 1)[1].strip())
                    except ValueError:
                        cur_idx = None
                elif s.startswith("Name:") and cur_idx is not None:
                    editions[s.split(":", 1)[1].strip()] = cur_idx
        except Exception:
            pass

    if editions:
        if is_ws and "Windows 11 Pro for Workstations" in editions:
            idx = editions["Windows 11 Pro for Workstations"]
            return idx, f"Windows 11 Pro for Workstations (Index {idx})"
        if "Windows 11 Pro" in editions:
            idx = editions["Windows 11 Pro"]
            suffix = " · Pro WS fallback" if is_ws else ""
            return idx, f"Windows 11 Pro (Index {idx}{suffix})"
        # Last resort: first image in WIM
        first_name, first_idx = next(iter(editions.items()))
        return first_idx, f"{first_name} (Index {first_idx})"

    # Fallback when WIM is not yet mounted/present
    return (9, "Windows 11 Pro for Workstations (Index 9)") if is_ws else (5, "Windows 11 Pro (Index 5)")


def host_profile():
    vendor = _dmi("sys_vendor") or "Unknown"
    model = _dmi("product_name") or "Unknown"
    board = _dmi("board_name") or ""
    serial = _dmi("product_serial") or "Unknown"
    sku = _dmi("product_sku") or ""
    bios_ver = _dmi("bios_version") or ""
    vlow = vendor.lower()
    vendor_canonical = dm.match_vendor_for_dmi(vendor, model) or vendor
    is_dell = (vendor_canonical == "Dell") or ("dell" in vlow)
    is_hp = (vendor_canonical == "HP")
    is_lenovo = (vendor_canonical == "Lenovo")
    is_panasonic = (vendor_canonical == "Panasonic") or ("panasonic" in vlow)
    is_surface = (vendor_canonical == "Microsoft") and ("surface" in model.lower())
    mlow = model.lower()
    is_ws = any(k in mlow for k in ("precision", "pro max", "xeon", "workstation", "zbook", "thinkstation", "thinkpad p1", "thinkpad p16"))
    wim_index, wim_edition = _resolve_wim_edition(is_ws)
    # Panasonic Toughbooks are Wipe-Only (no Windows reimage)
    default_action = "wipeonly" if is_panasonic else "reimage"
    return {
        "vendor": vendor,
        "vendor_canonical": vendor_canonical,
        "model": model,
        "board": board,
        "serial": serial,
        "sku": sku,
        "bios_version": bios_ver,
        "is_dell": is_dell,
        "is_hp": is_hp,
        "is_lenovo": is_lenovo,
        "is_panasonic": is_panasonic,
        "is_surface": is_surface,
        "wim_index": wim_index,
        "wim_edition": wim_edition,
        "default_action": default_action,
    }


def match_driver_pack(prof):
    """Resolve best driver pack(s) for this PC: sku-index.json -> folder name -> .generic/<Maker> + Common fallback.
    When a model pack is present, only that model pack is staged (no .generic/Common appended).
    Supports both WIM-packed drivers (drivers.wim / .generic/<Tier>.wim) and legacy unpacked directories.
    """
    if not os.path.isdir(DRIVERS_DIR):
        return {"folder": "", "path": "", "paths": [], "source": "none", "infs": 0}

    def _count_infs(p):
        if os.path.isfile(p):
            return 0
        infs = 0
        for _, _, fs in os.walk(p):
            infs += sum(1 for f in fs if f.lower().endswith(".inf"))
        return infs

    def _gen_tier_path(tier_name):
        wf = os.path.join(DRIVERS_DIR, ".generic", f"{tier_name}.wim")
        if os.path.isfile(wf):
            return wf
        df = os.path.join(DRIVERS_DIR, ".generic", tier_name)
        if os.path.isdir(df):
            return df
        return None

    gen_root = os.path.join(DRIVERS_DIR, ".generic")
    common_path = _gen_tier_path("Common")

    def _pack_info(folder, source):
        p = os.path.join(DRIVERS_DIR, folder)
        if not os.path.isdir(p):
            return None
        wim_p = os.path.join(p, "drivers.wim")
        use_p = wim_p if os.path.isfile(wim_p) else p
        infs = 0
        mp = os.path.join(p, ".wipebench.json")
        if os.path.isfile(mp):
            try:
                infs = int(json.loads(open(mp, "r", encoding="utf-8-sig").read()).get("inf_count") or 0)
            except Exception:
                pass
        if not infs and os.path.isdir(use_p):
            infs = _count_infs(use_p)
        paths = [("model", use_p)]
        label = f"{folder} (WIM)" if os.path.isfile(wim_p) else folder
        return {"folder": label, "path": use_p, "paths": paths, "source": source, "infs": infs}

    # 1. Exact SystemSKU / HP SystemId (baseboard) / Lenovo 4-char MTM prefix lookup in sku-index.json
    sku = (prof.get("sku") or "").strip().upper()
    board = (prof.get("board") or "").strip().upper()
    model_u = (prof.get("model") or "").strip().upper()
    idx_path = os.path.join(DRIVERS_DIR, "sku-index.json")
    if os.path.isfile(idx_path):
        try:
            idx = json.loads(open(idx_path, "r", encoding="utf-8-sig").read())
            skus_map = idx.get("skus") or idx
            candidates = []
            if sku:
                candidates.append(("SKU", sku))
            if board and board != sku:
                candidates.append(("Board", board))
            # Lenovo 4-char Machine Type prefix (e.g. 21KC from model '21KC001BUS' or SKU 'LENOVO_MT_21KC_...')
            if prof.get("is_lenovo") or "lenovo" in (prof.get("vendor") or "").lower():
                m_mtm = re.search(r"LENOVO_MT_([A-Z0-9]{4})", sku)
                if m_mtm:
                    candidates.append(("Lenovo MTM", m_mtm.group(1)))
                if len(model_u) >= 4 and re.match(r"^[0-9][A-Z0-9]{3}", model_u):
                    candidates.append(("Lenovo MTM", model_u[:4]))
            for kind, key in candidates:
                hit = skus_map.get(key) or skus_map.get(key.lower())
                if isinstance(hit, dict) and hit.get("folder"):
                    info = _pack_info(hit["folder"], f"{kind} {key}")
                    if info:
                        return info
        except Exception:
            pass

    # 1.5 Declarative match-rules.json (Surface, Toughbooks, HP, Lenovo, custom vendors)
    rules_path = os.path.join(DRIVERS_DIR, "match-rules.json")
    if os.path.isfile(rules_path):
        try:
            rdata = json.loads(open(rules_path, "r", encoding="utf-8-sig").read())
            for rule in (rdata.get("rules") or []):
                on = (rule.get("on") or "model").lower()
                pat = (rule.get("match") or "").strip()
                fld = (rule.get("folder") or "").strip()
                if not pat or not fld:
                    continue
                if on == "baseboard":
                    val = prof.get("board") or ""
                elif on == "sku":
                    val = prof.get("sku") or ""
                elif on == "vendor":
                    val = prof.get("vendor") or ""
                else:
                    val = prof.get("model") or ""
                if val and fnmatch.fnmatchcase(val.lower(), pat.lower()):
                    info = _pack_info(fld, f"match-rule ({pat})")
                    if info:
                        return info
        except Exception:
            pass

    # 2. Normalized model name match (with and without canonical vendor prefix)
    norm = re.sub(r"[^A-Za-z0-9\-\+]+", "_", (prof.get("model") or "").strip()).strip("_").lower()
    vcanon = (prof.get("vendor_canonical") or dm.match_vendor_for_dmi(prof.get("vendor"), prof.get("model")) or "").strip()
    norm_pref = f"{vcanon.lower()}_{norm}" if (vcanon and norm and not norm.startswith(vcanon.lower())) else ""
    if norm:
        for fn in sorted(os.listdir(DRIVERS_DIR)):
            if fn.startswith("."):
                continue
            fl = fn.lower()
            if fl == norm or (norm_pref and fl == norm_pref):
                info = _pack_info(fn, "model name")
                if info:
                    return info

    # 3. Scoped .generic/<Vendor> + .generic/Common fallback (works for Dell, HP, Lenovo, Surface, Panasonic, + custom vendors)
    if os.path.isdir(gen_root):
        maker = vcanon
        if not maker:
            if prof.get("is_dell"):
                maker = "Dell"
            elif prof.get("is_surface"):
                maker = "Microsoft"
            elif prof.get("is_panasonic"):
                maker = "Panasonic"
        paths = []
        labels = []
        infs = 0
        if maker:
            mp = _gen_tier_path(maker)
            if mp:
                paths.append((maker.lower(), mp))
                labels.append(f".generic/{maker}" + (" (WIM)" if mp.endswith(".wim") else ""))
                infs += _count_infs(mp)
        if common_path:
            paths.append(("common", common_path))
            labels.append(".generic/Common" + (" (WIM)" if common_path.endswith(".wim") else ""))
            infs += _count_infs(common_path)
        if paths:
            return {
                "folder": " + ".join(labels),
                "path": paths[0][1],
                "paths": paths,
                "source": "generic fallback",
                "infs": infs,
            }

    return {"folder": "", "path": "", "paths": [], "source": "none", "infs": 0}


def list_internal_drives():
    """Return all internal non-USB block disks eligible for WipeBench 2.0 (excludes USB & boot disk)."""
    protected = _boot_disks()
    out = subprocess.check_output(
        ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TRAN,MODEL,SERIAL,TYPE,RM,ROTA"],
        text=True,
    )
    disks = []
    for d in json.loads(out).get("blockdevices", []):
        if d.get("type") != "disk":
            continue
        path = d.get("path") or ""
        name = d.get("name") or ""
        tran = (d.get("tran") or "").lower()
        size = int(d.get("size") or 0)
        if not path or path in protected:
            continue
        if tran == "usb" or d.get("rm") in (True, 1, "1"):
            continue
        if name.startswith(("loop", "ram", "sr", "zram")):
            continue
        if size < 16 * 1000**3:
            continue
        is_nvme = name.startswith("nvme") or tran == "nvme"
        disks.append({
            "dev": path,
            "name": name,
            "size_bytes": size,
            "size_gb": round(size / 1e9, 1),
            "tran": tran or ("nvme" if is_nvme else "sata"),
            "is_nvme": is_nvme,
            "model": (d.get("model") or "Internal Drive").strip(),
            "serial": (d.get("serial") or f"NOSERIAL-{name}").strip(),
            "rotational": bool(d.get("rota")),
        })
    # Sort so primary NVMe is first (OS install target)
    disks.sort(key=lambda x: (0 if x["is_nvme"] else 1, x["name"]))
    return disks


def pc_overview():
    prof = host_profile()
    drives = list_internal_drives()
    drv = match_driver_pack(prof)
    return {
        "boot_mode": boot_mode_from_cmdline(),
        "usb_booted": is_usb_booted(),
        "host": prof,
        "drives": drives,
        "driver_pack": drv,
        "has_wim": os.path.isfile(WIM_PATH),
        "has_cctk": os.path.isfile(CCTK_BIN),
    }


def _dell_bios_prep(log):
    """Clear Dell BIOS password (if standard private helper present) and force AHCI/NVMe storage mode."""
    if os.path.isfile(BIOS_CLEAR_SCRIPT):
        log("Running Dell BIOS password clear helper...")
        r = subprocess.run(["bash", BIOS_CLEAR_SCRIPT], capture_output=True, text=True, timeout=60)
        if r.stdout:
            for line in r.stdout.strip().splitlines()[-4:]:
                log(f"  [bios_clear] {line}")
    if not os.path.isfile(CCTK_BIN):
        log("Note: Dell CCTK not installed on this image; skipping AHCI switch.")
        return

    # Force AHCI/NVMe storage mode to prevent Intel VMD INACCESSIBLE_BOOT_DEVICE BSODs
    for flag in ("--EmbSataRaid=AhciNvme", "--EmbSataRaid=Ahci", "--SataOperation=AhciNvme", "--SataOperation=Ahci"):
        r = subprocess.run([CCTK_BIN, flag], capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            log(f"Dell BIOS storage set to AHCI/NVMe ({flag}) OK!")
            return
    log("Dell CCTK AHCI flag not applicable or already set (continuing).")


def _parse_nvme_sanitize_log(text):
    """Parse `nvme sanitize-log -H` output across nvme-cli 1.x/2.x.

    Returns (sstat, code, pct, low_text) where:
      - sstat: raw integer SSTAT (or None if missing)
      - code: sstat & 0x7 (0=never, 1=completed, 2=in progress, 3=failed, 4=completed w/ dealloc)
      - pct: integer 0..100 from SPROG (or None)
    """
    low = (text or "").lower()
    sstat = None
    m = re.search(r"sanitize\s+status\s*\(sstat\)\s*:\s*(0x[0-9a-f]+|\d+)", low)
    if m:
        sstat = int(m.group(1), 0)
    code = (sstat & 0x7) if sstat is not None else None
    pct = None
    mp = re.search(r"sanitize\s+progress\s*\(sprog\)\s*:\s*(0x[0-9a-f]+|\d+)", low)
    if mp:
        sprog = int(mp.group(1), 0)
        pct = max(0, min(100, int(sprog * 100 / 65535)))
    return sstat, code, pct, low


def _poll_nvme_sanitize(dev, label, d_name, log, prog_cb, max_polls=900):
    """Poll `nvme sanitize-log -H` until SSTAT bits [2:0] leave in-progress (2)."""
    never_ticks = 0
    in_prog_ticks = 0
    for tick in range(max_polls):
        time.sleep(2)
        sl = subprocess.run(["nvme", "sanitize-log", "-H", dev], capture_output=True, text=True, timeout=20)
        if sl.returncode != 0:
            # Controller may momentarily reject log reads right after sanitize starts
            continue
        sstat, code, pct, low = _parse_nvme_sanitize_log(sl.stdout)
        in_prog = (code == 2) or ("in progress" in low)
        if in_prog:
            never_ticks = 0
            pct_str = f" {pct}%" if pct is not None else ""
            prog_cb(f"{d_name}: {label}{pct_str}…")
            if in_prog_ticks == 0 or in_prog_ticks % 5 == 0:
                ss = f"0x{sstat:x}" if sstat is not None else "?"
                log(f"  {label} in progress{pct_str} (SSTAT={ss})...")
            in_prog_ticks += 1
            continue
        if (code in (1, 4)) or ("completed successfully" in low):
            ss = f"0x{sstat:x}" if sstat is not None else "?"
            time.sleep(1)  # allow namespace to finish transitioning ready
            return True, f"completed (SSTAT={ss})"
        if (code == 3) or ("sanitize operation failed" in low):
            ss = f"0x{sstat:x}" if sstat is not None else "?"
            return False, f"sanitize failed (SSTAT={ss})"
        if code == 0:
            never_ticks += 1
            if never_ticks >= 3:
                return False, "sanitize never started (SSTAT=0)"
    return False, "timeout waiting for NVMe sanitize completion"


NVME_IOCTL_IO_CMD = 0xC0484E43


def _nvme_ctrl_and_nsid(dev):
    """Split /dev/nvme0n1 -> ('/dev/nvme0', 1)."""
    m = re.match(r"^(/dev/nvme\d+)n(\d+)$", dev or "")
    if m:
        return m.group(1), int(m.group(2))
    return dev, 1


def _nvme_ata_frozen(dev):
    """Check NVMe ATA Security Freeze Lock via Security Receive protocol 0xEF.

    Returns (is_frozen: bool, status_byte_hex: str).
    On Panasonic CF-33/Toughbook BIOS, byte 9 is 0x29 (bit 3 = 0x08 = Frozen).
    """
    if not shutil.which("nvme"):
        return False, ""
    ctrl, _ = _nvme_ctrl_and_nsid(dev)
    try:
        r = subprocess.run(
            ["nvme", "security-recv", ctrl, "--secp=0xef", "--spsp=0", "--size=16", "--al=16"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return False, ""
        for line in (r.stdout or "").splitlines():
            m = re.match(r"^\s*0000:\s+((?:[0-9a-fA-F]{2}\s+){10,})", line)
            if m:
                b = m.group(1).split()
                if len(b) >= 10:
                    val = int(b[9], 16)
                    return bool(val & 0x08), f"0x{val:02x}"
    except Exception:
        pass
    return False, ""


def _nvme_write_zeroes_caps(dev):
    """Return (supported: bool, lbs: int, nsid: int, dlfeat: int) for NVMe Write Zeroes (opcode 0x08)."""
    ctrl, nsid = _nvme_ctrl_and_nsid(dev)
    name = os.path.basename(dev)
    lbs = 512
    try:
        lbs = int(open(f"/sys/block/{name}/queue/logical_block_size").read().strip())
        if lbs not in (512, 4096):
            lbs = 512
    except Exception:
        lbs = 512

    oncs = 0
    dlfeat = 0
    if shutil.which("nvme"):
        try:
            out = subprocess.check_output(["nvme", "id-ctrl", ctrl], text=True, stderr=subprocess.DEVNULL, timeout=10)
            m = re.search(r"^\s*oncs\s*:\s*(0x[0-9a-fA-F]+|\d+)", out, re.M)
            if m:
                oncs = int(m.group(1), 0)
        except Exception:
            pass
        try:
            out = subprocess.check_output(["nvme", "id-ns", dev], text=True, stderr=subprocess.DEVNULL, timeout=10)
            m = re.search(r"^\s*dlfeat\s*:\s*(0x[0-9a-fA-F]+|\d+)", out, re.M)
            if m:
                dlfeat = int(m.group(1), 0)
        except Exception:
            pass
    return bool(oncs & 0x08), lbs, nsid, dlfeat


def _run_nvme_write_zeroes(dev, size_bytes, log, prog_cb):
    """Issue direct NVMe Write Zeroes (opcode 0x08) across 100% of LBAs + NVMe Flush.

    Bypasses BIOS ATA Security Freeze Lock (0x4286) and TCG Block SID while writing
    explicit zeroes to every LBA (NIST SP 800-88 Rev. 1 Clear) at multi-GB/s speeds.
    Returns (ok: bool, detail: str).
    """
    supported, lbs, nsid, dlfeat = _nvme_write_zeroes_caps(dev)
    if not supported:
        return False, "NVMe Write Zeroes (oncs bit 3) not supported"

    total_lbas = size_bytes // lbs
    if total_lbas <= 0:
        return False, "invalid namespace size"
    # NVMe Write Zeroes NLB is 16-bit 0-based (max 65536 LBAs), cap at 32 MiB per ioctl
    chunk_lbas = min(65536, max(1, (32 * 1024 * 1024) // lbs))
    d_name = os.path.basename(dev)
    log(
        f"  Starting direct NVMe Write Zeroes (opcode 0x08, lbs={lbs}, "
        f"{total_lbas} LBAs, dlfeat={dlfeat}) on {dev}..."
    )

    t0 = time.time()
    last_ui = 0.0
    slba = 0
    fd = os.open(dev, os.O_RDWR)
    try:
        while slba < total_lbas:
            if dw._CANCEL_REQUESTED:
                return False, "CANCELLED"
            n = min(chunk_lbas, total_lbas - slba)
            cdw10 = slba & 0xFFFFFFFF
            cdw11 = (slba >> 32) & 0xFFFFFFFF
            cdw12 = n - 1  # explicit Write Zeroes (no DEAC hint needed)
            buf = bytearray(struct.pack(
                "<BBHIQQQIIIIIIIII",
                0x08, 0, 0, nsid, 0, 0, 0, 0, 0, cdw10, cdw11, cdw12, 0, 0, 0, 0,
            ))
            rc = fcntl.ioctl(fd, NVME_IOCTL_IO_CMD, buf)
            if rc != 0:
                return False, f"NVMe Write Zeroes status 0x{rc:x} at LBA {slba}"
            slba += n
            now = time.time()
            if now - last_ui >= 0.5 or slba >= total_lbas:
                last_ui = now
                el = max(0.01, now - t0)
                pct = min(99, int(100 * slba / total_lbas))
                gbps = (slba * lbs / 1e9) / el
                prog_cb(f"{d_name}: NVMe Write Zeroes: {pct}% ({gbps:.2f} GB/s)…", pct)

        # NVMe Flush (opcode 0x00) to commit zeroed LBAs to FTL/NAND
        prog_cb(f"{d_name}: NVMe Flush (committing zeroes)…", 99)
        fbuf = bytearray(struct.pack(
            "<BBHIQQQIIIIIIIII",
            0x00, 0, 0, nsid, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
        ))
        rc = fcntl.ioctl(fd, NVME_IOCTL_IO_CMD, fbuf)
        if rc != 0:
            return False, f"NVMe Flush status 0x{rc:x}"
    except OSError as e:
        return False, f"ioctl error at LBA {slba}: {e}"
    finally:
        os.close(fd)

    el = max(0.01, time.time() - t0)
    gbps = (size_bytes / 1e9) / el
    return True, f"completed in {el:.1f}s ({gbps:.2f} GB/s)"


def _erase_internal_drive(d, prof, log, prog_cb):
    """NIST SP 800-88 Rev. 1 erase on one internal drive (NVMe Purge -> NVMe Write Zeroes -> nwipe)."""
    dev = d["dev"]
    serial = d["serial"]
    size = d["size_bytes"]
    t0 = time.time()
    before = jm.sample(dev, 64)
    log(f"Erasing {dev}: {d['model']} ({d['size_gb']} GB, SN {serial}, {before['nonzero']}/{before['samples_1mb']} non-zero)")

    # Unmount any stale partitions on target drive
    for p in subprocess.check_output(["lsblk", "-ln", "-o", "PATH", dev], text=True).splitlines()[1:]:
        subprocess.run(["umount", "-lf", p.strip()], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    pol = dw.load_wipe_policy()
    use_firmware = pol["firmware_purge_first"]
    purged = False
    expect_zero = True
    note_extra = ""
    technique, method, result, standard = "none", "-", "FAILED(no erase succeeded)", "-"
    log(f"  Active Wipe Policy: {'Firmware Purge -> ' if use_firmware else 'Always Overwrite: '}{pol['method_label']} (verify={pol['verify_mode']})")

    # 1. Native NVMe firmware Purge (nvme-cli) — check for BIOS ATA Freeze Lock first
    nvme_frozen = False
    if use_firmware and d["is_nvme"] and shutil.which("nvme"):
        nvme_frozen, freeze_hex = _nvme_ata_frozen(dev)
        if nvme_frozen:
            note_extra = f"BIOS ATA Freeze Lock ({freeze_hex})"
            log(
                f"  BIOS ATA Security Freeze Lock detected (secp 0xEF status={freeze_hex}) — "
                "firmware Sanitize/Format refused by SSD; skipping to fast NVMe Write Zeroes / Clear fallback."
            )
        else:
            for sanact, label in [(2, "NVMe Sanitize (block erase)"), (4, "NVMe Sanitize (crypto erase)")]:
                prog_cb(f"{d['name']}: {label}…", 10)
                log(f"  Trying {label} via nvme-cli...")
                r = subprocess.run(["nvme", "sanitize", dev, f"--sanact={sanact}"], capture_output=True, text=True, timeout=60)
                why = (r.stderr or r.stdout or "").strip()
                already_running = (r.returncode != 0) and (
                    "0x401d" in why.lower() or "sanitize in progress" in why.lower()
                )
                if r.returncode == 0 or already_running:
                    if already_running:
                        log("  NVMe Sanitize already in progress (0x401d) — waiting for completion...")
                    ok, poll_msg = _poll_nvme_sanitize(dev, label, d["name"], log, lambda s: prog_cb(s, None))
                    if ok:
                        chk = jm.sample(dev, 64)
                        if chk["read_errors"] > 0:
                            time.sleep(2)
                            chk = jm.sample(dev, 64)
                        if chk["samples_1mb"] > 0 and chk["read_errors"] == 0 and (chk["nonzero"] == 0 or sanact == 4):
                            purged = True
                            technique, method, result, standard = label, f"sanact={sanact}", "success", "NIST 800-88 Purge"
                            log(f"  {label} SUCCEEDED ({chk['nonzero']}/{chk['samples_1mb']} non-zero, {poll_msg}).")
                            break
                        log(
                            f"  {label} finished ({poll_msg}) but verify failed "
                            f"({chk['nonzero']}/{chk['samples_1mb']} non-zero, {chk['read_errors']} read errors)."
                        )
                    else:
                        log(f"  {label} did not complete: {poll_msg}")
                else:
                    log(f"  {label} refused/unsupported: {why[:120]}")

            if not purged:
                prog_cb(f"{d['name']}: NVMe Format NVM (SES=1)…", 20)
                log("  Trying NVMe Format NVM (SES=1)...")
                r = subprocess.run(["nvme", "format", dev, "-s1", "-f"], capture_output=True, text=True, timeout=300)
                if r.returncode == 0:
                    chk = jm.sample(dev, 64)
                    if chk["samples_1mb"] > 0 and chk["nonzero"] == 0 and chk["read_errors"] == 0:
                        purged = True
                        technique, method, result, standard = "NVMe Format NVM (SES=1)", "format-s1", "success", "NIST 800-88 Clear"
                        log("  NVMe Format NVM (SES=1) SUCCEEDED (0/65 non-zero).")

    # 1.5 Fast NVMe Write Zeroes (opcode 0x08 + Flush) — bypasses BIOS ATA Freeze Lock on frozen NVMe drives
    if use_firmware and (not purged) and d["is_nvme"] and pol["overwrite_method"] == "zero":
        ok, detail = _run_nvme_write_zeroes(dev, size, log, prog_cb)
        if ok:
            chk = jm.sample(dev, 64)
            if chk["samples_1mb"] > 0 and chk["nonzero"] == 0 and chk["read_errors"] == 0:
                purged = True
                technique = "NVMe Write Zeroes (opcode 0x08 + Flush)"
                method = "nvme-write-zeroes"
                result = "success"
                standard = "NIST 800-88 Clear"
                log(f"  NVMe Write Zeroes SUCCEEDED ({detail}, 0/{chk['samples_1mb']} non-zero).")
            else:
                log(
                    f"  NVMe Write Zeroes finished ({detail}) but verify had "
                    f"{chk['nonzero']}/{chk['samples_1mb']} non-zero, {chk['read_errors']} read errors — falling back to nwipe."
                )
        elif detail == "CANCELLED":
            purged = True
            technique = "NVMe Write Zeroes (opcode 0x08)"
            method = "nvme-write-zeroes"
            result = "CANCELLED(by operator)"
            standard = "-"
            log("  NVMe Write Zeroes cancelled by operator.")
        else:
            log(f"  NVMe Write Zeroes skipped/failed ({detail}) — falling back to nwipe.")

    # 2. Internal SATA firmware Purge (ATA Sanitize)
    if use_firmware and (not purged) and (not d["is_nvme"]) and shutil.which("hdparm"):
        hd = subprocess.run(["hdparm", "-I", dev], capture_output=True, text=True, timeout=15).stdout or ""
        if "BLOCK_ERASE_EXT" in hd:
            prog_cb(f"{d['name']}: ATA Sanitize (block erase)…", 15)
            ok, why = dw._run_sata_sanitize(dev, "block", progress=lambda n, s, p: prog_cb(f"{n}: {s}", p))
            if ok:
                chk = jm.sample(dev, 64)
                if chk["samples_1mb"] > 0 and chk["nonzero"] == 0 and chk["read_errors"] == 0:
                    purged = True
                    technique, method, result, standard = "ATA Sanitize (block erase)", "sanitize-block", "success", "NIST 800-88 Purge"
                    log("  ATA Sanitize (block erase) SUCCEEDED (0/65 non-zero).")

    # 3. Overwrite fallback (or primary when firmware_purge_first is disabled / non-zero method selected)
    if not purged:
        mkey = pol["overwrite_method"]
        meta = dw.OVERWRITE_METHODS[mkey]
        vmode = pol["verify_mode"]
        expect_zero = bool(meta["expect_zero"])
        log(f"  Running overwrite ({meta['label']}, verify={vmode}) on {dev}...")
        ok, why = dw._run_overwrite(dev, serial, size, progress=lambda n, s, p: prog_cb(f"{d['name']} {s}", p), policy=pol)
        technique = f"Overwrite ({meta['label']}, verify={vmode})"
        method = f"{meta['nwipe_arg']}+verify:{vmode}"
        if ok:
            result, standard = "success", meta["standard"]
        elif why == "CANCELLED":
            result, standard = "CANCELLED(by operator)", "-"
        else:
            result, standard = f"FAILED(overwrite: {why})", "-"

    after = jm.sample(dev, 64) if result.startswith("success") else {"nonzero": "", "read_errors": ""}
    if result == "success" and (after["read_errors"] or (expect_zero and after["nonzero"])):
        if "crypto" not in technique.lower():
            result = f"FAILED(verify: {after['nonzero']} non-zero, {after['read_errors']} read errors)"
            standard = "-"

    row = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host_vendor": prof["vendor"], "host_model": prof["model"], "host_serial": prof["serial"],
        "device": dev, "drive_model": d["model"], "drive_serial": serial, "size_bytes": size,
        "technique": technique, "method": method, "standard": standard, "result": result,
        "firmware": "", "duration_s": round(time.time() - t0, 1),
        "nonzero_before": before["nonzero"], "nonzero_after": after["nonzero"],
        "read_errors_after": after["read_errors"], "percent_used": "", "power_on_hours": "",
        "bridge_usb_id": "internal",
        "note": f"WipeBench 2.0 ({note_extra})" if note_extra else "WipeBench 2.0",
    }
    dw.append_row(row)
    log(f"Logged {dev} ({serial}) -> {result} ({standard}) in {row['duration_s']}s")
    return row


def run_pc_workflow(mode="auto", auto_reboot=True, log_cb=None, progress_cb=None):
    """Run full WipeBench 2.0 internal-PC workflow: BIOS AHCI -> Erase all internal drives -> Pure-Linux Win11 Reimage."""
    t0 = time.time()
    def log(m):
        if log_cb:
            log_cb(m)
    def prog(pct, step):
        if progress_cb:
            progress_cb(pct, step)

    if not is_usb_booted():
        raise RuntimeError("Safety block: This PC Wipe/Reimage only runs when booted from a WipeBench USB stick!")

    dw._CANCEL_REQUESTED = False
    prof = host_profile()
    drives = list_internal_drives()
    if not drives:
        raise RuntimeError("No internal non-USB drives detected! (Check BIOS storage mode AHCI/NVMe)")

    # Panasonic Toughbooks are always Wipe-Only unless user explicitly forced 'reimage'
    do_reimage = (mode == "reimage") or (mode == "auto" and not prof["is_panasonic"])
    log(f"=== WipeBench 2.0 Started: {prof['vendor']} {prof['model']} (SN {prof['serial']}, SKU {prof['sku'] or 'n/a'}) ===")
    log(f"Action: {'WIPE + PURE-LINUX WINDOWS 11 REIMAGE' if do_reimage else 'WIPE ONLY (no Windows)'} | {len(drives)} internal drive(s)")

    # Step 1: Dell BIOS Prep (AHCI/NVMe + password clear)
    if prof["is_dell"]:
        prog(5, "Configuring Dell BIOS (AHCI/NVMe storage mode)…")
        _dell_bios_prep(log)

    # Step 2: Erase every internal drive
    rows = []
    erase_span = 40 if do_reimage else 85
    for idx, d in enumerate(drives):
        if dw._CANCEL_REQUESTED:
            raise RuntimeError("Wipe cancelled by operator.")
        base_pct = 10 + int(erase_span * idx / max(1, len(drives)))
        slot_span = max(1, int(erase_span / max(1, len(drives))))
        prog(base_pct, f"Erasing drive {idx+1}/{len(drives)}: {d['model']} ({d['size_gb']} GB)…")

        def _drv_prog(step_text, dpct=None, bp=base_pct, sp=slot_span):
            if dpct is None:
                prog(bp + min(5, sp), step_text)
            else:
                prog(min(98, bp + int(sp * max(0, min(100, dpct)) / 100)), step_text)

        row = _erase_internal_drive(d, prof, log, _drv_prog)
        rows.append(row)
        if row["result"].startswith("CANCELLED") or dw._CANCEL_REQUESTED:
            raise RuntimeError("Wipe cancelled by operator.")
        if not row["result"].startswith("success"):
            raise RuntimeError(f"Erase failed on {d['dev']} ({d['serial']}): {row['result']}")

    # Step 3: Pure-Linux Windows 11 Reimage (Zero WinPE!)
    if do_reimage:
        if not os.path.isfile(WIM_PATH):
            raise RuntimeError(f"Windows install.wim not found at {WIM_PATH}")
        target = drives[0]
        drv = match_driver_pack(prof)
        log(f"=== Starting Pure-Linux Windows 11 Reimage on {target['dev']} ({prof['wim_edition']}) ===")
        log(f"Driver Pack: {drv['folder'] or 'none'} ({drv['source']}, {drv['infs']} INFs)")
        custom_dir = None
        for cname in ("CustomJohn", "CustomPayload"):
            cp = os.path.join(PAYLOAD_DIR, cname)
            if os.path.isdir(cp):
                custom_dir = cp
                break
        if custom_dir:
            log(f"Custom Payload detected on USB stick: {custom_dir} (staging into Windows)")
        prog(55, f"Applying {prof['wim_edition']} to {target['dev']} (zero WinPE)…")
        wr.reimage_disk(
            disk=target["dev"],
            wim_path=WIM_PATH,
            index=prof["wim_index"],
            drivers_dir=drv["path"] or None,
            drivers_dirs=drv.get("paths") or None,
            custom_dir=custom_dir,
            register_nvram=True,
        )
        log("Windows 11 applied + UEFI BCD built + drivers staged for specialize pass!")
        prog(100, f"Wipe + Windows 11 Reimage COMPLETE in {round(time.time() - t0, 1)}s!")
    else:
        prog(100, f"WIPE-ONLY COMPLETE ({len(rows)} drive(s) verified clean in {round(time.time() - t0, 1)}s)")
        log("=== WIPE-ONLY COMPLETE — SAFE TO POWER OFF ===")

    subprocess.run(["sync"], check=False)
    if auto_reboot:
        log("Auto mode complete — shutting down in 5 seconds (press Cancel/Esc to stay on screen)...")
        for sec in range(5, 0, -1):
            if dw._CANCEL_REQUESTED:
                log("Auto-shutdown cancelled by operator.")
                break
            prog(100, f"Complete — shutting down in {sec}s (Cancel/Esc to abort)…")
            time.sleep(1)
        else:
            subprocess.run(["sync"], check=False)
            log("Powering off now...")
            subprocess.run(["systemctl", "poweroff"], check=False)

    return {
        "host": prof,
        "mode": "reimage" if do_reimage else "wipeonly",
        "drives_wiped": len(rows),
        "elapsed_s": round(time.time() - t0, 1),
    }
