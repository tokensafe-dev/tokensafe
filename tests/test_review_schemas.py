"""Schema conformance for the shared Review Gatekeeper contract.

The JSON Schemas in ``schemas/`` are the public contract; this test validates a
real decision/outcome/policy document against the required fields, enums and
scalar types without adding a jsonschema dependency (subset validator).
"""

from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace

from tokensafe.review_contracts import decision_record, outcome_record, wrap_decision
from tokensafe.review_policy import load_config_from_dict

SCHEMAS = os.path.join(os.path.dirname(__file__), "..", "schemas")


def _load(name: str) -> dict:
    with open(os.path.join(SCHEMAS, name), "r", encoding="utf-8") as fh:
        return json.load(fh)


_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "boolean": bool,
}


def validate(value, schema, path="") -> list:
    """Validate the JSON-Schema subset used by the review schemas."""
    problems = []
    if not isinstance(schema, dict):
        return problems
    if "const" in schema and value != schema["const"]:
        problems.append(f"{path}: expected const {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: {value!r} not in {schema['enum']}")
    expected = schema.get("type")
    if expected:
        py_type = _TYPES[expected]
        if expected == "integer" and isinstance(value, bool):
            problems.append(f"{path}: bool is not an integer")
        elif not isinstance(value, py_type):
            problems.append(f"{path}: expected {expected}, got {type(value).__name__}")
            return problems
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{path}: {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{path}: {value} > maximum {schema['maximum']}")
    if isinstance(value, str) and "minLength" in schema and len(value) < schema["minLength"]:
        problems.append(f"{path}: shorter than minLength {schema['minLength']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                problems.append(f"{path}: missing required {key}")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value:
                problems.extend(validate(value[key], sub, f"{path}.{key}"))
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for idx, item in enumerate(value):
            problems.extend(validate(item, schema["items"], f"{path}[{idx}]"))
    return problems


def _sample_decision() -> dict:
    assessment = SimpleNamespace(diff_hash="d" * 64, score=6, escalated_by=[])
    evidence = SimpleNamespace(tests_check="pass", ci_checks="pass")
    report = SimpleNamespace(
        assessment=assessment,
        evidence=evidence,
        findings=[],
        rules_fired=["docs_only"],
        tier="tier_0",
        mode="enforce",
        gate_passed=True,
        critic_status="disabled",
        policy_hash="p" * 64,
        policy_source="base",
        decision_id="",
    )
    record = decision_record(
        report=report,
        repo="acme/api",
        pr=7,
        base_sha="a" * 40,
        head_sha="b" * 40,
        action="label",
        stage="report",
        evaluator="engine-graph",
        signals=["files", "graph"],
        actor_type="system",
        actor_id="engine",
    )
    return wrap_decision(record)


class ReviewSchemaConformance(unittest.TestCase):
    def test_decision_document_matches_schema(self) -> None:
        schema = _load("review-decision.schema.json")
        problems = validate(_sample_decision(), schema, "decision")
        self.assertEqual(problems, [])

    def test_outcome_document_matches_schema(self) -> None:
        schema = _load("review-outcome.schema.json")
        record = outcome_record(
            decision_id="dec-1",
            repo="acme/api",
            pr=7,
            tier="tier_0",
            evaluator="engine-graph",
            time_to_merge_seconds=300,
        )
        problems = validate(record, schema, "outcome")
        self.assertEqual(problems, [])

    def test_policy_document_matches_schema(self) -> None:
        schema = _load("review-policy.schema.json")
        cfg = load_config_from_dict({"mode": "enforce", "rollout": {"stage": "approval"}})
        # Provenance keys are added at runtime and are not part of the file schema.
        document = {k: v for k, v in cfg.items() if k not in ("policy_hash", "policy_source")}
        problems = validate(document, schema, "policy")
        self.assertEqual(problems, [])

    def test_validator_rejects_bad_stage(self) -> None:
        schema = _load("review-decision.schema.json")
        bad = _sample_decision()
        bad["stage"] = "turbo"
        self.assertTrue(validate(bad, schema, "decision"))


if __name__ == "__main__":
    unittest.main()
