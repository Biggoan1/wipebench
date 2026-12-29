#!/usr/bin/env python3
"""netmanager.py - Touchscreen Wi-Fi & Ethernet manager for WipeBench Kiosk (netplan/networkd + Live Debian fallback)."""
import json, os, re, shutil, socket, subprocess, time
try:
    import yaml
except ImportError:
    yaml = None

IS_WINDOWS = (os.name == "nt")
NETPLAN_PATH = "/etc/netplan/60-wipebench-net.yaml"


def _find_bin(name):
    """Locate system networking binaries even when /usr/sbin is omitted from PATH."""
    p = shutil.which(name)
    if p:
        return p
    for d in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _wired_ifaces():
    out = []
    for name in sorted(os.listdir("/sys/class/net")):
        if name.startswith(("en", "eth")):
            out.append(name)
    return out


def _wifi_iface():
    for name in sorted(os.listdir("/sys/class/net")):
        if name.startswith("wl"):
            return name
    return ""


def _read_netplan():
    if os.path.isfile(NETPLAN_PATH):
        try:
            d = yaml.safe_load(open(NETPLAN_PATH, "r")) or {}
            if isinstance(d, dict) and "network" in d:
                return d
        except Exception:
            pass
    return {
        "network": {
            "version": 2,
            "renderer": "networkd",
            "ethernets": {
                "all-eth": {"match": {"name": "en*"}, "dhcp4": True, "optional": True}
            },
            "wifis": {},
        }
    }


def _write_netplan(data):
    os.makedirs(os.path.dirname(NETPLAN_PATH), exist_ok=True)
    tmp = NETPLAN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, sort_keys=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, NETPLAN_PATH)


def get_status():
    if IS_WINDOWS:
        ips = []
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip and not ip.startswith("127.") and ip not in ips:
                    ips.append(ip)
        except Exception:
            pass
        return {
            "interfaces": [{"name": "Windows Network", "kind": "ethernet", "state": "UP", "ips": ips}] if ips else [],
            "wifi": {"iface": "", "connected": False, "ssid": "", "freq": "", "signal": ""},
            "saved_ssids": [],
            "eth_mode": "dhcp",
            "eth_ip": ips[0] if ips else "",
            "eth_gw": "",
            "eth_dns": "",
            "windows_managed": True,
        }
    wif = _wifi_iface()
    ifaces = []
    try:
        raw = json.loads(subprocess.check_output(["ip", "-j", "addr"], text=True))
        for it in raw:
            name = it.get("ifname", "")
            if name == "lo" or name.startswith("wwan"):
                continue
            ips = [
                f"{a['local']}/{a['prefixlen']}"
                for a in it.get("addr_info", [])
                if a.get("family") == "inet"
            ]
            ifaces.append({
                "name": name,
                "kind": "wifi" if name.startswith("wl") else "ethernet",
                "state": it.get("operstate", "UNKNOWN"),
                "mac": it.get("address", ""),
                "ips": ips,
            })
    except Exception:
        pass

    wifi_link = {"iface": wif, "connected": False, "ssid": "", "freq": "", "signal": ""}
    if wif:
        try:
            out = subprocess.check_output(["iw", "dev", wif, "link"], text=True, stderr=subprocess.DEVNULL)
            if "Connected to" in out:
                wifi_link["connected"] = True
                m = re.search(r"SSID:\s*(.+)", out)
                if m:
                    wifi_link["ssid"] = m.group(1).strip()
                m = re.search(r"freq:\s*([\d.]+)", out)
                if m:
                    f = float(m.group(1))
                    wifi_link["freq"] = f"{'5 GHz' if f >= 4900 else '2.4 GHz'} ({int(f)} MHz)"
                m = re.search(r"signal:\s*(-\d+\s*dBm)", out)
                if m:
                    wifi_link["signal"] = m.group(1)
        except Exception:
            pass

    np = _read_netplan()
    saved_ssids = []
    for _, wcfg in (np.get("network", {}).get("wifis") or {}).items():
        for ssid in (wcfg.get("access-points") or {}).keys():
            if ssid not in saved_ssids:
                saved_ssids.append(ssid)

    eth_cfg = (np.get("network", {}).get("ethernets") or {}).get("all-eth", {})
    eth_mode = "dhcp" if eth_cfg.get("dhcp4", True) else "static"
    return {
        "interfaces": ifaces,
        "wifi": wifi_link,
        "saved_ssids": saved_ssids,
        "eth_mode": eth_mode,
        "eth_addresses": eth_cfg.get("addresses", []),
    }


def scan_wifi():
    wif = _wifi_iface()
    if not wif:
        raise RuntimeError("No Wi-Fi interface found")
    subprocess.run(["rfkill", "unblock", "all"], check=False)
    subprocess.run(["ip", "link", "set", wif, "up"], check=False)
    out = subprocess.check_output(["iw", "dev", wif, "scan"], text=True, stderr=subprocess.STDOUT, timeout=20)
    nets = {}
    cur = None
    for line in out.splitlines():
        if line.startswith("BSS "):
            if cur and cur["ssid"]:
                prev = nets.get(cur["ssid"])
                if not prev or cur["signal_dbm"] > prev["signal_dbm"]:
                    nets[cur["ssid"]] = cur
            cur = {"ssid": "", "signal_dbm": -100, "freq": 0, "band": "", "security": "Open"}
        elif cur is not None:
            s = line.strip()
            if s.startswith("SSID:"):
                cur["ssid"] = s.split(":", 1)[1].strip()
            elif s.startswith("freq:"):
                try:
                    cur["freq"] = int(float(s.split(":", 1)[1].strip()))
                    cur["band"] = "5 GHz" if cur["freq"] >= 4900 else "2.4 GHz"
                except ValueError:
                    pass
            elif s.startswith("signal:"):
                m = re.search(r"(-\d+)", s)
                if m:
                    cur["signal_dbm"] = int(m.group(1))
            elif s.startswith("RSN:") or "WPA" in s:
                cur["security"] = "WPA2/WPA3"
    if cur and cur["ssid"]:
        prev = nets.get(cur["ssid"])
        if not prev or cur["signal_dbm"] > prev["signal_dbm"]:
            nets[cur["ssid"]] = cur

    res = sorted(nets.values(), key=lambda x: x["signal_dbm"], reverse=True)
    return res


def connect_wifi(ssid, password=""):
    ssid = (ssid or "").strip()
    if not ssid:
        raise RuntimeError("SSID is required")
    wif = _wifi_iface()
    if not wif:
        raise RuntimeError("No Wi-Fi interface found")

    np = _read_netplan()
    net = np.setdefault("network", {"version": 2, "renderer": "networkd"})
    net["version"] = 2
    net["renderer"] = "networkd"
    net.setdefault("ethernets", {"all-eth": {"match": {"name": "en*"}, "dhcp4": True, "optional": True}})
    wifis = net.setdefault("wifis", {})
    wcfg = wifis.setdefault(wif, {"dhcp4": True, "optional": True, "access-points": {}})
    wcfg["dhcp4"] = True
    wcfg["optional"] = True
    aps = wcfg.setdefault("access-points", {})
    aps[ssid] = {"password": password} if password else {}

    _write_netplan(np)
    subprocess.run(["rfkill", "unblock", "all"], check=False)
    netplan_bin = _find_bin("netplan")
    if netplan_bin:
        subprocess.run([netplan_bin, "apply"], check=True, timeout=30)
    else:
        # Live Kiosk (Debian 13) fallback via wpa_supplicant + dhclient
        os.makedirs("/run/wipebench-wifi", exist_ok=True)
        wconf = "/run/wipebench-wifi/wpa.conf"
        with open(wconf, "w", encoding="utf-8") as f:
            f.write('ctrl_interface=/run/wpa_supplicant\nupdate_config=1\nnetwork={\n')
            f.write(f'  ssid="{ssid}"\n')
            if password:
                f.write(f'  psk="{password}"\n')
            else:
                f.write('  key_mgmt=NONE\n')
            f.write('}\n')
        os.chmod(wconf, 0o600)
        subprocess.run(["pkill", "-f", f"wpa_supplicant.*{wif}"], check=False)
        subprocess.run(["ip", "link", "set", wif, "up"], check=False)
        wpa_bin = _find_bin("wpa_supplicant") or "wpa_supplicant"
        subprocess.run([wpa_bin, "-B", "-i", wif, "-c", wconf], check=True, timeout=15)
        dhclient_bin = _find_bin("dhclient")
        dhcpcd_bin = _find_bin("dhcpcd")
        udhcpc_bin = _find_bin("udhcpc")
        if dhclient_bin:
            subprocess.Popen([dhclient_bin, "-1", wif], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif dhcpcd_bin:
            subprocess.Popen([dhcpcd_bin, "-1", wif], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif udhcpc_bin:
            subprocess.Popen([udhcpc_bin, "-i", wif, "-n", "-q"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Wait briefly for association + IP
    for _ in range(12):
        st = get_status()
        w_if = [i for i in st["interfaces"] if i["name"] == wif]
        if st["wifi"]["connected"] and st["wifi"]["ssid"] == ssid and w_if and w_if[0]["ips"]:
            return st
        time.sleep(1)
    return get_status()


def forget_wifi(ssid):
    ssid = (ssid or "").strip()
    np = _read_netplan()
    for _, wcfg in (np.get("network", {}).get("wifis") or {}).items():
        aps = wcfg.get("access-points") or {}
        aps.pop(ssid, None)
    _write_netplan(np)
    netplan_bin = _find_bin("netplan")
    if netplan_bin:
        subprocess.run([netplan_bin, "apply"], check=False, timeout=30)
    return get_status()


def set_ethernet(mode="dhcp", address="", gateway="", dns=""):
    np = _read_netplan()
    net = np.setdefault("network", {"version": 2, "renderer": "networkd"})
    eths = net.setdefault("ethernets", {})
    if mode == "static":
        if not address or "/" not in address:
            raise RuntimeError("Static IP must be in CIDR format, e.g. 192.168.1.50/24")
        cfg = {"match": {"name": "en*"}, "dhcp4": False, "optional": True, "addresses": [address.strip()]}
        if gateway.strip():
            cfg["routes"] = [{"to": "default", "via": gateway.strip()}]
        if dns.strip():
            cfg["nameservers"] = {"addresses": [x.strip() for x in dns.split(",") if x.strip()]}
        eths["all-eth"] = cfg
    else:
        eths["all-eth"] = {"match": {"name": "en*"}, "dhcp4": True, "optional": True}
    _write_netplan(np)
    netplan_bin = _find_bin("netplan")
    if netplan_bin:
        subprocess.run([netplan_bin, "apply"], check=True, timeout=30)
    else:
        # Live Kiosk (Debian 13) fallback: bring up wired NICs and run dhclient or static ip
        wired = _wired_ifaces()
        if not wired:
            raise RuntimeError("No wired Ethernet interface found")
        dhclient_bin = _find_bin("dhclient")
        dhcpcd_bin = _find_bin("dhcpcd")
        for iface in wired:
            subprocess.run(["pkill", "-f", f"(dhclient|dhcpcd).*{iface}"], check=False)
            subprocess.run(["ip", "link", "set", iface, "up"], check=False)
            if mode == "static":
                subprocess.run(["ip", "addr", "flush", "dev", iface], check=False)
                subprocess.run(["ip", "addr", "add", address.strip(), "dev", iface], check=True)
                if gateway.strip():
                    subprocess.run(["ip", "route", "replace", "default", "via", gateway.strip(), "dev", iface], check=False)
                if dns.strip():
                    lines = [f"nameserver {x.strip()}\n" for x in dns.split(",") if x.strip()]
                    if lines:
                        with open("/etc/resolv.conf", "w", encoding="utf-8") as rf:
                            rf.writelines(lines)
                break
            else:
                subprocess.run(["ip", "addr", "flush", "dev", iface], check=False)
                if dhclient_bin:
                    subprocess.run([dhclient_bin, "-1", iface], check=False, timeout=15)
                elif dhcpcd_bin:
                    subprocess.run([dhcpcd_bin, "-1", iface], check=False, timeout=15)
        if mode != "static":
            for _ in range(5):
                st = get_status()
                if any(i["kind"] == "ethernet" and i["ips"] for i in st["interfaces"]):
                    return st
                time.sleep(1)
    return get_status()


def check_captive_portal():
    """Probe plain HTTP connectivity check without following redirects to detect corporate/guest captive portals."""
    import urllib.request, urllib.error

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    probe_url = "http://connectivitycheck.gstatic.com/generate_204"
    try:
        req = urllib.request.Request(probe_url, headers={"User-Agent": "WipeBenchKiosk/1.1"})
        with opener.open(req, timeout=5) as resp:
            code = resp.getcode()
            if code == 204:
                return {"status": "online", "portal_url": "", "message": "Internet connected (no captive portal)"}
            return {
                "status": "captive",
                "portal_url": "http://neverssl.com/",
                "message": f"Captive portal intercepted HTTP probe (HTTP {code}) — sign-in required",
            }
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            loc = e.headers.get("Location") or "http://neverssl.com/"
            return {
                "status": "captive",
                "portal_url": loc,
                "message": "Captive portal sign-in required (Guest Wi-Fi terms / login)",
            }
        return {"status": "captive", "portal_url": "http://neverssl.com/", "message": f"Portal check returned HTTP {e.code}"}
    except Exception as e:
        return {"status": "offline", "portal_url": "", "message": f"No internet access ({str(e)[:80]})"}


def _find_kiosk_display_env():
    """Locate the running Sway Wayland or X11 display environment so we can open a floating portal window."""
    env = os.environ.copy()
    # Check Sway Wayland socket (installed Kiosk on tty1 running as uid 1000)
    for uid in (1000, 0):
        rdir = f"/run/user/{uid}"
        if os.path.isdir(rdir):
            for fn in sorted(os.listdir(rdir)):
                if fn.startswith("wayland-") and not fn.endswith(".lock"):
                    env["XDG_RUNTIME_DIR"] = rdir
                    env["WAYLAND_DISPLAY"] = fn
                    env["WB_RUN_UID"] = str(uid)
                    return env, "wayland"
    # Fallback to X11 (Live Kiosk on Debian 13 XFCE)
    env["DISPLAY"] = env.get("DISPLAY") or ":0"
    if os.path.isfile("/root/.Xauthority"):
        env["XAUTHORITY"] = "/root/.Xauthority"
    return env, "x11"


def close_captive_portal():
    subprocess.run(["pkill", "-f", "/tmp/wb-portal-chrome"], check=False)
    return {"ok": True}


def open_captive_portal(url=""):
    """Launch a centered floating Chrome/Chromium sign-in popup on top of the Kiosk (never exposes Linux desktop)."""
    import shutil
    portal_url = (url or "").strip()
    if not portal_url:
        st = check_captive_portal()
        portal_url = st.get("portal_url") or "http://neverssl.com/"

    close_captive_portal()
    browser = shutil.which("google-chrome-stable") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not browser:
        raise RuntimeError("No Chromium/Chrome binary found to open captive portal")

    env, mode = _find_kiosk_display_env()
    prof = "/tmp/wb-portal-chrome"
    shutil.rmtree(prof, ignore_errors=True)
    os.makedirs(prof, exist_ok=True)

    cmd = [
        browser,
        f"--app={portal_url}",
        "--class=WipeBenchPortal",
        "--window-size=960,640",
        "--no-first-run",
        "--noerrdialogs",
        "--disable-infobars",
        "--ignore-certificate-errors",
        f"--user-data-dir={prof}",
    ]
    if mode == "wayland":
        cmd.insert(1, "--ozone-platform=wayland")
        uid = int(env.pop("WB_RUN_UID", "1000"))
        if uid != 0 and os.geteuid() == 0:
            os.chown(prof, uid, uid)
            run_cmd = ["sudo", "-u", f"#{uid}", "env",
                       f"XDG_RUNTIME_DIR={env['XDG_RUNTIME_DIR']}",
                       f"WAYLAND_DISPLAY={env['WAYLAND_DISPLAY']}"] + cmd
        else:
            run_cmd = cmd
    else:
        cmd.insert(1, "--no-sandbox")
        run_cmd = cmd

    subprocess.Popen(run_cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return {"ok": True, "portal_url": portal_url, "mode": mode}
