try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import json
import os
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestPluginManifests(unittest.TestCase):
    def test_all_plugin_manifests_valid_and_version_synced(self):
        with open(os.path.join(PROJECT_ROOT, "package.json"), "r", encoding="utf-8") as f:
            pkg_version = json.load(f)["version"]

        manifests = [
            ".claude-plugin/plugin.json",
            ".claude-plugin/marketplace.json",
            ".codex-plugin/plugin.json",
            ".agents/plugins/marketplace.json",
        ]
        for rel in manifests:
            path = os.path.join(PROJECT_ROOT, rel)
            self.assertTrue(os.path.isfile(path), f"missing manifest {rel}")
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "version" in data:
                self.assertEqual(data["version"], pkg_version, f"version drift in {rel}")
            elif "plugins" in data and data["plugins"]:
                self.assertEqual(data["plugins"][0]["version"], pkg_version, f"version drift in {rel}")


if __name__ == "__main__":
    unittest.main()
