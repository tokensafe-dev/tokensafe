"""Declarative assertion evaluator for OUMV verify `expect` blocks (TS-INT-10).

Pure stdlib evaluator supporting statusCode, dot/JSONPath fields, typed predicates,
and state checks. Returns (assertion_status, mismatches).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple


_MISSING = object()


def _resolve_path(data: Any, path: str) -> Any:
    """Resolves dot/bracket paths like `user.id`, `items[0].name`, or `$.data.total`."""
    p = (path or "").strip()
    if p.startswith("$."):
        p = p[2:]
    elif p == "$":
        return data
    if not p:
        return data
    cur = data
    tokens = re.findall(r'[^.\[\]]+|\[\d+\]', p)
    for tok in tokens:
        if tok.startswith("[") and tok.endswith("]"):
            idx = int(tok[1:-1])
            if isinstance(cur, (list, tuple)) and 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return _MISSING
        elif isinstance(cur, dict) and tok in cur:
            cur = cur[tok]
        else:
            return _MISSING
    return cur


def _type_matches(val: Any, expected_type: str) -> bool:
    t = str(expected_type or "").lower()
    if t == "null":
        return val is None
    if t == "boolean" or t == "bool":
        return isinstance(val, bool)
    if t == "integer" or t == "int":
        return isinstance(val, int) and not isinstance(val, bool)
    if t == "number" or t == "float":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if t == "string" or t == "str":
        return isinstance(val, str)
    if t == "array" or t == "list":
        return isinstance(val, list)
    if t == "object" or t == "dict":
        return isinstance(val, dict)
    return False


def _eval_predicate(actual: Any, op: str, expected: Any) -> bool:
    if op == "exists":
        want = True if expected is None else bool(expected)
        return (actual is not _MISSING) == want
    if actual is _MISSING:
        return op == "neq"
    if op == "eq":
        return actual == expected
    if op == "neq":
        return actual != expected
    if op == "contains":
        if isinstance(actual, str) and isinstance(expected, str):
            return expected in actual
        if isinstance(actual, (list, tuple, set)):
            return expected in actual
        if isinstance(actual, dict):
            return expected in actual
        return False
    if op == "in":
        if isinstance(expected, (list, tuple, set, str, dict)):
            return actual in expected
        return False
    if op == "type":
        return _type_matches(actual, str(expected))
    if op == "regex":
        try:
            return bool(re.search(str(expected), str(actual)))
        except re.error:
            return False
    if op in ("gt", "gte", "lt", "lte"):
        if not isinstance(actual, (int, float)) or isinstance(actual, bool):
            return False
        if not isinstance(expected, (int, float)) or isinstance(expected, bool):
            return False
        if op == "gt":
            return actual > expected
        if op == "gte":
            return actual >= expected
        if op == "lt":
            return actual < expected
        return actual <= expected
    return False


def evaluate_expect(
    expect: Optional[Dict[str, Any]],
    *,
    status_code: Optional[int] = None,
    body: Any = None,
    state: Optional[Dict[str, Any]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Evaluates an OUMV `expect` object.

    Returns:
        ("not_checked", []) when expect is empty/None, or when nothing failed but
        it carries sqlInvariants, which need the runtime's own transaction;
        ("passed", []) when all assertions pass;
        ("failed", mismatches) otherwise.
    """
    if not isinstance(expect, dict) or not expect:
        return "not_checked", []

    mismatches: List[Dict[str, Any]] = []

    if "statusCode" in expect and expect["statusCode"] is not None:
        want = expect["statusCode"]
        allowed = want if isinstance(want, list) else [want]
        if status_code not in allowed:
            mismatches.append({
                "path": "statusCode",
                "op": "in" if isinstance(want, list) else "eq",
                "expected": want,
                "received": status_code,
                "message": f"Expected statusCode {want}, received {status_code}",
            })

    fields = expect.get("fields")
    if isinstance(fields, dict):
        for path, exp_val in fields.items():
            actual = _resolve_path(body, path)
            if actual is _MISSING or actual != exp_val:
                mismatches.append({
                    "path": path,
                    "op": "eq",
                    "expected": exp_val,
                    "received": None if actual is _MISSING else actual,
                    "message": f"Expected '{path}' == {exp_val!r}, received {'<missing>' if actual is _MISSING else repr(actual)}",
                })

    predicates = expect.get("predicates")
    if isinstance(predicates, list):
        for pred in predicates:
            if not isinstance(pred, dict):
                continue
            path = str(pred.get("path") or "")
            op = str(pred.get("op") or "eq")
            exp_val = pred.get("value")
            actual = _resolve_path(body, path)
            if not _eval_predicate(actual, op, exp_val):
                mismatches.append({
                    "path": path,
                    "op": op,
                    "expected": exp_val,
                    "received": None if actual is _MISSING else actual,
                    "message": f"Predicate failed: '{path}' {op} {exp_val!r} (got {'<missing>' if actual is _MISSING else repr(actual)})",
                })

    exp_state = expect.get("state")
    if isinstance(exp_state, dict):
        st = state if isinstance(state, dict) else {}
        for key, exp_val in exp_state.items():
            actual = _resolve_path(st, key)
            if actual is _MISSING or actual != exp_val:
                mismatches.append({
                    "path": f"state.{key}",
                    "op": "eq",
                    "expected": exp_val,
                    "received": None if actual is _MISSING else actual,
                    "message": f"Expected state '{key}' == {exp_val!r}, received {'<missing>' if actual is _MISSING else repr(actual)}",
                })

    if mismatches:
        return "failed", mismatches
    return ("not_checked" if expect.get("sqlInvariants") else "passed"), []


def synthesize_default_expect(
    status_code: Optional[int] = None,
    contract_schema: Optional[Dict[str, Any]] = None,
    root_doc: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Synthesizes baseline structural assertions from a route's response contract."""
    if not isinstance(contract_schema, dict):
        return None
    schema = contract_schema
    if "$ref" in schema and isinstance(root_doc, dict):
        ref = str(schema["$ref"])
        if ref.startswith("#/"):
            cur: Any = root_doc
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                cur = cur.get(part) if isinstance(cur, dict) else None
            if isinstance(cur, dict):
                schema = cur
    req = schema.get("required")
    preds: List[Dict[str, Any]] = []
    if isinstance(req, list):
        for key in req[:20]:
            if isinstance(key, str) and key:
                preds.append({"path": key, "op": "exists", "value": True})
    if not preds:
        return None
    out: Dict[str, Any] = {"predicates": preds}
    if isinstance(status_code, int) and status_code < 400:
        out["statusCode"] = status_code
    return out
