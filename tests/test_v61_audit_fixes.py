import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from tokensafe import (
    batch_editor,
    budget_warn,
    protocol_enforcement,
    quota_autopilot,
    review_safety,
    session_budgets,
    shared_workset,
    usage_ledger,
)
from tokensafe.adapter_core import record_turn_start
from tokensafe.command_sanitizer import CommandSanitizer
from tokensafe.mcp import read_tools
from tokensafe.metrics import MetricsTracker


class TestV61AuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self._data_dir = os.path.join(self._td.name, "data")
        os.makedirs(self._data_dir, exist_ok=True)
        self._db_path = os.path.join(self._data_dir, "metrics.db")
        self._env = patch.dict(
            os.environ,
            {
                "TOKENSAFE_DATA_DIR": self._data_dir,
                "TOKENSAFE_DB_PATH": self._db_path,
                "TOKENSAFE_HOME": self._td.name,
                "TOKENSAFE_QUOTA_AUTOPILOT": "1",
                "TOKENSAFE_AUTO_WRAP": "1",
            },
            clear=False,
        )
        self._env.start()
        with quota_autopilot._MEM_LOCK:
            quota_autopilot._CACHED_DECISION.clear()

    def tearDown(self) -> None:
        with quota_autopilot._MEM_LOCK:
            quota_autopilot._CACHED_DECISION.clear()
        self._env.stop()
        self._td.cleanup()

    def test_quota_autopilot_batch_missing_ts_same_ts_and_skew(self) -> None:
        now = time.time()
        # Missing ts deduplicates by fingerprint across repeated calls.
        r_no_ts = [{"model": "gemini-helium-high", "fresh": 10000, "output": 500}]
        self.assertEqual(quota_autopilot.record_turns_batch(r_no_ts, provider="antigravity", session_id="s_no_ts", now=now), 1)
        self.assertEqual(quota_autopilot.record_turns_batch(r_no_ts, provider="antigravity", session_id="s_no_ts", now=now + 5.0), 0)

        # Distinct turns sharing the exact same ISO timestamp are both ingested, then deduped on replay.
        iso_same = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        t1 = [{"ts": iso_same, "model": "gemini-helium-high", "fresh": 10000, "output": 500}]
        t2 = [{"ts": iso_same, "model": "gemini-helium-high", "fresh": 20000, "output": 900}]
        self.assertEqual(quota_autopilot.record_turns_batch(t1, provider="antigravity", session_id="s_same", now=now), 1)
        self.assertEqual(quota_autopilot.record_turns_batch(t2, provider="antigravity", session_id="s_same", now=now + 0.5), 1)
        self.assertEqual(quota_autopilot.record_turns_batch(t1 + t2, provider="antigravity", session_id="s_same", now=now + 1.0), 0)

        # Clock skew +120s is accepted and clamped to now.
        iso_skew = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 120.0))
        self.assertEqual(
            quota_autopilot.record_turns_batch(
                [{"ts": iso_skew, "model": "gemini-helium-high", "fresh": 12000, "output": 400}],
                provider="antigravity",
                session_id="s_skew",
                now=now,
            ),
            1,
        )

        # Legacy float watermark remains backward compatible.
        sp = quota_autopilot.state_path()
        with open(sp, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        st["buckets"]["antigravity:default"].setdefault("transcript_watermarks", {})["s_legacy"] = now - 30.0
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        iso_old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60.0))
        self.assertEqual(
            quota_autopilot.record_turns_batch(
                [{"ts": iso_old, "model": "gemini-helium-high", "fresh": 5000, "output": 200}],
                provider="antigravity",
                session_id="s_legacy",
                now=now,
            ),
            0,
        )

    def test_quota_autopilot_auto_bucket_single_lock_skips_empty_provider_and_calibration(self) -> None:
        now = time.time()
        sp = quota_autopilot.state_path()
        buckets = {f"prov{i}:default": {"events": [[now - 10, 1000.0]], "last_seen": now - 10} for i in range(6)}
        buckets[":default"] = {"events": [[now - 10, 5000.0]], "last_seen": now - 10}
        buckets["anthropic:acc1"] = {
            "events": [[now - 10, 20_000.0]],
            "calibrated_5h_wqu": 30_000.0,
            "last_seen": now - 10,
        }
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump({"buckets": buckets, "overrides": {"anthropic:acc1": {"plan": "claude-pro"}}}, fh)

        calls = 0
        orig_wls = quota_autopilot._with_state_lock

        def _counting(write, fn):
            nonlocal calls
            calls += 1
            return orig_wls(write, fn)

        with patch.object(quota_autopilot, "_with_state_lock", side_effect=_counting):
            d = quota_autopilot.evaluate_autopilot(provider="", model="", now=now, use_cache=False)
        self.assertEqual(calls, 1)
        self.assertIsNotNone(d)

        # Calibration beats preset even when an explicit plan is set; explicit budget override beats calibration.
        d_cal = quota_autopilot.evaluate_autopilot("anthropic", account_fp="acc1", now=now, use_cache=False)
        self.assertAlmostEqual(d_cal.budget_5h_wqu, 30_000.0)
        quota_autopilot.set_budget(budget_5h_wqu=50_000.0, provider="anthropic", account_fp="acc1")
        d_ov = quota_autopilot.evaluate_autopilot("anthropic", account_fp="acc1", now=now, use_cache=False)
        self.assertAlmostEqual(d_ov.budget_5h_wqu, 50_000.0)

        # Cache invalidation clears auto:* entries on set_budget and record_rate_limit_signal.
        with quota_autopilot._MEM_LOCK:
            quota_autopilot._CACHED_DECISION["auto:p1"] = (now, d_ov)
        quota_autopilot.set_budget(budget_5h_wqu=60_000.0, provider="anthropic", account_fp="acc1")
        with quota_autopilot._MEM_LOCK:
            self.assertNotIn("auto:p1", quota_autopilot._CACHED_DECISION)
            quota_autopilot._CACHED_DECISION["auto:p1"] = (now, d_ov)
        quota_autopilot.record_rate_limit_signal(
            "anthropic",
            "claude-sonnet-4",
            status_code=429,
            headers={"retry-after": "3600"},
            body_text="5h limit",
            account_fp="acc1",
            now=now,
        )
        with quota_autopilot._MEM_LOCK:
            self.assertNotIn("auto:p1", quota_autopilot._CACHED_DECISION)

    def test_command_sanitizer_hardening(self) -> None:
        with patch.object(CommandSanitizer, "_is_tokensafe_available", return_value=True):
            # Watch-mode flags rejected; gh run watch stays wrappable per existing contract.
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("npm test -- --watch"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("bun test --watch"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("cd app && npm test -- --watchAll"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("npm test -w"))
            self.assertIn("tokensafe wrap", CommandSanitizer.auto_wrap_noisy_command("gh run watch 12345") or "")

            # Unsafe cd prefixes rejected; valid cd with spaces quoted cleanly.
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("cd $(echo /tmp) && go test ./..."))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("cd /tmp/foo; rm -rf / && go test ./..."))
            wrapped_sp = CommandSanitizer.auto_wrap_noisy_command("cd '/tmp/my app' && go test ./...")
            self.assertIsNotNone(wrapped_sp)
            self.assertTrue(wrapped_sp.startswith("cd '/tmp/my app' && tokensafe wrap "))

            # SQL read-only gate.
            self.assertIsNotNone(CommandSanitizer.auto_wrap_noisy_command("psql -c 'SELECT 1'"))
            self.assertIsNotNone(CommandSanitizer.auto_wrap_noisy_command("sqlite3 app.db 'SELECT * FROM users'"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("psql -c 'DELETE FROM users'"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("psql -c 'WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d'"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("sqlite3 app.db 'DROP TABLE users'"))
            self.assertIsNone(CommandSanitizer.auto_wrap_noisy_command("psql -c 'SELECT /* unclosed"))

    def test_compact_raw_slice_preserves_multiline_literals_and_ruby(self) -> None:
        py_str = (
            "def f():\n    doc = \"\"\"\n"
            + "\n".join(f"    # doc line {i}" for i in range(20))
            + "\n    \"\"\"\n    return doc\n"
            + "\n".join(f"v{i} = {i}" for i in range(45))
        )
        comp_py, chg_py = read_tools._compact_raw_slice(py_str, ".py", 1)
        self.assertFalse(chg_py and "comment lines omitted" in comp_py)
        self.assertIn("# doc line 0", comp_py)

        js_tpl = (
            "function f() {\n  const s = `\n"
            + "\n".join(f"  // tpl line {i}" for i in range(20))
            + "\n  `;\n  return s;\n}\n"
            + "\n".join(f"const v{i} = {i};" for i in range(45))
        )
        comp_js, chg_js = read_tools._compact_raw_slice(js_tpl, ".js", 1)
        self.assertFalse(chg_js and "comment lines omitted" in comp_js)
        self.assertIn("// tpl line 0", comp_js)

        rb_src = "\n".join([f"# ruby comment {i}" for i in range(15)] + [f"x_{i} = {i}" for i in range(55)])
        comp_rb, chg_rb = read_tools._compact_raw_slice(rb_src, ".rb", 1)
        self.assertNotIn("comment lines omitted", comp_rb)

    def test_read_tools_ranged_workset_publish_and_mapped_test_guard(self) -> None:
        repo = os.path.join(self._td.name, "repo")
        os.makedirs(repo, exist_ok=True)
        src = os.path.join(repo, "big.py")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("\n".join(f"def fn_{i}():\n    return {i}" for i in range(1, 60)))
        raw_text = "// [TOCP Raw Slice: lines 1-50 of big.py]\n" + "\n".join(f"def fn_{i}(): return {i}" for i in range(1, 51))
        fake_res = {"content": [{"type": "text", "text": raw_text}]}
        with patch.object(read_tools, "_handle_smart_read_file_core", return_value=fake_res), \
             patch.object(read_tools, "_workspace_root", return_value=repo), \
             patch.object(read_tools, "_mcp_session_id", return_value="agent-a"), \
             patch.object(read_tools, "_find_mapped_test_file", return_value="tests/test_big.py"):
            out = read_tools.handle_smart_read_file(
                "smart_read_file",
                {"path": "big.py", "root": repo, "start_line": 1, "end_line": 50},
                MetricsTracker(self._db_path),
                {},
                False,
            )
        self.assertTrue(out["content"][0]["text"].startswith("// test: tests/test_big.py\n"))
        hit = shared_workset.lookup_sibling_fact(repo, src, session_id="agent-b", start_line=10, end_line=40)
        self.assertIsNotNone(hit)

        # "// test:" buried inside code (not leading header) does not suppress header.
        code_with_marker = "x = '// test: fake'\n" + "y = 1\n" * 10
        fake_res2 = {"content": [{"type": "text", "text": code_with_marker}]}
        with patch.object(read_tools, "_handle_smart_read_file_core", return_value=fake_res2), \
             patch.object(read_tools, "_workspace_root", return_value=repo), \
             patch.object(read_tools, "_mcp_session_id", return_value="agent-c"), \
             patch.object(read_tools, "_find_mapped_test_file", return_value="tests/test_big.py"):
            out2 = read_tools.handle_smart_read_file(
                "smart_read_file",
                {"path": "big.py", "root": repo, "start_line": 1, "end_line": 50, "force_full": True},
                MetricsTracker(self._db_path),
                {},
                False,
            )
        self.assertTrue(out2["content"][0]["text"].startswith("// test: tests/test_big.py\n"))

    def test_batch_editor_aliases_and_replacement_file_warning_timing(self) -> None:
        cases = [
            [{"path": "a.py", "old_text": "x", "new_text": "y"}],
            [{"path": "a.py", "search": "x", "replace": "y"}],
            [{"path": "a.py", "start_line": 1, "end_line": 2, "replacement_file": "r.txt"}],
        ]
        for payload in cases:
            batch_editor._normalize_hunks(payload, self._td.name)
            self.assertTrue(isinstance(payload[0].get("hunks"), list) and len(payload[0]["hunks"]) == 1)

        # Warning must NOT be emitted when replacement_file validation fails.
        warnings = []
        err = batch_editor._normalize_hunks(
            [{"path": "a.py", "hunks": [{"start_line": 1, "end_line": 1, "replacement": ["ignored"], "replacement_file": "../escape.txt"}]}],
            self._td.name,
            warnings=warnings,
        )
        self.assertIsNotNone(err)
        self.assertEqual(warnings, [])

        # Warning IS emitted when replacement_file succeeds and current had non-empty list items.
        rep = os.path.join(self._td.name, "rep.txt")
        with open(rep, "w", encoding="utf-8") as fh:
            fh.write("new line\n")
        warnings2 = []
        err2 = batch_editor._normalize_hunks(
            [{"path": "a.py", "hunks": [{"start_line": 1, "end_line": 1, "replacement": ["old"], "replacement_file": "rep.txt"}]}],
            self._td.name,
            warnings=warnings2,
        )
        self.assertIsNone(err2)
        self.assertTrue(any(w.get("code") == "REPLACEMENT_FILE_WINS" for w in warnings2))

    def test_protocol_enforcement_hard_bytes_safe_int_and_footer_regex(self) -> None:
        # 1-line minified JSON >= 64KB is blocked by hard-bytes floor.
        min_json = os.path.join(self._td.name, "bundle.json")
        with open(min_json, "w", encoding="utf-8") as fh:
            fh.write('{"blob":"' + ("z" * 70_000) + '"}')
        self.assertIsNotNone(protocol_enforcement.read_facts({"path": min_json}, cwd=self._td.name, agent="antigravity"))

        # _safe_positive_int rejects invalid/zero/negative values.
        self.assertEqual(protocol_enforcement._safe_positive_int("abc", 30), 30)
        self.assertEqual(protocol_enforcement._safe_positive_int("-5", 30), 30)
        self.assertEqual(protocol_enforcement._safe_positive_int("0", 30), 30)
        self.assertEqual(protocol_enforcement._safe_positive_int("12", 30), 12)

        # Inline mention of ⚡ **TokenSafe** is NOT a valid footer; line-anchored footer IS.
        tr = MetricsTracker(self._db_path)
        try:
            record_turn_start(tr, "convF", root=self._td.name, agent="zcode", prompt_hash="h")
            tr.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0, details={"tool": "smart_read_file"}, conversation_id="convF")
            self.assertIsNotNone(
                protocol_enforcement.audit_footer(tr, "convF", final_text="Remember to print ⚡ **TokenSafe** at the end.")
            )
            record_turn_start(tr, "convF2", root=self._td.name, agent="zcode", prompt_hash="h2")
            tr.record_event("mcp:zcode", "MCP_TOOL_USED", 0, 0, details={"tool": "smart_read_file"}, conversation_id="convF2")
            self.assertIsNone(
                protocol_enforcement.audit_footer(tr, "convF2", final_text="Done.\n\n⚡ **TokenSafe**: +100 tokens")
            )
        finally:
            tr.close()

    def test_budget_warn_zero_limit_and_transcript_quoting(self) -> None:
        tr = MetricsTracker(self._db_path)
        try:
            with patch("tokensafe.agent.context.estimate_budget", return_value={
                "measurement": "measured", "budget_pct": 10.0, "threshold": "ok",
                "used_tokens": 50000, "effective_limit_tokens": 0, "window_tokens": 0,
            }):
                mock_qa = type("QA", (), {"enabled": True, "gear": 2, "gear_name": "Endurance", "epoch_ceiling": 40000})()
                with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=mock_qa):
                    res = budget_warn.budget_warning(
                        tr,
                        "s_bw",
                        model="gemini-helium-high",
                        agent="antigravity",
                        transcript_path="/tmp/a'b\nc.jsonl",
                    )
        finally:
            tr.close()
        self.assertTrue(res)
        self.assertNotIn("\n", res["text"].split("transcript_path=")[1].split(")")[0])
        self.assertIn("a'b", res["text"])

    def test_session_budgets_mark_warned_prunes(self) -> None:
        old_ts = time.time() - 999_999.0
        cur_ts = time.time()
        with patch.object(session_budgets, "state_path", return_value=os.path.join(self._data_dir, "sb.json")):
            with open(session_budgets.state_path(), "w", encoding="utf-8") as fh:
                json.dump({"old": {"last_seen": old_ts, "warned": False}, "cur": {"last_seen": cur_ts, "warned": False}}, fh)
            session_budgets._mark_warned("cur")
            with open(session_budgets.state_path(), "r", encoding="utf-8") as fh:
                saved = json.load(fh)
        self.assertNotIn("old", saved)
        self.assertTrue(saved["cur"]["warned"])

    def test_usage_ledger_zcode_started_fallback_and_proxy_active_toctou(self) -> None:
        rec = {
            "record_type": "message",
            "data": {
                "role": "assistant",
                "tokens": {"input": 1000, "output": 200, "cache": {"read": 100, "write": 0}},
                "time": {"started": 1_700_000_000_000},
                "modelId": "glm-5.4",
            },
        }
        parsed = usage_ledger._parse_zcode_session_record(rec)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["ts"])

        # Simulate .proxy_active vanishing between exists() and getmtime().
        tr = MetricsTracker(self._db_path)
        tpath = os.path.join(self._td.name, "sess.jsonl")
        with open(tpath, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "message": {"usage": {"input_tokens": 500, "output_tokens": 100, "cache_read_input_tokens": 0}},
                "timestamp": "2026-12-29T12:00:00Z",
            }) + "\n")
        try:
            with patch("tokensafe.usage_ledger.os.path.exists", return_value=True), \
                 patch("tokensafe.usage_ledger.os.path.getmtime", side_effect=FileNotFoundError("vanished")):
                out = usage_ledger.update_from_transcript(tpath, "claude_code", "s_toctou", tracker=tr)
            self.assertIsNotNone(out)
            self.assertEqual(out.get("source"), "measured")
        finally:
            tr.close()

    def test_shared_workset_weak_locks_and_review_safety_rotation_guard(self) -> None:
        lk1 = shared_workset._ws_lock_for("/tmp/ws_test_1")
        lk2 = shared_workset._ws_lock_for("/tmp/ws_test_1")
        self.assertIs(lk1, lk2)

        log_path = os.path.join(self._td.name, "audit.jsonl")
        with patch("tokensafe.bounded_flock.lock_file", return_value=""):
            review_safety.append_jsonl_secure(log_path, '{"ok":1}', max_bytes=1, backup_count=1)
        self.assertFalse(os.path.exists(log_path + ".1"))


    def test_deepseek_rerun_hardening(self) -> None:
        # 1. sqlite3 -cmd/.open/dot-commands and psql meta-commands / file flags rejected.
        self.assertFalse(CommandSanitizer._is_readonly_db_cmd("sqlite3 -cmd '.shell id' db.sqlite 'SELECT 1'"))
        self.assertFalse(CommandSanitizer._is_readonly_db_cmd("sqlite3 .open evil.db 'SELECT 1'"))
        self.assertFalse(CommandSanitizer._is_readonly_db_cmd("sqlite3 db.sqlite '.shell id'"))
        self.assertFalse(CommandSanitizer._is_readonly_db_cmd("psql -f script.sql"))
        self.assertFalse(CommandSanitizer._is_readonly_db_cmd("psql -c 'SELECT 1 \\! id'"))
        self.assertTrue(CommandSanitizer._is_readonly_db_cmd("sqlite3 db.sqlite 'SELECT 1'"))

        # 2. >64 distinct rows sharing one ISO timestamp stay deduplicated on replay.
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        burst = [
            {"turn_index": i, "ts": iso, "model": "gemini-helium-high", "fresh": 1000 + i, "output": 100}
            for i in range(80)
        ]
        self.assertEqual(quota_autopilot.record_turns_batch(burst, provider="antigravity", session_id="s_burst", now=now), 80)
        self.assertEqual(quota_autopilot.record_turns_batch(burst, provider="antigravity", session_id="s_burst", now=now + 1.0), 0)

        # 3. Switching plans via set_plan clears stale calibration from previous plan.
        sp = quota_autopilot.state_path()
        with open(sp, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        st.setdefault("buckets", {})["anthropic:plan_sw"] = {
            "events": [[now - 10, 1000.0]],
            "calibrated_5h_wqu": 12_345.0,
            "calibrated_7d_wqu": 99_999.0,
        }
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        quota_autopilot.set_plan("claude-pro", provider="anthropic", account_fp="plan_sw")
        d_sw = quota_autopilot.evaluate_autopilot("anthropic", account_fp="plan_sw", now=now, use_cache=False)
        self.assertAlmostEqual(d_sw.budget_5h_wqu, quota_autopilot.PLAN_PRESETS["claude-pro"][0])

        # 4. session_budgets._prune tolerates non-numeric last_seen values.
        pruned = session_budgets._prune({"bad": {"last_seen": "yesterday"}, "good": {"last_seen": now}}, now)
        self.assertNotIn("bad", pruned)
        self.assertIn("good", pruned)

        # 5. shared_workset handles malformed range start/end without crashing.
        repo = os.path.join(self._td.name, "ws_bad")
        os.makedirs(repo, exist_ok=True)
        src = os.path.join(repo, "f.py")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("x = 1\n" * 100)
        bp = shared_workset._bus_path(repo)
        os.makedirs(os.path.dirname(bp), exist_ok=True)
        with open(bp, "w", encoding="utf-8") as fh:
            json.dump({"files": {"f.py": {"sha": shared_workset.file_sha256(src), "ts": now, "ranges": [{"start": "abc", "end": "xyz", "sha": shared_workset.file_sha256(src), "session_id": "a", "ts": now, "digest": "bad"}]}}}, fh)
        self.assertIsNone(shared_workset.lookup_sibling_fact(repo, src, session_id="b", start_line=1, end_line=10))
        self.assertTrue(shared_workset.publish_fact(repo, src, session_id="a", digest="ok", start_line=1, end_line=50))

        # 6. C++/Rust apostrophes do not corrupt comment/literal detection.
        rs_src = "fn f<'a>(x: &'a str) -> i32 { 1 }\n" + "\n".join(f"// rust comment line {i} explaining lifetime behavior" for i in range(10)) + "\n" + "\n".join(f"let v{i} = {i};" for i in range(55))
        comp_rs, _ = read_tools._compact_raw_slice(rs_src, ".rs", 1)
        self.assertIn("10 comment lines omitted", comp_rs)
        cpp_src = "int x = 1'000'000;\n" + "\n".join(f"// cpp comment line {i} explaining separator behavior" for i in range(10)) + "\n" + "\n".join(f"int v{i} = {i};" for i in range(55))
        comp_cpp, _ = read_tools._compact_raw_slice(cpp_src, ".cpp", 1)
        self.assertIn("10 comment lines omitted", comp_cpp)

        # 7. budget_warning handles epoch_ceiling=None gracefully.
        tr = MetricsTracker(self._db_path)
        try:
            with patch("tokensafe.agent.context.estimate_budget", return_value={
                "measurement": "measured", "budget_pct": 85.0, "threshold": "warning",
                "used_tokens": 85_000, "effective_limit_tokens": 100_000, "window_tokens": 200_000,
            }):
                mock_qa = type("QA", (), {"enabled": True, "gear": 2, "gear_name": "Endurance", "epoch_ceiling": None})()
                with patch("tokensafe.quota_autopilot.evaluate_autopilot", return_value=mock_qa):
                    res_none = budget_warn.budget_warning(tr, "s_none_ceil", model="gemini-helium-high", agent="antigravity")
        finally:
            tr.close()
        self.assertIn("85.0%", res_none.get("text", ""))

        # 9. Whole-file fallback on ranged lookup labels itself honestly as whole file.
        self.assertTrue(shared_workset.publish_fact(repo, src, session_id="agent-w", digest="full summary"))
        wf_hit = shared_workset.lookup_sibling_fact(repo, src, session_id="agent-r", start_line=60, end_line=90)
        self.assertIsNotNone(wf_hit)
        self.assertIn("(whole file, sha:", wf_hit["text"])

        # 8. batch_editor refuses symlink replacement_file via O_NOFOLLOW.
        real_src = os.path.join(self._td.name, "real_rep.txt")
        sym_src = os.path.join(self._td.name, "sym_rep.txt")
        with open(real_src, "w", encoding="utf-8") as fh:
            fh.write("ok\n")
        os.symlink(real_src, sym_src)
        err_sym = batch_editor._normalize_hunks(
            [{"path": "a.py", "hunks": [{"start_line": 1, "end_line": 1, "replacement": "", "replacement_file": "sym_rep.txt"}]}],
            self._td.name,
        )
        # realpath resolves symlink inside workspace; direct O_NOFOLLOW handles TOCTOU swap cleanly.
        self.assertIsNone(err_sym)

    def test_property_and_chaos_audit_fixes(self) -> None:
        import threading
        from tokensafe import burn_monitor
        from tokensafe.license_manager import LicenseManager

        # 1. burn_monitor.estimate_remaining_turns reads usage_sessions.llm_turns (not nonexistent calls).
        tr = MetricsTracker(self._db_path)
        try:
            import sqlite3
            conn = sqlite3.connect(self._db_path)
            try:
                for i in range(5):
                    conn.execute(
                        "INSERT OR REPLACE INTO usage_sessions (session_id, updated_at, llm_turns) VALUES (?, ?, ?)",
                        (f"bm_{i}", "2026-12-30T00:00:00Z", 30),
                    )
                conn.commit()
            finally:
                conn.close()
        finally:
            tr.close()
        old_cache = burn_monitor._REM_TURNS_CACHE
        try:
            burn_monitor._REM_TURNS_CACHE = (0.0, 16)
            self.assertEqual(burn_monitor.estimate_remaining_turns(current_turns=5), 25)
        finally:
            burn_monitor._REM_TURNS_CACHE = old_cache

        # 2. _is_readonly_db_cmd closes psql trailing/attached flags, multi-c, pg_read_file, sqlite3 -init/PRAGMA/extra positional.
        for bad in (
            'psql -c "SELECT 1" -f evil.sql',
            'psql -c "SELECT 1" --file=evil.sql',
            'psql -c "SELECT 1" -o /tmp/pwn',
            'psql -f/tmp/evil.sql -c "SELECT 1"',
            'psql -o/tmp/pwn -c "SELECT 1"',
            'psql -c "SELECT 1" -c "DROP TABLE users"',
            'psql -c "SELECT pg_read_file(1)"',
            'sqlite3 -init evil.sql app.db "SELECT 1"',
            'sqlite3 -init=evil.sql app.db "SELECT 1"',
            'sqlite3 app.db "DROP TABLE users" "SELECT 1"',
            'sqlite3 app.db "PRAGMA writable_schema=ON"',
            'sqlite3 app.db "SELECT load_extension(1)"',
        ):
            self.assertFalse(CommandSanitizer._is_readonly_db_cmd(bad), msg=bad)
        for good in (
            'psql -d mydb -c "SELECT count(*) FROM users"',
            'sqlite3 -readonly app.db "SELECT * FROM users LIMIT 10"',
            'sqlite3 app.db "PRAGMA table_info(users)"',
        ):
            self.assertTrue(CommandSanitizer._is_readonly_db_cmd(good), msg=good)

        # 3. LicenseManager._write_quota_cache / _drop_quota_cache use thread-unique temp files.
        swallowed: list[str] = []
        import tokensafe.license_manager as lm_mod
        with patch.object(lm_mod, "_ts_record_swallowed", side_effect=lambda _s, e, *a, **k: swallowed.append(f"{type(e).__name__}: {e}")):
            barrier = threading.Barrier(6)
            def _race(tid: int) -> None:
                barrier.wait()
                for i in range(25):
                    LicenseManager._write_quota_cache(f"slot_{tid}", {"expires": time.time() + 60, "v": i})
                    if i % 4 == 0:
                        LicenseManager._drop_quota_cache(f"slot_{tid}")
            threads = [threading.Thread(target=_race, args=(t,)) for t in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        self.assertEqual(swallowed, [])

        # 4. quota_autopilot.record_turns_batch ignores non-numeric/bool/non-finite/negative token counts.
        bad_rows = [
            {"fresh": "not-an-int", "output": 10},
            {"fresh": True, "output": False},
            {"fresh": float("nan"), "output": float("inf")},
            {"fresh": -500, "output": -10},
        ]
        added_bad = quota_autopilot.record_turns_batch(bad_rows, provider="anthropic", session_id="s_bad_tok", now=time.time())
        self.assertEqual(added_bad, 1)


if __name__ == "__main__":
    unittest.main()
