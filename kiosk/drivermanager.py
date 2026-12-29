#!/usr/bin/env python3
"""drivermanager.py - Cross-platform WipeBench multi-vendor driver library manager.

100% compatible with WipeBench's on-disk layout:
  <IMAGE_ROOT>/payload/Drivers/<Model_Name>/drivers.wim (or Win11/) + .wipebench.json
  <IMAGE_ROOT>/payload/Drivers/sku-index.json
  <IMAGE_ROOT>/payload/Drivers/match-rules.json
  <IMAGE_ROOT>/payload/Drivers/custom-vendors.json
  <IMAGE_ROOT>/payload/Drivers/.generic/{Common,<Vendor>,...,generic.json}

Supports:
  - load_vendors() / save_custom_vendor() / delete_custom_vendor() / match_vendor_for_dmi()
  - audit()             : inspect all installed packs + sizes + .inf counts + .generic status
  - fetch_catalogs()    : download/cache Dell, HP, Lenovo, Microsoft Surface, Panasonic, + custom JSON feeds
  - check_updates()     : compare installed packs against live catalogs
  - search_catalog()    : search any/all vendor catalogs by model, vendor, or SKU/SystemId/MTM
  - download_pack()     : fetch, verify SHA-256/MD5, extract (.cab/.exe/.msi/.zip/.wim), pack into drivers.wim
  - import_custom_pack(): import a local folder/archive/WIM or direct URL for any vendor + optional match rule
  - rebuild_sku_index() : rebuild sku-index.json preserving source='manual' entries
  - rebuild_generic()   : dynamically rebuild .generic/{Common,<EveryInstalledVendor>}
"""
import hashlib, json, os, re, shutil, subprocess, tempfile, time, urllib.error, urllib.request, xml.etree.ElementTree as ET, zipfile

IS_WINDOWS = (os.name == "nt")
_DEFAULT_IMG_ROOT = r"C:\WipeBenchImages" if IS_WINDOWS else "/srv/wipebench/images"
IMAGE_ROOT = os.environ.get("WIPEBENCH_IMAGES", _DEFAULT_IMG_ROOT)
DRIVERS_ROOT = os.path.join(IMAGE_ROOT, "payload", "Drivers")
WORK_DIR = os.environ.get(
    "WIPEBENCH_WORK",
    os.path.join(IMAGE_ROOT, "work") if IS_WINDOWS else "/srv/wipebench/work",
)
CAT_DIR = os.path.join(WORK_DIR, "catalogs")

DELL_CAT_URL = "https://downloads.dell.com/catalog/DriverPackCatalog.cab"
HP_CAT_URL = "https://hpia.hpcloud.hp.com/downloads/driverpackcatalog/HPClientDriverPackCatalog.cab"
LENOVO_CAT_URL = "https://download.lenovo.com/cdrt/td/catalogv2.xml"
SURFACE_CAT_URL = "https://raw.githubusercontent.com/maurice-daly/DriverAutomationTool/master/Data/OSDCatalogMicrosoftDriverPack.json"
PANA_PAGE_URL = "https://global-pc-support.connect.panasonic.com/driver/deployment-support-tools/driver-pack"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

_FALLBACK_VENDORS = [
    {
        "id": "dell", "name": "Dell", "dmi_patterns": ["dell"],
        "folder_prefixes": ["dell", "latitude", "optiplex", "precision", "xps", "vostro", "inspiron", "pro_13", "pro_14", "pro_16", "pro_max", "pro_micro", "pro_slim", "pro_tower"],
        "catalog_type": "dell_cab", "catalog_url": DELL_CAT_URL, "enabled": True, "builtin": True,
    },
    {
        "id": "hp", "name": "HP", "dmi_patterns": ["hp", "hewlett-packard", "hewlett packard"],
        "folder_prefixes": ["hp_", "hp-", "elitebook", "probook", "zbook", "elitedesk", "prodesk", "elite_", "pro_mini", "pro_sff", "omnibook", "dragonfly"],
        "catalog_type": "hp_cab", "catalog_url": HP_CAT_URL, "enabled": True, "builtin": True,
    },
    {
        "id": "lenovo", "name": "Lenovo", "dmi_patterns": ["lenovo"],
        "folder_prefixes": ["lenovo_", "lenovo-", "thinkpad", "thinkcentre", "thinkstation", "thinkbook", "ideapad", "yoga_"],
        "catalog_type": "lenovo_xml", "catalog_url": LENOVO_CAT_URL, "enabled": True, "builtin": True,
    },
    {
        "id": "microsoft", "name": "Microsoft", "dmi_patterns": ["microsoft"],
        "folder_prefixes": ["surface"],
        "catalog_type": "surface_json", "catalog_url": SURFACE_CAT_URL, "enabled": True, "builtin": True,
    },
    {
        "id": "panasonic", "name": "Panasonic", "dmi_patterns": ["panasonic"],
        "folder_prefixes": ["cf-", "cf3", "cf5", "cf2", "cf4", "fz-", "fz4", "fz5", "fzg", "fzm", "toughbook", "panasonic"],
        "catalog_type": "panasonic_html", "catalog_url": PANA_PAGE_URL, "enabled": True, "builtin": True,
    },
    {
        "id": "getac", "name": "Getac", "dmi_patterns": ["getac"],
        "folder_prefixes": ["getac_", "getac-", "a140", "b300", "b360", "f110", "k120", "s410", "s510", "ux10", "v110", "x600"],
        "catalog_type": "manual", "catalog_url": "https://support.getac.com", "enabled": True, "builtin": True,
    },
]


def _builtin_vendors_path():
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (
        os.path.join(here, "config", "vendors.json"),
        os.path.join(os.path.dirname(here), "config", "vendors.json"),
        "/opt/wipebench-station/config/vendors.json",
    ):
        if os.path.isfile(cand):
            return cand
    return None


def _custom_vendors_path(drivers_root=None):
    return os.path.join(drivers_root or DRIVERS_ROOT, "custom-vendors.json")


def _slugify_vendor_id(name):
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    return s or "custom"


def load_vendors(drivers_root=None):
    """Return merged list of built-in (config/vendors.json) + user-added (Drivers/custom-vendors.json) vendors."""
    by_id = {}
    bp = _builtin_vendors_path()
    base = _FALLBACK_VENDORS
    if bp:
        try:
            raw = json.loads(open(bp, "r", encoding="utf-8-sig").read())
            if isinstance(raw, dict) and isinstance(raw.get("vendors"), list):
                base = raw["vendors"]
        except Exception:
            pass
    for v in base:
        vid = _slugify_vendor_id(v.get("id") or v.get("name"))
        item = dict(v)
        item["id"] = vid
        item["builtin"] = True
        item.setdefault("enabled", True)
        item.setdefault("dmi_patterns", [vid])
        item.setdefault("folder_prefixes", [vid])
        item.setdefault("catalog_type", "manual")
        item.setdefault("catalog_url", "")
        by_id[vid] = item

    cp = _custom_vendors_path(drivers_root)
    if os.path.isfile(cp):
        try:
            raw = json.loads(open(cp, "r", encoding="utf-8-sig").read())
            items = raw.get("vendors", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for v in items:
                if not isinstance(v, dict) or not (v.get("name") or v.get("id")):
                    continue
                vid = _slugify_vendor_id(v.get("id") or v.get("name"))
                item = dict(v)
                item["id"] = vid
                item["name"] = (v.get("name") or vid).strip()
                item["builtin"] = vid in by_id and by_id[vid].get("builtin", False)
                item.setdefault("enabled", True)
                pats = v.get("dmi_patterns") or [item["name"].lower()]
                if isinstance(pats, str):
                    pats = [x.strip() for x in pats.split(",") if x.strip()]
                item["dmi_patterns"] = [p.lower() for p in pats if p]
                prefs = v.get("folder_prefixes") or [vid + "_", vid + "-", vid]
                if isinstance(prefs, str):
                    prefs = [x.strip().lower() for x in prefs.split(",") if x.strip()]
                item["folder_prefixes"] = [p.lower() for p in prefs if p]
                item["catalog_url"] = (v.get("catalog_url") or "").strip()
                item["catalog_type"] = v.get("catalog_type") or ("custom_json" if item["catalog_url"] else "manual")
                by_id[vid] = item
        except Exception:
            pass
    return list(by_id.values())


def save_custom_vendor(name, dmi_patterns=None, folder_prefixes=None, catalog_url="", enabled=True, drivers_root=None):
    """Add or update a custom vendor in Drivers/custom-vendors.json."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Vendor name is required")
    vid = _slugify_vendor_id(name)
    for b in load_vendors(drivers_root):
        if b["id"] == vid and b.get("builtin"):
            raise ValueError(f"'{b['name']}' is already a built-in vendor")

    if isinstance(dmi_patterns, str):
        pats = [x.strip().lower() for x in dmi_patterns.split(",") if x.strip()]
    elif isinstance(dmi_patterns, list):
        pats = [str(x).strip().lower() for x in dmi_patterns if str(x).strip()]
    else:
        pats = [name.lower()]
    if not pats:
        pats = [name.lower()]

    if isinstance(folder_prefixes, str):
        prefs = [x.strip().lower() for x in folder_prefixes.split(",") if x.strip()]
    elif isinstance(folder_prefixes, list):
        prefs = [str(x).strip().lower() for x in folder_prefixes if str(x).strip()]
    else:
        prefs = [f"{vid}_", f"{vid}-", vid]
    if not prefs:
        prefs = [f"{vid}_", f"{vid}-", vid]

    catalog_url = (catalog_url or "").strip()
    entry = {
        "id": vid,
        "name": name,
        "dmi_patterns": pats,
        "folder_prefixes": prefs,
        "catalog_type": "custom_json" if catalog_url else "manual",
        "catalog_url": catalog_url,
        "enabled": bool(enabled),
        "builtin": False,
        "updated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    cp = _custom_vendors_path(drivers_root)
    os.makedirs(os.path.dirname(cp), exist_ok=True)
    cur = []
    if os.path.isfile(cp):
        try:
            raw = json.loads(open(cp, "r", encoding="utf-8-sig").read())
            cur = raw.get("vendors", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        except Exception:
            cur = []
    cur = [x for x in cur if _slugify_vendor_id(x.get("id") or x.get("name")) != vid]
    cur.append(entry)
    with open(cp, "w", encoding="utf-8") as f:
        json.dump({"schema_version": 1, "vendors": cur}, f, indent=2)
    return entry


def delete_custom_vendor(vendor_id, drivers_root=None):
    vid = _slugify_vendor_id(vendor_id)
    cp = _custom_vendors_path(drivers_root)
    if not os.path.isfile(cp):
        return False
    raw = json.loads(open(cp, "r", encoding="utf-8-sig").read())
    cur = raw.get("vendors", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    nxt = [x for x in cur if _slugify_vendor_id(x.get("id") or x.get("name")) != vid]
    if len(nxt) == len(cur):
        return False
    with open(cp, "w", encoding="utf-8") as f:
        json.dump({"schema_version": 1, "vendors": nxt}, f, indent=2)
    return True


def match_vendor_for_dmi(sys_vendor, model="", drivers_root=None):
    """Map DMI sys_vendor (+ optional product_name) -> canonical vendor display name (e.g. 'HP', 'Lenovo', 'Dell')."""
    vlow = (sys_vendor or "").strip().lower()
    mlow = (model or "").strip().lower()
    if not vlow and not mlow:
        return ""
    for v in load_vendors(drivers_root):
        if not v.get("enabled", True):
            continue
        for pat in v.get("dmi_patterns") or []:
            p = pat.lower().strip()
            if not p:
                continue
            # Avoid false positives for short 2-char patterns like 'hp' inside words like 'alpha'
            if len(p) <= 3:
                if re.search(rf"(^|[^a-z0-9]){re.escape(p)}([^a-z0-9]|$)", vlow):
                    return v["name"]
            elif p in vlow:
                return v["name"]
    # Secondary check on model prefix (e.g. Surface, ThinkPad, EliteBook)
    for v in load_vendors(drivers_root):
        if not v.get("enabled", True):
            continue
        for pref in v.get("folder_prefixes") or []:
            p = pref.lower().rstrip("_-")
            if len(p) >= 4 and p in mlow:
                return v["name"]
    return ""


def detect_pack_vendor(folder_name, meta=None, drivers_root=None):
    """Determine canonical vendor name for an installed driver pack folder."""
    if isinstance(meta, dict):
        mv = (meta.get("vendor") or "").strip()
        if mv:
            # Normalize to configured vendor display name if present
            for v in load_vendors(drivers_root):
                if v["id"] == _slugify_vendor_id(mv) or v["name"].lower() == mv.lower():
                    return v["name"]
            return mv
        if meta.get("dell_version"):
            return "Dell"
    low = (folder_name or "").strip().lower()
    for v in load_vendors(drivers_root):
        for pref in v.get("folder_prefixes") or []:
            if low.startswith(pref.lower()):
                return v["name"]
    # Legacy Panasonic regex (CF33-4, FZ55-2, etc.)
    if re.match(r"^(cf|fz)\d", low):
        return "Panasonic"
    return "Dell"


def _extract_cab(cab_path, dest_dir, expected_name=None):
    os.makedirs(dest_dir, exist_ok=True)
    if IS_WINDOWS:
        # Windows expand.exe needs -R to preserve embedded filenames in single-file CABs,
        # and refuses to expand into the same directory as the source .cab.
        tmp_out = tempfile.mkdtemp(prefix="wb-cab-", dir=os.path.dirname(os.path.abspath(dest_dir)))
        try:
            if expected_name:
                target_file = os.path.join(tmp_out, expected_name)
                r = subprocess.run(["expand.exe", cab_path, target_file], capture_output=True)
                if r.returncode != 0 or not os.path.isfile(target_file):
                    subprocess.run(["expand.exe", "-R", "-F:*", cab_path, tmp_out], check=True, stdout=subprocess.DEVNULL)
            else:
                subprocess.run(["expand.exe", "-R", "-F:*", cab_path, tmp_out], check=True, stdout=subprocess.DEVNULL)
            for name in os.listdir(tmp_out):
                src = os.path.join(tmp_out, name)
                dst_name = expected_name if (expected_name and name.lower().endswith(".cab")) else name
                dst = os.path.join(dest_dir, dst_name)
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                elif os.path.exists(dst):
                    os.remove(dst)
                shutil.move(src, dst)
        finally:
            shutil.rmtree(tmp_out, ignore_errors=True)
        return
    if shutil.which("cabextract"):
        # HP Authenticode-signed CABs emit a harmless "extra bytes at end of file" warning
        r = subprocess.run(["cabextract", "-q", "-d", dest_dir, cab_path], capture_output=True, text=True)
        if r.returncode != 0 and not os.listdir(dest_dir):
            raise RuntimeError(f"cabextract failed: {(r.stderr or r.stdout).strip()[:200]}")
        return
    if shutil.which("7z"):
        subprocess.run(["7z", "x", "-y", f"-o{dest_dir}", cab_path], stdout=subprocess.DEVNULL, check=True)
        return
    raise RuntimeError("No CAB extractor found (install cabextract or p7zip-full)")

# Known-bad INFs that DISM/pnputil refuses into Win11 (verified 2026-12-10)
GENERIC_KNOWN_BAD_RE = re.compile(r"^(rtsuersdoms|rtsuer|wdtkernel)\.inf$", re.I)

# Lean exclusions (graphics/audio/camera/NPU/WWAN left to Windows Update)
GENERIC_LEAN_CLASSES = {"display", "camera", "computeaccelerator", "media", "audioprocessingobject", "softwarecomponent"}
GENERIC_LEAN_NAME_RE = re.compile(
    r"^(iigd|igcc|igfx|intcsst|intcoed|intcsdw|intcusb|intcaudio|intcdaud|"
    r"iacamera|iaisp|iactrllogic|ivd|npu|detectionverification|wwan|qcmbb|dlcdcncm|mbb)",
    re.I,
)
_INF_CLASS_RE = re.compile(r'^\s*Class\s*=\s*"?([A-Za-z0-9_]+)', re.I | re.M)
_INF_VER_RE = re.compile(r'^\s*DriverVer\s*=\s*[^,\r\n]*,\s*([0-9]+(?:\.[0-9]+){1,3})', re.I | re.M)
_INF_MFG_RE = re.compile(r'^\s*\[Manufacturer\]\s*$(.*?)^\s*\[', re.I | re.M | re.S)


def _read_inf_facts(path, pack_name):
    """Parse an INF file (handling UTF-16 BOM, UTF-8, latin-1) into (name, class, ver_tuple, ver_str, arch, dir, pack)."""
    try:
        raw = open(path, "rb").read()
    except OSError:
        return None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="ignore")
    elif raw.startswith(b"\xef\xbb\xbf"):
        text = raw[3:].decode("utf-8", errors="ignore")
    else:
        text = raw.decode("utf-8", errors="ignore")

    m_cls = _INF_CLASS_RE.search(text)
    cls = m_cls.group(1) if m_cls else ""
    m_ver = _INF_VER_RE.search(text)
    ver_str = m_ver.group(1) if m_ver else "0.0"
    ver_tuple = tuple(int(x) for x in ver_str.split(".")) + (0, 0, 0, 0)
    ver_tuple = ver_tuple[:4]

    arch = "any"
    m_mfg = _INF_MFG_RE.search(text)
    if m_mfg:
        sec = m_mfg.group(1).lower()
        if "ntamd64" in sec:
            arch = "x64"
        elif any(a in sec for a in ("ntarm64", "ntx86", "ntia64")):
            arch = "other"

    return {
        "name": os.path.basename(path).lower(),
        "cls": cls,
        "cls_low": cls.lower(),
        "ver": ver_tuple,
        "ver_str": ver_str,
        "arch": arch,
        "dir": os.path.dirname(path),
        "path": path,
        "pack": pack_name,
    }


def normalize_folder(model):
    return re.sub(r"[^A-Za-z0-9\-\+]+", "_", model.strip()).strip("_")


def _http_get(url, dest=None, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if dest:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                shutil.copyfileobj(resp, f, 1024 * 1024)
            return dest
        return resp.read()


def _dir_stats(path):
    """Fast recursive size + .inf count using os.scandir (avoids extra stat syscalls on Windows NTFS)."""
    total = 0
    infs = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            if entry.name.lower().endswith(".inf"):
                                infs += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return total, infs


def _rmtree_force(path):
    """Remove a directory tree cleanly on both Linux and Windows (clears read-only attributes)."""
    import stat
    def _onerr(func, p, exc_info):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except Exception:
            pass
    shutil.rmtree(path, onerror=_onerr)


def delete_pack(folder, drivers_root=None):
    """Delete an installed driver pack folder and remove its entries from sku-index.json."""
    root = drivers_root or DRIVERS_ROOT
    name = (folder or "").strip()
    if not name or name.startswith(".") or "/" in name or "\\" in name or ".." in name:
        raise RuntimeError(f"Invalid driver pack folder name: {folder!r}")
    pdir = os.path.join(root, name)
    if not os.path.isdir(pdir):
        raise RuntimeError(f"Driver pack '{name}' not found.")
    # Guard against path traversal via realpath
    if os.path.dirname(os.path.realpath(pdir)) != os.path.realpath(root):
        raise RuntimeError("Refusing to delete path outside Drivers root.")
    sz, _ = _dir_stats(pdir)
    _rmtree_force(pdir)

    # Clean stale references from sku-index.json if present
    si = os.path.join(root, "sku-index.json")
    if os.path.isfile(si):
        try:
            j = json.loads(open(si, "r", encoding="utf-8-sig").read())
            skus = j.get("skus")
            if isinstance(skus, dict):
                changed = False
                for k in list(skus.keys()):
                    val = skus[k]
                    folder_val = val.get("folder") if isinstance(val, dict) else str(val)
                    if folder_val == name:
                        del skus[k]
                        changed = True
                if changed:
                    with open(si, "w", encoding="utf-8") as f:
                        json.dump(j, f, indent=2)
        except Exception:
            pass

    return {"ok": True, "deleted": name, "freed_mb": round(sz / (1024 * 1024), 1)}


def audit(drivers_root=None):
    root = drivers_root or DRIVERS_ROOT
    packs = []
    if not os.path.isdir(root):
        return {"drivers_root": root, "packs": [], "total_bytes": 0, "sku_count": 0, "generic": None}

    total_bytes = 0
    for name in sorted(os.listdir(root), key=str.lower):
        if name.startswith("."):
            continue
        pdir = os.path.join(root, name)
        if not os.path.isdir(pdir):
            continue
        meta = {}
        mp = os.path.join(pdir, ".wipebench.json")
        if os.path.isfile(mp):
            try:
                meta = json.loads(open(mp, "r", encoding="utf-8-sig").read())
            except Exception:
                pass
        # Fast stats: read size via du -sb on Linux for speed on large trees, pure Python on Windows
        sz = 0
        if not IS_WINDOWS and shutil.which("du"):
            try:
                out = subprocess.check_output(["du", "-sb", pdir], text=True)
                sz = int(out.split()[0])
            except Exception:
                sz, _ = _dir_stats(pdir)
        else:
            sz, _ = _dir_stats(pdir)
        total_bytes += sz
        has_wim = os.path.isfile(os.path.join(pdir, "drivers.wim"))
        has_win11 = has_wim or os.path.isdir(os.path.join(pdir, "Win11"))
        vendor = detect_pack_vendor(name, meta, drivers_root=root)
        packs.append({
            "folder": name,
            "model": meta.get("model") or name.replace("_", " "),
            "vendor": vendor,
            "version": meta.get("dell_version") or meta.get("version") or meta.get("catalog_version") or "",
            "released": meta.get("released") or "",
            "skus": meta.get("skus") or "",
            "source_url": meta.get("source_url") or "",
            "imported_utc": meta.get("imported_utc") or "",
            "size_mb": round(sz / (1024 * 1024), 1),
            "size_bytes": sz,
            "has_win11": has_win11,
            "has_wim": has_wim,
            "format": "wim" if has_wim else "dir",
            "has_meta": bool(meta),
        })

    sku_count = 0
    cat_ver = ""
    si = os.path.join(root, "sku-index.json")
    if os.path.isfile(si):
        try:
            j = json.loads(open(si, "r", encoding="utf-8-sig").read())
            sku_count = len(j.get("skus", {}))
            cat_ver = j.get("catalog_version", "")
        except Exception:
            pass

    gen_info = None
    gp = os.path.join(root, ".generic", "generic.json")
    if os.path.isfile(gp):
        try:
            gj = json.loads(open(gp, "r", encoding="utf-8-sig").read())
            if not IS_WINDOWS and shutil.which("du"):
                gen_sz = int(subprocess.check_output(["du", "-sb", os.path.join(root, ".generic")], text=True).split()[0])
            else:
                gen_sz, _ = _dir_stats(os.path.join(root, ".generic"))
            gen_info = {
                "built_utc": gj.get("built_utc", ""),
                "pack_count": len(gj.get("all_packs", [])),
                "size_gb": round(gen_sz / (1024 ** 3), 2),
                "tiers": sorted(list((gj.get("tiers") or {}).keys())),
            }
        except Exception:
            pass

    return {
        "drivers_root": root,
        "pack_count": len(packs),
        "total_gb": round(total_bytes / (1024 ** 3), 2),
        "total_bytes": total_bytes,
        "sku_count": sku_count,
        "catalog_version": cat_ver,
        "generic": gen_info,
        "packs": packs,
    }


def _load_dell_catalog(force=False, log_cb=None):
    os.makedirs(CAT_DIR, exist_ok=True)
    xml_path = os.path.join(CAT_DIR, "DriverPackCatalog.xml")
    cab_path = os.path.join(CAT_DIR, "DriverPackCatalog.cab")
    fresh = os.path.isfile(xml_path) and (time.time() - os.path.getmtime(xml_path) < 86400)
    if force or not fresh:
        if log_cb:
            log_cb("Downloading Dell DriverPackCatalog.cab ...")
        _http_get(DELL_CAT_URL, dest=cab_path, timeout=90)
        _extract_cab(cab_path, CAT_DIR, expected_name="DriverPackCatalog.xml")
    # Parse XML (strip namespaces cleanly)
    entries = []
    tree = ET.parse(xml_path)
    root = tree.getroot()
    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}")[0] + "}"
    cat_ver = root.attrib.get("version", "")

    for dp in root.findall(f".//{ns}DriverPackage"):
        os_codes = [o.attrib.get("osCode", "") for o in dp.findall(f".//{ns}OperatingSystem")]
        if not any("Windows11" in c or "Win11" in c for c in os_codes):
            continue
        path = dp.attrib.get("path", "")
        if not path:
            continue
        ver = dp.attrib.get("dellVersion", "") or dp.attrib.get("vendorVersion", "")
        rel = (dp.attrib.get("dateTime", "") or "")[:10]
        md5 = dp.attrib.get("hashMD5", "")
        size = int(dp.attrib.get("size") or 0)
        # Collect models + SKUs
        for brand in dp.findall(f".//{ns}Brand"):
            bname = (brand.findtext(f"{ns}Display") or "").strip()
            for mod in brand.findall(f".//{ns}Model"):
                mname = (mod.findtext(f"{ns}Display") or "").strip()
                skus = mod.attrib.get("systemID", "")
                full_model = f"{bname} {mname}".strip() if (bname and not mname.lower().startswith(bname.lower())) else mname
                if not full_model:
                    continue
                entries.append({
                    "vendor": "Dell",
                    "model": full_model,
                    "folder": normalize_folder(full_model),
                    "skus": skus,
                    "version": ver,
                    "released": rel,
                    "md5": md5,
                    "size_mb": round(size / (1024 * 1024), 1),
                    "url": "https://downloads.dell.com/" + path.lstrip("/"),
                    "catalog_version": cat_ver,
                })
    # Deduplicate by (folder, version) merging SKUs and keeping newest version per folder
    by_folder = {}
    for e in entries:
        k = e["folder"].lower()
        cur = by_folder.get(k)
        if not cur or (e["released"], e["version"]) > (cur["released"], cur["version"]):
            if cur and cur["skus"]:
                merged = sorted(set(filter(None, cur["skus"].split(",") + e["skus"].split(","))))
                e["skus"] = ",".join(merged)
            by_folder[k] = e
        else:
            merged = sorted(set(filter(None, cur["skus"].split(",") + e["skus"].split(","))))
            cur["skus"] = ",".join(merged)
    return list(by_folder.values()), cat_ver


def _load_surface_catalog(force=False, log_cb=None):
    os.makedirs(CAT_DIR, exist_ok=True)
    jpath = os.path.join(CAT_DIR, "MicrosoftDriverPack.json")
    fresh = os.path.isfile(jpath) and (time.time() - os.path.getmtime(jpath) < 86400)
    if force or not fresh:
        if log_cb:
            log_cb("Downloading Surface driver catalog ...")
        _http_get(SURFACE_CAT_URL, dest=jpath, timeout=60)
    raw = json.loads(open(jpath, "r", encoding="utf-8-sig").read())
    items = raw if isinstance(raw, list) else raw.get("DriverPacks") or raw.get("Catalog") or []
    by_model = {}
    for it in items:
        os_name = str(it.get("OperatingSystem") or it.get("OS") or "")
        arch = str(it.get("OSArchitecture") or "").lower()
        if "11" not in os_name:
            continue
        if arch and arch not in ("amd64", "x64"):
            continue
        model = str(it.get("Model") or it.get("Name") or "").strip()
        url = str(it.get("Url") or it.get("DownloadURL") or it.get("URL") or "").strip()
        if not model or not url:
            continue
        ver = str(it.get("Version") or it.get("Build") or it.get("CatalogVersion") or "")
        rel_raw = str(it.get("ReleaseDate") or "").strip()
        m_rel = re.match(r"^(\d{2})\.(\d{2})\.(\d{2})$", rel_raw)
        rel = f"20{m_rel.group(1)}-{m_rel.group(2)}-{m_rel.group(3)}" if m_rel else rel_raw[:10]
        fn = str(it.get("FileName") or url.rsplit("/", 1)[-1])
        m = re.search(r"_Win\d+_(\d+)_(.+)\.msi$", fn, re.I) or re.search(r"_(\d{5})_([\d\.]+)\.msi$", fn, re.I)
        if m:
            ver = f"{m.group(1)}_{m.group(2)}"
        raw_sku = it.get("SystemId") or it.get("SystemSKU") or ""
        if isinstance(raw_sku, list):
            skus_str = ",".join(str(x).strip() for x in raw_sku if str(x).strip())
        else:
            skus_str = str(raw_sku).strip()
        entry = {
            "vendor": "Microsoft",
            "model": model,
            "folder": normalize_folder(model),
            "skus": skus_str,
            "version": ver,
            "released": rel,
            "md5": str(it.get("HashMD5") or ""),
            "size_mb": 0,
            "url": url,
            "page_url": str(it.get("UpdatePage") or it.get("InfoURL") or it.get("PageURL") or ""),
        }
        k = model.lower()
        if k not in by_model or entry["version"] > by_model[k]["version"]:
            by_model[k] = entry
    return list(by_model.values())


def _pana_board_name(model):
    """'CF-33[Y/8/9/0] (mk4)' -> 'CF33-4' (Win32_BaseBoard.Product form)."""
    m_fam = re.match(r"^([^\[\(]+)", model or "")
    fam = m_fam.group(1).strip().replace("-", "") if m_fam else ""
    m_mk = re.search(r"\(mk([0-9A-Za-z.]+)\)", model or "", re.I)
    mk = m_mk.group(1) if m_mk else ""
    if fam and mk:
        return f"{fam}-{mk}"
    return fam or ""


def _resolve_panasonic_detail(detail_url, log=None):
    """Fetch a Panasonic /dldocs/<id> detail page and return {url, index_no, released}."""
    if not detail_url:
        return {}
    if detail_url.startswith("/"):
        detail_url = "https://global-pc-support.connect.panasonic.com" + detail_url
    if log:
        log(f"Resolving Panasonic detail page {detail_url} ...")
    html = _http_get(detail_url, timeout=60).decode("utf-8", "ignore")
    info = {}
    for k_raw, v_raw in re.findall(r"<tr[^>]*>\s*<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", html, re.I | re.S):
        k = re.sub(r"<[^>]+>", "", k_raw).strip()
        v = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", v_raw)).strip()
        if k:
            info[k] = v
    url = ""
    for sec in re.findall(r"<section.*?</section>", html, re.I | re.S):
        if re.search(r"download file", sec, re.I):
            m = re.search(r'<a[^>]+href="([^"]+)"', sec, re.I | re.S)
            if m:
                url = m.group(1).strip()
                break
    if not url:
        m = re.search(r"https://na\.panasonic\.com/computer/cab/[^\"'<> \s]+", html, re.I)
        if m:
            url = m.group(0).strip()
    # Normalize release date (e.g. "7/9/2026" or "2026/07/09" -> "2026-07-09")
    rel_raw = info.get("Release Date", "").strip()
    rel = rel_raw
    m_mdy = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", rel_raw)
    m_ymd = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})$", rel_raw)
    if m_mdy:
        rel = f"{m_mdy.group(3)}-{int(m_mdy.group(1)):02d}-{int(m_mdy.group(2)):02d}"
    elif m_ymd:
        rel = f"{m_ymd.group(1)}-{int(m_ymd.group(2)):02d}-{int(m_ymd.group(3)):02d}"
    return {
        "url": url,
        "index_no": info.get("Index No", "").strip(),
        "released": rel,
        "detail_url": detail_url,
    }


def _load_panasonic_catalog(force=False, log_cb=None):
    """Scrape Panasonic Toughbook Enterprise CAB Win11 catalog (cached 24h)."""
    os.makedirs(CAT_DIR, exist_ok=True)
    hpath = os.path.join(CAT_DIR, "PanasonicDriverPack.html")
    fresh = os.path.isfile(hpath) and (time.time() - os.path.getmtime(hpath) < 86400)
    if force or not fresh:
        if log_cb:
            log_cb("Downloading Panasonic driver-pack catalog page ...")
        _http_get(PANA_PAGE_URL, dest=hpath, timeout=60)
    html = open(hpath, "r", encoding="utf-8", errors="ignore").read()
    by_board = {}
    cards = re.split(r'<div\s+class="bg"', html)[1:]
    for card in cards:
        m_h4 = re.search(r"<h4[^>]*>(.*?)</h4>", card, re.I | re.S)
        if not m_h4:
            continue
        model = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m_h4.group(1))).strip()
        board = _pana_board_name(model)
        if not board:
            continue
        pkg_type = None
        for frag in re.split(r"(?=<strong)", card, flags=re.I):
            m_st = re.search(r"<strong[^>]*>(.*?)</strong>", frag, re.I | re.S)
            if m_st:
                t = re.sub(r"<[^>]+>", "", m_st.group(1)).strip()
                if re.search(r"Enterprise\s*CAB", t, re.I):
                    pkg_type = "Enterprise CAB"
                elif re.search(r"One-Click", t, re.I):
                    pkg_type = "One-Click Bundle"
                else:
                    pkg_type = t
            if pkg_type != "Enterprise CAB":
                continue
            for href, text_raw in re.findall(r'<a\s+class="ic_link"\s+href="([^"]+)"[^>]*>(.*?)</a>', frag, re.I | re.S):
                link_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text_raw)).strip()
                if not link_txt.lower().startswith("windows 11"):
                    continue
                detail_url = href.strip()
                if detail_url.startswith("/"):
                    detail_url = "https://global-pc-support.connect.panasonic.com" + detail_url
                m_ver = re.search(r"(Ver\.[A-Za-z0-9.\-]+)", link_txt, re.I)
                ver = m_ver.group(1) if m_ver else link_txt
                entry = {
                    "vendor": "Panasonic",
                    "model": f"{model} ({board})",
                    "folder": board,
                    "skus": board,
                    "version": ver,
                    "released": "",
                    "md5": "",
                    "size_mb": 0,
                    "url": detail_url,
                    "page_url": detail_url,
                    "_sort_os": link_txt,
                }
                k = board.lower()
                if k not in by_board or entry["_sort_os"] > by_board[k]["_sort_os"]:
                    by_board[k] = entry
    out = []
    for e in by_board.values():
        e.pop("_sort_os", None)
        out.append(e)
    return sorted(out, key=lambda x: x["folder"].lower())


def _load_hp_catalog(force=False, log_cb=None, url=HP_CAT_URL):
    """Download & parse official HP Client Driver Pack Catalog (Windows 11 64-bit)."""
    os.makedirs(CAT_DIR, exist_ok=True)
    xml_path = os.path.join(CAT_DIR, "HPClientDriverPackCatalog.xml")
    cab_path = os.path.join(CAT_DIR, "HPClientDriverPackCatalog.cab")
    fresh = os.path.isfile(xml_path) and (time.time() - os.path.getmtime(xml_path) < 86400)
    if force or not fresh:
        if log_cb:
            log_cb("Downloading HP Client Driver Pack Catalog (.cab) ...")
        _http_get(url or HP_CAT_URL, dest=cab_path, timeout=90)
        _extract_cab(cab_path, CAT_DIR, expected_name="HPClientDriverPackCatalog.xml")

    tree = ET.parse(xml_path)
    root = tree.getroot()
    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}")[0] + "}"

    def _txt(el, tag):
        t = el.findtext(f"{ns}{tag}")
        return t.strip() if t else ""

    softpaqs = {}
    for sp in root.findall(f".//{ns}SoftPaq"):
        sid = _txt(sp, "Id")
        if not sid:
            continue
        sp_url = _txt(sp, "Url")
        if sp_url.startswith("http://"):
            sp_url = "https://" + sp_url[7:]
        elif sp_url.startswith("ftp://"):
            sp_url = "https://" + sp_url[6:]
        softpaqs[sid] = {
            "id": sid,
            "name": _txt(sp, "Name"),
            "version": _txt(sp, "Version") or sid,
            "released": _txt(sp, "DateReleased")[:10],
            "url": sp_url,
            "size": int(_txt(sp, "Size") or 0),
            "md5": _txt(sp, "MD5"),
            "sha256": _txt(sp, "SHA256"),
        }

    by_folder = {}
    for prod in root.findall(f".//{ns}ProductOSDriverPack"):
        arch = _txt(prod, "Architecture").lower()
        os_name = _txt(prod, "OSName")
        if arch and "64" not in arch:
            continue
        if "windows 11" not in os_name.lower() and "win11" not in os_name.lower():
            continue
        spid = _txt(prod, "SoftPaqId")
        sp = softpaqs.get(spid)
        if not sp or not sp["url"]:
            continue
        mname = _txt(prod, "SystemName")
        sys_id = _txt(prod, "SystemId").upper()
        if not mname:
            continue
        disp = mname if mname.lower().startswith("hp ") else f"HP {mname}"
        folder = normalize_folder(disp)
        entry = {
            "vendor": "HP",
            "model": disp,
            "folder": folder,
            "skus": sys_id,
            "version": f"{sp['id']} ({sp['version']})" if sp["version"] and sp["version"] != sp["id"] else sp["id"],
            "released": sp["released"],
            "md5": sp["md5"],
            "sha256": sp["sha256"],
            "size_mb": round(sp["size"] / (1024 * 1024), 1) if sp["size"] else 0,
            "url": sp["url"],
            "_os_sort": os_name,
        }
        k = folder.lower()
        cur = by_folder.get(k)
        if not cur or (entry["released"], entry["_os_sort"], entry["version"]) > (cur["released"], cur["_os_sort"], cur["version"]):
            if cur and cur["skus"]:
                merged = sorted(set(filter(None, cur["skus"].split(",") + entry["skus"].split(","))))
                entry["skus"] = ",".join(merged)
            by_folder[k] = entry
        else:
            merged = sorted(set(filter(None, cur["skus"].split(",") + entry["skus"].split(","))))
            cur["skus"] = ",".join(merged)

    out = []
    for e in by_folder.values():
        e.pop("_os_sort", None)
        out.append(e)
    return sorted(out, key=lambda x: x["model"].lower())


def _load_lenovo_catalog(force=False, log_cb=None, url=LENOVO_CAT_URL):
    """Download & parse official Lenovo Commercial SCCM Driver Pack Catalog v2 (Windows 11)."""
    os.makedirs(CAT_DIR, exist_ok=True)
    xml_path = os.path.join(CAT_DIR, "LenovoCatalogV2.xml")
    fresh = os.path.isfile(xml_path) and (time.time() - os.path.getmtime(xml_path) < 86400)
    if force or not fresh:
        if log_cb:
            log_cb("Downloading Lenovo catalogv2.xml ...")
        _http_get(url or LENOVO_CAT_URL, dest=xml_path, timeout=90)

    tree = ET.parse(xml_path)
    root = tree.getroot()
    by_folder = {}
    for mod in root.findall(".//Model"):
        mname = (mod.attrib.get("name") or "").strip()
        arch = (mod.attrib.get("arch") or "").strip().lower()
        if not mname:
            continue
        if arch and any(x in arch for x in ("arm", "32", "x86")):
            continue
        types = sorted(set(
            (t.text or "").strip().upper()
            for t in mod.findall("./Types/Type")
            if (t.text or "").strip()
        ))
        skus_str = ",".join(types)

        best = None
        for sccm in mod.findall("./SCCM"):
            os_code = (sccm.attrib.get("os") or "").lower()
            if "win11" not in os_code and "windows 11" not in os_code:
                continue
            dl_url = (sccm.text or "").strip()
            if not dl_url:
                continue
            ver = (sccm.attrib.get("version") or "").strip()
            rel = (sccm.attrib.get("date") or "").strip()[:10]
            sha256 = (sccm.attrib.get("crc") or "").strip()
            if len(sha256) != 64:
                sha256 = ""
            md5 = (sccm.attrib.get("md5") or "").strip()
            cand = (rel, os_code, ver, dl_url, sha256, md5)
            if best is None or cand[:3] > best[:3]:
                best = cand
        if not best:
            continue

        rel, _, ver, dl_url, sha256, md5 = best
        disp = mname if mname.lower().startswith("lenovo ") else f"Lenovo {mname}"
        folder = normalize_folder(disp)
        entry = {
            "vendor": "Lenovo",
            "model": disp,
            "folder": folder,
            "skus": skus_str,
            "version": ver,
            "released": rel,
            "md5": md5,
            "sha256": sha256,
            "size_mb": 0,
            "url": dl_url,
        }
        k = folder.lower()
        cur = by_folder.get(k)
        if not cur or (entry["released"], entry["version"]) > (cur["released"], cur["version"]):
            if cur and cur["skus"]:
                merged = sorted(set(filter(None, cur["skus"].split(",") + entry["skus"].split(","))))
                entry["skus"] = ",".join(merged)
            by_folder[k] = entry
        else:
            merged = sorted(set(filter(None, cur["skus"].split(",") + entry["skus"].split(","))))
            cur["skus"] = ",".join(merged)
    return sorted(by_folder.values(), key=lambda x: x["model"].lower())


def _load_custom_json_catalog(vdef, force=False, log_cb=None):
    """Fetch a user-configured JSON catalog feed for a custom vendor."""
    url = (vdef.get("catalog_url") or "").strip()
    if not url:
        return []
    os.makedirs(CAT_DIR, exist_ok=True)
    jpath = os.path.join(CAT_DIR, f"custom_{vdef['id']}.json")
    fresh = os.path.isfile(jpath) and (time.time() - os.path.getmtime(jpath) < 86400)
    if force or not fresh:
        if log_cb:
            log_cb(f"Downloading custom catalog for {vdef['name']} ...")
        _http_get(url, dest=jpath, timeout=60)
    raw = json.loads(open(jpath, "r", encoding="utf-8-sig").read())
    items = raw if isinstance(raw, list) else (raw.get("packs") or raw.get("DriverPacks") or raw.get("models") or [])
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        model = str(it.get("model") or it.get("Model") or it.get("name") or "").strip()
        dl_url = str(it.get("url") or it.get("Url") or it.get("download_url") or "").strip()
        if not model or not dl_url:
            continue
        raw_sku = it.get("skus") or it.get("sku") or it.get("SystemId") or ""
        if isinstance(raw_sku, list):
            skus_str = ",".join(str(x).strip() for x in raw_sku if str(x).strip())
        else:
            skus_str = str(raw_sku).strip()
        out.append({
            "vendor": vdef["name"],
            "model": model,
            "folder": normalize_folder(str(it.get("folder") or f"{vdef['name']}_{model}")),
            "skus": skus_str,
            "version": str(it.get("version") or it.get("Version") or ""),
            "released": str(it.get("released") or it.get("ReleaseDate") or "")[:10],
            "md5": str(it.get("md5") or it.get("HashMD5") or ""),
            "sha256": str(it.get("sha256") or it.get("SHA256") or ""),
            "size_mb": float(it.get("size_mb") or 0),
            "url": dl_url,
            "page_url": str(it.get("page_url") or ""),
        })
    return out


def fetch_catalogs(force=False, log_cb=None, vendor_filter="all"):
    vf = (vendor_filter or "all").strip().lower()
    vendors = load_vendors()
    by_vendor = {}
    cat_ver = ""

    def _want(vid, aliases=()):
        return vf in ("all", "") or vf == vid or vf in aliases

    if _want("dell"):
        try:
            dell, cat_ver = _load_dell_catalog(force=force, log_cb=log_cb)
            by_vendor["dell"] = dell
        except Exception as e:
            if log_cb:
                log_cb(f"Warning: Dell catalog fetch failed: {e}")
            by_vendor["dell"] = []
    else:
        by_vendor["dell"] = []

    if _want("hp", ("hewlett-packard",)):
        try:
            by_vendor["hp"] = _load_hp_catalog(force=force, log_cb=log_cb)
        except Exception as e:
            if log_cb:
                log_cb(f"Warning: HP catalog fetch failed: {e}")
            by_vendor["hp"] = []
    else:
        by_vendor["hp"] = []

    if _want("lenovo"):
        try:
            by_vendor["lenovo"] = _load_lenovo_catalog(force=force, log_cb=log_cb)
        except Exception as e:
            if log_cb:
                log_cb(f"Warning: Lenovo catalog fetch failed: {e}")
            by_vendor["lenovo"] = []
    else:
        by_vendor["lenovo"] = []

    if _want("microsoft", ("surface",)):
        try:
            by_vendor["microsoft"] = _load_surface_catalog(force=force, log_cb=log_cb)
        except Exception as e:
            if log_cb:
                log_cb(f"Warning: Surface catalog fetch failed: {e}")
            by_vendor["microsoft"] = []
    else:
        by_vendor["microsoft"] = []

    if _want("panasonic", ("toughbook",)):
        try:
            by_vendor["panasonic"] = _load_panasonic_catalog(force=force, log_cb=log_cb)
        except Exception as e:
            if log_cb:
                log_cb(f"Warning: Panasonic catalog fetch failed: {e}")
            by_vendor["panasonic"] = []
    else:
        by_vendor["panasonic"] = []

    # Custom JSON catalogs
    for v in vendors:
        if not v.get("enabled", True):
            continue
        if v.get("catalog_type") == "custom_json" and v.get("catalog_url"):
            if _want(v["id"], (v["name"].lower(),)):
                try:
                    by_vendor[v["id"]] = _load_custom_json_catalog(v, force=force, log_cb=log_cb)
                except Exception as e:
                    if log_cb:
                        log_cb(f"Warning: Custom catalog '{v['name']}' fetch failed: {e}")
                    by_vendor[v["id"]] = []

    return {
        "dell_catalog_version": cat_ver,
        "dell": by_vendor.get("dell", []),
        "hp": by_vendor.get("hp", []),
        "lenovo": by_vendor.get("lenovo", []),
        "surface": by_vendor.get("microsoft", []),
        "panasonic": by_vendor.get("panasonic", []),
        "by_vendor": by_vendor,
    }


def search_catalog(query, vendor="all", force=False):
    vf = (vendor or "all").strip().lower()
    cats = fetch_catalogs(force=force, vendor_filter=vf)
    q = (query or "").strip().lower()
    pool = []
    for entries in (cats.get("by_vendor") or {}).values():
        pool.extend(entries)
    if not q:
        return pool[:80]
    terms = [t for t in re.split(r"\s+", q) if t]
    hits = []
    for e in pool:
        hay = f"{e.get('vendor','')} {e.get('model','')} {e.get('folder','')} {e.get('skus','')}".lower()
        if all(t in hay for t in terms):
            hits.append(e)
    return hits[:100]


def check_updates(force=False, log_cb=None):
    aud = audit()
    cats = fetch_catalogs(force=force, log_cb=log_cb)
    by_folder = {}
    by_sku = {}
    all_entries = []
    for entries in (cats.get("by_vendor") or {}).values():
        all_entries.extend(entries)
    for e in all_entries:
        by_folder[e["folder"].lower()] = e
        for sku in filter(None, e.get("skus", "").split(",")):
            by_sku[sku.strip().upper()] = e

    outdated = []
    current = []
    unmatched = []
    for p in aud["packs"]:
        match = by_folder.get(p["folder"].lower())
        if not match and p["skus"]:
            for sku in filter(None, p["skus"].split(",")):
                if sku.strip().upper() in by_sku:
                    match = by_sku[sku.strip().upper()]
                    break
        if not match:
            unmatched.append(p)
            continue
        if match["vendor"] == "Panasonic" and match.get("page_url") and not match.get("released"):
            try:
                det = _resolve_panasonic_detail(match["page_url"], log=log_cb)
                if det.get("released"):
                    match = dict(match)
                    match["released"] = det["released"]
                    if det.get("index_no"):
                        match["version"] = f"{match['version']} ({det['index_no']})"
                    if det.get("url"):
                        match["url"] = det["url"]
            except Exception:
                pass
        cur_v = (p["version"] or "").strip()
        new_v = (match["version"] or "").strip()
        # Strip leading Windows build prefix (e.g. "22631_26.032.16435.0" -> "26.032.16435.0")
        cur_cmp = re.sub(r"^\d{5}_", "", cur_v)
        new_cmp = re.sub(r"^\d{5}_", "", new_v)
        def _ver_tuple(s):
            nums = [int(x) for x in re.findall(r"\d+", s)]
            return tuple(nums) if nums else ()
        is_newer = False
        if new_v and cur_v != new_v and cur_cmp != new_cmp:
            if match["vendor"] == "Microsoft":
                # Compare numeric version tuples when both look like Surface YY.DDD.NNNN.0 versions;
                # otherwise fall back to release date comparison so newer scraped packs aren't flagged outdated.
                if re.match(r"^\d{2}\.\d+\.\d+", cur_cmp) and re.match(r"^\d{2}\.\d+\.\d+", new_cmp):
                    is_newer = _ver_tuple(new_cmp) > _ver_tuple(cur_cmp)
                else:
                    is_newer = bool(match["released"] and (not p["released"] or match["released"] > p["released"]))
            else:
                is_newer = (match["released"] >= p["released"] or not p["released"])
        if is_newer:
            outdated.append({
                "folder": p["folder"],
                "model": p["model"],
                "vendor": match["vendor"],
                "installed_version": cur_v or "unknown",
                "installed_released": p["released"],
                "latest_version": new_v,
                "latest_released": match["released"],
                "url": match["url"],
                "page_url": match.get("page_url", ""),
                "md5": match.get("md5", ""),
                "sha256": match.get("sha256", ""),
                "skus": match["skus"] or p["skus"],
                "size_mb": match["size_mb"],
            })
        else:
            current.append(p)
    return {
        "dell_catalog_version": cats["dell_catalog_version"],
        "outdated": outdated,
        "current_count": len(current),
        "unmatched_count": len(unmatched),
    }


def _resolve_surface_msi_from_page(page_url, log=None):
    """Scrape Microsoft's Surface download page for the newest Win11 .msi direct download URL."""
    if not page_url:
        return None
    if log:
        log(f"Resolving live Microsoft download link from {page_url} ...")
    html = _http_get(page_url, timeout=30).decode("utf-8", "ignore")
    links = sorted(set(re.findall(r'https://download\.microsoft\.com/[^"\'<> \s]+\.msi', html, re.I)))
    cands = []
    for l in links:
        fn = l.rsplit("/", 1)[-1]
        m = re.search(r"_Win(\d+)_(\d+)_(.+)\.msi$", fn, re.I)
        if m and m.group(1) == "11":
            cands.append((int(m.group(2)), m.group(3), l))
    if not cands:
        return links[-1] if links else None
    cands.sort(reverse=True)
    return cands[0][2]


def _extract_archive(archive, stage, log=None):
    """Cross-platform extraction for .cab, .msi, .zip, .7z, and vendor SFX .exe driver packs."""
    fname = os.path.basename(archive)
    low = fname.lower()
    if low.endswith(".cab"):
        _extract_cab(archive, stage)
    elif low.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            zf.extractall(stage)
    elif low.endswith(".msi"):
        if IS_WINDOWS:
            subprocess.run(["msiexec.exe", "/a", archive, "/qn", f"TARGETDIR={stage}"], check=True)
        else:
            subprocess.run(["msiextract", "-C", stage, archive], check=True)
    else:
        # Vendor SFX .exe (Dell, HP SoftPaq, Lenovo Inno/NSIS/7z) or .7z
        extracted = False
        sevenz = shutil.which("7z") or (r"C:\Program Files\7-Zip\7z.exe" if IS_WINDOWS and os.path.isfile(r"C:\Program Files\7-Zip\7z.exe") else None)
        if sevenz:
            r = subprocess.run([sevenz, "x", "-y", f"-o{stage}", archive], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _, infs = _dir_stats(stage)
            if r.returncode == 0 and (infs > 0 or any(f.lower().endswith((".cab", ".zip")) for _, _, fs in os.walk(stage) for f in fs)):
                extracted = True
        if (not extracted) and shutil.which("innoextract"):
            if log:
                log(f"Trying innoextract on {fname} ...")
            r = subprocess.run(["innoextract", "-s", "-d", stage, archive], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if r.returncode == 0:
                extracted = True
        if (not extracted) and IS_WINDOWS and low.endswith(".exe"):
            # Try standard silent extract flags for HP SoftPaq (/s /e /f) and Lenovo (/VERYSILENT /DIR= /EXTRACT=YES)
            for cmd in (
                [archive, "/s", "/e", "/f", stage],
                [archive, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/DIR={stage}", "/EXTRACT=YES"],
                [archive, "/s", f"/e={stage}"],
            ):
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
                _, infs = _dir_stats(stage)
                if infs > 0:
                    extracted = True
                    break
        if not extracted and not sevenz:
            raise RuntimeError(f"Cannot extract {fname}: install p7zip-full (and innoextract for Lenovo Inno .exe packs)")
        # Unpack any nested .cab / .zip archives dropped by an SFX wrapper
        for r_dir, _, fs in os.walk(stage):
            for inner in list(fs):
                il = inner.lower()
                ip = os.path.join(r_dir, inner)
                if il.endswith(".cab"):
                    try:
                        _extract_cab(ip, r_dir)
                        os.remove(ip)
                    except Exception:
                        pass
                elif il.endswith(".zip"):
                    try:
                        with zipfile.ZipFile(ip, "r") as zf:
                            zf.extractall(r_dir)
                        os.remove(ip)
                    except Exception:
                        pass


def _pack_stage_into_folder(stage, folder, model, vendor, version="", released="", skus="", url="", md5="", sha256="", source_kind="wipebench-station", log=None):
    """Install an already-extracted driver tree (or .wim) into DRIVERS_ROOT/<folder>."""
    _, infs = _dir_stats(stage)
    if infs == 0:
        raise RuntimeError(f"No .inf driver files found for {model}")
    if log:
        log(f"Found {infs} .inf driver files.")

    dst_pack = os.path.join(DRIVERS_ROOT, folder)
    dst_win11 = os.path.join(dst_pack, "Win11")
    dst_wim = os.path.join(dst_pack, "drivers.wim")
    if os.path.isdir(dst_pack):
        shutil.rmtree(dst_pack)
    os.makedirs(dst_pack, exist_ok=True)
    if not IS_WINDOWS:
        subprocess.run(["chmod", "-R", "a+rX", stage], check=False)

    pack_format = "dir"
    if shutil.which("wimlib-imagex"):
        if log:
            log(f"Packing {infs} drivers into {folder}/drivers.wim (XPRESS)...")
        subprocess.run(
            ["wimlib-imagex", "capture", stage, dst_wim, model, "--compress=XPRESS"],
            check=True, stdout=subprocess.DEVNULL,
        )
        if not IS_WINDOWS:
            os.chmod(dst_wim, 0o644)
        pack_format = "wim"
        if log:
            log(f"Packed {folder}/drivers.wim ({round(os.path.getsize(dst_wim)/1e6, 1)} MB)")
    elif IS_WINDOWS and shutil.which("dism.exe"):
        if log:
            log(f"Packing {infs} drivers into {folder}/drivers.wim via DISM (fast)...")
        r = subprocess.run(
            ["dism.exe", "/Capture-Image", f"/ImageFile:{dst_wim}", f"/CaptureDir:{stage}", f"/Name:{model}", "/Compress:fast"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if r.returncode == 0 and os.path.isfile(dst_wim):
            pack_format = "wim"
            if log:
                log(f"Packed {folder}/drivers.wim ({round(os.path.getsize(dst_wim)/1e6, 1)} MB)")
        else:
            shutil.move(stage, dst_win11)
            stage = None
    else:
        shutil.move(stage, dst_win11)
        stage = None

    meta = {
        "vendor": vendor,
        "model": model,
        "folder": folder,
        "skus": skus,
        "name_source": source_kind,
        "dell_version": version if vendor == "Dell" else "",
        "version": version,
        "catalog_version": version,
        "released": released,
        "os_codes": "Windows11",
        "format": pack_format,
        "inf_count": infs,
        "source_url": url,
        "md5": md5,
        "sha256": sha256,
        "imported_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with open(os.path.join(dst_pack, ".wipebench.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    if log:
        log(f"Installed pack -> {dst_pack} ({pack_format}, {infs} .inf files)")
    return stage, pack_format, infs


def download_pack(vendor, model, url, version="", released="", skus="", md5="", sha256="", folder_name="", page_url="", log_cb=None):
    def log(m):
        if log_cb:
            log_cb(m)

    folder = folder_name or normalize_folder(model)
    dl_dir = os.path.join(WORK_DIR, "dl")
    os.makedirs(dl_dir, exist_ok=True)

    # Panasonic catalog entries point at /dldocs/<id> detail pages; resolve the real archive URL first
    if vendor == "Panasonic" or "/dldocs/" in (url or ""):
        det = _resolve_panasonic_detail(page_url or url, log=log)
        if not det.get("url"):
            raise RuntimeError(f"Could not resolve Panasonic download archive URL from {page_url or url}")
        url = det["url"]
        if det.get("released") and not released:
            released = det["released"]
        if det.get("index_no") and det["index_no"] not in (version or ""):
            version = f"{version} ({det['index_no']})".strip() if version else det["index_no"]
        log(f"Resolved Panasonic archive: {url} (released {released or 'unknown'})")

    fname = url.split("?")[0].rsplit("/", 1)[-1] or "driverpack.bin"
    archive = os.path.join(dl_dir, fname)

    log(f"Downloading {vendor} {model} ({version}) from {url} ...")
    try:
        _http_get(url, dest=archive, timeout=600)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404) and page_url:
            live_url = _resolve_surface_msi_from_page(page_url, log=log)
            if live_url and live_url != url:
                url = live_url
                fname = url.split("?")[0].rsplit("/", 1)[-1]
                archive = os.path.join(dl_dir, fname)
                mv = re.search(r"_Win\d+_(\d+)_(.+)\.msi$", fname, re.I)
                if mv:
                    version = f"{mv.group(1)}_{mv.group(2)}"
                log(f"Found live MSI ({version}): {url}")
                _http_get(url, dest=archive, timeout=600)
            else:
                raise
        else:
            raise
    log(f"Downloaded {round(os.path.getsize(archive)/1e6, 1)} MB.")

    if sha256:
        log("Verifying SHA-256 ...")
        h = hashlib.sha256()
        with open(archive, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        got = h.hexdigest().upper()
        if got != sha256.upper():
            raise RuntimeError(f"SHA-256 mismatch! Expected {sha256.upper()}, got {got}")
        log(f"SHA-256 OK ({got[:16]}...)")
    elif md5:
        log("Verifying MD5 ...")
        h = hashlib.md5()
        with open(archive, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        got = h.hexdigest().upper()
        if got != md5.upper():
            raise RuntimeError(f"MD5 mismatch! Expected {md5.upper()}, got {got}")
        log(f"MD5 OK ({got})")

    stage = tempfile.mkdtemp(prefix="wb-drv-", dir=WORK_DIR)
    try:
        log(f"Extracting {fname} ...")
        _extract_archive(archive, stage, log=log)
        stage, _, _ = _pack_stage_into_folder(
            stage, folder, model, vendor,
            version=version, released=released, skus=skus,
            url=url, md5=md5, sha256=sha256,
            source_kind="wipebench-station", log=log,
        )
    finally:
        if stage and os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)
        if os.path.isfile(archive):
            os.remove(archive)

    rebuild_sku_index(log_cb=log)
    return {"folder": folder, "vendor": vendor, "model": model, "version": version}


def _upsert_match_rule(folder, pattern, match_on="model", note=""):
    """Add or update a wildcard match rule in Drivers/match-rules.json."""
    pattern = (pattern or "").strip()
    if not pattern:
        return
    rp = os.path.join(DRIVERS_ROOT, "match-rules.json")
    data = {"note": "Declarative driver pack match rules.", "rules": []}
    if os.path.isfile(rp):
        try:
            data = json.loads(open(rp, "r", encoding="utf-8-sig").read())
            if not isinstance(data.get("rules"), list):
                data["rules"] = []
        except Exception:
            pass
    match_on = match_on if match_on in ("model", "baseboard", "sku", "vendor") else "model"
    rules = [
        r for r in data["rules"]
        if not (r.get("folder") == folder and (r.get("match") or "").lower() == pattern.lower() and (r.get("on") or "model") == match_on)
    ]
    rules.insert(0, {
        "match": pattern,
        "on": match_on,
        "folder": folder,
        "note": note or f"Added by WipeBench custom pack import ({folder})",
    })
    data["rules"] = rules
    with open(rp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def import_custom_pack(vendor, model, source, version="", skus="", match_pattern="", match_on="model", log_cb=None):
    """Import a driver pack for ANY vendor from a local folder, local archive (.zip/.cab/.exe/.msi/.7z/.wim), or direct URL."""
    def log(m):
        if log_cb:
            log_cb(m)

    vendor = (vendor or "").strip()
    model = (model or "").strip()
    source = (source or "").strip()
    if not vendor or not model or not source:
        raise ValueError("vendor, model, and source (URL or local path) are required")

    # Auto-register custom vendor if not already known
    known_ids = {v["id"] for v in load_vendors()}
    vid = _slugify_vendor_id(vendor)
    if vid not in known_ids:
        save_custom_vendor(vendor, dmi_patterns=[vendor.lower()])
        log(f"Auto-registered custom vendor '{vendor}' in Drivers/custom-vendors.json")

    folder = normalize_folder(model if model.lower().startswith(vendor.lower()) else f"{vendor}_{model}")
    os.makedirs(WORK_DIR, exist_ok=True)
    os.makedirs(DRIVERS_ROOT, exist_ok=True)

    downloaded_tmp = None
    src_path = source
    is_url = source.lower().startswith(("http://", "https://"))
    try:
        if is_url:
            dl_dir = os.path.join(WORK_DIR, "dl")
            os.makedirs(dl_dir, exist_ok=True)
            fname = source.split("?")[0].rsplit("/", 1)[-1] or "custom_pack.zip"
            downloaded_tmp = os.path.join(dl_dir, fname)
            log(f"Downloading custom pack from {source} ...")
            _http_get(source, dest=downloaded_tmp, timeout=600)
            log(f"Downloaded {round(os.path.getsize(downloaded_tmp)/1e6, 1)} MB.")
            src_path = downloaded_tmp

        if not os.path.exists(src_path):
            raise FileNotFoundError(f"Source path not found: {src_path}")

        # Direct .wim import (fast path)
        if os.path.isfile(src_path) and src_path.lower().endswith(".wim"):
            dst_pack = os.path.join(DRIVERS_ROOT, folder)
            os.makedirs(dst_pack, exist_ok=True)
            dst_wim = os.path.join(dst_pack, "drivers.wim")
            shutil.copy2(src_path, dst_wim)
            if not IS_WINDOWS:
                os.chmod(dst_wim, 0o644)
            meta = {
                "vendor": vendor,
                "model": model,
                "folder": folder,
                "skus": skus,
                "name_source": "custom-import",
                "version": version or "custom",
                "released": time.strftime("%Y-%m-%d", time.gmtime()),
                "os_codes": "Windows11",
                "format": "wim",
                "source_url": source if is_url else "",
                "imported_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            with open(os.path.join(dst_pack, ".wipebench.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
            log(f"Imported WIM driver pack -> {dst_wim}")
        else:
            stage = tempfile.mkdtemp(prefix="wb-imp-", dir=WORK_DIR)
            try:
                if os.path.isdir(src_path):
                    log(f"Copying driver directory {src_path} ...")
                    shutil.copytree(src_path, stage, dirs_exist_ok=True)
                else:
                    log(f"Extracting {os.path.basename(src_path)} ...")
                    _extract_archive(src_path, stage, log=log)
                stage, _, _ = _pack_stage_into_folder(
                    stage, folder, model, vendor,
                    version=version or "custom",
                    released=time.strftime("%Y-%m-%d", time.gmtime()),
                    skus=skus,
                    url=source if is_url else "",
                    source_kind="custom-import",
                    log=log,
                )
            finally:
                if stage and os.path.isdir(stage):
                    shutil.rmtree(stage, ignore_errors=True)

        if match_pattern:
            _upsert_match_rule(folder, match_pattern, match_on=match_on)
            log(f"Added match-rules.json rule: {match_on} ~ '{match_pattern}' -> {folder}")
        rebuild_sku_index(log_cb=log)
        return {"folder": folder, "vendor": vendor, "model": model}
    finally:
        if downloaded_tmp and os.path.isfile(downloaded_tmp):
            os.remove(downloaded_tmp)


def rebuild_sku_index(log_cb=None):
    si_path = os.path.join(DRIVERS_ROOT, "sku-index.json")
    manual = {}
    cat_ver = ""
    if os.path.isfile(si_path):
        try:
            old = json.loads(open(si_path, "r", encoding="utf-8-sig").read())
            cat_ver = old.get("catalog_version", "")
            for k, v in old.get("skus", {}).items():
                if v.get("source") == "manual":
                    manual[k.upper()] = v
        except Exception:
            pass

    skus = dict(manual)
    for name in sorted(os.listdir(DRIVERS_ROOT)):
        if name.startswith("."):
            continue
        mp = os.path.join(DRIVERS_ROOT, name, ".wipebench.json")
        if not os.path.isfile(mp):
            continue
        try:
            m = json.loads(open(mp, "r", encoding="utf-8-sig").read())
            for sku in filter(None, (m.get("skus") or "").split(",")):
                s = sku.strip().upper()
                if s and s not in skus:
                    skus[s] = {"folder": name, "model": m.get("model", name), "source": "manifest"}
        except Exception:
            pass

    out = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "catalog_version": cat_ver,
        "note": "SystemSKU -> driver pack folder. Built by WipeBench Kiosk. Manual entries preserved.",
        "skus": dict(sorted(skus.items())),
    }
    with open(si_path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    if log_cb:
        log_cb(f"Rebuilt sku-index.json ({len(skus)} SKU mappings).")
    return len(skus)


def _dir_mb(path):
    try:
        out = subprocess.check_output(["du", "-sb", path], text=True, stderr=subprocess.DEVNULL)
        return round(int(out.split()[0]) / (1024 * 1024))
    except Exception:
        total, _ = _dir_stats(path)
        return round(total / (1024 * 1024))


def _get_units(infs):
    """Group INFs into top-most directory units per pack (skipping nested sub-units carried by a parent)."""
    by_key = {}
    for r in infs:
        by_key.setdefault((r["pack"], r["rel_dir"]), []).append(r)
    keys_sorted = sorted(by_key.keys(), key=lambda x: (x[0], len(x[1])))
    kept = []
    kept_by_pack = {}
    for pn, rd in keys_sorted:
        rd_low = rd.lower()
        parents = kept_by_pack.get(pn, [])
        if any(p == "." or rd_low.startswith(p + os.sep) for p in parents):
            continue
        kept.append((pn, rd))
        kept_by_pack.setdefault(pn, []).append(rd_low)

    by_pack = {}
    for r in infs:
        by_pack.setdefault(r["pack"], []).append(r)

    units = []
    for pn, rd in kept:
        rd_low = rd.lower()
        rd_pref = rd_low + os.sep
        under = [
            r for r in by_pack[pn]
            if rd_low == "." or r["rel_dir"].lower() == rd_low or r["rel_dir"].lower().startswith(rd_pref)
        ]
        key = ";".join(sorted({f"{r['name']}|{r['ver_str']}" for r in under}))
        top = max(under, key=lambda r: r["ver"])
        units.append({"pack": pn, "rel_dir": rd, "infs": under, "key": key, "top": top})
    return units


def _copy_units(units, dest, pack_sources):
    """Copy selected driver units into dest, mounting each WIM pack at most once."""
    os.makedirs(dest, exist_ok=True)
    used = set()
    by_pack = {}
    for u in units:
        stem = os.path.splitext(u["top"]["name"])[0]
        base = re.sub(r"[^A-Za-z0-9.\-_]+", "_", f"{stem}_{u['top']['ver_str']}")
        name = base
        i = 1
        while name in used:
            i += 1
            name = f"{base}_{i}"
        used.add(name)
        by_pack.setdefault(u["pack"], []).append((u["rel_dir"], os.path.join(dest, name)))

    os.makedirs(WORK_DIR, exist_ok=True)
    mnt = tempfile.mkdtemp(prefix="wb-wimmnt-", dir=WORK_DIR)
    try:
        for pn, items in by_pack.items():
            src_info = pack_sources[pn]
            if src_info["is_wim"]:
                subprocess.run(["wimlib-imagex", "mount", src_info["path"], "1", mnt], check=True, stdout=subprocess.DEVNULL)
                try:
                    for rel_dir, dst_dir in items:
                        src_dir = mnt if rel_dir == "." else os.path.join(mnt, rel_dir)
                        shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
                finally:
                    subprocess.run(["wimlib-imagex", "unmount", mnt], check=False, stdout=subprocess.DEVNULL)
            else:
                for rel_dir, dst_dir in items:
                    src_dir = src_info["path"] if rel_dir == "." else os.path.join(src_info["path"], rel_dir)
                    shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
    finally:
        shutil.rmtree(mnt, ignore_errors=True)


def rebuild_generic(log_cb=None, lean=True, makers=None, pack_wim=True):
    """Dynamically rebuild .generic/{Common,<Vendor>,...} across all installed vendors."""
    def log(m):
        if log_cb:
            log_cb(m)

    t0 = time.time()
    use_wim = bool(pack_wim and shutil.which("wimlib-imagex"))
    gen_root = os.path.join(DRIVERS_ROOT, ".generic")
    pack_names = sorted(
        n for n in os.listdir(DRIVERS_ROOT)
        if not n.startswith(".")
        and os.path.isdir(os.path.join(DRIVERS_ROOT, n))
        and not os.path.islink(os.path.join(DRIVERS_ROOT, n))
    ) if os.path.isdir(DRIVERS_ROOT) else []

    if not pack_names:
        if os.path.isdir(gen_root):
            log("No model packs in Drivers/ — keeping existing .generic/ tiers untouched.")
            return {"kept_existing": True}
        raise RuntimeError("No driver packs installed — refusing to build empty .generic/")

    log(f"Scanning INFs across {len(pack_names)} installed driver packs...")
    all_infs = []
    pack_sources = {}
    os.makedirs(WORK_DIR, exist_ok=True)
    scan_mnt = tempfile.mkdtemp(prefix="wb-wimscan-", dir=WORK_DIR)
    try:
        for pn in pack_names:
            pdir = os.path.join(DRIVERS_ROOT, pn)
            wim_p = os.path.join(pdir, "drivers.wim")
            if os.path.isfile(wim_p) and shutil.which("wimlib-imagex"):
                pack_sources[pn] = {"is_wim": True, "path": wim_p}
                subprocess.run(["wimlib-imagex", "mount", wim_p, "1", scan_mnt], check=True, stdout=subprocess.DEVNULL)
                try:
                    for root, _, files in os.walk(scan_mnt):
                        for fn in files:
                            if fn.lower().endswith(".inf"):
                                facts = _read_inf_facts(os.path.join(root, fn), pn)
                                if facts:
                                    facts["rel_dir"] = os.path.relpath(root, scan_mnt)
                                    all_infs.append(facts)
                finally:
                    subprocess.run(["wimlib-imagex", "unmount", scan_mnt], check=False, stdout=subprocess.DEVNULL)
            else:
                pack_sources[pn] = {"is_wim": False, "path": pdir}
                for root, _, files in os.walk(pdir):
                    for fn in files:
                        if fn.lower().endswith(".inf"):
                            facts = _read_inf_facts(os.path.join(root, fn), pn)
                            if facts:
                                facts["rel_dir"] = os.path.relpath(root, pdir)
                                all_infs.append(facts)
    finally:
        shutil.rmtree(scan_mnt, ignore_errors=True)

    # Drop non-x64, Firmware class, and known-bad INFs (RtsUerSDOMs, RtsUer, WDTKernel)
    all_infs = [
        r for r in all_infs
        if r["arch"] != "other"
        and r["cls_low"] != "firmware"
        and not GENERIC_KNOWN_BAD_RE.match(r["name"])
    ]
    log(f"  {len(all_infs)} usable x64 INFs (firmware, non-x64, and known-bad dropped) in {round(time.time() - t0, 1)}s")

    if lean:
        bad_keys = {
            (r["pack"], r["rel_dir"]) for r in all_infs
            if r["cls_low"] in GENERIC_LEAN_CLASSES or GENERIC_LEAN_NAME_RE.match(r["name"])
        }
        before = len(all_infs)
        all_infs = [r for r in all_infs if (r["pack"], r["rel_dir"]) not in bad_keys]
        log(f"  Lean filter: excluded {before - len(all_infs)} GPU/audio/camera/NPU/WWAN INFs (left to Windows Update)")

    prev_manifest = None
    prev_json = os.path.join(gen_root, "generic.json")
    if os.path.isfile(prev_json):
        try:
            prev_manifest = json.loads(open(prev_json, "r", encoding="utf-8-sig").read())
        except Exception:
            pass
    have_set = set(pack_names)

    stage = os.path.join(DRIVERS_ROOT, ".generic.new")
    if os.path.exists(stage):
        shutil.rmtree(stage)
    os.makedirs(stage, exist_ok=True)
    try:
        manifest = {
            "note": "Fallback driver tiers built by WipeBench Kiosk (rebuild_generic). Do not edit by hand - rebuild.",
            "built_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "format": "wim" if use_wim else "dir",
            "all_packs": pack_names,
            "tiers": {},
        }

        def keep_prev_tier(tier_name, reason):
            prev_wim = os.path.join(gen_root, f"{tier_name}.wim")
            prev_dir = os.path.join(gen_root, tier_name)
            if os.path.isfile(prev_wim):
                shutil.copy2(prev_wim, os.path.join(stage, f"{tier_name}.wim"))
            elif os.path.isdir(prev_dir):
                shutil.copytree(prev_dir, os.path.join(stage, tier_name), dirs_exist_ok=True)
            else:
                return False
            if prev_manifest and isinstance(prev_manifest.get("tiers"), dict) and tier_name in prev_manifest["tiers"]:
                manifest["tiers"][tier_name] = prev_manifest["tiers"][tier_name]
            log(f"  {tier_name:<10}: kept previous tier ({reason})")
            return True

        def _finalize_tier(tier_name, tier_dir):
            if use_wim:
                wim_out = os.path.join(stage, f"{tier_name}.wim")
                subprocess.run(
                    ["wimlib-imagex", "capture", tier_dir, wim_out, f"WipeBench Generic {tier_name}", "--compress=XPRESS"],
                    check=True, stdout=subprocess.DEVNULL,
                )
                os.chmod(wim_out, 0o644)
                shutil.rmtree(tier_dir)
                return round(os.path.getsize(wim_out) / (1024 * 1024))
            return _dir_mb(tier_dir)

        # 1. Common tier (Class=Net, ialpss*, iastor*; newest version per INF name across all packs)
        prev_all = (prev_manifest or {}).get("all_packs") or []
        missing_common = [p for p in prev_all if p not in have_set]
        if missing_common and keep_prev_tier("Common", f"{len(missing_common)} prior source pack(s) absent"):
            pass
        else:
            common_infs = [
                r for r in all_infs
                if r["cls_low"] == "net" or r["name"].startswith("ialpss") or r["name"].startswith("iastor")
            ]
            by_name = {}
            for r in common_infs:
                cur = by_name.get(r["name"])
                if cur is None or r["ver"] > cur["ver"]:
                    by_name[r["name"]] = r
            seen_k = set()
            common_units = []
            for u in _get_units(list(by_name.values())):
                if u["key"] not in seen_k:
                    seen_k.add(u["key"])
                    common_units.append(u)
            cdir = os.path.join(stage, "Common")
            _copy_units(common_units, cdir, pack_sources)
            mb = _finalize_tier("Common", cdir)
            log(f"  Common    : {len(common_units)} packages, {mb:,} MB" + (" (WIM)" if use_wim else ""))
            manifest["tiers"]["Common"] = {
                "packages": len(common_units),
                "size_mb": mb,
                "format": "wim" if use_wim else "dir",
                "rule": "Class=Net, ialpss*, iastor*; newest per INF name; all packs",
                "lean": lean,
            }

        # 2. Per-maker tiers — dynamically discovered across ALL installed vendors (Dell, HP, Lenovo, Microsoft, Panasonic, + custom)
        packs_by_vendor = {}
        for p in pack_names:
            meta = {}
            mp = os.path.join(DRIVERS_ROOT, p, ".wipebench.json")
            if os.path.isfile(mp):
                try:
                    meta = json.loads(open(mp, "r", encoding="utf-8-sig").read())
                except Exception:
                    pass
            vname = detect_pack_vendor(p, meta)
            packs_by_vendor.setdefault(vname, []).append(p)

        tier_makers = list(makers) if makers else sorted(packs_by_vendor.keys())
        for maker in tier_makers:
            src_packs = packs_by_vendor.get(maker, [])
            prev_src = ((prev_manifest or {}).get("tiers") or {}).get(maker, {}).get("source_packs") or []
            missing = [p for p in prev_src if p not in have_set]
            if missing and keep_prev_tier(maker, f"{len(missing)}/{len(prev_src)} prior source pack(s) absent"):
                continue
            if not src_packs:
                log(f"  {maker:<10}: no source packs — skipped")
                continue
            src_set = set(src_packs)
            m_infs = [r for r in all_infs if r["pack"] in src_set]
            seen_k = set()
            m_units = []
            for u in _get_units(m_infs):
                if u["key"] not in seen_k:
                    seen_k.add(u["key"])
                    m_units.append(u)
            mdir = os.path.join(stage, maker)
            _copy_units(m_units, mdir, pack_sources)
            mb = _finalize_tier(maker, mdir)
            log(f"  {maker:<10}: {len(m_units)} packages from {len(src_packs)} packs, {mb:,} MB" + (" (WIM)" if use_wim else ""))
            manifest["tiers"][maker] = {
                "packages": len(m_units),
                "size_mb": mb,
                "format": "wim" if use_wim else "dir",
                "source_packs": src_packs,
                "rule": "union of maker's packs, firmware dropped, identical packages once, distinct versions kept",
                "lean": lean,
            }

        with open(os.path.join(stage, "generic.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)

        old_bak = gen_root + ".old"
        if os.path.exists(old_bak):
            shutil.rmtree(old_bak)
        if os.path.exists(gen_root):
            os.rename(gen_root, old_bak)
        shutil.move(stage, gen_root)
        stage = None
        if os.path.exists(old_bak):
            shutil.rmtree(old_bak)
        if not IS_WINDOWS and shutil.which("du"):
            sz_gb = round(int(subprocess.check_output(["du", "-sb", gen_root], text=True).split()[0]) / (1024 ** 3), 2)
        else:
            gbytes, _ = _dir_stats(gen_root)
            sz_gb = round(gbytes / (1024 ** 3), 2)
        total_pkgs = sum(t.get("packages", 0) for t in manifest["tiers"].values())
        log(f"Rebuilt .generic/ in {round(time.time() - t0, 1)}s ({total_pkgs} packages across {len(manifest['tiers'])} tiers, {sz_gb} GB).")
        return {"packages": total_pkgs, "size_gb": sz_gb, "tiers": manifest["tiers"]}
    finally:
        if stage and os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)


def convert_packs_to_wim(log_cb=None, progress_cb=None, compress="XPRESS", rebuild_gen=True):
    """Convert all unpacked model driver folders (<Model>/Win11) into <Model>/drivers.wim."""
    def log(m):
        if log_cb:
            log_cb(m)
    def prog(pct, step):
        if progress_cb:
            progress_cb(pct, step)

    if not shutil.which("wimlib-imagex"):
        raise RuntimeError("wimlib-imagex is required to convert driver packs to WIM")

    t0 = time.time()
    packs = sorted(
        n for n in os.listdir(DRIVERS_ROOT)
        if not n.startswith(".")
        and os.path.isdir(os.path.join(DRIVERS_ROOT, n))
        and not os.path.islink(os.path.join(DRIVERS_ROOT, n))
    )
    converted = 0
    skipped = 0
    before_bytes = 0
    after_bytes = 0

    for idx, pn in enumerate(packs, 1):
        pdir = os.path.join(DRIVERS_ROOT, pn)
        wim_p = os.path.join(pdir, "drivers.wim")
        if os.path.isfile(wim_p) and not os.path.isdir(os.path.join(pdir, "Win11")):
            skipped += 1
            after_bytes += os.path.getsize(wim_p)
            continue

        # Source directory is Win11/ if present, else the pack dir itself (excluding .wipebench.json)
        src_dir = os.path.join(pdir, "Win11") if os.path.isdir(os.path.join(pdir, "Win11")) else pdir
        raw_sz, infs = _dir_stats(src_dir)
        if infs == 0:
            log(f"  [{idx}/{len(packs)}] {pn}: skipped (0 INFs found)")
            skipped += 1
            continue

        before_bytes += raw_sz
        prog(int(85 * (idx - 1) / max(1, len(packs))), f"[{idx}/{len(packs)}] Packing {pn} ({round(raw_sz/1e9, 2)} GB)…")
        tmp_wim = os.path.join(pdir, "drivers.wim.tmp")
        if os.path.exists(tmp_wim):
            os.remove(tmp_wim)
        pt0 = time.time()
        subprocess.run(
            ["wimlib-imagex", "capture", src_dir, tmp_wim, pn, f"--compress={compress}"],
            check=True, stdout=subprocess.DEVNULL,
        )
        # Verify the newly built WIM is readable before removing raw files
        subprocess.run(["wimlib-imagex", "info", tmp_wim], check=True, stdout=subprocess.DEVNULL)
        os.chmod(tmp_wim, 0o644)
        os.replace(tmp_wim, wim_p)

        # Clean up unpacked files inside pdir (keep drivers.wim and .wipebench.json)
        for child in os.listdir(pdir):
            if child in ("drivers.wim", ".wipebench.json"):
                continue
            cp = os.path.join(pdir, child)
            if os.path.isdir(cp) and not os.path.islink(cp):
                shutil.rmtree(cp)
            else:
                os.remove(cp)

        # Update .wipebench.json metadata
        mp = os.path.join(pdir, ".wipebench.json")
        meta = {}
        if os.path.isfile(mp):
            try:
                meta = json.loads(open(mp, "r", encoding="utf-8-sig").read())
            except Exception:
                pass
        meta.setdefault("model", pn.replace("_", " "))
        meta.setdefault("folder", pn)
        meta["format"] = "wim"
        meta["inf_count"] = infs
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

        wim_sz = os.path.getsize(wim_p)
        after_bytes += wim_sz
        converted += 1
        log(f"  [{idx}/{len(packs)}] {pn}: {round(raw_sz/1e9, 2)} GB -> {round(wim_sz/1e9, 2)} GB ({infs} INFs, {round(time.time()-pt0, 1)}s)")

    if rebuild_gen:
        prog(88, "Rebuilding .generic/*.wim fallback tiers…")
        rebuild_generic(log_cb=log, pack_wim=True)

    prog(100, f"Converted {converted} packs to WIM in {round(time.time()-t0, 1)}s")
    log(
        f"=== WIM Conversion Complete: {converted} converted, {skipped} skipped | "
        f"{round(before_bytes/1e9, 1)} GB -> {round(after_bytes/1e9, 1)} GB in {round(time.time()-t0, 1)}s ==="
    )
    return {
        "converted": converted,
        "skipped": skipped,
        "before_gb": round(before_bytes / 1e9, 2),
        "after_gb": round(after_bytes / 1e9, 2),
        "elapsed_s": round(time.time() - t0, 1),
    }


if __name__ == "__main__":
    print(json.dumps(audit(), indent=2)[:1200])
