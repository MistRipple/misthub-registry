#!/usr/bin/env python3
"""
Automated daily discovery of popular Rust macOS desktop tools on GitHub.

Zero-cost, pure-stdlib pipeline designed to run on a macOS GitHub Actions runner:
  1. Queries GitHub Search API for popular active Rust repositories (>= min_stars).
  2. Filters out already-listed apps (5-way dedup), ignored_repos.json, and any
     repository previously opened/closed by an auto-discover PR.
  3. Verifies Rust language share >= 50% via GitHub's /languages API.
  4. Checks /releases/latest for active macOS .dmg / .zip assets (<= max_asset_mb).
  5. Downloads & inspects the real macOS .app bundle:
       - Exactly one regular .app bundle (rejects symlinks & CLI-only archives)
       - Exact CFBundleIdentifier, appBundleName, LSMinimumSystemVersion from Info.plist
       - Real Mach-O slices via `lipo -archs` (universal / multi / arm64 / x86_64)
       - Strict `/usr/bin/codesign --verify --deep --strict --all-architectures`
         (exact match with MistHub/MistKit's installer gate)
       - Native .app icon extraction via `sips` -> icons/<id>.png
  6. Synthesizes version-agnostic assetRegex (+ assetRegexByArch for multi) and
     self-verifies selection compatibility with build_registry.py --sync-releases.
  7. Validates generated apps/<id>.json with build_registry.validate_app and
     (in --create-prs mode) opens one clean review PR per app (up to --max-candidates).
"""
from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import build_registry as registry  # noqa: E402

ROOT = registry.ROOT
APPS_DIR = registry.APPS_DIR
ICONS_DIR = registry.ICONS_DIR
IGNORED_PATH = os.path.join(ROOT, "ignored_repos.json")
DISCOVER_MARKER_RE = re.compile(r"<!--\s*misthub-discover:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s*-->")

DEFAULT_MIN_STARS = 1000
DEFAULT_MIN_RUST_PCT = 50.0
DEFAULT_MAX_RELEASE_AGE_DAYS = 365
DEFAULT_MAX_CANDIDATES = 3
DEFAULT_MAX_ASSET_MB = 400
DEFAULT_DISCOVER_REPO = "MistRipple/misthub-registry"

# Non-macOS / non-app asset disqualifiers (token-aware to avoid false positives like "windows" in app names)
NON_MAC_ASSET_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])("
    r"linux|ubuntu|debian|fedora|alpine|archlinux|musl|gnu|"
    r"win|win32|win64|windows|msvc|mingw|setup|installer|portable|"
    r"android|apk|ios|ipa|freebsd|netbsd|openbsd|sunos|solaris|"
    r"deb|rpm|appimage|flatpak|snap|exe|msi|nsis|nupkg|pkg|"
    r"source|src|debug|dsym|symbols|checksums?|sha256|sha512|"
    r"armv7|armv6|riscv64|ppc64|s390x|i386|i686|386"
    r")(?:[^a-z0-9]|$)"
)
MAC_HINT_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(mac|macos|osx|darwin|apple|universal2?|arm64|aarch64|x86[_-]?64|x64|intel)(?:[^a-z0-9]|$)"
)
# Exclude Tauri/Sparkle updater tarballs & signature files
UPDATER_ARCHIVE_RE = re.compile(r"(?i)(\.app\.tar\.gz|\.tar\.gz|\.tar\.xz|\.sig|\.asc|\.blockmap|latest-mac)$")

# Category & stack inference rules
MEDIA_KEYWORDS = {
    "image", "photo", "picture", "viewer", "video", "audio", "music", "player",
    "media", "screenshot", "screen-recorder", "recorder", "design", "canvas",
    "graphics", "ocr", "color-picker", "gallery", "camera", "podcast", "daw",
    "midi", "synth", "shader", "svg", "pdf", "manga", "comic",
}
DEVELOPER_KEYWORDS = {
    "ide", "editor", "code-editor", "terminal", "terminal-emulator", "git",
    "database", "sql", "postgres", "sqlite", "redis", "mysql", "mongodb",
    "api", "http", "rest", "graphql", "grpc", "proxy", "debugger", "lsp",
    "ssh", "docker", "kubernetes", "k8s", "devops", "compiler", "programming",
    "developer", "developer-tools", "coding", "hex-editor", "diff", "regex",
    "mcp", "ai-agent", "llm", "json", "log-viewer",
}

CATEGORY_META = {
    "developer": ("编程开发", "Developer Tool", "#2563EB"),
    "media": ("媒体影像", "Media & Graphics", "#7C3AED"),
    "system": ("系统工具", "System Utility", "#0D9488"),
}

SEARCH_QUERIES = [
    ("language:Rust topic:macos stars:>={min_stars} archived:false fork:false", "updated"),
    ("language:Rust topic:tauri stars:>={min_stars} archived:false fork:false", "updated"),
    ("language:Rust (topic:gpui OR topic:egui OR topic:iced OR topic:macos-app OR topic:desktop-app) stars:>={min_stars} archived:false fork:false", "stars"),
    ('language:Rust "macos" ".dmg" stars:>={min_stars} archived:false fork:false', "stars"),
    ('language:Rust "macOS" ("desktop" OR "GUI" OR "app") stars:>={min_stars} archived:false fork:false', "updated"),
]


@dataclass
class ExistingKeys:
    ids: set[str] = field(default_factory=set)
    bundle_ids: set[str] = field(default_factory=set)
    repos: set[str] = field(default_factory=set)
    app_bundles: set[str] = field(default_factory=set)
    names: set[str] = field(default_factory=set)


@dataclass
class InspectedApp:
    bundle_id: str
    app_bundle_name: str
    display_name: str
    min_macos: str
    arches: set[str]
    app_category_uti: str
    signing_authority: str
    icon_png_bytes: bytes | None = None


@dataclass
class DiscoveredCandidate:
    app_id: str
    owner_repo: str
    stars: int
    rust_pct: float
    version: str
    published_at: str
    signing_authority: str
    manifest: dict
    icon_png_bytes: bytes | None
    matched_assets: dict[str, str]
    screenshots: list[str]


def _gh_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "misthub-registry-discover/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def github_get_json_safe(url: str, timeout: int = 25) -> dict | list | None:
    req = urllib.request.Request(url, headers=_gh_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            print(f"  [warn] GitHub rate limit / forbidden ({exc.code}) for {url}", file=sys.stderr)
        elif exc.code != 404:
            print(f"  [warn] GitHub HTTP {exc.code} for {url}", file=sys.stderr)
        return None
    except Exception as exc:
        print(f"  [warn] Request failed for {url}: {exc}", file=sys.stderr)
        return None


def load_existing_registry_keys(apps_dir: str = APPS_DIR) -> ExistingKeys:
    keys = ExistingKeys()
    for path in sorted(glob.glob(os.path.join(apps_dir, "*.json"))):
        if os.path.basename(path).startswith("_"):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if isinstance(data.get("id"), str):
            keys.ids.add(data["id"].strip().lower())
        if isinstance(data.get("bundleId"), str):
            keys.bundle_ids.add(data["bundleId"].strip().lower())
        if isinstance(data.get("repoUrl"), str):
            keys.repos.add(registry.normalize_repo_identity(data["repoUrl"]))
        inst = data.get("install")
        if isinstance(inst, dict) and isinstance(inst.get("githubRepo"), str):
            keys.repos.add(f"github.com/{inst['githubRepo'].strip().lower()}")
        if isinstance(data.get("appBundleName"), str):
            keys.app_bundles.add(data["appBundleName"].strip().lower())
        if isinstance(data.get("name"), str):
            keys.names.add(registry.normalize_name(data["name"]))
    return keys


def load_ignored_repos(path: str = IGNORED_PATH) -> set[str]:
    if not os.path.isfile(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        items = raw.get("ignoredRepos", []) if isinstance(raw, dict) else []
        return {
            str(item).strip().lower().removeprefix("https://github.com/").strip("/")
            for item in items
            if isinstance(item, str) and "/" in item
        }
    except Exception:
        return set()


def fetch_previously_proposed_repos(discover_repo: str) -> tuple[set[str], set[str]]:
    """
    Inspects open & closed discovery PRs so we never duplicate an open PR
    and never re-propose a repository whose discovery PR the maintainer closed.
    Returns (proposed_owner_repos_lower, proposed_branch_ids_lower).
    """
    repos: set[str] = set()
    branch_ids: set[str] = set()
    if not discover_repo or "/" not in discover_repo:
        return repos, branch_ids

    for page in (1, 2):
        url = f"https://api.github.com/repos/{discover_repo}/pulls?state=all&per_page=100&page={page}"
        pulls = github_get_json_safe(url)
        if not isinstance(pulls, list) or not pulls:
            break
        for pr in pulls:
            head_ref = str((pr.get("head") or {}).get("ref") or "")
            labels = {str(lb.get("name") or "").lower() for lb in (pr.get("labels") or []) if isinstance(lb, dict)}
            body = str(pr.get("body") or "")
            is_discover = head_ref.startswith("discover/") or "auto-discover" in labels
            if not is_discover:
                continue
            if head_ref.startswith("discover/"):
                branch_ids.add(head_ref.split("/", 1)[1].strip().lower())
            for m in DISCOVER_MARKER_RE.finditer(body):
                repos.add(m.group(1).strip().lower())
        if len(pulls) < 100:
            break
    return repos, branch_ids


def check_rust_share(owner_repo: str, min_rust_pct: float = DEFAULT_MIN_RUST_PCT) -> tuple[bool, float, dict[str, int]]:
    langs = github_get_json_safe(f"https://api.github.com/repos/{owner_repo}/languages")
    if not isinstance(langs, dict) or not langs:
        return False, 0.0, {}
    return evaluate_rust_share(langs, min_rust_pct=min_rust_pct)


def evaluate_rust_share(langs: dict[str, int], min_rust_pct: float = DEFAULT_MIN_RUST_PCT) -> tuple[bool, float, dict[str, int]]:
    total = sum(v for v in langs.values() if isinstance(v, (int, float)) and v > 0)
    if total <= 0:
        return False, 0.0, {}
    rust_bytes = int(langs.get("Rust", 0) or 0)
    pct = (rust_bytes / total) * 100.0
    return pct >= min_rust_pct, round(pct, 1), {k: int(v) for k, v in langs.items() if isinstance(v, (int, float))}


def is_macos_release_asset(name: str) -> bool:
    low = name.strip().lower()
    if not low or UPDATER_ARCHIVE_RE.search(low):
        return False
    if not low.endswith((".dmg", ".zip")):
        return False
    if NON_MAC_ASSET_RE.search(low):
        return False
    # .dmg is inherently macOS; .zip must show a macOS/arch cue or have no OS conflict
    if low.endswith(".dmg"):
        return True
    return bool(MAC_HINT_RE.search(low))


def select_macos_assets_from_release(
    release: dict,
    repo_name: str = "",
    max_asset_bytes: int = DEFAULT_MAX_ASSET_MB * 1024 * 1024,
) -> dict[str, dict]:
    """
    Groups candidate macOS .dmg/.zip assets from a release into buckets:
      - 'universal': explicitly universal asset
      - 'arm64': Apple Silicon asset
      - 'x86_64': Intel asset
      - 'unlabeled': macOS .dmg/.zip with no explicit arch token (needs lipo inspection)
    Prefers assets whose filename relates to repo_name, then .dmg over .zip.
    Rejects "grab-bag" releases that bundle many unrelated sample .dmg files (e.g. website wrappers).
    """
    raw_assets = release.get("assets") or []
    repo_norm = registry.normalize_name(repo_name) if repo_name else ""
    buckets: dict[str, list[tuple[int, int, int, str, dict]]] = {
        "universal": [],
        "arm64": [],
        "x86_64": [],
        "unlabeled": [],
    }
    unlabeled_dmg_stems: set[str] = set()
    for asset in raw_assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        size = int(asset.get("size") or 0)
        if not name or not url.startswith("https://"):
            continue
        if size <= 0 or size > max_asset_bytes:
            continue
        if not is_macos_release_asset(name):
            continue

        u_rank = registry.asset_rank(name, "universal")
        a_rank = registry.asset_rank(name, "arm64")
        x_rank = registry.asset_rank(name, "x86_64")
        prefer_dmg = 1 if name.lower().endswith(".dmg") else 0
        name_norm = registry.normalize_name(os.path.splitext(name)[0])
        matches_repo = 1 if (repo_norm and len(repo_norm) >= 3 and repo_norm in name_norm) else 0

        if u_rank == 2:
            buckets["universal"].append((matches_repo, u_rank, prefer_dmg, name, asset))
        elif a_rank == 2 and x_rank < 0:
            buckets["arm64"].append((matches_repo, a_rank, prefer_dmg, name, asset))
        elif x_rank == 2 and a_rank < 0:
            buckets["x86_64"].append((matches_repo, x_rank, prefer_dmg, name, asset))
        elif u_rank == 0 and a_rank == 0 and x_rank == 0:
            if prefer_dmg:
                unlabeled_dmg_stems.add(name_norm)
            buckets["unlabeled"].append((matches_repo, 0, prefer_dmg, name, asset))

    # Reject grab-bag releases containing >2 distinct unlabeled DMGs where none match the repo name
    if len(unlabeled_dmg_stems) > 2 and not any(item[0] == 1 for item in buckets["unlabeled"]):
        buckets["unlabeled"].clear()

    picked: dict[str, dict] = {}
    for key, items in buckets.items():
        if items:
            items.sort(key=lambda t: (t[0], t[1], t[2], -len(t[3]), t[3]), reverse=True)
            picked[key] = items[0][4]
    return picked


def generalize_asset_regex(filename: str, version: str) -> str:
    """
    Converts a concrete macOS release asset filename into a version-agnostic anchored regex
    that matches future releases while remaining specific to that exact artifact family.
    """
    clean_ver = version.strip().lstrip("vV")
    placeholder = "__MISTHUB_VER__"
    masked = filename

    # Replace explicit release version tokens (with or without leading v)
    ver_tokens: list[str] = []
    if clean_ver:
        ver_tokens.extend([f"v{clean_ver}", f"V{clean_ver}", clean_ver])
        # Also handle underscore-formatted version variants (e.g., 0_1_2)
        if "." in clean_ver:
            ver_tokens.append(clean_ver.replace(".", "_"))
    for tok in sorted(set(ver_tokens), key=len, reverse=True):
        if tok in masked:
            masked = masked.replace(tok, placeholder)

    # Also mask remaining semver-like patterns (e.g. v1.2.3 or 2026.01.02) without touching x86_64/arm64
    masked = re.sub(
        r"(?<![A-Za-z0-9])v?\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)?(?![A-Za-z0-9])",
        placeholder,
        masked,
    )

    parts = masked.split(placeholder)
    pattern_body = ".*".join(re.escape(p) for p in parts)
    # Collapse accidental adjacent wildcards
    pattern_body = re.sub(r"(\.\*)+", ".*", pattern_body)
    return f"(?i)^{pattern_body}$"


def verify_regex_matches_release(
    arch: str,
    install_cfg: dict,
    release: dict,
    expected_urls_by_key: dict[str, str],
) -> bool:
    """
    Simulates build_registry.py's exact release resolution logic locally so we never emit
    an assetRegex / assetRegexByArch that fails or picks the wrong asset during --sync-releases.
    """
    repo = install_cfg["githubRepo"].strip()
    assets = release.get("assets") or []

    def simulate_single(target_arch: str, pattern: str, min_rank: int) -> str | None:
        regex = re.compile(pattern)
        candidates = []
        for asset in assets:
            name = str(asset.get("name", ""))
            url = str(asset.get("browser_download_url", ""))
            rank = registry.asset_rank(name, target_arch)
            if (
                rank >= min_rank
                and name.lower().endswith((".dmg", ".zip"))
                and regex.search(name)
                and url.startswith(f"https://github.com/{repo}/releases/download/")
            ):
                candidates.append((rank, name.lower().endswith(".zip"), name, url))
        return max(candidates)[3] if candidates else None

    if arch == "multi":
        for target_arch, expected_url in expected_urls_by_key.items():
            pattern, min_rank = registry._arch_regex_for(install_cfg, target_arch)
            actual = simulate_single(target_arch, pattern, min_rank)
            if actual != expected_url:
                return False
        return bool(expected_urls_by_key)

    expected_url = expected_urls_by_key.get(arch)
    if not expected_url:
        return False
    actual = simulate_single(arch, install_cfg["assetRegex"], min_rank=0)
    return actual == expected_url


def slugify_app_id(repo_name: str, existing_ids: set[str], proposed_ids: set[str]) -> str | None:
    raw = re.sub(r"[^a-z0-9]+", "-", repo_name.strip().lower()).strip("-")
    raw = re.sub(r"-{2,}", "-", raw)[:30].strip("-")
    if not raw or len(raw) < 2:
        return None
    if not registry.ID_RE.match(raw):
        return None
    if raw in existing_ids or raw in proposed_ids:
        return None
    return raw


def clean_description(text: str, max_len: int) -> str:
    if not text:
        return ""
    # Strip GitHub emoji shortcodes like :rocket: and excess whitespace
    cleaned = re.sub(r":[a-z0-9_+-]+:", "", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[: max_len - 1].rsplit(" ", 1)[0].rstrip(".,;:- ")
    return (cut or cleaned[: max_len - 1]) + "…"


def format_size_label(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 ** 3):.1f} GB"
    if size_bytes >= 10 * 1024 * 1024:
        return f"{size_bytes / (1024 ** 2):.0f} MB"
    return f"{max(size_bytes / (1024 ** 2), 0.1):.1f} MB"


def normalize_min_macos(raw: object) -> str:
    s = str(raw or "").strip()
    m = re.match(r"^(\d+)(?:\.(\d+))?", s)
    if not m:
        return "13.0"
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    if major < 10 or major > 30:
        return "13.0"
    return f"{major}.{minor}"


def infer_category_and_stack(
    repo_info: dict,
    topics: list[str],
    app_category_uti: str,
    rust_pct: float,
    langs: dict[str, int],
) -> tuple[str, str, str, str, str]:
    tokens: set[str] = {t.strip().lower() for t in topics if isinstance(t, str)}
    desc = str(repo_info.get("description") or "").lower()
    words = set(re.findall(r"[a-z0-9][a-z0-9+-]*", desc))
    all_cues = tokens | words
    uti = (app_category_uti or "").lower()

    if (
        "developer-tools" in uti
        or bool(all_cues & DEVELOPER_KEYWORDS)
    ):
        category = "developer"
    elif (
        any(k in uti for k in ("graphics-design", "photography", "video", "music", "entertainment"))
        or bool(all_cues & MEDIA_KEYWORDS)
    ):
        category = "media"
    else:
        category = "system"

    stack_parts = ["Rust"]
    if "tauri" in all_cues:
        stack_parts.append("Tauri")
    elif "gpui" in all_cues:
        stack_parts.extend(["GPUI", "Metal"])
    elif "egui" in all_cues:
        stack_parts.append("egui")
    elif "iced" in all_cues:
        stack_parts.append("iced")
    elif "dioxus" in all_cues:
        stack_parts.append("Dioxus")
    elif "slint" in all_cues:
        stack_parts.append("Slint")
    elif "wgpu" in all_cues or "metal" in all_cues:
        stack_parts.append("GPU")
    elif "objc2" in all_cues or "cocoa" in all_cues or "appkit" in all_cues:
        stack_parts.append("AppKit")
    elif langs.get("Swift", 0) > 0:
        stack_parts.append("Swift")
    elif langs.get("TypeScript", 0) > 0 or langs.get("JavaScript", 0) > 0:
        stack_parts.append("Web UI")
    else:
        stack_parts.append(f"{rust_pct:.0f}%")

    cat_zh, cat_en, accent_hex = CATEGORY_META[category]
    return category, cat_zh, cat_en, " · ".join(stack_parts), accent_hex


def find_single_app_bundle(root_dir: str) -> str | None:
    """
    Finds exactly one regular .app bundle inside root_dir (depth <= 2),
    rejecting symlinks and ignoring __MACOSX metadata directories.
    """
    found: list[str] = []
    root_depth = root_dir.rstrip(os.sep).count(os.sep)

    for current, dirs, _ in os.walk(root_dir, followlinks=False):
        depth = current.rstrip(os.sep).count(os.sep) - root_depth
        # Prune junk folders and avoid descending inside .app bundles
        pruned: list[str] = []
        for d in dirs:
            if d in ("__MACOSX", ".Trashes", ".fseventsd") or d.startswith("."):
                continue
            full = os.path.join(current, d)
            if os.path.islink(full):
                continue
            if d.endswith(".app"):
                found.append(full)
                continue
            if depth < 1:
                pruned.append(d)
        dirs[:] = pruned

    if len(found) != 1:
        return None
    return found[0]


def extract_icon_png_from_app(app_path: str, plist: dict) -> bytes | None:
    res_dir = os.path.join(app_path, "Contents", "Resources")
    if not os.path.isdir(res_dir):
        return None

    candidates: list[str] = []
    raw_icon = str(plist.get("CFBundleIconFile") or "").strip()
    if raw_icon:
        icon_name = raw_icon if raw_icon.lower().endswith(".icns") else f"{raw_icon}.icns"
        candidates.append(os.path.join(res_dir, icon_name))
    candidates.append(os.path.join(res_dir, "AppIcon.icns"))
    for entry in sorted(os.listdir(res_dir)):
        if entry.lower().endswith(".icns"):
            candidates.append(os.path.join(res_dir, entry))

    icns_path = next((p for p in candidates if os.path.isfile(p) and not os.path.islink(p)), None)
    if not icns_path:
        return None

    # Prefer native macOS `sips` (handles all modern ICNS & icon formats cleanly)
    if shutil.which("sips"):
        with tempfile.TemporaryDirectory() as td:
            out_png = os.path.join(td, "icon.png")
            proc = subprocess.run(
                ["sips", "-s", "format", "png", "-z", "256", "256", icns_path, "--out", out_png],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
            if proc.returncode == 0 and os.path.isfile(out_png):
                with open(out_png, "rb") as f:
                    data = f.read()
                if 100 < len(data) <= 2 * 1024 * 1024:
                    return data

    # Portable fallback using build_registry.extract_png_from_icns
    try:
        with open(icns_path, "rb") as f:
            png = registry.extract_png_from_icns(f.read())
        if png and len(png) <= 2 * 1024 * 1024:
            return png
    except Exception:
        pass
    return None


def _inspect_app_dir(app_path: str) -> InspectedApp | None:
    plist_path = os.path.join(app_path, "Contents", "Info.plist")
    if not os.path.isfile(plist_path) or os.path.islink(plist_path):
        return None
    try:
        with open(plist_path, "rb") as pf:
            plist = plistlib.load(pf)
    except Exception:
        return None

    # Skip pure headless background daemons (not user-facing desktop apps)
    if plist.get("LSBackgroundOnly") in (True, "1", "true", "YES"):
        print(f"    [skip] {os.path.basename(app_path)} is LSBackgroundOnly (headless daemon)")
        return None

    bundle_id = str(plist.get("CFBundleIdentifier") or "").strip()
    if not registry.BUNDLE_ID_RE.match(bundle_id):
        return None

    executable = str(plist.get("CFBundleExecutable") or "").strip()
    if not executable or "/" in executable or "\\" in executable:
        return None
    exec_path = os.path.join(app_path, "Contents", "MacOS", executable)
    if not os.path.isfile(exec_path) or os.path.islink(exec_path):
        return None

    # Verify real Mach-O slices using lipo
    lipo = subprocess.run(
        ["/usr/bin/lipo", "-archs", exec_path],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if lipo.returncode != 0:
        return None
    arches = {tok for tok in lipo.stdout.strip().split() if tok in ("arm64", "x86_64")}
    if not arches:
        return None

    # Exact same codesign gate enforced by MistHub/MistKit before installing community apps
    cs_verify = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", "--all-architectures", app_path],
        capture_output=True,
        text=True,
        timeout=45,
    )
    if cs_verify.returncode != 0:
        print(f"    [skip] codesign verify failed for {os.path.basename(app_path)}: {cs_verify.stderr.strip()[:160]}")
        return None

    cs_info = subprocess.run(
        ["/usr/bin/codesign", "-dv", "--verbose=2", app_path],
        capture_output=True,
        text=True,
        timeout=15,
    )
    authority = "Ad-hoc / Self-signed"
    for line in (cs_info.stderr or "").splitlines():
        if line.startswith("Authority="):
            authority = line.split("=", 1)[1].strip()
            break
        if "Signature=adhoc" in line:
            authority = "Ad-hoc"

    app_bundle_name = os.path.basename(app_path)
    display_name = (
        str(plist.get("CFBundleDisplayName") or "").strip()
        or str(plist.get("CFBundleName") or "").strip()
        or app_bundle_name.removesuffix(".app")
    )
    min_macos = normalize_min_macos(plist.get("LSMinimumSystemVersion"))
    app_category_uti = str(plist.get("LSApplicationCategoryType") or "").strip()
    icon_bytes = extract_icon_png_from_app(app_path, plist)

    return InspectedApp(
        bundle_id=bundle_id,
        app_bundle_name=app_bundle_name,
        display_name=display_name,
        min_macos=min_macos,
        arches=arches,
        app_category_uti=app_category_uti,
        signing_authority=authority,
        icon_png_bytes=icon_bytes,
    )


def download_and_inspect_macos_asset(url: str, filename: str, max_bytes: int) -> InspectedApp | None:
    if sys.platform != "darwin":
        raise RuntimeError("Real macOS .app inspection requires a macOS host/runner (hdiutil/ditto/lipo/codesign)")

    ext = ".dmg" if filename.lower().endswith(".dmg") else ".zip"
    with tempfile.TemporaryDirectory(prefix="misthub-discover-") as td:
        archive_path = os.path.join(td, f"asset{ext}")
        req = urllib.request.Request(url, headers={"User-Agent": "misthub-registry-discover/1.0"})
        total = 0
        try:
            with urllib.request.urlopen(req, timeout=120) as resp, open(archive_path, "wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        return None
                    out.write(chunk)
        except Exception as exc:
            print(f"    [skip] Download failed for {filename}: {exc}")
            return None

        if ext == ".dmg":
            mnt = os.path.join(td, "mnt")
            os.makedirs(mnt, exist_ok=True)
            attached = False
            try:
                proc = subprocess.run(
                    [
                        "/usr/bin/hdiutil",
                        "attach",
                        "-nobrowse",
                        "-readonly",
                        "-noverify",
                        "-mountpoint",
                        mnt,
                        archive_path,
                    ],
                    input=b"Y\n",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=60,
                )
                if proc.returncode != 0:
                    print(f"    [skip] hdiutil attach failed for {filename}")
                    return None
                attached = True
                app_path = find_single_app_bundle(mnt)
                if not app_path:
                    print(f"    [skip] {filename} does not contain exactly one regular .app bundle")
                    return None
                return _inspect_app_dir(app_path)
            finally:
                if attached:
                    subprocess.run(
                        ["/usr/bin/hdiutil", "detach", "-force", mnt],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=30,
                    )
        else:
            extract_dir = os.path.join(td, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            proc = subprocess.run(
                ["/usr/bin/ditto", "-x", "-k", archive_path, extract_dir],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=90,
            )
            if proc.returncode != 0:
                print(f"    [skip] ditto extract failed for {filename}")
                return None
            app_path = find_single_app_bundle(extract_dir)
            if not app_path:
                print(f"    [skip] {filename} does not contain exactly one regular .app bundle")
                return None
            return _inspect_app_dir(app_path)


def build_candidate_manifest(
    *,
    app_id: str,
    repo_info: dict,
    release: dict,
    rust_pct: float,
    langs: dict[str, int],
    inspected_by_slot: dict[str, tuple[dict, InspectedApp]],
    existing_keys: ExistingKeys,
    screenshots: list[str],
    repo_icon_url: str | None,
) -> DiscoveredCandidate | None:
    """
    Combines GitHub metadata and verified macOS .app inspection(s) into a schema-valid
    apps/<id>.json manifest, enforcing 5-way deduplication and regex self-verification.
    """
    owner_repo = str(repo_info["full_name"]).strip()
    owner_login = str((repo_info.get("owner") or {}).get("login") or owner_repo.split("/")[0]).strip()
    stars = int(repo_info.get("stargazers_count") or 0)
    tag = str(release.get("tag_name") or "").strip()
    ver_match = re.search(r"\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9._-]+)?", tag)
    version = ver_match.group(0) if ver_match else (tag.lstrip("vV") or "0.1.0")
    published_at = str(release.get("published_at") or release.get("created_at") or "").strip()

    # Determine final arch + install config from REAL lipo slices
    arch: str
    install_cfg: dict
    expected_urls: dict[str, str] = {}
    matched_assets: dict[str, str] = {}
    primary_asset: dict
    primary_info: InspectedApp

    if "universal" in inspected_by_slot:
        asset, info = inspected_by_slot["universal"]
        if not {"arm64", "x86_64"}.issubset(info.arches):
            return None
        arch = "universal"
        pattern = generalize_asset_regex(asset["name"], version)
        install_cfg = {
            "mode": "github-releases",
            "githubRepo": owner_repo,
            "assetRegex": pattern,
        }
        expected_urls["universal"] = asset["browser_download_url"]
        matched_assets["universal"] = asset["name"]
        primary_asset, primary_info = asset, info
    elif "arm64" in inspected_by_slot and "x86_64" in inspected_by_slot:
        arm_asset, arm_info = inspected_by_slot["arm64"]
        x64_asset, x64_info = inspected_by_slot["x86_64"]
        if "arm64" not in arm_info.arches or "x86_64" not in x64_info.arches:
            return None
        if arm_info.bundle_id.lower() != x64_info.bundle_id.lower():
            return None
        arch = "multi"
        arm_rx = generalize_asset_regex(arm_asset["name"], version)
        x64_rx = generalize_asset_regex(x64_asset["name"], version)
        combined_rx = f"(?i)({arm_rx.removeprefix('(?i)')}|{x64_rx.removeprefix('(?i)')})"
        install_cfg = {
            "mode": "github-releases",
            "githubRepo": owner_repo,
            "assetRegex": combined_rx,
            "assetRegexByArch": {
                "arm64": arm_rx,
                "x86_64": x64_rx,
            },
        }
        expected_urls = {
            "arm64": arm_asset["browser_download_url"],
            "x86_64": x64_asset["browser_download_url"],
        }
        matched_assets = {"arm64": arm_asset["name"], "x86_64": x64_asset["name"]}
        primary_asset, primary_info = arm_asset, arm_info
    elif "arm64" in inspected_by_slot:
        asset, info = inspected_by_slot["arm64"]
        if "arm64" not in info.arches:
            return None
        arch = "universal" if {"arm64", "x86_64"}.issubset(info.arches) else "arm64"
        install_cfg = {
            "mode": "github-releases",
            "githubRepo": owner_repo,
            "assetRegex": generalize_asset_regex(asset["name"], version),
        }
        expected_urls[arch] = asset["browser_download_url"]
        matched_assets[arch] = asset["name"]
        primary_asset, primary_info = asset, info
    elif "x86_64" in inspected_by_slot:
        asset, info = inspected_by_slot["x86_64"]
        if "x86_64" not in info.arches:
            return None
        arch = "universal" if {"arm64", "x86_64"}.issubset(info.arches) else "x86_64"
        install_cfg = {
            "mode": "github-releases",
            "githubRepo": owner_repo,
            "assetRegex": generalize_asset_regex(asset["name"], version),
        }
        expected_urls[arch] = asset["browser_download_url"]
        matched_assets[arch] = asset["name"]
        primary_asset, primary_info = asset, info
    elif "unlabeled" in inspected_by_slot:
        asset, info = inspected_by_slot["unlabeled"]
        if {"arm64", "x86_64"}.issubset(info.arches):
            arch = "universal"
        elif "arm64" in info.arches:
            arch = "arm64"
        elif "x86_64" in info.arches:
            arch = "x86_64"
        else:
            return None
        install_cfg = {
            "mode": "github-releases",
            "githubRepo": owner_repo,
            "assetRegex": generalize_asset_regex(asset["name"], version),
        }
        expected_urls[arch] = asset["browser_download_url"]
        matched_assets[arch] = asset["name"]
        primary_asset, primary_info = asset, info
    else:
        return None

    # Self-verify that build_registry.py --sync-releases will resolve the exact verified asset(s)
    if not verify_regex_matches_release(arch, install_cfg, release, expected_urls):
        print(f"    [skip] Generated regex failed self-check for {owner_repo}")
        return None

    # 5-dimension duplicate checks against existing apps/*.json
    if (
        app_id.lower() in existing_keys.ids
        or primary_info.bundle_id.lower() in existing_keys.bundle_ids
        or f"github.com/{owner_repo.lower()}" in existing_keys.repos
        or primary_info.app_bundle_name.lower() in existing_keys.app_bundles
        or registry.normalize_name(primary_info.display_name) in existing_keys.names
    ):
        print(f"    [skip] Duplicate detected across 5-way keys for {owner_repo} ({primary_info.bundle_id})")
        return None

    topics = [str(t) for t in (repo_info.get("topics") or []) if isinstance(t, str)]
    category, cat_zh, cat_en, rust_stack, accent_hex = infer_category_and_stack(
        repo_info, topics, primary_info.app_category_uti, rust_pct, langs
    )

    raw_desc = str(repo_info.get("description") or "").strip()
    en_tagline = clean_description(raw_desc, 110) or f"Open-source Rust macOS app ({owner_repo})"
    en_summary = (
        f"Community curated via official GitHub Releases (Rust {rust_pct:.0f}%). "
        + (clean_description(raw_desc, 260) or f"{primary_info.display_name} is an open-source Rust desktop app for macOS.")
    )
    zh_tagline = clean_description(f"开源 Rust 工具：{raw_desc}" if raw_desc else f"开源 Rust macOS 桌面工具 {primary_info.display_name}", 72)
    zh_summary = (
        f"社区收录 · 官方 GitHub Releases 直链（Rust 占比 {rust_pct:.0f}%）。"
        + (clean_description(raw_desc, 240) if raw_desc else f"{primary_info.display_name} 是一款开源 Rust macOS 桌面应用。")
    )

    homepage = str(repo_info.get("homepage") or "").strip()
    if not homepage.startswith("https://"):
        homepage = f"https://github.com/{owner_repo}"

    lic_obj = repo_info.get("license")
    spdx = str(lic_obj.get("spdx_id") or "").strip() if isinstance(lic_obj, dict) else ""
    license_label = spdx if spdx and spdx.upper() != "NOASSERTION" else "Open Source"

    icon_bytes = primary_info.icon_png_bytes
    if icon_bytes:
        icon_url = f"https://raw.githubusercontent.com/MistRipple/misthub-registry/main/icons/{app_id}.png"
    elif repo_icon_url and repo_icon_url.startswith("https://"):
        icon_url = repo_icon_url
    else:
        icon_url = ""

    manifest: dict = {
        "id": app_id,
        "name": primary_info.display_name,
        "author": owner_login,
        "maintainers": ["mistripple"],
        "category": category,
        "trustTier": "community",
        "license": license_label,
        "rustStack": rust_stack,
        "bundleId": primary_info.bundle_id,
        "appBundleName": primary_info.app_bundle_name,
        "minMacOS": primary_info.min_macos,
        "arch": arch,
        "categoryZh": cat_zh,
        "categoryEn": cat_en,
        "taglineZh": zh_tagline,
        "taglineEn": en_tagline,
        "summaryZh": zh_summary,
        "summaryEn": en_summary,
        "residencyZh": "独立桌面 .app，按需启动",
        "residencyEn": "Standalone desktop .app, on-demand launch",
        "accentHex": accent_hex,
        "iconUrl": icon_url,
    }
    if screenshots:
        manifest["screenshots"] = screenshots[:5]
    manifest.update(
        {
            "homepageUrl": homepage,
            "repoUrl": f"https://github.com/{owner_repo}",
            "releasesUrl": f"https://github.com/{owner_repo}/releases/latest",
            "issuesUrl": f"https://github.com/{owner_repo}/issues",
            "caskName": "",
            "fallbackVersion": version,
            "fallbackSizeLabel": format_size_label(int(primary_asset.get("size") or 0)),
            "install": install_cfg,
            "residualPaths": [
                f"Library/Application Support/{primary_info.bundle_id}",
                f"Library/Preferences/{primary_info.bundle_id}.plist",
                f"Library/Caches/{primary_info.bundle_id}",
                f"Library/Saved Application State/{primary_info.bundle_id}.savedState",
            ],
            "auditedScripts": [],
        }
    )

    # Validate generated manifest with the real registry validator (skip only this candidate on failure)
    fake_path = os.path.join(APPS_DIR, f"{app_id}.json")
    try:
        registry.validate_app(dict(manifest), fake_path)
    except SystemExit:
        print(f"    [skip] Generated manifest failed validate_app for {owner_repo}")
        return None

    return DiscoveredCandidate(
        app_id=app_id,
        owner_repo=owner_repo,
        stars=stars,
        rust_pct=rust_pct,
        version=version,
        published_at=published_at,
        signing_authority=primary_info.signing_authority,
        manifest=manifest,
        icon_png_bytes=icon_bytes,
        matched_assets=matched_assets,
        screenshots=screenshots[:5],
    )


def search_candidate_repos(
    *,
    min_stars: int,
    existing_repos: set[str],
    ignored_repos: set[str],
    proposed_repos: set[str],
) -> list[dict]:
    found: dict[str, dict] = {}
    for q_tmpl, sort_by in SEARCH_QUERIES:
        query = q_tmpl.format(min_stars=min_stars)
        url = (
            "https://api.github.com/search/repositories"
            f"?q={urllib.parse.quote(query)}&sort={sort_by}&order=desc&per_page=30"
        )
        data = github_get_json_safe(url)
        if isinstance(data, dict):
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                full_name = str(item.get("full_name") or "").strip()
                if not full_name or "/" not in full_name:
                    continue
                low = full_name.lower()
                if (
                    item.get("archived")
                    or item.get("fork")
                    or item.get("disabled")
                    or int(item.get("stargazers_count") or 0) < min_stars
                ):
                    continue
                if (
                    f"github.com/{low}" in existing_repos
                    or low in ignored_repos
                    or low in proposed_repos
                ):
                    continue
                if low not in found:
                    found[low] = item
        time.sleep(0.8)

    # Prefer repos with explicit macOS/GUI signals + recent push + high star count
    def rank_key(repo: dict) -> tuple[int, int, str]:
        topics = {str(t).lower() for t in (repo.get("topics") or [])}
        gui_bonus = 1 if (topics & {"macos", "macos-app", "desktop", "desktop-app", "tauri", "gpui", "egui", "iced"}) else 0
        stars = int(repo.get("stargazers_count") or 0)
        pushed = str(repo.get("pushed_at") or "")
        return (gui_bonus, stars, pushed)

    return sorted(found.values(), key=rank_key, reverse=True)


def inspect_repo_candidate(
    repo_info: dict,
    *,
    min_rust_pct: float,
    max_release_age_days: int,
    max_asset_bytes: int,
    existing_keys: ExistingKeys,
    proposed_ids: set[str],
) -> DiscoveredCandidate | None:
    owner_repo = str(repo_info["full_name"]).strip()
    repo_name = str(repo_info.get("name") or owner_repo.split("/", 1)[1]).strip()
    stars = int(repo_info.get("stargazers_count") or 0)
    print(f"Checking {owner_repo} (★{stars})...")

    app_id = slugify_app_id(repo_name, existing_keys.ids, proposed_ids)
    if not app_id:
        print(f"  [skip] id unavailable or already used for {repo_name}")
        return None

    ok_rust, rust_pct, langs = check_rust_share(owner_repo, min_rust_pct=min_rust_pct)
    if not ok_rust:
        print(f"  [skip] Rust share {rust_pct:.1f}% < {min_rust_pct:.0f}%")
        return None

    release = github_get_json_safe(f"https://api.github.com/repos/{owner_repo}/releases/latest")
    if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
        print("  [skip] No latest stable GitHub Release")
        return None

    pub_raw = str(release.get("published_at") or release.get("created_at") or "").strip()
    if pub_raw:
        try:
            pub_dt = datetime.datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
            age_days = (datetime.datetime.now(datetime.timezone.utc) - pub_dt).days
            if age_days > max_release_age_days:
                print(f"  [skip] Latest release is {age_days} days old (> {max_release_age_days}d)")
                return None
        except ValueError:
            pass

    picked = select_macos_assets_from_release(
        release, repo_name=repo_name, max_asset_bytes=max_asset_bytes
    )
    if not picked:
        print("  [skip] No macOS .dmg/.zip asset in latest release")
        return None

    # Choose minimal asset slots to download and verify on real macOS
    if "universal" in picked:
        slots_to_probe = ["universal"]
    elif "arm64" in picked and "x86_64" in picked:
        slots_to_probe = ["arm64", "x86_64"]
    elif "arm64" in picked:
        slots_to_probe = ["arm64"]
    elif "x86_64" in picked:
        slots_to_probe = ["x86_64"]
    else:
        slots_to_probe = ["unlabeled"]

    inspected: dict[str, tuple[dict, InspectedApp]] = {}
    for slot in slots_to_probe:
        asset = picked[slot]
        print(f"  -> Inspecting macOS bundle [{slot}]: {asset['name']} ({format_size_label(int(asset.get('size') or 0))})")
        info = download_and_inspect_macos_asset(
            asset["browser_download_url"], asset["name"], max_bytes=max_asset_bytes
        )
        if info is not None:
            inspected[slot] = (asset, info)

    if not inspected:
        return None

    default_branch = str(repo_info.get("default_branch") or "main").strip()
    screenshots = registry.extract_readme_screenshots(owner_repo, default_branch)
    repo_icon = registry.discover_repo_icon_url(owner_repo, default_branch)

    return build_candidate_manifest(
        app_id=app_id,
        repo_info=repo_info,
        release=release,
        rust_pct=rust_pct,
        langs=langs,
        inspected_by_slot=inspected,
        existing_keys=existing_keys,
        screenshots=screenshots,
        repo_icon_url=repo_icon,
    )


def render_pr_body(c: DiscoveredCandidate) -> str:
    m = c.manifest
    assets_md = ", ".join(f"`{k}`: `{v}`" for k, v in c.matched_assets.items())
    pub_day = c.published_at[:10] if c.published_at else "N/A"
    shots_md = ""
    if c.screenshots:
        preview_imgs = "\n".join(f"![screenshot]({url})" for url in c.screenshots[:2])
        shots_md = f"\n### 预览图（自动提取自 README）\n\n{preview_imgs}\n"

    return (
        f"<!-- misthub-discover:{c.owner_repo.lower()} -->\n"
        f"## 每日热门 Rust macOS 工具自动发现候选\n\n"
        f"已在 `macos-15` Runner 完成实包下载、`.app` 结构检查、`Info.plist` 读取、`lipo` 真实架构校验、`codesign --verify --deep --strict --all-architectures` 验证与 5 维查重。\n\n"
        f"| 字段 | 实测结果 |\n"
        f"| --- | --- |\n"
        f"| 仓库 | [{c.owner_repo}](https://github.com/{c.owner_repo}) |\n"
        f"| Stars | ★ {c.stars:,} |\n"
        f"| Rust 占比 | {c.rust_pct:.1f}% |\n"
        f"| 应用名 / 包名 | `{m['name']}` / `{m['appBundleName']}` |\n"
        f"| Bundle ID | `{m['bundleId']}` |\n"
        f"| 实测架构 | `{m['arch']}` |\n"
        f"| 最低 macOS | `{m['minMacOS']}+` |\n"
        f"| 代码签名 | `{c.signing_authority}`（严格校验通过） |\n"
        f"| 最新版本 | `v{c.version}`（{pub_day}） |\n"
        f"| 匹配资产 | {assets_md} |\n"
        f"| 自动分类 / 技术栈 | `{m['category']}` / `{m['rustStack']}` |\n"
        f"| 开源协议 | `{m['license']}` |\n"
        f"{shots_md}\n"
        f"### 审核操作\n"
        f"- **确认上架**：如需润色中文 `taglineZh` / `summaryZh` 可在线编辑 `apps/{c.app_id}.json`，然后直接点击 **Merge**；合并后 `validate-and-build.yml` 将自动构建并发布到所有 MistHub 客户端。\n"
        f"- **拒绝收录**：直接 **Close** 本 PR 即可；自动发现任务会记住已关闭的 `auto-discover` PR，不会再重复推送该仓库（也可手动加入 `ignored_repos.json`）。\n"
    )


def _run_cmd(args: list[str], cwd: str = ROOT) -> None:
    proc = subprocess.run(args, cwd=cwd, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(args)}")


def create_discovery_pr(candidate: DiscoveredCandidate, base_branch: str = "main") -> str:
    branch = f"discover/{candidate.app_id}"
    manifest_rel = os.path.join("apps", f"{candidate.app_id}.json")
    manifest_abs = os.path.join(ROOT, manifest_rel)
    icon_rel = os.path.join("icons", f"{candidate.app_id}.png")
    icon_abs = os.path.join(ROOT, icon_rel)

    _run_cmd(["git", "checkout", "-B", branch, base_branch])
    try:
        with open(manifest_abs, "w", encoding="utf-8") as f:
            json.dump(candidate.manifest, f, ensure_ascii=False, indent=2)
            f.write("\n")
        staged = [manifest_rel]
        if candidate.icon_png_bytes:
            os.makedirs(ICONS_DIR, exist_ok=True)
            with open(icon_abs, "wb") as f:
                f.write(candidate.icon_png_bytes)
            staged.append(icon_rel)

        # Hard validation gate before pushing branch or creating PR
        _run_cmd([sys.executable, os.path.join("scripts", "build_registry.py"), "--check"])
        _run_cmd([sys.executable, os.path.join("scripts", "test_registry.py")])

        _run_cmd(["git", "add", *staged])
        _run_cmd(
            [
                "git",
                "commit",
                "-m",
                f"feat(registry): add {candidate.manifest['name']} ({candidate.owner_repo})",
            ]
        )
        _run_cmd(["git", "push", "-u", "origin", branch, "--force-with-lease"])

        # Ensure auto-discover label exists (best effort)
        subprocess.run(
            [
                "gh",
                "label",
                "create",
                "auto-discover",
                "--color",
                "0E8A16",
                "--description",
                "Automated daily discovery of popular Rust macOS tools",
                "--force",
            ],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        title = f"feat(registry): add {candidate.manifest['name']} ({candidate.owner_repo}, ★{candidate.stars:,})"
        body = render_pr_body(candidate)
        pr_proc = subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                base_branch,
                "--head",
                branch,
                "--title",
                title,
                "--label",
                "auto-discover",
                "--body",
                body,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        if pr_proc.returncode != 0:
            raise RuntimeError(f"gh pr create failed: {pr_proc.stderr.strip()}")
        pr_url = pr_proc.stdout.strip()
        print(f"  [OK] Opened PR: {pr_url}")
        return pr_url
    finally:
        # Always restore clean base branch for the next candidate
        subprocess.run(["git", "checkout", base_branch], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "reset", "--hard", base_branch], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["git", "clean", "-fd", "apps", "icons"], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    parser = argparse.ArgumentParser(description="Discover popular Rust macOS apps on GitHub for MistHub.")
    parser.add_argument("--min-stars", type=int, default=DEFAULT_MIN_STARS)
    parser.add_argument("--min-rust-pct", type=float, default=DEFAULT_MIN_RUST_PCT)
    parser.add_argument("--max-release-age-days", type=int, default=DEFAULT_MAX_RELEASE_AGE_DAYS)
    parser.add_argument("--max-candidates", type=int, default=DEFAULT_MAX_CANDIDATES)
    parser.add_argument("--max-asset-mb", type=int, default=DEFAULT_MAX_ASSET_MB)
    parser.add_argument("--discover-repo", default=DEFAULT_DISCOVER_REPO)
    parser.add_argument("--max-probe", type=int, default=40, help="Max search candidates to inspect per run")
    parser.add_argument("--create-prs", action="store_true", help="Create one GitHub PR per discovered app")
    parser.add_argument("--dry-run", action="store_true", help="Print discovered manifests without opening PRs")
    args = parser.parse_args()

    existing_keys = load_existing_registry_keys()
    ignored_repos = load_ignored_repos()
    proposed_repos, proposed_ids = fetch_previously_proposed_repos(args.discover_repo)

    print(
        f"Loaded {len(existing_keys.ids)} listed apps, {len(ignored_repos)} ignored repos, "
        f"{len(proposed_repos)} previously proposed repos (open+closed discovery PRs)."
    )

    repos = search_candidate_repos(
        min_stars=args.min_stars,
        existing_repos=existing_keys.repos,
        ignored_repos=ignored_repos,
        proposed_repos=proposed_repos,
    )
    print(f"Found {len(repos)} search candidates (>= {args.min_stars} stars); inspecting up to {args.max_probe}...")

    discovered: list[DiscoveredCandidate] = []
    max_bytes = args.max_asset_mb * 1024 * 1024
    for repo_info in repos[: args.max_probe]:
        if len(discovered) >= args.max_candidates:
            break
        cand = inspect_repo_candidate(
            repo_info,
            min_rust_pct=args.min_rust_pct,
            max_release_age_days=args.max_release_age_days,
            max_asset_bytes=max_bytes,
            existing_keys=existing_keys,
            proposed_ids=proposed_ids,
        )
        if cand is not None:
            discovered.append(cand)
            # Update in-memory keys so two candidates in the same run cannot collide
            existing_keys.ids.add(cand.app_id.lower())
            existing_keys.bundle_ids.add(cand.manifest["bundleId"].lower())
            existing_keys.repos.add(f"github.com/{cand.owner_repo.lower()}")
            existing_keys.app_bundles.add(cand.manifest["appBundleName"].lower())
            existing_keys.names.add(registry.normalize_name(cand.manifest["name"]))

    print(f"\nDiscovery finished: {len(discovered)} verified candidate(s).")
    for cand in discovered:
        print(
            f"  - {cand.app_id} ({cand.owner_repo}, ★{cand.stars:,}, Rust {cand.rust_pct:.1f}%, "
            f"arch={cand.manifest['arch']}, bundleId={cand.manifest['bundleId']}, sign={cand.signing_authority})"
        )
        if args.dry_run and not args.create_prs:
            print(json.dumps(cand.manifest, ensure_ascii=False, indent=2))

    if args.create_prs and not args.dry_run:
        created_urls: list[str] = []
        for cand in discovered:
            try:
                created_urls.append(create_discovery_pr(cand))
            except Exception as exc:
                print(f"  [error] Failed to open PR for {cand.owner_repo}: {exc}", file=sys.stderr)
        print(f"Opened {len(created_urls)} PR(s).")


if __name__ == "__main__":
    main()
