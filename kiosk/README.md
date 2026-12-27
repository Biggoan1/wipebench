# WipeBench Kiosk (`v1.1.0`)

Standalone touchscreen + LAN web appliance (`:8080`) for external drive sanitization, WipeBench USB stick creation & in-place upgrading, Dell/Surface driver management, Windows 11 Business `install.wim` updates, self-updating from Git, and self-replicating Live/Install Kiosk deployment.

## Architecture
- `station-web.py` — Unified 5-tab UI (Light Mode default + Dark Mode toggle, `Enter×2` / `Esc` shortcuts, top-right on-screen Touch Keyboard with physical-keyboard auto-hide, dynamic DMI host badge, `version.py` stamp, optional external branding via `/etc/wipebench-kiosk/brand.json` + `logo.png`).
- `jmnvme.py` + `dockwipe.py` — External USB NVMe + SATA dock engine (`152d:*` JMicron):
  1. NVMe firmware Purge (`NVMe Sanitize` block/crypto → `Format NVM`, NIST SP 800-88 Rev. 1 Purge).
  2. SATA firmware Purge (`hdparm --sanitize-block-erase` / `--sanitize-crypto-scramble`, NIST Purge; guarded against `SATA581` NVMe CDB crash).
  3. Automatic NIST 800-88 Rev. 1 Clear fallback (`nwipe --method=zero --verify=last` with live `/proc/diskstats` progress; zero KillDisk dependency).
  4. 65×1 MB read-back verification, CSV audit log (`/var/lib/dockwipe/wipe-log.csv`), USB 2.0/3.0 link-speed badge, and 3-failure **Physical Destruction Required (NIST 800-88 Destroy)** audit flow.
- `stickbuilder.py` — Native Linux GPT WipeBench USB builder (`WINPE` FAT32 + BPB serial patch, 8 GiB raw `linux-part.img`, `WIPEBENCHNTFS` + `sources/install.wim` + `Tools/` + `Kiosk/` + `Drivers/`), **Upgrade Existing Stick** (in-place P1/P2/P3 update preserving `Evidence/`), and **Sync Drivers Only**.
- `drivermanager.py` — Dell `DriverPackCatalog.cab` + Surface catalog audit/download/extract, `.generic/` and `sku-index.json` rebuild.
- `wimmanager.py` — Official Microsoft rolling Business ESD downloader (`CLIENTBUSINESS_VOL_x64FRE_en-us.esd`, SHA-1 verified, 10 Business editions exported via `wimlib-imagex` in exact `DellCleaner.ps1` index order).
- `netmanager.py` — Wi-Fi scanner + Ethernet DHCP/Static (`netplan` on installed Ubuntu kiosks, `wpa_supplicant` fallback on Debian 13 Live Kiosk).
- `usbexport.py` — One-tap export of `wipe-log.csv`, certificates, and `SUMMARY.txt` to USB with safe unmount.
- `brand.py` — Optional external organization branding (`/etc/wipebench-kiosk/brand.json` + `/etc/wipebench-kiosk/logo.png`) and Git self-update config (defaults to public `https://github.com/Biggoan1/wipebench.git`).
- `wipebench-kiosk` — Wayland `sway` + Chrome kiosk launcher with automatic DRM native resolution scaling (2160×1440, 2560×1600, 1920×1200, 4K, 1080p).
- `live_kiosk.sh` + `install_kiosk.sh` + `capture-kiosk-image.sh` + `patch-live-kiosk.sh` — GRUB bottom menu entries (**Live Kiosk** off USB + **Install WipeBench Kiosk** offline to internal SSD) with 28px bold HiDPI GRUB font (`wipebench28.pf2`).
