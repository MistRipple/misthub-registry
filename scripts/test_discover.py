import json
import os
import tempfile
import unittest
from unittest.mock import patch

import build_registry as registry
import discover_rust_apps as discover


class DiscoverTests(unittest.TestCase):
    def test_rust_share_threshold(self):
        ok, pct, _ = discover.evaluate_rust_share({"Rust": 600, "TypeScript": 400}, min_rust_pct=50.0)
        self.assertTrue(ok)
        self.assertEqual(pct, 60.0)

        ok_low, pct_low, _ = discover.evaluate_rust_share({"Rust": 499, "TypeScript": 501}, min_rust_pct=50.0)
        self.assertFalse(ok_low)
        self.assertLess(pct_low, 50.0)

        ok_empty, _, _ = discover.evaluate_rust_share({}, min_rust_pct=50.0)
        self.assertFalse(ok_empty)

    def test_macos_asset_filtering_and_grouping(self):
        base = "https://github.com/acme/tool/releases/download/v1.2.3/"
        assets = [
            {"name": "tool-1.2.3-x86_64-unknown-linux-gnu.tar.gz", "size": 1000, "browser_download_url": base + "tool-1.2.3-x86_64-unknown-linux-gnu.tar.gz"},
            {"name": "tool-1.2.3-windows-x64.zip", "size": 1000, "browser_download_url": base + "tool-1.2.3-windows-x64.zip"},
            {"name": "tool_1.2.3_aarch64.app.tar.gz", "size": 1000, "browser_download_url": base + "tool_1.2.3_aarch64.app.tar.gz"},
            {"name": "Tool_1.2.3_aarch64.dmg", "size": 25_000_000, "browser_download_url": base + "Tool_1.2.3_aarch64.dmg"},
            {"name": "Tool_1.2.3_x64.dmg", "size": 26_000_000, "browser_download_url": base + "Tool_1.2.3_x64.dmg"},
            {"name": "Tool_1.2.3_aarch64.zip", "size": 24_000_000, "browser_download_url": base + "Tool_1.2.3_aarch64.zip"},
        ]
        picked = discover.select_macos_assets_from_release({"assets": assets})
        self.assertEqual(set(picked.keys()), {"arm64", "x86_64"})
        self.assertEqual(picked["arm64"]["name"], "Tool_1.2.3_aarch64.dmg")
        self.assertEqual(picked["x86_64"]["name"], "Tool_1.2.3_x64.dmg")

        self.assertFalse(discover.is_macos_release_asset("App-1.0.0-win64.zip"))
        self.assertFalse(discover.is_macos_release_asset("App-1.0.0-linux-x86_64.zip"))
        self.assertFalse(discover.is_macos_release_asset("App-1.0.0-macos.dmg.sig"))
        self.assertTrue(discover.is_macos_release_asset("App-1.0.0.dmg"))
        self.assertTrue(discover.is_macos_release_asset("App-1.0.0-universal.zip"))

        # Grab-bag sample DMGs unrelated to repo name (e.g. website wrapper showcase) are rejected
        grab_bag = [
            {"name": "Grok.dmg", "size": 10_000_000, "browser_download_url": base + "Grok.dmg"},
            {"name": "Notion.dmg", "size": 10_000_000, "browser_download_url": base + "Notion.dmg"},
            {"name": "ChatGPT.dmg", "size": 10_000_000, "browser_download_url": base + "ChatGPT.dmg"},
        ]
        self.assertEqual(discover.select_macos_assets_from_release({"assets": grab_bag}, repo_name="Pake"), {})

    def test_generalize_asset_regex_and_build_multi_manifest(self):
        base = "https://github.com/acme/rustpad/releases/download/v2.4.1/"
        arm_asset = {
            "name": "RustPad_2.4.1_aarch64.dmg",
            "size": 42_000_000,
            "browser_download_url": base + "RustPad_2.4.1_aarch64.dmg",
        }
        x64_asset = {
            "name": "RustPad_2.4.1_x64.dmg",
            "size": 44_000_000,
            "browser_download_url": base + "RustPad_2.4.1_x64.dmg",
        }
        release = {
            "tag_name": "v2.4.1",
            "published_at": "2026-12-28T10:00:00Z",
            "assets": [arm_asset, x64_asset],
        }
        repo_info = {
            "full_name": "acme/rustpad",
            "name": "rustpad",
            "owner": {"login": "acme"},
            "stargazers_count": 3200,
            "description": "Fast GPUI code editor written in Rust",
            "homepage": "https://rustpad.example",
            "topics": ["rust", "macos", "gpui", "editor"],
            "license": {"spdx_id": "MIT"},
        }
        arm_info = discover.InspectedApp(
            bundle_id="dev.acme.rustpad",
            app_bundle_name="RustPad.app",
            display_name="RustPad",
            min_macos="13.0",
            arches={"arm64"},
            app_category_uti="public.app-category.developer-tools",
            signing_authority="Developer ID Application: Acme Inc.",
            icon_png_bytes=b"\x89PNG\r\n\x1a\n" + b"0" * 128,
        )
        x64_info = discover.InspectedApp(
            bundle_id="dev.acme.rustpad",
            app_bundle_name="RustPad.app",
            display_name="RustPad",
            min_macos="13.0",
            arches={"x86_64"},
            app_category_uti="public.app-category.developer-tools",
            signing_authority="Developer ID Application: Acme Inc.",
            icon_png_bytes=None,
        )

        cand = discover.build_candidate_manifest(
            app_id="rustpad",
            repo_info=repo_info,
            release=release,
            rust_pct=94.2,
            langs={"Rust": 942, "Shell": 58},
            inspected_by_slot={"arm64": (arm_asset, arm_info), "x86_64": (x64_asset, x64_info)},
            existing_keys=discover.ExistingKeys(),
            screenshots=["https://raw.githubusercontent.com/acme/rustpad/main/shot.png"],
            repo_icon_url=None,
        )
        self.assertIsNotNone(cand)
        assert cand is not None
        m = cand.manifest
        self.assertEqual(m["arch"], "multi")
        self.assertEqual(m["category"], "developer")
        self.assertEqual(m["rustStack"], "Rust · GPUI · Metal")
        self.assertIn("assetRegexByArch", m["install"])

        # Verify regex also matches a future release v3.0.0 cleanly
        future_base = "https://github.com/acme/rustpad/releases/download/v3.0.0/"
        future_rel = {
            "tag_name": "v3.0.0",
            "assets": [
                {"name": "RustPad_3.0.0_aarch64.dmg", "browser_download_url": future_base + "RustPad_3.0.0_aarch64.dmg"},
                {"name": "RustPad_3.0.0_x64.dmg", "browser_download_url": future_base + "RustPad_3.0.0_x64.dmg"},
            ],
        }
        self.assertTrue(
            discover.verify_regex_matches_release(
                "multi",
                m["install"],
                future_rel,
                {
                    "arm64": future_base + "RustPad_3.0.0_aarch64.dmg",
                    "x86_64": future_base + "RustPad_3.0.0_x64.dmg",
                },
            )
        )

        # Duplicate bundleId must be rejected
        dup_keys = discover.ExistingKeys(bundle_ids={"dev.acme.rustpad"})
        dup = discover.build_candidate_manifest(
            app_id="rustpad",
            repo_info=repo_info,
            release=release,
            rust_pct=94.2,
            langs={"Rust": 942},
            inspected_by_slot={"arm64": (arm_asset, arm_info), "x86_64": (x64_asset, x64_info)},
            existing_keys=dup_keys,
            screenshots=[],
            repo_icon_url=None,
        )
        self.assertIsNone(dup)

    def test_pr_marker_dedup_remembers_closed_prs(self):
        pulls = [
            {
                "state": "closed",
                "head": {"ref": "discover/foo"},
                "labels": [{"name": "auto-discover"}],
                "body": "<!-- misthub-discover:Owner/FooApp -->\nhello",
            },
            {
                "state": "open",
                "head": {"ref": "human-pr"},
                "labels": [],
                "body": "unrelated PR",
            },
        ]
        with patch.object(discover, "github_get_json_safe", return_value=pulls):
            repos, ids = discover.fetch_previously_proposed_repos("MistRipple/misthub-registry")
        self.assertEqual(repos, {"owner/fooapp"})
        self.assertEqual(ids, {"foo"})

    def test_ignored_repos_loader(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump({"ignoredRepos": ["https://github.com/Foo/Bar/", "baz/qux"]}, tf)
            path = tf.name
        try:
            ignored = discover.load_ignored_repos(path)
            self.assertEqual(ignored, {"foo/bar", "baz/qux"})
        finally:
            os.unlink(path)

    def test_find_single_app_bundle_rejects_symlinks_and_multi_apps(self):
        with tempfile.TemporaryDirectory() as td:
            app_a = os.path.join(td, "Alpha.app")
            os.makedirs(app_a)
            os.symlink(app_a, os.path.join(td, "Link.app"))
            self.assertEqual(discover.find_single_app_bundle(td), app_a)

            os.makedirs(os.path.join(td, "Beta.app"))
            self.assertIsNone(discover.find_single_app_bundle(td))

    def test_render_pr_body_includes_marker(self):
        cand = discover.DiscoveredCandidate(
            app_id="demo",
            owner_repo="Acme/Demo",
            stars=1500,
            rust_pct=82.5,
            version="1.0.0",
            published_at="2026-12-28T00:00:00Z",
            signing_authority="Developer ID Application: Acme",
            manifest={
                "name": "Demo",
                "appBundleName": "Demo.app",
                "bundleId": "com.acme.demo",
                "arch": "universal",
                "minMacOS": "13.0",
                "category": "system",
                "rustStack": "Rust · Tauri",
                "license": "MIT",
            },
            icon_png_bytes=None,
            matched_assets={"universal": "Demo-1.0.0-universal.dmg"},
            screenshots=[],
        )
        body = discover.render_pr_body(cand)
        self.assertIn("<!-- misthub-discover:acme/demo -->", body)
        self.assertIn("com.acme.demo", body)


if __name__ == "__main__":
    unittest.main()
