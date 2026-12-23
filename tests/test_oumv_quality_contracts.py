"""Unit tests for OUMV assertions, contracts, golden snapshots, and schema constraints (TS-INT-10..12, 17, 22)."""

import json
import os
import shutil
import tempfile
import unittest

from tokensafe.oumv_contract import validate_json_schema, validate_verify_response_contract
from tokensafe.oumv_expect import evaluate_expect
from tokensafe.oumv_golden import capture_golden, compare_golden
from tokensafe.schema_constraints import validate_payload_against_schema


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


class TestOumvQualityAndContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ts_oumv_quality_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_evaluate_expect_pass_and_fail(self):
        expect = {
            "statusCode": [200, 201],
            "fields": {"data.ok": True},
            "predicates": [
                {"path": "data.total", "op": "gte", "value": 10},
                {"path": "data.items[0].name", "op": "contains", "value": "Widget"},
                {"path": "data.id", "op": "type", "value": "integer"},
                {"path": "data.code", "op": "regex", "value": r"^ORD-\d+$"},
            ],
            "state": {"count": 1},
        }
        status, mm = evaluate_expect(
            expect,
            status_code=200,
            body={"data": {"ok": True, "total": 25, "id": 7, "code": "ORD-42", "items": [{"name": "Super Widget"}]}},
            state={"count": 1},
        )
        self.assertEqual(status, "passed")
        self.assertEqual(mm, [])

        # Silent invalid data at HTTP 200 MUST fail
        status2, mm2 = evaluate_expect(
            expect,
            status_code=200,
            body={"data": {"ok": False, "total": -5, "id": "wrong", "code": "BAD", "items": [{"name": "Other"}]}},
            state={"count": 0},
        )
        self.assertEqual(status2, "failed")
        self.assertGreaterEqual(len(mm2), 5)

    def test_contract_validation_openapi_and_ref(self):
        spec = {
            "openapi": "3.0.3",
            "paths": {
                "/api/orders/{id}": {
                    "get": {
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {"$ref": "#/components/schemas/Order"}
                                    }
                                }
                            }
                        }
                    }
                }
            },
            "components": {
                "schemas": {
                    "Order": {
                        "type": "object",
                        "required": ["id", "total"],
                        "additionalProperties": False,
                        "properties": {
                            "id": {"type": "integer"},
                            "total": {"type": "number", "minimum": 0},
                            "status": {"type": "string", "enum": ["pending", "paid"]},
                        },
                    }
                }
            },
        }
        _write(os.path.join(self.tmp, "openapi.json"), json.dumps(spec))

        ok = validate_verify_response_contract(
            workspace_dir=self.tmp, target="GET /api/orders/42", status_code=200,
            body={"id": 42, "total": 99.5, "status": "paid"},
        )
        self.assertEqual(ok["status"], "passed")

        bad = validate_verify_response_contract(
            workspace_dir=self.tmp, target="GET /api/orders/42", status_code=200,
            body={"id": "42", "total": -1, "status": "unknown", "extra": True},
        )
        self.assertEqual(bad["status"], "failed")
        self.assertGreaterEqual(len(bad["errors"]), 4)

    def test_golden_capture_and_structural_diff(self):
        v1 = {"statusCode": 200, "diff": {"responseBody": json.dumps({"id": 1, "price": 100, "name": "A"})}}
        cap = capture_golden(self.tmp, "GET /api/product/1", v1)
        self.assertTrue(cap["captured"])

        same = compare_golden(self.tmp, "GET /api/product/1", v1)
        self.assertTrue(same["matched"])

        v2 = {"statusCode": 200, "diff": {"responseBody": json.dumps({"id": 1, "price": 0, "currency": "USD"})}}
        diff = compare_golden(self.tmp, "GET /api/product/1", v2)
        self.assertFalse(diff["matched"])
        self.assertIn("currency", diff["added"])
        self.assertIn("name", diff["removed"])
        self.assertTrue(any(c["path"] == "price" for c in diff["changed"]))

    def test_static_schema_constraints_prisma_and_sql(self):
        _write(os.path.join(self.tmp, "schema.prisma"), """
enum Role {
  USER
  ADMIN
}
model User {
  id Int @id @default(autoincrement())
  email String @unique
  age Int
  role Role
}
""")
        ok = validate_payload_against_schema(self.tmp, "POST /api/users", {"email": "a@b.com", "age": 30, "role": "USER"})
        self.assertEqual(ok["status"], "passed")

        bad = validate_payload_against_schema(self.tmp, "POST /api/users", {"age": "thirty", "role": "GHOST"})
        self.assertEqual(bad["status"], "failed")
        kinds = {v["kind"] for v in bad["violations"]}
        self.assertIn("not_null", kinds)
        self.assertIn("type", kinds)
        self.assertIn("enum", kinds)

        # Also test SQL DDL
        sql_dir = tempfile.mkdtemp(prefix="ts_sql_cons_")
        try:
            _write(os.path.join(sql_dir, "001_init.sql"), "CREATE TABLE orders (id INT PRIMARY KEY, amount INT NOT NULL, title TEXT NOT NULL);\n")
            res = validate_payload_against_schema(sql_dir, "POST /orders", {"amount": 50})
            self.assertEqual(res["status"], "failed")
            self.assertTrue(any(v["column"] == "title" for v in res["violations"]))
        finally:
            shutil.rmtree(sql_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
