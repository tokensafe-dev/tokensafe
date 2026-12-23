"""Unit tests for cross-service, multi-repo federation, broker links, and runtime edge confirmation (TS-INT-01..05)."""

import json
import os
import shutil
import tempfile
import unittest

from tokensafe.cross_stack import build_federated_graph, build_unified_graph, discover_federated_repos
from tokensafe.graph.service_links import (
    build_event_links,
    discover_service_base_urls,
    extract_async_channel_ops,
    extract_backend_http_calls,
    extract_graphql_contracts,
    extract_proto_contracts,
    scan_workspace_service_artifacts,
)
from tokensafe.oumv_gateway import OUMVGateway


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


class TestCrossServiceOUMV(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_cross_svc_")
        OUMVGateway._workspace_states.clear()

    def tearDown(self):
        OUMVGateway._workspace_states.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_multi_service_registry(self):
        OUMVGateway.register_service("orders", "http://localhost:8001/__oumv/rpc", role="backend", workspace_dir=self.tmp)
        OUMVGateway.register_service("billing", "http://localhost:8002/__oumv/rpc", role="backend", workspace_dir=self.tmp)
        svcs = OUMVGateway.list_services(workspace_dir=self.tmp)
        self.assertIn("orders", svcs)
        self.assertIn("billing", svcs)
        self.assertEqual(OUMVGateway.get_service("billing", workspace_dir=self.tmp)["url"], "http://localhost:8002/__oumv/rpc")
        self.assertEqual(OUMVGateway._resolve_client_url(runtime="service:billing", workspace_dir=self.tmp), "http://localhost:8002/__oumv/rpc")

    def test_backend_http_calls_and_base_url_resolution(self):
        _write(os.path.join(self.tmp, ".env"), "BILLING_URL=http://billing.internal:8080/v1\n")
        _write(os.path.join(self.tmp, "docker-compose.yml"), "services:\n  billing:\n    ports:\n      - \"8081:8080\"\n")
        base_urls = discover_service_base_urls(self.tmp)
        self.assertEqual(base_urls["BILLING_URL"], "http://billing.internal:8080/v1")

        py_code = 'import httpx\nhttpx.post(f"{BILLING_URL}/charge")\nrequests.get("http://users-service:9000/api/users/42")\n'
        calls = extract_backend_http_calls(py_code, "orders/client.py", base_urls=base_urls)
        self.assertTrue(any(c["route"] == "/v1/charge" and c["targetService"] == "billing" for c in calls), calls)
        self.assertTrue(any(c["route"] == "/api/users/42" and c["targetService"] == "users-service" for c in calls), calls)

        go_code = 'http.NewRequest("POST", "http://payments:7000/pay", body)\n'
        gcalls = extract_backend_http_calls(go_code, "orders/client.go")
        self.assertEqual(gcalls[0]["method"], "POST")
        self.assertEqual(gcalls[0]["targetService"], "payments")

    def test_async_brokers_and_contracts(self):
        code = (
            'producer.send("orders.created", payload)\n'
            '@KafkaListener(topics = "orders.created")\n'
            'channel.basic_publish(exchange="", routing_key="billing.jobs")\n'
            'nc.subscribe("notifications.email")\n'
            'redis.publish("cache.invalidate", key)\n'
            'sqs.send_message(QueueUrl="https://sqs.us-east-1.amazonaws.com/123/invoices")\n'
        )
        ops = extract_async_channel_ops(code, "svc/events.py")
        brokers = {(o["broker"], o["role"], o["channel"]) for o in ops}
        self.assertIn(("kafka", "producer", "orders.created"), brokers)
        self.assertIn(("kafka", "consumer", "orders.created"), brokers)
        self.assertIn(("rabbitmq", "producer", "billing.jobs"), brokers)
        self.assertIn(("nats", "consumer", "notifications.email"), brokers)
        self.assertIn(("redis", "producer", "cache.invalidate"), brokers)
        self.assertIn(("sqs", "producer", "invoices"), brokers)

        links = build_event_links(ops, service_name="orders")
        self.assertTrue(any(lk["channel"]["id"] == "async.channel:kafka:orders.created" and lk["target"]["type"] == "backend.consumer" for lk in links))

        proto = 'service BillingService {\n  rpc Charge(ChargeReq) returns (ChargeResp);\n}\n'
        pc = extract_proto_contracts(proto, "proto/billing.proto")
        self.assertEqual(pc[0]["service"], "BillingService")
        self.assertEqual(pc[0]["operation"], "Charge")

        gql = 'type Query {\n  order(id: ID!): Order\n}\n'
        gc = extract_graphql_contracts(gql, "schema.graphql")
        self.assertEqual(gc[0]["operation"], "order")

    def test_federated_multi_repo_graph(self):
        orders = os.path.join(self.tmp, "orders-svc")
        billing = os.path.join(self.tmp, "billing-svc")
        _write(os.path.join(orders, "client.py"), 'import requests\nrequests.post("http://billing-svc:8080/api/charge")\nproducer.send("orders.created", {})\n')
        _write(os.path.join(orders, "openapi.json"), json.dumps({"openapi": "3.0.0", "paths": {"/api/charge": {"post": {"operationId": "charge"}}}}))
        _write(os.path.join(billing, "main.py"), 'from fastapi import FastAPI\napp = FastAPI()\n@app.post("/api/charge")\ndef charge():\n    return {}\n@KafkaListener(topics="orders.created")\ndef on_order(): pass\n')
        _write(os.path.join(billing, "openapi.json"), json.dumps({"openapi": "3.0.0", "paths": {"/api/charge": {"post": {"operationId": "charge"}}}}))
        _write(os.path.join(self.tmp, ".tokensafe", "federation.json"), json.dumps({"services": [{"name": "orders-svc", "path": "orders-svc"}, {"name": "billing-svc", "path": "billing-svc"}]}))

        repos = discover_federated_repos(self.tmp)
        self.assertEqual(len(repos), 2)
        g = build_federated_graph(self.tmp)
        self.assertEqual(g["mode"], "FEDERATED_CROSS_REPO_GRAPH")
        rels = {e["relation"] for e in g["edges"]}
        self.assertIn("cross_repo_calls", rels)
        self.assertIn("shared_contract", rels)
        self.assertIn("cross_repo_event", rels)

    def test_runtime_l4_fetch_xhr_and_traceparent_confirmation(self):
        _write(os.path.join(self.tmp, "backend", "main.py"), 'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/api/orders")\ndef list_orders(): return []\n')
        _write(os.path.join(self.tmp, "frontend", "src", "api.ts"), "export function load() { return fetch('/api/orders'); }\n")

        def fake_rpc(url, method, params):
            level = params.get("level")
            if "fe" in url:
                if level == "L1":
                    return {"components": [{"id": "orders-view"}]}
                return {"traces": [{"type": "fetch", "method": "GET", "url": "/api/orders", "route": "/orders", "traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb-01"}]}
            if "orders" in url:
                if level == "L1":
                    return {"endpoints": [{"method": "GET", "path": "/api/orders"}]}
                return {"traces": [{"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-cccccccccccccccc-01", "outboundCalls": [{"method": "POST", "url": "/api/audit", "statusCode": 200}]}]}
            if "audit" in url:
                if level == "L1":
                    return {"endpoints": [{"method": "POST", "path": "/api/audit"}]}
                return {"traces": [{"traceparent": "00-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-dddddddddddddddd-01"}]}
            return {}

        svcs = {
            "orders": {"name": "orders", "role": "backend", "url": "http://orders/__oumv/rpc"},
            "audit": {"name": "audit", "role": "backend", "url": "http://audit/__oumv/rpc"},
        }
        g = build_unified_graph(workspace_dir=self.tmp, fe={"url": "http://fe/__oumv/rpc"}, be=svcs["orders"], services=svcs, rpc_call=fake_rpc)
        self.assertGreaterEqual(g["provenanceSummary"]["frontendTracesObserved"], 1)
        self.assertGreaterEqual(g["provenanceSummary"]["runtimeConfirmedEdges"], 2)
        self.assertEqual(g["missingEvidence"], [])
        self.assertTrue(any(e.get("relation") == "calls" and e.get("runtimeConfirmed") and e["evidence"]["provenance"] == "runtime" for e in g["edges"]))
        self.assertTrue(any(e.get("relation") == "trace_correlated" and e.get("runtimeConfirmed") for e in g["edges"]))


if __name__ == "__main__":
    unittest.main()
