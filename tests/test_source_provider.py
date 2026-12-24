import os
import tempfile
import unittest

from tokensafe.source_provider import HybridSourceProvider, sha256_text


class TestSourceProvider(unittest.TestCase):
    def test_fresh_drifted_as_built_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "mod.py")
            orig = "def greet():\n    return 'hi'\n"
            with open(p, "w", encoding="utf-8") as f:
                f.write(orig)

            prov = HybridSourceProvider(tmp)
            fresh = prov.resolve("mod.py", sha256_text(orig))
            self.assertEqual(fresh.freshness, "fresh")
            self.assertTrue(fresh.from_disk)
            self.assertTrue(fresh.ranges_trustworthy)
            self.assertEqual(fresh.banner, "")

            # Drift file relative to indexed hash
            with open(p, "w", encoding="utf-8") as f:
                f.write("def greet():\n    return 'bye'\n")
            drifted = HybridSourceProvider(tmp).resolve("mod.py", sha256_text(orig))
            self.assertEqual(drifted.freshness, "drifted")
            self.assertTrue(drifted.from_disk)
            self.assertFalse(drifted.ranges_trustworthy)
            self.assertIn("changed on disk", drifted.banner)

            # Remote as-built without local checkout
            as_built = HybridSourceProvider(tmp, remote_bodies={"remote.py": "x = 1\n"}).resolve("remote.py", "")
            self.assertEqual(as_built.freshness, "as-built")
            self.assertFalse(as_built.from_disk)
            self.assertTrue(as_built.ranges_trustworthy)

            # Missing everywhere
            miss = HybridSourceProvider(tmp).resolve("nope.py", "")
            self.assertEqual(miss.freshness, "missing")
            self.assertFalse(miss.ranges_trustworthy)


if __name__ == "__main__":
    unittest.main()
