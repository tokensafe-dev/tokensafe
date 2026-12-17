"""Symbol-level search over the `symbols` table (mode='symbol' / batch type='symbol')."""

import os
import shutil
import tempfile
import unittest

from tokensafe.context_index import ContextIndex, index_db_path
from tokensafe.graph_engine import GraphEngine
from tokensafe.scoped_search import ScopedSearch
from tokensafe.batch_search import _execute_single_query


CORE = """class UserService:
    def apply(self):
        return 1

    def apply_discount(self, amount):
        return amount

    def apply_coupon(self, code):
        return code

    def load_user(self, uid):
        return uid


def apply_patch(text):
    return text
"""

OTHER = """def reset():
    return 0


def reset_state():
    return 1


def reapply():
    return 2
"""


class SymbolSearchTest(unittest.TestCase):
    def setUp(self):
        self._orig_data = os.environ.get("TOKENSAFE_DATA_DIR")
        self._orig_db = os.environ.get("TOKENSAFE_DB_PATH")
        self.ws = tempfile.mkdtemp(prefix="tokensafe_symbol_search_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        os.makedirs(os.path.join(self.ws, ".git"), exist_ok=True)
        data = os.path.join(self.ws, "_data")
        os.makedirs(data, exist_ok=True)
        os.environ["TOKENSAFE_DATA_DIR"] = data
        os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data, "metrics.db")
        self._write("pkg/core.py", CORE)
        self._write("pkg/other.py", OTHER)
        self._write("config.yaml", "apply: true\n")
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

    def test_find_symbols_ranks_exact_prefix_and_contains(self):
        index = ContextIndex(self.ws, db_path=index_db_path(self.ws))
        rows = index.find_symbols("apply", limit=20)
        names = [row["name"] for row in rows]
        self.assertEqual(names[0], "apply")
        self.assertIn("apply_discount", names)
        self.assertIn("apply_patch", names)
        ranks = [row["name"] for row in rows]
        self.assertLess(ranks.index("apply"), ranks.index("apply_discount"))
        self.assertLess(ranks.index("apply_patch"), ranks.index("reapply"))

    def test_find_symbols_is_case_insensitive_and_kind_filtered(self):
        index = ContextIndex(self.ws, db_path=index_db_path(self.ws))
        rows = index.find_symbols("userservice", limit=20)
        self.assertTrue(any(r["name"] == "UserService" for r in rows))
        classes = index.find_symbols("user", limit=20, kind="class")
        self.assertEqual([r["name"] for r in classes], ["UserService"])
        funcs = index.find_symbols("apply", limit=20, kind="function")
        self.assertTrue(all(str(r["kind"]).lower() == "function" for r in funcs))

    def test_find_symbols_escapes_like_wildcards(self):
        index = ContextIndex(self.ws, db_path=index_db_path(self.ws))
        self.assertEqual(index.find_symbols("apply_", limit=20, mode="identifier"), [])
        rows = index.find_symbols("apply_", limit=20, mode="auto")
        self.assertTrue(rows)
        self.assertTrue(all("apply_" in r["name"] for r in rows))

    def test_symbol_mode_returns_sql_index_answer(self):
        res = ScopedSearch.search("apply", project_path=self.ws, scope="code", mode="symbol")
        self.assertTrue(res["success"])
        self.assertEqual(res["source"], "symbol_index")
        self.assertEqual(res["coverage"]["source"], "symbol_index")
        names = " ".join(m["text"] for m in res["matches"])
        self.assertIn("apply_discount", names)
        self.assertIn("apply_coupon", names)
        self.assertTrue(all(m["file"].endswith(".py") for m in res["matches"]))

    def test_symbol_mode_kind_and_scope_filters(self):
        res = ScopedSearch.search("user", project_path=self.ws, mode="symbol", kind="class")
        self.assertEqual(len(res["matches"]), 1)
        self.assertIn("UserService", res["matches"][0]["text"])
        res_cfg = ScopedSearch.search("apply", project_path=self.ws, mode="symbol", scope="config")
        self.assertEqual(res_cfg["total_matches"], 0)

    def test_symbol_mode_respects_per_file_and_max_results(self):
        res = ScopedSearch.search("apply", project_path=self.ws, mode="symbol", max_results=2, per_file=1)
        self.assertEqual(len(res["matches"]), 2)
        self.assertEqual(len({m["file"] for m in res["matches"]}), 2)

    def test_symbol_mode_cold_repo_is_empty_not_an_error(self):
        cold = tempfile.mkdtemp(prefix="tokensafe_symbol_cold_")
        self.addCleanup(shutil.rmtree, cold, ignore_errors=True)
        res = ScopedSearch.search("apply", project_path=cold, mode="symbol")
        self.assertTrue(res["success"])
        self.assertEqual(res["total_matches"], 0)
        self.assertIn("No symbol matched", res["markdown"])

    def test_batch_type_symbol(self):
        res = _execute_single_query({"pattern": "apply", "type": "symbol"}, self.ws)
        self.assertEqual(res["type"], "symbol")
        self.assertEqual(res["source"], "symbol_index")
        self.assertGreaterEqual(res["count"], 3)
        self.assertTrue(all(m["file"].endswith(".py") for m in res["matches"]))


if __name__ == "__main__":
    unittest.main()
