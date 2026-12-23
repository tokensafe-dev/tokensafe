import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from tokensafe.oumv_expect import synthesize_default_expect
from tokensafe.oumv_gateway import OUMVGateway


class TestOumvV2AutoAndChain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tokensafe_oumv_v2_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        spec = {
            "openapi": "3.0.3",
            "paths": {
                "/api/orders": {
                    "get": {
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "required": ["id", "total"],
                                            "properties": {"id": {"type": "string"}, "total": {"type": "number"}},
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            },
        }
        with open(os.path.join(self.tmp, "openapi.json"), "w", encoding="utf-8") as fh:
            json.dump(spec, fh)

    def test_synthesize_default_expect(self):
        exp = synthesize_default_expect(200, {"type": "object", "required": ["id", "total"]})
        self.assertEqual(exp["statusCode"], 200)
        self.assertEqual([p["path"] for p in exp["predicates"]], ["id", "total"])

    def test_auto_expect_and_auto_golden_capture_then_drift(self):
        responses = [
            {"status": "passed", "statusCode": 200, "diff": {"responseBody": json.dumps({"id": "1", "total": 100})}},
            {"status": "passed", "statusCode": 200, "diff": {"responseBody": json.dumps({"id": "1", "total": 999})}},
        ]
        with mock.patch.object(OUMVGateway, "_resolve_client_url", return_value="http://127.0.0.1:9/__oumv/rpc"),              mock.patch.object(OUMVGateway, "_enforce_write_policy"),              mock.patch.object(OUMVGateway, "_rpc_call", side_effect=responses):
            r1 = OUMVGateway.verify("GET /api/orders", payload={"force": True}, workspace_dir=self.tmp)
            self.assertTrue(r1.get("autoExpect"))
            self.assertEqual(r1.get("assertionStatus"), "passed")
            self.assertTrue(r1.get("golden", {}).get("autoCaptured"))

            r2 = OUMVGateway.verify("GET /api/orders", payload={"force": True}, workspace_dir=self.tmp)
            self.assertTrue(r2.get("golden", {}).get("autoGolden"))
            self.assertTrue(r2.get("goldenDrift"))
            self.assertFalse(r2["golden"]["matched"])

    def test_auto_escalation_rollback_to_ephemeral(self):
        def fake_rpc(url, method, params):
            if (params.get("sandbox") or {}).get("mode") == "rollback":
                return {"status": "failed", "statusCode": 500, "diff": {}}
            return {"status": "passed", "statusCode": 201, "diff": {}}

        with mock.patch.object(OUMVGateway, "_resolve_client_url", return_value="http://127.0.0.1:9/__oumv/rpc"),              mock.patch.object(OUMVGateway, "_enforce_write_policy"),              mock.patch.object(OUMVGateway, "_handshake", return_value={"capabilities": {"verify": {"sandboxRollback": True, "sandboxEphemeral": True}}}),              mock.patch.object(OUMVGateway, "_rpc_call", side_effect=fake_rpc):
            res = OUMVGateway.verify("POST /api/orders", payload={"force": True}, workspace_dir=self.tmp, sandbox={"mode": "rollback"})
            self.assertEqual(res.get("faultOrigin"), "sandbox")
            self.assertIn("ephemeral", res.get("agentGuardrail", ""))
            self.assertEqual(res.get("controlAb", {}).get("ephemeralStatus"), "passed")

    def test_verify_chain_propagates_session_and_traceparent(self):
        seen = []

        def fake_verify(target, payload=None, runtime="auto", workspace_dir=None, sandbox=None):
            seen.append((runtime, target, payload.get("sandboxSession"), payload.get("traceparent")))
            return {
                "status": "passed",
                "statusCode": 200,
                "dbDiff": {"rollback": True, "tableDiffs": [{"table": "items", "inserted": 1}]},
                "sideEffectsCaptured": [{"kind": "broker", "target": "kafka://events", "action": "stubbed"}],
            }

        with mock.patch.object(OUMVGateway, "verify", side_effect=fake_verify):
            res = OUMVGateway.verify_chain(
                steps=[
                    {"service": "orders", "target": "POST /orders"},
                    {"service": "inventory", "target": "POST /reserve"},
                ],
                workspace_dir=self.tmp,
                sandbox={"mode": "rollback"},
                side_effects={"mode": "record_stub"},
            )
        self.assertEqual(res["status"], "passed")
        self.assertEqual(len(res["distributedChain"]), 2)
        self.assertEqual(seen[0][2], seen[1][2])  # shared sandboxSession
        self.assertEqual(seen[0][3], seen[1][3])  # shared traceparent
        self.assertEqual([d["table"] for d in res["dbDiff"]["tableDiffs"]], ["orders:items", "inventory:items"])
        self.assertEqual(len(res["sideEffectsCaptured"]), 2)


if __name__ == "__main__":
    unittest.main()
