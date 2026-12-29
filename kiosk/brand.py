"""brand.py - Cross-platform optional organization branding & Git update config for WipeBench Kiosk.

Keeps source code 100% generic (safe for public GitHub) while allowing any kiosk
(Linux or Windows) to configure organization branding in:
  - Linux:   /etc/wipebench-kiosk/brand.json + logo.png
  - Windows: %ProgramData%\\WipeBench\\branding\\brand.json + logo.png
  - Override via WIPEBENCH_BRAND_DIR env var.

Sticks built with "Apply Organization Branding" receive a copy on P3/Branding/
so even Windows builders can brand sticks without mounting ext4.
"""
import base64, json, os, re

IS_WINDOWS = (os.name == "nt")

def _default_brand_dir():
    env = os.environ.get("WIPEBENCH_BRAND_DIR", "").strip()
    if env:
        return env
    if IS_WINDOWS:
        pd = os.environ.get("ProgramData") or os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(pd, "WipeBench", "branding")
    return "/etc/wipebench-kiosk"


BRAND_DIR = _default_brand_dir()
BRAND_JSON = os.path.join(BRAND_DIR, "brand.json")
BRAND_LOGO = os.path.join(BRAND_DIR, "logo.png")
BRAND_LOGO_META = os.path.join(BRAND_DIR, "logo.mime")

DEFAULTS = {
    "org_name": "",
    "app_title": "WIPEBENCH KIOSK",
    "policy_name": "Media Sanitization Policy",
    "accent_color": "",
    "git_repo_url": "https://github.com/Biggoan1/wipebench.git",
    "git_branch": "main",
}

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _clean_hex(val):
    s = (val or "").strip()
    return s if _HEX_RE.match(s) else ""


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
    cfg["accent_color"] = _clean_hex(cfg.get("accent_color", ""))
    cfg["has_logo"] = os.path.isfile(BRAND_LOGO)
    cfg["logo_mime"] = "image/png"
    if os.path.isfile(BRAND_LOGO_META):
        try:
            m = open(BRAND_LOGO_META, "r", encoding="utf-8").read().strip()
            if m in ("image/png", "image/svg+xml", "image/jpeg", "image/webp"):
                cfg["logo_mime"] = m
        except OSError:
            pass
    cfg["is_branded"] = bool(cfg["org_name"] or cfg["has_logo"] or cfg["accent_color"])
    cfg["page_title"] = f"{cfg['org_name']} — {cfg['app_title']}" if cfg["org_name"] else cfg["app_title"]
    return cfg


def save_brand(org_name="", app_title="WIPEBENCH KIOSK", policy_name="Media Sanitization Policy",
               accent_color="", git_repo_url=None, git_branch=None):
    cur = load_brand()
    os.makedirs(BRAND_DIR, exist_ok=True)
    out = {
        "org_name": (org_name or "").strip()[:80],
        "app_title": ((app_title or "").strip() or DEFAULTS["app_title"])[:60],
        "policy_name": ((policy_name or "").strip() or DEFAULTS["policy_name"])[:100],
        "accent_color": _clean_hex(accent_color),
        "git_repo_url": (git_repo_url.strip() if isinstance(git_repo_url, str) and git_repo_url.strip() else cur["git_repo_url"]),
        "git_branch": (git_branch.strip() if isinstance(git_branch, str) and git_branch.strip() else cur["git_branch"]),
    }
    tmp = BRAND_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
        f.write("\n")
    os.replace(tmp, BRAND_JSON)
    return load_brand()


def save_logo(data_url_or_b64, mime="image/png"):
    """Save an uploaded PNG/SVG/JPEG/WebP logo (max 512 KB) to BRAND_LOGO."""
    raw_in = (data_url_or_b64 or "").strip()
    if raw_in.startswith("data:"):
        m = re.match(r"^data:([a-zA-Z0-9/+.\-]+);base64,(.+)$", raw_in, re.S)
        if not m:
            raise ValueError("Invalid data URL for logo upload.")
        mime = m.group(1).lower()
        raw_in = m.group(2)
    allowed = {"image/png", "image/svg+xml", "image/jpeg", "image/webp"}
    if mime not in allowed:
        raise ValueError(f"Unsupported logo type: {mime} (use PNG, SVG, JPEG, or WebP).")
    blob = base64.b64decode(raw_in, validate=False)
    if not blob or len(blob) > 512 * 1024:
        raise ValueError("Logo must be between 1 byte and 512 KB.")
    os.makedirs(BRAND_DIR, exist_ok=True)
    tmp = BRAND_LOGO + ".tmp"
    with open(tmp, "wb") as f:
        f.write(blob)
    os.replace(tmp, BRAND_LOGO)
    with open(BRAND_LOGO_META, "w", encoding="utf-8") as f:
        f.write(mime + "\n")
    return load_brand()


def reset_brand():
    """Remove custom organization branding and logo, restoring generic WipeBench defaults."""
    for p in (BRAND_JSON, BRAND_LOGO, BRAND_LOGO_META):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
    return load_brand()
