"""Golden response/state snapshots and structural before/after diff (TS-INT-12).

Captures baseline OUMV verify results into `.tokensafe/golden/<slug>.json` (redacting
secrets) and compares subsequent runs structurally to catch silent data regressions
even when HTTP status remains 200 OK.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Set

from tokensafe.paths import ensure_tokensafe_gitignore
from tokensafe.secret_redactor import SecretRedactor


def _golden_path(workspace_dir: str, target: str) -> str:
    slug = re.sub(r'[^a-zA-Z0-9._-]+', '_', (target or "default").strip()).strip("_")[:60]
    digest = hashlib.sha256((target or "default").encode("utf-8")).hexdigest()[:8]
    gdir = os.path.join(workspace_dir, ".tokensafe", "golden")
    os.makedirs(gdir, exist_ok=True)
    ensure_tokensafe_gitignore(workspace_dir)
    return os.path.join(gdir, f"{slug}_{digest}.json")


def _extract_body(verify_result: Dict[str, Any]) -> Any:
    if not isinstance(verify_result, dict):
        return None
    diff = verify_result.get("diff")
    if isinstance(diff, dict) and "responseBody" in diff:
        raw = diff["responseBody"]
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except ValueError:
                return raw
        return raw
    return diff


def _redact_obj(val: Any) -> Any:
    if isinstance(val, str):
        safe, _, _ = SecretRedactor.redact_text(val)
        return safe
    if isinstance(val, list):
        return [_redact_obj(x) for x in val]
    if isinstance(val, dict):
        return {k: _redact_obj(v) for k, v in val.items()}
    return val


def capture_golden(
    workspace_dir: str,
    target: str,
    verify_result: Dict[str, Any],
    file_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Saves a baseline golden snapshot for `target`."""
    gpath = _golden_path(workspace_dir, target)
    snapshot = {
        "target": target,
        "capturedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "file": file_path or "",
        "statusCode": verify_result.get("statusCode"),
        "body": _redact_obj(_extract_body(verify_result)),
        "surfaceDiffCount": len(verify_result.get("surfaceDiff") or []),
    }
    tmp = f"{gpath}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, gpath)
    return {"captured": True, "path": gpath, "target": target, "statusCode": snapshot["statusCode"]}


def _diff_values(
    before: Any,
    after: Any,
    path: str,
    ignore: Set[str],
    added: List[str],
    removed: List[str],
    changed: List[Dict[str, Any]],
) -> None:
    if path in ignore:
        return
    if type(before) is not type(after):
        changed.append({"path": path, "before": before, "after": after})
        return
    if isinstance(before, dict):
        for k in before:
            sub = f"{path}.{k}" if path != "$" else k
            if sub in ignore:
                continue
            if k not in after:
                removed.append(sub)
            else:
                _diff_values(before[k], after[k], sub, ignore, added, removed, changed)
        for k in after:
            sub = f"{path}.{k}" if path != "$" else k
            if sub in ignore:
                continue
            if k not in before:
                added.append(sub)
    elif isinstance(before, list):
        if len(before) != len(after):
            changed.append({"path": f"{path}.length", "before": len(before), "after": len(after)})
        for i in range(min(len(before), len(after), 50)):
            _diff_values(before[i], after[i], f"{path}[{i}]", ignore, added, removed, changed)
    elif before != after:
        changed.append({"path": path, "before": before, "after": after})


def compare_golden(
    workspace_dir: str,
    target: str,
    verify_result: Dict[str, Any],
    ignore_paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Compares a live verify result against its captured golden snapshot."""
    gpath = _golden_path(workspace_dir, target)
    if not os.path.isfile(gpath):
        return {
            "matched": True,
            "baselineFound": False,
            "target": target,
            "message": "No golden snapshot captured for this target yet.",
        }
    snapshot = json.loads(open(gpath, "r", encoding="utf-8").read())
    ignore = set(ignore_paths or [])
    added: List[str] = []
    removed: List[str] = []
    changed: List[Dict[str, Any]] = []
    cur_body = _redact_obj(_extract_body(verify_result))
    _diff_values(snapshot.get("body"), cur_body, "$", ignore, added, removed, changed)
    status_changed = snapshot.get("statusCode") != verify_result.get("statusCode")
    matched = (not status_changed) and (not added) and (not removed) and (not changed)
    return {
        "matched": matched,
        "baselineFound": True,
        "capturedAt": snapshot.get("capturedAt", ""),
        "statusCodeChanged": status_changed,
        "beforeStatusCode": snapshot.get("statusCode"),
        "afterStatusCode": verify_result.get("statusCode"),
        "added": added[:30],
        "removed": removed[:30],
        "changed": changed[:30],
        "summary": (
            "golden snapshot matched"
            if matched
            else f"regression diff: +{len(added)} -{len(removed)} ~{len(changed)} statusChanged={status_changed}"
        ),
    }
