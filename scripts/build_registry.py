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
import argparse
import datetime
import glob
import hashlib
import json
import os
import re
import sys
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APPS_DIR = os.path.join(ROOT, "apps")
OUT_PATH = os.path.join(ROOT, "registry.json")

ALLOWED_CATEGORIES = {"system", "media", "developer"}
ALLOWED_TIERS = {"official", "community"}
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

    residuals = data.get("residualPaths", [])
    if not isinstance(residuals, list):
        fail(f"{file_path}: residualPaths must be an array")
    for rp in residuals:
        if not isinstance(rp, str) or not rp.startswith("Library/") or ".." in rp or rp.startswith("/"):
            fail(f"{file_path}: invalid residualPath '{rp}' (must start with 'Library/' without '..')")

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

    # Optional declarative capabilities (zero-script native actions handled safely by MistHub)
    raw_caps = data.get("capabilities", {})
    if raw_caps is None:
        raw_caps = {}
    if not isinstance(raw_caps, dict):
        fail(f"{file_path}: capabilities must be an object")
    allowed_cap_keys = {
        "launchAgentLabel",
        "finderSyncExtensionId",
        "finderSyncAppexName",
        "defaultMediaRoles",
    }
    for k in raw_caps:
        if k not in allowed_cap_keys:
            fail(f"{file_path}: unknown capabilities key '{k}'")
    if "launchAgentLabel" in raw_caps and raw_caps["launchAgentLabel"]:
        if not BUNDLE_ID_RE.match(str(raw_caps["launchAgentLabel"])):
            fail(f"{file_path}: invalid capabilities.launchAgentLabel")
    if "finderSyncExtensionId" in raw_caps and raw_caps["finderSyncExtensionId"]:
        if not BUNDLE_ID_RE.match(str(raw_caps["finderSyncExtensionId"])):
            fail(f"{file_path}: invalid capabilities.finderSyncExtensionId")
    if "finderSyncAppexName" in raw_caps and raw_caps["finderSyncAppexName"]:
        appex = str(raw_caps["finderSyncAppexName"])
        if not appex.endswith(".appex") or "/" in appex or ".." in appex:
            fail(f"{file_path}: invalid capabilities.finderSyncAppexName '{appex}'")
    if "defaultMediaRoles" in raw_caps and raw_caps["defaultMediaRoles"] is not None:
        roles = raw_caps["defaultMediaRoles"]
        if not isinstance(roles, list) or not all(r in {"image", "video"} for r in roles):
            fail(f"{file_path}: capabilities.defaultMediaRoles must only contain 'image' or 'video'")
    data["capabilities"] = raw_caps

    # Optional audited helper scripts (MUST live inside app-scripts/<id>/*.sh, manually reviewed, SHA-256 pinned)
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

        digest = hashlib.sha256(raw_bytes).hexdigest()
        resolved_scripts.append(
            {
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
        )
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


def download_and_sha256(url: str, max_bytes: int = 120 * 1024 * 1024) -> tuple[str, int]:
    req = urllib.request.Request(url, headers={"User-Agent": "misthub-registry-sync/1.0"})
    h = hashlib.sha256()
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
    return h.hexdigest(), total


def load_previous_resolved() -> dict[str, dict]:
    if not os.path.isfile(OUT_PATH):
        return {}
    try:
        with open(OUT_PATH, "r", encoding="utf-8") as f:
            prev = json.load(f)
        out = {}
        for item in prev.get("apps", []):
            inst = item.get("install", {})
            if isinstance(inst.get("resolved"), dict) and isinstance(item.get("id"), str):
                out[item["id"]] = inst["resolved"]
        return out
    except Exception:
        return {}


def sync_github_release_entry(app: dict, prev_resolved: dict | None) -> dict:
    inst = app["install"]
    repo = inst["githubRepo"].strip()
    regex = re.compile(inst["assetRegex"])
    rel = github_api_get_json(f"https://api.github.com/repos/{repo}/releases/latest")
    tag = str(rel.get("tag_name", "")).strip()
    version = tag.lstrip("vV")
    if not version:
        raise RuntimeError(f"{repo}: latest release missing tag_name")

    matched = None
    for asset in rel.get("assets", []):
        name = str(asset.get("name", ""))
        url = str(asset.get("browser_download_url", ""))
        lower = name.lower()
        if (lower.endswith(".dmg") or lower.endswith(".zip")) and regex.search(name):
            matched = (name, url, int(asset.get("size", 0) or 0))
            break

    if not matched:
        raise RuntimeError(f"{repo} ({tag}): no .dmg/.zip asset matched regex {inst['assetRegex']!r}")

    _, dl_url, api_size = matched
    notes = str(rel.get("body", "") or "").strip()[:1500]

    # Reuse previously computed SHA-256 if version & download URL did not change
    if (
        prev_resolved
        and prev_resolved.get("version") == version
        and prev_resolved.get("downloadUrl") == dl_url
        and isinstance(prev_resolved.get("sha256"), str)
        and HEX64_RE.match(prev_resolved["sha256"])
    ):
        sha = prev_resolved["sha256"]
        size_bytes = prev_resolved.get("sizeBytes") or api_size
    else:
        print(f"  -> Hashing new release {app['id']} v{version} from {dl_url}...")
        sha, size_bytes = download_and_sha256(dl_url)

    return {
        "version": version,
        "downloadUrl": dl_url,
        "sha256": sha,
        "sizeBytes": size_bytes,
        "notes": notes,
        "syncedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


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

    prev_resolved_map = load_previous_resolved()
    for app in apps:
        inst = app["install"]
        if inst.get("mode") == "github-releases":
            prev = prev_resolved_map.get(app["id"])
            if args.sync_releases:
                try:
                    resolved = sync_github_release_entry(app, prev)
                    inst["resolved"] = resolved
                    app["fallbackVersion"] = resolved["version"]
                except Exception as exc:
                    print(f"WARN: sync failed for {app['id']}: {exc}", file=sys.stderr)
                    if prev:
                        inst["resolved"] = prev
            elif prev:
                inst["resolved"] = prev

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
