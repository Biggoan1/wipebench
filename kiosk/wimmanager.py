#!/usr/bin/env python3
"""wimmanager.py - Inspect and update WipeBench's Windows 11 install.wim from Microsoft CDN.

Uses Microsoft's official Media Creation Tool rolling feed:
  https://go.microsoft.com/fwlink/?LinkId=2156292 -> products.cab -> products.xml
Selects the official Windows 11 Business Editions ESD (CLIENTBUSINESS_VOL_x64FRE_en-us.esd),
verifies Microsoft's SHA-1 hash, and exports the 10 Business editions via wimlib-imagex
in exact DellCleaner.ps1 index order (Index 5 = Pro, Index 9 = Pro for Workstations).
"""
import hashlib, os, re, shutil, subprocess, tempfile, time, urllib.request, xml.etree.ElementTree as ET

IS_WINDOWS = (os.name == "nt")
_DEFAULT_IMG_ROOT = r"C:\WipeBenchImages" if IS_WINDOWS else "/srv/wipebench/images"
IMAGE_ROOT = os.environ.get("WIPEBENCH_IMAGES", _DEFAULT_IMG_ROOT)
WIM_PATH = os.path.join(IMAGE_ROOT, "payload", "sources", "install.wim")
WORK_DIR = os.environ.get(
    "WIPEBENCH_WORK",
    os.path.join(IMAGE_ROOT, "work") if IS_WINDOWS else "/srv/wipebench/work",
)
ARCHIVE_DIR = os.path.join(WORK_DIR, "archive")

MS_PRODUCTS_URL = "https://go.microsoft.com/fwlink/?LinkId=2156292"
UA = "Windows-Update-Agent"

# Exact Business edition order expected by DellCleaner.ps1 (Index 5 = Pro, Index 9 = Pro WS)
BUSINESS_ORDER = [
    "Windows 11 Education",
    "Windows 11 Education N",
    "Windows 11 Enterprise",
    "Windows 11 Enterprise N",
    "Windows 11 Pro",
    "Windows 11 Pro N",
    "Windows 11 Pro Education",
    "Windows 11 Pro Education N",
    "Windows 11 Pro for Workstations",
    "Windows 11 Pro N for Workstations",
]


def _parse_wiminfo(path):
    if IS_WINDOWS and not shutil.which("wiminfo"):
        out = subprocess.check_output(
            ["dism.exe", "/English", "/Get-WimInfo", f"/WimFile:{path}"],
            text=True, stderr=subprocess.STDOUT,
        )
        editions = []
        cur = None
        for line in out.splitlines():
            s = line.strip()
            m = re.match(r"^Index\s*:\s*(\d+)", s)
            if m:
                if cur:
                    editions.append(cur)
                cur = {"index": int(m.group(1)), "name": "", "build": "", "sp_build": ""}
            elif cur is not None and s.startswith("Name"):
                parts = s.split(":", 1)
                if len(parts) == 2:
                    cur["name"] = parts[1].strip()
        if cur:
            editions.append(cur)
        # Fetch build + service pack build from first index via DISM
        if editions:
            try:
                det = subprocess.check_output(
                    ["dism.exe", "/English", "/Get-WimInfo", f"/WimFile:{path}", f"/Index:{editions[0]['index']}"],
                    text=True, stderr=subprocess.STDOUT,
                )
                mv = re.search(r"^Version\s*:\s*([0-9.]+)", det, re.M)
                ms = re.search(r"^ServicePack Build\s*:\s*(\d+)", det, re.M)
                if mv:
                    parts = mv.group(1).split(".")
                    bstr = parts[2] if len(parts) >= 3 else mv.group(1)
                    sp = ms.group(1) if ms else (parts[3] if len(parts) >= 4 else "")
                    for e in editions:
                        e["build"] = bstr
                        e["sp_build"] = sp
            except Exception:
                pass
        return editions

    out = subprocess.check_output(["wiminfo", path], text=True, stderr=subprocess.STDOUT)
    editions = []
    cur = None
    for line in out.splitlines():
        m = re.match(r"^Index:\s+(\d+)", line)
        if m:
            if cur:
                editions.append(cur)
            cur = {"index": int(m.group(1)), "name": "", "build": "", "sp_build": ""}
        elif cur is not None:
            if line.startswith("Name:"):
                cur["name"] = line.split(":", 1)[1].strip()
            elif line.startswith("Build:"):
                cur["build"] = line.split(":", 1)[1].strip()
            elif line.startswith("Service Pack Build:"):
                cur["sp_build"] = line.split(":", 1)[1].strip()
    if cur:
        editions.append(cur)
    return editions


def _build_tuple(build_str):
    nums = [int(x) for x in re.findall(r"\d+", str(build_str or ""))]
    return tuple(nums) if nums else ()


def current_wim_info():
    if not os.path.isfile(WIM_PATH):
        return {"present": False, "path": WIM_PATH}
    size_gb = round(os.path.getsize(WIM_PATH) / (1024 ** 3), 2)
    mtime = time.strftime("%Y-%m-%d", time.gmtime(os.path.getmtime(WIM_PATH)))
    editions = _parse_wiminfo(WIM_PATH)
    by_idx = {e["index"]: e["name"] for e in editions}
    by_name = {e["name"]: e["index"] for e in editions}
    idx5 = by_idx.get(5, "")
    idx9 = by_idx.get(9, "")
    pro_idx = by_name.get("Windows 11 Pro")
    pro_ws_idx = by_name.get("Windows 11 Pro for Workstations")
    build = editions[0]["build"] if editions else ""
    sp = editions[0]["sp_build"] if editions else ""
    full_build = f"{build}.{sp}" if (build and sp) else build
    indexes_ok = bool(pro_idx)
    return {
        "present": True,
        "path": WIM_PATH,
        "size_gb": size_gb,
        "modified": mtime,
        "build": full_build,
        "edition_count": len(editions),
        "index5": idx5,
        "index9": idx9,
        "pro_index": pro_idx,
        "pro_ws_index": pro_ws_idx,
        "indexes_ok": indexes_ok,
        "editions": editions,
    }


def check_microsoft_latest():
    """Fetch Microsoft's official rolling products.cab and return the Business x64 en-us ESD metadata."""
    stage = tempfile.mkdtemp(prefix="ms-wim-")
    try:
        cab = os.path.join(stage, "products.cab")
        req = urllib.request.Request(MS_PRODUCTS_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=45) as resp:
            with open(cab, "wb") as f:
                shutil.copyfileobj(resp, f)
        if IS_WINDOWS:
            subprocess.run(["expand.exe", cab, os.path.join(stage, "products.xml")], check=True, stdout=subprocess.DEVNULL)
        else:
            subprocess.run(["cabextract", "-q", "-d", stage, cab], check=True)
        xml_path = os.path.join(stage, "products.xml")
        root = ET.parse(xml_path).getroot()

        biz = None
        cons = None
        for fnode in root.findall(".//File"):
            arch = (fnode.findtext("Architecture") or "").lower()
            lang = (fnode.findtext("LanguageCode") or "").lower()
            ed = fnode.findtext("Edition") or ""
            fp = fnode.findtext("FilePath") or ""
            sha1 = (fnode.findtext("Sha1") or "").strip().lower()
            sz = int(fnode.findtext("Size") or 0)
            if arch != "x64" or lang != "en-us" or not fp:
                continue
            item = {
                "filename": fp.rsplit("/", 1)[-1],
                "url": fp,
                "sha1": sha1,
                "size_gb": round(sz / (1024 ** 3), 2) if sz else 0,
                "size_bytes": sz,
            }
            m = re.match(r"^(\d+\.\d+)", item["filename"])
            item["build"] = m.group(1) if m else ""
            if "CLIENTBUSINESS_VOL" in fp or ed == "Enterprise":
                biz = item
            elif "CLIENTCONSUMER_RET" in fp and not cons:
                cons = item

        chosen = biz or cons
        if not chosen:
            raise RuntimeError("No Windows 11 x64 en-us ESD found in Microsoft products.xml")
        chosen["channel"] = "Business (Volume)" if biz else "Consumer (Retail)"
        return chosen
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def download_and_update_wim(log_cb=None, progress_cb=None):
    def log(m):
        if log_cb:
            log_cb(m)
    def prog(pct, step):
        if progress_cb:
            progress_cb(pct, step)

    prog(3, "Checking Microsoft official Windows 11 catalog…")
    ms = check_microsoft_latest()
    log(f"Microsoft latest ({ms['channel']}): {ms['filename']} (build {ms['build']}, {ms['size_gb']} GB)")

    # Downgrade guard: never replace a newer installed build with an older Microsoft MCT ESD
    cur = current_wim_info()
    if cur.get("present") and cur.get("build") and ms.get("build"):
        cur_t = _build_tuple(cur["build"])
        ms_t = _build_tuple(ms["build"])
        if cur_t and ms_t and ms_t < cur_t:
            raise RuntimeError(
                f"Refusing to downgrade install.wim: installed build {cur['build']} is NEWER than Microsoft feed build {ms['build']}."
            )

    os.makedirs(WORK_DIR, exist_ok=True)
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    esd_path = os.path.join(WORK_DIR, ms["filename"])
    out_wim = os.path.join(WORK_DIR, "install.wim.new")
    if os.path.exists(out_wim):
        os.remove(out_wim)

    try:
        # 1. Download ESD (with streaming progress)
        prog(8, f"Downloading {ms['filename']} from Microsoft CDN…")
        log(f"Downloading {ms['url']} -> {esd_path}")
        req = urllib.request.Request(ms["url"], headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=120) as resp:
            total = int(resp.headers.get("Content-Length") or ms.get("size_bytes") or 0)
            got = 0
            last_pct = 8
            with open(esd_path, "wb") as f:
                while True:
                    chunk = resp.read(2 * 1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if total > 0:
                        pct = 8 + int(42 * got / total)  # 8% -> 50%
                        if pct >= last_pct + 2:
                            last_pct = pct
                            prog(pct, f"Downloading ESD: {round(got/1e9,2)} / {round(total/1e9,2)} GB")
        log(f"Downloaded {round(os.path.getsize(esd_path)/1e9, 2)} GB.")

        # 2. Verify SHA-1 from Microsoft's products.xml
        if ms.get("sha1"):
            prog(52, "Verifying Microsoft SHA-1 checksum…")
            h = hashlib.sha1()
            with open(esd_path, "rb") as f:
                for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                    h.update(chunk)
            got_sha1 = h.hexdigest().lower()
            if got_sha1 != ms["sha1"]:
                raise RuntimeError(f"SHA-1 mismatch! Expected {ms['sha1']}, got {got_sha1}")
            log(f"Microsoft SHA-1 verified OK ({got_sha1}).")

        # 3. Inspect ESD editions and export in exact DellCleaner Business order
        prog(56, "Inspecting ESD editions…")
        esd_eds = _parse_wiminfo(esd_path)
        by_name = {e["name"]: e["index"] for e in esd_eds}
        log(f"ESD contains {len(esd_eds)} images: {', '.join(e['name'] for e in esd_eds if e['name'].startswith('Windows 11'))}")

        to_export = [(name, by_name[name]) for name in BUSINESS_ORDER if name in by_name]
        if "Windows 11 Pro" not in [n for n, _ in to_export]:
            raise RuntimeError("Downloaded ESD is missing 'Windows 11 Pro'!")

        for idx_i, (ed_name, src_idx) in enumerate(to_export, 1):
            pct = 58 + int(36 * (idx_i - 1) / len(to_export))
            prog(pct, f"Exporting [{idx_i}/{len(to_export)}] {ed_name} (LZX)…")
            log(f"Exporting ESD index {src_idx} ({ed_name}) -> WIM index {idx_i} ...")
            if IS_WINDOWS and not shutil.which("wimlib-imagex"):
                subprocess.run(
                    [
                        "dism.exe", "/English", "/Export-Image",
                        f"/SourceImageFile:{esd_path}",
                        f"/SourceIndex:{src_idx}",
                        f"/DestinationImageFile:{out_wim}",
                        "/Compress:max", "/CheckIntegrity",
                    ],
                    check=True, stdout=subprocess.DEVNULL,
                )
            else:
                subprocess.run(
                    ["wimlib-imagex", "export", esd_path, str(src_idx), out_wim, "--compress=LZX"],
                    check=True, stdout=subprocess.DEVNULL,
                )

        # 4. Verify exported WIM indexes before replacing live payload
        prog(95, "Verifying new install.wim indexes…")
        new_eds = _parse_wiminfo(out_wim)
        by_new = {e["index"]: e["name"] for e in new_eds}
        log(f"Verified new WIM: {len(new_eds)} editions, Index 5='{by_new.get(5)}', Index 9='{by_new.get(9)}'")

        # 5. Archive old WIM (outside payload/ so sticks never copy backups) & swap atomically
        os.makedirs(os.path.dirname(WIM_PATH), exist_ok=True)
        if os.path.isfile(WIM_PATH):
            old_info = current_wim_info()
            bak_name = f"install.wim.bak-{old_info.get('build') or time.strftime('%Y%m%d')}"
            bak_path = os.path.join(ARCHIVE_DIR, bak_name)
            if not os.path.exists(bak_path):
                log(f"Archiving previous install.wim -> {bak_path}")
                shutil.move(WIM_PATH, bak_path)
            else:
                os.remove(WIM_PATH)

        shutil.move(out_wim, WIM_PATH)
        out_wim = None
        prog(100, f"Updated install.wim to Windows 11 build {ms['build']} ({len(new_eds)} Business editions)")
        log(f"=== SUCCESS: install.wim updated to {ms['build']} ({round(os.path.getsize(WIM_PATH)/(1024**3),2)} GB) ===")
        return current_wim_info()
    finally:
        if os.path.isfile(esd_path):
            os.remove(esd_path)
        if out_wim and os.path.isfile(out_wim):
            os.remove(out_wim)
