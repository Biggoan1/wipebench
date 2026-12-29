# WipeBench 3.0 Kiosk (`kiosk/`)

Cross-platform web appliance (`station-web.py` on `:8080`, Python 3.10+ stdlib-only on Windows, optional `python3-hivex`/`python3-yaml` on Linux).

![WipeBench Kiosk — External Drive Dock Wipe (Tab 1)](../docs/images/kiosk-dock-wipe.png)

![WipeBench Kiosk — Build USB Stick (Tab 2)](../docs/images/kiosk-build-stick.png)

![WipeBench Kiosk — Logs, Wipe Policy and Organization Branding (Tab 5)](../docs/images/kiosk-settings-branding.png)

## Running the Kiosk

- **Windows 11 (PowerShell 5.1 & `pwsh` 7+):** Run `irm https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.ps1 | iex` for 1-line install + launch (or `.\Start-WipeBenchKiosk.ps1` from repo root).
  - Defaults: `WIPEBENCH_IMAGES=C:\WipeBenchImages`, `WIPEBENCH_BRAND_DIR=C:\WipeBenchImages\branding`, listens on `127.0.0.1:8080`, opens Edge/Chrome `--app` window.
  - Defaults active tab to **Tab 2 (Build Stick)**; hides Linux-only Network tab.
- **Linux Kiosk Appliance:** One-line install on Debian/Ubuntu/Fedora/Arch via `curl -fsSL https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.sh | sudo bash` — sets up `systemd` (`wipebench-station.service`) on `0.0.0.0:8080` with `WIPEBENCH_IMAGES=/srv/wipebench/images` and `WIPEBENCH_BRAND_DIR=/etc/wipebench-kiosk`.
- **Live USB Boot:** Launched by `live_kiosk.sh` when booted with GRUB flags `wipebench.v2auto`, `wipebench.v2wipeonly`, or `wipebench.kiosk`. Automatically loads organization branding from `P3/Branding/` if present.

## Key Modules

| Module | Responsibility | Platforms |
|---|---|---|
| `station-web.py` | HTTP server, REST API, single-page Kiosk UI (light/dark + OSK) | Windows & Linux |
| `stickbuilder.py` | USB disk discovery (SMART wear), Build/Upgrade/Sync, GitHub Release download, WSL2 build | Windows & Linux |
| `wimmanager.py` | Microsoft MCT ESD check/download/SHA-1 verify + Business WIM export (`dism.exe` / `wimlib-imagex`) | Windows & Linux |
| `drivermanager.py` | Multi-vendor catalogs (Dell, HP, Lenovo, Surface, Panasonic, custom JSON), pack import, `.generic` builder | Windows & Linux |
| `brand.py` | Organization branding config/logo CRUD (`brand.json`, `logo.png`) | Windows & Linux |
| `custompayload.py` | AES-256-CBC PBKDF2-SHA256 200k encrypted payload builder & USB transfer (`openssl` / Windows `.NET`) | Windows & Linux |
| `usbexport.py` | Export `wipe-log.csv` + certificates + summary to removable USB | Windows & Linux |
| `pcwipe.py` | Internal-PC NIST 800-88 wipe (incl. direct NVMe Write Zeroes `0x08` + Flush) & driver matching | Linux Live USB |
| `winreimage.py` | Pure-Linux GPT + `wimlib-imagex` + `hivex` UEFI BCD + `efibootmgr` Windows 11 applier | Linux Live USB |
| `dockwipe.py` / `jmnvme.py` | JMicron Bi-MS02 external NVMe/SATA dock wipe engine | Linux Kiosk |
| `netmanager.py` | Netplan/networkd Wi-Fi & Ethernet manager + captive portal check | Linux Kiosk |

## Core REST Endpoints

- `GET /api/system` — Host info, version/build, branding, wipe policy, image/EFI/WIM summary, `is_windows`, `wsl_available`
- `GET /api/build/disks` | `POST /api/build/{start,upgrade,sync,check-stick,verify-custom}`
- `GET /api/linux/status` | `POST /api/linux/{download,build-wsl}`
- `GET /api/wim/{info,check}` | `POST /api/wim/update`
- `GET /api/drivers/{audit,vendors,search,updates}` | `POST /api/drivers/{vendors,vendors/delete,download,download-batch,import,rebuild-generic,rebuild-sku}`
- `POST /api/custom/{build,load,export-usb,import-usb}`
- `POST /api/system/{brand,brand/logo,brand/reset,wipe-policy,git-update,reboot,poweroff}`
- `GET /api/dock/status` | `POST /api/dock/{wipe,cancel,flag-destroy}`
- `GET /api/pc/info` | `POST /api/pc/{start,cancel}`
- `GET /api/job` — Async job progress & live log stream
