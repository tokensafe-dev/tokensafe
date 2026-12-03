"""Zero-Spill must keep JSON-shaped tool results parseable.

`oumv brief`/`index` return JSON. The old head/tail line fold produced a string
that was not JSON and dropped `callSites`/`skeleton`/`coverage`, so the agent
paid for a call and could not use the answer.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from tokensafe.mcp_server import _cap_mcp_output_size


def _brief_payload() -> dict:
    return {
        "target": "src/modules/auth/withdrawal-policy.ts",
        "targetResolved": True,
        "targetKind": "file",
        "file": {"path": "src/modules/auth/withdrawal-policy.ts", "lines": 150, "symbols": 9},
        "exports": [
            {"name": f"export_{i}", "kind": "function", "lines": [i, i + 3], "signature": "export function f()"}
            for i in range(10)
        ],
        "publicProps": {"props": [f"prop_{i}" for i in range(30)]},
        "moduleState": [{"name": f"state_{i}", "line": i} for i in range(20)],
        "skeleton": "\n".join(f"export function fn_{i}(): void;  // padding padding padding" for i in range(240)),
        "callSites": {
            "graph": [
                {"caller": f"src/caller_{i}.ts", "line": i, "symbol": f"fn_{i}"}
                for i in range(40)
            ],
            "textLevel": [{"file": f"src/ref_{i}.ts", "line": i} for i in range(20)],
        },
        "warnings": ["text-level call-site scan was bounded"],
        "coverage": {"textLevel": {"scanned_files": 800, "total_files": 4249, "partial": True}, "skeletonChars": 12000, "symbols": 9},
        "evidence": {"provenance": "static", "confidence": "probable"},
    }


class JsonFoldTest(unittest.TestCase):
    def setUp(self):
        self._orig_data = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_home = os.environ.get("TOKENSAFE_HOME")
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_json_fold_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.tmp, "data")
        os.environ["TOKENSAFE_HOME"] = self.tmp

    def tearDown(self):
        for name, value in (("TOKENSAFE_DATA_DIR", self._orig_data), ("TOKENSAFE_HOME", self._orig_home)):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def _cap(self, payload: str) -> str:
        result = _cap_mcp_output_size(
            {"content": [{"type": "text", "text": payload}]},
            tool_name="oumv_brief",
        )
        return result["content"][0]["text"]

    def test_large_brief_stays_parseable_and_keeps_top_level_keys(self):
        original = json.dumps(_brief_payload(), indent=2)
        self.assertGreater(len(original), 8800)
        capped = self._cap(original)

        self.assertLessEqual(len(capped.encode("utf-8")), 8800)
        # The prefix before the marker is the JSON preview.
        preview = capped.split("\n[TokenSafe folded:", 1)[0]
        data = json.loads(preview)
        for key in ("target", "file", "exports", "callSites", "coverage", "evidence"):
            self.assertIn(key, data)
        self.assertTrue(data["targetResolved"])
        self.assertTrue(
            any("_omitted" in json.dumps(item) for item in data.get("callSites", {}).values())
            or "_omitted" in json.dumps(data.get("callSites"))
        )

    def test_fold_marker_expands_to_the_exact_original(self):
        original = json.dumps(_brief_payload(), indent=2)
        capped = self._cap(original)
        match = re.search(r"\[TokenSafe folded: #([a-f0-9]{8})", capped)
        self.assertIsNotNone(match, capped[-400:])
        from tokensafe.stash import retrieve_block
        self.assertEqual(retrieve_block(match.group(1)), original)

    def test_non_json_payloads_still_use_the_line_fold(self):
        original = "\n".join(f"line {i} " + "x" * 40 for i in range(500))
        capped = self._cap(original)
        self.assertLessEqual(len(capped.encode("utf-8")), 8800)
        self.assertIn("folded", capped)

    def test_last_resort_keeps_the_stash_marker_block(self):
        big_json = json.dumps(_brief_payload(), indent=2)
        big_text = "\n".join(f"line {i} " + "y" * 40 for i in range(400))
        result = _cap_mcp_output_size(
            {"content": [
                {"type": "text", "text": big_text},
                {"type": "text", "text": big_json},
            ]},
            tool_name="oumv_brief",
        )
        joined = "\n".join(str(b.get("text") or "") for b in result["content"])
        self.assertIn("[TokenSafe folded: #", joined)


if __name__ == "__main__":
    unittest.main()
