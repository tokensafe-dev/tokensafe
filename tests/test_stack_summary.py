"""`compact_detected_stack` keeps actionable rows and folds the rest.

The oumv status payload embedded the detector output verbatim: on the
10-package tokensafe-frontend monorepo `detectedStack` alone was ~3.1k chars of
rows that all said "no adapter", each with the same reason string.
"""
import copy
import json
import unittest

from tokensafe.stack_summary import compact_detected_stack

_REASON = "manifest present, but no supported frontend/backend framework was detected"


def _stack():
    rows = [
        {"role": "frontend", "path": "apps/web", "framework": "react", "provider": "react",
         "adapter": "tokensafe-ui/oumv/react", "vite": True, "oumvSupported": True, "status": "ready"},
        {"role": "backend", "path": "api", "framework": "hono", "provider": "node", "adapter": "tokensafe-backend/node",
         "oumvSupported": False, "status": "planned", "reason": "no OUMV adapter for hono yet"},
        {"role": "worker", "path": "jobs", "framework": "bun", "provider": "bun", "adapter": None,
         "oumvSupported": False, "status": "planned", "reason": "no OUMV adapter for bun yet"},
        {"role": "library", "path": "packages/ui", "framework": "react", "provider": "react", "adapter": None,
         "oumvSupported": False, "status": "library", "reason": "publishable library"},
    ]
    for name in ("a", "b", "c", "d", "e"):
        rows.append({"role": "package", "path": f"packages/{name}", "framework": "node", "provider": "node",
                     "adapter": None, "oumvSupported": False, "status": "unsupported", "reason": _REASON})
    return {
        "workspace": "/ws",
        "frontend": {"framework": "react", "oumv_supported": True},
        "backend": {"framework": "hono", "oumv_supported": False},
        "package_managers": ["pnpm"],
        "detected_files": ["apps/web/package.json", "api/package.json", "jobs/package.json",
                           "packages/ui/package.json"] + [f"packages/{n}/package.json" for n in "abcde"]
                          + ["python/pyproject.toml"],
        "packages": rows,
    }


class CompactDetectedStackTest(unittest.TestCase):
    def test_actionable_rows_are_kept_and_tooling_rows_folded(self):
        stack = _stack()
        original = copy.deepcopy(stack)
        out = compact_detected_stack(stack)
        self.assertEqual(stack, original, "input must not be mutated")

        self.assertEqual(out["workspace"], "/ws")
        self.assertEqual(out["frontend"], stack["frontend"])
        self.assertEqual(out["backend"], stack["backend"])
        self.assertEqual([r["path"] for r in out["packages"]], ["apps/web", "api"])
        self.assertEqual(out["packages"][1]["reason"], "no OUMV adapter for hono yet")

        other = out["otherPackages"]
        self.assertEqual(other["package"]["count"], 5)
        self.assertEqual(other["package"]["paths"], [f"packages/{n}" for n in "abcde"])
        self.assertEqual(other["package"]["reason"], _REASON)
        self.assertEqual(other["library"]["paths"], ["packages/ui"])
        self.assertEqual(other["worker"]["paths"], ["jobs"])
        # The repeated reason appears once, not once per row.
        self.assertEqual(json.dumps(out).count(_REASON), 1)

    def test_null_fields_are_dropped_from_kept_rows(self):
        stack = _stack()
        stack["packages"][0]["adapter"] = None
        out = compact_detected_stack(stack)
        self.assertNotIn("adapter", out["packages"][0])

    def test_only_manifests_outside_package_dirs_stay_in_detected_files(self):
        out = compact_detected_stack(_stack())
        self.assertEqual(out["detected_files"], ["python/pyproject.toml"])

    def test_is_much_smaller(self):
        stack = _stack()
        self.assertLess(len(json.dumps(compact_detected_stack(stack))), len(json.dumps(stack)) * 0.7)

    def test_non_dict_passes_through(self):
        self.assertIsNone(compact_detected_stack(None))


if __name__ == "__main__":
    unittest.main()
