"""brand.py - Optional external branding & Git update configuration for WipeBench Kiosk.

Keeps source code 100% generic (safe for public GitHub) while allowing any deployed
kiosk to drop organization branding into /etc/wipebench-kiosk/brand.json + logo.png.
"""
import json, os

BRAND_DIR = "/etc/wipebench-kiosk"
BRAND_JSON = os.path.join(BRAND_DIR, "brand.json")
BRAND_LOGO = os.path.join(BRAND_DIR, "logo.png")

DEFAULTS = {
    "org_name": "",
    "app_title": "WIPEBENCH KIOSK",
    "policy_name": "Media Sanitization Policy",
    "git_repo_url": "https://github.com/Biggoan1/wipebench.git",
    "git_branch": "main",
}


def load_brand():
    cfg = dict(DEFAULTS)
    if os.path.isfile(BRAND_JSON):
        try:
            data = json.loads(open(BRAND_JSON, "r", encoding="utf-8").read())
            if isinstance(data, dict):
                for k in DEFAULTS:
                    if k in data and isinstance(data[k], str):
                        cfg[k] = data[k].strip()
        except Exception:
            pass
    cfg["has_logo"] = os.path.isfile(BRAND_LOGO)
    cfg["page_title"] = f"{cfg['org_name']} — {cfg['app_title']}" if cfg["org_name"] else cfg["app_title"]
    return cfg
