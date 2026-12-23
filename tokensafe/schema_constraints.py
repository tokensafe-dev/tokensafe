"""Offline/static DB schema constraint validator (TS-INT-17).

Parses Prisma (`schema.prisma`) and SQL DDL (`CREATE TABLE`) files using pure stdlib
so static verify can catch missing NOT NULL / required fields, type mismatches, and
enum violations even when no live database is running.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional


_PRISMA_MODEL_RE = re.compile(r'\bmodel\s+([A-Za-z_]\w*)\s*\{([^}]*)\}', re.DOTALL)
_PRISMA_ENUM_RE = re.compile(r'\benum\s+([A-Za-z_]\w*)\s*\{([^}]*)\}', re.DOTALL)
_SQL_TABLE_RE = re.compile(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?["`]?([A-Za-z_]\w*)["`]?\s*\(([^;]+?)\)\s*;', re.IGNORECASE | re.DOTALL)


def _prisma_base_type(raw_type: str) -> str:
    t = raw_type.rstrip("?[]")
    return {
        "String": "string",
        "Int": "integer",
        "BigInt": "integer",
        "Float": "number",
        "Decimal": "number",
        "Boolean": "boolean",
    }.get(t, t)


def _sql_base_type(raw_type: str) -> str:
    t = raw_type.upper()
    if any(k in t for k in ("INT", "SERIAL")):
        return "integer"
    if any(k in t for k in ("FLOAT", "DOUBLE", "REAL", "NUMERIC", "DECIMAL")):
        return "number"
    if "BOOL" in t:
        return "boolean"
    if any(k in t for k in ("CHAR", "TEXT", "UUID", "VARCHAR", "CLOB")):
        return "string"
    return t.lower()


def extract_workspace_constraints(workspace_dir: str) -> Dict[str, Any]:
    """Extracts models/tables, required fields, types, unique/PK, FKs, and enums."""
    models: Dict[str, Dict[str, Any]] = {}
    enums: Dict[str, List[str]] = {}
    if not workspace_dir or not os.path.isdir(workspace_dir):
        return {"models": models, "enums": enums}

    for dirpath, dirnames, filenames in os.walk(workspace_dir):
        rel = os.path.relpath(dirpath, workspace_dir)
        if (0 if rel == "." else rel.count(os.sep) + 1) > 4:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", "dist", "build", ".venv", "venv"}]
        for fname in filenames:
            low = fname.lower()
            fpath = os.path.join(dirpath, fname)
            if low.endswith(".prisma"):
                text = open(fpath, "r", encoding="utf-8", errors="ignore").read()
                for em in _PRISMA_ENUM_RE.finditer(text):
                    vals = [ln.strip().split()[0] for ln in em.group(2).splitlines() if ln.strip() and not ln.strip().startswith("//")]
                    enums[em.group(1)] = vals
                for mm in _PRISMA_MODEL_RE.finditer(text):
                    name = mm.group(1)
                    fields: Dict[str, Dict[str, Any]] = {}
                    for line in mm.group(2).splitlines():
                        ln = line.strip()
                        if not ln or ln.startswith("//") or ln.startswith("@@"):
                            continue
                        parts = ln.split()
                        if len(parts) < 2:
                            continue
                        fname_p, ftype_p = parts[0], parts[1]
                        optional = ftype_p.endswith("?") or "@default(" in ln or "@updatedAt" in ln
                        fields[fname_p] = {
                            "type": _prisma_base_type(ftype_p),
                            "required": not optional,
                            "unique": "@unique" in ln or "@id" in ln,
                            "primaryKey": "@id" in ln,
                        }
                    models[name.lower()] = {"name": name, "source": os.path.relpath(fpath, workspace_dir), "fields": fields}
            elif low.endswith(".sql"):
                text = open(fpath, "r", encoding="utf-8", errors="ignore").read()
                for tm in _SQL_TABLE_RE.finditer(text):
                    tname = tm.group(1)
                    fields = {}
                    for raw_col in tm.group(2).split(","):
                        col = raw_col.strip()
                        if not col or re.match(r'^(?:PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CONSTRAINT|CHECK|KEY|INDEX)\b', col, re.IGNORECASE):
                            continue
                        cm = re.match(r'^["`]?([A-Za-z_]\w*)["`]?\s+([A-Za-z]+(?:\([^)]*\))?)(.*)$', col)
                        if not cm:
                            continue
                        cname, ctype, rest = cm.group(1), cm.group(2), cm.group(3).upper()
                        not_null = ("NOT NULL" in rest or "PRIMARY KEY" in rest) and "DEFAULT" not in rest
                        fields[cname] = {
                            "type": _sql_base_type(ctype),
                            "required": not_null,
                            "unique": "UNIQUE" in rest or "PRIMARY KEY" in rest,
                            "primaryKey": "PRIMARY KEY" in rest,
                        }
                    models[tname.lower()] = {"name": tname, "source": os.path.relpath(fpath, workspace_dir), "fields": fields}
    return {"models": models, "enums": enums}


def _match_model_for_target(target: str, models: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    t = re.sub(r'^[A-Z]+\s+', '', (target or "").strip()).lower()
    segments = [s for s in t.split("/") if s and s not in ("api", "v1", "v2", "v3") and not s.startswith(("{", ":"))]
    if not segments:
        return None
    for seg in reversed(segments):
        candidates = [seg, seg.rstrip("s")]
        for cand in candidates:
            if cand in models:
                return models[cand]
    return None


def validate_payload_against_schema(
    workspace_dir: str,
    target: str,
    payload: Any,
) -> Dict[str, Any]:
    """Validates a verify payload against statically parsed Prisma/SQL DDL constraints."""
    extracted = extract_workspace_constraints(workspace_dir)
    model = _match_model_for_target(target, extracted["models"])
    if not model or not isinstance(payload, dict):
        return {
            "status": "unavailable",
            "violations": [],
            "evidence": {"provenance": "static", "sourceAdapter": "tokensafe-schema-constraints", "confidence": "unknown"},
        }
    enums = extracted["enums"]
    violations: List[Dict[str, Any]] = []
    for fname, meta in model["fields"].items():
        if meta["required"] and (fname not in payload or payload[fname] is None):
            violations.append({"kind": "not_null", "table": model["name"], "column": fname, "message": f"Missing required field '{fname}'"})
            continue
        if fname not in payload or payload[fname] is None:
            continue
        val = payload[fname]
        ft = meta["type"]
        if ft == "integer" and not (isinstance(val, int) and not isinstance(val, bool)):
            violations.append({"kind": "type", "table": model["name"], "column": fname, "message": f"Expected integer for '{fname}', got {type(val).__name__}"})
        elif ft == "number" and not (isinstance(val, (int, float)) and not isinstance(val, bool)):
            violations.append({"kind": "type", "table": model["name"], "column": fname, "message": f"Expected number for '{fname}', got {type(val).__name__}"})
        elif ft == "boolean" and not isinstance(val, bool):
            violations.append({"kind": "type", "table": model["name"], "column": fname, "message": f"Expected boolean for '{fname}', got {type(val).__name__}"})
        elif ft == "string" and not isinstance(val, str):
            violations.append({"kind": "type", "table": model["name"], "column": fname, "message": f"Expected string for '{fname}', got {type(val).__name__}"})
        elif ft in enums and val not in enums[ft]:
            violations.append({"kind": "enum", "table": model["name"], "column": fname, "message": f"Value {val!r} not in enum {ft}"})

    return {
        "status": "failed" if violations else "passed",
        "model": model["name"],
        "source": model["source"],
        "violations": violations,
        "evidence": {"provenance": "static", "sourceAdapter": "tokensafe-schema-constraints", "confidence": "probable"},
    }
