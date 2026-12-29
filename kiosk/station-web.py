#!/usr/bin/env python3
"""station-web.py - Unified WipeBench Kiosk touchscreen + LAN web UI (:8080).

Zero-Linux-screen appliance UI with 5 touch tabs:
  1. Dock Wipe   - External NVMe/SATA Purge + automatic nwipe NIST 800-88 Clear fallback + USB export
  2. Build Stick - Native Linux GPT WipeBench USB builder, Upgrade Existing Stick, Sync Drivers, Win11 WIM
  3. Drivers     - Audit, live Dell/Surface update check, search/download, .generic rebuild
  4. Network     - Wi-Fi scan/connect/saved SSIDs + Ethernet DHCP/Static + on-screen touch keyboard
  5. Logs & Kiosk- Export logs & wipe certificates to USB, Git self-update, Reboot / Shut Down
"""
import argparse, collections, json, os, re, shutil, socket, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/usr/local/sbin")
import brand as br
import custompayload as cp
import dockwipe as dw
import drivermanager as dm
import jmnvme as jm
import netmanager as nm
import pcwipe as pw
import stickbuilder as sb
import usbexport as ue
import version as ver
import wimmanager as wm

IS_WINDOWS = (os.name == "nt")

DOCK_LOCK = threading.Lock()
DOCK_STATE = {"phase": "idle", "pct": 0, "step": "", "last": None, "error": ""}
DOCK_DRIVE = {"key": None, "info": None}

JOB_LOCK = threading.Lock()
JOB_STATE = {
    "running": False,
    "kind": "",
    "title": "",
    "pct": 0,
    "step": "",
    "status": "idle",
    "error": "",
    "result": None,
    "started_at": 0,
    "logs": collections.deque(maxlen=400),
}

AUDIT_CACHE = {"ts": 0, "data": None}


def _job_log(msg):
    ts = time.strftime("%H:%M:%S")
    JOB_STATE["logs"].append(f"[{ts}] {msg}")


def _job_prog(pct, step):
    JOB_STATE["pct"] = pct
    JOB_STATE["step"] = step


def _start_job(kind, title, fn):
    with JOB_LOCK:
        if JOB_STATE["running"]:
            raise RuntimeError(f"Another job is already running: {JOB_STATE['title']}")
        JOB_STATE.update(
            running=True, kind=kind, title=title, pct=2, step="Starting...",
            status="running", error="", result=None, started_at=time.time(),
        )
        JOB_STATE["logs"].clear()
        _job_log(f"Started: {title}")

    def worker():
        try:
            res = fn()
            with JOB_LOCK:
                JOB_STATE.update(running=False, pct=100, status="done", result=res)
                if not JOB_STATE["step"]:
                    JOB_STATE["step"] = "Complete"
                _job_log("Job finished successfully.")
                AUDIT_CACHE["ts"] = 0
        except Exception as e:
            with JOB_LOCK:
                JOB_STATE.update(running=False, status="error", error=str(e), step="Failed")
                _job_log(f"ERROR: {e}")

    threading.Thread(target=worker, daemon=True).start()


def read_dock_drive():
    dev, bridge = dw.find_dock()
    if not dev:
        DOCK_DRIVE.update(key=None, info=None)
        return None
    ident, used, poh, size = dw.describe(dev, bridge)
    if DOCK_DRIVE["key"] != ident["serial"]:
        s = jm.sample(dev, 64)
        can_nvme = bool(ident.get("nvme_passthrough") and (ident["sanicap"] & 3 or ident["oacs"] & 2))
        can_sata_purge = bool(ident.get("sata_sanitize_block") or ident.get("sata_sanitize_crypto"))
        can_kd = dw.has_killdisk()
        if can_nvme:
            erase_plan = "NVMe Firmware Purge (auto-fallback to NIST Overwrite)"
        elif can_sata_purge:
            methods = []
            if ident.get("sata_sanitize_block"):
                methods.append("ATA Sanitize Block")
            if ident.get("sata_sanitize_crypto"):
                methods.append("ATA Sanitize Crypto")
            erase_plan = f"SATA Firmware Purge ({' -> '.join(methods)}; auto-fallback to NIST Overwrite)"
        elif can_kd:
            erase_plan = "NIST 800-88 Clear Overwrite (zero + full read-back verify)"
        else:
            erase_plan = "No erase method available"
        DOCK_DRIVE.update(key=ident["serial"], info={
            "dev": dev, "bridge": bridge, "model": ident["model"], "serial": ident["serial"],
            "firmware": ident["firmware"], "size_gb": round(size / 1e9, 1),
            "percent_used": used, "power_on_hours": poh,
            "nonzero": s["nonzero"], "samples": s["samples_1mb"],
            "nvme_passthrough": bool(ident.get("nvme_passthrough")),
            "can_nvme": can_nvme,
            "can_sata_purge": can_sata_purge,
            "can_purge": can_nvme or can_sata_purge,
            "can_killdisk": can_kd,
            "can_erase": can_nvme or can_sata_purge or can_kd,
            "erase_plan": erase_plan,
            "usb_speed_mbps": dw.usb_speed_mbps(dev),
        })
    info = dict(DOCK_DRIVE["info"])
    info["usb_speed_mbps"] = dw.usb_speed_mbps(dev)
    DOCK_DRIVE["info"]["usb_speed_mbps"] = info["usb_speed_mbps"]
    hist = dw.drive_history_summary(info["serial"])
    info["wiped_before"] = hist["wiped_ok"]
    info["fail_streak"] = hist["fail_streak"]
    info["total_failures"] = hist["total_failures"]
    info["destroy_threshold"] = hist["destroy_threshold"]
    info["destroy_recommended"] = hist["destroy_recommended"]
    info["destroy_logged"] = hist["destroy_logged"]
    info["last_wipe"] = hist["last_wipe"]
    info["last_result"] = hist["last_result"]
    return info


def dock_status(force=False):
    if force and DOCK_STATE["phase"] != "wiping":
        DOCK_DRIVE.update(key=None, info=None)
        if DOCK_STATE["phase"] in ("done", "error"):
            DOCK_STATE.update(phase="idle", pct=0, step="", error="")
    out = dict(DOCK_STATE)
    out["log_count"] = len(dw.read_log())
    out["killdisk_ready"] = dw.has_killdisk()
    out["wipe_policy"] = dw.load_wipe_policy()
    if DOCK_STATE["phase"] == "wiping":
        out["drive"] = DOCK_DRIVE["info"]
        return out
    if not DOCK_LOCK.acquire(timeout=3):
        out["drive"] = DOCK_DRIVE["info"]
        return out
    try:
        out["drive"] = read_dock_drive()
    except Exception as e:
        DOCK_DRIVE.update(key=None, info=None)
        out["drive"] = None
        out["busy"] = str(e)[:120]
    finally:
        DOCK_LOCK.release()
    if DOCK_STATE["phase"] in ("done", "error") and DOCK_STATE["last"] and (
            not out["drive"] or out["drive"]["serial"] != STATE_SERIAL()):
        DOCK_STATE.update(phase="idle", pct=0, step="", error="")
        out.update(phase="idle")
    return out


def STATE_SERIAL():
    return (DOCK_STATE.get("last") or {}).get("drive_serial")


def start_dock_wipe(expect_serial, note="", force_killdisk=False):
    if not DOCK_LOCK.acquire(blocking=False):
        raise RuntimeError("Dock is busy")
    if DOCK_STATE["phase"] == "wiping":
        DOCK_LOCK.release()
        raise RuntimeError("Wipe already in progress")
    DOCK_STATE.update(
        phase="wiping", pct=5,
        step="Starting NIST 800-88 Overwrite…" if force_killdisk else "Preparing NIST 800-88 wipe…",
        error="", last=None,
    )

    def worker():
        try:
            def on_prog(name, st, pct):
                DOCK_STATE.update(step=f"{name}: {st}", pct=int(pct) if pct is not None else 50)
            row = dw.cmd_wipe(
                yes=True, note=note, expect_serial=expect_serial,
                progress=on_prog, force_killdisk=force_killdisk,
            )
            DOCK_DRIVE.update(key=None, info=None)
            ok = row["result"].startswith("success")
            cancelled = row["result"].startswith("CANCELLED")
            DOCK_STATE.update(
                phase="done" if ok else ("idle" if cancelled else "error"),
                pct=100 if ok else 0,
                step="" if cancelled else f"{row['technique']} — {row['result']} ({row['standard']})",
                error="" if (ok or cancelled) else row["result"],
                last=row,
            )
        except Exception as e:
            DOCK_STATE.update(phase="error", pct=0, step="Error", error=str(e))
        finally:
            DOCK_LOCK.release()

    threading.Thread(target=worker, daemon=True).start()


def _ver_tuple(v_str, b_str=""):
    """Parse semantic version + build into comparable integer tuples."""
    v = tuple(int(x) for x in re.findall(r"\d+", v_str or "")) or (0,)
    b = tuple(int(x) for x in re.findall(r"\d+", b_str or "")) or (0,)
    return (v, b)


def _read_version_py(path):
    """Safely parse VERSION, BUILD, VERSION_STR from a version.py file without executing it."""
    if not os.path.isfile(path):
        return "", "", ""
    txt = open(path, "r", encoding="utf-8").read()
    mv = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', txt, re.M)
    mb = re.search(r'^BUILD\s*=\s*["\']([^"\']+)["\']', txt, re.M)
    v = mv.group(1) if mv else ""
    b = mb.group(1) if mb else ""
    s = f"v{v} (build {b})" if (v and b) else (f"v{v}" if v else "")
    return v, b, s


def git_self_update(force=False):
    """Check Git for a newer kiosk/ version, block downgrades/no-ops, syntax-check, install, and patch stick images."""
    b = br.load_brand()
    url = b.get("git_repo_url") or "https://github.com/Biggoan1/wipebench.git"
    branch = b.get("git_branch") or "main"
    app_dir = os.path.dirname(os.path.abspath(__file__))
    tmp = tempfile.mkdtemp(prefix="wb-git-upd-")
    try:
        r = subprocess.run(
            ["git", "clone", "--depth", "1", "-b", branch, url, tmp],
            capture_output=True, text=True, timeout=120,
        )
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout or "git clone failed").strip()[:200])
        kiosk_src = os.path.join(tmp, "kiosk")
        if not os.path.isfile(os.path.join(kiosk_src, "station-web.py")):
            raise RuntimeError(f"Branch '{branch}' does not contain kiosk/station-web.py yet.")
        commit = subprocess.check_output(["git", "-C", tmp, "rev-parse", "--short", "HEAD"], text=True).strip()

        # Compare remote version/build against installed Kiosk BEFORE touching any files
        rem_v, rem_b, rem_str = _read_version_py(os.path.join(kiosk_src, "version.py"))
        cur_t = _ver_tuple(ver.VERSION, ver.BUILD)
        rem_t = _ver_tuple(rem_v, rem_b)
        if (not force) and rem_v:
            if rem_t == cur_t:
                return {
                    "ok": True,
                    "status": "up_to_date",
                    "restarting": False,
                    "repo": url,
                    "branch": branch,
                    "commit": commit,
                    "current_version": ver.VERSION_STR,
                    "new_version": rem_str or ver.VERSION_STR,
                    "message": f"Already up to date — Kiosk is on {ver.VERSION_STR} ({commit}).",
                }
            if rem_t < cur_t:
                return {
                    "ok": True,
                    "status": "downgrade_blocked",
                    "restarting": False,
                    "repo": url,
                    "branch": branch,
                    "commit": commit,
                    "current_version": ver.VERSION_STR,
                    "new_version": rem_str,
                    "message": f"Refusing downgrade — Git has {rem_str} ({commit}), Kiosk is already newer at {ver.VERSION_STR}.",
                }

        py_files = [os.path.join(kiosk_src, f) for f in os.listdir(kiosk_src) if f.endswith(".py")]
        sh_files = [os.path.join(kiosk_src, f) for f in os.listdir(kiosk_src) if f.endswith(".sh") or f == "wipebench-kiosk"]
        if py_files:
            c = subprocess.run([sys.executable, "-m", "py_compile"] + py_files, capture_output=True, text=True)
            if c.returncode != 0:
                raise RuntimeError(f"Python syntax check failed: {(c.stderr or c.stdout).strip()[:160]}")
        if not IS_WINDOWS and shutil.which("bash"):
            for sf in sh_files:
                c = subprocess.run(["bash", "-n", sf], capture_output=True, text=True)
                if c.returncode != 0:
                    raise RuntimeError(f"Shell syntax check failed ({os.path.basename(sf)}): {(c.stderr or c.stdout).strip()[:160]}")

        # Copy verified files into app_dir (never touching /etc/wipebench-kiosk/ branding)
        updated = 0
        for f in os.listdir(kiosk_src):
            sp = os.path.join(kiosk_src, f)
            if os.path.isfile(sp) and (f.endswith((".py", ".sh", ".cfg")) or f == "wipebench-kiosk"):
                dp = os.path.join(app_dir, f)
                shutil.copy2(sp, dp)
                if f.endswith(".sh") or f == "wipebench-kiosk":
                    os.chmod(dp, 0o755)
                updated += 1
        cfg_src = os.path.join(tmp, "config")
        if os.path.isdir(cfg_src):
            cfg_dst = os.path.join(app_dir, "config")
            os.makedirs(cfg_dst, exist_ok=True)
            for cf in os.listdir(cfg_src):
                sp = os.path.join(cfg_src, cf)
                if os.path.isfile(sp) and cf.endswith(".json"):
                    shutil.copy2(sp, os.path.join(cfg_dst, cf))
                    updated += 1
        wk = os.path.join(app_dir, "wipebench-kiosk")
        if os.path.isfile(wk) and os.path.isdir("/usr/local/bin"):
            shutil.copy2(wk, "/usr/local/bin/wipebench-kiosk")
            os.chmod("/usr/local/bin/wipebench-kiosk", 0o755)

        # Auto-patch local linux-part.img / .outside on Linux Kiosk so Upgrade Stick gets the new version immediately
        images_patched = False
        patch_sh = os.path.join(app_dir, "patch-live-kiosk.sh")
        has_imgs = any(
            os.path.isfile(os.path.join(sb.IMAGE_ROOT, fn))
            for fn in ("linux-part.img", "linux-part.img.outside")
        )
        if (not IS_WINDOWS) and has_imgs and os.path.isfile(patch_sh):
            pr = subprocess.run([patch_sh, "--skip-apt"], capture_output=True, text=True, timeout=240)
            images_patched = (pr.returncode == 0)

        new_ver = rem_str or ver.VERSION_STR
        return {
            "ok": True,
            "status": "updated",
            "restarting": True,
            "repo": url,
            "branch": branch,
            "commit": commit,
            "updated_files": updated,
            "previous_version": ver.VERSION_STR,
            "new_version": new_ver,
            "images_patched": images_patched,
            "message": f"Updated {ver.VERSION_STR} → {new_ver} ({commit})",
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_WIN_KBD_CACHE = None
_QWERTY_KEY_BITS = (
    16, 17, 18, 19, 20, 21, 22, 23, 24, 25,  # Q..P
    28,                                       # Enter
    30, 31, 32, 33, 34, 35, 36, 37, 38,      # A..L
    44, 45, 46, 47, 48, 49, 50,              # Z..M
    57,                                       # Space
)


def _has_physical_keyboard():
    """Detect whether a real physical QWERTY keyboard is connected (Linux /proc/bus/input/devices or Windows Win32_Keyboard)."""
    global _WIN_KBD_CACHE
    if IS_WINDOWS:
        if _WIN_KBD_CACHE is None:
            try:
                out = subprocess.check_output(
                    ["powershell.exe", "-NoProfile", "-Command", "@(Get-CimInstance Win32_Keyboard -ErrorAction SilentlyContinue).Count"],
                    text=True, stderr=subprocess.DEVNULL, timeout=5,
                ).strip()
                _WIN_KBD_CACHE = int(out or "1") > 0
            except Exception:
                _WIN_KBD_CACHE = True
        return _WIN_KBD_CACHE
    try:
        raw = open("/proc/bus/input/devices", "r", encoding="utf-8", errors="ignore").read()
    except OSError:
        return True
    for block in raw.split("\n\n"):
        if "kbd" not in block:
            continue
        name = ""
        key_hex = ""
        for ln in block.splitlines():
            if ln.startswith("N: Name="):
                name = ln.split("=", 1)[1].strip().strip('"').lower()
            elif ln.startswith("B: KEY="):
                key_hex = ln.split("=", 1)[1].strip()
        if not key_hex:
            continue
        if any(skip in name for skip in ("button", "hotkey", "privacy", "consumer control", "system control", "virtual", "uinput")):
            continue
        words = key_hex.split()
        if not words:
            continue
        try:
            low64 = int(words[-1], 16)
        except ValueError:
            continue
        if all((low64 >> b) & 1 for b in _QWERTY_KEY_BITS):
            return True
    return False


def sys_info():
    du_target = sb.IMAGE_ROOT if os.path.exists(sb.IMAGE_ROOT) else ("C:\\" if IS_WINDOWS else "/")
    du = shutil.disk_usage(du_target)
    net = nm.get_status()
    vendor, model, serial = dw.host_info()
    cert_count = 0
    if os.path.isdir(dw.CERT_DIR):
        cert_count = sum(1 for f in os.listdir(dw.CERT_DIR) if os.path.isfile(os.path.join(dw.CERT_DIR, f)))
    return {
        "hostname": socket.gethostname(),
        "is_windows": IS_WINDOWS,
        "has_keyboard": _has_physical_keyboard(),
        "wsl_available": sb.wsl_available() if IS_WINDOWS else False,
        "image_root": sb.IMAGE_ROOT,
        "version": ver.VERSION,
        "build": ver.BUILD,
        "version_str": ver.VERSION_STR,
        "license": ver.LICENSE_NAME,
        "copyright": ver.COPYRIGHT,
        "brand": br.load_brand(),
        "host_vendor": vendor,
        "host_model": model,
        "host_serial": serial,
        "disk_total_gb": round(du.total / (1024 ** 3), 1),
        "disk_used_gb": round(du.used / (1024 ** 3), 1),
        "disk_free_gb": round(du.free / (1024 ** 3), 1),
        "killdisk_ready": dw.has_killdisk(),
        "wipe_policy": dw.load_wipe_policy(),
        "cert_count": cert_count,
        "net": net,
        "variants": sb.list_variants(),
    }


HTML = r"""<!doctype html>
<html lang="en" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>__PAGE_TITLE__</title>
<script>(function(){try{var t=localStorage.getItem('wb_theme');document.documentElement.setAttribute('data-theme',t==='dark'?'dark':'light');}catch(e){}})();</script>
<style>
:root {
  /* High-contrast enterprise dark-UI palette (blue + green accents) */
  --bg: #181c20;
  --panel: #20252b;
  --panel2: #282f37;
  --border: #37414c;
  --text: #eef2f6;
  --muted: #9aa7b4;
  --teal: #2f9fe6;
  --teal-dim: #0072bc;
  --amber: #8dc63f;
  --amber-dim: #188431;
  --red: #d9383a;
  --green: #8dc63f;
  --hdr-bg: linear-gradient(180deg, #1b2229, #20252b);
  --nav-bg: #1a1f25;
  --th-bg: #1a2026;
  --input-bg: #14181c;
  --prog-bg: #061014;
  --sel-bg: #14323b;
  --osk-bg: #061115;
  --osk-wide-bg: #102a33;
  --ok-bg: #132b16; --ok-bd: #2f7d24; --ok-fg: #b7eb75;
  --warn-bg: #362508; --warn-bd: #92600e; --warn-fg: #fde68a;
  --err-bg: #3b1010; --err-bd: #991b1b; --err-fg: #fca5a5;
  --info-bg: #0d273b; --info-bd: #0072bc; --info-fg: #7cc7f7;
}
:root[data-theme="light"] {
  --bg: #eef3f7;
  --panel: #ffffff;
  --panel2: #f1f5f9;
  --border: #cbd5e1;
  --text: #0f172a;
  --muted: #475569;
  --teal: #0072bc;
  --teal-dim: #005a96;
  --amber: #188431;
  --amber-dim: #146c28;
  --red: #dc2626;
  --green: #188431;
  --hdr-bg: linear-gradient(180deg, #0072bc, #005d9b);
  --nav-bg: #e2eaf2;
  --th-bg: #e8eff6;
  --input-bg: #ffffff;
  --prog-bg: #dbe4ee;
  --sel-bg: #dbeeff;
  --osk-bg: #e2e8f0;
  --osk-wide-bg: #dbeeff;
  --ok-bg: #ecfdf3; --ok-bd: #16a34a; --ok-fg: #14532d;
  --warn-bg: #fffbeb; --warn-bd: #d97706; --warn-fg: #78350f;
  --err-bg: #fef2f2; --err-bd: #dc2626; --err-fg: #7f1d1d;
  --info-bg: #e8f4fd; --info-bd: #0072bc; --info-fg: #004e82;
}
__BRAND_ACCENT_CSS__
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; user-select: none; }
input, pre { user-select: text; }
body {
  margin: 0; padding: 0; background: var(--bg); color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  font-size: 16px; line-height: 1.4;
}
::-webkit-scrollbar { width: 8px; height: 8px; }
::-webkit-scrollbar-track { background: var(--bg); }
::-webkit-scrollbar-thumb { background: var(--border); border-radius: 4px; }
header {
  display: flex; flex-direction: column; gap: 8px;
  padding: 10px 18px; background: var(--hdr-bg);
  border-bottom: 2px solid #8dc63f;
}
.hdr-top { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.hdr-actions { display: flex; gap: 8px; align-items: center; }
.hdr-actions .pill { cursor: pointer; color: var(--text); }
.brand { display: flex; align-items: center; gap: 14px; font-weight: 800; font-size: 18px; letter-spacing: .4px; }
.brand img.brand-logo { height: 34px; width: auto; display: block; }
.brand .sep { width: 2px; height: 26px; background: rgba(255,255,255,.3); }
.brand .title { color: #ffffff; font-weight: 800; letter-spacing: .6px; }
:root[data-theme="light"] header .badge { background: rgba(255,255,255,.18); border-color: rgba(255,255,255,.45); color: #ffffff; }
.pills { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.pill {
  padding: 5px 11px; border-radius: 999px; font-size: 13px; font-weight: 600;
  background: var(--panel2); border: 1px solid var(--border); color: var(--muted);
}
.pill.ok { color: var(--teal); border-color: var(--teal-dim); }
.pill.warn { color: var(--amber); border-color: var(--amber-dim); }
.pill.err { color: var(--err-fg); border-color: var(--err-bd); background: var(--err-bg); }
:root[data-theme="light"] header .pill { background: rgba(255,255,255,.16); border-color: rgba(255,255,255,.35); color: #ffffff; }
:root[data-theme="light"] header .pill.ok { background: rgba(255,255,255,.22); border-color: #8dc63f; color: #ffffff; }
:root[data-theme="light"] header .pill.warn { background: #fef3c7; border-color: #f59e0b; color: #78350f; }
:root[data-theme="light"] header .pill.err { background: #fee2e2; border-color: #ef4444; color: #991b1b; }
nav {
  display: flex; gap: 8px;
  padding: 10px 18px; background: var(--nav-bg); border-bottom: 1px solid var(--border);
}
nav button {
  flex: 1;
  padding: 13px 8px; border-radius: 10px; border: 1px solid var(--border);
  background: var(--panel); color: var(--muted); font-size: 15px; font-weight: 700;
  cursor: pointer; transition: .15s;
}
nav button.active {
  background: linear-gradient(135deg, #005a96, #0072bc);
  color: #ffffff; border-color: #8dc63f; box-shadow: 0 0 12px rgba(0,114,188,.35);
}
main { padding: 12px 16px 24px; width: 100%; margin: 0 auto; }
.tab { display: none; }
.tab.active { display: block; }
.card {
  background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
  padding: 15px; margin-bottom: 14px;
}
.card h2 { margin: 0 0 10px; font-size: 18px; color: var(--teal); display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 14px; }
.kv { display: grid; grid-template-columns: 145px 1fr; gap: 6px 12px; font-size: 15px; }
.kv .k { color: var(--muted); }
.kv .v { font-weight: 600; word-break: break-all; }
.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  padding: 12px 18px; border-radius: 10px; border: 1px solid var(--border);
  background: var(--panel2); color: var(--text); font-size: 15px; font-weight: 700;
  cursor: pointer; min-height: 46px; text-decoration: none;
}
.btn:disabled { opacity: .45; cursor: not-allowed; }
.btn.primary { background: var(--teal-dim); border-color: var(--teal); color: #fff; }
.btn.amber { background: var(--amber-dim); border-color: var(--amber); color: #fff; }
.btn.danger { background: #b91c1c; border-color: var(--red); color: #fff; }
.btn.sm { padding: 7px 13px; font-size: 14px; min-height: 36px; }
.btn.big { width: 100%; padding: 17px; font-size: 19px; }
.row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
.prog { width: 100%; height: 22px; background: var(--prog-bg); border-radius: 999px; overflow: hidden; border: 1px solid var(--border); margin: 10px 0; }
.prog > div { height: 100%; background: linear-gradient(90deg, var(--teal), var(--amber)); transition: width .3s; }
.badge {
  display: inline-block; padding: 3px 8px; border-radius: 6px; font-size: 12px; font-weight: 700;
  background: var(--panel2); color: var(--muted); border: 1px solid var(--border);
}
.badge.green { color: var(--ok-fg); border-color: var(--ok-bd); background: var(--ok-bg); }
.badge.amber { color: var(--warn-fg); border-color: var(--warn-bd); background: var(--warn-bg); }
.badge.red { color: var(--err-fg); border-color: var(--err-bd); background: var(--err-bg); }
.badge.teal { color: var(--info-fg); border-color: var(--info-bd); background: var(--info-bg); }
.alert { border-radius: 10px; border: 1px solid var(--border); margin-bottom: 10px; padding: 10px 14px; }
.alert.ok { background: var(--ok-bg); border-color: var(--ok-bd); color: var(--ok-fg); }
.alert.warn { background: var(--warn-bg); border-color: var(--warn-bd); color: var(--warn-fg); }
.alert.err { background: var(--err-bg); border-color: var(--err-bd); color: var(--err-fg); }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); }
th { color: var(--muted); font-weight: 700; background: var(--th-bg); position: sticky; top: 0; }
.scroll { max-height: 310px; overflow: auto; border: 1px solid var(--border); border-radius: 8px; }
pre.log {
  background: #111519; color: #b7eb75; padding: 12px; border-radius: 8px;
  border: 1px solid var(--border); height: 240px; min-height: 240px; max-height: 240px; overflow: auto;
  font-size: 13px; margin: 8px 0 0; white-space: pre-wrap; word-break: break-word;
}
input[type=text], input[type=password], select {
  background: var(--input-bg); color: var(--text); border: 1px solid var(--border);
  border-radius: 8px; padding: 11px 13px; font-size: 15px; min-height: 46px;
}
.secret-masked { -webkit-text-security: disc; }
label.chk { display: inline-flex; align-items: center; gap: 8px; font-size: 15px; cursor: pointer; padding: 6px 10px; background: var(--panel2); border-radius: 8px; border: 1px solid var(--border); }
input[type=checkbox] { width: 20px; height: 20px; accent-color: var(--amber); }
.disk-item, .wifi-item {
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 12px; border-radius: 10px; border: 2px solid var(--border); background: var(--panel2);
  margin-bottom: 8px; cursor: pointer;
}
.disk-item.selected, .wifi-item.selected { border-color: var(--amber); background: var(--sel-bg); }
.disk-item.locked { opacity: .6; cursor: not-allowed; }
.empty { text-align: center; padding: 30px 16px; color: var(--muted); font-size: 17px; }
/* Built-in On-Screen Touch Keyboard */
#osk {
  display: none; position: fixed; left: 0; right: 0; bottom: 0; z-index: 9999;
  background: var(--osk-bg); border-top: 2px solid var(--amber); padding: 10px 12px 14px;
  box-shadow: 0 -8px 28px rgba(0,0,0,.45);
}
#osk.show { display: block; }
.osk-row { display: flex; gap: 6px; justify-content: center; margin-bottom: 6px; }
.osk-key {
  flex: 1; max-width: 78px; min-height: 48px; border-radius: 8px;
  background: var(--panel); border: 1px solid var(--border); color: var(--text);
  font-size: 17px; font-weight: 700; cursor: pointer;
}
.osk-key:active { background: var(--amber-dim); color: #fff; }
.osk-key.wide { flex: 2; max-width: 150px; background: var(--osk-wide-bg); color: var(--teal); }
.osk-key.space { flex: 5; max-width: 360px; }
</style>
</head>
<body oncontextmenu="return false">
<header>
  <div class="hdr-top">
    <div class="brand">
      __BRAND_LOGO_HTML__
      <span class="title">__APP_TITLE__</span>
      <span class="badge teal" id="p-model">KIOSK</span>
      <span class="badge" id="p-ver" style="font-weight:600">__VERSION_STR__</span>
    </div>
    <div class="hdr-actions">
      <button type="button" class="pill" id="btn-osk-toggle" onclick="toggleOsk()">&#9000; Keyboard</button>
      <button type="button" class="pill" id="btn-theme-toggle" onclick="toggleTheme()">&#9790; Dark</button>
    </div>
  </div>
  <div class="pills">
    <span class="pill" id="p-dock">Dock: checking…</span>
    <span class="pill" id="p-kd">Wipe: …</span>
    <span class="pill" id="p-disk">Disk: …</span>
    <span class="pill" id="p-ip">Net: …</span>
  </div>
</header>

<nav>
  <button id="nav-pc" style="display:none" onclick="showTab('pc',this)">This PC (2.0)</button>
  <button id="nav-dock" class="active" onclick="showTab('dock',this)">1. Dock Wipe</button>
  <button id="nav-build" onclick="showTab('build',this)">2. Build Stick</button>
  <button id="nav-drivers" onclick="showTab('drivers',this)">3. Drivers</button>
  <button id="nav-network" onclick="showTab('network',this)">4. Network / Wi-Fi</button>
  <button id="nav-history" onclick="showTab('history',this)">5. Logs &amp; Kiosk</button>
</nav>

<main>
  <!-- TAB 0: THIS PC (WIPEBENCH 2.0 — ONLY VISIBLE WHEN BOOTED FROM WIPEBENCH USB) -->
  <section id="tab-pc" class="tab">
    <div class="card">
      <h2>
        <span>WipeBench 2.0 — This PC (Single-Boot Pure Linux, Zero WinPE)</span>
        <button class="btn sm" onclick="loadPcInfo()">Refresh Hardware</button>
      </h2>
      <div id="pc-countdown"></div>
      <div id="pc-body" class="empty">Inspecting hardware &amp; internal drives…</div>
    </div>
    <div class="card">
      <h2><span>WipeBench 2.0 Progress</span><span class="badge" id="j-status-p">idle</span></h2>
      <div id="j-title-p" style="font-weight:700">Ready.</div>
      <div class="prog"><div id="j-bar-p" style="width:0%"></div></div>
      <div id="j-step-p" style="color:var(--muted);font-size:14px"></div>
      <div id="pc-job-actions" style="margin-top:12px"></div>
      <pre class="log" id="j-log-p"></pre>
    </div>
  </section>

  <!-- TAB 1: DOCK WIPE -->
  <section id="tab-dock" class="tab active">
    <div class="card">
      <h2>
        <span>External Drive Dock (xiaobi Bi-MS02 — NVMe + SATA)</span>
        <div class="row">
          <button class="btn sm primary" onclick="showTab('history', document.getElementById('nav-history'))">Export Logs to USB</button>
          <button class="btn sm" onclick="pollDock(true)">Refresh</button>
        </div>
      </h2>
      <div id="dock-body" class="empty">Checking JMicron dock…</div>
    </div>
  </section>

  <!-- TAB 2: BUILD STICK -->
  <section id="tab-build" class="tab">
    <div class="grid2">
      <div class="card">
        <h2><span>Target USB Disk</span><button class="btn sm" id="btn-refresh-disks" onclick="loadDisks(true)">Refresh Disks</button></h2>
        <div id="disk-list">Loading disks…</div>
      </div>
      <div class="card">
        <h2>
          <span>Build / Sync Options</span>
          <div class="row" style="gap:6px">
            <button type="button" class="btn sm" onclick="openStickWifiModal()">Boot Stick Wi-Fi</button>
            <button type="button" class="btn sm" onclick="openCustomBuilder()">Build / Edit Custom Payload</button>
          </div>
        </h2>
        <div style="display:flex;flex-direction:column;gap:12px">
          <div>
            <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Linux Image Variant</div>
            <select id="b-variant" style="width:100%">
              <option value="standard">Standard (Full WipeBench Linux)</option>
              <option value="outside">Outside (nwipe + ATA SE — external / portable)</option>
            </select>
          </div>
          <div>
            <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Drivers Included</div>
            <select id="b-drivers" style="width:100%">
              <option value="full">Full Driver Repo (all installed models)</option>
              <option value="generic">Generic Fallback Only (~8 GB light stick)</option>
              <option value="skip">Skip Drivers (boot + install.wim only)</option>
            </select>
          </div>
          <div class="grid2" style="gap:10px">
            <div>
              <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Custom Payload (AES-256)</div>
              <select id="b-custom-select" style="width:100%" onchange="syncSkipPayloadState()">
                <option value="">None (Standard clean Windows 11)</option>
              </select>
            </div>
            <div>
              <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Organization Branding</div>
              <select id="b-brand-select" style="width:100%">
                <option value="">None (Generic WipeBench)</option>
              </select>
            </div>
          </div>
          <div class="row">
            <label class="chk" id="b-wifi-wrap"><input type="checkbox" id="b-incwifi" onchange="_stickWifiTouched=true"> <span id="b-wifi-lbl">Include Boot Stick Wi-Fi (none configured)</span></label>
            <label class="chk" id="b-skippay-wrap"><input type="checkbox" id="b-skippay"> Skip Payload (EFI + Linux only)</label>
            <label class="chk"><input type="checkbox" id="b-upgwim"> Update install.wim on Upgrade</label>
          </div>
          <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;align-items:stretch;margin-top:6px">
            <button class="btn primary" id="btn-upgrade" onclick="confirmUpgrade()" style="width:100%;height:100%;display:flex;align-items:center;justify-content:center;text-align:center">UPGRADE STICK</button>
            <button class="btn amber" id="btn-sync" onclick="confirmSync()" style="width:100%;height:100%;display:flex;align-items:center;justify-content:center;text-align:center">SYNC DRIVERS ONLY</button>
            <button class="btn danger" id="btn-build" onclick="confirmBuild()" style="width:100%;height:100%;display:flex;align-items:center;justify-content:center;text-align:center">BUILD NEW STICK</button>
          </div>
        </div>
      </div>
    </div>
    <div class="grid2">
      <div class="card">
        <h2>
          <span>Windows 11 Image (install.wim)</span>
          <div class="row">
            <button class="btn sm" onclick="checkMsWim()">Check Microsoft</button>
            <button class="btn sm primary" id="btn-dl-wim" onclick="downloadMsWim()">Download Latest</button>
          </div>
        </h2>
        <div id="wim-info" style="font-size:14px;color:var(--muted)">Loading install.wim info…</div>
        <div id="wim-ms" style="margin-top:6px;font-size:14px"></div>
      </div>
      <div class="card">
        <h2>
          <span>Linux OS Image (linux-part.img + EFI)</span>
          <div class="row">
            <button class="btn sm" onclick="checkLinuxRelease()">Check Release</button>
            <button class="btn sm primary" id="btn-dl-linux" onclick="downloadLinuxRelease()">Download Latest</button>
            <button class="btn sm amber" id="btn-build-wsl" onclick="buildLinuxWsl()">Build via WSL2</button>
          </div>
        </h2>
        <div id="linux-info" style="font-size:14px;color:var(--muted)">Loading Linux OS image info…</div>
        <div id="linux-rel" style="margin-top:6px;font-size:14px"></div>
      </div>
    </div>
    <div class="card" id="card-build-log">
      <h2><span>Job Progress</span><span class="badge" id="j-status-b">idle</span></h2>
      <div id="j-title-b" style="font-weight:700">No active job.</div>
      <div class="prog"><div id="j-bar-b" style="width:0%"></div></div>
      <div id="j-step-b" style="color:var(--muted);font-size:14px"></div>
      <pre class="log" id="j-log-b"></pre>
    </div>
  </section>

  <!-- TAB 3: DRIVERS -->
  <section id="tab-drivers" class="tab">
    <div class="card">
      <h2>
        <span>Master Driver Repository (<span id="d-summary">loading…</span>)</span>
        <div class="row">
          <button class="btn sm primary" onclick="checkDriverUpdates()">Check Updates</button>
          <button class="btn sm" onclick="openVendorModal()">+ Vendors / Import</button>
          <button class="btn sm amber" onclick="rebuildGeneric()">Rebuild .generic</button>
          <button class="btn sm" onclick="rebuildSku()">Rebuild SKU Index</button>
          <button class="btn sm" id="btn-drv-refresh" onclick="loadDrivers(true, this)">Refresh</button>
        </div>
      </h2>
      <div id="d-path" style="font-size:12px;color:var(--muted);margin:-4px 0 8px"></div>
      <div id="d-updates"></div>
      <div class="row" style="margin:10px 0">
        <select id="d-search-vendor" style="min-width:160px">
          <option value="all">All Vendors</option>
          <option value="dell">Dell</option>
          <option value="hp">HP</option>
          <option value="lenovo">Lenovo</option>
          <option value="microsoft">Microsoft</option>
          <option value="panasonic">Panasonic</option>
        </select>
        <input type="text" id="d-search-q" data-osk="1" placeholder="Search Dell / HP / Lenovo / Surface / Panasonic (e.g. EliteBook 840, ThinkPad T14, Latitude 5450, 896D)…" style="flex:1;min-width:240px" onkeydown="if(event.key==='Enter')searchCatalog()">
        <button class="btn primary" onclick="searchCatalog()">Search Catalog</button>
      </div>
      <div id="d-search-results"></div>
    </div>
    <div class="card">
      <h2><span>Installed Packs</span><input type="text" id="d-filter" data-osk="1" placeholder="Filter installed…" oninput="renderInstalled()" style="min-height:36px;padding:6px 10px;width:220px"></h2>
      <div class="scroll">
        <table>
          <thead><tr><th>Model</th><th>Vendor</th><th>Version</th><th>Released</th><th>SKUs</th><th>Size</th><th style="width:84px">Action</th></tr></thead>
          <tbody id="d-installed"></tbody>
        </table>
      </div>
    </div>
    <div class="card" id="card-driver-log">
      <h2><span>Driver Job Log</span><span class="badge" id="j-status-d">idle</span></h2>
      <div id="j-title-d" style="font-weight:700">No active job.</div>
      <div class="prog"><div id="j-bar-d" style="width:0%"></div></div>
      <pre class="log" id="j-log-d"></pre>
    </div>
  </section>

  <!-- TAB 4: NETWORK / WI-FI -->
  <section id="tab-network" class="tab">
    <div class="grid2">
      <div class="card">
        <h2>
          <span>Current Connections</span>
          <div class="row">
            <button class="btn sm primary" onclick="checkPortal(true)">Check Internet / Portal</button>
            <button class="btn sm" onclick="loadNet()">Refresh</button>
          </div>
        </h2>
        <div id="portal-box" style="margin-bottom:10px"></div>
        <div id="net-status">Loading…</div>
        <h2 style="margin-top:16px"><span>Saved Wi-Fi Networks</span></h2>
        <div id="net-saved"></div>
      </div>
      <div class="card">
        <h2><span>Connect to Wi-Fi</span><button class="btn sm primary" onclick="scanWifi()">Scan Wi-Fi</button></h2>
        <div id="wifi-scan-list" style="margin-bottom:12px">Tap <b>Scan Wi-Fi</b> to list nearby networks, or type an SSID below.</div>
        <div style="display:flex;flex-direction:column;gap:10px">
          <input type="text" id="w-ssid" data-osk="1" placeholder="Wi-Fi Network Name (SSID)">
          <div class="row">
            <input type="text" class="secret-masked" id="w-pass" data-osk="1" placeholder="Wi-Fi Password (leave blank if Open)" style="flex:1" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true">
            <button type="button" class="btn sm" onclick="toggleSecret('w-pass', this)">Show</button>
          </div>
          <div class="row">
            <button class="btn primary" style="flex:1" id="btn-wconn" onclick="connectWifi()">Connect &amp; Save Wi-Fi</button>
            <button class="btn" onclick="openOsk(document.getElementById('w-pass'))">Touch Keyboard</button>
          </div>
          <div id="w-msg" style="font-size:14px;color:var(--amber)"></div>
        </div>
      </div>
    </div>
    <div class="card">
      <h2>Ethernet Settings (All Wired Ports)</h2>
      <div class="row">
        <select id="e-mode" onchange="toggleEthFields()">
          <option value="dhcp">Automatic (DHCP — Recommended)</option>
          <option value="static">Static IPv4</option>
        </select>
        <input type="text" id="e-ip" data-osk="1" placeholder="IP/CIDR e.g. 192.168.1.50/24" style="display:none;width:230px">
        <input type="text" id="e-gw" data-osk="1" placeholder="Gateway e.g. 192.168.1.1" style="display:none;width:200px">
        <input type="text" id="e-dns" data-osk="1" placeholder="DNS e.g. 192.168.1.1" style="display:none;width:190px">
        <button class="btn primary" onclick="saveEth()">Apply Ethernet</button>
      </div>
    </div>
  </section>

  <!-- TAB 5: LOGS & KIOSK -->
  <section id="tab-history" class="tab">
    <div class="grid2">
      <div class="card">
        <h2><span>Export Logs &amp; Certificates to USB</span><button class="btn sm" onclick="loadUsbExport()">Refresh USB</button></h2>
        <div style="color:var(--muted);font-size:14px;margin-bottom:10px">
          Plug in any FAT32 / exFAT / NTFS USB flash drive. Copies <b>wipe-log.csv</b>, all <b>wipe certificates</b>, and a summary, then safely unmounts the drive.
        </div>
        <div id="usb-export-list">Checking for USB drives…</div>
        <div id="usb-export-msg" style="margin-top:8px"></div>
      </div>
      <div class="card">
        <h2><span>Kiosk Health, Updates &amp; Power</span></h2>
        <div class="kv" id="sys-kv"></div>
        <div id="git-upd-msg" style="margin-top:8px;font-size:14px"></div>
        <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;align-items:stretch;margin-top:12px">
          <button class="btn primary" id="btn-git-upd" style="width:100%;height:100%;text-align:center" onclick="gitUpdateKiosk()">Update Kiosk from Git</button>
          <button class="btn amber" style="width:100%;height:100%;text-align:center" onclick="powerAction('reboot')">Reboot Kiosk</button>
          <button class="btn danger" style="width:100%;height:100%;text-align:center" onclick="powerAction('poweroff')">Shut Down Kiosk</button>
        </div>
      </div>
    </div>
    <div class="card">
      <h2><span>Wipe Method Policy (Dock Wipe &amp; WipeBench 2.0)</span></h2>
      <div class="grid2" style="gap:10px;margin-bottom:10px">
        <div>
          <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Erase Strategy</div>
          <select id="wp-strategy" style="width:100%">
            <option value="firmware_first">Firmware Purge first, then Overwrite fallback (Recommended — fastest)</option>
            <option value="overwrite_only">Always Overwrite with nwipe (skip NVMe/SATA firmware sanitize)</option>
          </select>
        </div>
        <div>
          <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Overwrite Method (nwipe)</div>
          <select id="wp-method" style="width:100%">
            <option value="zero">NIST 800-88 Clear — 1-Pass Zeros (Recommended)</option>
            <option value="one">1-Pass Ones (0xFF)</option>
            <option value="random">1-Pass PRNG Random Stream</option>
            <option value="dodshort">DoD 5220.22-M Short (3-Pass)</option>
            <option value="dod">DoD 5220.22-M (7-Pass)</option>
            <option value="ops2">RCMP TSSIT OPS-II (7-Pass)</option>
            <option value="gutmann">Gutmann (35-Pass)</option>
          </select>
        </div>
      </div>
      <div class="row" style="align-items:flex-end;gap:10px">
        <div style="flex:1;min-width:220px">
          <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Read-Back Verification</div>
          <select id="wp-verify" style="width:100%">
            <option value="last">Verify final pass (Recommended — NIST 800-88)</option>
            <option value="all">Verify every pass (slower)</option>
            <option value="off">No read-back verify (fastest)</option>
          </select>
        </div>
        <button type="button" class="btn primary" onclick="saveWipePolicy()">Save Wipe Method</button>
      </div>
      <div id="wp-msg" style="margin-top:8px;font-size:13px"></div>
    </div>
    <div class="card">
      <h2>
        <span>Organization Branding Profiles (Generic by Default — Select on Tab 2)</span>
        <div class="row">
          <button type="button" class="btn sm" id="btn-br-activate" onclick="activateBrandProfile()" style="display:none">Apply to This Kiosk</button>
          <button type="button" class="btn sm danger" id="btn-br-del" onclick="deleteBrandProfile()" style="display:none">Delete Profile</button>
          <button type="button" class="btn sm danger" onclick="resetBrand()">Reset Kiosk to Generic</button>
        </div>
      </h2>
      <div class="row" style="gap:8px;margin-bottom:10px;align-items:center">
        <span style="font-size:13px;color:var(--muted);font-weight:700">Profile:</span>
        <select id="br-profile-select" style="flex:1;min-width:200px" onchange="onBrandProfileSelect()">
          <option value="active">Active Kiosk Branding</option>
          <option value="__new__">+ New Saved Profile</option>
        </select>
        <input type="text" id="br-profile-name" data-osk="1" placeholder="New profile name (e.g. Lab, Client A)" style="flex:1;min-width:180px;display:none">
      </div>
      <div class="grid2" style="gap:10px;margin-bottom:10px">
        <div>
          <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Organization Name</div>
          <input type="text" id="br-org" data-osk="1" placeholder="Leave blank for generic WipeBench" style="width:100%">
        </div>
        <div>
          <div style="color:var(--muted);font-size:13px;margin-bottom:4px">App Header Title</div>
          <input type="text" id="br-title" data-osk="1" placeholder="WIPEBENCH KIOSK" style="width:100%">
        </div>
        <div>
          <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Sanitization Policy Name (for audit summaries)</div>
          <input type="text" id="br-policy" data-osk="1" placeholder="Media Sanitization Policy" style="width:100%">
        </div>
        <div>
          <div style="color:var(--muted);font-size:13px;margin-bottom:4px">Accent Color (optional)</div>
          <div class="row" style="gap:8px;flex-wrap:nowrap">
            <input type="color" id="br-color-pick" value="#0072bc" style="width:48px;height:38px;padding:2px;border-radius:6px;border:1px solid var(--border);background:var(--input-bg)" oninput="document.getElementById('br-color').value=this.value">
            <input type="text" id="br-color" data-osk="1" placeholder="#0072bc (blank = default)" style="flex:1;min-width:0;font-family:monospace">
          </div>
        </div>
      </div>
      <div class="row" style="align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
        <div class="row" style="align-items:center;gap:10px">
          <img id="br-logo-prev" src="/brand-logo.png" alt="" style="height:34px;max-width:160px;object-fit:contain;display:none;background:#1a222b;padding:4px 8px;border-radius:6px;border:1px solid var(--border)">
          <input type="file" id="br-logo-file" accept="image/png,image/svg+xml,image/jpeg,image/webp" onchange="uploadBrandLogo(this)" style="font-size:13px;color:var(--muted)">
        </div>
        <button type="button" class="btn primary" onclick="saveBrand()">Save Branding</button>
      </div>
      <div id="br-msg" style="margin-top:8px;font-size:13px"></div>
    </div>
    <div class="card">
      <h2><span>Full Wipe History</span></h2>
      <div class="scroll" style="max-height:360px">
        <table>
          <thead><tr><th>When (UTC)</th><th>Host</th><th>Model</th><th>Serial</th><th>GB</th><th>Technique</th><th>Dur</th><th>Before→After</th><th>Result</th></tr></thead>
          <tbody id="full-log"></tbody>
        </table>
      </div>
    </div>
  </section>
</main>

<footer style="max-width:1360px;margin:0 auto;padding:6px 14px 16px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;font-size:12px;color:var(--muted)">
  <span>WipeBench &middot; <a href="#" onclick="openLicenseModal();return false;" style="color:var(--teal);text-decoration:none;font-weight:600">MIT License</a> &middot; &copy; 2026 John Dykstra (Biggoan1)</span>
  <a href="#" onclick="openLicenseModal();return false;" style="color:var(--muted);text-decoration:underline">View License</a>
</footer>

<!-- License Modal -->
<div id="license-modal" onclick="if(event.target===this)closeLicenseModal()" style="display:none;position:fixed;inset:0;z-index:1850;background:rgba(0,0,0,.68);align-items:center;justify-content:center;padding:16px">
  <div class="card" style="width:100%;max-width:640px;max-height:86vh;overflow-y:auto;margin:0;box-shadow:0 18px 44px rgba(0,0,0,.5)">
    <h2 style="margin-bottom:10px">
      <span id="lic-title">MIT License</span>
      <button type="button" class="btn sm" onclick="closeLicenseModal()">Close</button>
    </h2>
    <pre id="lic-body" style="white-space:pre-wrap;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;line-height:1.5;background:var(--input-bg);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:14px;margin:0">Loading license...</pre>
  </div>
</div>

<!-- Boot Stick Wi-Fi Modal -->
<div id="stick-wifi-modal" style="display:none;position:fixed;inset:0;z-index:1760;background:rgba(0,0,0,.68);align-items:center;justify-content:center;padding:12px">
  <div class="card" style="width:100%;max-width:680px;max-height:90vh;overflow-y:auto;margin:0;box-shadow:0 18px 44px rgba(0,0,0,.5)">
    <h2 style="margin-bottom:8px">
      <span>Boot Stick Wi-Fi Configuration</span>
      <button type="button" class="btn sm" onclick="closeStickWifiModal()">Close</button>
    </h2>
    <div style="color:var(--muted);font-size:13px;margin-bottom:12px">
      Configure Wi-Fi networks staged onto <b>WIPEBENCHNTFS\Wifi\stick-wifi.json</b> when building or upgrading a USB stick. Booted Live USB sticks auto-connect on startup, and installed Linux Kiosks inherit these networks automatically. Your OS image stays 100% generic.
    </div>

    <div style="margin-bottom:12px;padding:10px;background:var(--panel2);border-radius:8px;border:1px solid var(--border)">
      <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:8px">
        <span style="font-size:12px;color:var(--muted);font-weight:700" id="sw-host-hdr">Copy Saved Host Wi-Fi Profiles</span>
        <button type="button" class="btn sm" onclick="loadHostWifiProfiles()">Refresh Profiles</button>
      </div>
      <div id="sw-host-list" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px">
        <span style="color:var(--muted);font-size:13px">Loading saved Wi-Fi profiles…</span>
      </div>
      <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap">
        <button type="button" class="btn sm primary" id="sw-btn-import" onclick="importSelectedHostWifi()" disabled>Import Selected Wi-Fi</button>
        <input type="file" id="sw-xml-file" accept=".xml" multiple style="display:none" onchange="importWindowsWifiXmlFiles(this)">
        <button type="button" class="btn sm" onclick="document.getElementById('sw-xml-file').click()">Import Windows .xml File(s)</button>
        <span id="sw-import-msg" style="font-size:12px;color:var(--muted)"></span>
      </div>
      <div style="font-size:11px;color:var(--muted);margin-top:6px">
        From another Windows PC (or wired desktop): run <code>netsh wlan export profile key=clear folder=C:\Wifi</code> and import the <code>.xml</code> file(s) here.
      </div>
    </div>

    <div style="margin-bottom:12px">
      <div style="font-size:12px;color:var(--muted);font-weight:700;margin-bottom:6px">Saved Boot Stick Wi-Fi Networks</div>
      <div id="sw-saved-list" style="display:flex;flex-direction:column;gap:6px">
        <span style="color:var(--muted);font-size:13px">No Boot Stick Wi-Fi networks configured yet.</span>
      </div>
    </div>

    <div style="padding:10px;background:var(--panel2);border-radius:8px;border:1px solid var(--border)">
      <div style="font-size:12px;color:var(--muted);font-weight:700;margin-bottom:8px">Add / Update Network Manually</div>
      <div class="grid2" style="gap:10px;margin-bottom:8px">
        <div>
          <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Wi-Fi SSID</div>
          <input type="text" id="sw-ssid" data-osk="1" placeholder="e.g. LabWiFi" style="width:100%">
        </div>
        <div>
          <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Passphrase (blank = Open)</div>
          <div class="row" style="flex-wrap:nowrap">
            <input type="text" class="secret-masked" id="sw-psk" data-osk="1" placeholder="WPA2/WPA3 password" style="flex:1;min-width:0" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true">
            <button type="button" class="btn sm" onclick="toggleSecret('sw-psk', this)">Show</button>
          </div>
        </div>
      </div>
      <div class="row" style="gap:8px;align-items:center">
        <button type="button" class="btn sm primary" onclick="addManualStickWifi()">Save Network</button>
        <span id="sw-msg" style="font-size:12px"></span>
      </div>
    </div>
  </div>
</div>

<!-- Custom Payload Builder Modal -->
<div id="custom-builder-modal" style="display:none;position:fixed;inset:0;z-index:1750;background:rgba(0,0,0,.68);align-items:center;justify-content:center;padding:12px">
  <div class="card" style="width:100%;max-width:740px;max-height:90vh;overflow-y:auto;margin:0;box-shadow:0 18px 44px rgba(0,0,0,.5)">
    <h2 style="margin-bottom:8px">
      <span style="display:inline-flex;align-items:center;gap:6px">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
        Custom Payload Builder (AES-256)
      </span>
      <button type="button" class="btn sm" onclick="closeCustomBuilder()">Close</button>
    </h2>
    <div style="color:var(--muted);font-size:13px;margin-bottom:12px">
      Create or edit multiple named AES-256 encrypted Windows 11 provisioning payloads (apps, OpenSSH + fleet SSH keys, Wi-Fi, activation keys, Unattend). Select any payload from the <b>Custom Payload</b> dropdown on Tab 2. Zero plaintext stays on the Kiosk SSD.
    </div>

    <div id="cb-load-row" style="margin-bottom:12px;padding:10px;background:var(--panel2);border-radius:8px;border:1px solid var(--border)">
      <div class="row" style="gap:8px;align-items:center">
        <span style="font-size:12px;color:var(--muted);font-weight:700">Edit Existing:</span>
        <select id="cb-edit-select" style="flex:1;min-width:180px" onchange="onCbEditPick()">
          <option value="">+ Create New Payload</option>
        </select>
        <button type="button" class="btn sm primary" id="cb-btn-load" onclick="loadExistingCustom()" disabled>Unlock &amp; Edit</button>
        <button type="button" class="btn sm danger" id="cb-btn-del" onclick="deleteSelectedCustom()" disabled>Delete</button>
      </div>
    </div>

    <div style="margin-bottom:10px">
      <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Payload Name (e.g. Default, Home Lab, Work Fleet)</div>
      <input type="text" id="cb-name" data-osk="1" placeholder="Default" style="width:100%">
    </div>

    <div class="row" style="gap:8px;align-items:center;margin-bottom:6px">
      <span style="font-size:12px;color:var(--muted)">Copy Host Wi-Fi into Payload:</span>
      <select id="cb-host-wifi-pick" style="flex:1;min-width:160px;font-size:13px;padding:4px 8px" onchange="fillCustomWifiFromHost(this)">
        <option value="">-- Copy saved Wi-Fi profile --</option>
      </select>
      <span id="cb-host-wifi-msg" style="font-size:12px;color:var(--muted)"></span>
    </div>

    <div class="grid2" style="gap:10px;margin-bottom:10px">
      <div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Wi-Fi Auto-Connect SSID (optional)</div>
        <input type="text" id="cb-wifi-ssid" data-osk="1" placeholder="e.g. LabWiFi" style="width:100%">
      </div>
      <div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Wi-Fi Passphrase (blank = Open)</div>
        <div class="row" style="flex-wrap:nowrap">
          <input type="text" class="secret-masked" id="cb-wifi-pass" data-osk="1" placeholder="WPA2/WPA3 password" style="flex:1;min-width:0" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true">
          <button type="button" class="btn sm" onclick="toggleSecret('cb-wifi-pass', this)">Show</button>
        </div>
      </div>
    </div>

    <div style="margin-bottom:10px">
      <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Post-Install PowerShell Script URL (optional — pulled on first boot once online)</div>
      <input type="text" id="cb-script-url" data-osk="1" placeholder="https://raw.githubusercontent.com/user/repo/main/Install-Apps.ps1" style="width:100%">
    </div>

    <div style="margin-bottom:10px">
      <div style="font-size:12px;color:var(--muted);margin-bottom:5px">Quick Winget Apps (installed automatically on first logon)</div>
      <div id="cb-winget-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:6px">
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="Google.Chrome"> Google Chrome</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="7zip.7zip"> 7-Zip</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="Git.Git"> Git</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="Microsoft.VisualStudioCode"> VS Code</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="VideoLAN.VLC"> VLC</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="Microsoft.PowerToys"> PowerToys</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="Microsoft.WindowsTerminal"> Terminal</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="Notepad++.Notepad++"> Notepad++</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="Tailscale.Tailscale"> Tailscale</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" class="cb-wg" value="AdamGell.CMTraceOpen"> CMTrace Open</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" id="cb-wg-openssh" onchange="document.getElementById('cb-install-ssh').checked=this.checked"> OpenSSH Server</label>
        <label class="chk" style="padding:6px 9px;font-size:13px"><input type="checkbox" id="cb-install-pwsh7"> PowerShell 7 (System)</label>
      </div>
      <input type="text" id="cb-wg-extra" data-osk="1" placeholder="Additional Winget Package IDs (comma-separated, e.g. WireGuard.WireGuard, Mozilla.Firefox)" style="width:100%;margin-top:6px">
    </div>

    <div class="grid2" style="gap:10px;margin-bottom:10px">
      <div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Local Admin Username (optional)</div>
        <input type="text" id="cb-user" data-osk="1" placeholder="Leave blank for standard OOBE" style="width:100%">
      </div>
      <div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Local Admin Password (optional)</div>
        <div class="row" style="flex-wrap:nowrap">
          <input type="text" class="secret-masked" id="cb-user-pass" data-osk="1" placeholder="Account password" style="flex:1;min-width:0" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true">
          <button type="button" class="btn sm" onclick="toggleSecret('cb-user-pass', this)">Show</button>
        </div>
      </div>
      <div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Computer Name (optional, max 15 chars)</div>
        <input type="text" id="cb-cname" data-osk="1" placeholder="Blank = Windows auto-name" style="width:100%">
      </div>
      <div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Time Zone</div>
        <select id="cb-tz" style="width:100%">
          <option value="Eastern Standard Time">Eastern (EST/EDT)</option>
          <option value="Central Standard Time">Central (CST/CDT)</option>
          <option value="Mountain Standard Time">Mountain (MST/MDT)</option>
          <option value="Pacific Standard Time">Pacific (PST/PDT)</option>
          <option value="UTC">UTC</option>
        </select>
      </div>
    </div>

    <div style="margin-bottom:10px">
      <label class="chk" style="padding:6px 10px;font-size:13px"><input type="checkbox" id="cb-skip-oobe" checked> Skip OOBE screens (EULA, privacy, online account)</label>
    </div>

    <div style="margin-bottom:10px;padding:10px;border-radius:8px;background:var(--panel2);border:1px solid var(--border)">
      <label class="chk" style="padding:4px 6px;font-size:13px;margin-bottom:6px"><input type="checkbox" id="cb-install-ssh" onchange="const q=document.getElementById('cb-wg-openssh');if(q)q.checked=this.checked"> <b>Install OpenSSH Server</b> (Win32-OpenSSH + TCP 22 firewall + PowerShell default shell)</label>
      <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Fleet / Authorized SSH Public Key(s) — one per line (installed to <code>administrators_authorized_keys</code>)</div>
      <textarea id="cb-ssh-pub" data-osk="1" rows="2" placeholder="ssh-ed25519 AAAA... fleet@jumpbox" style="width:100%;font-family:monospace;font-size:12px;background:var(--input-bg);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:8px"></textarea>
    </div>

    <div style="margin-bottom:10px;padding:10px;border-radius:8px;background:var(--panel2);border:1px solid var(--border)">
      <div style="font-size:12px;font-weight:700;color:var(--muted);margin-bottom:6px">Windows Activation Keys (optional — auto-applied by installed edition; blank = use PC's firmware license)</div>
      <div class="grid2" style="gap:8px">
        <div>
          <div style="font-size:11px;color:var(--muted);margin-bottom:2px">Windows 11 Pro</div>
          <input type="text" id="cb-key-pro" data-osk="1" placeholder="XXXXX-XXXXX-XXXXX-XXXXX-XXXXX" style="width:100%;font-family:monospace;font-size:12px">
        </div>
        <div>
          <div style="font-size:11px;color:var(--muted);margin-bottom:2px">Windows 11 Pro for Workstations</div>
          <input type="text" id="cb-key-prows" data-osk="1" placeholder="XXXXX-XXXXX-XXXXX-XXXXX-XXXXX" style="width:100%;font-family:monospace;font-size:12px">
        </div>
        <div>
          <div style="font-size:11px;color:var(--muted);margin-bottom:2px">Windows 11 Home</div>
          <input type="text" id="cb-key-home" data-osk="1" placeholder="XXXXX-XXXXX-XXXXX-XXXXX-XXXXX" style="width:100%;font-family:monospace;font-size:12px">
        </div>
        <div>
          <div style="font-size:11px;color:var(--muted);margin-bottom:2px">Windows 11 Enterprise</div>
          <input type="text" id="cb-key-ent" data-osk="1" placeholder="XXXXX-XXXXX-XXXXX-XXXXX-XXXXX" style="width:100%;font-family:monospace;font-size:12px">
        </div>
        <div>
          <div style="font-size:11px;color:var(--muted);margin-bottom:2px">Windows 11 Education</div>
          <input type="text" id="cb-key-edu" data-osk="1" placeholder="XXXXX-XXXXX-XXXXX-XXXXX-XXXXX" style="width:100%;font-family:monospace;font-size:12px">
        </div>
      </div>
    </div>

    <div style="margin-bottom:10px">
      <div style="font-size:12px;color:var(--muted);margin-bottom:3px">Optional Custom PowerShell Snippet (ASCII, PowerShell 5.1)</div>
      <textarea id="cb-custom-ps" data-osk="1" rows="3" placeholder="# Optional extra PowerShell commands run on first logon" style="width:100%;padding:8px;border-radius:8px;border:1px solid var(--border);background:var(--panel2);color:var(--text);font-family:monospace;font-size:12px"></textarea>
    </div>

    <div id="cb-extras-box" style="display:none;padding:10px;border-radius:8px;background:var(--panel2);border:1px solid var(--border);margin-bottom:10px">
      <label class="chk" style="padding:2px 4px;font-size:13px">
        <input type="checkbox" id="cb-keep-extras" checked>
        <span id="cb-extras-lbl">Keep preserved extra files in archive</span>
      </label>
      <div style="font-size:12px;color:var(--muted);margin-top:4px">
        Extra folders (such as personal driver packs like <code>Drivers/PRIME_X570-PRO/</code>) are why this archive is large. Leave checked to keep them, or uncheck to save a lightweight scripts-only payload (~5 KB).
      </div>
    </div>

    <div style="padding:10px;border-radius:8px;background:var(--panel2);border:1px solid var(--border);margin-bottom:10px">
      <div style="font-size:13px;font-weight:700;margin-bottom:6px">Encryption Passphrase (required to unlock when building sticks)</div>
      <div class="grid2" style="gap:8px">
        <div class="row" style="flex-wrap:nowrap">
          <input type="text" class="secret-masked" id="cb-enc-p1" data-osk="1" placeholder="Passphrase (min 4 chars)" style="flex:1;min-width:0" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true">
          <button type="button" class="btn sm" onclick="toggleSecret('cb-enc-p1', this)">Show</button>
        </div>
        <input type="text" class="secret-masked" id="cb-enc-p2" data-osk="1" placeholder="Confirm passphrase" style="width:100%" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true">
      </div>
    </div>

    <div id="cb-msg" style="min-height:22px;margin-bottom:10px;font-size:13px"></div>
    <div style="display:grid;grid-template-columns:1fr 2fr;gap:10px;margin-bottom:14px">
      <button type="button" class="btn" onclick="closeCustomBuilder()">Cancel</button>
      <button type="button" class="btn primary" id="cb-save-btn" onclick="saveCustomPayload()">Encrypt &amp; Save Custom Payload</button>
    </div>

    <div style="border-top:1px solid var(--border);padding-top:10px">
      <div class="row" style="justify-content:space-between;margin-bottom:6px">
        <span style="font-size:13px;font-weight:700;color:var(--muted)">Transfer Sealed .enc Between Kiosks (USB)</span>
        <button type="button" class="btn sm" onclick="loadCustomUsbList()">Refresh USB</button>
      </div>
      <div id="cb-usb-list" style="font-size:13px;color:var(--muted)">Click Refresh USB to export/import CustomPayload.tar.gz.enc.</div>
    </div>
  </div>
</div>

<!-- Hardware Vendors & Custom Driver Pack Import Modal -->
<div id="vendor-modal" style="display:none;position:fixed;inset:0;z-index:1780;background:rgba(0,0,0,.68);align-items:center;justify-content:center;padding:12px">
  <div class="card" style="width:100%;max-width:760px;max-height:92vh;overflow:auto;margin:0;box-shadow:0 16px 40px rgba(0,0,0,.5)">
    <h2 style="margin-bottom:10px">
      <span>Hardware Vendors &amp; Custom Driver Pack Import</span>
      <button type="button" class="btn sm" onclick="closeVendorModal()">Close</button>
    </h2>
    <div style="color:var(--muted);font-size:13px;margin-bottom:12px">
      Built-in catalogs cover <b>Dell</b>, <b>HP</b>, <b>Lenovo</b>, <b>Microsoft Surface</b>, and <b>Panasonic</b>. Add any additional OEM (Acer, ASUS, Getac, Framework, etc.) or import a driver pack from a local folder, archive (.zip/.cab/.exe/.msi/.wim), or direct URL.
    </div>
    <div style="border:1px solid var(--border);border-radius:10px;padding:12px;margin-bottom:14px;background:var(--panel2)">
      <div style="font-weight:700;margin-bottom:8px">Configured Vendors</div>
      <div id="vm-list" style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px"></div>
      <div style="font-weight:600;font-size:13px;margin:8px 0 6px">Add Custom Vendor</div>
      <div class="row" style="gap:8px;flex-wrap:wrap">
        <input type="text" id="vm-name" data-osk="1" placeholder="Vendor Name (e.g. Getac, ASUS)" style="flex:1;min-width:150px">
        <input type="text" id="vm-dmi" data-osk="1" placeholder="DMI match strings (comma-separated, e.g. getac)" style="flex:1;min-width:180px">
        <input type="text" id="vm-url" data-osk="1" placeholder="Optional JSON Catalog URL" style="flex:2;min-width:220px">
        <button type="button" class="btn sm primary" onclick="saveCustomVendor()">Save Vendor</button>
      </div>
      <div id="vm-msg" style="font-size:13px;margin-top:6px"></div>
    </div>
    <div style="border:1px solid var(--border);border-radius:10px;padding:12px;background:var(--panel2)">
      <div style="font-weight:700;margin-bottom:8px">Import Custom Driver Pack (Any Vendor)</div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:8px">
        <input type="text" id="imp-vendor" data-osk="1" placeholder="Vendor (e.g. HP, Lenovo, Getac)">
        <input type="text" id="imp-model" data-osk="1" placeholder="Model Name (e.g. B360 G2)">
        <input type="text" id="imp-source" data-osk="1" placeholder="Direct URL (https://...) OR local path (folder/.zip/.cab/.exe/.msi/.wim)" style="grid-column:1/-1">
        <input type="text" id="imp-skus" data-osk="1" placeholder="Optional System SKUs / SystemIds (comma-separated)">
        <input type="text" id="imp-version" data-osk="1" placeholder="Optional Version (e.g. 2026.12)">
        <input type="text" id="imp-match" data-osk="1" placeholder="Optional Auto-Match Wildcard (e.g. *B360*)">
        <select id="imp-match-on">
          <option value="model">Match against DMI Model</option>
          <option value="baseboard">Match against DMI Baseboard</option>
          <option value="sku">Match against DMI SystemSKU</option>
          <option value="vendor">Match against DMI Vendor</option>
        </select>
      </div>
      <div class="row" style="justify-content:space-between;align-items:center">
        <div id="imp-msg" style="font-size:13px;color:var(--muted)">New vendors are registered automatically in Drivers/custom-vendors.json.</div>
        <button type="button" class="btn primary" onclick="importCustomPack()">Import Driver Pack</button>
      </div>
    </div>
  </div>
</div>

<!-- Custom Payload Passphrase Modal (touch-keyboard compatible) -->
<div id="custom-pass-modal" style="display:none;position:fixed;inset:0;z-index:1800;background:rgba(0,0,0,.65);align-items:center;justify-content:center;padding:16px">
  <div class="card" style="width:100%;max-width:460px;margin:0;box-shadow:0 16px 40px rgba(0,0,0,.45)">
    <h2 style="margin-bottom:8px"><span style="display:inline-flex;align-items:center;gap:6px"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>Unlock Custom Payload</span></h2>
    <div style="color:var(--muted);font-size:14px;margin-bottom:12px">
      Enter the passphrase to decrypt the AES-256 custom payload directly onto the USB stick. Verified before any disk changes.
    </div>
    <div class="row" style="margin-bottom:10px">
      <input type="text" class="secret-masked" id="cp-pass" data-osk="1" placeholder="Custom payload passphrase" style="flex:1" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true">
      <button type="button" class="btn sm" id="cp-show-btn" onclick="toggleSecret('cp-pass', this)">Show</button>
    </div>
    <div id="cp-err" style="min-height:20px;margin-bottom:10px;font-size:13px"></div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
      <button type="button" class="btn" onclick="cancelCustomPass()">Cancel</button>
      <button type="button" class="btn primary" id="cp-ok" onclick="submitCustomPass()">Verify &amp; Continue</button>
    </div>
  </div>
</div>

<!-- On-Screen Touch Keyboard for tablet mode -->
<div id="osk">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
    <span style="color:var(--amber);font-weight:700;font-size:14px" id="osk-label">Touch Keyboard</span>
    <button class="btn sm danger" onclick="closeOsk()">Hide Keyboard</button>
  </div>
  <div id="osk-keys"></div>
</div>

<script>
let selectedDisk = null;
let disksCache = [];
let installedPacks = [];
let wipeArmedSerial = null;
let wipeArmedMode = 'auto';
let oskTarget = null;
let oskShift = false;

function esc(s){ return String(s??'').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function api(url, opts){
  const r = await fetch(url, opts);
  const j = await r.json();
  if(!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

let _licenseTextCache = null;
async function openLicenseModal(){
  const m = document.getElementById('license-modal');
  const t = document.getElementById('lic-title');
  const b = document.getElementById('lic-body');
  if (!m) return;
  m.style.display = 'flex';
  if (_licenseTextCache) {
    t.textContent = _licenseTextCache.license || 'MIT License';
    b.textContent = _licenseTextCache.text || '';
    return;
  }
  b.textContent = 'Loading license...';
  try {
    const r = await api('/api/system/license');
    _licenseTextCache = r;
    t.textContent = r.license || 'MIT License';
    b.textContent = r.text || '';
  } catch (e) {
    b.textContent = 'MIT License\n\nCopyright (c) 2026 John Dykstra (Biggoan1)';
  }
}
function closeLicenseModal(){
  const m = document.getElementById('license-modal');
  if (m) m.style.display = 'none';
}

function toggleSecret(id, btn){
  const e = document.getElementById(id);
  if (!e) return;
  const masked = e.classList.toggle('secret-masked');
  if (btn) btn.textContent = masked ? 'Show' : 'Hide';
}

function showTab(id, btn){
  closeOsk();
  document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));
  document.querySelectorAll('nav button').forEach(b=>b.classList.remove('active'));
  document.getElementById('tab-'+id).classList.add('active');
  if(btn) btn.classList.add('active');
  if(id==='pc') loadPcInfo();
  if(id==='build') { loadDisks(); loadWimInfo(); loadLinuxStatus(); }
  if(id==='drivers') loadDrivers(false);
  if(id==='network') loadNet();
  if(id==='history') { loadSys(); loadLog(); loadUsbExport(); }
}

// --- ON-SCREEN TOUCH KEYBOARD ---
const ROWS_LO = [
  ['1','2','3','4','5','6','7','8','9','0','-','='],
  ['q','w','e','r','t','y','u','i','o','p','[',']'],
  ['a','s','d','f','g','h','j','k','l',';',"'",'/'],
  ['SHIFT','z','x','c','v','b','n','m',',','.','BKSP'],
  ['SPACE','CLEAR','DONE']
];
const ROWS_HI = [
  ['!','@','#','$','%','^','&','*','(',')','_','+'],
  ['Q','W','E','R','T','Y','U','I','O','P','{','}'],
  ['A','S','D','F','G','H','J','K','L',':','"','?'],
  ['SHIFT','Z','X','C','V','B','N','M','<','>','BKSP'],
  ['SPACE','CLEAR','DONE']
];
function renderOsk(){
  const rows = oskShift ? ROWS_HI : ROWS_LO;
  document.getElementById('osk-keys').innerHTML = rows.map(r =>
    '<div class="osk-row">' + r.map(k => {
      const cls = k==='SPACE'?'osk-key space':(['SHIFT','BKSP','CLEAR','DONE'].includes(k)?'osk-key wide':'osk-key');
      return `<button type="button" class="${cls}" onclick="oskPress('${k.replace(/'/g,"\\'")}')">${esc(k==='BKSP'?'⌫':k==='SPACE'?'Space':k)}</button>`;
    }).join('') + '</div>'
  ).join('');
}
function syncThemeBtn(){
  const light = document.documentElement.getAttribute('data-theme') === 'light';
  const b = document.getElementById('btn-theme-toggle');
  if(b) b.innerHTML = light ? '&#9790; Dark' : '&#9728; Light';
}
function toggleTheme(){
  const next = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', next);
  try { localStorage.setItem('wb_theme', next); } catch(e){}
  syncThemeBtn();
}
syncThemeBtn();

function openOsk(el){
  oskTarget = el;
  document.getElementById('osk-label').textContent = el ? ('Typing into: ' + (el.placeholder || el.id)) : 'Touch Keyboard — tap an input box';
  renderOsk();
  document.getElementById('osk').classList.add('show');
}
function closeOsk(){ document.getElementById('osk').classList.remove('show'); }
function toggleOsk(){
  const osk = document.getElementById('osk');
  if(osk.classList.contains('show')){ closeOsk(); return; }
  const active = document.activeElement;
  if(active && active.dataset && active.dataset.osk === '1'){ openOsk(active); return; }
  const firstVisible = document.querySelector('section.tab.active input[data-osk="1"]:not([style*="display:none"])');
  if(firstVisible){ firstVisible.focus(); openOsk(firstVisible); }
  else { openOsk(oskTarget); }
}
function oskPress(k){
  if(!oskTarget) return;
  if(k==='SHIFT'){ oskShift=!oskShift; renderOsk(); return; }
  if(k==='DONE'){ closeOsk(); return; }
  if(k==='CLEAR'){ oskTarget.value=''; oskTarget.dispatchEvent(new Event('input')); return; }
  if(k==='BKSP'){ oskTarget.value=oskTarget.value.slice(0,-1); oskTarget.dispatchEvent(new Event('input')); return; }
  oskTarget.value += (k==='SPACE' ? ' ' : k);
  oskTarget.dispatchEvent(new Event('input'));
}
let hasPhysicalKeyboard = true;
document.addEventListener('focusin', e => {
  if(e.target && e.target.dataset && e.target.dataset.osk==='1'){
    oskTarget = e.target;
    if(hasPhysicalKeyboard === false) openOsk(e.target);
  }
});
document.addEventListener('keydown', e => {
  if(e.isTrusted && e.key && e.key !== 'Unidentified' && !e.key.startsWith('Audio')){
    hasPhysicalKeyboard = true;
  }
});

// --- DOCK WIPE ---
let lastDockState = null;
let currentWipePolicy = null;

function updateWipePill(ready, wp){
  if (wp && wp.method_short) currentWipePolicy = wp;
  const p = (wp && wp.method_short) ? wp : currentWipePolicy;
  const kdPill = document.getElementById('p-kd');
  if (!kdPill) return;
  if (!ready) {
    kdPill.textContent = 'Wipe: Missing nwipe';
    kdPill.className = 'pill warn';
    return;
  }
  if (p && p.method_short) {
    kdPill.textContent = `Wipe: ${p.firmware_purge_first === false ? 'Overwrite · ' : 'Purge→'}${p.method_short}`;
  } else {
    kdPill.textContent = 'Wipe: NIST Clear (zero)';
  }
  kdPill.className = 'pill ok';
}

async function pollDock(force=false){
  try {
    const s = await api(force ? '/api/dock/status?force=1' : '/api/dock/status');
    lastDockState = s;
    const pill = document.getElementById('p-dock');
    updateWipePill(s.killdisk_ready, s.wipe_policy);
    const body = document.getElementById('dock-body');
    if(s.phase === 'wiping'){
      pill.className = 'pill warn'; pill.textContent = 'Dock: WIPING ' + s.pct + '%';
      const d = s.drive || {};
      body.className = '';
      body.innerHTML = `
        <div style="font-size:20px;font-weight:800;color:var(--amber)">WIPING: ${esc(d.model)} (${esc(d.serial)})</div>
        <div class="prog"><div style="width:${s.pct}%"></div></div>
        <div class="row" style="justify-content:space-between;align-items:center;margin-top:10px">
          <div style="color:var(--muted)">${esc(s.step)}</div>
          <button class="btn danger sm" onclick="cancelDockWipe()">Cancel Wipe [Esc]</button>
        </div>`;
      return;
    }
    if(!s.drive){
      wipeArmedSerial = null;
      pill.className = 'pill'; pill.textContent = s.busy ? 'Dock: busy…' : 'Dock: Empty';
      body.className = 'empty';
      body.innerHTML = s.busy ? `Dock re-enumerating… (${esc(s.busy)})` : 'Insert an NVMe or SATA drive into the xiaobi Bi-MS02 dock to begin.';
      return;
    }
    const d = s.drive;
    pill.className = d.destroy_recommended ? 'pill err' : 'pill ok';
    pill.textContent = d.destroy_recommended ? `Dock: DESTROY (${d.fail_streak}x failed)` : `Dock: ${d.model} (${d.size_gb} GB)`;
    body.className = '';
    const prevBadge = d.destroy_recommended
      ? `<span class="badge red">DESTROY REQUIRED (${d.fail_streak}x failed)</span>`
      : (d.fail_streak > 0
          ? `<span class="badge amber">Failed ${d.fail_streak}/${d.destroy_threshold}x</span>`
          : (d.wiped_before
              ? `<span class="badge green">Wiped ${d.wiped_before}x (last ${esc(d.last_wipe)})</span>`
              : `<span class="badge amber">Not in wipe log</span>`));
    const dataBadge = d.nonzero > 0 ? `<span class="badge red">${d.nonzero}/${d.samples} samples have data</span>` : `<span class="badge green">0/${d.samples} samples non-zero (clean)</span>`;
    const typeBadge = d.can_nvme ? `<span class="badge teal">NVMe Purge + NIST Fallback</span>` : (d.can_sata_purge ? `<span class="badge teal">SATA Sanitize Purge + NIST Fallback</span>` : `<span class="badge amber">NIST 800-88 Clear (Zero + Verify)</span>`);
    const usbBadge = (d.usb_speed_mbps && d.usb_speed_mbps <= 480)
      ? `<span class="badge red">USB 2.0 (${d.usb_speed_mbps}M) — use blue USB 3.0 port</span>`
      : (d.usb_speed_mbps >= 5000 ? `<span class="badge teal">USB 3 (${Math.round(d.usb_speed_mbps/1000)} Gbps)</span>` : '');
    let banner = '';
    if(d.destroy_recommended){
      banner = `<div class="alert err" style="padding:12px 14px">
        <div style="font-size:16px;font-weight:800;margin-bottom:4px">PHYSICAL DESTRUCTION REQUIRED (NIST 800-88 Rev. 1)</div>
        <div style="font-size:13px;line-height:1.4">
          Failed <b>${d.fail_streak} consecutive wipe attempts</b> and cannot be verified sanitized.
          Remove drive, tag <b>FAILED WIPE — DESTROY</b>, and route for physical media destruction.
          ${d.destroy_logged ? '<br><b style="color:var(--ok-fg)">✓ Logged in wipe-log.csv for physical destruction — safe to remove.</b>' : ''}
        </div>
      </div>`;
    } else if(s.phase === 'done'){
      banner = `<div class="alert ok"><b>WIPED &amp; VERIFIED:</b> ${esc(s.step)}</div>`;
    } else if(s.phase === 'error'){
      const rem = Math.max(0, (d.destroy_threshold || 3) - (d.fail_streak || 0));
      const warn = rem === 1 ? ' — 1 more failure will flag this drive for physical destruction.' : '';
      banner = `<div class="alert err"><b>ERROR:</b> ${esc(s.error)}${warn}</div>`;
    } else if(d.fail_streak === (d.destroy_threshold || 3) - 1){
      banner = `<div class="alert warn"><b>WARNING:</b> ${d.fail_streak} consecutive wipe failures — 1 more failure will flag this drive for physical destruction.</div>`;
    }

    const armed = (wipeArmedSerial === d.serial);
    let btnHtml = '';
    if(armed){
      btnHtml = `<div class="row" style="margin-top:12px">
           <button class="btn danger big" style="flex:2" onclick="doWipe('${esc(d.serial)}', ${wipeArmedMode==='killdisk'})">CONFIRM ${wipeArmedMode==='killdisk'?'OVERWRITE':'ERASE'} ${esc(d.serial)} [Enter]</button>
           <button class="btn big" style="flex:1" onclick="wipeArmedSerial=null;pollDock()">Cancel [Esc]</button>
         </div>`;
    } else if(d.destroy_recommended){
      btnHtml = `<div class="row" style="margin-top:12px">
           <button class="btn danger big" style="flex:2" ${d.destroy_logged?'disabled':''} onclick="flagDestroy('${esc(d.serial)}')">${d.destroy_logged ? 'LOGGED FOR PHYSICAL DESTRUCTION ✓' : 'LOG FOR PHYSICAL DESTRUCTION'}</button>
           <button class="btn big" style="flex:1" ${d.can_erase?'':'disabled'} onclick="wipeArmedSerial='${esc(d.serial)}';wipeArmedMode='auto';pollDock()">Retry Wipe</button>
         </div>`;
    } else {
      btnHtml = `<div class="row" style="margin-top:12px">
           <button class="btn amber big" style="flex:2" ${d.can_erase?'':'disabled'} onclick="wipeArmedSerial='${esc(d.serial)}';wipeArmedMode='auto';pollDock()">WIPE DRIVE (${d.can_purge?'Firmware Purge':'NIST 800-88 Overwrite'}) [Enter]</button>
           ${d.can_purge && d.can_killdisk ? `<button class="btn big" style="flex:1" onclick="wipeArmedSerial='${esc(d.serial)}';wipeArmedMode='killdisk';pollDock()">Force Overwrite</button>` : ''}
         </div>`;
    }

    body.innerHTML = banner + `
      <div class="row" style="margin-bottom:10px">${prevBadge} ${dataBadge} ${typeBadge} ${usbBadge}</div>
      <div class="kv">
        <div class="k">Model</div><div class="v">${esc(d.model)}</div>
        <div class="k">Serial</div><div class="v" style="color:var(--amber);font-size:18px">${esc(d.serial)}</div>
        <div class="k">Capacity</div><div class="v">${d.size_gb} GB (FW ${esc(d.firmware||'-')})</div>
        <div class="k">Erase Plan</div><div class="v">${esc(d.erase_plan)}</div>
        <div class="k">Health</div><div class="v">${d.percent_used!==''?d.percent_used+'% used':'n/a'} · ${d.power_on_hours!==''?d.power_on_hours+' hrs':'n/a'}</div>
      </div>` + btnHtml;
  } catch(e){}
}

async function doWipe(serial, forceKilldisk){
  wipeArmedSerial = null;
  try {
    await api('/api/dock/wipe', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({serial, force_killdisk: !!forceKilldisk})});
    pollDock();
  } catch(e){ alert('Wipe failed: ' + e.message); }
}

async function flagDestroy(serial){
  try {
    await api('/api/dock/flag-destroy', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({serial})});
    pollDock(true);
    loadLog();
  } catch(e){ alert('Flag failed: ' + e.message); }
}

async function cancelDockWipe(){
  try {
    await api('/api/dock/cancel', {method:'POST'});
    pollDock(true);
  } catch(e){ alert('Cancel failed: ' + e.message); }
}

document.addEventListener('keydown', e => {
  const osk = document.getElementById('osk');
  if(osk && osk.classList.contains('show')){
    if(e.key === 'Escape'){ closeOsk(); return; }
    if(!e.ctrlKey && !e.altKey && !e.metaKey && (e.key.length === 1 || e.key === 'Backspace' || e.key === 'Enter' || e.key === 'Tab')){
      closeOsk();
    }
  }
  if(e.repeat) return;
  const tag = (e.target && e.target.tagName || '').toUpperCase();
  if(tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
  if(e.key === 'Escape' && pcCountdownTimer){
    e.preventDefault();
    cancelPcCountdown();
    return;
  }
  const pcTab = document.getElementById('tab-pc');
  if(e.key === 'Escape' && pcTab && pcTab.classList.contains('active') && lastJobRunning && lastJobKind === 'pcwipe'){
    e.preventDefault();
    cancelPcWipe();
    return;
  }
  const dockTab = document.getElementById('tab-dock');
  if(!dockTab || !dockTab.classList.contains('active')) return;
  if(e.key === 'Escape'){
    if(wipeArmedSerial){
      e.preventDefault();
      wipeArmedSerial = null;
      pollDock();
    } else if(lastDockState && lastDockState.phase === 'wiping'){
      e.preventDefault();
      cancelDockWipe();
    }
    return;
  }
  if(e.key === 'Enter'){
    const d = lastDockState && lastDockState.drive;
    if(!lastDockState || lastDockState.phase === 'wiping' || !d || !d.can_erase) return;
    e.preventDefault();
    if(wipeArmedSerial === d.serial){
      doWipe(d.serial, wipeArmedMode === 'killdisk');
    } else if(!d.destroy_recommended){
      wipeArmedSerial = d.serial;
      wipeArmedMode = 'auto';
      pollDock();
    }
  }
});

async function loadLog(){
  try {
    const rows = await api('/api/dock/log');
    const full = rows.map(r => `<tr>
      <td>${esc(r.timestamp_utc)}</td><td>${esc(r.host_model)}</td><td>${esc(r.drive_model)}</td><td><b>${esc(r.drive_serial)}</b></td>
      <td>${(Number(r.size_bytes||0)/1e9).toFixed(0)}</td><td>${esc(r.technique)}</td><td>${esc(r.duration_s)}s</td>
      <td>${esc(r.nonzero_before)}→${esc(r.nonzero_after)}</td>
      <td><span class="badge ${r.result.startsWith('success')?'green':'red'}">${esc(r.result)}</span></td></tr>`).join('');
    document.getElementById('full-log').innerHTML = full || '<tr><td colspan="9">No wipes logged yet.</td></tr>';
  } catch(e){}
}

// --- BUILD STICK ---
function renderDisks(){
  const el = document.getElementById('disk-list');
  el.innerHTML = disksCache.map(d => {
    const cls = d.eligible ? (selectedDisk===d.path?'disk-item selected':'disk-item') : 'disk-item locked';
    let badge;
    if (!d.eligible) {
      badge = `<span class="badge red">${esc(d.reason)}</span>`;
    } else if (d.is_wipebench) {
      if (d.linux_up_to_date) {
        badge = `<span class="badge green">UP TO DATE (v${esc(d.stick_version)})</span>`;
      } else if (d.stick_version) {
        badge = `<span class="badge amber">UPDATE: v${esc(d.stick_version)} → v${esc(d.kiosk_version)}</span>`;
      } else {
        badge = '<span class="badge teal">EXISTING WIPEBENCH</span>';
      }
    } else {
      badge = '<span class="badge green">ELIGIBLE USB</span>';
    }
    const hasWear = (d.percent_used !== null && d.percent_used !== undefined);
    let healthBadge = '';
    if (hasWear) {
      const hCls = d.percent_used >= 90 ? 'red' : (d.percent_used >= 70 ? 'amber' : 'green');
      const hrs = (d.power_on_hours !== null && d.power_on_hours !== undefined) ? ` · ${Number(d.power_on_hours).toLocaleString()} hrs` : '';
      const tmp = (d.temperature_c !== null && d.temperature_c !== undefined) ? ` · ${d.temperature_c}°C` : '';
      healthBadge = `<span class="badge ${hCls}">${d.percent_used}% used${hrs}${tmp}</span>`;
    }
    const titleModel = d.nvme_model || d.model || d.vendor || 'USB Disk';
    const bridgeNote = (d.nvme_model && d.model && d.nvme_model !== d.model) ? ` · Bridge: ${d.model}` : '';
    const snNote = d.nvme_serial ? ` · SN ${d.nvme_serial}` : '';
    let stickChips = '';
    if (d.eligible && d.is_wipebench) {
      const chips = [];
      if (d.stick_brand) {
        chips.push(`<span class="badge teal">Brand: ${esc(d.stick_brand)}</span>`);
      } else {
        chips.push(`<span class="badge" style="opacity:.75">Brand: Generic</span>`);
      }
      const wifis = d.stick_wifi || [];
      if (wifis.length) {
        const wLbl = wifis.slice(0, 2).join(', ') + (wifis.length > 2 ? ` +${wifis.length - 2}` : '');
        chips.push(`<span class="badge teal">Wi-Fi: ${esc(wLbl)}</span>`);
      } else {
        chips.push(`<span class="badge" style="opacity:.75">Wi-Fi: none</span>`);
      }
      if (d.stick_has_custom) {
        chips.push(`<span class="badge amber">Custom: ${esc(d.stick_custom_name || 'CustomJohn')}</span>`);
      }
      if (d.stick_has_wim) {
        chips.push(`<span class="badge green">Win11 WIM</span>`);
      } else {
        chips.push(`<span class="badge" style="opacity:.75">No WIM</span>`);
      }
      if (d.stick_driver_packs !== null && d.stick_driver_packs !== undefined && d.stick_driver_packs > 0) {
        chips.push(`<span class="badge green">${d.stick_driver_packs} driver packs</span>`);
      } else if (d.stick_generic_only) {
        chips.push(`<span class="badge teal">Generic drivers</span>`);
      }
      stickChips = `<div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:6px">${chips.join('')}</div>`;
    }
    return `<div class="${cls}" onclick="${d.eligible?`selectDisk('${esc(d.path)}')`:''}">
      <div style="min-width:0">
        <div style="font-weight:800;font-size:16px">${esc(d.path)} — ${esc(titleModel)} (${d.size_gb} GB)</div>
        <div style="color:var(--muted);font-size:13px">Bus: ${esc(d.tran)}${esc(bridgeNote)}${d.usb_id?' · USB '+esc(d.usb_id):''}${esc(snNote)}${d.labels.length?' · Labels: '+esc(d.labels.join(', ')):''}</div>
        ${stickChips}
      </div>
      <div style="display:flex;flex-direction:column;align-items:flex-end;gap:4px;flex-shrink:0">
        ${badge}
        ${healthBadge}
      </div>
    </div>`;
  }).join('') || '<div class="empty">No disks detected.</div>';
}
async function loadDisks(force=false){
  const btn = document.getElementById('btn-refresh-disks');
  if (force && btn) { btn.disabled = true; btn.textContent = 'Refreshing…'; }
  try {
    const url = force ? `/api/build/disks?force=1&_t=${Date.now()}` : `/api/build/disks?_t=${Date.now()}`;
    disksCache = await api(url);
    renderDisks();
    if (force && btn) {
      btn.textContent = 'Refreshed ✓';
      setTimeout(() => { btn.textContent = 'Refresh Disks'; btn.disabled = false; }, 1200);
    }
  } catch(e){
    document.getElementById('disk-list').textContent = e.message;
    if (btn) { btn.textContent = 'Refresh Disks'; btn.disabled = false; }
  }
}
function selectDisk(p){ selectedDisk = p; renderDisks(); }
function scrollToBuildLog(){
  const el = document.getElementById('card-build-log');
  if(el) el.scrollIntoView({behavior:'smooth', block:'start'});
}
let customEncrypted = false;
let _cpResolve = null;
let _cpPayloadId = '';
let customPayloads = [];

function promptCustomPassphrase(payloadId){
  _cpPayloadId = payloadId || '';
  return new Promise(resolve => {
    _cpResolve = resolve;
    const modal = document.getElementById('custom-pass-modal');
    const inp = document.getElementById('cp-pass');
    const err = document.getElementById('cp-err');
    inp.value = '';
    inp.classList.add('secret-masked');
    const sb = document.getElementById('cp-show-btn');
    if (sb) sb.textContent = 'Show';
    err.innerHTML = '';
    document.getElementById('cp-ok').disabled = false;
    modal.style.display = 'flex';
    setTimeout(() => inp.focus(), 50);
  });
}
function cancelCustomPass(){
  document.getElementById('custom-pass-modal').style.display = 'none';
  document.getElementById('cp-pass').value = '';
  if (_cpResolve) { const r = _cpResolve; _cpResolve = null; r(null); }
}
async function submitCustomPass(){
  const inp = document.getElementById('cp-pass');
  const err = document.getElementById('cp-err');
  const okBtn = document.getElementById('cp-ok');
  const pw = inp.value || '';
  if (!pw) { err.innerHTML = '<span class="badge red">Passphrase required.</span>'; return; }
  okBtn.disabled = true;
  err.innerHTML = '<span class="badge amber">Verifying passphrase…</span>';
  try {
    await api('/api/build/verify-custom', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({passphrase: pw, payload_id: _cpPayloadId})});
    document.getElementById('custom-pass-modal').style.display = 'none';
    inp.value = '';
    if (_cpResolve) { const r = _cpResolve; _cpResolve = null; r(pw); }
  } catch(e) {
    err.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
    okBtn.disabled = false;
    inp.focus();
  }
}
document.addEventListener('keydown', e => {
  const modal = document.getElementById('custom-pass-modal');
  if (modal && modal.style.display === 'flex') {
    if (e.key === 'Escape') { e.preventDefault(); cancelCustomPass(); }
    else if (e.key === 'Enter') { e.preventDefault(); submitCustomPass(); }
    return;
  }
  const swmod = document.getElementById('stick-wifi-modal');
  if (swmod && swmod.style.display === 'flex' && e.key === 'Escape') {
    e.preventDefault(); closeStickWifiModal();
    return;
  }
  const bmod = document.getElementById('custom-builder-modal');
  if (bmod && bmod.style.display === 'flex' && e.key === 'Escape') {
    e.preventDefault(); closeCustomBuilder();
  }
});

let stickWifiCache = {networks: [], count: 0};
let _stickWifiTouched = false;

function updateStickWifiBuildUI(info){
  stickWifiCache = info || {networks: [], count: 0};
  const nets = stickWifiCache.networks || [];
  const cb = document.getElementById('b-incwifi');
  const lbl = document.getElementById('b-wifi-lbl');
  if (!cb || !lbl) return;
  if (nets.length > 0) {
    const names = nets.map(n => n.ssid).slice(0, 3).join(', ') + (nets.length > 3 ? ` +${nets.length - 3}` : '');
    lbl.textContent = `Include Boot Stick Wi-Fi (${names})`;
    cb.disabled = false;
    if (!_stickWifiTouched) cb.checked = true;
  } else {
    lbl.textContent = 'Include Boot Stick Wi-Fi (none configured)';
    cb.checked = false;
    cb.disabled = true;
  }
}
function openStickWifiModal(){
  document.getElementById('sw-msg').innerHTML = '';
  document.getElementById('sw-import-msg').innerHTML = '';
  document.getElementById('sw-ssid').value = '';
  document.getElementById('sw-psk').value = '';
  document.getElementById('stick-wifi-modal').style.display = 'flex';
  loadStickWifiConfig();
  loadHostWifiProfiles();
}
function closeStickWifiModal(){
  document.getElementById('stick-wifi-modal').style.display = 'none';
  document.getElementById('sw-psk').value = '';
}
function renderStickWifiList(){
  const el = document.getElementById('sw-saved-list');
  if (!el) return;
  const nets = stickWifiCache.networks || [];
  if (!nets.length) {
    el.innerHTML = '<span style="color:var(--muted);font-size:13px">No Boot Stick Wi-Fi networks configured yet.</span>';
    return;
  }
  el.innerHTML = nets.map(n => `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:7px 10px;background:var(--panel2);border:1px solid var(--border);border-radius:7px">
      <div>
        <span style="font-weight:700">${esc(n.ssid)}</span>
        <span class="badge ${n.has_psk ? 'teal' : 'amber'}" style="margin-left:6px">${n.has_psk ? esc((n.security || 'wpa2').toUpperCase()) : 'OPEN'}</span>
      </div>
      <button type="button" class="btn sm danger" data-ssid="${esc(n.ssid)}" onclick="removeStickWifi(this.dataset.ssid)">Remove</button>
    </div>`).join('');
}
async function loadStickWifiConfig(){
  try {
    const r = await api('/api/wifi/stick');
    updateStickWifiBuildUI(r);
    renderStickWifiList();
  } catch(e){
    const el = document.getElementById('sw-saved-list');
    if (el) el.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
  }
}
async function loadHostWifiProfiles(){
  const list = document.getElementById('sw-host-list');
  const hdr = document.getElementById('sw-host-hdr');
  if (!list) return;
  list.innerHTML = '<span style="color:var(--muted);font-size:13px">Loading saved Wi-Fi profiles…</span>';
  try {
    const r = await api('/api/wifi/host-profiles');
    if (hdr) {
      hdr.textContent = r.platform === 'windows'
        ? 'Copy Saved Windows Wi-Fi Profiles (1-Click Import)'
        : 'Copy Saved Linux Wi-Fi Profiles (1-Click Import)';
    }
    const profs = r.profiles || [];
    if (!profs.length) {
      list.innerHTML = r.platform === 'windows'
        ? '<span style="color:var(--muted);font-size:13px">No saved Wi-Fi profiles found on this PC (wired / no Wi-Fi adapter). Use <b>Import Windows .xml File(s)</b> or add manually below.</span>'
        : '<span style="color:var(--muted);font-size:13px">No saved Wi-Fi profiles found on this Linux host. Use <b>Import Windows .xml File(s)</b> or add manually below.</span>';
      updateHostWifiBtn();
      return;
    }
    const savedSet = new Set((stickWifiCache.networks || []).map(n => n.ssid.toLowerCase()));
    list.innerHTML = profs.map(p => {
      const already = savedSet.has(p.ssid.toLowerCase());
      return `<label class="chk" style="padding:6px 10px;font-size:13px"><input type="checkbox" class="sw-host-chk" value="${esc(p.ssid)}" onchange="updateHostWifiBtn()"> ${esc(p.ssid)}${already ? ' <span class="badge green" style="margin-left:4px">Saved</span>' : ''}</label>`;
    }).join('');
    updateHostWifiBtn();
  } catch(e){
    list.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
    updateHostWifiBtn();
  }
}
function updateHostWifiBtn(){
  const btn = document.getElementById('sw-btn-import');
  if (!btn) return;
  const n = document.querySelectorAll('.sw-host-chk:checked').length;
  btn.disabled = n === 0;
  btn.textContent = n > 0 ? `Import Selected Wi-Fi (${n})` : 'Import Selected Wi-Fi';
}
async function importSelectedHostWifi(){
  const ssids = Array.from(document.querySelectorAll('.sw-host-chk:checked')).map(c => c.value);
  const msg = document.getElementById('sw-import-msg');
  if (!ssids.length) return;
  msg.innerHTML = '<span class="badge amber">Importing…</span>';
  try {
    const r = await api('/api/wifi/import-host', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ssids})});
    _stickWifiTouched = false;
    updateStickWifiBuildUI(r);
    renderStickWifiList();
    loadHostWifiProfiles();
    const okN = (r.imported || []).length;
    const errs = r.errors || [];
    if (errs.length) {
      msg.innerHTML = `<span class="badge amber">Imported ${okN}; skipped: ${esc(errs.join('; '))}</span>`;
    } else {
      msg.innerHTML = `<span class="badge green">Imported ${okN} network${okN===1?'':'s'} ✓</span>`;
    }
  } catch(e){
    msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
  }
}
async function importWindowsWifiXmlFiles(inp){
  const files = Array.from((inp && inp.files) || []);
  if (!files.length) return;
  const msg = document.getElementById('sw-import-msg');
  msg.innerHTML = '<span class="badge amber">Importing Windows Wi-Fi XML…</span>';
  try {
    const payload = [];
    for (const f of files) {
      const xml = await f.text();
      payload.push({filename: f.name, xml});
    }
    const r = await api('/api/wifi/import-xml', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({files: payload})});
    _stickWifiTouched = false;
    updateStickWifiBuildUI(r);
    renderStickWifiList();
    loadHostWifiProfiles();
    const okN = (r.imported || []).length;
    const errs = r.errors || [];
    if (errs.length) {
      msg.innerHTML = `<span class="badge amber">Imported ${okN}; skipped: ${esc(errs.join('; '))}</span>`;
    } else {
      msg.innerHTML = `<span class="badge green">Imported ${okN} XML profile${okN===1?'':'s'} ✓</span>`;
    }
  } catch(e){
    msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
  }
  inp.value = '';
}
async function addManualStickWifi(){
  const ssid = (document.getElementById('sw-ssid').value || '').trim();
  const psk = document.getElementById('sw-psk').value || '';
  const msg = document.getElementById('sw-msg');
  if (!ssid) { msg.innerHTML = '<span class="badge red">SSID is required.</span>'; return; }
  msg.innerHTML = '<span class="badge amber">Saving…</span>';
  try {
    const r = await api('/api/wifi/stick/add', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ssid, psk})});
    _stickWifiTouched = false;
    updateStickWifiBuildUI(r);
    renderStickWifiList();
    loadHostWifiProfiles();
    document.getElementById('sw-ssid').value = '';
    document.getElementById('sw-psk').value = '';
    msg.innerHTML = `<span class="badge green">Saved ${esc(ssid)} ✓</span>`;
  } catch(e){
    msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
  }
}
async function removeStickWifi(ssid){
  if (!ssid) return;
  try {
    const r = await api('/api/wifi/stick/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ssid})});
    updateStickWifiBuildUI(r);
    renderStickWifiList();
    loadHostWifiProfiles();
  } catch(e){ alert(e.message); }
}
async function loadCustomHostWifiPicker(){
  const sel = document.getElementById('cb-host-wifi-pick');
  const msg = document.getElementById('cb-host-wifi-msg');
  if (!sel) return;
  if (msg) msg.textContent = '';
  try {
    const r = await api('/api/wifi/host-profiles');
    const profs = r.profiles || [];
    const label = r.platform === 'windows' ? 'Windows Wi-Fi' : 'Host Wi-Fi';
    sel.innerHTML = `<option value="">-- Copy from saved ${label} (${profs.length}) --</option>` +
      profs.map(p => `<option value="${esc(p.ssid)}">${esc(p.ssid)}</option>`).join('');
  } catch(e){
    sel.innerHTML = '<option value="">-- Host Wi-Fi unavailable --</option>';
  }
}
async function fillCustomWifiFromHost(sel){
  const ssid = sel ? sel.value : '';
  const msg = document.getElementById('cb-host-wifi-msg');
  if (!ssid) return;
  if (msg) msg.innerHTML = '<span class="badge amber">Reading…</span>';
  try {
    const r = await api('/api/wifi/host-profile', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ssid})});
    document.getElementById('cb-wifi-ssid').value = r.ssid || ssid;
    document.getElementById('cb-wifi-pass').value = r.psk || '';
    if (msg) msg.innerHTML = `<span class="badge green">Copied ${esc(r.ssid || ssid)} ✓</span>`;
  } catch(e){
    if (msg) msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
  }
  sel.value = '';
}

function syncSkipPayloadState(){
  const bsel = document.getElementById('b-custom-select');
  const cb = document.getElementById('b-skippay');
  const wrap = document.getElementById('b-skippay-wrap');
  if (!cb) return;
  const hasCustom = !!(bsel && bsel.value);
  if (hasCustom) {
    cb.checked = false;
    cb.disabled = true;
    if (wrap) {
      wrap.style.opacity = '0.5';
      wrap.title = 'Disabled while a Custom Payload is selected (set Drivers Included = Skip Drivers for a light stick with Custom Payload)';
    }
  } else {
    cb.disabled = false;
    if (wrap) {
      wrap.style.opacity = '';
      wrap.title = '';
    }
  }
}

function populateCustomPayloadSelects(){
  const bsel = document.getElementById('b-custom-select');
  if (bsel) {
    const prev = bsel.value;
    bsel.innerHTML = '<option value="">None (Standard clean Windows 11)</option>' +
      customPayloads.map(p => {
        const sz = p.size_kb >= 1024 ? (p.size_kb/1024).toFixed(1) + ' MB' : (p.size_kb ? p.size_kb + ' KB' : '');
        const lock = p.encrypted ? '[AES-256] ' : '';
        return `<option value="${esc(p.id)}">${lock}${esc(p.name)}${sz ? ' (' + sz + ')' : ''}</option>`;
      }).join('');
    if (Array.from(bsel.options).some(o => o.value === prev)) bsel.value = prev;
  }
  syncSkipPayloadState();
  const esel = document.getElementById('cb-edit-select');
  if (esel) {
    const prevE = esel.value;
    esel.innerHTML = '<option value="">+ Create New Payload</option>' +
      customPayloads.filter(p => p.encrypted).map(p => `<option value="${esc(p.id)}">${esc(p.name)} (${esc(p.filename)})</option>`).join('');
    if (Array.from(esel.options).some(o => o.value === prevE)) esel.value = prevE;
    onCbEditPick();
  }
}
let _cbUnlockedId = '';
let _cbUnlockedPass = '';
let _cbPreservedExtras = [];

function updateCbExtrasBox(){
  const box = document.getElementById('cb-extras-box');
  const lbl = document.getElementById('cb-extras-lbl');
  const chk = document.getElementById('cb-keep-extras');
  if (!box || !lbl) return;
  if (_cbPreservedExtras && _cbPreservedExtras.length) {
    const desc = _cbPreservedExtras.map(e => `${e.name} (${e.mb} MB)`).join(', ');
    lbl.textContent = `Keep extra files in archive: ${desc}`;
    if (chk) chk.checked = true;
    box.style.display = 'block';
  } else {
    box.style.display = 'none';
  }
}
function onCbEditPick(){
  const esel = document.getElementById('cb-edit-select');
  const pid = esel ? esel.value : '';
  const bl = document.getElementById('cb-btn-load');
  const bd = document.getElementById('cb-btn-del');
  if (bl) bl.disabled = !pid;
  if (bd) bd.disabled = !pid;
  if (!pid) { _cbUnlockedId = ''; _cbUnlockedPass = ''; _cbPreservedExtras = []; updateCbExtrasBox(); }
}
function openCustomBuilder(){
  _cbUnlockedId = '';
  _cbUnlockedPass = '';
  _cbPreservedExtras = [];
  updateCbExtrasBox();
  document.getElementById('cb-msg').innerHTML = '';
  document.getElementById('cb-enc-p1').value = '';
  document.getElementById('cb-enc-p2').value = '';
  populateCustomPayloadSelects();
  const bsel = document.getElementById('b-custom-select');
  const esel = document.getElementById('cb-edit-select');
  if (bsel && esel && bsel.value && Array.from(esel.options).some(o => o.value === bsel.value)) {
    esel.value = bsel.value;
    onCbEditPick();
  }
  document.getElementById('custom-builder-modal').style.display = 'flex';
  loadCustomUsbList();
  loadCustomHostWifiPicker();
}
function closeCustomBuilder(){
  _cbUnlockedId = '';
  _cbUnlockedPass = '';
  _cbPreservedExtras = [];
  document.getElementById('custom-builder-modal').style.display = 'none';
  document.getElementById('cb-enc-p1').value = '';
  document.getElementById('cb-enc-p2').value = '';
}
async function loadExistingCustom(){
  const pid = (document.getElementById('cb-edit-select') || {}).value || 'default';
  const pw = await promptCustomPassphrase(pid);
  if (pw === null) return;
  const msg = document.getElementById('cb-msg');
  msg.innerHTML = '<span class="badge amber">Unlocking &amp; reading sealed payload (large driver archives may take a few seconds)…</span>';
  try {
    const r = await api('/api/custom/load', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({passphrase: pw, payload_id: pid})});
    const m = r.meta || {};
    _cbUnlockedId = pid;
    _cbUnlockedPass = pw;
    _cbPreservedExtras = r.preserved_extras || m.preserved_extras || [];
    updateCbExtrasBox();
    document.getElementById('cb-name').value = m.payload_name || (pid === 'default' ? 'Default Custom Payload' : pid);
    document.getElementById('cb-wifi-ssid').value = m.wifi_ssid || '';
    document.getElementById('cb-wifi-pass').value = m.wifi_pass || '';
    document.getElementById('cb-script-url').value = m.script_url || '';
    document.getElementById('cb-user').value = m.local_user || '';
    document.getElementById('cb-user-pass').value = m.local_pass || '';
    document.getElementById('cb-cname').value = m.computer_name || '';
    document.getElementById('cb-tz').value = m.timezone || 'Eastern Standard Time';
    document.getElementById('cb-skip-oobe').checked = m.skip_oobe !== false;
    const sshOn = !!(m.install_openssh || m.ssh_pubkey);
    document.getElementById('cb-install-ssh').checked = sshOn;
    const qSsh = document.getElementById('cb-wg-openssh');
    if (qSsh) qSsh.checked = sshOn;
    const pw7 = document.getElementById('cb-install-pwsh7');
    if (pw7) pw7.checked = !!m.install_pwsh7;
    document.getElementById('cb-ssh-pub').value = m.ssh_pubkey || '';
    const pk = m.product_keys || {};
    document.getElementById('cb-key-pro').value = pk.pro || '';
    document.getElementById('cb-key-prows').value = pk.pro_ws || '';
    document.getElementById('cb-key-home').value = pk.home || '';
    document.getElementById('cb-key-ent').value = pk.enterprise || '';
    document.getElementById('cb-key-edu').value = pk.education || '';
    document.getElementById('cb-custom-ps').value = m.custom_ps || '';
    const wset = new Set(m.winget_apps || []);
    const boxVals = new Set();
    document.querySelectorAll('.cb-wg').forEach(el => { el.checked = wset.has(el.value); boxVals.add(el.value); });
    const extras = (m.winget_apps || []).filter(x => !boxVals.has(x));
    document.getElementById('cb-wg-extra').value = m.extra_winget_apps || extras.join(', ');
    document.getElementById('cb-enc-p1').value = pw;
    document.getElementById('cb-enc-p2').value = pw;
    const extraTxt = _cbPreservedExtras.length
      ? ` · Preserving extra files on save: ${_cbPreservedExtras.map(e => `${e.name} (${e.mb} MB)`).join(', ')}`
      : '';
    const modeLbl = r.imported_legacy ? 'Imported existing CustomJohn archive' : 'Loaded';
    msg.innerHTML = `<span class="badge green">${modeLbl} "${esc(document.getElementById('cb-name').value)}"${esc(extraTxt)}. Edit &amp; click Encrypt &amp; Save to update.</span>`;
  } catch(e) {
    msg.innerHTML = `<span class="badge amber">${esc(e.message)}</span>`;
  }
}
async function deleteSelectedCustom(){
  const pid = (document.getElementById('cb-edit-select') || {}).value || '';
  if (!pid) return;
  if (!confirm(`Permanently delete encrypted custom payload "${pid}" from this Kiosk?`)) return;
  const msg = document.getElementById('cb-msg');
  try {
    await api('/api/custom/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({payload_id: pid})});
    msg.innerHTML = `<span class="badge green">Deleted custom payload "${esc(pid)}".</span>`;
    await loadSys();
    populateCustomPayloadSelects();
  } catch(e) { msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`; }
}
async function saveCustomPayload(){
  const msg = document.getElementById('cb-msg');
  const btn = document.getElementById('cb-save-btn');
  const p1 = document.getElementById('cb-enc-p1').value || '';
  const p2 = document.getElementById('cb-enc-p2').value || '';
  if (p1.length < 4) { msg.innerHTML = '<span class="badge red">Passphrase must be at least 4 characters.</span>'; return; }
  if (p1 !== p2) { msg.innerHTML = '<span class="badge red">Passphrases do not match.</span>'; return; }
  const payload_name = (document.getElementById('cb-name').value || '').trim() || 'Default';
  const winget_apps = Array.from(document.querySelectorAll('.cb-wg:checked')).map(el => el.value);
  const cfg = {
    payload_name,
    wifi_ssid: document.getElementById('cb-wifi-ssid').value.trim(),
    wifi_pass: document.getElementById('cb-wifi-pass').value,
    script_url: document.getElementById('cb-script-url').value.trim(),
    winget_apps,
    extra_winget_apps: (document.getElementById('cb-wg-extra').value || '').trim(),
    local_user: document.getElementById('cb-user').value.trim(),
    local_pass: document.getElementById('cb-user-pass').value,
    computer_name: document.getElementById('cb-cname').value.trim(),
    timezone: document.getElementById('cb-tz').value,
    skip_oobe: document.getElementById('cb-skip-oobe').checked,
    install_pwsh7: !!(document.getElementById('cb-install-pwsh7') && document.getElementById('cb-install-pwsh7').checked),
    install_openssh: document.getElementById('cb-install-ssh').checked,
    ssh_pubkey: document.getElementById('cb-ssh-pub').value.trim(),
    product_keys: {
      pro: document.getElementById('cb-key-pro').value.trim(),
      pro_ws: document.getElementById('cb-key-prows').value.trim(),
      home: document.getElementById('cb-key-home').value.trim(),
      enterprise: document.getElementById('cb-key-ent').value.trim(),
      education: document.getElementById('cb-key-edu').value.trim(),
    },
    custom_ps: document.getElementById('cb-custom-ps').value,
    preserved_extras: _cbPreservedExtras,
  };
  const keepExtras = !document.getElementById('cb-keep-extras') || document.getElementById('cb-keep-extras').checked;
  const rawSlug = payload_name.toLowerCase().replace(/[^a-z0-9\-_]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 48);
  const targetSlug = (!rawSlug || rawSlug === 'default' || rawSlug === 'default-custom-payload') ? 'default' : rawSlug;
  const renamingFrom = (_cbUnlockedId && _cbUnlockedId !== targetSlug) ? _cbUnlockedId : '';
  const exists = customPayloads.some(p => p.id === targetSlug);
  if (exists && targetSlug !== _cbUnlockedId && !confirm(`Overwrite existing encrypted custom payload "${payload_name}"?`)) return;
  if (exists && targetSlug === _cbUnlockedId && !confirm(`Save updates to encrypted custom payload "${payload_name}"?`)) return;
  btn.disabled = true;
  msg.innerHTML = (_cbPreservedExtras.length && keepExtras)
    ? '<span class="badge amber">Encrypting &amp; preserving extra files (AES-256 — large archives may take a moment)…</span>'
    : '<span class="badge amber">Encrypting custom payload (AES-256)…</span>';
  try {
    const r = await api('/api/custom/build', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        cfg,
        passphrase: p1,
        payload_name,
        preserve_from_id: _cbUnlockedId,
        preserve_passphrase: _cbUnlockedPass,
        rename_from_id: renamingFrom,
        keep_extras: keepExtras,
      }),
    });
    const szLbl = (r.size_mb && r.size_mb >= 1) ? `${r.size_mb} MB` : `${r.size_kb} KB`;
    const presLbl = r.preserved_files ? ` · preserved ${r.preserved_files} extra file(s) (${r.preserved_mb} MB)` : '';
    const renLbl = r.renamed_from ? ` (renamed from ${r.renamed_from})` : '';
    msg.innerHTML = `<span class="badge green">Sealed "${esc(r.payload_name)}"${esc(renLbl)} (${szLbl}${presLbl}) — available in Custom Payload dropdown!</span>`;
    const nextId = r.payload_id || _cbUnlockedId;
    const nextExtras = keepExtras ? _cbPreservedExtras : [];
    await loadSys();
    populateCustomPayloadSelects();
    const esel = document.getElementById('cb-edit-select');
    const bsel = document.getElementById('b-custom-select');
    if (esel && nextId && Array.from(esel.options).some(o => o.value === nextId)) { esel.value = nextId; onCbEditPick(); }
    if (bsel && nextId && Array.from(bsel.options).some(o => o.value === nextId)) { bsel.value = nextId; }
    _cbUnlockedId = nextId;
    _cbUnlockedPass = p1;
    _cbPreservedExtras = nextExtras;
    updateCbExtrasBox();
    setTimeout(() => { btn.disabled = false; }, 600);
  } catch(e) {
    msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
    btn.disabled = false;
  }
}
async function loadCustomUsbList(){
  const el = document.getElementById('cb-usb-list');
  try {
    const list = await api('/api/export/usb');
    if (!list.length) {
      el.innerHTML = '<span style="color:var(--muted)">No removable FAT32/exFAT/NTFS USB drive plugged in.</span>';
      return;
    }
    el.innerHTML = list.map(u => `<div class="row" style="justify-content:space-between;padding:6px 8px;background:var(--panel2);border-radius:8px;margin-bottom:6px">
      <span><b>${esc(u.label)}</b> (${esc(u.path)} · ${u.size_gb} GB ${esc(u.fstype.toUpperCase())})</span>
      <div class="row" style="gap:6px">
        ${customEncrypted ? `<button type="button" class="btn sm" onclick="customUsbAction('export','${esc(u.path)}')">Export .enc</button>` : ''}
        <button type="button" class="btn sm primary" onclick="customUsbAction('import','${esc(u.path)}')">Import .enc</button>
      </div>
    </div>`).join('');
  } catch(e) { el.textContent = e.message; }
}
async function customUsbAction(dir, part){
  const msg = document.getElementById('cb-msg');
  msg.innerHTML = `<span class="badge amber">${dir === 'export' ? 'Exporting' : 'Importing'} CustomPayload.tar.gz.enc…</span>`;
  try {
    const r = await api('/api/custom/' + dir + '-usb', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({part})});
    msg.innerHTML = `<span class="badge green">${dir === 'export' ? 'Exported' : 'Imported'} CustomPayload.tar.gz.enc (${r.size_mb} MB) — USB unmounted &amp; safe to unplug!</span>`;
    if (dir === 'import') { loadSys(); document.getElementById('cb-load-row').style.display = 'flex'; }
  } catch(e) {
    msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
  }
}

async function confirmBuild(){
  if(!selectedDisk) return alert('Select an eligible USB disk first.');
  const d = disksCache.find(x=>x.path===selectedDisk);
  const variant = document.getElementById('b-variant').value;
  const drivers = document.getElementById('b-drivers').value;
  const customId = (document.getElementById('b-custom-select') || {}).value || '';
  const custom = !!customId;
  const cpObj = customPayloads.find(x => x.id === customId);
  const brandProfile = (document.getElementById('b-brand-select') || {}).value || '';
  const bpObj = brandProfiles.find(x => x.id === brandProfile);
  const skippay = document.getElementById('b-skippay').checked;
  const incWifi = !!(document.getElementById('b-incwifi') && document.getElementById('b-incwifi').checked && (stickWifiCache.count || 0) > 0);
  let customPass = '';
  if (custom && !skippay && (!cpObj || cpObj.encrypted)) {
    const pw = await promptCustomPassphrase(customId);
    if (pw === null) return;
    customPass = pw;
  }
  const cpLbl = custom ? `, +Custom:${cpObj ? cpObj.name : customId}` : '';
  const bpLbl = brandProfile ? `, +Brand:${bpObj ? bpObj.name : brandProfile}` : '';
  const wifiLbl = incWifi ? `, +WiFi:${stickWifiCache.count}` : '';
  if(!confirm(`ERASE ALL DATA on ${d.path} (${d.model} ${d.size_gb} GB) and build WipeBench (${variant}, drivers=${drivers}${cpLbl}${bpLbl}${wifiLbl})?`)) return;
  try {
    await api('/api/build/start', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({dev:selectedDisk, variant, drivers_mode:drivers, include_custom:custom, custom_payload:customId, custom_passphrase:customPass, skip_payload:skippay, apply_brand:!!brandProfile, brand_profile:brandProfile, include_wifi:incWifi})});
    pollJob();
    scrollToBuildLog();
  } catch(e){ alert(e.message); }
}
async function confirmUpgrade(){
  if(!selectedDisk) return alert('Select an existing WipeBench USB stick first.');
  const d = disksCache.find(x=>x.path===selectedDisk);
  const variant = document.getElementById('b-variant').value;
  const drivers = document.getElementById('b-drivers').value;
  const upgWim = document.getElementById('b-upgwim').checked;
  const incWifi = !!(document.getElementById('b-incwifi') && document.getElementById('b-incwifi').checked && (stickWifiCache.count || 0) > 0);
  const customId = (document.getElementById('b-custom-select') || {}).value || '';
  const custom = !!customId;
  const cpObj = customPayloads.find(x => x.id === customId);
  const brandProfile = (document.getElementById('b-brand-select') || {}).value || '';
  const bpObj = brandProfiles.find(x => x.id === brandProfile);
  let customPass = '';
  if (custom && (!cpObj || cpObj.encrypted)) {
    const pw = await promptCustomPassphrase(customId);
    if (pw === null) return;
    customPass = pw;
  }
  let chk = null;
  try {
    chk = await api('/api/build/check-stick', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({dev:selectedDisk, variant})});
  } catch(e) {
    return alert('Could not inspect stick: ' + e.message);
  }
  const cpLbl = custom ? `, +Custom:${cpObj ? cpObj.name : customId}` : '';
  const bpLbl = brandProfile ? `, +Brand:${bpObj ? bpObj.name : brandProfile}` : '';
  const wifiLbl = incWifi ? `, +WiFi:${stickWifiCache.count}` : '';
  let msg;
  if (chk && chk.up_to_date) {
    msg = `Stick ${d.path} (${d.model}) is ALREADY on the latest version (v${chk.stick_version} · build ${chk.stick_build}, ${variant}).\n\nClick OK to still sync P1/Tools/Kiosk/Drivers (${drivers}${cpLbl}${bpLbl}${wifiLbl}) — the 8 GiB Linux reflash will be skipped — or Cancel to skip.`;
  } else {
    const cur = (chk && chk.stick_version) ? `v${chk.stick_version} (${chk.stick_build})` : 'older / unknown';
    const lat = chk ? `v${chk.kiosk_version} (${chk.kiosk_build})` : 'latest';
    msg = `Update available on ${d.path} (${d.model}):\n  Stick: ${cur}\n  Kiosk: ${lat}\n\nUpgrade in-place? Updates EFI/GRUB + Linux (${variant}) + Tools + Kiosk + Drivers (${drivers}${cpLbl}${bpLbl}${wifiLbl}) while keeping Evidence/.`;
  }
  if(!confirm(msg)) return;
  try {
    await api('/api/build/upgrade', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({dev:selectedDisk, variant, drivers_mode:drivers, include_wim:upgWim, include_kiosk:true, include_custom:custom, custom_payload:customId, custom_passphrase:customPass, apply_brand:!!brandProfile, brand_profile:brandProfile, include_wifi:incWifi})});
    pollJob();
    scrollToBuildLog();
  } catch(e){ alert(e.message); }
}
async function confirmSync(){
  if(!selectedDisk) return alert('Select an existing WipeBench USB stick first.');
  const d = disksCache.find(x=>x.path===selectedDisk);
  const drivers = document.getElementById('b-drivers').value === 'generic' ? 'generic' : 'full';
  if(!confirm(`Mirror master Drivers (${drivers}) onto existing WipeBench stick ${d.path} (${d.model})?`)) return;
  try {
    await api('/api/build/sync', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({dev:selectedDisk, drivers_mode:drivers})});
    pollJob();
    scrollToBuildLog();
  } catch(e){ alert(e.message); }
}

async function loadWimInfo(){
  const el = document.getElementById('wim-info');
  try {
    const w = await api('/api/wim/info');
    if(!w.present){ el.innerHTML = '<span class="badge red">No install.wim found in master payload</span>'; return; }
    let okBadge = '';
    if (w.pro_index && w.pro_ws_index) {
      okBadge = `<span class="badge green">WIM Ready (Pro=Idx ${w.pro_index}, Pro WS=Idx ${w.pro_ws_index})</span>`;
    } else if (w.pro_index) {
      okBadge = `<span class="badge green">WIM Ready (Pro=Idx ${w.pro_index} · WS→Pro)</span>`;
    } else {
      okBadge = `<span class="badge red">Missing Windows 11 Pro in install.wim</span>`;
    }
    el.innerHTML = `<div class="row"><b>Build ${esc(w.build)}</b> · ${w.size_gb} GB · ${w.edition_count} editions · Updated ${esc(w.modified)} ${okBadge}</div>`;
  } catch(e){ el.textContent = e.message; }
}
async function checkMsWim(){
  const el = document.getElementById('wim-ms');
  el.innerHTML = '<span class="badge amber">Querying Microsoft Windows 11 catalog…</span>';
  try {
    const m = await api('/api/wim/check');
    el.innerHTML = `<span class="badge teal">Microsoft Official (${esc(m.channel)}): Build ${esc(m.build)} · ${m.size_gb} GB · ${esc(m.filename)}</span>`;
  } catch(e){ el.innerHTML = `<span class="badge red">${esc(e.message)}</span>`; }
}
async function downloadMsWim(){
  if(!confirm('Download the latest official Windows 11 Business Editions ESD from Microsoft CDN, verify SHA-1, and rebuild master install.wim (5=Pro, 9=Pro WS)? Previous WIM will be archived.')) return;
  try {
    await api('/api/wim/update', {method:'POST'});
    pollJob();
    scrollToBuildLog();
  } catch(e){ alert(e.message); }
}

let _lastLinuxRemoteTag = '';
async function loadLinuxStatus(checkRemote, justFinished){
  const el = document.getElementById('linux-info');
  const relEl = document.getElementById('linux-rel');
  const btnWsl = document.getElementById('btn-build-wsl');
  const btnDl = document.getElementById('btn-dl-linux');
  if(!el) return;
  try {
    const s = await api('/api/linux/status' + (checkRemote ? '?remote=1' : ''));
    const imgBadge = s.has_linux_img
      ? `<span class="badge green">linux-part.img ${s.linux_img_gb} GB</span>`
      : `<span class="badge red">linux-part.img missing</span>`;
    const efiBadge = s.has_efi
      ? `<span class="badge green">EFI GRUB OK</span>`
      : `<span class="badge amber">EFI missing</span>`;
    const verTxt = s.version ? `<b>v${esc(s.version)}</b>` : '<b>Local image</b>';
    const shaTxt = s.linux_sha256 ? ` · SHA ${esc(s.linux_sha256)}…` : '';
    const wslWarn = (s.is_windows && s.wsl_note)
      ? `<div style="margin-top:6px"><span class="badge amber" style="white-space:normal;text-align:left;line-height:1.35">${esc(s.wsl_note)}</span></div>`
      : '';
    el.innerHTML = `<div class="row">${verTxt} ${imgBadge} ${efiBadge}<span style="font-size:12px;color:var(--muted)">${shaTxt}</span></div>${wslWarn}`;
    if(btnWsl){
      if(s.is_windows){
        if (s.wsl_available) {
          btnWsl.textContent = 'Build via WSL2';
          btnWsl.title = 'Build a fresh clean Debian 13 WipeBench image locally inside WSL2';
        } else if (s.wsl_virt_disabled) {
          btnWsl.textContent = 'WSL2 Needs BIOS Virt';
          btnWsl.title = 'Enable AMD SVM Mode or Intel VT-x in UEFI/BIOS and reboot, or use Download Latest';
        } else if (s.wsl_installed && s.wsl_reboot_pending) {
          btnWsl.textContent = 'WSL2 Needs Reboot';
          btnWsl.title = 'Reboot Windows to finish WSL2 setup, or use Download Latest';
        } else if (s.wsl_installed) {
          btnWsl.textContent = 'WSL2 Needs Distro';
          btnWsl.title = 'Run wsl --install -d Debian for local builds, or use Download Latest';
        } else {
          btnWsl.textContent = 'WSL2 Not Installed';
          btnWsl.title = 'Run Start-WipeBenchKiosk.ps1 to install WSL2, or use Download Latest';
        }
      } else {
        btnWsl.textContent = 'Build Locally';
      }
    }
    const localVer = String(s.version || '').replace(/^v/i, '').trim();
    if(checkRemote && relEl){
      if(s.remote && s.remote.tag){
        _lastLinuxRemoteTag = String(s.remote.tag).replace(/^v/i, '').trim();
        const a = (s.remote.assets||{})['linux-part.img.tar.zst'] || (s.remote.assets||{})['linux-part.img.zst'] || {};
        if (s.has_linux_img && s.has_efi && localVer && localVer === _lastLinuxRemoteTag) {
          relEl.innerHTML = `<span class="badge green">Up to date with GitHub Latest (${esc(s.remote.tag)}) ✓</span>`;
          if (btnDl) btnDl.textContent = 'Re-download';
        } else {
          relEl.innerHTML = `<span class="badge amber">Update available: GitHub ${esc(s.remote.tag)} (${esc(s.remote.published_at)})${a.size_mb ? ' · ' + a.size_mb + ' MB compressed' : ''}</span>`;
          if (btnDl) btnDl.textContent = 'Download Latest';
        }
      } else if(s.remote_error){
        relEl.innerHTML = `<span class="badge amber">GitHub check: ${esc(s.remote_error)}</span>`;
      } else {
        relEl.innerHTML = '<span class="badge amber">No GitHub release published yet.</span>';
      }
    } else if (relEl && s.has_linux_img && s.has_efi) {
      if (justFinished) {
        relEl.innerHTML = `<span class="badge green">Downloaded &amp; ready (${localVer ? 'v' + esc(localVer) : 'latest'}) ✓</span>`;
        if (btnDl) btnDl.textContent = 'Re-download';
      } else if (_lastLinuxRemoteTag && localVer === _lastLinuxRemoteTag) {
        relEl.innerHTML = `<span class="badge green">Up to date with GitHub Latest (v${esc(_lastLinuxRemoteTag)}) ✓</span>`;
        if (btnDl) btnDl.textContent = 'Re-download';
      }
    }
  } catch(e){ el.textContent = e.message; }
}
async function checkLinuxRelease(){
  const relEl = document.getElementById('linux-rel');
  if(relEl) relEl.innerHTML = '<span class="badge amber">Checking GitHub Releases…</span>';
  await loadLinuxStatus(true);
}
async function downloadLinuxRelease(){
  if(!confirm('Download the latest clean generic WipeBench Linux OS image + pure-GRUB EFI tree from GitHub Releases and verify SHA-256 checksums?')) return;
  try {
    await api('/api/linux/download', {method:'POST'});
    pollJob();
    scrollToBuildLog();
  } catch(e){ alert(e.message); }
}
async function buildLinuxWsl(){
  if(!confirm('Build a fresh clean Debian 13 WipeBench Linux OS image locally via tools/build-linux-image.sh (takes ~5-10 min)?')) return;
  try {
    await api('/api/linux/build-wsl', {method:'POST'});
    pollJob();
    scrollToBuildLog();
  } catch(e){ alert(e.message); }
}

// --- DRIVERS ---
let vendorsCache = [];
async function loadVendors(){
  try {
    const vs = await api('/api/drivers/vendors');
    vendorsCache = vs || [];
    const sel = document.getElementById('d-search-vendor');
    if(sel){
      const cur = sel.value || 'all';
      sel.innerHTML = '<option value="all">All Vendors</option>' +
        vendorsCache.map(v => `<option value="${esc(v.id)}">${esc(v.name)}${v.builtin?'':' (custom)'}</option>`).join('');
      if(Array.from(sel.options).some(o => o.value === cur)) sel.value = cur;
    }
    renderVendorList();
  } catch(e){}
}
function renderVendorList(){
  const box = document.getElementById('vm-list');
  if(!box) return;
  box.innerHTML = vendorsCache.map(v => `<span class="badge ${v.builtin?'teal':'amber'}" style="display:inline-flex;align-items:center;gap:6px;padding:6px 10px">
    <b>${esc(v.name)}</b> <span style="opacity:.8">(${esc(v.catalog_type||'manual')})</span>
    ${v.builtin ? '' : `<button type="button" class="btn sm danger" style="padding:2px 6px;min-height:auto;font-size:11px" onclick="deleteCustomVendor('${esc(v.id)}')">✕</button>`}
  </span>`).join('') || '<span style="color:var(--muted)">No vendors loaded.</span>';
}
function openVendorModal(){
  loadVendors();
  document.getElementById('vm-msg').innerHTML = '';
  document.getElementById('imp-msg').textContent = 'New vendors are registered automatically in Drivers/custom-vendors.json.';
  document.getElementById('vendor-modal').style.display = 'flex';
}
function closeVendorModal(){
  closeOsk();
  document.getElementById('vendor-modal').style.display = 'none';
}
async function saveCustomVendor(){
  const name = (document.getElementById('vm-name').value||'').trim();
  const dmi = (document.getElementById('vm-dmi').value||'').trim();
  const url = (document.getElementById('vm-url').value||'').trim();
  const msg = document.getElementById('vm-msg');
  if(!name){ msg.innerHTML = '<span class="badge red">Vendor name is required.</span>'; return; }
  try {
    await api('/api/drivers/vendors', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({name, dmi_patterns: dmi || name.toLowerCase(), catalog_url: url})
    });
    document.getElementById('vm-name').value = '';
    document.getElementById('vm-dmi').value = '';
    document.getElementById('vm-url').value = '';
    msg.innerHTML = `<span class="badge green">Saved custom vendor "${esc(name)}".</span>`;
    loadVendors();
  } catch(e){ msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`; }
}
async function deleteCustomVendor(vid){
  if(!confirm(`Remove custom vendor "${vid}"? (Existing driver folders are kept.)`)) return;
  try {
    await api('/api/drivers/vendors/delete', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({id: vid})
    });
    loadVendors();
  } catch(e){ alert(e.message); }
}
async function importCustomPack(){
  const body = {
    vendor: (document.getElementById('imp-vendor').value||'').trim(),
    model: (document.getElementById('imp-model').value||'').trim(),
    source: (document.getElementById('imp-source').value||'').trim(),
    skus: (document.getElementById('imp-skus').value||'').trim(),
    version: (document.getElementById('imp-version').value||'').trim(),
    match_pattern: (document.getElementById('imp-match').value||'').trim(),
    match_on: document.getElementById('imp-match-on').value || 'model',
  };
  if(!body.vendor || !body.model || !body.source){
    document.getElementById('imp-msg').innerHTML = '<span class="badge red">Vendor, Model Name, and Source (URL or path) are required.</span>';
    return;
  }
  try {
    await api('/api/drivers/import', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)
    });
    closeVendorModal();
    pollJob();
    scrollToDriverLog();
  } catch(e){ document.getElementById('imp-msg').innerHTML = `<span class="badge red">${esc(e.message)}</span>`; }
}
async function loadDrivers(force, btn){
  loadVendors();
  const rbtn = btn || document.getElementById('btn-drv-refresh');
  const sumEl = document.getElementById('d-summary');
  if (force && rbtn) {
    rbtn.disabled = true;
    rbtn.textContent = 'Refreshing…';
  }
  if (force && sumEl) sumEl.textContent = 'scanning driver library…';
  try {
    const qs = force ? ('?force=1&_t=' + Date.now()) : ('?_t=' + Date.now());
    const a = await api('/api/drivers/audit' + qs);
    installedPacks = a.packs || [];
    const gen = a.generic ? `· .generic ${a.generic.size_gb} GB` : '';
    if (sumEl) sumEl.textContent = `${a.pack_count} packs · ${a.total_gb} GB · ${a.sku_count} SKUs ${gen}`;
    const dp = document.getElementById('d-path');
    if (dp && a.drivers_root) dp.textContent = `Path: ${a.drivers_root}`;
    renderInstalled();
    if (force && rbtn) {
      rbtn.textContent = 'Refreshed ✓';
      setTimeout(() => { rbtn.textContent = 'Refresh'; rbtn.disabled = false; }, 1200);
    }
  } catch(e){
    if (sumEl) sumEl.textContent = e.message;
    if (rbtn) { rbtn.textContent = 'Refresh'; rbtn.disabled = false; }
  }
}
function renderInstalled(){
  const q = (document.getElementById('d-filter').value||'').toLowerCase();
  const rows = installedPacks.filter(p => !q || p.model.toLowerCase().includes(q) || p.folder.toLowerCase().includes(q) || p.skus.toLowerCase().includes(q));
  document.getElementById('d-installed').innerHTML = rows.map(p => `<tr>
    <td><b>${esc(p.model)}</b><div style="font-size:12px;color:var(--muted)">${esc(p.folder)}</div></td>
    <td><span class="badge teal">${esc(p.vendor)}</span></td>
    <td>${esc(p.version||'-')}</td><td>${esc(p.released||'-')}</td>
    <td style="font-size:12px;max-width:180px;overflow:hidden;text-overflow:ellipsis">${esc(p.skus||'-')}</td>
    <td>${p.size_mb} MB ${p.has_wim ? '<span class="badge green">WIM</span>' : '<span class="badge">DIR</span>'}</td>
    <td><button type="button" class="btn sm danger" onclick="deleteDriverPack(${JSON.stringify(p.folder).replace(/"/g, '&quot;')}, ${JSON.stringify(p.model).replace(/"/g, '&quot;')}, this)">Delete</button></td></tr>`).join('') || '<tr><td colspan="7">No packs found.</td></tr>';
}
async function deleteDriverPack(folder, model, btn){
  if (!confirm(`Delete driver pack "${model}" (${folder}) from disk?`)) return;
  if (btn) { btn.disabled = true; btn.textContent = '…'; }
  try {
    const r = await api('/api/drivers/delete', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({folder})
    });
    await loadDrivers(true);
    loadSys();
  } catch(e){
    alert('Delete failed: ' + e.message);
    if (btn) { btn.disabled = false; btn.textContent = 'Delete'; }
  }
}
let outdatedPacks = [];
let searchHits = [];

function dlOutdated(i){ if(outdatedPacks[i]) dlPack(outdatedPacks[i]); }
function dlSearchHit(i){ if(searchHits[i]) dlPack(searchHits[i]); }

function toggleAllOutdated(checked){
  document.querySelectorAll('.upd-chk').forEach(c => { c.checked = checked; });
  updateOutdatedBtn();
}
function updateOutdatedBtn(){
  const n = document.querySelectorAll('.upd-chk:checked').length;
  const b = document.getElementById('btn-upd-sel');
  if(b){
    b.textContent = `Update Selected (${n})`;
    b.disabled = (n === 0);
  }
}
function scrollToDriverLog(){
  const el = document.getElementById('card-driver-log');
  if(el) el.scrollIntoView({behavior:'smooth', block:'start'});
}
async function updateSelectedPacks(){
  const idxs = Array.from(document.querySelectorAll('.upd-chk:checked')).map(c => Number(c.value));
  const packs = idxs.map(i => outdatedPacks[i]).filter(Boolean);
  if(!packs.length) return;
  if(!confirm(`Download & update ${packs.length} driver pack(s)?`)) return;
  try {
    await api('/api/drivers/download-batch', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({packs: packs.map(p => ({
        vendor: p.vendor, model: p.model, url: p.url,
        version: p.latest_version || p.version || '',
        released: p.latest_released || p.released || '',
        skus: p.skus || '', md5: p.md5 || '', sha256: p.sha256 || '', folder_name: p.folder || '', page_url: p.page_url || ''
      }))})
    });
    pollJob();
    scrollToDriverLog();
  } catch(e){ alert(e.message); }
}
async function checkDriverUpdates(){
  const el = document.getElementById('d-updates');
  el.innerHTML = '<div style="color:var(--amber);padding:8px">Fetching live Dell, HP, Lenovo, Surface &amp; Panasonic catalogs…</div>';
  try {
    const r = await api('/api/drivers/updates?force=1');
    outdatedPacks = r.outdated || [];
    if(!outdatedPacks.length){
      el.innerHTML = `<div class="badge green" style="margin:6px 0">All ${r.current_count} matched packs are up to date (Dell catalog ${esc(r.dell_catalog_version)}).</div>`;
      return;
    }
    el.innerHTML = `<div class="row" style="justify-content:space-between;margin:8px 0">
        <div><b>${outdatedPacks.length} outdated pack(s)</b> (Dell catalog ${esc(r.dell_catalog_version)})</div>
        <div class="row">
          <button class="btn sm" onclick="toggleAllOutdated(true)">Select All</button>
          <button class="btn sm" onclick="toggleAllOutdated(false)">Select None</button>
          <button class="btn sm amber" id="btn-upd-sel" onclick="updateSelectedPacks()" disabled>Update Selected (0)</button>
        </div>
      </div>
      <div class="scroll" style="max-height:220px"><table><thead><tr><th style="width:36px"><input type="checkbox" onchange="toggleAllOutdated(this.checked)"></th><th>Model</th><th>Installed</th><th>Latest</th><th>Action</th></tr></thead><tbody>` +
      outdatedPacks.map((u, i) => `<tr>
        <td><input type="checkbox" class="upd-chk" value="${i}" onchange="updateOutdatedBtn()"></td>
        <td><b>${esc(u.model)}</b></td><td>${esc(u.installed_version)} (${esc(u.installed_released)})</td>
        <td><span class="badge amber">${esc(u.latest_version)} (${esc(u.latest_released)})</span></td>
        <td><button class="btn sm primary" onclick="dlOutdated(${i})">Update</button></td></tr>`).join('') +
      '</tbody></table></div>';
  } catch(e){ el.innerHTML = `<div class="badge red">${esc(e.message)}</div>`; }
}
async function searchCatalog(){
  closeOsk();
  const q = document.getElementById('d-search-q').value;
  const vendor = (document.getElementById('d-search-vendor')||{}).value || 'all';
  const el = document.getElementById('d-search-results');
  el.innerHTML = '<div style="color:var(--muted);padding:6px">Searching catalogs…</div>';
  try {
    const hits = await api('/api/drivers/search?vendor=' + encodeURIComponent(vendor) + '&q=' + encodeURIComponent(q));
    searchHits = hits || [];
    if(!searchHits.length){ el.innerHTML = '<div style="color:var(--muted);padding:6px">No catalog matches.</div>'; return; }
    el.innerHTML = `<div class="scroll" style="max-height:240px"><table><thead><tr><th>Model</th><th>Vendor</th><th>Version</th><th>SKUs</th><th>Size</th><th></th></tr></thead><tbody>` +
      searchHits.map((h, i) => `<tr>
        <td><b>${esc(h.model)}</b></td><td>${esc(h.vendor)}</td><td>${esc(h.version)} (${esc(h.released)})</td>
        <td style="font-size:12px">${esc(h.skus)}</td><td>${h.size_mb?h.size_mb+' MB':'-'}</td>
        <td><button class="btn sm primary" onclick="dlSearchHit(${i})">Download</button></td></tr>`).join('') +
      '</tbody></table></div>';
  } catch(e){ el.innerHTML = `<div class="badge red">${esc(e.message)}</div>`; }
}
async function dlPack(p){
  const body = {
    vendor: p.vendor, model: p.model, url: p.url, page_url: p.page_url || '',
    version: p.latest_version || p.version || '', released: p.latest_released || p.released || '',
    skus: p.skus || '', md5: p.md5 || '', sha256: p.sha256 || '', folder_name: p.folder || ''
  };
  try { await api('/api/drivers/download', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)}); pollJob(); scrollToDriverLog(); }
  catch(e){ alert(e.message); }
}
async function rebuildGeneric(){
  if(!confirm('Rebuild Drivers/.generic fallback tiers from all installed packs?')) return;
  try { await api('/api/drivers/rebuild-generic', {method:'POST'}); pollJob(); scrollToDriverLog(); } catch(e){ alert(e.message); }
}
async function rebuildSku(){
  try { const r = await api('/api/drivers/rebuild-sku', {method:'POST'}); alert(`Rebuilt sku-index.json (${r.skus} SKUs).`); loadDrivers(true); }
  catch(e){ alert(e.message); }
}

// --- NETWORK / WI-FI ---
async function loadNet(){
  try {
    const n = await api('/api/net/status');
    const w = n.wifi || {};
    document.getElementById('net-status').innerHTML =
      `<div style="margin-bottom:10px">${w.connected ? `<span class="badge green">Wi-Fi Connected: ${esc(w.ssid)} (${esc(w.freq)}, ${esc(w.signal)})</span>` : '<span class="badge amber">Wi-Fi Not Connected</span>'}</div>` +
      (n.interfaces||[]).map(i => `<div class="row" style="justify-content:space-between;padding:8px 10px;background:var(--panel2);border-radius:8px;margin-bottom:6px">
        <div><b>${esc(i.name)}</b> <span class="badge">${esc(i.kind)}</span></div>
        <div>${i.ips.length ? `<span class="badge green">${esc(i.ips.join(', '))}</span>` : `<span class="badge">${esc(i.state)}</span>`}</div>
      </div>`).join('');
    document.getElementById('net-saved').innerHTML = (n.saved_ssids||[]).map(s =>
      `<div class="row" style="justify-content:space-between;padding:8px 10px;background:var(--panel2);border-radius:8px;margin-bottom:6px">
        <b>${esc(s)}</b>
        <button class="btn sm danger" onclick="forgetWifi('${esc(s)}')">Forget</button>
      </div>`).join('') || '<div style="color:var(--muted)">No saved Wi-Fi networks.</div>';
    document.getElementById('e-mode').value = n.eth_mode || 'dhcp';
    if(n.eth_addresses && n.eth_addresses.length) document.getElementById('e-ip').value = n.eth_addresses[0];
    toggleEthFields();
    checkPortal(false);
  } catch(e){ document.getElementById('net-status').textContent = e.message; }
}
async function checkPortal(showChecking){
  const box = document.getElementById('portal-box');
  if(!box) return;
  if(showChecking) box.innerHTML = '<div class="alert warn">Checking internet &amp; captive portal…</div>';
  try {
    const r = await api('/api/net/portal');
    if(r.status === 'online'){
      box.innerHTML = `<div class="alert ok" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span><b>Internet Online ✓</b> — ${esc(r.message)}</span>
        <button class="btn sm" onclick="openPortal('http://neverssl.com/')">Open Portal Browser</button>
      </div>`;
    } else if(r.status === 'captive'){
      box.innerHTML = `<div class="alert warn">
        <div style="font-weight:800;margin-bottom:6px">Guest Wi-Fi Captive Portal Detected</div>
        <div style="font-size:13px;margin-bottom:8px">${esc(r.message)}</div>
        <div class="row">
          <button class="btn sm primary" onclick="openPortal('${esc(r.portal_url)}')">Open Wi-Fi Sign-In Portal</button>
          <button class="btn sm" onclick="closePortal()">Close Portal</button>
          <button class="btn sm amber" onclick="checkPortal(true)">Re-Check Internet</button>
        </div>
      </div>`;
    } else {
      box.innerHTML = `<div class="alert err" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span><b>Offline</b> — ${esc(r.message)}</span>
        <button class="btn sm" onclick="openPortal('http://neverssl.com/')">Open Portal Anyway</button>
      </div>`;
    }
  } catch(e){ box.innerHTML = ''; }
}
async function openPortal(url){
  try {
    await api('/api/net/open-portal', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({url})});
  } catch(e){ alert('Could not open portal window: ' + e.message); }
}
async function closePortal(){
  try { await api('/api/net/close-portal', {method:'POST'}); checkPortal(true); } catch(e){}
}
async function scanWifi(){
  const el = document.getElementById('wifi-scan-list');
  el.innerHTML = '<div style="color:var(--amber);padding:8px">Scanning nearby Wi-Fi networks…</div>';
  try {
    const nets = await api('/api/net/scan');
    el.innerHTML = '<div class="scroll" style="max-height:220px">' + (nets.map(n =>
      `<div class="wifi-item" onclick="pickSsid('${esc(n.ssid)}')">
        <div><b>${esc(n.ssid)}</b> <span class="badge teal">${esc(n.band)}</span> <span class="badge">${esc(n.security)}</span></div>
        <span class="badge green">${n.signal_dbm} dBm</span>
      </div>`).join('') || '<div class="empty">No Wi-Fi networks found.</div>') + '</div>';
  } catch(e){ el.innerHTML = `<div class="badge red">${esc(e.message)}</div>`; }
}
function pickSsid(ssid){
  document.getElementById('w-ssid').value = ssid;
  const pw = document.getElementById('w-pass');
  pw.focus();
  openOsk(pw);
}
async function connectWifi(){
  closeOsk();
  const ssid = document.getElementById('w-ssid').value.trim();
  const password = document.getElementById('w-pass').value;
  if(!ssid) return alert('Enter or select a Wi-Fi SSID.');
  const msg = document.getElementById('w-msg');
  msg.textContent = `Connecting to ${ssid}… (applying netplan)`;
  document.getElementById('btn-wconn').disabled = true;
  try {
    const st = await api('/api/net/wifi', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ssid, password})});
    msg.textContent = st.wifi && st.wifi.connected ? `Connected to ${st.wifi.ssid}!` : 'Saved to netplan (waiting for AP association).';
    document.getElementById('w-pass').value = '';
    loadNet(); loadSys();
    // Auto-pop Guest Wi-Fi captive portal if sign-in is required
    try {
      const p = await api('/api/net/portal');
      if(p.status === 'captive'){
        msg.textContent = `Connected to ${ssid} — opening Guest Wi-Fi sign-in portal…`;
        openPortal(p.portal_url);
      }
    } catch(_){}
  } catch(e){ msg.textContent = 'Error: ' + e.message; }
  finally { document.getElementById('btn-wconn').disabled = false; }
}
async function forgetWifi(ssid){
  if(!confirm(`Forget saved Wi-Fi "${ssid}"?`)) return;
  try { await api('/api/net/forget', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ssid})}); loadNet(); }
  catch(e){ alert(e.message); }
}
function toggleEthFields(){
  const st = document.getElementById('e-mode').value === 'static';
  for(const id of ['e-ip','e-gw','e-dns']) document.getElementById(id).style.display = st ? '' : 'none';
}
async function saveEth(){
  closeOsk();
  const body = {
    mode: document.getElementById('e-mode').value,
    address: document.getElementById('e-ip').value,
    gateway: document.getElementById('e-gw').value,
    dns: document.getElementById('e-dns').value
  };
  try { await api('/api/net/eth', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)}); alert('Ethernet settings applied.'); loadNet(); loadSys(); }
  catch(e){ alert(e.message); }
}

// --- USB LOG EXPORT & POWER ---
async function loadUsbExport(){
  const el = document.getElementById('usb-export-list');
  try {
    const list = await api('/api/export/usb');
    if(!list.length){
      el.innerHTML = '<div class="empty" style="padding:16px">No USB flash drive plugged in. Insert a FAT32/exFAT/NTFS USB drive and tap Refresh USB.</div>';
      return;
    }
    el.innerHTML = list.map(u => `<div class="disk-item">
      <div>
        <div style="font-weight:800">${esc(u.label)} (${esc(u.path)} · ${u.size_gb} GB ${esc(u.fstype.toUpperCase())})</div>
        <div style="color:var(--muted);font-size:13px">${esc(u.model)}</div>
      </div>
      <button class="btn primary" onclick="doUsbExport('${esc(u.path)}')">Copy Logs Here</button>
    </div>`).join('');
  } catch(e){ el.innerHTML = `<div class="badge red">${esc(e.message)}</div>`; }
}
async function doUsbExport(part){
  const msg = document.getElementById('usb-export-msg');
  msg.innerHTML = '<span class="badge amber">Copying logs &amp; certificates and syncing USB…</span>';
  try {
    const r = await api('/api/export/usb', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({part})});
    msg.innerHTML = `<span class="badge green">Copied ${r.files_copied} file(s) (${r.total_kb} KB) to ${esc(r.label)}\\${esc(r.folder)} — Unmounted &amp; safe to unplug USB!</span>`;
  } catch(e){ msg.innerHTML = `<span class="badge red">Export failed: ${esc(e.message)}</span>`; }
}
async function saveWipePolicy(){
  const msg = document.getElementById('wp-msg');
  const firmware_purge_first = document.getElementById('wp-strategy').value === 'firmware_first';
  const overwrite_method = document.getElementById('wp-method').value;
  const verify_mode = document.getElementById('wp-verify').value;
  msg.innerHTML = '<span class="badge amber">Saving wipe policy…</span>';
  try {
    const r = await api('/api/system/wipe-policy', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({firmware_purge_first, overwrite_method, verify_mode})});
    msg.innerHTML = `<span class="badge green">Saved: ${esc(r.firmware_purge_first ? 'Firmware Purge → ' : 'Always Overwrite: ')}${esc(r.method_label)} (verify=${esc(r.verify_mode)})</span>`;
    loadSys();
  } catch(e) {
    msg.innerHTML = `<span class="badge red">Save failed: ${esc(e.message)}</span>`;
  }
}
let brandProfiles = [];
let activeBrandCache = {};

function populateBrandSelects(){
  const bsel = document.getElementById('b-brand-select');
  if (bsel) {
    const prev = bsel.value;
    bsel.innerHTML = '<option value="">None (Generic WipeBench)</option>' +
      brandProfiles.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
    if (Array.from(bsel.options).some(o => o.value === prev)) bsel.value = prev;
  }
  const psel = document.getElementById('br-profile-select');
  if (psel) {
    const prevP = psel.value || 'active';
    const saved = brandProfiles.filter(p => p.id !== 'active');
    psel.innerHTML = '<option value="active">Active Kiosk Branding</option>' +
      saved.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('') +
      '<option value="__new__">+ New Saved Profile</option>';
    if (Array.from(psel.options).some(o => o.value === prevP)) psel.value = prevP;
  }
}
function onBrandProfileSelect(){
  const psel = document.getElementById('br-profile-select');
  const pid = psel ? psel.value : 'active';
  const nameInp = document.getElementById('br-profile-name');
  const btnAct = document.getElementById('btn-br-activate');
  const btnDel = document.getElementById('btn-br-del');
  const isNew = (pid === '__new__');
  const isSaved = (!isNew && pid !== 'active');
  if (nameInp) nameInp.style.display = isNew ? '' : 'none';
  if (btnAct) btnAct.style.display = isSaved ? '' : 'none';
  if (btnDel) btnDel.style.display = isSaved ? '' : 'none';
  let data = activeBrandCache;
  if (isNew) {
    data = {org_name: '', app_title: 'WIPEBENCH KIOSK', policy_name: 'Media Sanitization Policy', accent_color: '', has_logo: false};
  } else if (isSaved) {
    data = brandProfiles.find(p => p.id === pid) || activeBrandCache;
  }
  const brOrg = document.getElementById('br-org');
  const brTitle = document.getElementById('br-title');
  const brPol = document.getElementById('br-policy');
  const brCol = document.getElementById('br-color');
  const brPick = document.getElementById('br-color-pick');
  const brPrev = document.getElementById('br-logo-prev');
  if (brOrg) brOrg.value = data.org_name || '';
  if (brTitle) brTitle.value = data.app_title || 'WIPEBENCH KIOSK';
  if (brPol) brPol.value = data.policy_name || 'Media Sanitization Policy';
  if (brCol) brCol.value = data.accent_color || '';
  if (brPick && data.accent_color) brPick.value = data.accent_color;
  if (brPrev) {
    brPrev.style.display = data.has_logo ? '' : 'none';
    if (data.has_logo) brPrev.src = '/brand-logo.png?profile=' + encodeURIComponent(isSaved ? pid : 'active') + '&t=' + Date.now();
  }
}
async function saveBrand(){
  const msg = document.getElementById('br-msg');
  const psel = document.getElementById('br-profile-select');
  const pid = psel ? psel.value : 'active';
  const pname = (document.getElementById('br-profile-name') || {}).value || '';
  const org_name = document.getElementById('br-org').value.trim();
  if (pid === '__new__' && !pname.trim() && !org_name) {
    msg.innerHTML = '<span class="badge red">Enter a Profile Name or Organization Name first.</span>';
    return;
  }
  msg.innerHTML = '<span class="badge amber">Saving branding…</span>';
  try {
    const body = {
      profile_id: pid === '__new__' ? (pname.trim() || org_name) : pid,
      profile_name: pid === '__new__' ? (pname.trim() || org_name) : '',
      org_name,
      app_title: document.getElementById('br-title').value,
      policy_name: document.getElementById('br-policy').value,
      accent_color: document.getElementById('br-color').value,
    };
    const b = await api('/api/system/brand', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
    if (pid === 'active') {
      msg.innerHTML = `<span class="badge green">Active Kiosk branding saved (${esc(b.org_name || 'Generic')}) — reloading header…</span>`;
      setTimeout(() => location.reload(), 600);
    } else {
      if (document.getElementById('br-profile-name')) document.getElementById('br-profile-name').value = '';
      await loadSys();
      if (psel && b.profile_id) { psel.value = b.profile_id; onBrandProfileSelect(); }
      msg.innerHTML = `<span class="badge green">Saved profile "${esc(b.org_name || b.profile_id)}" — now available in Tab 2 Branding dropdown!</span>`;
    }
  } catch(e) {
    msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
  }
}
function uploadBrandLogo(input){
  const f = input && input.files && input.files[0];
  if (!f) return;
  const msg = document.getElementById('br-msg');
  if (f.size > 512 * 1024) { msg.innerHTML = '<span class="badge red">Logo must be under 512 KB.</span>'; return; }
  const psel = document.getElementById('br-profile-select');
  const pid = psel ? psel.value : 'active';
  const pname = (document.getElementById('br-profile-name') || {}).value || document.getElementById('br-org').value.trim();
  const effPid = pid === '__new__' ? pname : pid;
  if (pid === '__new__' && !pname) { msg.innerHTML = '<span class="badge red">Enter a Profile Name or Organization Name before uploading a logo.</span>'; return; }
  const reader = new FileReader();
  reader.onload = async () => {
    msg.innerHTML = '<span class="badge amber">Uploading logo…</span>';
    try {
      await api('/api/system/brand/logo', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({data_url: reader.result, profile_id: effPid, profile_name: pname})});
      const prev = document.getElementById('br-logo-prev');
      if (prev) { prev.src = '/brand-logo.png?profile=' + encodeURIComponent(effPid) + '&t=' + Date.now(); prev.style.display = ''; }
      if (pid === 'active') {
        msg.innerHTML = '<span class="badge green">Logo saved — reloading header…</span>';
        setTimeout(() => location.reload(), 600);
      } else {
        await loadSys();
        msg.innerHTML = '<span class="badge green">Profile logo saved!</span>';
      }
    } catch(e) {
      msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
    }
  };
  reader.readAsDataURL(f);
}
async function activateBrandProfile(){
  const pid = (document.getElementById('br-profile-select') || {}).value || '';
  if (!pid || pid === 'active' || pid === '__new__') return;
  const msg = document.getElementById('br-msg');
  try {
    await api('/api/system/brand/activate', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({profile_id: pid})});
    msg.innerHTML = '<span class="badge green">Applied profile to this Kiosk — reloading header…</span>';
    setTimeout(() => location.reload(), 600);
  } catch(e) { msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`; }
}
async function deleteBrandProfile(){
  const pid = (document.getElementById('br-profile-select') || {}).value || '';
  if (!pid || pid === 'active' || pid === '__new__') return;
  if (!confirm(`Delete saved branding profile "${pid}"?`)) return;
  const msg = document.getElementById('br-msg');
  try {
    await api('/api/system/brand/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({profile_id: pid})});
    document.getElementById('br-profile-select').value = 'active';
    await loadSys();
    onBrandProfileSelect();
    msg.innerHTML = `<span class="badge green">Deleted branding profile "${esc(pid)}".</span>`;
  } catch(e) { msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`; }
}
async function resetBrand(){
  if (!confirm('Reset this Kiosk back to generic WipeBench branding (removes org name, accent color, and logo)?')) return;
  const msg = document.getElementById('br-msg');
  try {
    await api('/api/system/brand/reset', {method:'POST'});
    msg.innerHTML = '<span class="badge green">Reset to generic WipeBench — reloading…</span>';
    setTimeout(() => location.reload(), 600);
  } catch(e) {
    msg.innerHTML = `<span class="badge red">${esc(e.message)}</span>`;
  }
}
async function powerAction(action){
  if(!confirm(`Are you sure you want to ${action === 'reboot' ? 'REBOOT' : 'SHUT DOWN'} the WipeBench Kiosk?`)) return;
  try { await api('/api/system/' + action, {method:'POST'}); alert(action === 'reboot' ? 'Rebooting…' : 'Shutting down…'); }
  catch(e){ alert(e.message); }
}
async function gitUpdateKiosk(){
  const btn = document.getElementById('btn-git-upd');
  const msg = document.getElementById('git-upd-msg');
  if(!confirm('Check Git for a newer WipeBench Kiosk version and install if newer?')) return;
  btn.disabled = true;
  msg.innerHTML = '<span class="badge amber">Checking Git for updates (and patching stick images if newer)…</span>';
  try {
    const r = await api('/api/system/git-update', {method:'POST'});
    if (r.status === 'up_to_date') {
      msg.innerHTML = `<span class="badge green">${esc(r.message || 'Already up to date.')}</span>`;
      btn.disabled = false;
    } else if (r.status === 'downgrade_blocked') {
      msg.innerHTML = `<span class="badge amber">${esc(r.message || 'Git version is older — skipped.')}</span>`;
      btn.disabled = false;
    } else {
      const imgNote = r.images_patched ? ' · stick images patched' : '';
      const pv = document.getElementById('p-ver');
      if (pv && r.new_version) pv.textContent = r.new_version;
      msg.innerHTML = `<span class="badge green">Updated to ${esc(r.new_version)} (${esc(r.commit)})${imgNote} — waiting for Kiosk restart…</span>`;
      const targetVer = r.new_version || '';
      const deadline = Date.now() + 35000;
      const waitRestart = async () => {
        try {
          const s = await api('/api/system?_t=' + Date.now());
          if (s && s.version_str && (!targetVer || s.version_str === targetVer)) {
            if (pv) pv.textContent = s.version_str;
            location.href = location.pathname + '?_v=' + Date.now();
            return;
          }
        } catch(_){}
        if (Date.now() < deadline) setTimeout(waitRestart, 1200);
        else location.href = location.pathname + '?_v=' + Date.now();
      };
      setTimeout(waitRestart, 2200);
    }
  } catch(e){
    msg.innerHTML = `<span class="badge red">Update failed: ${esc(e.message)}</span>`;
    btn.disabled = false;
  }
}

// --- JOBS & SYSTEM ---
let lastJobRunning = false;
let lastJobKind = '';
let lastPcActionKey = '';
async function pollJob(){
  try {
    const j = await api('/api/job');
    for(const suf of ['b','d','p']){
      const js = document.getElementById('j-status-'+suf); if(!js) continue;
      js.textContent = j.status;
      js.className = 'badge ' + (j.status==='done'?'green':j.status==='error'?'red':j.status==='running'?'amber':'');
      document.getElementById('j-title-'+suf).textContent = j.title || 'No active job.';
      document.getElementById('j-bar-'+suf).style.width = (j.pct||0) + '%';
      const st = document.getElementById('j-step-'+suf); if(st) st.textContent = j.error ? ('ERROR: '+j.error) : (j.step||'');
      const lg = document.getElementById('j-log-'+suf);
      lg.textContent = (j.logs||[]).join('\n');
      lg.scrollTop = lg.scrollHeight;
    }
    const pcAct = document.getElementById('pc-job-actions');
    if (pcAct) {
      const akey = `${j.kind||''}|${j.running?'1':'0'}|${j.status||''}`;
      if (akey !== lastPcActionKey) {
        lastPcActionKey = akey;
        if (j.kind === 'pcwipe' && j.running) {
          pcAct.innerHTML = `<button type="button" class="btn danger big" style="width:100%" onclick="cancelPcWipe(this)">Cancel Wipe [Esc]</button>`;
        } else if (j.kind === 'pcwipe' && !j.running && j.status === 'done') {
          pcAct.innerHTML = `<div class="alert ok" style="margin-bottom:10px"><b>DONE — SAFE TO POWER OFF OR REBOOT</b></div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
              <button type="button" class="btn primary big" onclick="powerAction('poweroff')">Shut Down PC</button>
              <button type="button" class="btn big" onclick="powerAction('reboot')">Reboot PC</button>
            </div>`;
        } else if (j.kind === 'pcwipe' && !j.running && j.status === 'error') {
          pcAct.innerHTML = `<div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
              <button type="button" class="btn big" onclick="powerAction('poweroff')">Shut Down PC</button>
              <button type="button" class="btn big" onclick="powerAction('reboot')">Reboot PC</button>
            </div>`;
        } else {
          pcAct.innerHTML = '';
        }
      }
    }
    document.getElementById('btn-build').disabled = j.running;
    document.getElementById('btn-sync').disabled = j.running;
    const bu = document.getElementById('btn-upgrade'); if(bu) bu.disabled = j.running;
    const bw = document.getElementById('btn-dl-wim'); if(bw) bw.disabled = j.running;
    const bl = document.getElementById('btn-dl-linux'); if(bl) bl.disabled = j.running;
    const bwsl = document.getElementById('btn-build-wsl'); if(bwsl) bwsl.disabled = j.running;
    if (lastJobRunning && !j.running) {
      if (j.kind === 'upgrade' || j.kind === 'build' || j.kind === 'sync') {
        loadDisks(true);
      } else if ((j.kind === 'wim' || j.kind === 'wim_update') && typeof loadWimInfo === 'function') {
        loadWimInfo();
      } else if ((j.kind === 'linux_dl' || j.kind === 'linux_build') && typeof loadLinuxStatus === 'function') {
        loadLinuxStatus(false, j.status === 'done');
        loadDisks();
        loadSys();
      } else if ((j.kind === 'generic' || j.kind === 'drivers' || j.kind === 'driver_dl' || j.kind === 'driver_batch' || j.kind === 'driver_import') && typeof loadDrivers === 'function') {
        loadDrivers(true);
      }
    }
    lastJobRunning = !!j.running;
    lastJobKind = j.kind || '';
  } catch(e){}
}
let winInitDone = false;
async function loadSys(){
  try {
    const s = await api('/api/system');
    if (typeof s.has_keyboard === 'boolean') {
      hasPhysicalKeyboard = s.has_keyboard;
    }
    if (s.is_windows && !winInitDone) {
      winInitDone = true;
      const nd = document.getElementById('nav-dock');
      if (nd) nd.style.display = 'none';
      const nn = document.getElementById('nav-network');
      if (nn) nn.style.display = 'none';
      const nb = document.getElementById('nav-build');
      if (nb) nb.textContent = '1. Build Stick';
      const ndr = document.getElementById('nav-drivers');
      if (ndr) ndr.textContent = '2. Drivers';
      const nh = document.getElementById('nav-history');
      if (nh) nh.textContent = '3. Logs & Kiosk';
      const pd = document.getElementById('p-dock');
      if (pd) { pd.textContent = 'Windows Kiosk Builder'; pd.className = 'pill ok'; }
      showTab('build', nb);
    }
    document.getElementById('p-disk').textContent = `Free: ${s.disk_free_gb} / ${s.disk_total_gb} GB`;
    const pm = document.getElementById('p-model');
    if(pm && s.host_model) pm.textContent = s.host_model;
    const pv = document.getElementById('p-ver');
    if(pv && s.version_str) pv.textContent = s.version_str;
    const net = s.net || {};
    const ips = (net.interfaces||[]).filter(i=>i.ips.length).map(i=>`${i.kind==='wifi'?'WiFi':'Eth'}:${i.ips[0].split('/')[0]}`).join(' · ');
    document.getElementById('p-ip').textContent = ips || 'Offline';
    document.getElementById('p-ip').className = 'pill ' + (ips ? 'ok' : 'warn');
    const vinfo = s.variants || {};
    customEncrypted = !!vinfo.custom_encrypted;
    customPayloads = vinfo.custom_payloads || [];
    populateCustomPayloadSelects();
    updateStickWifiBuildUI(vinfo.stick_wifi || {networks: [], count: 0});
    const br = s.brand || {};
    activeBrandCache = br;
    brandProfiles = vinfo.brand_profiles || [];
    populateBrandSelects();
    const psel = document.getElementById('br-profile-select');
    if (!psel || psel.value === 'active') {
      const brOrg = document.getElementById('br-org');
      const brTitle = document.getElementById('br-title');
      const brPol = document.getElementById('br-policy');
      const brCol = document.getElementById('br-color');
      const brPick = document.getElementById('br-color-pick');
      const brPrev = document.getElementById('br-logo-prev');
      if (brOrg && document.activeElement !== brOrg) brOrg.value = br.org_name || '';
      if (brTitle && document.activeElement !== brTitle) brTitle.value = br.app_title || 'WIPEBENCH KIOSK';
      if (brPol && document.activeElement !== brPol) brPol.value = br.policy_name || 'Media Sanitization Policy';
      if (brCol && document.activeElement !== brCol) brCol.value = br.accent_color || '';
      if (brPick && br.accent_color) brPick.value = br.accent_color;
      if (brPrev) brPrev.style.display = br.has_logo ? '' : 'none';
    }
    const wp = s.wipe_policy || {};
    const wpStrat = document.getElementById('wp-strategy');
    const wpMeth = document.getElementById('wp-method');
    const wpVer = document.getElementById('wp-verify');
    if (wpStrat && document.activeElement !== wpStrat) wpStrat.value = (wp.firmware_purge_first === false) ? 'overwrite_only' : 'firmware_first';
    if (wpMeth && document.activeElement !== wpMeth && wp.overwrite_method) wpMeth.value = wp.overwrite_method;
    if (wpVer && document.activeElement !== wpVer && wp.verify_mode) wpVer.value = wp.verify_mode;
    updateWipePill(s.killdisk_ready, wp);
    document.getElementById('sys-kv').innerHTML = `
      <div class="k">Host</div><div class="v">${esc(s.hostname)} (${esc(s.host_model)} · SN ${esc(s.host_serial)})</div>
      <div class="k">Kiosk Build</div><div class="v">${esc(s.version_str || '')}</div>
      <div class="k">License</div><div class="v">${esc(s.license || 'MIT License')} &middot; ${esc(s.copyright || 'Copyright (c) 2026 John Dykstra (Biggoan1)')} <button type="button" class="btn sm" style="margin-left:8px;padding:2px 8px;font-size:12px" onclick="openLicenseModal()">View License</button></div>
      <div class="k">Git Source</div><div class="v">${esc((s.brand && s.brand.git_repo_url) || '')} (${esc((s.brand && s.brand.git_branch) || 'main')})</div>
      <div class="k">Network</div><div class="v">${esc(ips || 'Offline')} ${net.wifi&&net.wifi.connected?'('+esc(net.wifi.ssid)+')':''}</div>
      <div class="k">NVMe Storage</div><div class="v">${s.disk_used_gb} GB used / ${s.disk_free_gb} GB free (${s.disk_total_gb} GB total)</div>
      <div class="k">Wipe Policy</div><div class="v">${s.killdisk_ready ? esc((wp.firmware_purge_first===false?'Always Overwrite: ':'Firmware Purge → ') + (wp.method_label||'NIST 800-88 Clear') + ' (verify=' + (wp.verify_mode||'last') + ')') : 'nwipe Missing'}</div>
      <div class="k">Certificates</div><div class="v">${s.cert_count} file(s) ready for USB export</div>
      <div class="k">Image Set</div><div class="v">${(s.variants.variants||[]).map(v=>v.variant).join(', ')||'syncing'} · EFI:${(s.variants.has_efi||s.variants.has_winpe)?'OK':'no'} · WIM:${s.variants.install_wim_gb}GB</div>`;
  } catch(e){}
}

// --- WIPEBENCH 2.0 (THIS PC) ---
let pcInfoCache = null;
let pcCountdownTimer = null;
let pcCountdownSec = 0;

function cancelPcCountdown(){
  if(pcCountdownTimer){ clearInterval(pcCountdownTimer); pcCountdownTimer = null; }
  const cd = document.getElementById('pc-countdown');
  if(cd) cd.innerHTML = '<div class="alert warn">Auto-countdown cancelled. Choose an action below or switch tabs.</div>';
}

function startPcCountdown(mode){
  cancelPcCountdown();
  pcCountdownSec = 10;
  const cd = document.getElementById('pc-countdown');
  const label = mode === 'wipeonly' ? 'WIPE ONLY (no Windows)' : 'WIPE + PURE-LINUX WINDOWS 11 REIMAGE';
  const tick = () => {
    if(pcCountdownSec <= 0){
      clearInterval(pcCountdownTimer); pcCountdownTimer = null;
      cd.innerHTML = '';
      startPcRun(mode, true);
      return;
    }
    cd.innerHTML = `<div class="alert err" style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
      <div><b>AUTO-STARTING ${label} IN ${pcCountdownSec}s…</b> (All internal drives will be erased)</div>
      <div class="row">
        <button class="btn sm danger" onclick="cancelPcCountdown();startPcRun('${mode}', true)">Start Now</button>
        <button class="btn sm" onclick="cancelPcCountdown()">Cancel [Esc]</button>
      </div>
    </div>`;
    pcCountdownSec -= 1;
  };
  tick();
  pcCountdownTimer = setInterval(tick, 1000);
}

async function loadPcInfo(autoStart){
  try {
    const p = await api('/api/pc/info');
    pcInfoCache = p;
    const navPc = document.getElementById('nav-pc');
    if(!p.usb_booted){
      if(navPc) navPc.style.display = 'none';
      return;
    }
    if(navPc) navPc.style.display = '';
    const h = p.host || {};
    const drv = p.driver_pack || {};
    const drives = p.drives || [];
    const body = document.getElementById('pc-body');
    body.className = '';
    const driveList = drives.length
      ? drives.map(d => `${esc(d.dev)} — ${esc(d.model)} (${d.size_gb} GB ${esc(d.tran.toUpperCase())}, SN ${esc(d.serial)})`).join('<br>')
      : '<span class="badge red">No internal non-USB drive detected (check BIOS AHCI/NVMe)</span>';
    const panaBadge = h.is_panasonic ? '<span class="badge amber">Panasonic — Wipe Only (No Windows)</span>' : '';
    const dellBadge = h.is_dell ? `<span class="badge teal">Dell BIOS AHCI/NVMe (${p.has_cctk?'CCTK Ready':'no CCTK'})</span>` : '';
    const drvBadge = drv.folder ? `<span class="badge green">Drivers: ${esc(drv.folder)} (${esc(drv.source)}${drv.infs?', '+drv.infs+' INFs':''})</span>` : '<span class="badge amber">No driver pack matched</span>';
    body.innerHTML = `
      <div class="row" style="margin-bottom:10px">${dellBadge} ${panaBadge} ${drvBadge}</div>
      <div class="kv">
        <div class="k">Machine</div><div class="v">${esc(h.vendor)} ${esc(h.model)} (BIOS ${esc(h.bios_version||'-')})</div>
        <div class="k">Serial / SKU</div><div class="v" style="color:var(--amber);font-size:17px">${esc(h.serial)} · SKU ${esc(h.sku||'n/a')}</div>
        <div class="k">Internal Drives</div><div class="v">${driveList}</div>
        <div class="k">Windows Target</div><div class="v">${h.is_panasonic ? 'None (Panasonic = Wipe Only)' : esc(h.wim_edition) + (p.has_wim ? ' — Zero-WinPE Ready' : ' — install.wim missing')}</div>
      </div>
      <div class="row" style="margin-top:14px">
        ${!h.is_panasonic ? `<button class="btn amber big" style="flex:2" ${drives.length && p.has_wim ? '' : 'disabled'} onclick="confirmPcRun('reimage')">WIPE + REIMAGE WINDOWS 11 (Zero-WinPE)</button>` : ''}
        <button class="btn danger big" style="flex:1" ${drives.length ? '' : 'disabled'} onclick="confirmPcRun('wipeonly')">WIPE ONLY (No Windows)</button>
      </div>`;
    if(autoStart && (p.boot_mode === 'v2auto' || p.boot_mode === 'v2wipeonly')){
      showTab('pc', navPc);
      if(drives.length){
        const runMode = (p.boot_mode === 'v2wipeonly' || h.is_panasonic) ? 'wipeonly' : 'reimage';
        startPcCountdown(runMode);
      }
    }
  } catch(e){}
}

function confirmPcRun(mode){
  cancelPcCountdown();
  const h = (pcInfoCache && pcInfoCache.host) || {};
  const label = mode === 'wipeonly' ? 'WIPE ONLY' : 'WIPE + REIMAGE WINDOWS 11';
  if(!confirm(`ERASE ALL INTERNAL DRIVES on ${h.vendor||''} ${h.model||''} (SN ${h.serial||''}) and run ${label}?`)) return;
  startPcRun(mode, false);
}

async function startPcRun(mode, autoReboot){
  try {
    await api('/api/pc/start', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({mode, auto_reboot: !!autoReboot})});
    pollJob();
  } catch(e){ alert('Start failed: ' + e.message); }
}

async function cancelPcWipe(btn){
  if (btn) { btn.disabled = true; btn.textContent = 'Cancelling wipe…'; }
  try {
    await api('/api/pc/cancel', {method:'POST'});
    pollJob();
  } catch(e){ alert('Cancel failed: ' + e.message); }
}

pollDock(); loadLog(); loadSys(); pollJob(); loadPcInfo(true);
setInterval(pollDock, 2500);
setInterval(pollJob, 2000);
setInterval(()=>{ loadSys(); loadLog(); }, 10000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        qs = parse_qs(u.query)
        try:
            if p == "/":
                b = br.load_brand()
                logo_html = (
                    f'<img src="/brand-logo.png" alt="{b["org_name"] or b["app_title"]}" class="brand-logo"><span class="sep"></span>'
                    if b["has_logo"] else ""
                )
                accent_css = (
                    f":root {{ --teal: {b['accent_color']}; --teal-dim: {b['accent_color']}; }}\n"
                    f":root[data-theme=\"light\"] {{ --teal: {b['accent_color']}; --hdr-bg: linear-gradient(180deg, {b['accent_color']}, {b['accent_color']}); }}\n"
                    if b.get("accent_color") else ""
                )
                page = (
                    HTML.replace("__VERSION_STR__", ver.VERSION_STR)
                    .replace("__PAGE_TITLE__", b["page_title"])
                    .replace("__APP_TITLE__", b["app_title"])
                    .replace("__BRAND_LOGO_HTML__", logo_html)
                    .replace("__BRAND_ACCENT_CSS__", accent_css)
                )
                return self._send(200, page, "text/html; charset=utf-8")
            if p == "/brand-logo.png":
                prof_id = parse_qs(u.query).get("profile", [""])[0]
                blob, mime = br.get_logo_bytes(prof_id)
                if blob:
                    return self._send(200, blob, mime)
                return self._json(404, {"error": "logo not found"})
            if p == "/api/system/brand/profiles":
                return self._json(200, br.list_profiles())
            if p == "/api/dock/status":
                force = (parse_qs(u.query).get("force", ["0"])[0] == "1")
                return self._json(200, dock_status(force=force))
            if p == "/api/dock/log":
                return self._json(200, list(reversed(dw.read_log())))
            if p == "/wipe-log.csv":
                raw = open(dw.LOG, "rb").read() if os.path.isfile(dw.LOG) else (",".join(dw.COLS) + "\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header("Content-Disposition", 'attachment; filename="wipe-log.csv"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if p == "/api/pc/info":
                return self._json(200, pw.pc_overview())
            if p == "/api/build/disks":
                force = (parse_qs(u.query).get("force", ["0"])[0] == "1")
                with JOB_LOCK:
                    jrun = bool(JOB_STATE["running"])
                return self._json(200, sb.list_disks(job_running=jrun, force_smart=force))
            if p == "/api/build/variants":
                return self._json(200, sb.list_variants())
            if p == "/api/drivers/audit":
                force = qs.get("force", ["0"])[0] == "1"
                if force or not AUDIT_CACHE["data"] or time.time() - AUDIT_CACHE["ts"] > 60:
                    AUDIT_CACHE["data"] = dm.audit()
                    AUDIT_CACHE["ts"] = time.time()
                return self._json(200, AUDIT_CACHE["data"])
            if p == "/api/drivers/vendors":
                return self._json(200, dm.load_vendors())
            if p == "/api/drivers/updates":
                force = qs.get("force", ["0"])[0] == "1"
                return self._json(200, dm.check_updates(force=force))
            if p == "/api/drivers/search":
                return self._json(200, dm.search_catalog(
                    qs.get("q", [""])[0],
                    vendor=qs.get("vendor", ["all"])[0],
                    force=(qs.get("force", ["0"])[0] == "1"),
                ))
            if p == "/api/net/status":
                return self._json(200, nm.get_status())
            if p == "/api/net/scan":
                return self._json(200, nm.scan_wifi())
            if p == "/api/net/portal":
                return self._json(200, nm.check_captive_portal())
            if p == "/api/wifi/stick":
                return self._json(200, nm.load_stick_wifi(mask_psk=True))
            if p == "/api/wifi/host-profiles":
                return self._json(200, nm.list_host_wifi_profiles())
            if p == "/api/export/usb":
                return self._json(200, ue.list_usb_targets())
            if p == "/api/wim/info":
                return self._json(200, wm.current_wim_info())
            if p == "/api/wim/check":
                return self._json(200, wm.check_microsoft_latest())
            if p == "/api/linux/status":
                return self._json(200, sb.linux_image_status(check_remote=(qs.get("remote", ["0"])[0] == "1")))
            if p == "/api/job":
                with JOB_LOCK:
                    out = dict(JOB_STATE)
                    out["logs"] = list(JOB_STATE["logs"])
                return self._json(200, out)
            if p == "/api/system":
                return self._json(200, sys_info())
            if p == "/api/system/license":
                return self._json(200, {
                    "license": ver.LICENSE_NAME,
                    "copyright": ver.COPYRIGHT,
                    "text": ver.get_license_text(),
                })
            return self._json(404, {"error": "Not found"})
        except Exception as e:
            return self._json(500, {"error": str(e)})

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        try:
            body = self._body()
            if p == "/api/dock/wipe":
                serial = body.get("serial", "")
                if not serial:
                    return self._json(400, {"error": "serial required"})
                start_dock_wipe(serial, note=body.get("note", ""), force_killdisk=bool(body.get("force_killdisk", False)))
                return self._json(200, {"ok": True})
            if p == "/api/dock/cancel":
                dw.cancel_wipe()
                return self._json(200, {"ok": True})
            if p == "/api/dock/flag-destroy":
                serial = body.get("serial", "")
                if not serial:
                    return self._json(400, {"error": "serial required"})
                row = dw.cmd_flag_destroy(serial, note=body.get("note", "Flagged for physical destruction by operator"))
                DOCK_STATE.update(phase="idle", pct=0, step="", error="")
                return self._json(200, {"ok": True, "row": row})
            if p == "/api/pc/start":
                mode = body.get("mode", "auto")
                auto_reboot = bool(body.get("auto_reboot", True))
                _start_job(
                    "pcwipe",
                    f"WipeBench 2.0 ({mode}) — This PC",
                    lambda: pw.run_pc_workflow(
                        mode=mode, auto_reboot=auto_reboot,
                        log_cb=_job_log, progress_cb=_job_prog,
                    ),
                )
                return self._json(200, {"ok": True})
            if p == "/api/pc/cancel":
                _job_log("Cancel requested by operator...")
                dw.cancel_wipe()
                return self._json(200, {"ok": True})
            if p == "/api/build/verify-custom":
                return self._json(200, sb.verify_custom_passphrase(
                    body.get("passphrase", ""),
                    payload_id=body.get("payload_id", ""),
                ))
            if p == "/api/custom/build":
                return self._json(200, cp.build_encrypted_payload(
                    body.get("cfg") or {},
                    body.get("passphrase", ""),
                    payload_name=body.get("payload_name", ""),
                    delete_plaintext=bool(body.get("delete_plaintext", False)),
                    preserve_from_id=body.get("preserve_from_id", ""),
                    preserve_passphrase=body.get("preserve_passphrase", ""),
                    rename_from_id=body.get("rename_from_id", ""),
                    keep_extras=bool(body.get("keep_extras", True)),
                ))
            if p == "/api/custom/load":
                return self._json(200, cp.load_encrypted_payload_meta(
                    body.get("passphrase", ""),
                    payload_id=body.get("payload_id", ""),
                ))
            if p == "/api/custom/delete":
                return self._json(200, cp.delete_custom_payload(body.get("payload_id", "")))
            if p == "/api/custom/export-usb":
                return self._json(200, cp.export_enc_to_usb(
                    body.get("part", ""),
                    payload_id=body.get("payload_id", ""),
                ))
            if p == "/api/custom/import-usb":
                return self._json(200, cp.import_enc_from_usb(body.get("part", "")))
            if p == "/api/build/start":
                dev = body.get("dev", "")
                variant = body.get("variant", "standard")
                drivers_mode = body.get("drivers_mode", "full")
                custom_payload = body.get("custom_payload", "")
                include_custom = bool(body.get("include_custom", False)) or bool(custom_payload)
                custom_passphrase = body.get("custom_passphrase", "")
                skip_payload = bool(body.get("skip_payload", False))
                brand_profile = body.get("brand_profile", "")
                apply_brand = bool(body.get("apply_brand", False)) or bool(brand_profile)
                include_wifi = bool(body.get("include_wifi", False))
                if include_custom and not skip_payload:
                    sb.verify_custom_passphrase(custom_passphrase, payload_id=custom_payload)
                _start_job(
                    "build",
                    f"Build WipeBench ({variant}, {drivers_mode}) on {dev}",
                    lambda: sb.build_stick(
                        dev, variant=variant, drivers_mode=drivers_mode,
                        include_custom=include_custom, custom_payload=custom_payload,
                        custom_passphrase=custom_passphrase,
                        skip_payload=skip_payload, apply_brand=apply_brand, brand_profile=brand_profile,
                        include_wifi=include_wifi,
                        log_cb=_job_log, progress_cb=_job_prog,
                    ),
                )
                return self._json(200, {"ok": True})
            if p == "/api/build/check-stick":
                dev = body.get("dev", "")
                variant = body.get("variant", "standard")
                if not dev:
                    return self._json(400, {"error": "dev is required"})
                return self._json(200, sb.inspect_stick(dev, variant=variant))
            if p == "/api/build/upgrade":
                dev = body.get("dev", "")
                variant = body.get("variant", "standard")
                drivers_mode = body.get("drivers_mode", "full")
                include_wim = bool(body.get("include_wim", False))
                include_kiosk = bool(body.get("include_kiosk", True))
                custom_payload = body.get("custom_payload", "")
                include_custom = bool(body.get("include_custom", False)) or bool(custom_payload)
                custom_passphrase = body.get("custom_passphrase", "")
                force_p2 = bool(body.get("force_p2", False))
                brand_profile = body.get("brand_profile", "")
                apply_brand = bool(body.get("apply_brand", False)) or bool(brand_profile)
                include_wifi = bool(body.get("include_wifi", False))
                if include_custom:
                    sb.verify_custom_passphrase(custom_passphrase, payload_id=custom_payload)
                _start_job(
                    "upgrade",
                    f"Upgrade WipeBench Stick ({variant}, {drivers_mode}) on {dev}",
                    lambda: sb.upgrade_stick(
                        dev, variant=variant, drivers_mode=drivers_mode,
                        include_wim=include_wim, include_kiosk=include_kiosk,
                        include_custom=include_custom, custom_payload=custom_payload,
                        custom_passphrase=custom_passphrase,
                        force_p2=force_p2, apply_brand=apply_brand, brand_profile=brand_profile,
                        include_wifi=include_wifi,
                        log_cb=_job_log, progress_cb=_job_prog,
                    ),
                )
                return self._json(200, {"ok": True})
            if p == "/api/build/sync":
                dev = body.get("dev", "")
                drivers_mode = body.get("drivers_mode", "full")
                _start_job(
                    "sync",
                    f"Sync Drivers ({drivers_mode}) to {dev}",
                    lambda: sb.sync_drivers_to_stick(
                        dev, drivers_mode=drivers_mode, log_cb=_job_log, progress_cb=_job_prog,
                    ),
                )
                return self._json(200, {"ok": True})
            if p == "/api/drivers/download-batch":
                packs = body.get("packs") or []
                if not packs:
                    return self._json(400, {"error": "packs list required"})
                def run_batch():
                    ok_n, fail_n = 0, 0
                    total = len(packs)
                    for idx, pk in enumerate(packs, 1):
                        _job_prog(int(100 * (idx - 1) / total), f"[{idx}/{total}] Updating {pk.get('model','pack')}…")
                        try:
                            dm.download_pack(
                                vendor=pk.get("vendor", "Dell"),
                                model=pk.get("model", ""),
                                url=pk.get("url", ""),
                                version=pk.get("version", ""),
                                released=pk.get("released", ""),
                                skus=pk.get("skus", ""),
                                md5=pk.get("md5", ""),
                                sha256=pk.get("sha256", ""),
                                folder_name=pk.get("folder_name", ""),
                                page_url=pk.get("page_url", ""),
                                log_cb=_job_log,
                            )
                            ok_n += 1
                        except Exception as e:
                            _job_log(f"ERROR updating {pk.get('model','')}: {e}")
                            fail_n += 1
                    _job_prog(95, "Rebuilding SKU index…")
                    try:
                        dm.rebuild_sku_index()
                    except Exception as e:
                        _job_log(f"SKU index note: {e}")
                    _job_prog(100, f"Batch complete: {ok_n} updated, {fail_n} failed")
                    return {"updated": ok_n, "failed": fail_n, "total": total}
                _start_job("driver_batch", f"Update {len(packs)} Driver Pack(s)", run_batch)
                return self._json(200, {"ok": True})
            if p == "/api/drivers/download":
                model = body.get("model", "")
                url = body.get("url", "")
                if not model or not url:
                    return self._json(400, {"error": "model and url required"})
                _start_job(
                    "driver_dl",
                    f"Download Driver Pack: {model}",
                    lambda: dm.download_pack(
                        vendor=body.get("vendor", "Dell"),
                        model=model, url=url,
                        version=body.get("version", ""),
                        released=body.get("released", ""),
                        skus=body.get("skus", ""),
                        md5=body.get("md5", ""),
                        sha256=body.get("sha256", ""),
                        folder_name=body.get("folder_name", ""),
                        page_url=body.get("page_url", ""),
                        log_cb=_job_log,
                    ),
                )
                return self._json(200, {"ok": True})
            if p == "/api/drivers/vendors":
                v = dm.save_custom_vendor(
                    name=body.get("name", ""),
                    dmi_patterns=body.get("dmi_patterns"),
                    folder_prefixes=body.get("folder_prefixes"),
                    catalog_url=body.get("catalog_url", ""),
                )
                return self._json(200, {"ok": True, "vendor": v})
            if p == "/api/drivers/vendors/delete":
                ok = dm.delete_custom_vendor(body.get("id", ""))
                return self._json(200, {"ok": ok})
            if p == "/api/drivers/delete":
                res = dm.delete_pack(body.get("folder", ""))
                AUDIT_CACHE["ts"] = 0
                return self._json(200, res)
            if p == "/api/drivers/import":
                vendor = body.get("vendor", "")
                model = body.get("model", "")
                source = body.get("source", "")
                if not vendor or not model or not source:
                    return self._json(400, {"error": "vendor, model, and source required"})
                def _run_imp():
                    res = dm.import_custom_pack(
                        vendor=vendor, model=model, source=source,
                        version=body.get("version", ""),
                        skus=body.get("skus", ""),
                        match_pattern=body.get("match_pattern", ""),
                        match_on=body.get("match_on", "model"),
                        log_cb=_job_log,
                    )
                    AUDIT_CACHE["ts"] = 0
                    return res
                _start_job("driver_import", f"Import Driver Pack: {vendor} {model}", _run_imp)
                return self._json(200, {"ok": True})
            if p == "/api/drivers/rebuild-generic":
                _start_job("generic", "Rebuild .generic fallback driver tiers", lambda: dm.rebuild_generic(log_cb=_job_log))
                return self._json(200, {"ok": True})
            if p == "/api/drivers/rebuild-sku":
                n = dm.rebuild_sku_index()
                AUDIT_CACHE["ts"] = 0
                return self._json(200, {"ok": True, "skus": n})
            if p == "/api/net/wifi":
                return self._json(200, nm.connect_wifi(body.get("ssid", ""), body.get("password", "")))
            if p == "/api/net/forget":
                return self._json(200, nm.forget_wifi(body.get("ssid", "")))
            if p == "/api/net/eth":
                return self._json(200, nm.set_ethernet(
                    body.get("mode", "dhcp"), body.get("address", ""),
                    body.get("gateway", ""), body.get("dns", ""),
                ))
            if p == "/api/net/open-portal":
                return self._json(200, nm.open_captive_portal(body.get("url", "")))
            if p == "/api/net/close-portal":
                return self._json(200, nm.close_captive_portal())
            if p == "/api/wifi/stick/add":
                return self._json(200, nm.add_stick_wifi(
                    body.get("ssid", ""), body.get("psk", ""), body.get("security", ""),
                ))
            if p == "/api/wifi/stick/delete":
                return self._json(200, nm.delete_stick_wifi(body.get("ssid", "")))
            if p == "/api/wifi/import-host":
                return self._json(200, nm.import_host_wifi_profiles(body.get("ssids") or []))
            if p == "/api/wifi/import-xml":
                return self._json(200, nm.import_windows_wifi_xmls(body.get("files") or []))
            if p == "/api/wifi/host-profile":
                return self._json(200, nm.get_host_wifi_profile(body.get("ssid", "")))
            if p == "/api/export/usb":
                return self._json(200, ue.export_logs(body.get("part", "")))
            if p == "/api/wim/update":
                _start_job(
                    "wim_update",
                    "Download Latest Windows 11 Business WIM from Microsoft",
                    lambda: wm.download_and_update_wim(log_cb=_job_log, progress_cb=_job_prog),
                )
                return self._json(200, {"ok": True})
            if p == "/api/linux/download":
                _start_job(
                    "linux_dl",
                    "Download Latest Linux OS Image + EFI from GitHub Release",
                    lambda: sb.download_linux_release(log_cb=_job_log, progress_cb=_job_prog),
                )
                return self._json(200, {"ok": True})
            if p == "/api/linux/build-wsl":
                _start_job(
                    "linux_build",
                    "Build Clean Generic Linux OS Image Locally",
                    lambda: sb.build_linux_wsl(log_cb=_job_log, progress_cb=_job_prog),
                )
                return self._json(200, {"ok": True})
            if p == "/api/system/wipe-policy":
                return self._json(200, dw.save_wipe_policy(
                    firmware_purge_first=bool(body.get("firmware_purge_first", True)),
                    overwrite_method=body.get("overwrite_method", "zero"),
                    verify_mode=body.get("verify_mode", "last"),
                ))
            if p == "/api/system/brand":
                return self._json(200, br.save_brand(
                    org_name=body.get("org_name", ""),
                    app_title=body.get("app_title", "WIPEBENCH KIOSK"),
                    policy_name=body.get("policy_name", "Media Sanitization Policy"),
                    accent_color=body.get("accent_color", ""),
                    profile_id=body.get("profile_id", ""),
                    profile_name=body.get("profile_name", ""),
                    set_active=bool(body.get("set_active", False)),
                ))
            if p == "/api/system/brand/logo":
                return self._json(200, br.save_logo(
                    body.get("data_url", ""),
                    mime=body.get("mime", "image/png"),
                    profile_id=body.get("profile_id", ""),
                    profile_name=body.get("profile_name", ""),
                ))
            if p == "/api/system/brand/activate":
                return self._json(200, br.activate_profile(body.get("profile_id", "")))
            if p == "/api/system/brand/delete":
                return self._json(200, br.delete_profile(body.get("profile_id", "")))
            if p == "/api/system/brand/reset":
                return self._json(200, br.reset_brand())
            if p == "/api/system/git-update":
                res = git_self_update(force=bool(body.get("force", False)))
                if res.get("restarting"):
                    if IS_WINDOWS:
                        def _win_restart():
                            subprocess.Popen([sys.executable] + sys.argv, cwd=os.getcwd())
                            os._exit(0)
                        threading.Timer(1.2, _win_restart).start()
                    else:
                        threading.Timer(1.5, lambda: subprocess.run(["systemctl", "restart", "wipebench-station"])).start()
                return self._json(200, res)
            if p == "/api/system/reboot":
                if IS_WINDOWS:
                    threading.Timer(1.0, lambda: subprocess.run(["shutdown.exe", "/r", "/t", "2"])).start()
                else:
                    threading.Timer(1.0, lambda: subprocess.run(["systemctl", "reboot"])).start()
                return self._json(200, {"ok": True})
            if p in ("/api/system/poweroff", "/api/system/shutdown"):
                if IS_WINDOWS:
                    threading.Timer(1.0, lambda: subprocess.run(["shutdown.exe", "/s", "/t", "2"])).start()
                else:
                    threading.Timer(1.0, lambda: (subprocess.run(["sync"], check=False), subprocess.run(["systemctl", "poweroff"]))).start()
                return self._json(200, {"ok": True})
            return self._json(404, {"error": "Not found"})
        except Exception as e:
            return self._json(400, {"error": str(e)})


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"WipeBench Kiosk {ver.VERSION_STR} listening on http://{a.host}:{a.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
