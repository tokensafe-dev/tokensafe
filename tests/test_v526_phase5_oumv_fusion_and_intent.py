"""Tests for v5.26.0 Phase 5: Invisible OUMV Fusion, Intent Pre-Brief, Compact JSON/Tabular/Text & Delta-Observe."""
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.oumv_formatter import (
    apply_delta_observe,
    format_oumv_payload,
    reset_delta_observe_cache,
)
from tokensafe.oumv_intent import PREBRIEF_MARKER, build_oumv_prebrief, classify_user_intent
from tokensafe.tokenizer import count_tokens


class Phase5OumvFusionAndIntentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_p5_")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self.tmp,
                "TOKENSAFE_DB_PATH": os.path.join(self.tmp, "metrics.db"),
                "TOKENSAFE_TESTS": "1",
                "TOKENSAFE_OUMV_PREBRIEF": "1",
            },
        )
        self._env.start()
        reset_delta_observe_cache()
        self.addCleanup(self._env.stop)
        self.addCleanup(reset_delta_observe_cache)
        self.addCleanup(shutil.rmtree, self.tmp, True)

        # Create minimal OUMV-supported React + Vite repo
        with open(os.path.join(self.tmp, "package.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": "web", "dependencies": {"react": "^18.3.1"}, "devDependencies": {"vite": "^5.4.0"}}, fh)
        os.makedirs(os.path.join(self.tmp, "src"), exist_ok=True)
        with open(os.path.join(self.tmp, "src", "SaveButton.tsx"), "w", encoding="utf-8") as fh:
            fh.write("export function SaveButton({ disabled }: { disabled: boolean }) { return <button disabled={disabled}>Save</button>; }\n")

    def test_oumv_formatter_json_tabular_and_text_savings(self):
        payload = {
            "target": "src/App.tsx",
            "version": "sha256:abcdef123456",
            "warnings": [],
            "publicProps": [],
            "moduleState": [],
            "diagnostics": [],
            "notices": [],
            "hints": [],
            "optional": None,
            "callSites": [
                {"file": f"src/page_{i}.tsx", "line": i * 10, "symbol": f"renderPage{i}", "kind": "jsx"}
                for i in range(12)
            ],
        }
        raw_pretty = json.dumps(payload, indent=2, ensure_ascii=False)
        compact_json = format_oumv_payload("oumv_brief", payload, fmt="json")
        tabular_json = format_oumv_payload("oumv_brief", payload, fmt="tabular")
        text_out = format_oumv_payload("oumv_brief", payload, fmt="text")

        # Default MUST remain valid JSON and strip empty noise fields
        parsed = json.loads(compact_json)
        self.assertEqual(parsed["target"], "src/App.tsx")
        self.assertNotIn("warnings", parsed)
        self.assertNotIn("publicProps", parsed)
        self.assertNotIn("optional", parsed)
        self.assertEqual(len(parsed["callSites"]), 12)

        # Tabular MUST remain valid JSON and encode callSites as _cols/_rows
        tparsed = json.loads(tabular_json)
        self.assertIn("_cols", tparsed["callSites"])
        self.assertEqual(len(tparsed["callSites"]["_rows"]), 12)

        # Token savings assertions
        tok_raw = count_tokens(raw_pretty)
        tok_json = count_tokens(compact_json)
        tok_tab = count_tokens(tabular_json)
        tok_txt = count_tokens(text_out)
        self.assertLess(tok_json, tok_raw * 0.70)
        self.assertLess(tok_tab, tok_json)
        self.assertLess(tok_txt, tok_json)

    def test_delta_observe_unchanged_and_diff(self):
        snap1 = {
            "target": "http://localhost:5173/",
            "level": "L1",
            "version": "sha256:v1",
            "elements": [
                {"ref": "b1", "role": "button", "name": "Save", "disabled": True},
                {"ref": "b2", "role": "button", "name": "Cancel", "disabled": False},
                {"ref": "t1", "role": "textbox", "name": "Email", "value": "a@b.com"},
                {"ref": "t2", "role": "textbox", "name": "Name", "value": "Alex"},
                {"ref": "h1", "role": "heading", "name": "Profile Settings"},
            ],
        }
        first = apply_delta_observe("s1", self.tmp, "/", "L1", snap1)
        self.assertEqual(first, snap1)

        second = apply_delta_observe("s1", self.tmp, "/", "L1", snap1)
        self.assertEqual(second["delta"], "unchanged")
        self.assertLess(count_tokens(json.dumps(second)), 30)

        snap2 = json.loads(json.dumps(snap1))
        snap2["version"] = "sha256:v2"
        snap2["elements"][0]["disabled"] = False
        third = apply_delta_observe("s1", self.tmp, "/", "L1", snap2)
        self.assertEqual(third["delta"], "changed")
        self.assertIn("elements", third["modified"])
        self.assertEqual(third["modified"]["elements"][0]["ref"], "b1")
        self.assertFalse(third["modified"]["elements"][0]["disabled"])
        self.assertLess(count_tokens(json.dumps(third)), count_tokens(json.dumps(snap2)))

        # full=True returns the complete snapshot
        forced = apply_delta_observe("s1", self.tmp, "/", "L1", snap2, full=True)
        self.assertEqual(forced["elements"], snap2["elements"])

    def test_oumv_intent_en_ru_and_skip(self):
        c_ui = classify_user_intent("Почему кнопка SaveButton disabled и не кликается?", self.tmp)
        self.assertEqual(c_ui["intent"], "ui_state")
        self.assertTrue(c_ui["oumv_supported"])
        self.assertEqual(c_ui["target"], "SaveButton")

        c_bug = classify_user_intent("POST /api/orders returns 500 error", self.tmp)
        self.assertEqual(c_bug["intent"], "runtime_bug")
        self.assertIn("/api/orders", c_bug["target"])

        c_imp = classify_user_intent("Что сломается если переименовать SaveButton?", self.tmp)
        self.assertEqual(c_imp["intent"], "impact_refactor")

        c_skip = classify_user_intent("Update styles.css padding and README.md typo", self.tmp)
        self.assertEqual(c_skip["intent"], "skip")

        pb = build_oumv_prebrief("Why is SaveButton disabled?", self.tmp, budget_tokens=220)
        self.assertIsNotNone(pb)
        self.assertIn(PREBRIEF_MARKER, pb)
        self.assertLessEqual(count_tokens(pb), 220)

        with patch.dict(os.environ, {"TOKENSAFE_OUMV_PREBRIEF": "0"}):
            self.assertIsNone(build_oumv_prebrief("Why is SaveButton disabled?", self.tmp))


if __name__ == "__main__":
    unittest.main()
