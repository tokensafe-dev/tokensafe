"""Regression tests for proxy per-request caching and metrics connection lifetime."""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

import tokensafe.metrics as metrics_mod
import tokensafe.proxy as proxy_mod
from tokensafe.metrics import MetricsTracker


class _ConnectionCensus:
    """Patches sqlite3.connect to count connections opened and closed per thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.opened = []  # (thread name, connection)
        census = self

        class _TrackedConnection(sqlite3.Connection):
            closed_flag = False

            def close(self):
                self.closed_flag = True
                super().close()

        self._factory = _TrackedConnection
        real_connect = sqlite3.connect

        def _connect(*args, **kwargs):
            kwargs.setdefault("factory", census._factory)
            conn = real_connect(*args, **kwargs)
            with census.lock:
                census.opened.append((threading.current_thread().name, conn))
            return conn

        self._patch = patch.object(metrics_mod.sqlite3, "connect", _connect)

    def __enter__(self):
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        return False

    def still_open(self, thread_prefix: str):
        with self.lock:
            return [
                c for name, c in self.opened
                if name.startswith(thread_prefix) and not getattr(c, "closed_flag", False)
            ]

    def opened_by(self, thread_prefix: str):
        with self.lock:
            return [c for name, c in self.opened if name.startswith(thread_prefix)]


def _run_threads(target, count: int, prefix: str = "worker"):
    errors = []

    def _wrapped(i):
        try:
            target(i)
        except BaseException as exc:  # surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=_wrapped, args=(i,), name=f"{prefix}-{i}") for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


class TestMetricsWorkerThreadConnections(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_metrics_perf_")
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "metrics.db")
        self.tracker = MetricsTracker(db_path=self.db_path)
        self.addCleanup(self.tracker.close)

    def test_short_threads_leave_no_open_connections(self):
        with _ConnectionCensus() as census:
            def work(i):
                self.tracker.record_event(f"s{i}", "PROMPT", 100, 40)
                self.tracker.get_summary()

            errors = _run_threads(work, 24)
        self.assertEqual(errors, [])
        self.assertGreater(len(census.opened_by("worker")), 0)
        self.assertEqual(census.still_open("worker"), [])
        # Worker threads never populate the per-thread cache.
        worker_entries = [tid for tid in self.tracker._conns if tid != threading.get_ident()]
        self.assertEqual(worker_entries, [])
        # Every write landed.
        with self.tracker._get_connection() as conn:
            n = conn.execute("SELECT COUNT(*) FROM events WHERE event_type='PROMPT'").fetchone()[0]
        self.assertEqual(n, 24)

    def test_connection_is_closed_as_soon_as_the_outermost_call_returns(self):
        seen = {}

        def work(_i):
            with self.tracker._get_connection() as outer:
                with self.tracker._get_connection() as inner:
                    seen["same"] = outer is inner
                seen["open_inside"] = outer.execute("SELECT 1").fetchone()[0] == 1
            try:
                outer.execute("SELECT 1")
                seen["closed_after"] = False
            except sqlite3.ProgrammingError:
                seen["closed_after"] = True

        self.assertEqual(_run_threads(work, 1), [])
        self.assertEqual(seen, {"same": True, "open_inside": True, "closed_after": True})

    def test_worker_thread_commit_and_rollback_semantics_are_kept(self):
        def work(_i):
            with self.tracker._get_connection() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
                conn.execute("INSERT INTO t VALUES (1)")
            try:
                with self.tracker._get_connection() as conn:
                    with self.tracker._get_connection() as nested:
                        nested.execute("INSERT INTO t VALUES (2)")
                    raise RuntimeError("boom")
            except RuntimeError:
                pass

        self.assertEqual(_run_threads(work, 1), [])
        with self.tracker._get_connection() as conn:
            rows = [r[0] for r in conn.execute("SELECT x FROM t ORDER BY x")]
        self.assertEqual(rows, [1])

    def test_main_thread_keeps_its_cached_connection(self):
        with self.tracker._get_connection() as first:
            pass
        with self.tracker._get_connection() as second:
            pass
        self.assertIs(first, second)
        self.assertEqual(second.execute("SELECT 1").fetchone()[0], 1)


class TestProxyConfigCache(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_proxy_perf_")
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = self._tmp.name
        p = patch.object(proxy_mod, "resolve_data_dir", lambda: self.data_dir)
        p.start()
        self.addCleanup(p.stop)
        self.config_path = os.path.join(self.data_dir, "config.json")
        self.routes_path = os.path.join(self.data_dir, "proxy_routes.json")

    def _write(self, path, obj):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def _count_parses(self):
        real_load = json.load
        calls = {"n": 0}

        def counting_load(*a, **kw):
            calls["n"] += 1
            return real_load(*a, **kw)

        p = patch.object(proxy_mod.json, "load", counting_load)
        p.start()
        self.addCleanup(p.stop)
        return calls

    def test_config_is_parsed_once_until_it_changes(self):
        self._write(self.config_path, {"openai_api_key": "k1"})
        calls = self._count_parses()
        self.assertEqual(proxy_mod._load_proxy_config(), {"openai_api_key": "k1"})
        self.assertEqual(proxy_mod._load_proxy_config(), {"openai_api_key": "k1"})
        self.assertEqual(calls["n"], 1)

        # Same size, new content: the mtime stamp forces a re-parse.
        self._write(self.config_path, {"openai_api_key": "k2"})
        st = os.stat(self.config_path)
        os.utime(self.config_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        self.assertEqual(proxy_mod._load_proxy_config(), {"openai_api_key": "k2"})
        self.assertEqual(calls["n"], 2)

        # Different size: re-parse.
        self._write(self.config_path, {"openai_api_key": "longer-key"})
        self.assertEqual(proxy_mod._load_proxy_config(), {"openai_api_key": "longer-key"})

        os.unlink(self.config_path)
        self.assertEqual(proxy_mod._load_proxy_config(), {})

    def test_callers_get_independent_copies(self):
        self._write(self.config_path, {"nested": {"a": 1}})
        first = proxy_mod._load_proxy_config()
        first["nested"]["a"] = 99
        first["extra"] = True
        self.assertEqual(proxy_mod._load_proxy_config(), {"nested": {"a": 1}})

    def test_invalid_config_yields_empty_dict(self):
        with open(self.config_path, "w") as f:
            f.write("{not json")
        self.assertEqual(proxy_mod._load_proxy_config(), {})
        self._write(self.config_path, {"ok": 1})
        self.assertEqual(proxy_mod._load_proxy_config(), {"ok": 1})

    def test_routes_are_cached_and_refreshed_on_change(self):
        fp = proxy_mod._key_fingerprint("client-key")
        self._write(self.routes_path, {fp: {"upstream_url": "https://a.example/v1"}, "bad": "x"})
        calls = self._count_parses()
        self.assertEqual(proxy_mod._apply_route_override("client-key", "fallback"), "https://a.example/v1")
        self.assertEqual(proxy_mod._apply_route_override("client-key", "fallback"), "https://a.example/v1")
        self.assertEqual(calls["n"], 1)
        self.assertNotIn("bad", proxy_mod._load_proxy_routes())

        self._write(self.routes_path, {fp: {"upstream_url": "https://b.example/v1/extra"}})
        self.assertEqual(proxy_mod._apply_route_override("client-key", "fallback"), "https://b.example/v1/extra")
        os.unlink(self.routes_path)
        self.assertEqual(proxy_mod._apply_route_override("client-key", "fallback"), "fallback")


class TestProxySharedTracker(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ts_proxy_tracker_")
        self.addCleanup(self._tmp.cleanup)
        self.db_a = os.path.join(self._tmp.name, "a.db")
        self.db_b = os.path.join(self._tmp.name, "b.db")
        env = patch.dict(os.environ, {"TOKENSAFE_DB_PATH": self.db_a})
        env.start()
        self.addCleanup(env.stop)
        saved = proxy_mod._SHARED_TRACKER
        self.addCleanup(setattr, proxy_mod, "_SHARED_TRACKER", saved)
        proxy_mod._SHARED_TRACKER = None

    def test_tracker_is_reused_and_follows_the_db_path(self):
        first = proxy_mod._shared_metrics_tracker()
        self.assertIs(proxy_mod._shared_metrics_tracker(), first)
        self.assertEqual(first.db_path, os.path.abspath(self.db_a))
        with patch.dict(os.environ, {"TOKENSAFE_DB_PATH": self.db_b}):
            other = proxy_mod._shared_metrics_tracker()
        self.assertIsNot(other, first)
        self.assertEqual(other.db_path, os.path.abspath(self.db_b))
        first.close()
        other.close()

    def test_tracker_follows_a_patched_class(self):
        real = proxy_mod._shared_metrics_tracker()
        sentinel = object()
        with patch.object(proxy_mod, "MetricsTracker", lambda: sentinel):
            self.assertIs(proxy_mod._shared_metrics_tracker(), sentinel)
        real.close()

    def test_schema_is_recreated_after_the_db_file_is_deleted(self):
        tracker = proxy_mod._shared_metrics_tracker()
        tracker.record_event("s", "PROMPT", 10, 5)
        tracker.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_a + suffix)
            except FileNotFoundError:
                pass
        again = proxy_mod._shared_metrics_tracker()
        self.assertIs(again, tracker)
        again.record_event("s", "PROMPT", 10, 5)
        with again._get_connection() as conn:
            n = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self.assertEqual(n, 1)
        again.close()

    def test_request_threads_share_the_tracker_without_leaking_connections(self):
        tracker = proxy_mod._shared_metrics_tracker()
        seen = []
        with _ConnectionCensus() as census:
            def work(i):
                t = proxy_mod._shared_metrics_tracker()
                seen.append(t)
                t.record_event("proxy_session", "PROMPT", 100, 50)
                t.get_summary()

            errors = _run_threads(work, 16, prefix="req")
        self.assertEqual(errors, [])
        self.assertTrue(all(t is tracker for t in seen))
        self.assertGreater(len(census.opened_by("req")), 0)
        self.assertEqual(census.still_open("req"), [])
        tracker.close()


if __name__ == "__main__":
    unittest.main()
