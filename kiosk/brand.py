"""brand.py - Cross-platform optional multi-profile organization branding & Git update config.

Keeps source code 100% generic (safe for public GitHub — zero preloaded organization names or logos)
while allowing any kiosk (Linux or Windows) to store:
  - Active Kiosk branding:  <BRAND_DIR>/brand.json + logo.png + logo.mime
  - Saved branding profiles: <BRAND_DIR>/profiles/<slug>/brand.json + logo.png + logo.mime

Default BRAND_DIR:
  - Linux:   /etc/wipebench-kiosk
  - Windows: %ProgramData%\\WipeBench\\branding
  - Override via WIPEBENCH_BRAND_DIR env var.

Sticks built with a selected branding profile receive a copy on P3/Branding/
so both Linux and Windows builders can brand sticks without mounting ext4.
"""
import base64, json, os, re, shutil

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
PROFILES_DIR = os.path.join(BRAND_DIR, "profiles")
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


def slugify_profile(name):
    s = re.sub(r"[^a-z0-9\-_]+", "-", (name or "").strip().lower()).strip("-_")
    if not s or s in ("none", "generic", "active", "default"):
        return ""
    return s[:48]


def _load_dir(bdir):
    cfg = dict(DEFAULTS)
    bjson = os.path.join(bdir, "brand.json")
    blogo = os.path.join(bdir, "logo.png")
    bmime = os.path.join(bdir, "logo.mime")
    if os.path.isfile(bjson):
        try:
            data = json.loads(open(bjson, "r", encoding="utf-8").read())
            if isinstance(data, dict):
                for k in DEFAULTS:
                    if k in data and isinstance(data[k], str):
                        cfg[k] = data[k].strip()
                if isinstance(data.get("profile_name"), str) and data["profile_name"].strip():
                    cfg["profile_name"] = data["profile_name"].strip()
        except Exception:
            pass
    cfg["accent_color"] = _clean_hex(cfg.get("accent_color", ""))
    cfg["has_logo"] = os.path.isfile(blogo)
    cfg["logo_mime"] = "image/png"
    if os.path.isfile(bmime):
        try:
            m = open(bmime, "r", encoding="utf-8").read().strip()
            if m in ("image/png", "image/svg+xml", "image/jpeg", "image/webp"):
                cfg["logo_mime"] = m
        except OSError:
            pass
    cfg["is_branded"] = bool(cfg["org_name"] or cfg["has_logo"] or cfg["accent_color"])
    cfg["page_title"] = f"{cfg['org_name']} — {cfg['app_title']}" if cfg["org_name"] else cfg["app_title"]
    return cfg


def load_brand():
    return _load_dir(BRAND_DIR)


def get_profile_dir(profile_id=""):
    """Resolve a profile_id ('', 'none', 'active', or '<slug>') to its branding directory or None."""
    pid = (profile_id or "").strip().lower()
    if not pid or pid in ("none", "generic"):
        return None
    if pid == "active":
        return BRAND_DIR if load_brand().get("is_branded") else None
    slug = slugify_profile(pid)
    if not slug:
        return None
    pdir = os.path.join(PROFILES_DIR, slug)
    return pdir if os.path.isdir(pdir) else None


def get_logo_bytes(profile_id=""):
    """Return (bytes, mime) for active Kiosk logo or a saved branding profile."""
    pid = (profile_id or "").strip().lower()
    bdir = BRAND_DIR if (not pid or pid == "active") else get_profile_dir(pid)
    if not bdir:
        return None, None
    blogo = os.path.join(bdir, "logo.png")
    if not os.path.isfile(blogo):
        return None, None
    cfg = _load_dir(bdir)
    return open(blogo, "rb").read(), cfg.get("logo_mime", "image/png")


def list_profiles():
    """Return all saved branding profiles (plus active Kiosk branding if branded). Empty on generic kiosks."""
    out = []
    active = load_brand()
    if active.get("is_branded"):
        out.append({
            "id": "active",
            "name": f"{active.get('org_name') or active.get('app_title')} (Kiosk Active)",
            "org_name": active["org_name"],
            "app_title": active["app_title"],
            "policy_name": active["policy_name"],
            "accent_color": active["accent_color"],
            "has_logo": active["has_logo"],
            "is_active": True,
        })
    if os.path.isdir(PROFILES_DIR):
        for slug in sorted(os.listdir(PROFILES_DIR), key=str.lower):
            pdir = os.path.join(PROFILES_DIR, slug)
            if not os.path.isdir(pdir):
                continue
            cfg = _load_dir(pdir)
            if not cfg.get("is_branded"):
                continue
            label = cfg.get("profile_name") or cfg.get("org_name") or slug.replace("-", " ").title()
            out.append({
                "id": slug,
                "name": label,
                "org_name": cfg["org_name"],
                "app_title": cfg["app_title"],
                "policy_name": cfg["policy_name"],
                "accent_color": cfg["accent_color"],
                "has_logo": cfg["has_logo"],
                "is_active": False,
            })
    return out


def _write_brand_to_dir(bdir, org_name="", app_title="WIPEBENCH KIOSK", policy_name="Media Sanitization Policy",
                        accent_color="", git_repo_url=None, git_branch=None, profile_name=""):
    cur = _load_dir(bdir)
    os.makedirs(bdir, exist_ok=True)
    out = {
        "org_name": (org_name or "").strip()[:80],
        "app_title": ((app_title or "").strip() or DEFAULTS["app_title"])[:60],
        "policy_name": ((policy_name or "").strip() or DEFAULTS["policy_name"])[:100],
        "accent_color": _clean_hex(accent_color),
        "git_repo_url": (git_repo_url.strip() if isinstance(git_repo_url, str) and git_repo_url.strip() else cur["git_repo_url"]),
        "git_branch": (git_branch.strip() if isinstance(git_branch, str) and git_branch.strip() else cur["git_branch"]),
    }
    if profile_name:
        out["profile_name"] = profile_name.strip()[:60]
    bjson = os.path.join(bdir, "brand.json")
    tmp = bjson + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
        f.write("\n")
    os.replace(tmp, bjson)
    return _load_dir(bdir)


def save_brand(org_name="", app_title="WIPEBENCH KIOSK", policy_name="Media Sanitization Policy",
               accent_color="", git_repo_url=None, git_branch=None, profile_id="", profile_name="", set_active=False):
    """Save branding to active Kiosk config or a named profile (optionally also applying to active Kiosk)."""
    pid = (profile_id or "").strip().lower()
    if pid and pid != "active":
        slug = slugify_profile(pid or profile_name or org_name)
        if not slug:
            raise ValueError("Profile name is required (cannot be 'none', 'generic', or 'active').")
        pdir = os.path.join(PROFILES_DIR, slug)
        res = _write_brand_to_dir(
            pdir, org_name=org_name, app_title=app_title, policy_name=policy_name,
            accent_color=accent_color, git_repo_url=git_repo_url, git_branch=git_branch,
            profile_name=(profile_name or org_name or slug),
        )
        res["profile_id"] = slug
        if set_active:
            activate_profile(slug)
        return res

    res = _write_brand_to_dir(
        BRAND_DIR, org_name=org_name, app_title=app_title, policy_name=policy_name,
        accent_color=accent_color, git_repo_url=git_repo_url, git_branch=git_branch,
    )
    res["profile_id"] = "active"
    return res


def save_logo(data_url_or_b64, mime="image/png", profile_id="", profile_name=""):
    """Save an uploaded PNG/SVG/JPEG/WebP logo (max 512 KB) to active Kiosk or a named profile."""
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

    pid = (profile_id or "").strip().lower()
    if pid and pid != "active":
        slug = slugify_profile(profile_name or pid)
        if not slug:
            raise ValueError("Save the profile name first before uploading its logo.")
        bdir = os.path.join(PROFILES_DIR, slug)
    else:
        bdir = BRAND_DIR
    os.makedirs(bdir, exist_ok=True)
    blogo = os.path.join(bdir, "logo.png")
    bmime = os.path.join(bdir, "logo.mime")
    tmp = blogo + ".tmp"
    with open(tmp, "wb") as f:
        f.write(blob)
    os.replace(tmp, blogo)
    with open(bmime, "w", encoding="utf-8") as f:
        f.write(mime + "\n")
    return _load_dir(bdir)


def activate_profile(profile_id):
    """Apply a saved branding profile (or reset to generic if blank/'none') as this Kiosk's active branding."""
    pid = (profile_id or "").strip().lower()
    if not pid or pid in ("none", "generic"):
        return reset_brand()
    if pid == "active":
        return load_brand()
    pdir = get_profile_dir(pid)
    if not pdir:
        raise RuntimeError(f"Branding profile '{profile_id}' not found.")
    os.makedirs(BRAND_DIR, exist_ok=True)
    for fn in ("brand.json", "logo.png", "logo.mime"):
        sp = os.path.join(pdir, fn)
        dp = os.path.join(BRAND_DIR, fn)
        if os.path.isfile(sp):
            shutil.copy2(sp, dp)
        elif os.path.isfile(dp):
            os.remove(dp)
    return load_brand()


def delete_profile(profile_id):
    pid = (profile_id or "").strip().lower()
    if not pid or pid in ("active", "none", "generic"):
        raise ValueError("Select a saved profile to delete (use Reset to Generic for active Kiosk branding).")
    pdir = get_profile_dir(pid)
    if not pdir:
        raise RuntimeError(f"Branding profile '{profile_id}' not found.")
    shutil.rmtree(pdir)
    return {"ok": True, "deleted": pid}


def reset_brand():
    """Remove active Kiosk organization branding and logo, restoring generic WipeBench defaults."""
    for p in (BRAND_JSON, BRAND_LOGO, BRAND_LOGO_META):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
    return load_brand()
