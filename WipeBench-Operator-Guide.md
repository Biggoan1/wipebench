# WipeBench 3.0 Operator Guide

Comprehensive guide for building, branding, updating, and operating a WipeBench 3.0 fleet from Windows or Linux.

---

## 1. Architecture Overview

WipeBench 3.0 eliminates WinPE completely. A single Debian 13 Linux partition (`P2`) handles:
- Internal disk sanitization (NIST SP 800-88 Rev. 1 Purge & Clear)
- Pure-Linux Windows 11 deployment (`wimlib-imagex` + `python3-hivex` UEFI BCD + `efibootmgr`)
- Hardware driver staging across **Dell, HP, Lenovo, Microsoft Surface, Panasonic, and user-added OEMs**
- Interactive touchscreen/desktop Kiosk UI (`station-web.py` on `:8080`)

The same `kiosk/station-web.py` application also runs natively on **Windows 11** via `Start-WipeBenchKiosk.ps1`, so operators have one consistent workflow across Windows builder PCs and dedicated Linux Kiosk stations.

![WipeBench 3.0 Zero-WinPE Single-Boot Architecture](docs/images/wipebench-architecture.svg)

---

## 2. Setting Up a Windows Builder / Kiosk

All Windows scripts are pure ASCII and work in both **Windows PowerShell 5.1 (`powershell.exe`)** and **PowerShell 7+ (`pwsh.exe`)**.

1. **One-line automatic install & launch** (clones or downloads into `C:\WipeBench`, creates the **WipeBench Kiosk** Desktop shortcut, self-elevates, and launches the Kiosk):
   ```powershell
   irm https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.ps1 | iex
   ```
   *(To launch from an existing checkout instead, run `.\Start-WipeBenchKiosk.ps1`. On Linux — Debian/Ubuntu/Fedora/Arch — run `curl -fsSL https://raw.githubusercontent.com/Biggoan1/wipebench/main/install.sh | sudo bash`.)*
2. **First-run wizard:**
   - **Python 3.10+:** If missing or older, choose `[1]` to install/upgrade Python 3.12 via `winget`, OR `[2]` for an isolated portable Python install inside `<RepoRoot>\bin\python\` (zero system changes).
   - **WSL2 (optional):** Only required if you want to build custom Debian 13 Linux images locally (`tools/build-linux-image.sh`). If you plan to download prebuilt clean images from GitHub Releases, skip WSL2.
     - *BIOS Virtualization & Reboot Requirement:* If WSL2 is installed but fails to start (`wsl --status` reports *"virtualization is not enabled"*, or the Kiosk shows **WSL2 Needs BIOS Virt**), reboot into UEFI/BIOS and enable **AMD SVM Mode** (AMD CPUs) or **Intel VT-x** (Intel CPUs), then reboot Windows (which also clears any pending servicing reboot) and run `wsl --install -d Debian`. Building USB sticks via **Download Latest** from GitHub Releases works even when BIOS virtualization / WSL2 is disabled.
4. **Master image directory:** Defaults to `C:\WipeBenchImages` (override with `-ImageRoot D:\WipeBenchImages`).
   - **Tab 2 → Linux OS Image → Download Latest:** Downloads `linux-part.img.tar.zst`, `efi.tar.gz`, `wipebench-image.json`, and `SHA256SUMS.txt` from GitHub Releases, verifies SHA-256 of every file, and extracts using built-in Windows 11 `tar.exe` (native `libzstd`).
   - **Tab 2 → Windows 11 Image → Download Latest:** Downloads the official Microsoft Business Editions ESD (`LinkId=2156292`), verifies SHA-1, and exports `payload\sources\install.wim` via built-in `dism.exe` (`Index 5 = Pro`, `Index 9 = Pro for Workstations`).

---

## 3. Managing Multi-Vendor Drivers (Tab 3)

WipeBench ships with declarative vendor support in `config/vendors.json`:

| Vendor | Live Catalog | Automatic Match Keys |
|---|---|---|
| **Dell** | `DriverPackCatalog.cab` | DMI `SystemSKU` (`sku-index.json`), model name, `.generic/Dell` |
| **HP** | `HPClientDriverPackCatalog.cab` | DMI Baseboard `SystemId` (4-hex e.g. `896D`), model name, `.generic/HP` |
| **Lenovo** | `catalogv2.xml` | 4-char Machine Type prefix (`21KC` from model or `LENOVO_MT_21KC`), model name, `.generic/Lenovo` |
| **Microsoft Surface** | Community OSD Surface JSON + live MSI resolver | `match-rules.json`, model name, `.generic/Microsoft` |
| **Panasonic** | Toughbook Enterprise CAB catalog | Baseboard (`CF33-4`, `FZ55-2`), `match-rules.json`, `.generic/Panasonic` |
| **Getac** | Manual import (`support.getac.com` gated portal) | DMI `Getac` + model prefixes (`A140`, `B360`, `F110`, `S410`, `V110`, etc.), `.generic/Getac` + `.generic/Common` |
| **Custom OEMs** | User-configured JSON feed or manual import | `Drivers/custom-vendors.json` + `Drivers/match-rules.json` + `.generic/<Vendor>` |

![WipeBench Kiosk — Multi-Vendor Driver Repository (Tab 3)](docs/images/kiosk-drivers.png)

### Adding a New Hardware Vendor or Driver Pack
1. Open **Tab 3 → + Vendors / Import**.
2. To register a new vendor (e.g. `Getac`, `ASUS`, `Framework`), enter its **Vendor Name**, comma-separated **DMI match strings**, and optional **JSON Catalog URL**, then click **Save Vendor** (stored in `Drivers/custom-vendors.json` so git updates never overwrite it).
3. To import a driver pack for any vendor, fill in **Vendor**, **Model Name**, **Source** (local folder, `.zip`, `.cab`, `.exe`, `.msi`, `.wim`, or direct `https://` URL), optional **SKUs**, and optional **Auto-Match Wildcard** (writes to `Drivers/match-rules.json`).
4. Click **Rebuild .generic** to refresh `.generic/Common` and `.generic/<Vendor>` fallback packs dynamically across every installed vendor.

> When a specific model pack matches a target PC, WipeBench stages **only** that model pack (never appending `.generic/Common`).

---

## 4. Multi-Profile Organization Branding (Tab 5)

WipeBench Linux images (`linux-part.img`) remain 100% generic, and **Tab 2 defaults to `None (Generic WipeBench)`**. Branding profiles are stored separately on the Kiosk (`C:\WipeBenchImages\branding\` on Windows, `/etc/wipebench-kiosk/` on Linux):
1. Open **Tab 5 → Organization Branding Profiles**.
2. Edit the **Active Kiosk Branding** or select **`+ New Saved Profile`** to store multiple named branding profiles (Organization Name, App Header Title, Policy Name, Accent Color, and PNG/SVG/WebP Logo).
3. On **Tab 2 (Build Stick)**, pick any saved profile from the **Organization Branding** dropdown (or leave it on `None (Generic WipeBench)`).
4. When a profile is selected, the Kiosk copies `brand.json` and `logo.png` to `WIPEBENCHNTFS\Branding\`. When that stick boots Live Kiosk or installs a new Linux Kiosk, that branding loads automatically.

![WipeBench Kiosk — Logs, Wipe Method Policy, Organization Branding and Kiosk Maintenance (Tab 5)](docs/images/kiosk-settings-branding.png)

---

## 5. Building, Upgrading & Syncing USB Sticks (Tab 2)

- **BUILD NEW STICK:** Destroys target USB disk, creates GPT (`512 MiB WB_EFI` + `8 GiB Linux` + `WIPEBENCHNTFS`), flashes `linux-part.img`, copies pure-GRUB `efi/`, copies `install.wim`, `Tools/`, selected Drivers (`Full`, `Generic Only (~8 GB)`, or `Skip`), optional decrypted Custom Payload, and optional `Branding/`.
- **UPGRADE STICK:** Preserves `WIPEBENCHNTFS\Evidence\`, checks `WIPEBENCH_USB.lock` (`linux_sha256` & version) before reflashing P2 (skipping the 8 GiB write if already current!), updates P1 pure-GRUB (removing legacy WinPE files), and mirrors `Tools/`, `Drivers/`, optional `install.wim`, and optional `Branding/`.
- **SYNC DRIVERS ONLY:** Mirrors `Drivers/` (or `.generic/`) onto an existing stick without touching partitions or Linux.

![WipeBench Kiosk — Build, Upgrade and Sync USB Sticks (Tab 2)](docs/images/kiosk-build-stick.png)

### Command-Line Equivalent (Windows PowerShell 5.1)
```powershell
# Full build
.\tools\Build-WipeBenchUSB.ps1 -DiskNumber 2 -ImageRoot C:\WipeBenchImages -ApplyBrand

# In-place upgrade (skips 8 GiB Linux write if already up to date, preserves Evidence\)
.\tools\Build-WipeBenchUSB.ps1 -DiskNumber 2 -ImageRoot C:\WipeBenchImages -UpgradeInPlace -Force

# Light stick (.generic fallback drivers only)
.\tools\Build-WipeBenchUSB.ps1 -DiskNumber 2 -ImageRoot C:\WipeBenchImages -GenericDriversOnly
```

---

## 6. Wipe Policy & Custom Payloads

- **Wipe Method Policy (Tab 5):** Choose **Firmware Purge First → Overwrite Fallback** (recommended) or **Always Overwrite**, select the overwrite algorithm (`zero`, `one`, `random`, `dodshort`, `dod`, `ops2`, `gutmann`), and choose verification (`last`, `all`, `off`).
- **Multi-Payload Custom Payload Builder (Tab 2 → Build / Edit Custom Payload & Custom Payload Dropdown):**
  - Store multiple named AES-256-CBC (PBKDF2-SHA256 200k) encrypted payloads (`CustomPayload.tar.gz.enc` + `CustomPayloads/<name>.tar.gz.enc`) and select any of them from the **Custom Payload** dropdown on Tab 2.
  - Unlock & edit any existing sealed payload in place (or rename to save a copy), install **Win32-OpenSSH Server (`sshd`)** + multi-key **Fleet SSH Public Keys** (`administrators_authorized_keys`), pick quick Winget apps + arbitrary extra Winget IDs, set Wi-Fi XML, edition-matched Windows activation keys, OOBE/local admin, and remote bootstrap scripts. Passphrase is verified before any disk is wiped and decrypted directly onto `P3` (zero plaintext on the Kiosk SSD).

![WipeBench Kiosk — AES-256 Custom Payload Builder Modal](docs/images/kiosk-custom-payload.png)

- **Recommended Bench Hardware:**
  - **M.2 NVMe & SATA Dock:** [Amazon (B0FR46D1R2)](https://www.amazon.com/dp/B0FR46D1R2)
  - **M.2 SATA (NGFF) Adapter:** [Amazon (B07R6KNR4H)](https://www.amazon.com/dp/B07R6KNR4H)
  - **3D-Printed M.2 SATA Slide-Over Retainer Clip:** `hardware/3d-prints/m2-sata-clip/slide-over-clip.stl` (print standing on back, no supports)

![3D-Printed M.2 SATA Slide-Over Retainer Clip](docs/images/m2-sata-clip-render.png)
- **USB SMART Health:** Tab 2 displays wear `% used`, power-on hours, and temperature for idle, unmounted USB NVMe/SATA enclosures (strictly gated off while any build/sync job is running or partitions are mounted).
