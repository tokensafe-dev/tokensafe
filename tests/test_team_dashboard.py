import json
import os
import shutil
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

from tokensafe import team_outbox, team_signing
from tokensafe.team_cache import TeamCache


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    def read(self, _limit=-1):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _CacheCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ts_dash_")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(
            os.environ,
            {"TOKENSAFE_HOME": self.home, "TOKENSAFE_DATA_DIR": os.path.join(self.home, "data"), "TOKENSAFE_TEAM_CACHE": "1"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        TeamCache._metrics.clear()
        TeamCache._metrics_reported_at = 0.0
        TeamCache._prefetch_cache.clear()
        TeamCache._cooldowns.clear()
        TeamCache._miss_cache.clear()
        team_signing._registered.clear()
        team_outbox.disable_background()
        self.addCleanup(team_outbox.enable_background)

    def _patched(self, stack, urlopen):
        stack.enter_context(mock.patch.object(
            TeamCache, "_is_team_tier", new=classmethod(lambda cls: (True, "TS2.lic"))))
        stack.enter_context(mock.patch.object(
            TeamCache, "_get_cloud_url", new=classmethod(lambda cls: "https://cloud.test")))
        stack.enter_context(mock.patch.object(
            TeamCache, "_is_in_cooldown", new=classmethod(lambda cls, *a, **k: False)))
        stack.enter_context(mock.patch("urllib.request.urlopen", new=urlopen))


class TeamCacheMetricsTest(_CacheCase):
    def test_get_records_hits_misses_bytes_and_latency(self):
        payloads = [
            {"hit": True, "value": "cached prompt text"},
            {"hit": False},
        ]

        def urlopen(req, timeout=None, context=None):
            return _FakeResponse(payloads.pop(0))

        with ExitStack() as stack:
            self._patched(stack, urlopen)
            self.assertEqual(TeamCache.get("PROMPT", "a", lic_key="TS2.lic"), "cached prompt text")
            self.assertIsNone(TeamCache.get("PROMPT", "b", lic_key="TS2.lic"))

        snapshot = TeamCache.metrics_snapshot()
        row = snapshot["PROMPT"]
        self.assertEqual(row["gets"], 2)
        self.assertEqual(row["hits"], 1)
        self.assertEqual(row["misses"], 1)
        self.assertEqual(row["bytes"], len("cached prompt text".encode("utf-8")))
        self.assertGreaterEqual(row["latency_ms_total"], 0.0)

    def test_report_metrics_posts_and_clears_the_counters(self):
        posted = []

        def urlopen(req, timeout=None, context=None):
            posted.append(json.loads(req.data.decode("utf-8")))
            return _FakeResponse({"success": True, "recorded": 1})

        TeamCache._record_metric("PROMPT", True, 12.0, 100)
        TeamCache._record_metric("PROMPT", False, 8.0, 0)
        with ExitStack() as stack:
            self._patched(stack, urlopen)
            self.assertTrue(TeamCache.report_metrics(force=True, lic_key="TS2.lic"))

        self.assertEqual(len(posted), 1)
        sample = posted[0]["samples"][0]
        self.assertEqual(sample["type"], "PROMPT")
        self.assertEqual((sample["gets"], sample["hits"], sample["misses"]), (2, 1, 1))
        self.assertEqual(sample["bytes"], 100)
        self.assertEqual(sample["latency_ms_total"], 20)
        self.assertEqual(sample["latency_ms_max"], 12)
        self.assertEqual(TeamCache.metrics_snapshot(), {})

    def test_a_failed_report_keeps_the_counters(self):
        def offline(req, timeout=None, context=None):
            raise OSError("down")

        TeamCache._record_metric("SKELETON", True, 5.0, 42)
        with ExitStack() as stack:
            self._patched(stack, offline)
            self.assertFalse(TeamCache.report_metrics(force=True, lic_key="TS2.lic"))
        self.assertIn("SKELETON", TeamCache.metrics_snapshot())

    def test_report_is_throttled_without_force(self):
        def explode(*_a, **_k):
            raise AssertionError("a throttled report must not touch the network")

        TeamCache._record_metric("PROMPT", True, 1.0, 10)
        TeamCache._metrics_reported_at = __import__("time").time()
        with ExitStack() as stack:
            self._patched(stack, explode)
            self.assertFalse(TeamCache.report_metrics(lic_key="TS2.lic"))


class TeamDashboardFetchTest(_CacheCase):
    def test_team_dashboard_returns_server_stats(self):
        stats = {
            "team_id": "team@example.com",
            "entries": 3,
            "hits": 9,
            "by_type": [{"cache_type": "PROMPT", "entries": 2, "hits": 7, "tokens_saved": 90, "bytes": 2048}],
            "traffic": [{"cache_type": "PROMPT", "gets": 10, "hits": 7, "misses": 3,
                         "hit_rate": 0.7, "bytes": 4096, "avg_latency_ms": 40.0, "max_latency_ms": 90}],
            "traffic_window_days": 7,
        }

        with ExitStack() as stack:
            self._patched(stack, lambda *a, **k: _FakeResponse(stats))
            payload = TeamCache.team_dashboard()
        self.assertTrue(payload["available"])
        self.assertEqual(payload["by_type"][0]["entries"], 2)
        self.assertEqual(payload["traffic"][0]["hit_rate"], 0.7)

    def test_team_dashboard_without_a_team_license_is_unavailable(self):
        with mock.patch.object(
            TeamCache, "_is_team_tier", new=classmethod(lambda cls: (False, ""))
        ):
            payload = TeamCache.team_dashboard()
        self.assertFalse(payload["available"])
        self.assertIn("team license", payload["reason"])


class OutboxConflictDropTest(_CacheCase):
    def test_a_conflict_result_drops_the_entry_without_retry(self):
        team_outbox.enqueue({"type": "TEAM_MISTAKE", "hash": "h", "value": "stale", "tokens_saved": 1})

        def urlopen(req, timeout=None, context=None):
            body = json.loads(req.data.decode("utf-8"))
            entries = body.get("entries") or []
            return _FakeResponse({"results": [
                {"index": i, "success": False, "error": "conflict: a newer signed entry already exists"}
                for i in range(len(entries))
            ]})

        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                TeamCache, "_is_team_tier", new=classmethod(lambda cls: (True, "TS2.lic"))))
            stack.enter_context(mock.patch.object(
                TeamCache, "_get_cloud_url", new=classmethod(lambda cls: "https://cloud.test")))
            stack.enter_context(mock.patch.object(
                TeamCache, "_is_in_cooldown", new=classmethod(lambda cls, *a, **k: False)))
            stack.enter_context(mock.patch.object(team_signing, "_register", new=lambda *a, **k: True))
            stack.enter_context(mock.patch("urllib.request.urlopen", new=urlopen))
            stats = team_outbox.flush()
        self.assertEqual(stats["dropped"], 1)
        self.assertEqual(stats["retried"], 0)
        self.assertEqual(team_outbox.pending_count(), 0)


if __name__ == "__main__":
    unittest.main()
