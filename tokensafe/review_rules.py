"""Data-driven review rule packs.

Rules live in ``tokensafe/rules/*.json`` so a team can read (and the hosted App
can embed) the exact same policy. Every hit carries ``{id, tier, reason,
evidence}``; the router takes the maximum tier, and ``review explain`` prints the
per-file evidence. The hosted Go evaluator mirrors these packs and a golden
corpus keeps the two matchers aligned.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

RULES_DIR = os.path.join(os.path.dirname(__file__), "rules")
VALID_TIERS = ("tier_0", "tier_1", "tier_2")
DEFAULT_PACKS = ("migrations", "dependencies", "openapi", "network", "license")
_TIER_RANK = {tier: idx for idx, tier in enumerate(VALID_TIERS)}
_PACK_CACHE: Dict[str, List[Dict[str, Any]]] = {}


def _compile_optional(pattern: Any) -> Optional[re.Pattern[str]]:
    if not pattern:
        return None
    try:
        return re.compile(str(pattern))
    except re.error:
        return None


def _load_pack(name: str) -> List[Dict[str, Any]]:
    safe = os.path.basename(str(name or "").strip())
    if not safe:
        return []
    if safe in _PACK_CACHE:
        return _PACK_CACHE[safe]
    path = os.path.join(RULES_DIR, safe if safe.endswith(".json") else safe + ".json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError):
        # Do not cache empty lists permanently on transient read errors.
        return []
    rules = payload.get("rules") if isinstance(payload, dict) else None
    out: List[Dict[str, Any]] = []
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        rule = dict(rule)
        rule.setdefault("pack", str(payload.get("pack") or safe))
        rule["_compiled_added_regex"] = _compile_optional(rule.get("added_regex"))
        rule["_compiled_removed_regex"] = _compile_optional(rule.get("removed_regex"))
        rule["_compiled_ignore_regex"] = _compile_optional(rule.get("ignore_regex"))
        out.append(rule)
    _PACK_CACHE[safe] = out
    return out


def clear_pack_cache() -> None:
    """Clear compiled rule-pack cache (used in tests and hot reloads)."""
    _PACK_CACHE.clear()


def load_rules(packs: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    names = [p for p in (packs if packs is not None else DEFAULT_PACKS) if str(p).strip()]
    rules: List[Dict[str, Any]] = []
    for name in names:
        rules.extend(_load_pack(str(name)))
    return rules


def _norm(rel: str) -> str:
    path = str(rel or "").replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _basename(rel: str) -> str:
    return _norm(rel).rsplit("/", 1)[-1].lower()


def _file_matches(rule: Dict[str, Any], rel: str, all_paths: Iterable[str]) -> bool:
    path = _norm(rel)
    low = path.lower()
    base = _basename(path)
    basenames = [str(x).lower() for x in rule.get("path_basenames") or []]
    if basenames and base not in basenames:
        return False
    suffixes = [str(x).lower() for x in rule.get("path_suffixes") or []]
    if suffixes and not any(low.endswith(suffix) for suffix in suffixes):
        return False
    contains = [str(x).lower() for x in rule.get("path_contains") or []]
    if contains and not any(token in low for token in contains):
        return False
    present = {_basename(p) for p in all_paths}
    required_any = [str(x).lower() for x in rule.get("requires_any_path_basenames") or []]
    if required_any and not any(name in present for name in required_any):
        return False
    required_none = [str(x).lower() for x in rule.get("requires_no_path_basenames") or []]
    if required_none and any(name in present for name in required_none):
        return False
    return True


def parse_diff(raw_diff: str) -> Dict[str, Dict[str, List[Tuple[int, str]]]]:
    """Per-file added/removed lines with new-file (or old-file on delete) line numbers."""
    parsed: Dict[str, Dict[str, List[Tuple[int, str]]]] = {}
    current = ""
    old_file = ""
    new_line = 0
    old_line = 0
    for line in str(raw_diff or "").splitlines():
        if line.startswith("--- "):
            src = line[4:].strip()
            if src.startswith("a/"):
                src = src[2:]
            old_file = "" if src == "/dev/null" else _norm(src)
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target.startswith("b/"):
                target = target[2:]
            current = old_file if target == "/dev/null" else _norm(target)
            if current:
                parsed.setdefault(current, {"added": [], "removed": []})
            continue
        hunk = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if hunk:
            old_line = int(hunk.group(1))
            new_line = int(hunk.group(2))
            continue
        if not current:
            continue
        entry = parsed.setdefault(current, {"added": [], "removed": []})
        if line.startswith("+") and not line.startswith("+++"):
            entry["added"].append((new_line, line[1:]))
            new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            entry["removed"].append((old_line or new_line, line[1:]))
            old_line += 1
        elif line.startswith(" "):
            old_line += 1
            new_line += 1
    return parsed


_COMMENT_LINE_RE = re.compile(r"^\s*(?:#(?!!)|//|/\*|\*|<!--|--\s)")


def _first_match(
    pattern: Any,
    lines: List[Tuple[int, str]],
    *,
    ignore_comments: bool = False,
    ignore_regex: Any = None,
) -> Optional[Dict[str, Any]]:
    if not pattern:
        return None
    regex = pattern if isinstance(pattern, re.Pattern) else _compile_optional(pattern)
    if regex is None:
        return None
    ignore_re = ignore_regex if isinstance(ignore_regex, re.Pattern) else _compile_optional(ignore_regex)
    for line_no, text in lines:
        if ignore_comments and _COMMENT_LINE_RE.match(text):
            continue
        if ignore_re is not None and ignore_re.search(text):
            continue
        if regex.search(text):
            return {"line": int(line_no), "snippet": text.strip()[:160]}
    return None


def evaluate_rules(
    changed_files: Iterable[str],
    raw_diff: str,
    *,
    packs: Optional[Iterable[str]] = None,
    overrides: Optional[Dict[str, Any]] = None,
    critical_patterns: Optional[Iterable[str]] = None,
    parsed_diff: Optional[Dict[str, Dict[str, List[Tuple[int, str]]]]] = None,
) -> List[Dict[str, Any]]:
    """Return rule hits ordered by tier (highest first) for a unified diff."""
    files = [_norm(f) for f in changed_files or [] if str(f).strip()]
    parsed = parsed_diff if parsed_diff is not None else parse_diff(raw_diff)
    return _evaluate_parsed(files, parsed, packs, overrides, critical_patterns)


def evaluate_rule_patches(
    files: Iterable[Dict[str, Any]],
    *,
    packs: Optional[Iterable[str]] = None,
    overrides: Optional[Dict[str, Any]] = None,
    critical_patterns: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Same matcher over ``{path, patch}`` documents (hosted App parity corpus)."""
    parsed: Dict[str, Dict[str, List[Tuple[int, str]]]] = {}
    order: List[str] = []
    for file in files or []:
        if not isinstance(file, dict):
            continue
        path = _norm(file.get("path") or file.get("filename") or "")
        if not path:
            continue
        entry = {"added": [], "removed": []}
        new_line = 1
        for line in str(file.get("patch") or "").splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                entry["added"].append((new_line, line[1:]))
                new_line += 1
            elif line.startswith("-") and not line.startswith("---"):
                entry["removed"].append((new_line, line[1:]))
            else:
                new_line += 1
        parsed[path] = entry
        order.append(path)
    return _evaluate_parsed(order, parsed, packs, overrides, critical_patterns)


def _evaluate_parsed(
    files: List[str],
    parsed: Dict[str, Dict[str, List[Tuple[int, str]]]],
    packs: Optional[Iterable[str]],
    overrides: Optional[Dict[str, Any]],
    critical_patterns: Optional[Iterable[str]],
) -> List[Dict[str, Any]]:
    all_paths = list(dict.fromkeys(files + [p for p in parsed if p not in files]))
    overrides = overrides or {}
    hits_by_id: Dict[str, Dict[str, Any]] = {}
    for rule in load_rules(packs):
        rule_id = str(rule.get("id") or "").strip()
        if not rule_id:
            continue
        override = overrides.get(rule_id)
        if str(override or "").strip().lower() == "off":
            continue
        tier = str(override or "").strip().lower()
        if tier not in VALID_TIERS:
            tier = str(rule.get("tier") or "tier_1").strip().lower()
        if tier not in VALID_TIERS:
            tier = "tier_1"
        evidence: List[Dict[str, Any]] = []
        added_pat = rule.get("_compiled_added_regex") or rule.get("added_regex")
        removed_pat = rule.get("_compiled_removed_regex") or rule.get("removed_regex")
        ignore_pat = rule.get("_compiled_ignore_regex") or rule.get("ignore_regex")
        has_regex = bool(added_pat or removed_pat)
        ignore_comments = bool(rule.get("ignore_comments", False))
        for path in all_paths:
            if not _file_matches(rule, path, all_paths):
                continue
            entry = parsed.get(path) or {"added": [], "removed": []}
            added = _first_match(
                added_pat,
                entry["added"],
                ignore_comments=ignore_comments,
                ignore_regex=ignore_pat,
            )
            removed = _first_match(
                removed_pat,
                entry["removed"],
                ignore_comments=ignore_comments,
                ignore_regex=ignore_pat,
            )
            if has_regex and not (added or removed):
                continue
            hit = {"file": path, "line": 0, "snippet": ""}
            if added:
                hit.update(added)
            elif removed:
                hit.update(removed)
            evidence.append(hit)
            if len(evidence) >= 5:
                break
        if not evidence:
            continue
        existing = hits_by_id.get(rule_id)
        if existing is None:
            hits_by_id[rule_id] = {
                "id": rule_id,
                "tier": tier,
                "reason": str(rule.get("reason") or rule_id),
                "pack": str(rule.get("pack") or ""),
                "evidence": evidence,
            }
        else:
            if _TIER_RANK.get(tier, 1) > _TIER_RANK.get(str(existing["tier"]), 1):
                existing["tier"] = tier
                existing["reason"] = str(rule.get("reason") or rule_id)
            seen_files = {(e["file"], e["line"]) for e in existing["evidence"]}
            for item in evidence:
                key = (item["file"], item["line"])
                if key not in seen_files and len(existing["evidence"]) < 5:
                    existing["evidence"].append(item)
                    seen_files.add(key)
    hits: List[Dict[str, Any]] = list(hits_by_id.values())
    if critical_patterns:
        patterns = [str(p) for p in critical_patterns if str(p).strip()]
        if patterns:
            from tokensafe.review_router import _is_critical_path

            evidence = [
                {"file": path, "line": 0, "snippet": "critical path"}
                for path in all_paths
                if _is_critical_path(path, patterns)
            ]
            if evidence:
                hits.append(
                    {
                        "id": "builtin.critical_path",
                        "tier": "tier_1",
                        "reason": "Critical path touched",
                        "pack": "builtin",
                        "evidence": evidence[:5],
                        "escalate": False,
                    }
                )
    hits.sort(key=lambda hit: (-_TIER_RANK.get(str(hit.get("tier")), 1), str(hit.get("id"))))
    return hits


def escalate_tier(current: str, hits: Iterable[Dict[str, Any]]) -> str:
    """Maximum tier across escalating rule hits (builtin evidence excluded)."""
    tier = str(current or "tier_0")
    for hit in hits or []:
        if hit.get("escalate") is False:
            continue
        candidate = str(hit.get("tier") or "")
        if candidate in _TIER_RANK and _TIER_RANK[candidate] > _TIER_RANK.get(tier, 0):
            tier = candidate
    return tier
