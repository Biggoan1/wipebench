#!/usr/bin/env python3
"""usbexport.py - Safely export WipeBench Kiosk CSV logs & wipe certificates to a USB drive."""
import csv, json, os, shutil, subprocess, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dockwipe as dw
import jmnvme as jm
import stickbuilder as sb

IS_WINDOWS = (os.name == "nt")
CERT_DIR = dw.CERT_DIR
ALLOWED_FS = {"vfat", "exfat", "ntfs", "ext4", "ext3", "fat32"}


def list_usb_targets():
    """Return mountable partitions on non-boot, non-dock USB drives (Linux & Windows)."""
    if IS_WINDOWS:
        ps = (
            "$out = @(); "
            "foreach ($d in (Get-Disk | Where-Object { $_.BusType -eq 'USB' -and -not $_.IsBoot -and -not $_.IsSystem })) { "
            "  foreach ($p in (Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue | Where-Object { $_.DriveLetter })) { "
            "    $v = Get-Volume -DriveLetter $p.DriveLetter -ErrorAction SilentlyContinue; "
            "    $out += [pscustomobject]@{ path=($p.DriveLetter + ':\\'); disk=('\\\\.\\PhysicalDrive' + $d.Number); "
            "      model=$d.FriendlyName; label=$(if($v.FileSystemLabel){$v.FileSystemLabel}else{'(unlabeled)'}); "
            "      fstype=$(if($v.FileSystem){$v.FileSystem.ToLower()}else{'ntfs'}); "
            "      size_gb=[math]::Round($p.Size/1GB,1); mountpoint=($p.DriveLetter + ':\\') } "
            "  } "
            "}; ConvertTo-Json -InputObject @($out) -Compress"
        )
        try:
            raw = subprocess.check_output(
                ["powershell.exe", "-NoProfile", "-Command", ps],
                text=True, stderr=subprocess.DEVNULL, timeout=15,
            ).strip()
            data = json.loads(raw) if raw else []
            return data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
        except Exception:
            return []
    protected = sb._boot_disks()
    out = subprocess.check_output(
        ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TRAN,MODEL,VENDOR,TYPE,FSTYPE,LABEL,MOUNTPOINT"],
        text=True,
    )
    data = json.loads(out)
    targets = []
    for d in data.get("blockdevices", []):
        if d.get("type") != "disk":
            continue
        name = d["name"]
        if name in protected:
            continue
        if (d.get("tran") or "").lower() != "usb":
            continue
        vid, _ = jm.usb_ids(d["path"]) if name.startswith("sd") else (None, None)
        if vid == jm.JMICRON_VID:
            continue
        model = (d.get("model") or d.get("vendor") or "USB Drive").strip()
        for p in (d.get("children") or []):
            fs = (p.get("fstype") or "").lower()
            if fs not in ALLOWED_FS:
                continue
            targets.append({
                "path": p["path"],
                "disk": d["path"],
                "model": model,
                "label": p.get("label") or "(unlabeled)",
                "fstype": fs,
                "size_gb": round(int(p.get("size") or 0) / 1e9, 1),
                "mountpoint": p.get("mountpoint") or "",
            })
    return targets


def export_logs(part_dev):
    targets = {t["path"]: t for t in list_usb_targets()}
    if part_dev not in targets:
        raise RuntimeError(f"Refusing {part_dev}: not an eligible USB storage partition")
    t = targets[part_dev]

    mounted_by_us = False
    mnt = t["mountpoint"]
    if not mnt:
        mnt = tempfile.mkdtemp(prefix="wb-logexp-")
        cmd = ["mount", "-t", "ntfs-3g", part_dev, mnt] if t["fstype"] == "ntfs" else ["mount", part_dev, mnt]
        subprocess.run(cmd, check=True)
        mounted_by_us = True

    try:
        stamp = time.strftime("%Y-%m-%d_%H%M%S")
        folder_name = f"WipeBench-Logs-{stamp}"
        dst = os.path.join(mnt, folder_name)
        os.makedirs(dst, exist_ok=True)
        files_copied = 0
        total_bytes = 0

        if os.path.isfile(dw.LOG):
            shutil.copy2(dw.LOG, os.path.join(dst, "wipe-log.csv"))
            files_copied += 1
            total_bytes += os.path.getsize(dw.LOG)

        if os.path.isdir(CERT_DIR):
            cert_dst = os.path.join(dst, "certificates")
            certs = [f for f in sorted(os.listdir(CERT_DIR)) if os.path.isfile(os.path.join(CERT_DIR, f))]
            if certs:
                os.makedirs(cert_dst, exist_ok=True)
                for fn in certs:
                    sp = os.path.join(CERT_DIR, fn)
                    shutil.copy2(sp, os.path.join(cert_dst, fn))
                    files_copied += 1
                    total_bytes += os.path.getsize(sp)

        rows = dw.read_log()
        ok_n = sum(1 for r in rows if (r.get("result") or "").startswith("success"))
        vendor, model, serial = dw.host_info()
        try:
            import version as ver
            ver_str = ver.VERSION_STR
        except Exception:
            ver_str = "unknown"
        try:
            import brand as br
            bcfg = br.load_brand()
            hdr = f"{bcfg['org_name']} — WipeBench Kiosk Log Export" if bcfg.get("org_name") else "WipeBench Kiosk — Log Export"
        except Exception:
            hdr = "WipeBench Kiosk — Log Export"
        summary = (
            f"{hdr}\n"
            f"Kiosk Build   : {ver_str}\n"
            f"Exported (UTC): {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
            f"Kiosk Host    : {vendor} {model} (SN {serial})\n"
            f"Total Wipes   : {len(rows)} ({ok_n} success, {len(rows) - ok_n} failed)\n"
            f"Files Copied  : {files_copied}\n"
        )
        with open(os.path.join(dst, "SUMMARY.txt"), "w", encoding="utf-8") as f:
            f.write(summary)
        files_copied += 1

        if not IS_WINDOWS:
            subprocess.run(["sync"], check=False)
        return {
            "part": part_dev,
            "label": t["label"],
            "folder": folder_name,
            "files_copied": files_copied,
            "total_kb": round(total_bytes / 1024, 1),
            "safe_to_remove": True,
        }
    finally:
        if mounted_by_us and not IS_WINDOWS:
            subprocess.run(["umount", mnt], check=False)
            shutil.rmtree(mnt, ignore_errors=True)
