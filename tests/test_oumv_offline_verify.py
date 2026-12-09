"""Offline `oumv verify`: a labelled static subset instead of a bare runtime error.

The gateway used to raise `No live OUMV runtime` from `_resolve_client_url`, which
the MCP layer rendered as a generic "tool could not complete" — an agent had no
way to know that syntax/OCC/symbol/route checks were still possible.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tokensafe.oumv_gateway import OUMVGateway, OUMVRpcError


def _no_runtime(**kwargs):
    raise RuntimeError("No live OUMV runtime (Frontend or Backend) detected in workspace.")


def _never_rpc(*args, **kwargs):
    raise AssertionError("no RPC may be attempted when no runtime is live")


FASTAPI_APP = (
    "from fastapi import FastAPI\n"
    "app = FastAPI()\n\n"
    "@app.get('/api/orders')\n"
    "def list_orders():\n"
    "    return []\n"
)


class OfflineVerifyTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="tokensafe_static_verify_")
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.data = tempfile.mkdtemp(prefix="tokensafe_static_verify_data_")
        self.addCleanup(shutil.rmtree, self.data, ignore_errors=True)
        self.env = patch.dict(os.environ, {"TOKENSAFE_DATA_DIR": self.data})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.marker = patch.object(OUMVGateway, "mark_oumv_used", lambda *a, **k: None)
        self.marker.start()
        self.addCleanup(self.marker.stop)
        self.app = os.path.join(self.ws, "api.py")
        with open(self.app, "w", encoding="utf-8") as handle:
            handle.write(FASTAPI_APP)

    def _verify(self, target, payload=None, sandbox=None):
        with patch.object(OUMVGateway, "_resolve_client_url", _no_runtime), \
                patch.object(OUMVGateway, "_rpc_call", _never_rpc):
            return OUMVGateway.verify(
                target=target,
                payload=payload,
                workspace_dir=self.ws,
                sandbox=sandbox,
            )

    def test_a_parsable_file_passes_the_static_checks(self):
        result = self._verify(self.app)
        self.assertEqual(result["status"], "STATIC_PASSED")
        self.assertEqual(result["mode"], "OFFLINE_STATIC_VERIFY")
        self.assertTrue(result["requiresRuntime"])
        self.assertTrue(result["checks"]["file"]["exists"])
        self.assertEqual(result["checks"]["syntax"]["status"], "passed")
        self.assertFalse(result["checks"]["action"]["executed"])
        self.assertIn("syntax check", result["scope"]["checked"])
        self.assertIn("in-memory dispatch (no live OUMV runtime)", result["scope"]["notExecuted"])

    def test_occ_mismatch_fails(self):
        result = self._verify(self.app, payload={"expectedVersion": "sha256:deadbeef"})
        self.assertEqual(result["status"], "FAILED")
        self.assertFalse(result["checks"]["occ"]["match"])
        self.assertTrue(any("OCC" in item for item in result["failures"]))

    def test_a_named_symbol_must_be_declared(self):
        ok = self._verify(self.app, payload={"symbol": "list_orders"})
        self.assertEqual(ok["status"], "STATIC_PASSED")
        self.assertTrue(ok["checks"]["symbol"]["found"])

        missing = self._verify(self.app, payload={"symbol": "does_not_exist"})
        self.assertEqual(missing["status"], "FAILED")
        self.assertFalse(missing["checks"]["symbol"]["found"])

    def test_a_syntax_error_fails(self):
        broken = os.path.join(self.ws, "broken.py")
        with open(broken, "w", encoding="utf-8") as handle:
            handle.write("def broken(:\n    pass\n")
        result = self._verify(broken)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["checks"]["syntax"]["status"], "failed")

    def test_a_route_target_is_resolved_by_path_and_method(self):
        found = self._verify("GET /api/orders")
        self.assertEqual(found["status"], "STATIC_PASSED")
        self.assertTrue(found["checks"]["route"]["methodMatch"])
        self.assertEqual(found["checks"]["staticSurface"]["endpoints"][0]["path"], "/api/orders")

        wrong_method = self._verify("POST /api/orders")
        self.assertEqual(wrong_method["status"], "UNKNOWN")
        self.assertFalse(wrong_method["checks"]["route"]["methodMatch"])
        self.assertEqual(wrong_method["checks"]["route"]["availableMethods"], ["GET"])

    def test_an_unknown_route_is_unknown_not_failed(self):
        result = self._verify("/api/definitely-not-here")
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertIn("not proof of absence", result["hint"])
        self.assertEqual(result["evidence"]["confidence"], "unknown")

    def test_a_target_outside_the_workspace_is_refused_not_read(self):
        outside = os.path.join(os.path.dirname(self.ws), "outside_target.py")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("SECRET = 'outside'\n")
        self.addCleanup(lambda: os.path.exists(outside) and os.remove(outside))
        result = self._verify(outside)
        self.assertEqual(result["status"], "FAILED")
        self.assertFalse(result["checks"]["boundary"]["insideWorkspace"])
        self.assertNotIn("syntax", result["checks"])
        self.assertNotIn("currentVersion", result["checks"])

    def test_a_sandbox_request_is_reported_as_unavailable_offline(self):
        result = self._verify(self.app, sandbox={"mode": "rollback"})
        self.assertEqual(result["sandbox"]["status"], "unavailable offline")
        self.assertIn("sandbox rollback", result["scope"]["notExecuted"])

    def test_a_job_file_adds_async_scope_note(self):
        jobs = os.path.join(self.ws, "jobs")
        os.makedirs(jobs, exist_ok=True)
        path = os.path.join(jobs, "tasks.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("@shared_task\ndef send_receipt(order_id):\n    return order_id\n")
        result = self._verify(path)
        self.assertIn(
            "async/background job execution (queue worker not exercised)",
            result["scope"]["notExecuted"],
        )

    def test_a_route_handler_that_enqueues_adds_async_scope_note(self):
        handler = os.path.join(self.ws, "api_jobs.py")
        with open(handler, "w", encoding="utf-8") as handle:
            handle.write(
                "from fastapi import FastAPI, BackgroundTasks\n"
                "app = FastAPI()\n\n"
                "@app.post('/api/enqueue')\n"
                "def enqueue(background: BackgroundTasks):\n"
                "    background.add_task(lambda: None)\n"
                "    return {'queued': True}\n"
            )
        result = self._verify("POST /api/enqueue")
        self.assertIn(
            "async/background job execution (queue worker not exercised)",
            result["scope"]["notExecuted"],
        )

    def test_a_202_live_result_names_queued_work(self):
        def live_url(**kwargs):
            return "http://127.0.0.1:7331/__oumv/rpc"

        def accepted(*args, **kwargs):
            return {
                "status": "passed",
                "statusCode": 202,
                "scope": {
                    "checked": ["in-memory dispatch against the live handler"],
                    "notExecuted": ["external processes"],
                },
            }

        with patch.object(OUMVGateway, "_resolve_client_url", live_url), \
                patch.object(OUMVGateway, "_rpc_call", accepted):
            result = OUMVGateway.verify(target="POST /api/orders", workspace_dir=self.ws)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(
            result["scope"]["notExecuted"][0],
            "queued/background work (HTTP 202 Accepted)",
        )

    def test_a_live_runtime_error_still_propagates(self):
        def live_url(**kwargs):
            return "http://127.0.0.1:7331/__oumv/rpc"

        def reject(*args, **kwargs):
            raise OUMVRpcError("JSON-RPC error (-32001) from runtime", code=-32001)

        with patch.object(OUMVGateway, "_resolve_client_url", live_url), \
                patch.object(OUMVGateway, "_rpc_call", reject):
            with self.assertRaises(OUMVRpcError):
                OUMVGateway.verify(target=self.app, workspace_dir=self.ws)

    def test_the_mcp_error_hint_names_static_verify(self):
        from tokensafe.mcp_server import _fallback_error

        text = _fallback_error(
            "oumv_verify", "boom", hint="static verify answers without a live runtime"
        )["content"][0]["text"]
        self.assertIn("Hint:", text)
        self.assertIn("static verify", text)


if __name__ == "__main__":
    unittest.main()
