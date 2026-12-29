#!/usr/bin/env python3
"""winreimage.py - Pure-Linux Windows 11 UEFI Reimager (ZERO WinPE required).

Given a target block device (NVMe, SATA, or loop device) and an install.wim:
  1. Creates clean GPT layout: P1 260 MiB FAT32 ESP, P2 16 MiB MSR, P3 rest NTFS Windows
  2. Applies Windows 11 edition index directly with wimlib-imagex (NTFS ACLs/WOF native)
  3. Populates EFI/Microsoft/Boot/* + EFI/Boot/bootx64.efi from applied Windows/Boot/EFI
  4. Generates a valid UEFI BCD registry hive straight from Windows/System32/config/BCD-Template
     using python3-hivex with exact GPT Disk GUID + Partition GUIDs (no bcdboot/bcdedit/WinPE!)
  5. Optional driver staging (C:\\Windows\\Setup\\Drivers) + Panther\\Unattend.xml specialize
     pass running pnputil /add-driver /subdirs /install automatically before OOBE
  6. Registers "Windows Boot Manager" in UEFI NVRAM via efibootmgr (skipped on loop devices)
"""
import argparse, os, re, shutil, struct, subprocess, sys, tempfile, time, uuid
try:
    import hivex
except ImportError:
    hivex = None  # Only required on Linux Live USB for pure-Linux UEFI BCD generation

BOOTMGR_GUID = "{9dea862c-5cdd-4e70-acc1-f32b344d4795}"
BOOTLOADER_SETTINGS_GUID = "{6efb52bf-1766-41db-a6b3-0ee5eff72bd7}"
GLOBAL_SETTINGS_GUID = "{7ea2e1ac-2e61-4728-aaa3-896d9d0a9f0e}"


def run(cmd, check=True):
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, check=check)


def part_path(disk, num):
    return f"{disk}p{num}" if disk[-1].isdigit() else f"{disk}{num}"


def get_gpt_guids(disk, efi_num=1, win_num=3):
    out_disk = subprocess.check_output(["sgdisk", "-p", disk], text=True)
    dm = re.search(r"Disk identifier \(GUID\):\s*([0-9A-Fa-f-]+)", out_disk)
    if not dm:
        raise RuntimeError(f"Could not read GPT Disk GUID from {disk}")
    disk_guid = dm.group(1).strip()

    def part_guid(n):
        out = subprocess.check_output(["sgdisk", "-i", str(n), disk], text=True)
        pm = re.search(r"Partition unique GUID:\s*([0-9A-Fa-f-]+)", out)
        if not pm:
            raise RuntimeError(f"Could not read GPT Partition {n} GUID from {disk}")
        return pm.group(1).strip()

    return disk_guid, part_guid(efi_num), part_guid(win_num)


def make_gpt_device_element(disk_guid, part_guid):
    """Build Microsoft's 88-byte BCD_DEVICE_DATA binary blob for a GPT partition."""
    # Offset  0 (16B): parent GUID (zeros)
    # Offset 16 ( 4B): DeviceType = 6 (BCD_DEVICE_PARTITION)
    # Offset 20 ( 4B): AdditionalOptions = 0
    # Offset 24 ( 4B): Size = 0x48 (72 bytes)
    # Offset 28 ( 4B): Padding = 0
    # Offset 32 (16B): Partition unique GUID (mixed-endian UUID bytes_le)
    # Offset 48 ( 4B): PartitionType = 0 (GPT)
    # Offset 52 ( 4B): Padding = 0
    # Offset 56 (16B): Disk GUID (mixed-endian UUID bytes_le)
    # Offset 72 (16B): Trailing zeros
    p_bytes = uuid.UUID(part_guid).bytes_le
    d_bytes = uuid.UUID(disk_guid).bytes_le
    blob = (
        b"\x00" * 16
        + struct.pack("<IIII", 6, 0, 0x48, 0)
        + p_bytes
        + struct.pack("<II", 0, 0)
        + d_bytes
        + b"\x00" * 16
    )
    assert len(blob) == 88
    return blob


def utf16_sz(s):
    return (s + "\x00").encode("utf-16le")


def utf16_multi_sz(items):
    return ("".join(x + "\x00" for x in items) + "\x00").encode("utf-16le")


def set_elem(h, elems_node, elem_id, reg_type, raw_bytes):
    child = h.node_get_child(elems_node, elem_id)
    if child is None:
        child = h.node_add_child(elems_node, elem_id)
    h.node_set_value(child, {"key": "Element", "t": reg_type, "value": raw_bytes})


def build_uefi_bcd(template_path, out_bcd_path, disk_guid, efi_part_guid, win_part_guid, desc="Windows 11"):
    """Build a bootable UEFI Windows 11 BCD hive straight from Microsoft's BCD-Template."""
    shutil.copy2(template_path, out_bcd_path)
    h = hivex.Hivex(out_bcd_path, write=True)
    root = h.root()
    # Mark BCD hive as an official Windows System Store (required by spbcd.dll during specialize)
    desc_node = h.node_get_child(root, "Description") or h.node_add_child(root, "Description")
    h.node_set_value(desc_node, {"key": "KeyName", "t": 1, "value": utf16_sz("BCD00000000")})
    h.node_set_value(desc_node, {"key": "System", "t": 4, "value": struct.pack("<I", 1)})
    h.node_set_value(desc_node, {"key": "TreatAsSystem", "t": 4, "value": struct.pack("<I", 1)})
    objs = h.node_get_child(root, "Objects")
    if objs is None:
        raise RuntimeError("Invalid BCD-Template: missing Objects node")

    os_guid = "{" + str(uuid.uuid4()) + "}"
    efi_dev = make_gpt_device_element(disk_guid, efi_part_guid)
    win_dev = make_gpt_device_element(disk_guid, win_part_guid)

    # 1. Configure {bootmgr}
    bm = h.node_get_child(objs, BOOTMGR_GUID)
    if bm is None:
        bm = h.node_add_child(objs, BOOTMGR_GUID)
        dnode = h.node_add_child(bm, "Description")
        h.node_set_value(dnode, {"key": "Type", "t": 4, "value": struct.pack("<I", 0x10100002)})
    bm_el = h.node_get_child(bm, "Elements") or h.node_add_child(bm, "Elements")
    set_elem(h, bm_el, "11000001", 3, efi_dev)
    set_elem(h, bm_el, "12000002", 1, utf16_sz(r"\EFI\Microsoft\Boot\bootmgfw.efi"))
    set_elem(h, bm_el, "12000004", 1, utf16_sz("Windows Boot Manager"))
    set_elem(h, bm_el, "12000005", 1, utf16_sz("en-US"))
    set_elem(h, bm_el, "14000006", 7, utf16_multi_sz([GLOBAL_SETTINGS_GUID]))
    set_elem(h, bm_el, "23000003", 1, utf16_sz(os_guid))
    set_elem(h, bm_el, "24000001", 7, utf16_multi_sz([os_guid]))
    set_elem(h, bm_el, "25000004", 3, struct.pack("<Q", 0))  # timeout = 0s

    # 2. Create fresh UEFI Windows OS Loader object (type 0x10200003)
    os_node = h.node_add_child(objs, os_guid)
    os_desc = h.node_add_child(os_node, "Description")
    h.node_set_value(os_desc, {"key": "Type", "t": 4, "value": struct.pack("<I", 0x10200003)})
    os_el = h.node_add_child(os_node, "Elements")
    set_elem(h, os_el, "11000001", 3, win_dev)                                  # ApplicationDevice
    set_elem(h, os_el, "12000002", 1, utf16_sz(r"\Windows\system32\winload.efi"))  # ApplicationPath
    set_elem(h, os_el, "12000004", 1, utf16_sz(desc))                           # Description
    set_elem(h, os_el, "12000005", 1, utf16_sz("en-US"))                        # PreferredLocale
    set_elem(h, os_el, "14000006", 7, utf16_multi_sz([BOOTLOADER_SETTINGS_GUID]))  # Inherit
    set_elem(h, os_el, "21000001", 3, win_dev)                                  # OSDevice
    set_elem(h, os_el, "22000002", 1, utf16_sz(r"\Windows"))                    # SystemRoot
    set_elem(h, os_el, "250000c2", 3, struct.pack("<Q", 1))                     # BootMenuPolicy = Standard

    h.commit(out_bcd_path)
    print(f"Built UEFI BCD {out_bcd_path} -> OS {os_guid} (disk={disk_guid}, efi={efi_part_guid}, win={win_part_guid})", flush=True)
    return os_guid


def write_driver_unattend(win_mnt, drivers_dir=None, drivers_dirs=None):
    """Write Panther/Unattend.xml to install staged drivers via pnputil during specialize pass (before OOBE)."""
    setup_drv = os.path.join(win_mnt, "Windows", "Setup", "Drivers")
    scripts_dir = os.path.join(win_mnt, "Windows", "Setup", "Scripts")
    panther_dir = os.path.join(win_mnt, "Windows", "Panther")
    os.makedirs(setup_drv, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)
    os.makedirs(panther_dir, exist_ok=True)

    stage_list = []
    if drivers_dirs:
        for idx, item in enumerate(drivers_dirs):
            if isinstance(item, (tuple, list)) and len(item) == 2:
                lbl, p = item
            else:
                p = item
                lbl = f"pack_{idx}"
            if p and (os.path.isdir(p) or (os.path.isfile(p) and p.lower().endswith(".wim"))):
                stage_list.append((lbl, p))
    elif drivers_dir and (os.path.isdir(drivers_dir) or (os.path.isfile(drivers_dir) and drivers_dir.lower().endswith(".wim"))):
        stage_list.append((None, drivers_dir))

    for lbl, p in stage_list:
        dst = os.path.join(setup_drv, lbl) if lbl else setup_drv
        os.makedirs(dst, exist_ok=True)
        wim_file = None
        if os.path.isfile(p) and p.lower().endswith(".wim"):
            wim_file = p
        elif os.path.isdir(p) and os.path.isfile(os.path.join(p, "drivers.wim")):
            wim_file = os.path.join(p, "drivers.wim")
        if wim_file:
            print(f"Applying driver WIM {wim_file} -> {dst} ...", flush=True)
            run(["wimlib-imagex", "apply", wim_file, "1", dst])
        else:
            print(f"Staging driver pack {p} -> {dst} ...", flush=True)
            run(["rsync", "-a", p.rstrip("/") + "/", dst.rstrip("/") + "/"])

    cmd_path = os.path.join(scripts_dir, "InstallDrivers.cmd")
    with open(cmd_path, "w", encoding="ascii", newline="\r\n") as f:
        f.write(
            "@echo off\r\n"
            "set LOG=C:\\Windows\\Setup\\wipebench-drivers.log\r\n"
            "echo WipeBench Pure-Linux Reimage Specialize Pass > \"%LOG%\"\r\n"
            "date /t >> \"%LOG%\" & time /t >> \"%LOG%\"\r\n"
            "if exist C:\\Windows\\Setup\\Drivers (\r\n"
            "  pnputil /add-driver C:\\Windows\\Setup\\Drivers\\*.inf /subdirs /install >> \"%LOG%\" 2>&1\r\n"
            "  rmdir /s /q C:\\Windows\\Setup\\Drivers >> \"%LOG%\" 2>&1\r\n"
            ")\r\n"
            "echo DONE >> \"%LOG%\"\r\n"
            "exit /b 0\r\n"
        )

    unattend = """<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend">
  <settings pass="specialize">
    <component name="Microsoft-Windows-Deployment" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
      <RunSynchronous>
        <RunSynchronousCommand wcm:action="add">
          <Order>1</Order>
          <Description>WipeBench Driver Install (pnputil)</Description>
          <Path>cmd /c C:\\Windows\\Setup\\Scripts\\InstallDrivers.cmd</Path>
        </RunSynchronousCommand>
      </RunSynchronous>
    </component>
  </settings>
</unattend>
"""
    with open(os.path.join(panther_dir, "Unattend.xml"), "w", encoding="utf-8") as f:
        f.write(unattend)
    print("Wrote Panther/Unattend.xml + Setup/Scripts/InstallDrivers.cmd", flush=True)


def stage_custom_payload(win_mnt, custom_dir):
    """Stage optional Custom Payload (Bootstrap.ps1, Install-Apps.ps1, Wifi/*.xml, unattend.xml) onto Windows NTFS.

    Preserves WipeBench's InstallDrivers.cmd specialize command even when using a custom unattend.xml.
    """
    if not custom_dir or not os.path.isdir(custom_dir):
        return
    scripts_dst = os.path.join(win_mnt, "Distrib", "Scripts")
    wifi_dst = os.path.join(win_mnt, "Windows", "Setup", "Scripts", "Wifi")
    panther_dst = os.path.join(win_mnt, "Windows", "Panther")
    os.makedirs(scripts_dst, exist_ok=True)
    os.makedirs(panther_dst, exist_ok=True)

    for fn in ("Bootstrap.ps1", "Install-Apps.ps1"):
        sp = os.path.join(custom_dir, fn)
        if os.path.isfile(sp):
            shutil.copy2(sp, os.path.join(scripts_dst, fn))

    extra_scripts = os.path.join(custom_dir, "Scripts")
    if os.path.isdir(extra_scripts):
        run(["rsync", "-a", extra_scripts.rstrip("/") + "/", scripts_dst.rstrip("/") + "/"])

    wifi_src = os.path.join(custom_dir, "Wifi")
    if os.path.isdir(wifi_src):
        os.makedirs(wifi_dst, exist_ok=True)
        for fn in os.listdir(wifi_src):
            if fn.lower().endswith(".xml"):
                shutil.copy2(os.path.join(wifi_src, fn), os.path.join(wifi_dst, fn))

    # Merge custom unattend.xml while ensuring InstallDrivers.cmd still runs in specialize
    unattend_src = os.path.join(custom_dir, "unattend.xml")
    if not os.path.isfile(unattend_src):
        unattend_src = os.path.join(custom_dir, "Unattend.xml")
    if os.path.isfile(unattend_src):
        txt = open(unattend_src, "r", encoding="utf-8-sig").read()
        if "InstallDrivers.cmd" not in txt:
            drv_cmd = (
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
            )
            if '<settings pass="specialize">' in txt:
                txt = txt.replace('<settings pass="specialize">', '<settings pass="specialize">\n' + drv_cmd, 1)
            elif "</unattend>" in txt:
                txt = txt.replace("</unattend>", f'  <settings pass="specialize">\n{drv_cmd}  </settings>\n</unattend>', 1)
        with open(os.path.join(panther_dst, "Unattend.xml"), "w", encoding="utf-8") as f:
            f.write(txt)
    print(f"Staged Custom Payload from {custom_dir} -> C:\\Distrib\\Scripts + Panther\\Unattend.xml", flush=True)


def reimage_disk(disk, wim_path, index=5, drivers_dir=None, drivers_dirs=None, custom_dir=None, register_nvram=False):
    t0 = time.time()
    print(f"=== Pure-Linux Windows 11 Reimage: {disk} <- {wim_path} (index {index}) ===", flush=True)

    # 1. Partition GPT (P1 260 MiB ESP, P2 16 MiB MSR, P3 rest NTFS)
    run(["wipefs", "-a", disk], check=False)
    run(["sgdisk", "--zap-all", disk], check=False)
    run([
        "parted", "-s", disk,
        "mklabel", "gpt",
        "mkpart", "EFI", "fat32", "1MiB", "261MiB",
        "set", "1", "esp", "on",
        "mkpart", "MSR", "261MiB", "277MiB",
        "set", "2", "msftres", "on",
        "mkpart", "Windows", "ntfs", "277MiB", "100%",
        "set", "3", "msftdata", "on",
    ])
    run(["partprobe", disk], check=False)
    run(["udevadm", "settle"], check=False)
    time.sleep(1)

    p1 = part_path(disk, 1)
    p3 = part_path(disk, 3)

    # 2. Format EFI FAT32 & Windows NTFS
    run(["mkfs.vfat", "-F", "32", "-n", "SYSTEM", p1])
    run(["mkfs.ntfs", "-Q", "-L", "Windows", p3])

    disk_guid, efi_guid, win_guid = get_gpt_guids(disk, 1, 3)
    print(f"GPT GUIDs: disk={disk_guid} efi={efi_guid} win={win_guid}", flush=True)

    # 3. Apply install.wim directly to P3 NTFS via wimlib-imagex (handles NTFS ACLs/WOF natively!)
    run(["wimlib-imagex", "apply", wim_path, str(index), p3])

    # 4. Populate UEFI EFI System Partition + generate BCD directly from BCD-Template
    mnt_efi = tempfile.mkdtemp(prefix="wb-efi-")
    mnt_win = tempfile.mkdtemp(prefix="wb-win-")
    try:
        run(["mount", p1, mnt_efi])
        run(["mount", "-t", "ntfs-3g", p3, mnt_win])

        src_efi = os.path.join(mnt_win, "Windows", "Boot", "EFI")
        dst_ms = os.path.join(mnt_efi, "EFI", "Microsoft", "Boot")
        dst_fb = os.path.join(mnt_efi, "EFI", "Boot")
        os.makedirs(dst_ms, exist_ok=True)
        os.makedirs(dst_fb, exist_ok=True)

        run(["rsync", "-a", src_efi + "/", dst_ms + "/"])
        shutil.copy2(os.path.join(src_efi, "bootmgfw.efi"), os.path.join(dst_fb, "bootx64.efi"))

        for sub in ("Fonts", "Resources"):
            sp = os.path.join(mnt_win, "Windows", "Boot", sub)
            if os.path.isdir(sp):
                run(["rsync", "-a", sp + "/", os.path.join(dst_ms, sub) + "/"])

        bcd_tpl = os.path.join(mnt_win, "Windows", "System32", "config", "BCD-Template")
        if not os.path.isfile(bcd_tpl):
            raise RuntimeError(f"BCD-Template missing at {bcd_tpl}")
        build_uefi_bcd(bcd_tpl, os.path.join(dst_ms, "BCD"), disk_guid, efi_guid, win_guid)

        # 5. Stage drivers + Unattend.xml (specialize pnputil) + optional Custom Payload
        write_driver_unattend(mnt_win, drivers_dir=drivers_dir, drivers_dirs=drivers_dirs)
        if custom_dir:
            stage_custom_payload(mnt_win, custom_dir)

        run(["sync"])
    finally:
        subprocess.run(["umount", mnt_efi], check=False)
        subprocess.run(["umount", mnt_win], check=False)
        shutil.rmtree(mnt_efi, ignore_errors=True)
        shutil.rmtree(mnt_win, ignore_errors=True)

    # 6. Register UEFI NVRAM entry on real hardware
    if register_nvram and not os.path.basename(disk).startswith("loop"):
        run([
            "efibootmgr", "-c", "-d", disk, "-p", "1",
            "-L", "Windows Boot Manager",
            "-l", r"\EFI\Microsoft\Boot\bootmgfw.efi",
        ], check=False)

    print(f"=== Pure-Linux Windows 11 Reimage COMPLETE in {time.time() - t0:.1f}s ===", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--disk", required=True, help="Target disk (/dev/nvme0n1, /dev/sda, /dev/loopX)")
    ap.add_argument("--wim", required=True, help="Path to install.wim")
    ap.add_argument("--index", type=int, default=5, help="WIM edition index (default 5 = Pro)")
    ap.add_argument("--drivers", default=None, help="Optional driver pack directory to stage")
    ap.add_argument("--nvram", action="store_true", help="Register UEFI boot entry via efibootmgr")
    a = ap.parse_args()
    reimage_disk(a.disk, a.wim, index=a.index, drivers_dir=a.drivers, register_nvram=a.nvram)
