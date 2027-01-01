"""Regressions from the 2027-01 stability pass over reads, search and the index."""
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import batch_search, context_index
from tokensafe.batch_search import execute_batch_search
from tokensafe.context_index import ContextIndex, index_db_path
from tokensafe.fts_index import CodeFTSIndex
from tokensafe.graph_engine import GraphEngine
from tokensafe.mcp_server import handle_tool_call
from tokensafe.repo_layout import split_lines
from tokensafe.scoped_search import ScopedSearch
from tokensafe.skeletonizer import Skeletonizer


class _Workspace(unittest.TestCase):
    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="ts_stability_"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = os.path.join(self.base, "repo")
        os.makedirs(os.path.join(self.root, ".git"))
        env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": os.path.join(self.base, "data")})
        env.start()
        self.addCleanup(env.stop)

    def write(self, rel, text, root=None):
        path = os.path.join(root or self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        return path

    def scan(self):
        graph = GraphEngine.get_instance(self.root)
        graph.scan()
        return graph

    def read(self, **args):
        res = handle_tool_call("smart_read_file", {"root": self.root, **args})
        return res["content"][0]["text"]

    def search(self, query, **kw):
        return ScopedSearch.search(query, project_path=self.root, **kw)


class TestLineNumbers(_Workspace):
    """str.splitlines() also breaks on form feeds and U+2028; editors do not."""

    def body(self, sep):
        return f"import os\n{sep}\n" + "x = 1\n" * 50 + "def target():\n    return 'BODY'\n"

    def test_split_lines_counts_newlines_only(self):
        text = "a\x0cb\n\u2028c\r\nd\x85"
        self.assertEqual(split_lines(text), ["a\x0cb", "\u2028c", "d\x85"])
        self.assertEqual(split_lines(""), [])
        self.assertEqual(split_lines("a\n"), ["a"])

    def test_form_feed_does_not_shift_index_or_slices(self):
        self.write("ff.py", self.body("\x0c"))
        self.scan()
        rows = CodeFTSIndex(self.root).search("return 'BODY'")
        self.assertEqual([r["line"] for r in rows], [54])
        text = self.read(targets=[{"path": "ff.py", "start_line": 53, "end_line": 54}])
        self.assertIn("def target():\n    return 'BODY'", text)

    def test_bom_file_is_parsed(self):
        filler = "".join(f"def f{i}(a):\n    x = {i}\n    return x + a\n\n" for i in range(60))
        self.write("bom.py", "\ufeffimport os\n" + filler + "def target():\n    return 'BODY'\n")
        self.scan()
        text = self.read(path="bom.py", symbol="target")
        self.assertIn("return 'BODY'", text)
        self.assertNotIn("return x + a", text, "an unparsed BOM file came back whole")


class TestSearchFollowsTheDisk(_Workspace):
    """An indexed answer must describe the files as they are now."""

    def setUp(self):
        super().setUp()
        self.write("a.py", "def alpha_one():\n    return 'needle text'\n")
        self.write("b.py", "from a import alpha_one\n")
        self.scan()

    def test_outside_edit_moves_text_and_declaration_lines(self):
        self.write("a.py", "# 1\n# 2\n\ndef alpha_one():\n    return 'needle text'\n")
        self.assertEqual(self.search("needle text")["matches"][0]["line"], 5)
        decl = [m for m in self.search("alpha_one")["matches"] if m.get("declaration")]
        self.assertEqual([(m["file"], m["line"]) for m in decl], [("a.py", 4)])
        sym = self.search("alpha_one", mode="symbol")["matches"]
        self.assertEqual([m["line"] for m in sym], [4])

    def test_new_and_deleted_files(self):
        self.write("c.py", "z = 'needle text'\n")
        os.remove(os.path.join(self.root, "a.py"))
        self.assertEqual({m["file"] for m in self.search("needle text")["matches"]}, {"c.py"})
        self.assertFalse([m for m in self.search("alpha_one")["matches"] if m["file"] == "a.py"])

    def test_index_that_is_far_behind_hands_over_to_the_disk(self):
        for i in range(5):
            self.write(f"n{i}.py", "late_text = 1\n")
        fts = CodeFTSIndex(self.root)
        self.assertFalse(fts.refresh(max_changed=2))
        self.assertFalse(fts.refresh(max_changed=2))
        self.assertTrue(fts.refresh(max_changed=2))

    def test_file_grown_over_the_cap_leaves_the_index(self):
        self.write("a.py", "pad = 1\n" * 90000)
        fts = CodeFTSIndex(self.root)
        fts.refresh()
        self.assertEqual(fts.search("needle text"), [])

    def test_loose_word_match_is_labelled(self):
        res = self.search("needle return")
        self.assertEqual(res["matches"][0]["file"], "a.py")
        self.assertIn("No line contains the exact phrase", res["markdown"])

    def test_path_filter_is_valid_sql(self):
        self.write("sub/a_two.py", "q = 1\n")
        fts = CodeFTSIndex(self.root)
        fts.refresh()
        self.assertEqual(fts.search_paths("a", path_filter="sub"), [os.path.join("sub", "a_two.py")])


class TestSearchTruth(_Workspace):
    def test_literal_on_a_very_long_line_is_found_and_shown(self):
        self.write("long.js", "var z='" + "a" * 9000 + "LONGNEEDLE';\n")
        for kw in ({}, {"target_file": os.path.join(self.root, "long.js")}):
            res = self.search("LONGNEEDLE", **kw)
            self.assertIn("LONGNEEDLE", res["matches"][0]["text"])
            self.assertLess(len(res["matches"][0]["text"]), 120)
        batch = execute_batch_search([{"query": "LONGNEEDLE"}], cwd=self.root)
        self.assertIn("LONGNEEDLE", batch["results"][0]["matches"][0]["content"])

    def test_regex_reports_the_long_lines_it_skipped(self):
        self.write("long.js", "a" * 9000 + "LONGNEEDLE\n")
        res = self.search("LONG.EEDLE", use_regex=True)
        self.assertFalse(res["coverage"]["complete"])
        self.assertIn("`long.js`", res["markdown"])

    def test_zero_hits_name_the_folders_left_out(self):
        self.write("src/data/d.py", "HIDDEN = 1\n")
        res = self.search("HIDDEN")
        self.assertIn("`src/data/`", res["markdown"])
        found = ScopedSearch.search("HIDDEN", project_path=os.path.join(self.root, "src", "data"))
        self.assertEqual(found["total_matches"], 1)

    def test_oversized_file_is_not_called_a_partial_scan(self):
        self.write("big.txt", "filler\n" * 200000)
        md = self.search("absent_text")["markdown"]
        self.assertNotIn("Partial scan", md)
        self.assertNotIn("complete", md)
        self.assertIn("big.txt", md)

    def test_malformed_glob_and_regex_are_input_errors(self):
        self.write("a.py", "def f(): pass\n")
        for args in ({"query": "def", "glob": "*.{py"}, {"query": "(", "use_regex": True}):
            res = handle_tool_call("scoped_search", {"root": self.root, **args})
            self.assertTrue(res.get("isError"), args)
            self.assertIn("Invalid", res["content"][0]["text"])
            self.assertNotIn("run_command", res["content"][0]["text"])

    def test_gitignore_works_in_a_linked_worktree_and_subdirectory(self):
        if not shutil.which("git"):
            self.skipTest("git missing")
        import subprocess

        shutil.rmtree(os.path.join(self.root, ".git"))
        git = ["git", "-C", self.root, "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        self.write(".gitignore", "gen_*\n")
        subprocess.run(["git", "init", "-q", self.root], check=True)
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["commit", "-qm", "x"], check=True)
        linked = os.path.join(self.base, "linked")
        subprocess.run(git + ["worktree", "add", "-q", linked], check=True, capture_output=True)
        for root in (linked, os.path.join(linked, "sub")):
            self.write("gen_é.py", "GENERATED = 1\n", root=root)
            self.write("kept.py", "KEPT = 1\n", root=root)
            self.assertIn("gen_é.py", ScopedSearch._gitignored(root, timeout=4.0))
        # The Python fallback gives the answer ripgrep would.
        with patch.object(batch_search.shutil, "which", lambda name: None if name == "rg" else "/usr/bin/" + name):
            res = execute_batch_search([{"query": "GENERATED"}, {"query": "KEPT"}], cwd=linked)
        self.assertEqual([r["count"] for r in res["results"]][1], 2)


class TestBatchSearch(_Workspace):
    def setUp(self):
        super().setUp()
        self.write("src/m.ts", "NEED\n\nNEED\n")
        self.write("src/deep/n.py", "NEED\n")

    def test_path_is_printed_once_per_file(self):
        md = execute_batch_search([{"query": "NEED", "path": "src/m.ts"}], cwd=self.root)["summary_md"]
        self.assertIn("- `src/m.ts:1`: NEED\n  - L3: NEED", md)

    def test_glob_in_path_and_braces(self):
        res = execute_batch_search([
            {"query": "NEED", "path": "src/*.{ts,tsx}"},
            {"query": "NEED", "path": "src/**/*.ts"},
            {"query": "NEED", "glob": "*.{py,js}"},
        ], cwd=self.root)["results"]
        self.assertEqual([r["count"] for r in res], [2, 2, 1], res)

    def test_single_search_accepts_a_glob_path(self):
        res = handle_tool_call("scoped_search", {"root": self.root, "query": "NEED", "path": "src/*.ts"})
        self.assertNotIn("isError", res)
        self.assertIn("m.ts:3", res["content"][0]["text"])

    def test_bracket_directory_is_not_a_glob(self):
        self.write("app/[id]/page.tsx", "IDNEED\n")
        res = execute_batch_search([{"query": "IDNEED", "path": "app/[id]"}], cwd=self.root)["results"]
        self.assertEqual(res[0]["count"], 1)

    def test_missing_path_names_the_root_and_the_real_file(self):
        err = execute_batch_search([{"query": "x", "path": "lib/n.py"}], cwd=self.root)["results"][0]["error"]
        self.assertIn(self.root, err)
        self.assertIn("src/deep/n.py", err)

    def test_symbol_results_carry_their_text(self):
        self.write("k.py", "def kappa_fn():\n    return 1\n")
        self.scan()
        md = execute_batch_search([{"query": "kappa_fn", "type": "symbol"}], cwd=self.root)["summary_md"]
        self.assertIn("def kappa_fn", md)

    def test_ripgrep_excludes_nested_folders_but_not_a_named_one(self):
        args = batch_search._rg_exclude_args(None)
        self.assertIn("!**/node_modules/**", args)
        self.assertNotIn("!**/node_modules/**", batch_search._rg_exclude_args("pkg/node_modules/x"))

    def test_private_keys_stay_hidden_without_ripgrep(self):
        self.write("k.pem", "PEMNEED\n")
        res = execute_batch_search([{"query": "PEMNEED"}], cwd=self.root)["results"]
        self.assertEqual(res[0]["count"], 0)


class TestBundleContent(_Workspace):
    def setUp(self):
        super().setUp()
        self.write("x.py", "import json\nimport os\n\ndef fx():\n    import json\n    return json\n\ndef gx():\n    return 1\n")
        self.write("y.py", "import json\nimport os\n\ndef fy():\n    return 2\n")

    def test_ranges_are_verbatim(self):
        self.write("w.py", "import json\n\ndef fw():\n    return 3\n")
        text = self.read(targets=[
            {"path": "x.py", "start_line": 1, "end_line": 6},
            {"path": "y.py", "symbol": "fy"}, {"path": "w.py", "symbol": "fw"},
        ])
        self.assertIn("// --- L1-L6\nimport json\nimport os\n\ndef fx():\n    import json\n    return json", text)

    def test_symbol_body_keeps_its_local_import(self):
        text = self.read(targets=[{"path": "x.py", "symbol": "fx"}, {"path": "y.py", "symbol": "fy"}])
        self.assertIn("def fx():\n    import json\n    return json", text)

    def test_range_and_symbol_of_one_file_are_both_returned(self):
        text = self.read(targets=[
            {"path": "x.py", "start_line": 1, "end_line": 1}, {"path": "x.py", "symbol": "gx"},
        ])
        self.assertIn("// --- L1-L1", text)
        self.assertIn("def gx():\n    return 1", text)

    def test_range_past_the_end_says_so(self):
        text = self.read(targets=[{"path": "y.py", "start_line": 900, "end_line": 950}])
        self.assertIn("past the end of the file (5 lines)", text)


class TestDeliveredStateAfterFold(_Workspace):
    def setUp(self):
        super().setUp()
        self.text = "".join(f"line {i} = {i}\n" for i in range(80))
        self.write("z.txt", self.text)
        from tokensafe import delta_read
        delta_read.reset_delta_cache()

    def test_compaction_forgets_line_windows_and_the_diff_base(self):
        from tokensafe.mcp.context_tools import _forget_deliveries

        self.read(path="z.txt", start_line=5, end_line=60)
        self.assertIn("already delivered", self.read(path="z.txt", start_line=5, end_line=60))
        _forget_deliveries()
        self.assertIn("line 5 = 5\n", self.read(path="z.txt", start_line=6, end_line=60))

        self.read(path="z.txt", force_full=True)
        _forget_deliveries()
        self.write("z.txt", self.text.replace("line 7 ", "LINE 7 "))
        self.assertIn("line 30 = 30\n", self.read(path="z.txt"))

    def test_diff_goes_only_to_the_conversation_that_read_the_file(self):
        from tokensafe import mcp_server

        with patch.object(mcp_server, "_delivered_session_id", lambda: "conv:one"):
            self.read(path="z.txt")
        self.write("z.txt", self.text.replace("line 7 ", "LINE 7 "))
        with patch.object(mcp_server, "_delivered_session_id", lambda: "conv:two"):
            self.assertIn("line 30 = 30\n", self.read(path="z.txt"))


class TestIndexRetention(_Workspace):
    DAY = 86400

    def make(self, name, root_dir, rows=0, age_days=2.0):
        root = os.path.join(self.base, name)
        os.makedirs(root, exist_ok=True)
        index = ContextIndex(root)
        con = sqlite3.connect(index.db_path)
        with con:
            if root_dir:
                con.execute("INSERT OR REPLACE INTO graph_meta VALUES ('root_dir', ?)", (root_dir,))
            for i in range(rows):
                con.execute("INSERT INTO file_meta VALUES (?, 1, 1)", (f"f{i}",))
        con.close()
        self.age(index.db_path, age_days)
        return index.db_path

    def age(self, path, days):
        stamp = time.time() - days * self.DAY
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.utime(path + suffix, (stamp, stamp))

    def test_only_dead_idle_indexes_are_removed(self):
        gone = os.path.join(self.base, "deleted-worktree")
        dead = self.make("a", gone)
        empty = self.make("b", None)
        recent = self.make("c", gone, age_days=0.5)
        live = self.make("d", self.root)
        text_only = self.make("e", None, rows=1)
        unmounted = self.make("f", "/Volumes/ts-not-mounted/repo")
        ContextIndex.prune()
        kept = {p: os.path.exists(p) for p in (dead, empty, recent, live, text_only, unmounted)}
        self.assertEqual(kept, {dead: False, empty: False, recent: True, live: True,
                                text_only: True, unmounted: True})

    def test_an_open_index_survives(self):
        dead = self.make("a", os.path.join(self.base, "deleted-worktree"), age_days=60)
        con = sqlite3.connect(dead)
        self.addCleanup(con.close)
        con.execute("SELECT count(*) FROM graph_meta").fetchone()
        self.age(dead, 60)
        ContextIndex.prune()
        self.assertTrue(os.path.exists(dead))

    def test_recent_wal_counts_as_use(self):
        path = self.make("a", self.root, age_days=60)
        with open(path + "-wal", "wb") as fh:
            fh.write(b"\0" * 64)
        self.assertLess(time.time() - context_index._index_usage(path)[0], 60)

    def test_large_free_space_is_returned(self):
        path = index_db_path(self.root)
        ContextIndex(self.root)
        con = sqlite3.connect(path)
        with con:
            con.execute("INSERT OR REPLACE INTO graph_meta VALUES ('maintenance_version', ?)",
                        (str(context_index.INDEX_MAINTENANCE_VERSION),))
            con.execute("CREATE TABLE pad (b BLOB)")
            con.executemany("INSERT INTO pad VALUES (?)", [(b"x" * 100000,)] * 20)
        with con:
            con.execute("DROP TABLE pad")
        con.close()
        with patch.object(context_index, "_COMPACT_MIN_FREE_BYTES", 1024 * 1024):
            self.assertEqual(ContextIndex._maintain_db(path)["status"], "skipped")
            self.assertGreater(ContextIndex._maintain_db(path, compact=True)["freed_bytes"], 1_000_000)

    def test_connections_bound_the_wal(self):
        con = ContextIndex(self.root)._connect()
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA journal_size_limit").fetchone()[0],
                         context_index.WAL_SIZE_LIMIT_BYTES)

    def test_skeleton_cache_is_pruned_by_its_writer(self):
        cache = os.path.join(self.base, "skeletons")
        os.makedirs(cache)
        old = os.path.join(cache, "old_x.py")
        open(old, "w").close()
        self.age(old, 60)
        src = self.write("s.py", "".join(
            f"def f{i}(a):\n    b = a + {i}\n    c = b * 2\n    d = c - a\n    return b + c + d\n\n" for i in range(80)))
        with patch.object(Skeletonizer, "CACHE_DIR", cache):
            path, _orig, _skel = Skeletonizer.get_skeleton_file(src)
            self.assertTrue(path and os.path.exists(path))
            self.assertFalse(os.path.exists(old))
            self.age(old, 0) if os.path.exists(old) else None
            self.assertTrue(os.path.exists(os.path.join(cache, ".pruned")))


class TestOutlineAndTelemetry(_Workspace):
    def test_class_outline_names_every_statement(self):
        from tokensafe.intra_symbol import outline_python_class

        code = ("class Big:\n    class Inner:\n        z = 1\n    TABLE = {\n        'a': 1,\n    }\n"
                "    if True:\n        flag = 1\n"
                + "".join(f"    def m{i}(self):\n        first_value = {i}\n        second_value = first_value + 1\n"
                          "        third_value = second_value + first_value\n        return third_value\n" for i in range(40)))
        text = outline_python_class(code, "Big")[0]
        self.assertIn("class Inner:  # [L2-L3]", text)
        self.assertIn("TABLE = { ...  # [L4-L6]", text)
        self.assertIn("if True:  # [L7-L8]", text)

    def test_missing_team_consent_is_not_an_error(self):
        from tokensafe import distiller_cache

        with patch.object(distiller_cache, "_ts_record_swallowed") as recorded, \
             patch("tokensafe.consent.Consent.team_cache_enabled", return_value=False), \
             patch.object(distiller_cache.DistillationCache, "_db_path", os.path.join(self.base, "m.db")):
            distiller_cache.DistillationCache.get("fix the parser please, unseen prompt")
            distiller_cache.DistillationCache.set("fix the parser please, unseen prompt", "(task)")
        recorded.assert_not_called()

    def test_mid_size_symbol_read_is_a_numbered_slice(self):
        self.write("m.py", "".join(f"def f{i}():\n    return {i}\n\n" for i in range(70)))
        self.scan()
        text = self.read(path="m.py", symbol="f60")
        self.assertIn("--- L181-L182", text)
        self.assertNotIn("def f10(", text)
        self.assertIn("69 other declaration(s)", text)


class TestHostCompaction(_Workspace):
    """The client compacts by itself; only its transcript says so."""

    BOUNDARY = {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "auto"}}

    def setUp(self):
        super().setUp()
        from tokensafe import delta_read, mcp_server, transcript_recall
        from tokensafe.mcp import protocol

        delta_read.reset_delta_cache()
        protocol._clear_query_delta_cache()
        for store in (mcp_server._LAST_READ_WINDOWS, mcp_server._IN_PROCESS_DELIVERED, transcript_recall._COMPACTION_SEEN):
            store.clear()
        client = patch.object(mcp_server, "_MCP_CLIENT_NAME", "claude-code")
        client.start()
        self.addCleanup(client.stop)
        self.transcript = self.write("conv.jsonl", "", root=self.base)
        self.add({"type": "user", "message": "hi"})
        transcript_recall.remember_session("conv", self.transcript, agent="claude_code", cwd=self.root)
        self.write("z.txt", "".join(f"line {i} = {i}\n" for i in range(80)))

    def add(self, record, path=None):
        os.makedirs(os.path.dirname(path or self.transcript), exist_ok=True)
        with open(path or self.transcript, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    def call(self, tool, **args):
        from tokensafe.host_session import record_tool_call

        args = {"root": self.root, **args}
        record_tool_call("conv", self.root, "claude_code", "mcp__tokensafe__" + tool, args)
        return handle_tool_call(tool, args)["content"][0]["text"]

    def range(self):
        return self.call("smart_read_file", path="z.txt", start_line=5, end_line=60)

    def test_reads_are_delivered_again_after_a_host_compaction(self):
        whole = self.call("smart_read_file", path="z.txt")
        self.assertIn("line 30 = 30\n", whole)
        self.assertNotIn("line 30 = 30\n", self.call("smart_read_file", path="z.txt"))
        self.add(self.BOUNDARY)
        self.assertIn("line 30 = 30\n", self.call("smart_read_file", path="z.txt"))

    def test_line_ranges_too_and_only_once_per_compaction(self):
        self.range()
        self.assertIn("already delivered", self.range())
        self.add(self.BOUNDARY)
        self.assertIn("line 30 = 30\n", self.range())  # nor is it a "loop"
        self.add({"type": "assistant", "message": "ok"})
        self.assertIn("already delivered", self.range())

    def test_a_restarted_server_sees_a_compaction_it_missed(self):
        from tokensafe import mcp_server, transcript_recall

        self.range()
        mcp_server._flush_delivered_snapshot()
        self.add(self.BOUNDARY)
        transcript_recall._COMPACTION_SEEN.clear()
        mcp_server._LAST_READ_WINDOWS.clear()
        mcp_server._DELIVERED_SESSION = ""
        mcp_server._DELIVERED_SESSION_CACHE.clear()
        self.assertIn("line 30 = 30\n", self.range())

    def test_subagent_start_and_compaction_count(self):
        agent = os.path.join(self.base, "conv", "subagents", "agent-a1.jsonl")
        self.range()
        self.add({"type": "user", "message": "task"}, agent)
        self.assertIn("line 30 = 30\n", self.range())
        self.assertIn("already delivered", self.range())
        self.add(self.BOUNDARY, agent)
        self.assertIn("line 30 = 30\n", self.range())

    def test_a_subagent_with_its_own_window_leaves_the_parent_alone(self):
        from tokensafe import transcript_recall
        from tokensafe.loop_detector import LoopDetector

        agent = os.path.join(self.base, "conv", "subagents", "agent-a1.jsonl")
        self.range()
        self.add({"type": "user", "message": "task"}, agent)
        transcript_recall.remember_session("conv:subagent:a1", agent, agent="claude_code", cwd=self.root)
        self.assertIn("already delivered", self.range())
        self.add(self.BOUNDARY, agent)
        LoopDetector.reset_session("conv:conv")  # as a new prompt does
        self.assertIn("already delivered", self.range())

    def test_parallel_readers_are_not_a_loop(self):
        from tokensafe.host_session import record_tool_call

        args = {"root": self.root, "path": "z.txt", "start_line": 5, "end_line": 60}
        for n in range(4):
            record_tool_call(f"conv:subagent:a{n}", self.root, "claude_code", "mcp__tokensafe__smart_read_file", args)
            self.assertIn("line 30 = 30\n", handle_tool_call("smart_read_file", dict(args))["content"][0]["text"])

    def test_the_same_call_from_two_windows_at_once_is_answered_in_full(self):
        from tokensafe.host_session import record_tool_call

        args = {"root": self.root, "path": "z.txt", "start_line": 5, "end_line": 60}
        for _ in range(3):
            for window in ("conv:subagent:a1", "conv:subagent:a2"):
                record_tool_call(window, self.root, "claude_code", "mcp__tokensafe__smart_read_file", args)
            self.assertIn("line 30 = 30\n", handle_tool_call("smart_read_file", dict(args))["content"][0]["text"])
        # The parent's own, different read is still remembered.
        self.call("smart_read_file", path="z.txt", start_line=5, end_line=50)
        self.assertIn("already delivered", self.call("smart_read_file", path="z.txt", start_line=5, end_line=50))

    def test_a_search_answered_to_one_window_is_not_a_repeat_for_another(self):
        from tokensafe.host_session import record_tool_call

        for i in range(12):
            self.write(f"m{i}.py", "needle_value = 'some long enough line of text here'\n")
        args = {"root": self.root, "query": "needle_value", "scope": "all", "max_results": 20}
        for window in ("conv", "conv:subagent:a1"):
            record_tool_call(window, self.root, "claude_code", "mcp__tokensafe__scoped_search", args)
            self.assertIn("m3.py", handle_tool_call("scoped_search", dict(args))["content"][0]["text"], window)

    def test_repeated_search_is_answered_in_full_after_a_compaction(self):
        for i in range(12):
            self.write(f"m{i}.py", "needle_value = 'some long enough line of text here'\n")
        first = self.call("scoped_search", query="needle_value", scope="all", max_results=20)
        self.assertIn("m3.py", first)
        self.assertNotIn("m3.py", self.call("scoped_search", query="needle_value", scope="all", max_results=20))
        self.add(self.BOUNDARY)
        self.assertIn("m3.py", self.call("scoped_search", query="needle_value", scope="all", max_results=20))

    def test_boundary_formats_and_quotes(self):
        from tokensafe.transcript_recall import context_was_replaced

        self.assertTrue(context_was_replaced("conv"))
        for record, expected in (
            ({"type": "compacted", "payload": {}}, True),
            ({"type": "CHECKPOINT", "step_index": 4}, True),
            ({"type": "user", "text": json.dumps(self.BOUNDARY)}, False),
            ({"type": "user", "toolUseResult": {"subtype": "compact_boundary"}}, False),
        ):
            self.add(record)
            self.assertEqual(context_was_replaced("conv"), expected, record)
        self.assertFalse(context_was_replaced("conv"))
        self.assertFalse(context_was_replaced("unknown"))
        with open(self.transcript, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(self.BOUNDARY))  # no newline yet
        self.assertFalse(context_was_replaced("conv"))
        with open(self.transcript, "a", encoding="utf-8") as fh:
            fh.write("\n")
        self.assertTrue(context_was_replaced("conv"))


class TestOtherSessions(_Workspace):
    def test_a_read_is_never_answered_with_another_sessions_digest(self):
        from tokensafe import mcp_server

        self.write("big.py", "".join(f"def f{i}():\n    return {i}\n" for i in range(60)))
        for args in ({}, {"start_line": 1, "end_line": 60}):
            with patch.object(mcp_server, "_mcp_session_id", lambda: "mcp:one"):
                self.read(path="big.py", **args)
            with patch.object(mcp_server, "_mcp_session_id", lambda: "mcp:two"):
                text = self.read(path="big.py", **args)
            self.assertNotIn("Shared Workset", text)
            self.assertIn("def f20(", text)


class TestSystemDirectories(_Workspace):
    def test_batch_search_refuses_system_trees(self):
        for path in ("/etc", "/etc/ssh", "/private/etc", "/var/log", "/usr/bin", "/dev"):
            res = handle_tool_call("scoped_search", {"root": self.root, "queries": [{"query": "root", "path": path}]})
            self.assertTrue(res.get("isError"), path)
            self.assertNotIn("match(es)", res["content"][0]["text"])

    @unittest.skipIf(os.name == "nt", "POSIX paths")
    def test_projects_and_plugin_folders_stay_usable(self):
        from tokensafe.paths import is_plugin_or_system_dir

        for path in ("/usr/src/app", "/usr/local/src/app", "/opt/app", "/srv/app", "/var/www/site",
                     "/var/folders/ab/T/x", "/private/tmp/x", "/Users/me/.claude/plugins/mine", "/Users/me/etc",
                     "/System/Volumes/Data/Users/me/app", "/Library/WebServer/Documents", "/etcetera"):
            self.assertFalse(is_plugin_or_system_dir(path), path)
        plugin = self.write(".claude/plugins/mine/hook.py", "plugin_needle = 1\n", root=self.base)
        res = handle_tool_call("scoped_search", {
            "root": self.root, "queries": [{"query": "plugin_needle", "path": os.path.dirname(plugin)}]})
        self.assertIn("plugin_needle = 1", res["content"][0]["text"])


class TestRegexIsBounded(_Workspace):
    EVIL = r"(a+)+$"

    def setUp(self):
        super().setUp()
        self.write("a_good.txt", "aaa\n")
        self.write("m_trap.txt", "x\n" + "a" * 60 + "!\n")

    def test_single_search_stops_and_says_where(self):
        for kw in ({}, {"target_file": os.path.join(self.root, "m_trap.txt")}):
            started = time.monotonic()
            res = self.search(self.EVIL, use_regex=True, scope="all", **kw)
            self.assertLess(time.monotonic() - started, 8)
            self.assertTrue(res["partial"])
            self.assertIn("ran out of time in `m_trap.txt", res["markdown"])

    def test_batch_without_ripgrep_stops_and_keeps_other_answers(self):
        with patch.object(batch_search.shutil, "which", lambda name: None):
            started = time.monotonic()
            res = execute_batch_search(queries=[
                {"pattern": self.EVIL, "type": "regex"}, {"pattern": "aaa!", "type": "text"}], cwd=self.root, deadline_s=2.0)
        self.assertLess(time.monotonic() - started, 6)
        self.assertIn("ran out of time in `m_trap.txt`", res["summary_md"])
        self.assertIn("a_good.txt", res["summary_md"])
        self.assertIn("`m_trap.txt:2`", res["summary_md"])

    def test_a_runaway_regex_is_stopped_without_crashing_python(self):
        from tokensafe import regex_guard
        self.assertNotIn("faulthandler.dump", regex_guard._WORKER)
        guarded = regex_guard.compile_guarded(r"(a+)+$", 0, 0.5)
        started = []
        real = regex_guard.subprocess.Popen
        with patch.object(regex_guard.subprocess, "Popen", side_effect=lambda *a, **k: started.append(real(*a, **k)) or started[-1]):
            with self.assertRaises(regex_guard.RegexStopped) as stopped:
                guarded.search("a" * 60 + "!")
        self.assertTrue(stopped.exception.timed_out)
        self.assertIsNone(guarded._timer)
        self.assertNotIn(started[0].returncode, (None, 0, -11))

    @unittest.skipUnless(hasattr(__import__("signal"), "setitimer"), "needs SIGALRM")
    def test_the_regex_child_ends_itself_when_nobody_kills_it(self):
        import signal
        from tokensafe import regex_guard
        guarded = regex_guard.compile_guarded(r"(a+)+$", 0, 1)
        with patch.object(regex_guard.threading, "Timer"):
            with self.assertRaises(regex_guard.RegexStopped):
                proc = []
                real = regex_guard.subprocess.Popen
                with patch.object(regex_guard.subprocess, "Popen", side_effect=lambda *a, **k: proc.append(real(*a, **k)) or proc[-1]):
                    with patch.object(regex_guard.GuardedPattern, "close", lambda self: proc[0].wait(10)):
                        guarded.search("a" * 60 + "!")
        self.assertEqual(proc[0].returncode, -signal.SIGALRM)
        guarded.close()

    def test_results_match_the_plain_engine(self):
        import re

        from tokensafe import regex_guard

        texts = ["def foo(a):", "\tИмя = 1", "", "a\x0cb", "x\ud800y", "foo" * 50]
        for source in (r"fo+", r"^\s*\w+", r"(?<=f)o{2}", r"x.y", r"(\w)\1*$"):
            guarded = regex_guard.compile_guarded(source, re.IGNORECASE, 5)
            try:
                for text in texts:
                    want, got = re.search(source, text, re.IGNORECASE), guarded.search(text)
                    self.assertEqual(*((m and (m.start(), m.end(), m.group(0))) for m in (want, got)))
            finally:
                regex_guard.close(guarded)

    def test_a_process_that_cannot_start_is_reported(self):
        from tokensafe import regex_guard

        with patch.object(regex_guard.subprocess, "Popen", side_effect=OSError("no")):
            res = self.search("a+x?", use_regex=True, scope="all")
        self.assertTrue(res["partial"])
        self.assertIn("regex process failed", res["markdown"])


class TestStashOutlineAndCacheLimits(_Workspace):
    def test_stash_pages_count_newlines_only(self):
        from tokensafe.stash import retrieve_block_page, stash_block

        ref, _marker = stash_block("one\x0cstill one\ntwo\u2028still two\nthree\n", source="t")
        self.assertEqual(retrieve_block_page(ref, offset=1, limit=1)[:2], ("two\u2028still two\n", 3))

    def test_outlines_keep_decorators(self):
        from tokensafe.intra_symbol import outline_brace_class, outline_python_class

        body = "".join(f"        v{j} = {j} + first_value_of_this_method\n" for j in range(6))
        code = "class Big:\n    @property\n    def size(self):\n" + body + "    @route(\n        '/x',\n    )\n    def go(self):\n" + body
        code += "".join(f"    def m{i}(self):\n{body}" for i in range(25))
        text = outline_python_class(code, "Big")[0]
        self.assertIn("    @property\n    def size(self):", text)
        self.assertIn("@route( ...  # [L10-L12]", text)
        ts = "class Big {\n  @HostListener('click')\n  onClick() {\n" + "    doSomethingUseful(this.value);\n" * 6 + "  }\n"
        ts += "".join(f"  m{i}() {{\n" + "    doSomethingUseful(this.value);\n" * 6 + "  }\n" for i in range(25)) + "}\n"
        self.assertIn("  @HostListener('click')\n  onClick();", outline_brace_class(ts, "Big")[0])

    def test_distillation_cache_drops_the_oldest_rows(self):
        from tokensafe.distiller_cache import DistillationCache as Cache

        db = os.path.join(self.base, "m.db")
        with patch.object(Cache, "_db_path", db), patch.object(Cache, "_MAX_SQLITE_ENTRIES", 20), \
             patch("tokensafe.consent.Consent.team_cache_enabled", return_value=False):
            for i in range(50):
                Cache.set(f"prompt number {i} about parsing", f"(task {i})")
        con = sqlite3.connect(db)
        self.addCleanup(con.close)
        rows = [r[0] for r in con.execute("SELECT distilled_text FROM distillation_cache ORDER BY rowid")]
        self.assertLessEqual(len(rows), 20)
        self.assertEqual(rows[-1], "(task 49)")


if __name__ == "__main__":
    unittest.main()
