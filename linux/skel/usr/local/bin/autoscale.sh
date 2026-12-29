#!/usr/bin/env bash

# Detect DPI (dots per inch)
DPI=$(xdpyinfo | awk '/resolution:/ {print $2}' | cut -d 'x' -f1)

# If failed to detect DPI, default to 96
[ -z "$DPI" ] && DPI=96

# Convert DPI to XFCE scale:
# 96 DPI = 1.0
# 120 DPI = 1.25
# 144 DPI = 1.5
# 168 DPI = 1.75
# 192 DPI = 2.0

if   [ "$DPI" -lt 110 ]; then SCALE=1.0
elif [ "$DPI" -lt 130 ]; then SCALE=1.25
elif [ "$DPI" -lt 150 ]; then SCALE=1.5
elif [ "$DPI" -lt 180 ]; then SCALE=1.75
else SCALE=2.0
fi

xfconf-query -c xsettings -p /Xft/DPI -n -t int -s $(( DPI * SCALE ))
