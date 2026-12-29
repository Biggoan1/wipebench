#!/usr/bin/env bash
set -euo pipefail
SKIP_APT=0
[ "${1:-}" = "--skip-apt" ] && SKIP_APT=1
IMG_ROOT="/srv/wipebench/images"
MNT="/tmp/wb-live-chroot"
mkdir -p "$MNT"

patch_img() {
  local img_name="$1" mf_name="$2" mode="${3:-generic}"
  local img_path="$IMG_ROOT/$img_name"
  local mf_path="$IMG_ROOT/$mf_name"
  if [ ! -f "$img_path" ]; then
    echo "=== Skipping $img_name (not present on this kiosk) ==="
    return 0
  fi
  echo "=== Patching $img_name for WipeBench 2.0 ($mode) ==="
  mount -o loop "$img_path" "$MNT"
  trap 'for d in dev/pts dev proc sys run; do mountpoint -q "$MNT/$d" && umount -lf "$MNT/$d" || true; done; mountpoint -q "$MNT" && umount -lf "$MNT" || true' RETURN

  if [ "$SKIP_APT" -eq 0 ]; then
    for d in dev dev/pts proc sys run; do
      mkdir -p "$MNT/$d"
      mount --bind "/$d" "$MNT/$d"
    done

    # Temporary DNS for apt inside Debian 13 chroot
    local had_resolv=0
    if [ -L "$MNT/etc/resolv.conf" ] || [ -f "$MNT/etc/resolv.conf" ]; then
      mv "$MNT/etc/resolv.conf" "$MNT/etc/resolv.conf.wb-bak"
      had_resolv=1
    fi
    printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$MNT/etc/resolv.conf"

    DEBIAN_FRONTEND=noninteractive chroot "$MNT" /bin/bash -c "
      set -e
      apt-get update -qq
      apt-get install -y -qq --no-install-recommends chromium nwipe python3-yaml python3-hivex wimtools cabextract p7zip-full curl dosfstools
      apt-get clean
      rm -rf /var/lib/apt/lists/*
    "

    rm -f "$MNT/etc/resolv.conf"
    if [ "$had_resolv" -eq 1 ]; then
      mv "$MNT/etc/resolv.conf.wb-bak" "$MNT/etc/resolv.conf"
    fi
  fi

  # Copy WipeBench Kiosk app + scripts (keep linux-part.img 100% generic; branding rides on P3/Branding/)
  mkdir -p "$MNT/opt/wipebench-station"
  rm -f "$MNT/opt/wipebench-station/"*.png
  cp -a /opt/wipebench-station/*.py "$MNT/opt/wipebench-station/"
  [ -d /opt/wipebench-station/config ] && cp -a /opt/wipebench-station/config "$MNT/opt/wipebench-station/"
  rm -rf "$MNT/etc/wipebench-kiosk"
  cp -a /opt/wipebench-station/live_kiosk.sh "$MNT/opt/wipebench/live_kiosk.sh"
  cp -a /opt/wipebench-station/install_kiosk.sh "$MNT/opt/wipebench/install_kiosk.sh"
  cp -a /opt/wipebench-station/launch_autowipe.sh "$MNT/opt/wipebench/launch_autowipe.sh"
  cp -a /opt/wipebench-station/autoscale-xrandr.sh "$MNT/usr/local/bin/autoscale-xrandr.sh"
  chmod +x "$MNT/opt/wipebench/live_kiosk.sh" "$MNT/opt/wipebench/install_kiosk.sh" "$MNT/opt/wipebench/launch_autowipe.sh" "$MNT/usr/local/bin/autoscale-xrandr.sh"

  # Defense-in-depth: never leave user SSH keys or shell history inside stick Linux images
  rm -rf "$MNT/root/.ssh" "$MNT/home/"*"/.ssh" "$MNT/root/.bash_history" "$MNT/home/"*"/.bash_history"

  # Fix wired Ethernet DHCP + DNS on Debian 13 Live Stick:
  # (ifupdown ignores `en*` wildcards and systemd-resolved is not installed, so stale 127.0.0.53 breaks DNS)
  rm -f "$MNT/etc/network/interfaces.d/wired"
  cat > "$MNT/usr/local/bin/wb-wired-dhcp.sh" <<'WNET'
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
  chmod +x "$MNT/usr/local/bin/wb-wired-dhcp.sh"
  cat > "$MNT/etc/systemd/system/wipebench-wired-dhcp.service" <<'WUNIT'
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
  mkdir -p "$MNT/etc/systemd/system/multi-user.target.wants"
  ln -sfn /etc/systemd/system/wipebench-wired-dhcp.service "$MNT/etc/systemd/system/multi-user.target.wants/wipebench-wired-dhcp.service"
  if [ -f "$MNT/etc/resolv.conf" ] && grep -q '127\.0\.0\.53' "$MNT/etc/resolv.conf"; then
    printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$MNT/etc/resolv.conf"
  fi

  # Point XFCE autostart at launch_autowipe.sh (autoscale first, then upper-left terminal)
  cat > "$MNT/etc/xdg/autostart/wipebench-autowipe.desktop" <<'DESK'
[Desktop Entry]
Type=Application
Exec=/opt/wipebench/launch_autowipe.sh
Name=WipeBench Auto-Wipe
Comment=Autoscale display then launch WipeBench in upper-left terminal
X-GNOME-Autostart-enabled=true
DESK

  # Deduplicate & ensure wipebench.v2auto / v2wipeonly / wipeonly / kiosk hook in auto_wipe.sh
  python3 - "$MNT/opt/wipebench/auto_wipe.sh" <<'PY'
import re, sys
p = sys.argv[1]
txt = open(p, 'r', encoding='utf-8').read()
# Strip any previously duplicated live_kiosk.sh hook blocks
txt = re.sub(
    r'(?:# (?:LIVE KIOSK MODE|WIPEBENCH 2\.0 / LIVE KIOSK MODE)[^\n]*\n)?'
    r'if grep -qE? "wipebench[^"]*" /proc/cmdline; then\n\s*exec /opt/wipebench/live_kiosk\.sh\nfi\n*',
    '',
    txt,
)
hook = '''# WIPEBENCH 2.0 / LIVE KIOSK MODE
if grep -qE "wipebench\\.(kiosk|v2auto|v2wipeonly|wipeonly)" /proc/cmdline; then
    exec /opt/wipebench/live_kiosk.sh
fi

'''
marker = '# KIOSK INSTALLER MODE:'
if marker in txt:
    txt = txt.replace(marker, hook + marker, 1)
else:
    txt = txt.replace('set -e\n', 'set -e\n\n' + hook, 1)
open(p, 'w', encoding='utf-8').write(txt)
PY
  bash -n "$MNT/opt/wipebench/auto_wipe.sh"
  bash -n "$MNT/opt/wipebench/live_kiosk.sh"
  bash -n "$MNT/opt/wipebench/install_kiosk.sh"
  bash -n "$MNT/opt/wipebench/launch_autowipe.sh"
  bash -n "$MNT/usr/local/bin/autoscale-xrandr.sh"

  df -h "$MNT"
  for d in dev/pts dev proc sys run; do
    umount -lf "$MNT/$d" 2>/dev/null || true
  done
  sync
  umount "$MNT"
  trap - RETURN

  e2fsck -fy "$img_path" >/dev/null 2>&1 || true
  local digest
  digest="$(sha256sum "$img_path" | awk '{print toupper($1)}')"
  python3 - "$mf_path" "$digest" <<'PY'
import json, sys, time
mf_path, digest = sys.argv[1], sys.argv[2]
mf = json.loads(open(mf_path, 'r', encoding='utf-8-sig').read())
mf['linux_sha256'] = digest
mf['amended_utc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
mf['amended_why'] = 'added Live Kiosk (chromium+nwipe+station-web) + Install Kiosk + 28px HiDPI GRUB font'
open(mf_path, 'w', encoding='utf-8').write(json.dumps(mf, indent=4) + '\n')
print(f"Updated {mf_path}: sha256={digest[:16]}...")
PY
}

# Ensure clean pure-GRUB efi/ boot tree exists alongside linux images (no WinPE)
if [ ! -d "$IMG_ROOT/efi/EFI/Boot" ] && [ -d "$IMG_ROOT/winpe/EFI/Boot" ]; then
  echo "=== Migrating pure-GRUB boot files winpe/ -> efi/ (excluding WinPE/SMS/boot.wim) ==="
  mkdir -p "$IMG_ROOT/efi/EFI" "$IMG_ROOT/efi/boot"
  rsync -a "$IMG_ROOT/winpe/EFI/Boot" "$IMG_ROOT/efi/EFI/"
  rsync -a "$IMG_ROOT/winpe/boot/grub" "$IMG_ROOT/efi/boot/"
fi
if [ -d "$IMG_ROOT/efi/EFI/Boot" ]; then
  cat > "$IMG_ROOT/efi/EFI/Boot/grub.cfg" <<'EGRUB'
search --no-floppy --label --set=root WB_EFI
set prefix=($root)/boot/grub
configfile $prefix/grub.cfg
EGRUB
  [ -f /opt/wipebench-station/grub.cfg ] && cp -f /opt/wipebench-station/grub.cfg "$IMG_ROOT/efi/boot/grub/grub.cfg"
fi

patch_img "linux-part.img" "wipebench-image.json" "generic"
patch_img "linux-part.img.outside" "wipebench-image.outside.json" "generic"
rmdir "$MNT" 2>/dev/null || true
echo "=== BOTH IMAGES UPDATED FOR LIVE + INSTALL KIOSK ==="
