#!/usr/bin/env python3
"""
Validates all manifests under apps/*.json (excluding _template.json) with strict
5-dimension duplicate prevention and builds registry.json for MistHub & qulangya.com.

Supports 3 install modes:
  1. ed25519-manifest  - App publishes signed latest.json (zero-touch client verification).
  2. github-releases   - Zero-maintenance for community devs; CI periodically resolves latest
                         GitHub Release asset, computes real SHA-256 & sizeBytes into registry.json.
  3. verified-archive  - Direct HTTPS .zip/.dmg URL pinned by SHA-256.
"""
from __future__ import annotations

import argparse
import base64
import datetime
import glob
import hashlib
import io
import json
import os
import plistlib
import re
import struct
import sys
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APPS_DIR = os.path.join(ROOT, "apps")
ICONS_DIR = os.path.join(ROOT, "icons")
OUT_PATH = os.path.join(ROOT, "registry.json")

ALLOWED_CATEGORIES = {"system", "media", "developer"}
ALLOWED_TIERS = {"official", "community"}
ALLOWED_ARCHES = {"arm64", "x86_64", "universal", "multi"}
MULTI_TARGET_ARCHES = ("arm64", "x86_64")
ALLOWED_MODES = {"ed25519-manifest", "github-releases", "verified-archive"}
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
GH_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GH_USER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def normalize_repo_identity(url: str) -> str:
    clean = url.strip().lower().rstrip("/")
    if clean.endswith(".git"):
        clean = clean[:-4]
    clean = re.sub(r"^https?://(www\.)?", "", clean)
    return clean


def normalize_name(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", name.strip().lower())


def require_https(val: str, field: str, path: str, allow_empty: bool = False) -> None:
    if not isinstance(val, str):
        fail(f"{path}: {field} must be a string")
    if allow_empty and val == "":
        return
    if not val.startswith("https://"):
        fail(f"{path}: {field} must start with https:// (got {val!r})")


def validate_app(data: dict, file_path: str) -> dict:
    req_str_fields = [
        "id",
        "name",
        "author",
        "category",
        "trustTier",
        "license",
        "rustStack",
        "bundleId",
        "appBundleName",
        "minMacOS",
        "arch",
        "taglineZh",
        "taglineEn",
        "summaryZh",
        "summaryEn",
        "residencyZh",
        "residencyEn",
        "accentHex",
        "homepageUrl",
        "repoUrl",
        "releasesUrl",
        "fallbackVersion",
    ]
    for f in req_str_fields:
        if not isinstance(data.get(f), str) or not data[f].strip():
            fail(f"{file_path}: missing or empty required field '{f}'")

    app_id = data["id"].strip()
    if not ID_RE.match(app_id):
        fail(f"{file_path}: invalid id '{app_id}' (use lowercase letters, digits, hyphen)")
    expected_stem = os.path.splitext(os.path.basename(file_path))[0]
    if expected_stem != app_id:
        fail(f"{file_path}: filename '{expected_stem}.json' must match id '{app_id}'")

    if data["category"] not in ALLOWED_CATEGORIES:
        fail(f"{file_path}: category must be one of {sorted(ALLOWED_CATEGORIES)}")
    if data["trustTier"] not in ALLOWED_TIERS:
        fail(f"{file_path}: trustTier must be one of {sorted(ALLOWED_TIERS)}")
    if data["arch"] not in ALLOWED_ARCHES:
        fail(f"{file_path}: arch must be one of {sorted(ALLOWED_ARCHES)}")
    if not BUNDLE_ID_RE.match(data["bundleId"]):
        fail(f"{file_path}: invalid bundleId '{data['bundleId']}'")
    if not data["appBundleName"].endswith(".app"):
        fail(f"{file_path}: appBundleName must end with .app")
    if not HEX_COLOR_RE.match(data["accentHex"]):
        fail(f"{file_path}: accentHex must be #RRGGBB")

    require_https(data["homepageUrl"], "homepageUrl", file_path)
    require_https(data["repoUrl"], "repoUrl", file_path)
    require_https(data["releasesUrl"], "releasesUrl", file_path)
    require_https(data.get("issuesUrl", ""), "issuesUrl", file_path, allow_empty=True)
    require_https(data.get("iconUrl", ""), "iconUrl", file_path, allow_empty=True)

    # Optional explicit screenshots (up to 5 HTTPS image URLs); otherwise auto-extracted from repo README
    raw_shots = data.get("screenshots")
    if raw_shots is not None:
        if not isinstance(raw_shots, list) or len(raw_shots) > 5:
            fail(f"{file_path}: screenshots must be an array of at most 5 HTTPS URLs")
        cleaned_shots: list[str] = []
        for s in raw_shots:
            require_https(s, "screenshots[]", file_path)
            cleaned_shots.append(s.strip())
        data["screenshots"] = cleaned_shots

    install = data.get("install")
    if not isinstance(install, dict):
        fail(f"{file_path}: missing 'install' object")
    mode = install.get("mode")
    if mode not in ALLOWED_MODES:
        fail(f"{file_path}: install.mode must be one of {sorted(ALLOWED_MODES)}")

    if mode == "ed25519-manifest":
        require_https(install.get("manifestUrl", ""), "install.manifestUrl", file_path)
        if not isinstance(install.get("signingPrefix"), str) or not install["signingPrefix"].strip():
            fail(f"{file_path}: install.signingPrefix is required")
        pk = install.get("ed25519PublicKey", "")
        if not isinstance(pk, str) or not HEX64_RE.match(pk.lower()):
            fail(f"{file_path}: install.ed25519PublicKey must be 64 lowercase hex chars")
        prefixes = install.get("allowedDownloadPrefixes")
        if not isinstance(prefixes, list) or not prefixes:
            fail(f"{file_path}: install.allowedDownloadPrefixes must be a non-empty list")
        for p in prefixes:
            require_https(p, "install.allowedDownloadPrefixes[]", file_path)
    elif mode == "github-releases":
        gh_repo = install.get("githubRepo", "")
        if not isinstance(gh_repo, str) or not GH_REPO_RE.match(gh_repo.strip()):
            fail(f"{file_path}: install.githubRepo must be 'owner/repo'")
        pattern = install.get("assetRegex", "")
        if not isinstance(pattern, str) or not pattern.strip():
            fail(f"{file_path}: install.assetRegex is required for github-releases mode")
        try:
            re.compile(pattern)
        except re.error as exc:
            fail(f"{file_path}: invalid install.assetRegex: {exc}")
        by_arch = install.get("assetRegexByArch")
        if by_arch is not None:
            if not isinstance(by_arch, dict) or not by_arch:
                fail(f"{file_path}: install.assetRegexByArch must be a non-empty object")
            for k, v in by_arch.items():
                if k not in MULTI_TARGET_ARCHES:
                    fail(f"{file_path}: install.assetRegexByArch key '{k}' must be in {MULTI_TARGET_ARCHES}")
                if not isinstance(v, str) or not v.strip():
                    fail(f"{file_path}: install.assetRegexByArch['{k}'] must be a non-empty regex string")
                try:
                    re.compile(v)
                except re.error as exc:
                    fail(f"{file_path}: invalid install.assetRegexByArch['{k}']: {exc}")
    else:
        dl = install.get("downloadUrl", "")
        require_https(dl, "install.downloadUrl", file_path)
        clean_dl = dl.split("?", 1)[0].split("#", 1)[0].lower()
        if not (clean_dl.endswith(".zip") or clean_dl.endswith(".dmg")):
            fail(f"{file_path}: install.downloadUrl must end with .zip or .dmg")
        sha = install.get("sha256", "")
        if not isinstance(sha, str) or not HEX64_RE.match(sha.lower()):
            fail(f"{file_path}: install.sha256 must be 64 lowercase hex chars")
        if not isinstance(install.get("version"), str) or not install["version"].strip():
            fail(f"{file_path}: install.version is required for verified-archive mode")
        size_bytes = install.get("sizeBytes")
        if size_bytes is not None and (not isinstance(size_bytes, int) or size_bytes <= 0):
            fail(f"{file_path}: install.sizeBytes must be a positive integer")

    allowed_lib_roots = {
        "Application Support",
        "Preferences",
        "Caches",
        "Saved Application State",
        "Containers",
        "Group Containers",
        "LaunchAgents",
        "Logs",
    }
    residuals = data.get("residualPaths", [])
    if not isinstance(residuals, list):
        fail(f"{file_path}: residualPaths must be an array")
    for rp in residuals:
        if not isinstance(rp, str):
            fail(f"{file_path}: residualPath must be a string")
        clean_rp = rp.strip()
        parts = clean_rp.split("/")
        if (
            clean_rp.startswith("/")
            or clean_rp.endswith("/")
            or "\\" in clean_rp
            or len(parts) < 3
            or parts[0] != "Library"
            or parts[1] not in allowed_lib_roots
            or any(seg in ("", ".", "..") for seg in parts)
        ):
            fail(
                f"{file_path}: invalid residualPath '{rp}' "
                f"(must be 'Library/<allowed_subdir>/<item>' without '..')"
            )

    if "featuredRank" in data and data["featuredRank"] is not None:
        fr = data["featuredRank"]
        if isinstance(fr, bool) or not isinstance(fr, int) or not (1 <= fr <= 999):
            fail(f"{file_path}: featuredRank must be an integer between 1 and 999")

    raw_maintainers = data.get("maintainers")
    if not isinstance(raw_maintainers, list) or not raw_maintainers:
        fail(f"{file_path}: maintainers must be a non-empty array of GitHub usernames")
    cleaned_maintainers: list[str] = []
    seen_m: set[str] = set()
    for m in raw_maintainers:
        if not isinstance(m, str):
            fail(f"{file_path}: maintainer entry must be a string")
        handle = m.strip().lstrip("@")
        if not GH_USER_RE.match(handle):
            fail(f"{file_path}: invalid GitHub maintainer handle '{m}'")
        low = handle.lower()
        if low not in seen_m:
            seen_m.add(low)
            cleaned_maintainers.append(handle)
    data["maintainers"] = cleaned_maintainers

    # Optional audited helper scripts (MUST live inside app-scripts/<id>/*.sh, manually reviewed, SHA-256 pinned)
    data.pop("capabilities", None)
    raw_scripts = data.get("auditedScripts", [])
    if raw_scripts is None:
        raw_scripts = []
    if not isinstance(raw_scripts, list):
        fail(f"{file_path}: auditedScripts must be an array")
    resolved_scripts: list[dict] = []
    seen_script_ids: set[str] = set()
    for s in raw_scripts:
        if not isinstance(s, dict):
            fail(f"{file_path}: each auditedScripts entry must be an object")
        sid = str(s.get("id", "")).strip()
        if not ID_RE.match(sid):
            fail(f"{file_path}: invalid auditedScripts[].id '{sid}'")
        if sid in seen_script_ids:
            fail(f"{file_path}: duplicate auditedScripts[].id '{sid}'")
        seen_script_ids.add(sid)

        title_zh = str(s.get("titleZh", "")).strip()
        title_en = str(s.get("titleEn", "")).strip()
        desc_zh = str(s.get("descriptionZh", "")).strip()
        desc_en = str(s.get("descriptionEn", "")).strip()
        if not (title_zh and title_en and desc_zh and desc_en):
            fail(f"{file_path}: auditedScripts '{sid}' requires titleZh, titleEn, descriptionZh, descriptionEn")

        rel_path = str(s.get("scriptPath", "")).strip()
        expected_prefix = f"app-scripts/{app_id}/"
        if (
            not rel_path.startswith(expected_prefix)
            or not rel_path.endswith(".sh")
            or ".." in rel_path
            or rel_path.count("/") != 2
        ):
            fail(
                f"{file_path}: auditedScripts '{sid}' scriptPath must match "
                f"'{expected_prefix}<name>.sh' (got {rel_path!r})"
            )
        full_script_path = os.path.join(ROOT, rel_path)
        if not os.path.isfile(full_script_path):
            fail(f"{file_path}: auditedScripts file not found at '{rel_path}'")
        with open(full_script_path, "rb") as sf:
            raw_bytes = sf.read()
        if len(raw_bytes) == 0 or len(raw_bytes) > 32 * 1024:
            fail(f"{file_path}: auditedScripts '{rel_path}' must be 1..32768 bytes")
        try:
            raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            fail(f"{file_path}: auditedScripts '{rel_path}' must be valid UTF-8 text")

        post_install_prompt = s.get("postInstallPrompt", False)
        if not isinstance(post_install_prompt, bool):
            fail(f"{file_path}: auditedScripts '{sid}' postInstallPrompt must be a boolean")

        digest = hashlib.sha256(raw_bytes).hexdigest()
        entry = {
            "id": sid,
            "titleZh": title_zh,
            "titleEn": title_en,
            "descriptionZh": desc_zh,
            "descriptionEn": desc_en,
            "scriptPath": rel_path,
            "rawUrl": f"https://raw.githubusercontent.com/MistRipple/misthub-registry/main/{rel_path}",
            "sha256": digest,
            "sizeBytes": len(raw_bytes),
        }
        if post_install_prompt:
            entry["postInstallPrompt"] = True
        resolved_scripts.append(entry)
    data["auditedScripts"] = resolved_scripts

    return data


def github_api_get_json(url: str) -> dict:
    headers = {
        "User-Agent": "misthub-registry-sync/1.0",
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_and_sha256(
    url: str,
    expected_bundle_id: str | None = None,
    max_bytes: int = 512 * 1024 * 1024,
) -> tuple[str, int]:
    req = urllib.request.Request(url, headers={"User-Agent": "misthub-registry-sync/1.0"})
    h = hashlib.sha256()
    buf = io.BytesIO() if (expected_bundle_id and url.lower().split("?")[0].endswith(".zip")) else None
    total = 0
    with urllib.request.urlopen(req, timeout=90) as resp:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"Asset exceeds {max_bytes} bytes safety cap: {url}")
            h.update(chunk)
            if buf is not None:
                buf.write(chunk)

    if buf is not None and expected_bundle_id:
        verify_zip_bundle_id(buf, expected_bundle_id, url)
    return h.hexdigest(), total


def verify_zip_bundle_id(buf: io.BytesIO, expected_bundle_id: str, url: str) -> None:
    """Verifies CFBundleIdentifier inside a .zip release archive's *.app/Contents/Info.plist."""
    buf.seek(0)
    try:
        with zipfile.ZipFile(buf) as zf:
            plist_members = [
                n for n in zf.namelist()
                if n.endswith(".app/Contents/Info.plist") and "__MACOSX" not in n
            ]
            if not plist_members:
                raise RuntimeError(f"No .app/Contents/Info.plist found inside {url}")
            # Pick the shallowest .app Info.plist (not a nested PlugIns/*.appex)
            plist_members.sort(key=lambda n: n.count("/"))
            with zf.open(plist_members[0]) as pf:
                plist = plistlib.load(pf)
            actual = str(plist.get("CFBundleIdentifier", "")).strip()
            if not actual:
                raise RuntimeError(f"Missing CFBundleIdentifier in {plist_members[0]}")
            if actual.lower() != expected_bundle_id.strip().lower():
                raise RuntimeError(
                    f"Bundle ID mismatch in {url}: manifest says '{expected_bundle_id}', "
                    f"but Info.plist contains '{actual}'"
                )
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"Invalid .zip archive at {url}: {exc}") from exc


def extract_github_owner_repo(url: str) -> str | None:
    m = re.match(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:/.*)?$", url.strip())
    return m.group(1) if m else None


BADGE_HOST_PATTERNS = (
    "shields.io",
    "badgen.net",
    "codecov.io",
    "coveralls.io",
    "travis-ci.",
    "circleci.com",
    "david-dm.org",
    "star-history.com",
    "api.star-history.com",
    "visitor-badge",
    "komarev.com",
    "github-readme-stats",
    "avatars.githubusercontent.com",
)


def is_likely_screenshot_url(url: str) -> bool:
    low = url.lower().strip()
    if not low.startswith("https://"):
        return False
    for pat in BADGE_HOST_PATTERNS:
        if pat in low:
            return False
    if "/actions/workflows/" in low or "/badge" in low or "badge.svg" in low:
        return False
    clean_path = low.split("?")[0].split("#")[0]
    if any(
        k in clean_path
        for k in (
            "sponsor",
            "wechat",
            "alipay",
            "qq-group",
            "qq_group",
            "qrcode",
            "qr-code",
            "donate",
            "patreon",
            "ko-fi",
            "buymeacoffee",
        )
    ):
        return False
    if clean_path.endswith(".svg") or clean_path.endswith(".ico"):
        return False
    # Accept standard image extensions OR GitHub user-attachments / camo assets
    if clean_path.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
        return True
    if "github.com/user-attachments/assets/" in low or "user-images.githubusercontent.com/" in low:
        return True
    return False


def normalize_readme_img_url(raw_url: str, owner_repo: str, default_branch: str) -> str | None:
    u = raw_url.strip().strip("<>").split()[0]
    if not u or u.startswith("data:") or u.startswith("#"):
        return None
    if u.startswith("http://"):
        return None
    if u.startswith("https://"):
        # Convert GitHub blob links to raw image links
        blob_m = re.match(r"^https://github\.com/([^/]+/[^/]+)/blob/([^/]+)/(.+)$", u)
        if blob_m:
            return f"https://raw.githubusercontent.com/{blob_m.group(1)}/{blob_m.group(2)}/{blob_m.group(3)}"
        return u
    # Relative path inside repo README -> raw.githubusercontent.com
    rel = u.lstrip("./").lstrip("/")
    if not rel or ".." in rel:
        return None
    encoded = urllib.parse.quote(rel, safe="/:@-._~")
    return f"https://raw.githubusercontent.com/{owner_repo}/{default_branch}/{encoded}"


def extract_readme_screenshots(owner_repo: str, default_branch: str) -> list[str]:
    """Extracts up to 5 real screenshot HTTPS URLs from a GitHub repo's README.md."""
    try:
        readme = github_api_get_json(f"https://api.github.com/repos/{owner_repo}/readme")
        content_b64 = readme.get("content", "")
        if not content_b64:
            return []
        text = base64.b64decode(content_b64).decode("utf-8", errors="ignore")
    except Exception:
        return []

    candidates: list[str] = []
    # Match Markdown images ![alt](url) and HTML <img ... src="url">
    for m in re.finditer(r"!\[[^\]]*\]\(([^)]+)\)|<img\b[^>]*\bsrc=[\"']([^\"']+)[\"']", text, re.IGNORECASE):
        raw = m.group(1) or m.group(2) or ""
        norm = normalize_readme_img_url(raw, owner_repo, default_branch)
        if norm and is_likely_screenshot_url(norm) and norm not in candidates:
            candidates.append(norm)
            if len(candidates) >= 5:
                break
    return candidates


def extract_png_from_icns(raw: bytes) -> bytes | None:
    """Extracts the sharpest embedded PNG (preferring 512x512 ic09) from a macOS .icns blob."""
    if len(raw) < 8 or raw[:4] != b"icns":
        return None
    pos = 8
    png_chunks: dict[str, bytes] = {}
    while pos + 8 <= len(raw):
        tag = raw[pos : pos + 4].decode("ascii", errors="ignore")
        size = struct.unpack(">I", raw[pos + 4 : pos + 8])[0]
        if size < 8 or pos + size > len(raw):
            break
        data = raw[pos + 8 : pos + size]
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            png_chunks[tag] = data
        pos += size
    for preferred in ("ic09", "ic14", "ic08", "ic13", "ic10", "ic07"):
        if preferred in png_chunks:
            return png_chunks[preferred]
    return next(iter(png_chunks.values()), None)


def extract_icon_from_zip_buffer(buf: io.BytesIO, app_id: str) -> str | None:
    """Extracts the real .app icon from a .zip release archive into icons/<app_id>.png."""
    buf.seek(0)
    try:
        with zipfile.ZipFile(buf) as zf:
            names = zf.namelist()
            plist_members = [
                n for n in names
                if n.endswith(".app/Contents/Info.plist") and "__MACOSX" not in n
            ]
            if not plist_members:
                return None
            plist_members.sort(key=lambda n: n.count("/"))
            plist_path = plist_members[0]
            app_prefix = plist_path[: -len("Contents/Info.plist")]
            icon_name = "AppIcon.icns"
            with zf.open(plist_path) as pf:
                plist = plistlib.load(pf)
                raw_icon = str(plist.get("CFBundleIconFile", "") or "").strip()
                if raw_icon:
                    icon_name = raw_icon if raw_icon.lower().endswith(".icns") else f"{raw_icon}.icns"

            candidates = [
                f"{app_prefix}Contents/Resources/{icon_name}",
                f"{app_prefix}Contents/Resources/AppIcon.icns",
            ]
            icns_member = next((c for c in candidates if c in names), None)
            if not icns_member:
                icns_member = next(
                    (
                        n for n in names
                        if n.startswith(f"{app_prefix}Contents/Resources/")
                        and n.lower().endswith(".icns")
                        and "__MACOSX" not in n
                    ),
                    None,
                )
            if not icns_member:
                return None
            with zf.open(icns_member) as icf:
                icns_bytes = icf.read()
    except Exception:
        return None

    png_bytes = extract_png_from_icns(icns_bytes)
    if not png_bytes or len(png_bytes) > 2 * 1024 * 1024:
        return None
    os.makedirs(ICONS_DIR, exist_ok=True)
    out_icon = os.path.join(ICONS_DIR, f"{app_id}.png")
    tmp_icon = out_icon + ".tmp"
    with open(tmp_icon, "wb") as f:
        f.write(png_bytes)
    os.replace(tmp_icon, out_icon)
    print(f"  -> Extracted native .app icon for {app_id} -> icons/{app_id}.png ({len(png_bytes)} bytes)")
    return f"https://raw.githubusercontent.com/MistRipple/misthub-registry/main/icons/{app_id}.png"


REPO_ICON_CANDIDATES = (
    "icon.png",
    "assets/icon.png",
    "assets/appicon.png",
    "assets/app-icon.png",
    "assets/app_icon.png",
    "resources/icon.png",
    "docs/icon.png",
    "images/icon.png",
    ".github/icon.png",
    "assets/icon_source.png",
    "assets/icon_source.jpg",
)


def discover_repo_icon_url(owner_repo: str, default_branch: str) -> str | None:
    """Probes standard icon paths inside a public GitHub repository."""
    try:
        tree = github_api_get_json(
            f"https://api.github.com/repos/{owner_repo}/git/trees/{urllib.parse.quote(default_branch, safe='')}?recursive=1"
        )
    except Exception:
        return None
    blobs: dict[str, str] = {}
    for entry in tree.get("tree", []):
        if entry.get("type") == "blob":
            p = str(entry.get("path", "")).strip()
            if p:
                blobs[p.lower()] = p
    for cand in REPO_ICON_CANDIDATES:
        if cand in blobs:
            encoded = urllib.parse.quote(blobs[cand], safe="/:@-._~")
            return f"https://raw.githubusercontent.com/{owner_repo}/{default_branch}/{encoded}"
    return None


def extract_icon_from_latest_release_zip(owner_repo: str, app_id: str) -> str | None:
    """Fallback for release-only repos without icon.png: extracts AppIcon.icns from latest .zip asset."""
    try:
        rel = github_api_get_json(f"https://api.github.com/repos/{owner_repo}/releases/latest")
    except Exception:
        return None
    zip_url = None
    for asset in rel.get("assets", []):
        name = str(asset.get("name", "")).lower()
        url = str(asset.get("browser_download_url", ""))
        if name.endswith(".zip") and url.startswith("https://"):
            zip_url = url
            if "universal" in name:
                break
    if not zip_url:
        return None
    try:
        req = urllib.request.Request(zip_url, headers={"User-Agent": "misthub-registry-sync/1.0"})
        buf = io.BytesIO()
        total = 0
        with urllib.request.urlopen(req, timeout=90) as resp:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                total += len(chunk)
                if total > 512 * 1024 * 1024:
                    return None
                buf.write(chunk)
        return extract_icon_from_zip_buffer(buf, app_id)
    except Exception:
        return None


def sync_github_metadata(owner_repo: str) -> tuple[dict | None, list[str], str | None, str | None]:
    """Fetches GitHub stars, total release asset downloads, README screenshots, repo icon, and latest release timestamp."""
    try:
        repo_info = github_api_get_json(f"https://api.github.com/repos/{owner_repo}")
    except Exception:
        return None, [], None, None

    stars = int(repo_info.get("stargazers_count", 0) or 0)
    default_branch = str(repo_info.get("default_branch", "main") or "main")

    downloads = 0
    latest_published_at: str | None = None
    try:
        releases = github_api_get_json(f"https://api.github.com/repos/{owner_repo}/releases?per_page=30")
        if isinstance(releases, list):
            for rel in releases:
                if not latest_published_at and not rel.get("draft") and not rel.get("prerelease"):
                    pub = str(rel.get("published_at") or rel.get("created_at") or "").strip()
                    if pub:
                        latest_published_at = pub
                for asset in rel.get("assets", []):
                    name = str(asset.get("name", "")).lower()
                    if name.endswith((".dmg", ".zip", ".pkg")):
                        downloads += int(asset.get("download_count", 0) or 0)
            if not latest_published_at and releases:
                pub = str(releases[0].get("published_at") or releases[0].get("created_at") or "").strip()
                if pub:
                    latest_published_at = pub
    except Exception:
        pass

    shots = extract_readme_screenshots(owner_repo, default_branch)
    repo_icon = discover_repo_icon_url(owner_repo, default_branch)
    return {"stars": stars, "downloads": downloads}, shots, repo_icon, latest_published_at


def load_previous_cache() -> dict[str, dict]:
    if not os.path.isfile(OUT_PATH):
        return {}
    try:
        with open(OUT_PATH, "r", encoding="utf-8") as f:
            prev = json.load(f)
        out = {}
        for item in prev.get("apps", []):
            if isinstance(item.get("id"), str):
                out[item["id"]] = item
        return out
    except Exception:
        return {}


def asset_rank(name: str, arch: str) -> int:
    """Reject an explicitly incompatible asset regardless of API listing order."""
    labels = re.findall(
        r"(?i)(?<![a-z0-9])(arm64|aarch64|apple[_-]?silicon|x86[_-]64|x64|amd64|intel|universal2?)(?![a-z0-9])",
        name.lower(),
    )
    cpu = set()
    for label in labels:
        if label.startswith("universal"):
            cpu.add("universal")
        elif label in {"arm64", "aarch64"} or label.startswith("apple"):
            cpu.add("arm64")
        else:
            cpu.add("x86_64")
    if len(cpu) > 1:
        return -1
    if arch in cpu:
        return 2
    if "universal" in cpu:
        return 1
    return -1 if cpu else 0


def _arch_regex_for(inst: dict, target_arch: str) -> tuple[str, int]:
    by_arch = inst.get("assetRegexByArch")
    if isinstance(by_arch, dict) and isinstance(by_arch.get(target_arch), str) and by_arch[target_arch].strip():
        return by_arch[target_arch], 0
    return inst["assetRegex"], 1


def _is_valid_cached_entry(
    result: object,
    github_repo: str,
    target_arch: str,
    pattern: str,
    min_rank: int = 0,
) -> bool:
    if not isinstance(result, dict):
        return False
    url = result.get("downloadUrl")
    if not isinstance(url, str) or not url.startswith(
        f"https://github.com/{github_repo}/releases/download/"
    ):
        return False
    if (
        not isinstance(result.get("sha256"), str)
        or not HEX64_RE.fullmatch(result["sha256"])
        or not result.get("version")
        or not isinstance(result.get("sizeBytes"), int)
        or result["sizeBytes"] <= 0
    ):
        return False
    name = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
    if (
        not name.lower().endswith((".zip", ".dmg"))
        or asset_rank(name, target_arch) < min_rank
        or not re.search(pattern, name)
    ):
        return False
    return True


def eligible_cache(app: dict, previous: dict) -> dict | None:
    inst = app["install"]
    old = previous.get("install", {})
    if previous.get("arch") != app["arch"] or previous.get("bundleId") != app["bundleId"]:
        return None
    if any(
        old.get(key) != inst.get(key)
        for key in ("mode", "githubRepo", "assetRegex", "assetRegexByArch")
    ):
        return None
    if app["arch"] == "multi":
        raw_map = old.get("resolvedByArch")
        if not isinstance(raw_map, dict):
            return None
        valid_map: dict[str, dict] = {}
        for target_arch in MULTI_TARGET_ARCHES:
            entry = raw_map.get(target_arch)
            pattern, min_rank = _arch_regex_for(inst, target_arch)
            if _is_valid_cached_entry(
                entry,
                inst["githubRepo"],
                target_arch,
                pattern,
                min_rank=min_rank,
            ):
                valid_map[target_arch] = entry
        return valid_map if valid_map else None

    result = old.get("resolved")
    if not _is_valid_cached_entry(
        result, inst["githubRepo"], app["arch"], inst["assetRegex"], min_rank=0
    ):
        return None
    return result


def _resolve_arch_from_release(
    app: dict,
    rel: dict,
    target_arch: str,
    pattern: str,
    prev_resolved: dict | None,
    min_rank: int = 0,
    hashed_urls: dict[str, tuple[str, int]] | None = None,
) -> dict | None:
    inst = app["install"]
    repo = inst["githubRepo"].strip()
    regex = re.compile(pattern)
    tag = str(rel.get("tag_name", "")).strip()
    version = tag.lstrip("vV")
    if not version:
        raise RuntimeError(f"{repo}: latest release missing tag_name")

    candidates = []
    for asset in rel.get("assets", []):
        name = str(asset.get("name", ""))
        url = str(asset.get("browser_download_url", ""))
        rank = asset_rank(name, target_arch)
        if (
            rank >= min_rank
            and name.lower().endswith((".dmg", ".zip"))
            and regex.search(name)
            and url.startswith(f"https://github.com/{repo}/releases/download/")
        ):
            candidates.append(
                (
                    rank,
                    name.lower().endswith(".zip"),
                    name,
                    url,
                    int(asset.get("size") or 0),
                    int(asset.get("id") or 0),
                )
            )
    matched = max(candidates)[2:] if candidates else None
    if not matched:
        return None

    _, dl_url, api_size, asset_id = matched
    notes = str(rel.get("body", "") or "").strip()[:1500]

    # A replaced asset can reuse a tag, file name and URL. Bind the cache to the actual upload.
    if (
        prev_resolved
        and prev_resolved.get("version") == version
        and prev_resolved.get("downloadUrl") == dl_url
        and asset_id > 0
        and prev_resolved.get("assetId") == asset_id
        and api_size > 0
        and prev_resolved.get("sizeBytes") == api_size
    ):
        sha = prev_resolved["sha256"]
        size_bytes = api_size
    elif hashed_urls is not None and dl_url in hashed_urls:
        sha, size_bytes = hashed_urls[dl_url]
    else:
        print(
            f"  -> Hashing & verifying Bundle ID for {app['id']} ({target_arch}) v{version} from {dl_url}..."
        )
        sha, size_bytes = download_and_sha256(dl_url, expected_bundle_id=app.get("bundleId"))
        if hashed_urls is not None:
            hashed_urls[dl_url] = (sha, size_bytes)

    if api_size and api_size != size_bytes:
        raise RuntimeError(f"{repo}: release size changed while fetching {dl_url}")
    published_at = str(rel.get("published_at") or rel.get("created_at") or "").strip()
    out = {
        "version": version,
        "assetId": asset_id,
        "downloadUrl": dl_url,
        "sha256": sha,
        "sizeBytes": size_bytes,
        "notes": notes,
        "syncedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if published_at:
        out["publishedAt"] = published_at
    return out


def sync_github_release_entry(app: dict, prev_resolved: dict | None) -> dict:
    inst = app["install"]
    repo = inst["githubRepo"].strip()
    rel = github_api_get_json(f"https://api.github.com/repos/{repo}/releases/latest")
    tag = str(rel.get("tag_name", "")).strip()
    if app["arch"] == "multi":
        prev_map = prev_resolved if isinstance(prev_resolved, dict) else {}
        hashed_urls: dict[str, tuple[str, int]] = {}
        resolved_by_arch: dict[str, dict] = {}
        for target_arch in MULTI_TARGET_ARCHES:
            pattern, min_rank = _arch_regex_for(inst, target_arch)
            entry = _resolve_arch_from_release(
                app,
                rel,
                target_arch,
                pattern,
                prev_map.get(target_arch),
                min_rank=min_rank,
                hashed_urls=hashed_urls,
            )
            if entry is not None:
                resolved_by_arch[target_arch] = entry
        if not resolved_by_arch:
            raise RuntimeError(
                f"{repo} ({tag}): no arch-specific .dmg/.zip asset matched regex {inst['assetRegex']!r}"
            )
        return resolved_by_arch

    resolved = _resolve_arch_from_release(
        app, rel, app["arch"], inst["assetRegex"], prev_resolved, min_rank=0
    )
    if not resolved:
        raise RuntimeError(
            f"{repo} ({tag}): no .dmg/.zip asset matched regex {inst['assetRegex']!r}"
        )
    return resolved


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Validate manifests & 5-way dedupe only")
    parser.add_argument(
        "--sync-releases",
        action="store_true",
        help="Resolve latest GitHub Releases + compute SHA-256 for github-releases apps",
    )
    args = parser.parse_args()

    files = sorted(glob.glob(os.path.join(APPS_DIR, "*.json")))
    apps = []

    # 5-dimension duplicate prevention maps (prevents clone/re-submission/app-bundle clobbering)
    seen_ids: dict[str, str] = {}
    seen_bundle_ids: dict[str, str] = {}
    seen_repos: dict[str, str] = {}
    seen_app_bundles: dict[str, str] = {}
    seen_names: dict[str, str] = {}

    for fp in files:
        if os.path.basename(fp).startswith("_"):
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            fail(f"{fp}: invalid JSON ({exc})")

        validated = validate_app(data, fp)
        app_id = validated["id"]
        bid_key = validated["bundleId"].strip().lower()
        repo_key = normalize_repo_identity(validated["repoUrl"])
        bundle_name_key = validated["appBundleName"].strip().lower()
        name_key = normalize_name(validated["name"])

        if app_id in seen_ids:
            fail(f"{fp}: duplicate id '{app_id}' (already registered in {seen_ids[app_id]})")
        if bid_key in seen_bundle_ids:
            fail(
                f"{fp}: duplicate bundleId '{validated['bundleId']}' "
                f"(already registered in {seen_bundle_ids[bid_key]})"
            )
        if repo_key in seen_repos:
            fail(
                f"{fp}: duplicate repoUrl '{validated['repoUrl']}' "
                f"(already registered in {seen_repos[repo_key]})"
            )
        if bundle_name_key in seen_app_bundles:
            fail(
                f"{fp}: duplicate appBundleName '{validated['appBundleName']}' "
                f"(conflicts in /Applications with {seen_app_bundles[bundle_name_key]})"
            )
        if name_key in seen_names:
            fail(
                f"{fp}: duplicate app name '{validated['name']}' "
                f"(already registered in {seen_names[name_key]})"
            )

        seen_ids[app_id] = fp
        seen_bundle_ids[bid_key] = fp
        seen_repos[repo_key] = fp
        seen_app_bundles[bundle_name_key] = fp
        seen_names[name_key] = fp
        apps.append(validated)

    apps.sort(key=lambda a: (0 if a["trustTier"] == "official" else 1, a["id"]))

    if args.check:
        print(f"OK: validated {len(apps)} app manifest(s) with 5-dimension duplicate protection.")
        return

    prev_cache = load_previous_cache()
    for app in apps:
        prev_item = prev_cache.get(app["id"], {})
        prev_resolved = eligible_cache(app, prev_item) if app["install"]["mode"] == "github-releases" else None

        inst = app["install"]
        if inst.get("mode") == "github-releases":
            resolved_key = "resolvedByArch" if app["arch"] == "multi" else "resolved"
            if args.sync_releases:
                try:
                    resolved = sync_github_release_entry(app, prev_resolved)
                    inst[resolved_key] = resolved
                    if app["arch"] == "multi":
                        first_entry = next(iter(resolved.values()))
                        app["fallbackVersion"] = first_entry["version"]
                    else:
                        app["fallbackVersion"] = resolved["version"]
                except Exception as exc:
                    print(f"WARN: sync failed for {app['id']}: {exc}", file=sys.stderr)
                    if not prev_resolved:
                        raise
                    inst[resolved_key] = prev_resolved
            elif prev_resolved:
                inst[resolved_key] = prev_resolved
            else:
                fail(f"{app['id']}: no matching archive in cache. Run with --sync-releases.")

        # Sync GitHub stats (stars & total downloads), README screenshots, latest release date, and auto-discovered icon
        owner_repo = extract_github_owner_repo(app.get("repoUrl", ""))
        has_explicit_shots = "screenshots" in app
        has_explicit_icon = bool(str(app.get("iconUrl", "") or "").strip())
        local_extracted_icon = os.path.join(ICONS_DIR, f"{app['id']}.png")
        resolved_pub = None
        if inst.get("mode") == "github-releases":
            if isinstance(inst.get("resolvedByArch"), dict) and inst["resolvedByArch"]:
                first_ent = next(iter(inst["resolvedByArch"].values()))
                if isinstance(first_ent, dict):
                    resolved_pub = str(first_ent.get("publishedAt") or "").strip() or None
            elif isinstance(inst.get("resolved"), dict):
                resolved_pub = str(inst["resolved"].get("publishedAt") or "").strip() or None

        if args.sync_releases and owner_repo:
            stats, readme_shots, repo_icon, meta_pub = sync_github_metadata(owner_repo)
            if stats is not None:
                app["githubStats"] = stats
            elif isinstance(prev_item.get("githubStats"), dict):
                app["githubStats"] = prev_item["githubStats"]
            latest_pub = resolved_pub or meta_pub or (
                prev_item.get("latestReleasedAt") if isinstance(prev_item.get("latestReleasedAt"), str) else None
            )
            if latest_pub:
                app["latestReleasedAt"] = latest_pub
            if not has_explicit_shots:
                if readme_shots:
                    app["screenshots"] = readme_shots
                elif isinstance(prev_item.get("screenshots"), list):
                    app["screenshots"] = prev_item["screenshots"]
                else:
                    app["screenshots"] = []
            if not has_explicit_icon:
                if repo_icon:
                    app["iconUrl"] = repo_icon
                else:
                    extracted_url = extract_icon_from_latest_release_zip(owner_repo, app["id"])
                    if extracted_url:
                        app["iconUrl"] = extracted_url
                    elif os.path.isfile(local_extracted_icon):
                        app["iconUrl"] = (
                            f"https://raw.githubusercontent.com/MistRipple/misthub-registry/main/icons/{app['id']}.png"
                        )
                    elif isinstance(prev_item.get("iconUrl"), str) and prev_item["iconUrl"].startswith("https://"):
                        app["iconUrl"] = prev_item["iconUrl"]
        else:
            if isinstance(prev_item.get("githubStats"), dict):
                app["githubStats"] = prev_item["githubStats"]
            latest_pub = resolved_pub or (
                prev_item.get("latestReleasedAt") if isinstance(prev_item.get("latestReleasedAt"), str) else None
            )
            if latest_pub:
                app["latestReleasedAt"] = latest_pub
            if not has_explicit_shots:
                app["screenshots"] = (
                    prev_item["screenshots"]
                    if isinstance(prev_item.get("screenshots"), list)
                    else []
                )
            if not has_explicit_icon:
                if os.path.isfile(local_extracted_icon):
                    app["iconUrl"] = (
                        f"https://raw.githubusercontent.com/MistRipple/misthub-registry/main/icons/{app['id']}.png"
                    )
                elif isinstance(prev_item.get("iconUrl"), str) and prev_item["iconUrl"].startswith("https://"):
                    app["iconUrl"] = prev_item["iconUrl"]

    payload = {
        "schemaVersion": 1,
        "registryRepo": "MistRipple/misthub-registry",
        "updatedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "apps": apps,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"Generated {OUT_PATH} with {len(apps)} app(s).")


if __name__ == "__main__":
    main()
