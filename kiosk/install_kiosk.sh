#!/usr/bin/env bash
# install_kiosk.sh — Offline WipeBench Kiosk Installer
# Launched from WipeBench USB GRUB menu entry: "WipeBench - Install WipeBench Kiosk"
# (kernel cmdline flag: wipebench.installkiosk)
set -euo pipefail

# Make console text readable on HiDPI panels (CF-33 2160x1440, Precision 5470, 4K)
for f in /usr/share/consolefonts/Lat15-Terminus32x16.psf.gz /usr/share/consolefonts/Uni2-Terminus32x16.psf.gz /usr/share/consolefonts/Lat15-Terminus24x12.psf.gz; do
  if [ -r "$f" ]; then setfont "$f" 2>/dev/null || true; break; fi
done
clear || true

echo "======================================================================"
echo "   WIPEBENCH KIOSK INSTALLER (v3.6.0 · 2026.12.29.30)"
echo "======================================================================"
echo ""

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: Must run as root."
  read -r -p "Press Enter to exit..." _
  exit 1
fi

# Locate the WipeBench USB stick (the disk currently hosting /)
ROOT_SRC="$(findmnt -n -o SOURCE / || true)"
USB_DISK=""
if [ -n "$ROOT_SRC" ]; then
  PK="$(lsblk -no PKNAME "$ROOT_SRC" 2>/dev/null | head -n1 || true)"
  [ -n "$PK" ] && USB_DISK="/dev/$PK"
fi
if [ -z "$USB_DISK" ]; then
  echo "ERROR: Could not identify the WipeBench USB boot disk."
  read -r -p "Press Enter to exit..." _
  exit 1
fi
echo "WipeBench USB stick (protected): $USB_DISK"

part_for() {
  local disk="$1" num="$2"
  if [[ "$disk" =~ [0-9]$ ]]; then echo "${disk}p${num}"; else echo "${disk}${num}"; fi
}

USB_P1="$(part_for "$USB_DISK" 1)"
USB_P2="$(part_for "$USB_DISK" 2)"
USB_P3="$(part_for "$USB_DISK" 3)"

mkdir -p /mnt/wb-winpe /mnt/wb-ntfs /target
cleanup() {
  sync || true
  for m in /target/sys/firmware/efi/efivars /target/dev/pts /target/dev /target/proc /target/sys /target/run /target/boot/efi /target /mnt/wb-ntfs /mnt/wb-winpe; do
    mountpoint -q "$m" 2>/dev/null && umount -lf "$m" 2>/dev/null || true
  done
}
trap cleanup EXIT

mount -o ro "$USB_P1" /mnt/wb-winpe 2>/dev/null || true
if ! mountpoint -q /mnt/wb-ntfs; then
  mount -t ntfs-3g -o ro "$USB_P3" /mnt/wb-ntfs 2>/dev/null || mount -o ro "$USB_P3" /mnt/wb-ntfs
fi

# Prefer the newest installer script stored on P3 WIPEBENCHNTFS/Kiosk/ if present
if [ "${WB_KIOSK_REEXEC:-0}" != "1" ] && [ -f /mnt/wb-ntfs/Kiosk/install_kiosk.sh ]; then
  cp /mnt/wb-ntfs/Kiosk/install_kiosk.sh /tmp/install_kiosk_p3.sh
  chmod +x /tmp/install_kiosk_p3.sh
  export WB_KIOSK_REEXEC=1
  exec bash /tmp/install_kiosk_p3.sh
fi

ROOTFS_TAR="/mnt/wb-ntfs/Kiosk/kiosk-rootfs.tar.gz"
if [ ! -f "$ROOTFS_TAR" ]; then
  echo ""
  echo "ERROR: Kiosk image not found on this WipeBench USB stick:"
  echo "       $ROOTFS_TAR"
  echo ""
  echo "Rebuild this stick from an existing WipeBench Kiosk (with Kiosk bundle)"
  echo "or copy Kiosk/kiosk-rootfs.tar.gz onto WIPEBENCHNTFS\\Kiosk\\."
  echo ""
  read -r -p "Press Enter to exit..." _
  exit 1
fi

# Discover internal non-USB target disks
TARGETS=()
echo ""
echo "Detected internal target disk(s):"
idx=0
while IFS= read -r line; do
  [ -z "$line" ] && continue
  # NAME TYPE SIZE TRAN MODEL SERIAL
  name="$(echo "$line" | awk '{print $1}')"
  dtype="$(echo "$line" | awk '{print $2}')"
  size_b="$(echo "$line" | awk '{print $3}')"
  tran="$(echo "$line" | awk '{print $4}')"
  [ "$dtype" = "disk" ] || continue
  dev="/dev/$name"
  [ "$dev" = "$USB_DISK" ] && continue
  [ "$tran" = "usb" ] && continue
  [[ "$name" == loop* || "$name" == ram* || "$name" == sr* || "$name" == zram* ]] && continue
  [ "${size_b:-0}" -lt 32000000000 ] && continue
  model="$(lsblk -dn -o MODEL "$dev" 2>/dev/null | xargs || echo unknown)"
  serial="$(lsblk -dn -o SERIAL "$dev" 2>/dev/null | xargs || echo unknown)"
  size_gb=$(( size_b / 1000000000 ))
  idx=$((idx + 1))
  TARGETS+=("$dev")
  printf "  [%d] %-14s  %4d GB  (%s)  %s  SN:%s\n" "$idx" "$dev" "$size_gb" "${tran:-internal}" "$model" "$serial"
done < <(lsblk -dn -b -o NAME,TYPE,SIZE,TRAN)

if [ "${#TARGETS[@]}" -eq 0 ]; then
  echo "  (NONE FOUND — check internal SSD / BIOS storage mode AHCI vs RAID)"
  echo ""
  read -r -p "Press Enter to exit..." _
  exit 1
fi

TARGET_DISK=""
if [ "${#TARGETS[@]}" -eq 1 ]; then
  TARGET_DISK="${TARGETS[0]}"
else
  echo ""
  read -r -p "Select target disk number [1-${#TARGETS[@]}]: " pick
  if ! [[ "$pick" =~ ^[0-9]+$ ]] || [ "$pick" -lt 1 ] || [ "$pick" -gt "${#TARGETS[@]}" ]; then
    echo "Invalid selection. Aborted."
    read -r -p "Press Enter to exit..." _
    exit 1
  fi
  TARGET_DISK="${TARGETS[$((pick - 1))]}"
fi

TGT_SIZE_B="$(lsblk -dn -b -o SIZE "$TARGET_DISK")"
TGT_SIZE_GB=$(( TGT_SIZE_B / 1000000000 ))
TGT_MODEL="$(lsblk -dn -o MODEL "$TARGET_DISK" | xargs)"
TGT_SERIAL="$(lsblk -dn -o SERIAL "$TARGET_DISK" | xargs)"

echo ""
echo "======================================================================"
echo "  TARGET DISK TO BE COMPLETELY ERASED & INSTALLED AS KIOSK:"
echo "    Device : $TARGET_DISK"
echo "    Model  : $TGT_MODEL"
echo "    Serial : $TGT_SERIAL"
echo "    Size   : ${TGT_SIZE_GB} GB"
echo "======================================================================"
echo ""
if [ "$TGT_SIZE_GB" -lt 400 ]; then
  echo "  NOTE: Disk is ${TGT_SIZE_GB} GB (<400 GB). Kiosk OS + WinPE + Linux image"
  echo "  + install.wim will be copied; full Drivers library (~270 GB) will only"
  echo "  be copied if enough free space remains."
  echo ""
fi
read -r -p "Type INSTALL (all caps) to wipe $TARGET_DISK and install Kiosk: " confirm
if [ "$confirm" != "INSTALL" ]; then
  echo "Aborted — nothing was modified."
  read -r -p "Press Enter to exit..." _
  exit 1
fi

echo ""
echo "[1/6] Partitioning $TARGET_DISK (GPT: 512 MiB EFI + ext4 root)..."
for p in $(lsblk -ln -o NAME "$TARGET_DISK" | tail -n +2); do
  umount -lf "/dev/$p" 2>/dev/null || true
done
wipefs -a "$TARGET_DISK" >/dev/null 2>&1 || true
sgdisk --zap-all "$TARGET_DISK" >/dev/null 2>&1 || true
parted -s "$TARGET_DISK" \
  mklabel gpt \
  mkpart EFI fat32 1MiB 513MiB \
  set 1 esp on \
  mkpart root ext4 513MiB 100%
partprobe "$TARGET_DISK" 2>/dev/null || true
udevadm settle 2>/dev/null || true
sleep 2

TGT_P1="$(part_for "$TARGET_DISK" 1)"
TGT_P2="$(part_for "$TARGET_DISK" 2)"

echo "[2/6] Formatting EFI ($TGT_P1) and root ($TGT_P2)..."
mkfs.vfat -F 32 -n EFI "$TGT_P1" >/dev/null
mkfs.ext4 -F -L wipebench-kiosk "$TGT_P2" >/dev/null

mount "$TGT_P2" /target
mkdir -p /target/boot/efi
mount "$TGT_P1" /target/boot/efi

echo "[3/6] Extracting WipeBench Kiosk OS image (1-2 min)..."
tar --numeric-owner --xattrs --acls --warning=no-timestamp -xzf "$ROOTFS_TAR" -C /target

# Overlay latest Kiosk app scripts from the live USB stick's P2 so new installs never lag behind P2
if [ -d /opt/wipebench-station ]; then
  mkdir -p /target/opt/wipebench-station
  cp -a /opt/wipebench-station/*.py /target/opt/wipebench-station/ 2>/dev/null || true
  for s in live_kiosk.sh install_kiosk.sh launch_autowipe.sh autoscale-xrandr.sh patch-live-kiosk.sh capture-kiosk-image.sh; do
    [ -f "/opt/wipebench/$s" ] && cp -a "/opt/wipebench/$s" "/target/opt/wipebench-station/$s" && chmod +x "/target/opt/wipebench-station/$s"
  done
  [ -f /opt/wipebench-station/wipebench-kiosk ] && cp -a /opt/wipebench-station/wipebench-kiosk /target/usr/local/bin/wipebench-kiosk && chmod +x /target/usr/local/bin/wipebench-kiosk
  for pdir in /target/etc/opt/chrome/policies/managed /target/etc/chromium/policies/managed; do
    mkdir -p "$pdir"
    cat > "$pdir/wipebench-kiosk.json" <<'POL'
{
  "PasswordManagerEnabled": false,
  "AutofillAddressEnabled": false,
  "AutofillCreditCardEnabled": false
}
POL
  done
fi

echo "[4/6] Configuring new Kiosk identity, fstab, swap, and UEFI GRUB..."
EFI_UUID="$(blkid -s UUID -o value "$TGT_P1")"
ROOT_UUID="$(blkid -s UUID -o value "$TGT_P2")"

cat > /target/etc/fstab <<EOF
UUID=${ROOT_UUID}  /          ext4  errors=remount-ro  0  1
UUID=${EFI_UUID}   /boot/efi  vfat  umask=0077         0  1
EOF

# Create 4 GB swapfile if disk >= 80 GB
if [ "$TGT_SIZE_GB" -ge 80 ]; then
  fallocate -l 4G /target/swap.img 2>/dev/null || dd if=/dev/zero of=/target/swap.img bs=1M count=4096 status=none
  chmod 600 /target/swap.img
  mkswap /target/swap.img >/dev/null
  echo "/swap.img  none  swap  sw  0  0" >> /target/etc/fstab
fi

# Unique hostname + clean machine-id + fresh SSH host keys
DMI_SN="$(cat /sys/class/dmi/id/product_serial 2>/dev/null | tr -cd 'A-Za-z0-9' | tr '[:upper:]' '[:lower:]' | head -c 10 || true)"
NEW_HOST="wb-kiosk${DMI_SN:+-$DMI_SN}"
echo "$NEW_HOST" > /target/etc/hostname
sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t${NEW_HOST}/" /target/etc/hosts || true
grep -q "127.0.1.1" /target/etc/hosts || echo -e "127.0.1.1\t${NEW_HOST}" >> /target/etc/hosts

rm -f /target/etc/machine-id /target/var/lib/dbus/machine-id
rm -f /target/etc/ssh/ssh_host_*
rm -rf /target/root/.ssh /target/home/*/.ssh /target/root/.bash_history /target/home/*/.bash_history
mkdir -p /target/etc/netplan /target/var/lib/dockwipe/certificates
cat > /target/etc/netplan/60-wipebench-net.yaml <<'EOF'
network:
  version: 2
  renderer: networkd
  ethernets:
    all-eth:
      match:
        name: "en*"
      dhcp4: true
      optional: true
EOF
chmod 600 /target/etc/netplan/60-wipebench-net.yaml

# Prepare mount points and bind-mount for chroot GRUB install
mkdir -p /target/dev /target/proc /target/sys /target/run /target/tmp /target/srv/wipebench/images/payload
chmod 1777 /target/tmp
mount --bind /dev /target/dev
mount --bind /dev/pts /target/dev/pts
mount --bind /proc /target/proc
mount --bind /sys /target/sys
mount --bind /run /target/run
if mountpoint -q /sys/firmware/efi/efivars 2>/dev/null; then
  mkdir -p /target/sys/firmware/efi/efivars
  mount --bind /sys/firmware/efi/efivars /target/sys/firmware/efi/efivars || true
fi

if ! ls /target/boot/vmlinuz-* >/dev/null 2>&1; then
  echo "ERROR: Extracted Kiosk image is missing /boot/vmlinuz-*! Re-run capture-kiosk-image.sh on the source Kiosk." >&2
  read -r -p "Press Enter to exit..." _
  exit 1
fi

chroot /target /bin/bash -c "
  set -e
  systemd-machine-id-setup
  ssh-keygen -A >/dev/null 2>&1 || true
  update-initramfs -u
  grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=ubuntu --recheck
  grub-install --target=x86_64-efi --efi-directory=/boot/efi --removable --recheck
  update-grub
"

if [ ! -s /target/boot/grub/grub.cfg ] || [ ! -s /target/boot/efi/EFI/BOOT/BOOTX64.EFI ]; then
  echo "ERROR: GRUB UEFI install incomplete (/boot/grub/grub.cfg or EFI/BOOT/BOOTX64.EFI missing)." >&2
  read -r -p "Press Enter to exit..." _
  exit 1
fi

# Unmount virtual binds before payload copy
for m in /target/sys/firmware/efi/efivars /target/dev/pts /target/dev /target/proc /target/sys /target/run; do
  umount -lf "$m" 2>/dev/null || true
done

echo "[5/6] Copying WipeBench master payload from USB stick (offline)..."
IMG_DIR="/target/srv/wipebench/images"
mkdir -p "$IMG_DIR/efi" "$IMG_DIR/payload"

if mountpoint -q /mnt/wb-winpe; then
  echo "  - Copying UEFI GRUB boot files (efi/)..."
  [ -d /mnt/wb-winpe/EFI/Boot ] && mkdir -p "$IMG_DIR/efi/EFI" && rsync -a /mnt/wb-winpe/EFI/Boot "$IMG_DIR/efi/EFI/"
  [ -d /mnt/wb-winpe/boot/grub ] && mkdir -p "$IMG_DIR/efi/boot" && rsync -a /mnt/wb-winpe/boot/grub "$IMG_DIR/efi/boot/"
fi

# Apply optional stick branding (P3/Branding/) or keep installed Kiosk generic
if [ -d /mnt/wb-ntfs/Branding ] && { [ -f /mnt/wb-ntfs/Branding/brand.json ] || [ -f /mnt/wb-ntfs/Branding/logo.png ]; }; then
  echo "  - Applying organization branding from USB stick..."
  mkdir -p /target/etc/wipebench-kiosk
  cp -f /mnt/wb-ntfs/Branding/* /target/etc/wipebench-kiosk/ 2>/dev/null || true
else
  rm -rf /target/etc/wipebench-kiosk
fi
if [ -f /mnt/wb-ntfs/Wifi/stick-wifi.json ]; then
  python3 /opt/wipebench-station/netmanager.py --write-netplan /mnt/wb-ntfs/Wifi/stick-wifi.json /target/etc/netplan/60-wipebench-net.yaml 2>/dev/null || true
fi

echo "  - Capturing Linux WipeBench partition ($USB_P2 -> linux-part.img, 8 GiB)..."
dd if="$USB_P2" of="$IMG_DIR/linux-part.img" bs=4M status=progress conv=fsync

if [ -d /mnt/wb-ntfs/sources ]; then
  echo "  - Copying Windows install.wim (sources/)..."
  rsync -a --info=progress2 /mnt/wb-ntfs/sources/ "$IMG_DIR/payload/sources/"
fi

if [ -d /mnt/wb-ntfs/Kiosk ]; then
  echo "  - Copying Kiosk installer bundle (so this station can build Kiosk-capable sticks)..."
  rsync -a /mnt/wb-ntfs/Kiosk/ "$IMG_DIR/payload/Kiosk/"
fi

if [ -d /mnt/wb-ntfs/Tools ]; then
  mkdir -p /target/srv/wipebench/repo/tools
  rsync -a /mnt/wb-ntfs/Tools/ /target/srv/wipebench/repo/tools/
fi

if [ -d /mnt/wb-ntfs/CustomJohn ]; then
  rsync -a /mnt/wb-ntfs/CustomJohn/ "$IMG_DIR/payload/CustomJohn/"
fi

if [ -f /mnt/wb-ntfs/Kiosk/wipebench-image.json ]; then
  cp /mnt/wb-ntfs/Kiosk/wipebench-image.json "$IMG_DIR/wipebench-image.json"
fi

# Copy Drivers if enough free space exists on target disk
if [ -d /mnt/wb-ntfs/Drivers ]; then
  DRV_KB="$(du -sk /mnt/wb-ntfs/Drivers 2>/dev/null | awk '{print $1}' || echo 0)"
  AVAIL_KB="$(df -k --output=avail /target | tail -n1 | tr -d ' ')"
  NEED_KB=$(( DRV_KB + 10485760 ))  # +10 GB safety margin
  if [ "$AVAIL_KB" -gt "$NEED_KB" ]; then
    DRV_GB=$(awk "BEGIN{printf \"%.1f\", $DRV_KB/1048576}")
    echo "  - Copying full Drivers library (${DRV_GB} GB)..."
    USED0=$(df -k --output=used /target | tail -n1 | tr -d ' ')
    T0=$(date +%s)
    rsync -a /mnt/wb-ntfs/Drivers/ "$IMG_DIR/payload/Drivers/" &
    RPID=$!
    while kill -0 "$RPID" 2>/dev/null; do
      sleep 2
      USED1=$(df -k --output=used /target | tail -n1 | tr -d ' ')
      DONE_KB=$(( USED1 - USED0 ))
      [ "$DONE_KB" -lt 0 ] && DONE_KB=0
      [ "$DONE_KB" -gt "$DRV_KB" ] && DONE_KB=$DRV_KB
      NOW=$(date +%s)
      EL=$(( NOW - T0 ))
      [ "$EL" -lt 1 ] && EL=1
      DONE_GB=$(awk "BEGIN{printf \"%.1f\", $DONE_KB/1048576}")
      PCT=$(awk "BEGIN{printf \"%d\", ($DRV_KB>0 ? ($DONE_KB*100/$DRV_KB) : 0)}")
      MBPS=$(awk "BEGIN{printf \"%.1f\", ($DONE_KB/1024)/$EL}")
      printf "\r    Copying Drivers: %s GB / %s GB (%d%%, %s MB/s)   " "$DONE_GB" "$DRV_GB" "$PCT" "$MBPS"
    done
    wait "$RPID"
    printf "\r    Copying Drivers: %s GB / %s GB (100%%) — Done!        \n" "$DRV_GB" "$DRV_GB"
  else
    echo "  - Target disk has $((AVAIL_KB/1048576)) GB free; copying .generic Drivers only..."
    mkdir -p "$IMG_DIR/payload/Drivers"
    [ -d /mnt/wb-ntfs/Drivers/.generic ] && rsync -a /mnt/wb-ntfs/Drivers/.generic/ "$IMG_DIR/payload/Drivers/.generic/"
    [ -f /mnt/wb-ntfs/Drivers/sku-index.json ] && cp /mnt/wb-ntfs/Drivers/sku-index.json "$IMG_DIR/payload/Drivers/"
  fi
fi

chown -R 1000:1000 /target/srv/wipebench 2>/dev/null || true

echo "[6/6] Syncing and unmounting installed Kiosk SSD..."
sync
cleanup
trap - EXIT
sync

echo ""
echo "======================================================================"
echo "   WIPEBENCH KIOSK INSTALL COMPLETE!"
echo "   Hostname : $NEW_HOST"
echo "   Disk     : $TARGET_DISK ($TGT_MODEL)"
echo ""
echo "   Leave the USB stick plugged in and press ENTER to shut down."
echo "   Once powered off, remove the USB stick and turn the PC back on."
echo "======================================================================"
read -r _
# Use systemd poweroff while USB is still attached, with RAM-only SysRq fallback
# in case the operator already pulled the USB stick before pressing Enter.
systemctl poweroff 2>/dev/null || poweroff -f 2>/dev/null || {
  echo 1 > /proc/sys/kernel/sysrq 2>/dev/null || true
  echo o > /proc/sysrq-trigger 2>/dev/null || true
}
