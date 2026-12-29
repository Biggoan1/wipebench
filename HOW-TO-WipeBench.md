# How to Use a WipeBench 3.0 Stick

Quick field guide for wiping and reimaging laptops/desktops with WipeBench 3.0 (**Zero WinPE — single boot**).

![WipeBench 3.0 Single-Boot Workflow and Partition Layout](docs/images/wipebench-architecture.svg)

---

## 1. Boot the Target PC from USB

1. Plug the WipeBench USB stick into the target machine.
2. Power on and open the one-time UEFI boot menu:
   - **Dell:** `F12`
   - **HP:** `F9`
   - **Lenovo:** `F12`
   - **Microsoft Surface:** Hold `Volume Down`, tap `Power`, release `Volume Down` when the logo appears.
   - **Panasonic Toughbook:** `F2` (or `Esc` → Boot Manager).
3. Select the USB drive (`UEFI: ...`). Secure Boot must be disabled (or Linux shim enabled) to boot GRUB.

---

## 2. Choose a GRUB Menu Option

| Option | What It Does | When to Use |
|---|---|---|
| **1. Auto Wipe + Win11 Reimage** | Erases every internal drive (NIST SP 800-88 Rev. 1), installs Windows 11 (Pro or Pro for Workstations) with matched drivers, syncs, and **shuts down automatically**. | Standard laptop/desktop redeployment (Dell, HP, Lenovo, Surface, generic UEFI PCs). *Panasonic Toughbooks automatically default to Wipe-Only.* |
| **2. Wipe Only (No Windows)** | Erases every internal drive (NIST SP 800-88 Rev. 1), logs verification, syncs, and **shuts down automatically**. | Decommissioning, disposal, Panasonic Toughbooks, or drives leaving the org. |
| **3. Live Kiosk** | Opens the interactive WipeBench Kiosk UI (Dock Wipe, Build Stick, Drivers, Network/Wi-Fi, Logs, Branding). | Manual drive inspection, external dock wiping, updating sticks, or troubleshooting. |
| **4. Install WipeBench Kiosk** | Dedicated offline installer to turn a spare PC into a standalone Linux WipeBench Kiosk. | Setting up a new wipe bench station. |

> **Tip:** Both Auto modes show a 10-second start countdown (press **Cancel** or `Esc` to stay interactive) and a 5-second post-wipe shutdown countdown.

---

## 3. What Happens During Auto Wipe + Reimage

1. **Hardware Prep:** On Dell systems, storage mode is switched to `AHCI/NVMe` automatically via CCTK so Windows 11 never hits `INACCESSIBLE_BOOT_DEVICE`.
2. **NIST 800-88 Erase:**
   - NVMe drives run **NVMe Sanitize** (block/crypto = *Purge*) → **NVMe Format** → **direct NVMe Write Zeroes + Flush** (70-second bypass for BIOS ATA Freeze Lock on Toughbooks) → **nwipe** overwrite fallback.
   - SATA drives run **ATA Sanitize** → **nwipe** overwrite fallback.
   - Every erased drive is verified with **65× 1 MB read-back samples** and logged to `wipe-log.csv`.
3. **Pure-Linux Windows 11 Apply:**
   - Formats the primary internal drive (GPT: 260 MiB ESP + 16 MiB MSR + NTFS Windows).
   - Applies `sources\install.wim` (`Pro for Workstations` on Precision / Pro Max / ZBook / ThinkStation / Xeon, `Pro` on all others).
   - Stages matched vendor/model drivers (Dell, HP, Lenovo, Surface, Panasonic, or custom vendor) into `C:\Windows\Setup\Drivers\` with `Unattend.xml` automatic `pnputil` installation.
   - Builds the UEFI BCD store and registers Windows Boot Manager in UEFI NVRAM.
4. **Power Off:** Unplug the USB stick after the PC powers off. Next boot enters Windows 11 OOBE (or runs your Custom Payload provisioning if included).

---

## 4. Updating Sticks or Adding Drivers from Any Windows PC

Every WipeBench stick carries its PowerShell tooling under `WIPEBENCHNTFS\Tools\` (or run the full **WipeBench 3.0 Kiosk** on Windows via `Start-WipeBenchKiosk.ps1`):

- **Windows Kiosk UI (PS 5.1 & `pwsh` 7+):** Install & launch on any Windows 11 PC in one command with `irm https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.ps1 | iex` (or run `.\Start-WipeBenchKiosk.ps1` from an existing checkout) to upgrade sticks in place (preserving `Evidence\`), refresh `install.wim` from Microsoft, download new HP/Lenovo/Dell/Surface/Panasonic drivers, or update organization branding.
- **Exporting Wipe Logs:** Plug a regular FAT32/exFAT/NTFS flash drive into a Kiosk and open **Tab 5 → Export Logs & Certificates to USB**.

![WipeBench Kiosk — Build and Upgrade USB Sticks](docs/images/kiosk-build-stick.png)
