"""Response contract validation against JSON Schema / OpenAPI specs (TS-INT-11).

Pure Python stdlib validator for Draft 2020-12 subsets commonly used in OpenAPI 3.x:
type, required, properties, additionalProperties, items, enum, nullable,
minimum/maximum, minLength/maxLength, pattern, and local `$ref` pointers.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple


def _resolve_ref(ref: str, root: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    cur: Any = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur if isinstance(cur, dict) else None


def _check_type(val: Any, expected: Any, nullable: bool = False) -> bool:
    if val is None:
        return nullable or expected == "null" or (isinstance(expected, list) and "null" in expected)
    types = expected if isinstance(expected, list) else [expected]
    for t in types:
        if t == "string" and isinstance(val, str):
            return True
        if t == "integer" and isinstance(val, int) and not isinstance(val, bool):
            return True
        if t == "number" and isinstance(val, (int, float)) and not isinstance(val, bool):
            return True
        if t == "boolean" and isinstance(val, bool):
            return True
        if t == "array" and isinstance(val, list):
            return True
        if t == "object" and isinstance(val, dict):
            return True
        if t == "null" and val is None:
            return True
    return False


def validate_json_schema(
    value: Any,
    schema: Dict[str, Any],
    root: Optional[Dict[str, Any]] = None,
    path: str = "$",
    _depth: int = 0,
) -> List[str]:
    """Validates `value` against `schema` and returns human-readable error strings."""
    if _depth > 16 or not isinstance(schema, dict):
        return []
    root_doc = root if root is not None else schema
    errors: List[str] = []

    if "$ref" in schema:
        resolved = _resolve_ref(schema["$ref"], root_doc)
        if resolved is None:
            return [f"{path}: unresolved $ref {schema['$ref']}"]
        return validate_json_schema(value, resolved, root_doc, path, _depth + 1)

    if "type" in schema:
        if not _check_type(value, schema["type"], nullable=bool(schema.get("nullable"))):
            errors.append(f"{path}: expected type {schema['type']}, got {type(value).__name__}")
            return errors

    if "enum" in schema and isinstance(schema["enum"], list):
        if value not in schema["enum"]:
            errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")

    if isinstance(value, dict):
        for req in (schema.get("required") or []):
            if req not in value:
                errors.append(f"{path}.{req}: missing required field")
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for k, subschema in props.items():
            if k in value:
                errors.extend(validate_json_schema(value[k], subschema, root_doc, f"{path}.{k}", _depth + 1))
        if schema.get("additionalProperties") is False:
            extras = [k for k in value if k not in props]
            if extras:
                errors.append(f"{path}: unexpected properties {extras}")

    elif isinstance(value, list):
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            for idx, item in enumerate(value[:50]):
                errors.extend(validate_json_schema(item, items_schema, root_doc, f"{path}[{idx}]", _depth + 1))

    elif isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: string longer than maxLength {schema['maxLength']}")
        if "pattern" in schema:
            try:
                if not re.search(str(schema["pattern"]), value):
                    errors.append(f"{path}: string does not match pattern {schema['pattern']!r}")
            except re.error:
                pass

    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: value {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: value {value} > maximum {schema['maximum']}")

    return errors


def _normalize_route(path: str) -> str:
    p = re.sub(r'^https?://[^/]+', '', str(path or "").strip()).split("?")[0].split("#")[0]
    if not p.startswith("/"):
        p = "/" + p
    p = re.sub(r'\{[^}]+\}', '*', p)
    p = re.sub(r':[a-zA-Z_][a-zA-Z0-9_]*', '*', p)
    p = re.sub(r'/+', '/', p)
    return p[:-1] if len(p) > 1 and p.endswith("/") else p


def find_openapi_response_schema(
    workspace_dir: Optional[str],
    method: str,
    path: str,
    status_code: int,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]:
    """Finds (response_schema, full_spec, schema_label) in local OpenAPI JSON specs."""
    if not workspace_dir or not os.path.isdir(workspace_dir):
        return None, None, ""
    norm_target = _normalize_route(path)
    norm_method = (method or "GET").lower()

    for dirpath, dirnames, filenames in os.walk(workspace_dir):
        rel_dir = os.path.relpath(dirpath, workspace_dir)
        if (0 if rel_dir == "." else rel_dir.count(os.sep) + 1) > 3:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", "dist", "build", ".venv", "venv"}]
        for fname in filenames:
            low = fname.lower()
            if not low.endswith(".json"):
                continue
            if not any(tag in low for tag in ("openapi", "swagger", "api-spec", "apispec")):
                continue
            fpath = os.path.join(dirpath, fname)
            try:
                doc = json.loads(open(fpath, "r", encoding="utf-8").read())
            except Exception:
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
                continue
            for raw_p, ops in doc["paths"].items():
                if not isinstance(ops, dict):
                    continue
                np = _normalize_route(raw_p)
                if np != norm_target:
                    pat = "^" + re.escape(np).replace(r"\*", r"[^/]+") + "$"
                    if not re.match(pat, norm_target):
                        continue
                op = ops.get(norm_method)
                if not isinstance(op, dict):
                    continue
                responses = op.get("responses") or {}
                resp_obj = responses.get(str(status_code)) or responses.get(f"{str(status_code)[0]}XX") or responses.get("default")
                if isinstance(resp_obj, dict):
                    content = resp_obj.get("content") or {}
                    json_media = content.get("application/json") or {}
                    schema = json_media.get("schema") or resp_obj.get("schema")
                    if isinstance(schema, dict):
                        label = f"{os.path.relpath(fpath, workspace_dir)}#{norm_method.upper()} {raw_p} ({status_code})"
                        return schema, doc, label
    return None, None, ""


def validate_verify_response_contract(
    *,
    workspace_dir: Optional[str],
    target: str,
    status_code: Optional[int],
    body: Any,
    explicit_schema: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validates a verify response body against an explicit schema or discovered OpenAPI spec."""
    if isinstance(explicit_schema, dict) and explicit_schema:
        errs = validate_json_schema(body, explicit_schema, root=explicit_schema)
        return {
            "status": "failed" if errs else "passed",
            "schema": "explicit:contractSchema",
            "errors": errs[:20],
        }
    parts = (target or "").strip().split(None, 1)
    if len(parts) == 2 and parts[0].isupper():
        method, path = parts[0], parts[1]
    else:
        method, path = "GET", (target or "/")
    if not path.startswith("/"):
        return {"status": "unavailable", "errors": []}
    schema, root_doc, label = find_openapi_response_schema(workspace_dir, method, path, int(status_code or 200))
    if not schema:
        return {"status": "unavailable", "errors": []}
    errs = validate_json_schema(body, schema, root=root_doc)
    return {
        "status": "failed" if errs else "passed",
        "schema": label,
        "errors": errs[:20],
    }


def _find_standalone_json_schema(workspace_dir: Optional[str], path: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]:
    """Fallback: discover schemas/*.json or contracts/*.json matching the route leaf."""
    if not workspace_dir or not os.path.isdir(workspace_dir):
        return None, None, ""
    leaf = _normalize_route(path).strip("/").split("/")[-1].lower()
    if not leaf or leaf == "*":
        return None, None, ""
    for sub in ("schemas", "contracts"):
        sdir = os.path.join(workspace_dir, sub)
        if not os.path.isdir(sdir):
            continue
        for fname in sorted(os.listdir(sdir)):
            low = fname.lower()
            if not low.endswith(".json"):
                continue
            stem = low[:-5]
            if stem == leaf or stem == leaf.rstrip("s") or stem.startswith(leaf.rstrip("s") + "-"):
                fpath = os.path.join(sdir, fname)
                try:
                    doc = json.loads(open(fpath, "r", encoding="utf-8").read())
                except Exception:
                    continue
                if isinstance(doc, dict) and ("properties" in doc or "required" in doc or "type" in doc):
                    return doc, doc, os.path.relpath(fpath, workspace_dir)
    return None, None, ""


def find_route_response_schema(
    workspace_dir: Optional[str],
    target: str,
    status_code: Optional[int],
    explicit_schema: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]:
    if isinstance(explicit_schema, dict):
        return explicit_schema, explicit_schema, "explicit:contractSchema"
    parts = (target or "").strip().split(None, 1)
    method = parts[0] if len(parts) == 2 and parts[0].isupper() else "GET"
    path = parts[1] if len(parts) == 2 and parts[0].isupper() else target
    sc = status_code if isinstance(status_code, int) else 200
    schema, root, label = find_openapi_response_schema(workspace_dir, method, path, sc)
    if schema is not None:
        return schema, root, label
    return _find_standalone_json_schema(workspace_dir, path)
