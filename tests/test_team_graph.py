import base64
import gzip
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.mcp import protocol
from tokensafe.team_graph import (
    RepoRouter,
    build_publish_payload,
    hydrate_graph_from_snapshot,
    resolve_repo_name,
)


class TestTeamGraph(unittest.TestCase):
    def test_resolve_repo_name_exact_segment_ambiguous_unknown(self):
        repos = [
            {"repo_id": "acme/payments-service"},
            {"repo_id": "acme/billing-service"},
            {"repo_id": "org/web-payments"},
        ]
        self.assertTrue(resolve_repo_name("acme/payments-service", repos)["ok"])
        self.assertTrue(resolve_repo_name("ACME/BILLING-SERVICE", repos)["ok"])
        # Unique last-segment prefix
        res = resolve_repo_name("billing", repos)
        self.assertTrue(res["ok"])
        self.assertEqual(res["repo"]["repo_id"], "acme/billing-service")
        # Ambiguous substring never guesses
        amb = resolve_repo_name("payments", repos)
        self.assertFalse(amb["ok"])
        self.assertEqual(amb["reason"], "ambiguous")
        self.assertEqual(len(amb["candidates"]), 2)
        # Unknown
        unk = resolve_repo_name("nonexistent", repos)
        self.assertFalse(unk["ok"])
        self.assertEqual(unk["reason"], "unknown")

    def test_build_publish_payload_is_metadata_only_and_hydrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "pay.py"), "w", encoding="utf-8") as f:
                f.write("SECRET_BODY = 'TOP_SECRET_VALUE'\ndef charge_card(amount):\n    return amount * 2\n")
            payload = build_publish_payload(tmp, repo_id="acme/pay")
            self.assertFalse(payload["has_raw_source"])
            snap_raw = gzip.decompress(base64.b64decode(payload["snapshot_gzip_b64"])).decode("utf-8")
            self.assertNotIn("TOP_SECRET_VALUE", snap_raw)
            snap = json.loads(snap_raw)
            g = hydrate_graph_from_snapshot(snap)
            self.assertTrue(any(s.name == "charge_card" for s in g.symbols.values()))

    def test_explore_and_repo_map_handle_remote_repo_and_ambiguity(self):
        fake_snap = {
            "repo_id": "acme/pay",
            "symbols": {
                "pay.py::charge_card": {
                    "name": "charge_card",
                    "kind": "function",
                    "file_path": "pay.py",
                    "line_start": 1,
                    "line_end": 5,
                    "signature": "def charge_card(amount: int) -> int:",
                }
            },
            "edges": [],
            "scip_doc_hashes": {},
        }
        fake_graph = hydrate_graph_from_snapshot(fake_snap)
        with patch.object(
            RepoRouter,
            "resolve_and_load",
            return_value={"ok": True, "repo": {"repo_id": "acme/pay"}, "graph": fake_graph},
        ):
            res = protocol.handle_tool_call("explore", {"query": "charge_card", "repo": "pay"})
            self.assertFalse(res.get("isError"), res)
            self.assertIn("metadata-only", res["content"][0]["text"])
            self.assertIn("charge_card", res["content"][0]["text"])

            rm_res = protocol.handle_tool_call("repo_map", {"view": "graph", "repo": "pay"})
            self.assertFalse(rm_res.get("isError"), rm_res)
            self.assertIn("Remote Graph (acme/pay", rm_res["content"][0]["text"])

        with patch.object(
            RepoRouter,
            "resolve_and_load",
            return_value={
                "ok": False,
                "reason": "ambiguous",
                "candidates": [{"repo_id": "acme/pay-a"}, {"repo_id": "acme/pay-b"}],
            },
        ):
            amb = protocol.handle_tool_call("explore", {"query": "x", "repo": "pay"})
            self.assertFalse(amb.get("isError"), amb)
            self.assertIn("ambiguous", amb["content"][0]["text"])
            self.assertIn("acme/pay-a", amb["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
