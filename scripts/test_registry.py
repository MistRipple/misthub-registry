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


if __name__ == "__main__":
    unittest.main()
