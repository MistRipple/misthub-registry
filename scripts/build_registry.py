#!/usr/bin/env python3
"""
Validates all manifests under apps/*.json (excluding _template.json) and builds
a deterministic registry.json consumed directly by MistHub and qulangya.com.
"""
import argparse
import datetime
import glob
import json
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APPS_DIR = os.path.join(ROOT, "apps")
OUT_PATH = os.path.join(ROOT, "registry.json")

ALLOWED_CATEGORIES = {"system", "media", "developer"}
ALLOWED_TIERS = {"official", "community"}
ALLOWED_MODES = {"ed25519-manifest", "verified-archive"}
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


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

    return data


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Validate only without failing on timestamp diffs")
    args = parser.parse_args()

    files = sorted(glob.glob(os.path.join(APPS_DIR, "*.json")))
    apps = []
    seen_ids = set()
    seen_bundle_ids = set()

    for fp in files:
        if os.path.basename(fp).startswith("_"):
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            fail(f"{fp}: invalid JSON ({exc})")

        validated = validate_app(data, fp)
        if validated["id"] in seen_ids:
            fail(f"Duplicate app id: {validated['id']}")
        if validated["bundleId"] in seen_bundle_ids:
            fail(f"Duplicate bundleId: {validated['bundleId']}")
        seen_ids.add(validated["id"])
        seen_bundle_ids.add(validated["bundleId"])
        apps.append(validated)

    # Official curated apps first, then alphabetical by id
    apps.sort(key=lambda a: (0 if a["trustTier"] == "official" else 1, a["id"]))

    if args.check:
        print(f"OK: validated {len(apps)} app manifest(s).")
        return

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
