import unittest
from unittest.mock import patch
import build_registry as registry


class Releases(unittest.TestCase):
    def setUp(self):
        self.app = {
            "id": "editor", "bundleId": "org.example.editor", "arch": "universal",
            "install": {"mode": "github-releases", "assetRegex": r"(?i)\.zip$",
                        "githubRepo": "example/editor"},
        }
        self.base = "https://github.com/example/editor/releases/download/v1/"
        self.archive = {"name": "Editor-universal.zip", "id": 10, "size": 5,
                        "browser_download_url": self.base + "Editor-universal.zip"}
        self.cached = {"version": "1", "sha256": "b" * 64, "assetId": 10,
                       "downloadUrl": self.archive["browser_download_url"], "sizeBytes": 5}

    def test_cpu_ranking(self):
        for name in ("Example-x86_64.zip", "Example-x64.zip", "Example (Intel).zip"):
            self.assertLess(registry.asset_rank(name, "arm64"), 0)
            self.assertGreater(registry.asset_rank(name, "x86_64"), 0)
        self.assertLess(registry.asset_rank("Editor-aarch64.zip", "universal"), 0)
        self.assertLess(registry.asset_rank("Editor-arm64-x64.zip", "arm64"), 0)
        self.assertGreater(registry.asset_rank("Editor-universal2.zip", "x86_64"), 0)
        self.assertGreater(registry.asset_rank("Sniffnet_macOS_AppleSilicon.dmg", "arm64"), 0)
        self.assertLess(registry.asset_rank("Sniffnet_macOS_AppleSilicon.dmg", "x86_64"), 0)

    def test_cache_requires_matching_policy_and_download(self):
        def previous(entry):
            return dict(self.app, install=dict(self.app["install"], resolved=entry))
        valid = previous(self.cached)
        self.assertEqual(registry.eligible_cache(self.app, valid), self.cached)
        self.assertIsNone(registry.eligible_cache(self.app, dict(valid, arch="arm64")))
        for url in (self.base + "Editor-arm64.zip", "https://example.org/Editor-universal.zip",
                    self.base + "Editor%20%28Intel%29.zip"):
            stale = previous(dict(self.cached, downloadUrl=url))
            self.assertIsNone(registry.eligible_cache(self.app, stale))

    def test_first_asset_does_not_win(self):
        assets = [{"name": name, "browser_download_url": self.base + name} for name in
                  ("Example-arm64.zip", "Example-x86_64.zip", "Example-universal.zip")]
        for order in (assets, list(reversed(assets))):
            release = {"assets": order, "tag_name": "v1"}
            with patch.object(registry, "github_api_get_json", return_value=release), \
                    patch.object(registry, "download_and_sha256", return_value=("a" * 64, 5)):
                resolved = registry.sync_github_release_entry(self.app, None)
                self.assertEqual(resolved["downloadUrl"], self.base + "Example-universal.zip")

    def test_replaced_upload_invalidates_hash_even_at_same_url(self):
        for new_id, count in ((10, 0), (11, 1)):
            release = {"assets": [dict(self.archive, id=new_id)], "tag_name": "v1"}
            with patch.object(registry, "github_api_get_json", return_value=release), \
                    patch.object(registry, "download_and_sha256", return_value=("a" * 64, 5)) as hash_file:
                doc = registry.sync_github_release_entry(self.app, self.cached)
                self.assertEqual(hash_file.call_count, count)
                self.assertEqual(doc["sha256"], ("a" if count else "b") * 64)

    def test_multi_arch_resolves_split_assets_and_partial_arch_release(self):
        multi_app = {
            "id": "zed-like", "bundleId": "dev.example.zed", "arch": "multi",
            "install": {
                "mode": "github-releases",
                "assetRegex": r"(?i)^Zed-(aarch64|x86_64)\.dmg$",
                "githubRepo": "example/zed",
            },
        }
        base = "https://github.com/example/zed/releases/download/v1.33.0/"
        arm_asset = {"name": "Zed-aarch64.dmg", "id": 101, "size": 90,
                     "browser_download_url": base + "Zed-aarch64.dmg"}
        x64_asset = {"name": "Zed-x86_64.dmg", "id": 102, "size": 100,
                     "browser_download_url": base + "Zed-x86_64.dmg"}
        release = {"tag_name": "v1.33.0", "assets": [arm_asset, x64_asset]}

        def fake_hash(url, expected_bundle_id=None):
            return ("1" * 64, 90) if "aarch64" in url else ("2" * 64, 100)

        with patch.object(registry, "github_api_get_json", return_value=release), \
                patch.object(registry, "download_and_sha256", side_effect=fake_hash) as hash_file:
            resolved = registry.sync_github_release_entry(multi_app, None)
            self.assertEqual(set(resolved.keys()), {"arm64", "x86_64"})
            self.assertEqual(resolved["arm64"]["downloadUrl"], base + "Zed-aarch64.dmg")
            self.assertEqual(resolved["x86_64"]["downloadUrl"], base + "Zed-x86_64.dmg")
            self.assertEqual(hash_file.call_count, 2)

        # Cache reuse when neither upload changed
        prev_doc = dict(multi_app, install=dict(multi_app["install"], resolvedByArch=resolved))
        cached = registry.eligible_cache(multi_app, prev_doc)
        self.assertEqual(set(cached.keys()), {"arm64", "x86_64"})
        with patch.object(registry, "github_api_get_json", return_value=release), \
                patch.object(registry, "download_and_sha256", side_effect=fake_hash) as hash_file:
            again = registry.sync_github_release_entry(multi_app, cached)
            self.assertEqual(hash_file.call_count, 0)
            self.assertEqual(again["arm64"]["sha256"], "1" * 64)

        # Arm64-only release under arch=multi emits only arm64 (Intel client disables install)
        arm_only = {"tag_name": "v1.34.0", "assets": [arm_asset]}
        with patch.object(registry, "github_api_get_json", return_value=arm_only), \
                patch.object(registry, "download_and_sha256", return_value=("3" * 64, 90)):
            partial = registry.sync_github_release_entry(multi_app, None)
            self.assertEqual(list(partial.keys()), ["arm64"])


if __name__ == "__main__":
    unittest.main()
