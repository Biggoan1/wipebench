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


# --- BOOT STICK WI-FI CONFIG + HOST (WINDOWS / LINUX) WI-FI PROFILE IMPORT ---

def stick_wifi_path():
    """Return host-side path to stick-wifi.json (never in git, never in linux-part.img)."""
    if IS_WINDOWS:
        default_dir = os.path.join(os.environ.get("WIPEBENCH_IMAGES", r"C:\WipeBenchImages"), "branding")
    else:
        default_dir = "/etc/wipebench-kiosk"
    bdir = os.environ.get("WIPEBENCH_BRAND_DIR", default_dir)
    return os.path.join(bdir, "stick-wifi.json")


def load_stick_wifi(mask_psk=True):
    """Load saved Boot Stick Wi-Fi networks."""
    p = stick_wifi_path()
    nets = []
    if os.path.isfile(p):
        try:
            raw = json.loads(open(p, "r", encoding="utf-8").read())
            for item in (raw.get("networks") or []):
                ssid = str(item.get("ssid") or "").strip()
                if not ssid:
                    continue
                psk = str(item.get("psk") or "")
                sec = str(item.get("security") or ("wpa2" if psk else "open")).strip().lower()
                entry = {"ssid": ssid, "security": sec, "has_psk": bool(psk)}
                if not mask_psk:
                    entry["psk"] = psk
                nets.append(entry)
        except Exception:
            pass
    return {"networks": nets, "count": len(nets), "path": p}


def _write_stick_wifi(nets):
    p = stick_wifi_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    clean = []
    seen = set()
    for item in nets:
        ssid = str(item.get("ssid") or "").strip()
        if not ssid or ssid.lower() in seen:
            continue
        seen.add(ssid.lower())
        psk = str(item.get("psk") or "")
        sec = str(item.get("security") or ("wpa2" if psk else "open")).strip().lower()
        clean.append({"ssid": ssid, "psk": psk, "security": sec})
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"networks": clean}, f, indent=2)
    if not IS_WINDOWS:
        os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return load_stick_wifi(mask_psk=True)


def add_stick_wifi(ssid, psk="", security=""):
    ssid = (ssid or "").strip()
    if not ssid:
        raise RuntimeError("SSID is required.")
    psk = str(psk or "")
    sec = (security or ("wpa2" if psk else "open")).strip().lower()
    cur = load_stick_wifi(mask_psk=False)["networks"]
    updated = False
    for n in cur:
        if n["ssid"].lower() == ssid.lower():
            n["ssid"] = ssid
            n["psk"] = psk
            n["security"] = sec
            updated = True
            break
    if not updated:
        cur.append({"ssid": ssid, "psk": psk, "security": sec})
    return _write_stick_wifi(cur)


def delete_stick_wifi(ssid):
    target = (ssid or "").strip().lower()
    cur = load_stick_wifi(mask_psk=False)["networks"]
    cur = [n for n in cur if n["ssid"].lower() != target]
    return _write_stick_wifi(cur)


def list_host_wifi_profiles():
    """List saved Wi-Fi profile names on the host OS (Windows netsh or Linux netplan)."""
    profiles = []
    if IS_WINDOWS:
        try:
            r = subprocess.run(
                ["netsh", "wlan", "show", "profiles"],
                capture_output=True, text=True, errors="replace", timeout=10,
            )
            seen = set()
            for ln in (r.stdout or "").splitlines():
                m = re.match(r"^\s*(?:All User Profile|Current User Profile)\s*:\s*(.+?)\s*$", ln)
                if m:
                    name = m.group(1).strip()
                    if name and name.lower() not in seen:
                        seen.add(name.lower())
                        profiles.append({"ssid": name, "source": "Windows"})
        except Exception:
            pass
        return {"platform": "windows", "profiles": profiles}

    # Linux: read saved SSIDs from netplan
    np = _read_netplan()
    seen = set()
    for _, wcfg in (np.get("network", {}).get("wifis") or {}).items():
        for ssid in (wcfg.get("access-points") or {}).keys():
            if ssid and ssid.lower() not in seen:
                seen.add(ssid.lower())
                profiles.append({"ssid": ssid, "source": "Linux Netplan"})
    return {"platform": "linux", "profiles": profiles}


def get_host_wifi_profile(ssid):
    """Read SSID + passphrase for a single saved host Wi-Fi profile (Windows netsh key=clear or Linux netplan)."""
    ssid = (ssid or "").strip()
    if not ssid:
        raise RuntimeError("SSID is required.")
    if IS_WINDOWS:
        r = subprocess.run(
            ["netsh", "wlan", "show", "profile", f"name={ssid}", "key=clear"],
            capture_output=True, text=True, errors="replace", timeout=10,
        )
        if r.returncode != 0:
            raise RuntimeError(f"Could not read Windows Wi-Fi profile '{ssid}'.")
        out = r.stdout or ""
        auth_raw = ""
        m_auth = re.search(r"^\s*Authentication\s*:\s*(.+?)\s*$", out, re.M)
        if m_auth:
            auth_raw = m_auth.group(1).strip().lower()
        if "enterprise" in auth_raw or "802.1x" in auth_raw:
            raise RuntimeError(f"WPA-Enterprise / 802.1X profile '{ssid}' is not supported on boot sticks.")
        auth = "wpa2"
        if "open" in auth_raw:
            auth = "open"
        elif "wpa3" in auth_raw:
            auth = "wpa3"
        psk = ""
        m_key = re.search(r"^\s*Key Content\s*:\s*(.+?)\s*$", out, re.M)
        if m_key:
            psk = m_key.group(1).strip()
        if not psk and auth != "open":
            if re.search(r"^\s*Security key\s*:\s*Present", out, re.M | re.I):
                raise RuntimeError(f"Cannot read Wi-Fi passphrase for '{ssid}' (run as Administrator or add manually).")
            auth = "open"
        return {"ssid": ssid, "psk": psk, "security": auth}

    np = _read_netplan()
    for _, wcfg in (np.get("network", {}).get("wifis") or {}).items():
        aps = wcfg.get("access-points") or {}
        if ssid in aps:
            cfg = aps[ssid] or {}
            psk = str(cfg.get("password") or "")
            return {"ssid": ssid, "psk": psk, "security": "wpa2" if psk else "open"}
    raise RuntimeError(f"Saved Linux Wi-Fi profile '{ssid}' not found.")


def import_host_wifi_profiles(ssids):
    """Import one or more saved host Wi-Fi profiles (SSID + key) into stick-wifi.json."""
    names = [str(s).strip() for s in (ssids or []) if str(s).strip()]
    if not names:
        raise RuntimeError("Select at least one Wi-Fi profile to import.")
    cur = load_stick_wifi(mask_psk=False)["networks"]
    by_lower = {n["ssid"].lower(): n for n in cur}
    imported = []
    errors = []
    for name in names:
        try:
            prof = get_host_wifi_profile(name)
            by_lower[prof["ssid"].lower()] = prof
            imported.append(prof["ssid"])
        except Exception as e:
            errors.append(f"{name}: {e}")
    res = _write_stick_wifi(list(by_lower.values()))
    res["imported"] = imported
    res["errors"] = errors
    return res


def parse_windows_wifi_xml(xml_text):
    """Parse a Windows netsh WLANProfile XML (exported via `netsh wlan export profile key=clear`)."""
    import xml.etree.ElementTree as ET
    raw = (xml_text or "").lstrip("\ufeff").strip()
    if not raw:
        raise RuntimeError("Empty XML file.")
    try:
        root = ET.fromstring(raw)
    except Exception as e:
        raise RuntimeError(f"Invalid XML ({e})")

    def _tag(el):
        return el.tag.rsplit("}", 1)[-1].lower() if "}" in el.tag else el.tag.lower()

    if _tag(root) != "wlanprofile":
        raise RuntimeError("Not a Windows WLANProfile XML file.")

    ssid = ""
    auth_raw = ""
    psk = ""
    protected = False
    use_onex = False
    for el in root.iter():
        t = _tag(el)
        txt = (el.text or "").strip()
        if t == "ssid":
            for ch in el:
                if _tag(ch) == "name" and (ch.text or "").strip():
                    ssid = ch.text.strip()
        elif t == "name" and not ssid and txt:
            ssid = txt
        elif t == "authentication" and txt:
            auth_raw = txt.lower()
        elif t == "useonex" and txt.lower() == "true":
            use_onex = True
        elif t == "protected" and txt.lower() == "true":
            protected = True
        elif t == "keymaterial" and txt:
            psk = txt

    if not ssid:
        raise RuntimeError("No SSID found in XML.")
    if use_onex or auth_raw in ("wpa2", "wpa", "wpa3ent", "wpa3ent192") or "enterprise" in auth_raw:
        raise RuntimeError(f"'{ssid}' is WPA-Enterprise / 802.1X (not supported on boot sticks).")
    if protected and psk:
        raise RuntimeError(f"'{ssid}' key is DPAPI-encrypted; re-export with: netsh wlan export profile key=clear")

    sec = "open"
    if "wpa3" in auth_raw:
        sec = "wpa3"
    elif "wpa" in auth_raw or psk:
        sec = "wpa2"
    if sec != "open" and not psk:
        raise RuntimeError(f"'{ssid}' has no passphrase in XML; re-export with key=clear.")
    return {"ssid": ssid, "psk": psk, "security": sec}


def import_windows_wifi_xmls(files):
    """Import one or more Windows WLANProfile .xml files into stick-wifi.json."""
    items = files or []
    if not items:
        raise RuntimeError("Select at least one Windows Wi-Fi .xml file.")
    cur = load_stick_wifi(mask_psk=False)["networks"]
    by_lower = {n["ssid"].lower(): n for n in cur}
    imported = []
    errors = []
    for it in items:
        fname = str((it or {}).get("filename") or "profile.xml")
        xml_txt = str((it or {}).get("xml") or "")
        try:
            prof = parse_windows_wifi_xml(xml_txt)
            by_lower[prof["ssid"].lower()] = prof
            imported.append(prof["ssid"])
        except Exception as e:
            errors.append(f"{fname}: {e}")
    res = _write_stick_wifi(list(by_lower.values()))
    res["imported"] = imported
    res["errors"] = errors
    return res


def apply_stick_wifi(json_path):
    """On Live USB boot, connect to the first matching/available SSID from P3/Wifi/stick-wifi.json."""
    if IS_WINDOWS or not json_path or not os.path.isfile(json_path):
        return False
    try:
        data = json.loads(open(json_path, "r", encoding="utf-8").read())
        nets = [n for n in (data.get("networks") or []) if (n.get("ssid") or "").strip()]
    except Exception:
        return False
    if not nets:
        return False
    wif = _wifi_iface()
    if not wif:
        print("stick-wifi: no Wi-Fi interface found; skipping.", flush=True)
        return False

    # Prefer visible SSIDs from a quick scan, then fall back to configured order
    visible = set()
    try:
        for row in scan_wifi():
            if row.get("ssid"):
                visible.add(row["ssid"])
    except Exception:
        pass
    ordered = [n for n in nets if n["ssid"] in visible] + [n for n in nets if n["ssid"] not in visible]
    for n in ordered:
        ssid = n["ssid"].strip()
        psk = str(n.get("psk") or "")
        try:
            print(f"stick-wifi: attempting auto-connect to '{ssid}' on {wif}...", flush=True)
            res = connect_wifi(ssid, psk)
            if res.get("connected"):
                print(f"stick-wifi: connected to '{ssid}' OK.", flush=True)
                return True
        except Exception as e:
            print(f"stick-wifi: '{ssid}' failed: {e}", flush=True)
    return False


def write_stick_wifi_netplan(json_path, target_netplan_path):
    """Write stick-wifi.json networks into a freshly installed Kiosk's netplan YAML (mode 0600)."""
    if not json_path or not os.path.isfile(json_path) or yaml is None:
        return False
    data = json.loads(open(json_path, "r", encoding="utf-8").read())
    nets = [n for n in (data.get("networks") or []) if (n.get("ssid") or "").strip()]
    if not nets:
        return False
    aps = {}
    for n in nets:
        ssid = n["ssid"].strip()
        psk = str(n.get("psk") or "")
        aps[ssid] = {"password": psk} if psk else {}
    doc = {
        "network": {
            "version": 2,
            "renderer": "networkd",
            "ethernets": {
                "all-eth": {"match": {"name": "en*"}, "dhcp4": True, "optional": True},
            },
            "wifis": {
                "all-wifi": {
                    "match": {"name": "wl*"},
                    "dhcp4": True,
                    "optional": True,
                    "access-points": aps,
                }
            },
        }
    }
    os.makedirs(os.path.dirname(target_netplan_path), exist_ok=True)
    with open(target_netplan_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(doc, f, sort_keys=False)
    os.chmod(target_netplan_path, 0o600)
    return True


if __name__ == "__main__":
    import sys as _sys
    if len(_sys.argv) >= 3 and _sys.argv[1] == "--apply-stick-wifi":
        apply_stick_wifi(_sys.argv[2])
    elif len(_sys.argv) >= 4 and _sys.argv[1] == "--write-netplan":
        write_stick_wifi_netplan(_sys.argv[2], _sys.argv[3])
