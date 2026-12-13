"""tsconfig alias resolution: package `extends` and multi-star `paths`.

Both used to fail quietly, which is the bad kind of failure: the alias exists,
the build honours it, and the graph just does not link the files. These cases
pin the two shapes that were dropped — `extends` naming an npm package, and a
`paths` pattern with more than one star.
"""

import json
import os
import tempfile
import unittest

from tokensafe.graph_engine import _TsPathResolver


class TsconfigFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def write(self, rel_path, content):
        path = os.path.join(self.root, rel_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(content, str):
                handle.write(content)
            else:
                json.dump(content, handle)
        return path

    def bases(self, rel_dir, spec):
        return _TsPathResolver(self.root).bases(rel_dir, spec)


class TestPackageExtends(TsconfigFixture):
    def test_extends_a_scoped_package_config(self):
        self.write(
            "node_modules/@tsconfig/node20/tsconfig.json",
            {"compilerOptions": {"baseUrl": ".", "paths": {"~/*": ["src/*"]}}},
        )
        self.write("tsconfig.json", {"extends": "@tsconfig/node20/tsconfig.json"})
        self.write("src/thing.ts", "")
        self.assertEqual(self.bases("", "~/thing"), ["src/thing"])

    def test_extends_a_package_without_a_path(self):
        # `extends: "shared-tsconfig"` means <pkg>/tsconfig.json, not <pkg>.json.
        self.write(
            "node_modules/shared-tsconfig/tsconfig.json",
            {"compilerOptions": {"baseUrl": ".", "paths": {"#/*": ["lib/*"]}}},
        )
        self.write("tsconfig.json", {"extends": "shared-tsconfig"})
        self.write("lib/util.ts", "")
        self.assertEqual(self.bases("", "#/util"), ["lib/util"])

    def test_extends_reaches_a_hoisted_root_node_modules(self):
        # Monorepo layout: packages/app/tsconfig.json, toolchain in the root.
        self.write(
            "node_modules/@org/ts/tsconfig.json",
            {"compilerOptions": {"baseUrl": ".", "paths": {"@u/*": ["packages/ui/*"]}}},
        )
        self.write("packages/app/tsconfig.json", {"extends": "@org/ts/tsconfig.json"})
        self.write("packages/ui/Button.ts", "")
        self.assertEqual(self.bases("packages/app", "@u/Button"), ["packages/ui/Button"])

    def test_missing_package_is_not_an_error(self):
        self.write("tsconfig.json", {"extends": "@tsconfig/absent/tsconfig.json"})
        self.assertEqual(self.bases("", "@/thing"), [])

    def test_relative_extends_still_wins_over_package_lookup(self):
        self.write("configs/base.json", {"compilerOptions": {"baseUrl": "..", "paths": {"@/*": ["src/*"]}}})
        self.write("tsconfig.json", {"extends": "./configs/base.json"})
        self.write("src/a.ts", "")
        self.assertEqual(self.bases("", "@/a"), ["src/a"])


class TestMultiStarPaths(TsconfigFixture):
    def test_pattern_with_two_stars_resolves(self):
        self.write(
            "tsconfig.json",
            {"compilerOptions": {"baseUrl": ".", "paths": {"@app/*/ui/*": ["src/*/ui/*"]}}},
        )
        self.write("src/orders/ui/Card.ts", "")
        self.assertEqual(self.bases("", "@app/orders/ui/Card"), ["src/orders/ui/Card"])

    def test_pattern_with_three_stars_resolves(self):
        self.write(
            "tsconfig.json",
            {"compilerOptions": {"baseUrl": ".", "paths": {"@/*/x/*/y/*": ["src/*/*/*/z"]}}},
        )
        self.write("src/a/b/c/z.ts", "")
        self.assertEqual(self.bases("", "@/a/x/b/y/c"), ["src/a/b/c/z"])

    def test_single_star_behaviour_is_unchanged(self):
        self.write("tsconfig.json", {"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}})
        self.write("src/deep/file.ts", "")
        self.assertEqual(self.bases("", "@/deep/file"), ["src/deep/file"])

    def test_exact_pattern_beats_a_star_pattern(self):
        self.write(
            "tsconfig.json",
            {
                "compilerOptions": {
                    "baseUrl": ".",
                    "paths": {"@/*": ["src/*"], "@/config": ["config/index"]},
                }
            },
        )
        self.write("config/index.ts", "")
        self.assertEqual(self.bases("", "@/config"), ["config/index"])

    def test_multi_star_pattern_that_does_not_match_is_skipped(self):
        # No baseUrl, so the fallback that offers the specifier itself stays out
        # of the answer: this asserts what the pattern contributed, which is
        # nothing, rather than a path stitched together from a partial match.
        self.write(
            "tsconfig.json",
            {"compilerOptions": {"paths": {"@x/*/ui/*": ["src/*"]}}},
        )
        self.assertEqual(self.bases("", "@x/orders"), [])
        self.assertEqual(self.bases("", "@x/orders/ui/Card"), ["src/orders"])


class TestMatchPathPattern(unittest.TestCase):
    def test_no_star_is_an_exact_match(self):
        self.assertEqual(_TsPathResolver._match_path_pattern("plain", "plain"), [])
        self.assertIsNone(_TsPathResolver._match_path_pattern("plain", "plainer"))

    def test_single_star_captures_the_middle(self):
        self.assertEqual(_TsPathResolver._match_path_pattern("@/*", "@/a/b"), ["a/b"])
        self.assertEqual(_TsPathResolver._match_path_pattern("*.css", "a/b.css"), ["a/b"])

    def test_two_stars_capture_in_order(self):
        self.assertEqual(
            _TsPathResolver._match_path_pattern("@app/*/ui/*", "@app/orders/ui/Card"),
            ["orders", "Card"],
        )

    def test_trailing_star_may_be_empty(self):
        self.assertEqual(_TsPathResolver._match_path_pattern("@/*", "@/"), [""])

    def test_suffix_that_does_not_match_is_rejected(self):
        self.assertIsNone(_TsPathResolver._match_path_pattern("@/*/ui/*", "@x/orders/api/Card"))

    def test_apply_stars_fills_positionally(self):
        self.assertEqual(_TsPathResolver._apply_stars("src/*/ui/*", ["a", "b"]), "src/a/ui/b")
        self.assertEqual(_TsPathResolver._apply_stars("src/fixed", ["a"]), "src/fixed")
        # More stars than captures leaves the extras empty rather than a literal star.
        self.assertEqual(_TsPathResolver._apply_stars("src/*/*", ["a"]), "src/a/")
        # Fewer stars than captures reuses the first, as a single-star target does.
        self.assertEqual(_TsPathResolver._apply_stars("src/*", ["a", "b"]), "src/a")


if __name__ == "__main__":
    unittest.main()
