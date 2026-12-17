"""Graph-boosted ranking: hub files and their 1-hop neighbours rise in search hits."""

import os
import shutil
import tempfile
import unittest

from tokensafe.fts_index import CodeFTSIndex
from tokensafe.graph_engine import GraphEngine
from tokensafe.scoped_search import ScopedSearch


# Shorter marker line => better BM25, so plain ordering is deterministic:
# a_best.py (shortest) < m_hub.py < z_pad*.py (longest).
BEST = """def compute_total(items):
    label = "needle marker"
    return 0
"""

HUB = """def compute_total(items):
    label = "needle marker"  # hub
    return len(items)
"""

PAD = """def orphan_{idx}(items):
    label = "needle marker"  # peripheral filler padding words beyond the hub line
    return len(items)
"""

IMPORTER = """from m_hub import compute_total


def run_{idx}():
    return compute_total([])
"""


class GraphBoostRankingTest(unittest.TestCase):
    def setUp(self):
        self._orig_data = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db = os.environ.get("TOKENSAFE_DB_PATH")
        self.ws = tempfile.mkdtemp(prefix="tokensafe_ranking_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        os.makedirs(os.path.join(self.ws, ".git"), exist_ok=True)
        data = os.path.join(self.ws, "_data")
        os.makedirs(data, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data, "metrics.db")
        self._write("a_best.py", BEST)
        self._write("m_hub.py", HUB)
        for idx in range(3):
            self._write(f"z_pad{idx}.py", PAD.format(idx=idx))
        for idx in range(6):
            self._write(f"imp_{idx}.py", IMPORTER.format(idx=idx))
        CodeFTSIndex(self.ws).index_files()
        GraphEngine.get_instance(self.ws).scan(force=True)

    def tearDown(self):
        for key, value in (("TOKENSAFE_DATA_DIR", self._orig_data), ("TOKENSAFE_DB_PATH", self._orig_db)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _write(self, rel, content):
        path = os.path.join(self.ws, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)

    def test_hub_scores_rank_hub_and_boost_one_hop_neighbours(self):
        graph = GraphEngine.get_cached(self.ws)
        self.assertIsNotNone(graph)
        hubs = graph.get_hub_scores()
        self.assertAlmostEqual(hubs["m_hub.py"], 1.0, places=6)
        # Peripherals keep only a token score; 1-hop importers sit near half the hub.
        self.assertLess(hubs.get("a_best.py", 0.0), 0.05)
        self.assertGreater(hubs.get("imp_0.py", 0.0), hubs.get("a_best.py", 0.0))
        self.assertLess(hubs.get("imp_0.py", 0.0), hubs["m_hub.py"])

    def test_fts_ranking_promotes_hub_over_slightly_better_bm25(self):
        plain = ScopedSearch.search("needle marker", project_path=self.ws, scope="code", graph_boost=False)
        self.assertEqual(plain["matches"][0]["file"], "a_best.py")
        self.assertFalse(plain.get("graph_boosted"))

        boosted = ScopedSearch.search("needle marker", project_path=self.ws, scope="code")
        self.assertEqual(boosted["matches"][0]["file"], "m_hub.py")
        self.assertTrue(boosted.get("graph_boosted"))

    def test_symbol_ranking_puts_hub_first_by_default(self):
        plain = ScopedSearch.search("compute_total", project_path=self.ws, scope="code", graph_boost=False)
        self.assertEqual(plain["matches"][0]["file"], "a_best.py")
        self.assertFalse(plain.get("graph_boosted"))

        boosted = ScopedSearch.search("compute_total", project_path=self.ws, scope="code")
        self.assertEqual(boosted["matches"][0]["file"], "m_hub.py")
        self.assertTrue(boosted.get("graph_boosted"))

    def test_symbol_mode_respects_graph_boost(self):
        plain = ScopedSearch.search("compute_total", project_path=self.ws, mode="symbol", graph_boost=False)
        self.assertEqual(plain["matches"][0]["file"], "a_best.py")
        boosted = ScopedSearch.search("compute_total", project_path=self.ws, mode="symbol")
        self.assertEqual(boosted["matches"][0]["file"], "m_hub.py")

    def test_hub_scores_are_memoized_and_invalidated_on_rescan(self):
        graph = GraphEngine.get_cached(self.ws)
        self.assertIsNotNone(graph)
        first = graph.get_hub_scores()
        self.assertIs(first, graph.get_hub_scores())
        # A new importer changes the graph: the cache must recompute.
        self._write("imp_new.py", IMPORTER.format(idx=99))
        graph.scan()
        second = graph.get_hub_scores()
        self.assertIsNot(second, first)
        self.assertAlmostEqual(second["m_hub.py"], 1.0, places=6)

    def test_cold_repo_without_graph_keeps_plain_order(self):
        cold = tempfile.mkdtemp(prefix="tokensafe_ranking_cold_")
        self.addCleanup(shutil.rmtree, cold, ignore_errors=True)
        with open(os.path.join(cold, "a.py"), "w", encoding="utf-8") as handle:
            handle.write('x = "needle marker"\n')
        res = ScopedSearch.search("needle marker", project_path=cold, scope="code")
        self.assertTrue(res["success"])
        self.assertTrue(res["matches"])
        self.assertFalse(res.get("graph_boosted"))


if __name__ == "__main__":
    unittest.main()
