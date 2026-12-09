import json
import os
import shutil
import tempfile
import unittest
import urllib.error
from contextlib import ExitStack
from unittest import mock

from tokensafe import team_cache, team_outbox, team_signing
from tokensafe.team_cache import TeamCache
from tokensafe.team_signing import verify_entry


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


class _OutboxBase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ts_outbox_")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"TOKENSAFE_HOME": self.home, "TOKENSAFE_TEAM_CACHE": "1"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        team_signing._registered.clear()
        team_signing._rotation_blocked.clear()
        TeamCache._prefetch_cache.clear()
        TeamCache._cooldowns.clear()
        TeamCache._cooldown_until = 0.0
        # No shared background flusher: every test drives flush() itself so a
        # leftover thread from another module cannot ack the rows first.
        team_outbox.disable_background()
        self.addCleanup(team_outbox.enable_background)
        conn = team_outbox._connect()
        if conn is not None:
            conn.execute("DELETE FROM outbox;")
            conn.commit()
            conn.close()

    def _patched(self, stack, urlopen):
        stack.enter_context(mock.patch.object(
            TeamCache, "_is_team_tier", new=classmethod(lambda cls: (True, "TS2.lic"))))
        stack.enter_context(mock.patch.object(
            TeamCache, "_get_cloud_url", new=classmethod(lambda cls: "https://cloud.test")))
        stack.enter_context(mock.patch.object(
            TeamCache, "_is_in_cooldown", new=classmethod(lambda cls, *a, **k: False)))
        stack.enter_context(mock.patch.object(
            team_signing, "_register", new=lambda *a, **k: True))
        stack.enter_context(mock.patch("urllib.request.urlopen", new=urlopen))

    def _capture(self, calls, results_for=None):
        def urlopen(req, timeout=None, context=None):
            body = json.loads(req.data.decode("utf-8"))
            calls.append(body)
            entries = body.get("entries") or []
            results = results_for(entries) if results_for else [
                {"index": i, "success": True} for i in range(len(entries))
            ]
            return _FakeResponse({"results": results})
        return urlopen


class TeamOutboxTest(_OutboxBase):
    def test_flush_batches_sixteen_then_rest_and_acks(self):
        for i in range(20):
            self.assertTrue(team_outbox.enqueue(
                {"type": "PROMPT", "hash": f"h{i}", "value": f"v{i}", "tokens_saved": 1}))
        calls = []
        with ExitStack() as stack:
            self._patched(stack, self._capture(calls))
            stats = team_outbox.flush()
        self.assertEqual(stats["acked"], 20)
        self.assertEqual([len(c["entries"]) for c in calls], [16, 4])
        self.assertEqual(team_outbox.pending_count(), 0)

    def test_flush_signs_every_entry(self):
        team_outbox.enqueue({"type": "TEAM_MISTAKE", "hash": "h", "value": "v", "tokens_saved": 3})
        calls = []
        with ExitStack() as stack:
            self._patched(stack, self._capture(calls))
            team_outbox.flush()
        entry = calls[0]["entries"][0]
        identity = team_signing.load_or_create_identity()
        self.assertTrue(verify_entry(
            identity["public_key"], entry["key_id"], entry["type"], entry["hash"],
            entry["value"], entry["tokens_saved"], entry["issued_at"], entry["signature"]))

    def test_transient_failure_keeps_rows_for_retry(self):
        team_outbox.enqueue({"type": "PROMPT", "hash": "h", "value": "v", "tokens_saved": 1})

        def offline(req, timeout=None, context=None):
            raise OSError("network down")

        with ExitStack() as stack:
            self._patched(stack, offline)
            stats = team_outbox.flush()
        self.assertEqual(stats["retried"], 1)
        self.assertEqual(team_outbox.pending_count(), 1)
        # The row is backed off: an immediate second flush sends nothing.
        with ExitStack() as stack:
            self._patched(stack, self._capture([]))
            self.assertEqual(team_outbox.flush()["sent"], 0)

    def test_permanent_rejection_drops_the_batch(self):
        for i in range(3):
            team_outbox.enqueue({"type": "PROMPT", "hash": f"h{i}", "value": "v", "tokens_saved": 1})

        def rejected(req, timeout=None, context=None):
            raise urllib.error.HTTPError("https://cloud.test", 400, "bad request", {}, None)

        with ExitStack() as stack:
            self._patched(stack, rejected)
            stats = team_outbox.flush()
        self.assertEqual(stats["dropped"], 3)
        self.assertEqual(team_outbox.pending_count(), 0)

    def test_invalid_entry_is_dropped_after_max_attempts(self):
        team_outbox.enqueue({"type": "PROMPT", "hash": "h", "value": "v", "tokens_saved": 1})
        conn = team_outbox._connect()
        conn.execute("UPDATE outbox SET attempts = ?;", (team_outbox.MAX_ATTEMPTS - 1,))
        conn.commit()
        conn.close()

        with ExitStack() as stack:
            self._patched(stack, self._capture([], results_for=lambda entries: [
                {"index": i, "success": False, "error": "invalid"} for i in range(len(entries))
            ]))
            stats = team_outbox.flush()
        self.assertEqual(stats["dropped"], 1)
        self.assertEqual(team_outbox.pending_count(), 0)


class TeamPrefetchTest(_OutboxBase):
    def test_prefetch_populates_the_local_cache_for_get(self):
        def lookup(req, timeout=None, context=None):
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(len(body["lookups"]), 2)
            return _FakeResponse({"entries": [
                {"hit": True, "value": "cached prompt", "key_id": "k", "author_email": "m@example.com"},
                {"hit": False},
            ], "hits": 1})

        with ExitStack() as stack:
            self._patched(stack, lookup)
            result = TeamCache.prefetch([("PROMPT", "a"), ("SKELETON", "b")], lic_key="TS2.lic")
        self.assertEqual(result[("PROMPT", "a")], "cached prompt")
        self.assertIsNone(result[("SKELETON", "b")])

        def explode(*_a, **_k):
            raise AssertionError("get() must answer from the prefetched value")

        with ExitStack() as stack:
            self._patched(stack, explode)
            self.assertEqual(TeamCache.get("PROMPT", "a", lic_key="TS2.lic"), "cached prompt")

    def test_get_many_uses_one_batch_request(self):
        calls = []

        def lookup(req, timeout=None, context=None):
            calls.append(req)
            return _FakeResponse({"entries": [
                {"hit": True, "value": "one"}, {"hit": True, "value": "two"},
            ]})

        with ExitStack() as stack:
            self._patched(stack, lookup)
            result = TeamCache.get_many([("PROMPT", "a"), ("PROMPT_TMPL", "b")], lic_key="TS2.lic")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result, {("PROMPT", "a"): "one", ("PROMPT_TMPL", "b"): "two"})

    def test_old_cloud_without_batch_endpoint_falls_back(self):
        def missing(req, timeout=None, context=None):
            raise urllib.error.HTTPError("https://cloud.test", 404, "not found", {}, None)

        def per_key(cache_type, key_text, timeout=None, lic_key=None):
            return f"{cache_type}:{key_text}"

        with ExitStack() as stack:
            self._patched(stack, missing)
            stack.enter_context(mock.patch.object(TeamCache, "get", new=staticmethod(per_key)))
            result = TeamCache.get_many([("PROMPT", "a"), ("PROMPT_TMPL", "b")], lic_key="TS2.lic")
        self.assertEqual(result, {("PROMPT", "a"): "PROMPT:a", ("PROMPT_TMPL", "b"): "PROMPT_TMPL:b"})


if __name__ == "__main__":
    unittest.main()
