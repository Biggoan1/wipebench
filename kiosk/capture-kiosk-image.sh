#!/usr/bin/env bash
# capture-kiosk-image.sh — Capture a clean, sanitized WipeBench Kiosk rootfs bundle
# onto /srv/wipebench/images/payload/Kiosk/ so every WipeBench USB stick can install
# a brand-new WipeBench Kiosk straight from the GRUB menu.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root (sudo $0)" >&2
  exit 1
fi

OUT_DIR="/srv/wipebench/images/payload/Kiosk"
mkdir -p "$OUT_DIR"
TMP_RAW="$OUT_DIR/kiosk-rootfs.tar.tmp"
TMP_TAR="$OUT_DIR/kiosk-rootfs.tar.gz.tmp"
FINAL_TAR="$OUT_DIR/kiosk-rootfs.tar.gz"

echo "=== Capturing sanitized WipeBench Kiosk OS image ==="
echo "Output: $FINAL_TAR"

trap 'rm -f "$TMP_RAW" "$TMP_TAR"' EXIT

# Pass 1: Capture live OS root (--one-file-system prevents crossing into /proc, /sys, /dev, /boot/efi, or USB mounts)
# GNU tar exits 1 on benign live-FS warnings ("file changed as we read it"); only exit >=2 is fatal.
rc=0
tar --one-file-system --numeric-owner --xattrs --acls --warning=no-file-changed -cf "$TMP_RAW" \
  --exclude='./proc/*' \
  --exclude='./sys/*' \
  --exclude='./dev/*' \
  --exclude='./run/*' \
  --exclude='./tmp/*' \
  --exclude='./mnt/*' \
  --exclude='./media/*' \
  --exclude='./lost+found' \
  --exclude='./boot/*' \
  --exclude='./swap.img' \
  --exclude='./srv/wipebench/images/*' \
  --exclude='./srv/wipebench/work/*' \
  --exclude='./srv/wipebench/repo/.git' \
  --exclude='./opt/lsoft' \
  --exclude='./var/cache/apt/archives/*.deb' \
  --exclude='./var/lib/apt/lists/*' \
  --exclude='./var/log/journal/*' \
  --exclude='./var/log/*.gz' \
  --exclude='./var/log/*.1' \
  --exclude='./var/lib/dockwipe/wipe-log.csv' \
  --exclude='./var/lib/dockwipe/certificates/*' \
  --exclude='./home/*/.config/wipebench-chrome' \
  --exclude='./home/*/.cache' \
  --exclude='./root/.cache' \
  --exclude='./root/.ssh' \
  --exclude='./root/.ssh/*' \
  --exclude='./home/*/.ssh' \
  --exclude='./home/*/.ssh/*' \
  --exclude='./root/.bash_history' \
  --exclude='./home/*/.bash_history' \
  --exclude='./etc/netplan/*' \
  --exclude='./etc/rsyslog.d/90-*.conf' \
  --exclude='./etc/ssh/ssh_host_*' \
  --exclude='./etc/machine-id' \
  -C / . || rc=$?
[ "$rc" -le 1 ] || exit "$rc"

# Pass 2: Append /boot cleanly (works whether /boot is a separate partition or on /, while still skipping /boot/efi)
tar --one-file-system --numeric-owner --xattrs --acls \
  --exclude='./efi' \
  --exclude='./efi/*' \
  --exclude='./lost+found' \
  --transform='flags=r;s|^\./|./boot/|' \
  -rf "$TMP_RAW" -C /boot .

# Sanity-check before compressing (use grep -c to drain stdin and avoid SIGPIPE under pipefail)
VMLINUZ_COUNT="$(tar -tf "$TMP_RAW" | grep -c '^\./boot/vmlinuz-' || true)"
if [ "${VMLINUZ_COUNT:-0}" -lt 1 ]; then
  echo "ERROR: Captured tar is missing ./boot/vmlinuz-*! Aborting." >&2
  exit 1
fi
SSH_LEAK_COUNT="$(tar -tf "$TMP_RAW" | grep -cE '^\./(root|home/[^/]+)/\.ssh(/|$)|id_ed25519|id_rsa' || true)"
if [ "${SSH_LEAK_COUNT:-0}" -gt 0 ]; then
  echo "ERROR: Captured tar contains user SSH keys/directories! Aborting." >&2
  exit 1
fi

gzip -1 -c "$TMP_RAW" > "$TMP_TAR"
rm -f "$TMP_RAW"

mv "$TMP_TAR" "$FINAL_TAR"
cp /opt/wipebench-station/install_kiosk.sh "$OUT_DIR/install_kiosk.sh"
chmod +x "$OUT_DIR/install_kiosk.sh"
[ -f /srv/wipebench/images/wipebench-image.json ] && cp /srv/wipebench/images/wipebench-image.json "$OUT_DIR/wipebench-image.json"
chown -R 1000:1000 "$OUT_DIR" 2>/dev/null || true

ls -lh "$OUT_DIR"
echo "=== Done! Every WipeBench USB stick built from this station now carries the Kiosk installer. ==="
