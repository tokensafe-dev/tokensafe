"""Regression tests: lazy/glob imports in the graph and the one-call brief.

The paidz session reported `directDependents: []` for a component consumed only
through `React.lazy(() => import('./X'))`; these fixtures reproduce that shape.
"""
try:
    from tests import _isolation  # noqa: F401  (keeps a bare run out of the real home)
except ImportError:
    import _isolation  # noqa: F401

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

FIXTURE = {
    "src/components/VipPresaleBanner.tsx": """import React from 'react';
const VipPresaleSheet = React.lazy(() => import('./VipPresaleSheet'));
export function VipPresaleBanner() { return <VipPresaleSheet open={true} />; }
""",
    "src/components/VipPresaleSheet.tsx": """export interface VipPresaleSheetProps {
  open: boolean;
  onClose?: () => void;
}
let sheetOpen = false;
export function VipPresaleSheet({ open, onClose }: VipPresaleSheetProps) {
  sheetOpen = open;
  return <div onClick={onClose}>{open}</div>;
}
""",
    "src/components/LegacyUsage.tsx": """export function LegacyUsage() { return <VipPresaleSheet open={false} />; }
""",
    "src/tabs/VipTab.tsx": """const tabs = import.meta.glob('./*Tab.tsx');
export default tabs;
""",
    "src/tabs/AdsTab.tsx": "export const AdsTab = () => <div/>;\n",
    "src/tabs/ContestsTab.tsx": "export const ContestsTab = () => <div/>;\n",
    "src/locales/en.json": '{"hello":"Hello"}\n',
    "src/locales/ru.json": '{"hello":"Привет"}\n',
    "src/i18n.ts": "const locales = import.meta.glob('./locales/*.json');\nexport default locales;\n",
}


def _write_fixture(root):
    for rel, body in FIXTURE.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)


class TestDynamicImports(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_dynimp_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.root, ".tsdata")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        _write_fixture(self.root)

    def _graph(self, backend="auto"):
        from tokensafe.graph_engine import CodeGraph
        with patch.dict(os.environ, {"TOKENSAFE_TREESITTER": backend}):
            graph = CodeGraph(self.root, use_disk_cache=False)
            graph.scan()
        return graph

    def _assert_lazy_edge(self, graph, expected_backend):
        self.assertEqual(graph.backend, expected_backend)
        impact = graph.get_static_impact(
            os.path.join(self.root, "src/components/VipPresaleSheet.tsx")
        )
        self.assertTrue(impact["targetResolved"])
        files = [d.get("file") for d in impact["directDependents"]]
        self.assertIn("src/components/VipPresaleBanner.tsx", files)
        self.assertEqual(impact["counts"]["direct"], 1)

    def test_lazy_import_creates_edge_stdlib(self):
        self._assert_lazy_edge(self._graph("0"), "stdlib")

    def test_lazy_import_creates_edge_treesitter(self):
        from tokensafe.treesitter_backend import TreeSitterBackend
        if not TreeSitterBackend.is_available():
            self.skipTest("tree_sitter not installed")
        self._assert_lazy_edge(self._graph("auto"), "treesitter")

    def test_glob_import_links_every_match(self):
        graph = self._graph("0")
        impact = graph.get_static_impact("src/tabs/AdsTab.tsx")
        files = [d.get("file") for d in impact["directDependents"]]
        self.assertIn("src/tabs/VipTab.tsx", files)

    def test_glob_can_reach_files_the_graph_does_not_index(self):
        graph = self._graph("0")
        impact = graph.get_static_impact("src/locales/en.json")
        self.assertTrue(impact["targetResolved"])
        files = [d.get("file") for d in impact["directDependents"]]
        self.assertIn("src/i18n.ts", files)

    def test_unresolved_target_is_explicit(self):
        graph = self._graph("0")
        impact = graph.get_static_impact("NopeWidget.tsx")
        self.assertFalse(impact["targetResolved"])
        self.assertTrue(impact["warnings"])
        self.assertEqual(impact["directDependents"], [])
        self.assertEqual(impact["counts"]["direct"], 0)

    def test_text_level_references_flag_jsx_usage(self):
        graph = self._graph("0")
        impact = graph.get_static_impact(
            os.path.join(self.root, "src/components/VipPresaleSheet.tsx")
        )
        text_files = {r["file"] for r in impact["textLevelReferences"]}
        self.assertIn("src/components/LegacyUsage.tsx", text_files)
        jsx = [r for r in impact["textLevelReferences"] if r["kind"] == "jsx"]
        self.assertTrue(jsx)
        self.assertTrue(all(r["confidence"] == "probable" for r in jsx))

    def test_absolute_target_normalisation(self):
        graph = self._graph("0")
        impact = graph.get_static_impact(
            os.path.join(self.root, "src/components/VipPresaleSheet.tsx")
        )
        self.assertEqual(impact["target"], "src/components/VipPresaleSheet.tsx")


class TestOumvBrief(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ts_brief_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.root, ".tsdata")
        self.addCleanup(os.environ.pop, "TOKENSAFE_DATA_DIR", None)
        _write_fixture(self.root)

    def test_brief_composes_skeleton_props_state_and_call_sites(self):
        from tokensafe.oumv_brief import build_brief
        res = build_brief(self.root, "src/components/VipPresaleSheet.tsx")
        self.assertTrue(res["targetResolved"])
        self.assertEqual(res["publicProps"]["name"], "VipPresaleSheetProps")
        names = [m["name"] for m in res["publicProps"]["members"]]
        self.assertEqual(names, ["open", "onClose"])
        self.assertEqual([s["name"] for s in res["moduleState"]], ["sheetOpen"])
        self.assertIn("VipPresaleSheetProps", res["skeleton"])
        graph_files = [c.get("file") for c in res["callSites"]["graph"]]
        self.assertIn("src/components/VipPresaleBanner.tsx", graph_files)
        text_files = [c["file"] for c in res["callSites"]["textLevel"]]
        self.assertIn("src/components/LegacyUsage.tsx", text_files)
        self.assertGreaterEqual(res["callSites"]["total"], 3)

    def test_brief_reports_whether_a_live_runtime_is_reachable(self):
        # The brief is always static; this field says whether a live dev server
        # could answer a runtime question, instead of leaving the caller guessing.
        from tokensafe.oumv_brief import build_brief
        res = build_brief(self.root, "src/components/VipPresaleSheet.tsx")
        self.assertEqual(res["runtime"], "STATIC")
        with patch("tokensafe.oumv_brief._runtime_live", return_value=True):
            live = build_brief(self.root, "src/components/VipPresaleSheet.tsx")
        self.assertEqual(live["runtime"], "LIVE")

    def test_compact_brief_stays_under_the_transport_cap(self):
        from tokensafe.oumv_brief import build_brief
        compact = build_brief(self.root, "src/components/VipPresaleSheet.tsx")
        full = build_brief(self.root, "src/components/VipPresaleSheet.tsx", verbose=True)
        compact_bytes = len(json.dumps(compact, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(compact_bytes, 8800)
        for key in ("target", "exports", "callSites", "coverage", "skeleton"):
            self.assertIn(key, compact)
        self.assertGreaterEqual(len(full["skeleton"]), len(compact["skeleton"]))

    def test_compact_brief_truncates_long_arrays_with_counts(self):
        from tokensafe.oumv_brief import _compact_brief
        brief = {
            "target": "src/x.ts",
            "targetResolved": True,
            "exports": [{"name": f"f{i}"} for i in range(40)],
            "callSites": {"graph": [{"file": f"c{i}.ts"} for i in range(40)], "textLevel": []},
            "moduleState": [],
            "skeleton": "s" * 20000,
            "warnings": [],
            "coverage": {},
            "evidence": {},
        }
        out = _compact_brief(dict(brief))
        self.assertEqual(out["callSites"]["graph"][-1], {"_omitted": 25})
        self.assertEqual(out["exports"][-1], {"_omitted": 25})
        self.assertIn("truncated", out["skeleton"])
        self.assertLessEqual(len(json.dumps(out, ensure_ascii=False).encode("utf-8")), 8800)

    def test_brief_resolves_a_bare_component_name_to_its_own_file(self):
        from tokensafe.oumv_brief import build_brief
        res = build_brief(self.root, "VipPresaleSheet")
        self.assertTrue(res["targetResolved"])
        self.assertEqual(res["target"], "src/components/VipPresaleSheet.tsx")
        self.assertEqual(res["targetKind"], "symbol")
        self.assertEqual(res["symbol"], "VipPresaleSheet")

    def test_brief_reports_unresolved_target(self):
        from tokensafe.oumv_brief import build_brief
        res = build_brief(self.root, "MissingWidget")
        self.assertFalse(res["targetResolved"])
        self.assertIn("warnings", res)


if __name__ == "__main__":
    unittest.main()
