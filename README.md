# WipeBench 3.0

**Single-boot, zero-WinPE NIST SP 800-88 Rev. 1 disk sanitization, pure-Linux Windows 11 reimaging, and cross-platform Kiosk stick builder (Windows & Linux).**

WipeBench 3.0 turns any USB NVMe/SSD into a self-contained field wipe & reimage appliance — and lets you build, brand, update, and manage sticks from **either a Windows PC or a dedicated Linux Kiosk** using the exact same web UI (`:8080`).

![WipeBench 3.0 Zero-WinPE Single-Boot Architecture and USB Partition Layout](docs/images/wipebench-architecture.svg)

---

## Kiosk Web UI Screenshots

### Build, Upgrade & Sync USB Sticks (Tab 2)
![WipeBench Kiosk — Build Stick Tab](docs/images/kiosk-build-stick.png)

### External NVMe / SATA Dock Wipe (Tab 1) & Multi-Vendor Drivers (Tab 3)
| Dock Wipe (NIST SP 800-88 Rev. 1) | Multi-Vendor Driver Library |
|---|---|
| ![Dock Wipe Tab](docs/images/kiosk-dock-wipe.png) | ![Multi-Vendor Drivers Tab](docs/images/kiosk-drivers.png) |

---

## Highlights (v3.0.0)

- **Zero WinPE — Single-Boot Pure Linux:** Wipes internal NVMe/SATA drives, formats GPT, applies `sources/install.wim` via `wimlib-imagex`, generates UEFI BCD directly via `python3-hivex`, registers UEFI NVRAM boot entries, and stages matched hardware drivers — all in one Linux boot.
- **NIST SP 800-88 Rev. 1 Erase Engine:**
  - **Firmware Purge first:** NVMe Sanitize (block/crypto) → NVMe Format NVM (`SES=1`) → ATA Sanitize (block/crypto).
  - **70-Second Frozen-NVMe Bypass:** Direct `NVME_IOCTL_IO_CMD` NVMe Write Zeroes (`opcode 0x08`) + NVMe Flush (`0x00`) bypasses BIOS ATA Freeze Lock on Panasonic Toughbooks and other BIOS-frozen laptops (~7 GB/s instead of multi-hour software overwrites).
  - **Configurable Overwrite Policy:** `nwipe` fallback supporting NIST 800-88 Clear (zero/one/PRNG), DoD 5220.22-M (3-pass / 7-pass), RCMP TSSIT OPS-II, and Gutmann (35-pass), with 65× 1 MB read-back verification and CSV/certificate logging.
  - **Auto-Shutdown:** Completed auto-mode wipes sync and power off after a 5-second cancellable countdown.
- **Runs the Same Kiosk UI on Windows & Linux:**
  - **Windows:** One-line automatic install & launch (works in both **Windows PowerShell 5.1** and **PowerShell 7 `pwsh`**): `irm https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.ps1 | iex` (installs to `C:\WipeBench`, creates the Desktop shortcut, sets up Python 3.10+ via `winget` or portable `bin\python\`, optionally offers WSL2, self-elevates, and opens Edge/Chrome in `--app` Kiosk mode).
  - **Linux:** One-line installer on Debian/Ubuntu/Fedora/Arch (`curl -fsSL https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.sh | sudo bash`) for a `systemd` Kiosk station on `:8080`, OR live USB boot (`WipeBench 2.0 - Live Kiosk`).
- **1-Click OS Image Downloads (No Linux Box Required):**
  - **Linux OS Image:** Download the latest clean, generic `linux-part.img` + pure-GRUB `efi/` directly from GitHub Releases (SHA-256 verified), OR build locally via WSL2 / Linux (`tools/build-linux-image.sh`).
  - **Windows 11 `install.wim`:** Download official Windows 11 Business Editions directly from Microsoft's Media Creation Tool feed (`LinkId=2156292`), SHA-1 verify, and export cleanly (`Index 5 = Pro`, `Index 9 = Pro for Workstations`) using built-in Windows `dism.exe` + `expand.exe` (or `wimlib-imagex` on Linux).
- **Multi-Vendor Hardware Drivers + Custom Vendors:**
  - Built-in support for **Dell**, **HP**, **Lenovo**, **Microsoft Surface**, **Panasonic Toughbook**, and **Getac** (`config/vendors.json`), with live official catalogs for Dell, HP, Lenovo, Surface, and Panasonic.
  - Automatic matching by SystemSKU, HP baseboard `SystemId`, Lenovo 4-char MTM prefix, `match-rules.json`, normalized model name, and dynamically built `.generic/<Vendor>` + `.generic/Common` tiers.
  - Add any additional OEM (ASUS, Acer, Framework, etc.) or import local folders/archives (`.zip`, `.cab`, `.exe`, `.msi`, `.wim`) or direct URLs right from **Tab 3 → + Vendors / Import**.
- **Multi-Profile Organization Branding (`P3/Branding/`):**
  - Generic **WipeBench** by default (`None (Generic WipeBench)`). Create and manage multiple named branding profiles (organization name, app title, policy label, accent color, logo) in **Tab 5 → Organization Branding**, and select any profile from the **Organization Branding** dropdown on **Tab 2** when building or upgrading a stick.
  - Keeps `linux-part.img` 100% generic; branding rides on `WIPEBENCHNTFS\Branding\` only when a profile is selected.
- **Smart On-Screen Keyboard:** Automatically suppresses pop-up OSK when a physical QWERTY keyboard is connected (still auto-opens on touchscreen-only tablets, with a manual **⌨ Keyboard** toggle always available in the header).
- **Multi-Payload AES-256 Custom Payload Builder:**
  - Create, unlock/edit, and manage **multiple named** AES-256-CBC (PBKDF2-SHA256 200k) encrypted provisioning payloads (`CustomPayload.tar.gz.enc` + `CustomPayloads/<name>.tar.gz.enc`) and pick any of them from the **Custom Payload** dropdown on Tab 2.
  - Configure Winget apps (quick checkboxes + arbitrary Winget package IDs), **OpenSSH Server (`sshd`)** + multi-key **Fleet SSH Public Keys**, Wi-Fi XML, Windows edition activation keys, local admin user, Unattend OOBE, and remote bootstrap scripts — decrypted directly onto the USB stick with zero plaintext on the builder host.

---

## USB Stick Partition Layout (GPT, Zero WinPE)

| Partition | Size | Filesystem | Label | Contents |
|---|---|---|---|---|
| **P1** | 512 MiB | FAT32 (ESP) | `WB_EFI` | Pure GRUB2 UEFI boot (`EFI/Boot`, `boot/grub`, `WIPEBENCH_USB.lock`) |
| **P2** | 8 GiB | ext4 (raw) | `WIPEBENCHTUX` | Clean generic Debian 13 WipeBench Linux OS (`linux-part.img`) |
| **P3** | Remainder | NTFS | `WIPEBENCHNTFS` | `sources/install.wim`, `Drivers/`, `Tools/`, `Evidence/`, optional `Branding/`, optional `CustomJohn/`, `WIPEBENCH_USB.lock` |

---

## Quick Start (Windows)

Works in both **Windows PowerShell 5.1 (`powershell.exe`)** and **PowerShell 7+ (`pwsh.exe`)**.

1. **One-line automatic install & launch** (installs/updates `C:\WipeBench`, creates the **WipeBench Kiosk** Desktop shortcut, bootstraps Python 3.10+, and opens the Kiosk UI):
   ```powershell
   irm https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.ps1 | iex
   ```
   *(Or if you already cloned the repo locally, run `.\Start-WipeBenchKiosk.ps1`.)*
2. In the Kiosk UI (**Tab 1: Build Stick**):
   - Click **Download Latest** in **Linux OS Image** (fetches verified `linux-part.img` + `efi/` from GitHub Releases — works without WSL2; or click **Build via WSL2** to build locally).
   - Click **Download Latest** in **Windows 11 Image** (fetches official Microsoft Business ESD and exports `install.wim`).
   - *(Optional)* Click **Boot Stick Wi-Fi** to configure Wi-Fi for booted sticks (supports 1-click import of saved Windows Wi-Fi profiles).
3. (Optional) In **Tab 2: Drivers**, search & download Dell, HP, Lenovo, Microsoft Surface, or Panasonic packs, or import custom vendors, then click **Rebuild .generic**.
4. (Optional) In **Tab 3: Logs & Kiosk**, configure **Organization Branding** and **Wipe Method Policy**.
5. Plug in a USB SSD/NVMe (≥ 20 GB; ≥ 256 GB recommended for full drivers), select it on **Tab 1**, and click **BUILD NEW STICK**.

> **WSL2 Note (Optional — Local Linux Image Builds Only):** You do **not** need WSL2 to build or upgrade USB sticks on Windows (use **Download Latest** from GitHub Releases). If you want to build custom Linux OS images locally via **Build via WSL2** and see *"virtualization is not enabled"* or **WSL2 Needs BIOS Virt**, reboot into UEFI/BIOS and enable **AMD SVM Mode** (AMD) or **Intel VT-x** (Intel), then install a distro (`wsl --install -d Debian`). Reboot if Windows also has a pending servicing reboot after enabling WSL2.

---

## Quick Start (Linux Kiosk / Live USB)

### Install on Any Linux Machine (One-Line Installer)

Install dependencies, set up `/opt/wipebench-station`, and start the `wipebench-station` `systemd` service on `:8080`:

```bash
curl -fsSL https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.sh | sudo bash
```

*(Supports Debian/Ubuntu, Fedora/RHEL, and Arch. Set `WIPEBENCH_KIOSK_DISPLAY=1` to also enable a dedicated fullscreen `tty1` kiosk display.)*

### Booting a WipeBench USB Stick

- Boot any UEFI PC from a WipeBench 3.0 USB stick:
  - **Option 1 (`WipeBench 2.0 - Auto Wipe + Win11 Reimage`)**: Erases all internal drives, reimages Windows 11 with matched drivers, syncs, and shuts down cleanly. (Panasonic Toughbooks automatically default to Wipe-Only.)
  - **Option 2 (`WipeBench 2.0 - Wipe Only`)**: Erases all internal drives (no Windows install), logs results, syncs, and shuts down.
  - **Option 3 (`WipeBench 2.0 - Live Kiosk`)**: Full interactive Kiosk UI (Dock Wipe, Build Stick, Drivers, Network/Wi-Fi, Logs & Branding).
  - **Option 4 (`WipeBench - Install WipeBench Kiosk`)**: Offline installer to dedicate a PC as a standalone Linux WipeBench Kiosk.

---

## Repository Layout

```text
install.ps1                One-line Windows installer ('irm .../install.ps1 | iex', PS 5.1 + pwsh)
install.sh                 One-line Linux installer ('curl -fsSL .../install.sh | sudo bash')
Start-WipeBenchKiosk.ps1   Windows Kiosk launcher (PS 5.1 + pwsh, Python winget/bin, optional WSL2)
config/
  vendors.json             Built-in vendor registry (Dell, HP, Lenovo, Microsoft, Panasonic)
  match-rules.json         Declarative wildcard driver pack match rules
kiosk/
  station-web.py           Cross-platform Kiosk web server & UI (:8080, Windows & Linux)
  stickbuilder.py          USB stick builder/upgrader + GitHub Release download + WSL2 build
  wimmanager.py            Official Microsoft MCT ESD -> Business install.wim (DISM / wimlib)
  drivermanager.py         Multi-vendor driver catalog, download, import & .generic builder
  pcwipe.py                Pure-Linux internal-PC NIST 800-88 wipe (incl. NVMe Write Zeroes)
  winreimage.py            Pure-Linux Windows 11 UEFI applier + hivex BCD + driver staging
  dockwipe.py / jmnvme.py  External JMicron Bi-MS02 NVMe/SATA dock wipe engine
  brand.py                 Organization branding storage (P3/Branding/ + local config)
  custompayload.py         AES-256 encrypted Custom Payload builder (OpenSSL / .NET compatible)
  grub.cfg                 Zero-WinPE HiDPI GRUB2 boot menu
tools/
  Build-WipeBenchUSB.ps1   Windows PowerShell 5.1 GPT stick builder / upgrader / driver sync
  build-linux-image.sh     Reproducible Debian 13 clean generic linux-part.img builder
  WipeBenchDrivers.ps1     CLI driver library manager (PowerShell 5.1)
  check-no-secrets.sh      Pre-commit / pre-release hygiene & secret gate
linux/
  packages.txt             Debian 13 package list for build-linux-image.sh
  skel/                    Runtime scripts staged into freshly built Linux images
```

---

## Recommended Hardware & Accessories

Hardware tested and used in daily WipeBench operations:

- **M.2 NVMe & SATA USB Dock (`xiaobi Bi-MS02`, JMicron bridge):** [Amazon (B0FR46D1R2)](https://www.amazon.com/dp/B0FR46D1R2) — Supported natively by **Tab 1: Dock Wipe** for NVMe Sanitize/Format and SATA Sanitize/nwipe erasure.
- **M.2 SATA (NGFF) to SATA III Adapter:** [Amazon (B07R6KNR4H)](https://www.amazon.com/dp/B07R6KNR4H) — Handy for wiping or formatting Dell BOSS / M.2 SATA drives through standard SATA docks.
- **3D-Printed Tool-Free M.2 SATA Slide-Over Clip:** [hardware/3d-prints/m2-sata-clip/slide-over-clip.stl](hardware/3d-prints/m2-sata-clip/slide-over-clip.stl) (source: [m2_sata_clip.scad](hardware/3d-prints/m2-sata-clip/m2_sata_clip.scad)) — Support-free 1-piece slide-over retainer clip for the `B07R6KNR4H` M.2 SATA adapter so you can swap M.2 2280 SATA drives cleanly without tiny M2 screws.

![3D-Printed M.2 SATA Slide-Over Retainer Clip on Blue Adapter PCB](docs/images/m2-sata-clip-render.png)

---

## Security & Public Hygiene

This repository is **source-only** and contains **zero organization branding, zero credentials, zero SSH keys, zero commercial software licenses, and zero binary OS images**. Run `bash tools/check-no-secrets.sh` before publishing any branch or release.

## License

Licensed under the [MIT License](LICENSE).

See also:
- [HOW-TO-WipeBench.md](HOW-TO-WipeBench.md) — Field operator quick-reference (copied onto every stick)
- [WipeBench-Operator-Guide.md](WipeBench-Operator-Guide.md) — Detailed operator & fleet management guide
- [kiosk/README.md](kiosk/README.md) — Kiosk architecture, API reference, and deployment notes
