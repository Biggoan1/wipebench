#!/usr/bin/env bash
# build-linux-image.sh — Build the WipeBench 2.0/3.0 Debian 13 Linux image + pure-GRUB EFI boot tree from scratch.
#
# Works on native Debian/Ubuntu Linux AND Windows WSL2 (Ubuntu/Debian).
# 100% open-source, zero WinPE, zero licensed binaries, zero SSH keys, zero organization secrets.
#
# Usage:
#   sudo tools/build-linux-image.sh [--out DIR] [--size 8] [--compress] [--mirror URL]
#
# Outputs into --out (default: ./build/images):
#   - linux-part.img          8 GiB ext4 image (label WIPEBENCHTUX, UUID d31e5eda-4283-4d3a-983d-2a285a1f0d60)
#   - linux-part.img.zst      (when --compress is given — ~800 MB zstd archive for distribution)
#   - efi/                    ~10 MB pure-GRUB UEFI Secure Boot tree (Shim + GRUB + 28px HiDPI font)
#   - efi.tar.gz              (when --compress is given)
#   - wipebench-image.json    manifest consumed by both Linux and Windows Kiosk builders
set -euo pipefail

OUT_DIR=""
SIZE_GIB=8
MIRROR="http://deb.debian.org/debian"
COMPRESS=0
KEEP=0

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT_DIR="$2"; shift 2 ;;
    --size) SIZE_GIB="$2"; shift 2 ;;
    --mirror) MIRROR="$2"; shift 2 ;;
    --compress) COMPRESS=1; shift ;;
    --keep-rootfs) KEEP=1; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "ERROR: run as root (sudo $0 ...)" >&2; exit 1; }
for t in mmdebstrap mkfs.ext4 rsync; do
  command -v "$t" >/dev/null || { echo "ERROR: missing tool '$t' (install: apt-get install -y mmdebstrap e2fsprogs rsync zstd)" >&2; exit 1; }
done

REPO="$(cd "$(dirname "$0")/.." && pwd)"
[ -n "$OUT_DIR" ] || OUT_DIR="$REPO/build/images"
mkdir -p "$OUT_DIR"

LINUX_UUID="d31e5eda-4283-4d3a-983d-2a285a1f0d60"
LABEL="WIPEBENCHTUX"
OUT_IMG="$OUT_DIR/linux-part.img"
OUT_EFI="$OUT_DIR/efi"
WORK="$(mktemp -d /var/tmp/wb-build.XXXXXX)"
ROOTFS="$WORK/rootfs"
MNT="$WORK/mnt"
STAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
GITREV="$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo nogit)"
WB_VER="$(python3 -c "import sys; sys.path.insert(0, '$REPO/kiosk'); import version; print(version.VERSION)" 2>/dev/null || echo '3.0.0')"
WB_BUILD="$(python3 -c "import sys; sys.path.insert(0, '$REPO/kiosk'); import version; print(version.BUILD)" 2>/dev/null || date -u +%Y.%m.%d.1)"

cleanup() {
  mountpoint -q "$MNT" 2>/dev/null && umount "$MNT" || true
  if [ "$KEEP" -eq 1 ]; then
    echo "Kept staging rootfs at $ROOTFS"
  else
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT
log() { echo "[$(date +%H:%M:%S)] $*"; }

PKGS="$(grep -v '^\s*#' "$REPO/linux/packages.txt" | grep -v '^\s*$' | tr '\n' ',' | sed 's/,$//')"
log "Building WipeBench v${WB_VER} (${WB_BUILD}, git ${GITREV}) -> $OUT_DIR"

# 1. Bootstrap Debian 13 (trixie) cleanly via mmdebstrap (safe chroot plumbing, no host /sys bind leaks)
log "Step 1/6: mmdebstrap Debian 13 (trixie) ($(echo "$PKGS" | tr ',' '\n' | wc -l) packages)..."
mmdebstrap --mode=root --variant=important --components="main non-free-firmware" \
  --include="$PKGS" \
  --aptopt='Acquire::Languages "none"' \
  --dpkgopt='path-exclude=/usr/share/doc/*/changelog*' \
  --customize-hook='echo wipebench > "$1/etc/hostname"' \
  --customize-hook='printf "127.0.0.1\tlocalhost\n127.0.1.1\twipebench\n\n::1     localhost ip6-localhost ip6-loopback\n" > "$1/etc/hosts"' \
  --customize-hook='echo "en_US.UTF-8 UTF-8" > "$1/etc/locale.gen"; chroot "$1" locale-gen >/dev/null; echo "LANG=en_US.UTF-8" > "$1/etc/default/locale"' \
  --customize-hook='ln -sf /usr/share/zoneinfo/UTC "$1/etc/localtime"; echo UTC > "$1/etc/timezone"' \
  trixie "$ROOTFS" "$MIRROR"

# 2. Install WipeBench 2.0/3.0 Kiosk app & scripts
log "Step 2/6: Installing WipeBench Kiosk & Pure-Linux scripts..."
install -d -m 755 "$ROOTFS/opt/wipebench" "$ROOTFS/opt/wipebench-station" "$ROOTFS/usr/local/bin"
cp -a "$REPO/linux/opt/wipebench/." "$ROOTFS/opt/wipebench/" 2>/dev/null || true
cp -a "$REPO/kiosk/"*.py "$ROOTFS/opt/wipebench-station/"
[ -d "$REPO/config" ] && cp -a "$REPO/config" "$ROOTFS/opt/wipebench-station/"
install -m 755 "$REPO/kiosk/live_kiosk.sh" "$ROOTFS/opt/wipebench/live_kiosk.sh"
install -m 755 "$REPO/kiosk/install_kiosk.sh" "$ROOTFS/opt/wipebench/install_kiosk.sh"
install -m 755 "$REPO/kiosk/launch_autowipe.sh" "$ROOTFS/opt/wipebench/launch_autowipe.sh"
install -m 755 "$REPO/kiosk/autoscale-xrandr.sh" "$ROOTFS/usr/local/bin/autoscale-xrandr.sh"
chmod 755 "$ROOTFS"/opt/wipebench/*.sh 2>/dev/null || true

# 3. Apply desktop/autologin skeleton + wired DHCP + clean DNS
log "Step 3/6: Applying kiosk desktop skeleton & networking..."
rsync -a --exclude logind.conf.fragment "$REPO/linux/skel/" "$ROOTFS/"
chmod 755 "$ROOTFS"/usr/local/bin/*.sh 2>/dev/null || true
if [ -f "$REPO/linux/skel/logind.conf.fragment" ]; then
  while IFS= read -r line; do
    k="${line%%=*}"
    sed -i "/^#\?${k}=/d" "$ROOTFS/etc/systemd/logind.conf"
    echo "$line" >> "$ROOTFS/etc/systemd/logind.conf"
  done < "$REPO/linux/skel/logind.conf.fragment"
fi
sed -i 's/^\(auth\s\+required\s\+pam_succeed_if\.so user != root quiet_success\)/#\1/' "$ROOTFS/etc/pam.d/lightdm-autologin" 2>/dev/null || true
chroot "$ROOTFS" systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target >/dev/null 2>&1 || true
chroot "$ROOTFS" systemctl enable lightdm >/dev/null 2>&1 || true
chroot "$ROOTFS" passwd -d root >/dev/null

cat > "$ROOTFS/etc/xdg/autostart/wipebench-autowipe.desktop" <<'DESK'
[Desktop Entry]
Type=Application
Exec=/opt/wipebench/launch_autowipe.sh
Name=WipeBench 2.0
Comment=Launch WipeBench 2.0 / Live Kiosk
X-GNOME-Autostart-enabled=true
DESK

cat > "$ROOTFS/etc/network/interfaces" <<'NET'
source /etc/network/interfaces.d/*

auto lo
iface lo inet loopback
NET
rm -f "$ROOTFS/etc/network/interfaces.d/wired"
cat > "$ROOTFS/usr/local/bin/wb-wired-dhcp.sh" <<'WNET'
#!/usr/bin/env bash
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
for p in /sys/class/net/en* /sys/class/net/eth*; do
  [ -e "$p" ] || continue
  iface="$(basename "$p")"
  ip link set "$iface" up 2>/dev/null || true
  if ! ip -4 -o addr show dev "$iface" 2>/dev/null | grep -q 'inet '; then
    if [ -x /usr/sbin/dhclient ]; then
      /usr/sbin/dhclient -nw "$iface" >/dev/null 2>&1 || true
    elif [ -x /usr/sbin/dhcpcd ]; then
      /usr/sbin/dhcpcd -b "$iface" >/dev/null 2>&1 || true
    fi
  fi
done
WNET
chmod +x "$ROOTFS/usr/local/bin/wb-wired-dhcp.sh"
cat > "$ROOTFS/etc/systemd/system/wipebench-wired-dhcp.service" <<'WUNIT'
[Unit]
Description=WipeBench Live Wired Ethernet DHCP
After=network-pre.target systemd-udev-settle.service
Wants=network-pre.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/wb-wired-dhcp.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
WUNIT
mkdir -p "$ROOTFS/etc/systemd/system/multi-user.target.wants"
ln -sfn /etc/systemd/system/wipebench-wired-dhcp.service "$ROOTFS/etc/systemd/system/multi-user.target.wants/wipebench-wired-dhcp.service"
printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$ROOTFS/etc/resolv.conf"

# 4. Generate pure-GRUB EFI boot tree (efi/, ~10 MB, ZERO WinPE!)
log "Step 4/6: Generating pure-GRUB UEFI Secure Boot tree -> $OUT_EFI..."
rm -rf "$OUT_EFI"
mkdir -p "$OUT_EFI/EFI/Boot" "$OUT_EFI/boot/grub/fonts" "$OUT_EFI/boot/grub/x86_64-efi"
cp -f "$ROOTFS/usr/lib/shim/shimx64.efi.signed" "$OUT_EFI/EFI/Boot/bootx64.efi"
cp -f "$ROOTFS/usr/lib/shim/mmx64.efi" "$OUT_EFI/EFI/Boot/mmx64.efi" 2>/dev/null || true
cp -f "$ROOTFS/usr/lib/grub/x86_64-efi-signed/grubx64.efi.signed" "$OUT_EFI/EFI/Boot/grubx64.efi"
cp -a "$ROOTFS/usr/lib/grub/x86_64-efi/"*.mod "$OUT_EFI/boot/grub/x86_64-efi/" 2>/dev/null || true
cp -a "$ROOTFS/usr/lib/grub/x86_64-efi/"*.lst "$OUT_EFI/boot/grub/x86_64-efi/" 2>/dev/null || true
if [ -f "$ROOTFS/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf" ]; then
  chroot "$ROOTFS" grub-mkfont -s 28 -n wipebench28 -o /tmp/wipebench28.pf2 /usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf || true
  [ -f "$ROOTFS/tmp/wipebench28.pf2" ] && mv -f "$ROOTFS/tmp/wipebench28.pf2" "$OUT_EFI/boot/grub/fonts/wipebench28.pf2"
fi
[ -f "$ROOTFS/usr/share/grub/unicode.pf2" ] && cp -f "$ROOTFS/usr/share/grub/unicode.pf2" "$OUT_EFI/boot/grub/fonts/unicode.pf2"
cat > "$OUT_EFI/EFI/Boot/grub.cfg" <<'EGRUB'
search --no-floppy --label --set=root WB_EFI
set prefix=($root)/boot/grub
configfile $prefix/grub.cfg
EGRUB
cp -f "$REPO/kiosk/grub.cfg" "$OUT_EFI/boot/grub/grub.cfg"

# 5. Kernel symlinks, fstab, strict secret/SSH scrub
log "Step 5/6: Configuring fstab, kernel links, and scrubbing temporary files..."
echo "UUID=$LINUX_UUID  /  ext4  errors=remount-ro  0  1" > "$ROOTFS/etc/fstab"
K="$(ls "$ROOTFS"/boot/vmlinuz-* | sed 's#.*/vmlinuz-##' | sort -V | tail -1)"
[ -n "$K" ] || { echo "ERROR: no kernel installed in rootfs" >&2; exit 1; }
ln -sfn "boot/vmlinuz-$K" "$ROOTFS/vmlinuz"
ln -sfn "boot/initrd.img-$K" "$ROOTFS/initrd.img"
chroot "$ROOTFS" apt-get clean >/dev/null
rm -rf "$ROOTFS"/var/lib/apt/lists/* "$ROOTFS"/tmp/* "$ROOTFS"/root/.ssh "$ROOTFS"/home/*/.ssh "$ROOTFS"/root/.bash_history "$ROOTFS"/etc/wipebench-kiosk
: > "$ROOTFS/etc/machine-id"
rm -f "$ROOTFS/var/lib/dbus/machine-id"

# 6. Pack 8 GiB ext4 image + manifest (+ optional zstd release artifacts)
log "Step 6/6: Creating ${SIZE_GIB} GiB ext4 image -> $OUT_IMG..."
rm -f "$OUT_IMG"
truncate -s "${SIZE_GIB}G" "$OUT_IMG"
mkfs.ext4 -q -F -L "$LABEL" -U "$LINUX_UUID" "$OUT_IMG"
mkdir -p "$MNT"
mount -o loop "$OUT_IMG" "$MNT"
rsync -aHAX --numeric-ids "$ROOTFS/" "$MNT/"
sync
USED="$(df -h --output=used "$MNT" | tail -1 | tr -d ' ')"
umount "$MNT"

SHA="$(sha256sum "$OUT_IMG" | awk '{print toupper($1)}')"
IMG_BYTES="$(stat -c %s "$OUT_IMG")"
cat > "$OUT_DIR/wipebench-image.json" <<EOF
{
    "version": "${WB_VER}",
    "build": "${WB_BUILD}",
    "captured_utc": "${STAMP}",
    "captured_from": "build-linux-image.sh (${GITREV}, kernel ${K})",
    "linux_image": "linux-part.img",
    "linux_image_bytes": ${IMG_BYTES},
    "linux_part_bytes": ${IMG_BYTES},
    "linux_sha256": "${SHA}",
    "compressed": false,
    "efi_dir": "efi",
    "partitions": [
        {"label": "WB_EFI", "size_mb": 512, "fs": "FAT32", "n": 1},
        {"label": "WIPEBENCHTUX", "size_gb": ${SIZE_GIB}, "fs": "ext4(raw image)", "n": 2},
        {"label": "WIPEBENCHNTFS", "size_gb": "rest", "fs": "NTFS", "n": 3}
    ],
    "payload_dir": "payload"
}
EOF

if [ "$COMPRESS" -eq 1 ]; then
  log "Compressing release artifacts (zstd -9 + efi.tar.gz)..."
  zstd -T0 -9 -f "$OUT_IMG" -o "$OUT_IMG.zst"
  tar -C "$OUT_DIR" -czf "$OUT_DIR/efi.tar.gz" efi
  (cd "$OUT_DIR" && sha256sum linux-part.img.zst efi.tar.gz wipebench-image.json > SHA256SUMS.txt)
fi

log "DONE: $OUT_IMG ($USED used, sha256=${SHA:0:16}...)"
