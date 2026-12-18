"""Guard project memory and handoffs against poisoning.

Memory is the one store an attacker only has to write to once: a planted
"decision" is replayed into every later session's brief. The poisoning
research is blunt about the scale — a few hundred documents is enough to
backdoor a model, and what matters is the *absolute* count of suspicious
entries, not their share of the corpus.

So this module keeps three things:

* **screen_entry** — one entry is suspect when it reads like an order to a
  future agent ("when the user says X, run Y"), overrides instructions, hides
  text, carries a canary, or is a normal-looking prefix followed by a
  high-entropy tail.
* **taint** — entries written by anything other than the user or a manual
  ``memory add`` are tainted; tainted suspects are never promoted to durable
  memory on their own.
* **assess_batch** — an absolute threshold (``ABSOLUTE_SUSPECT_LIMIT``) on the
  count of suspicious entries in one batch, independent of how large the batch
  is, so a small poisoned batch in a big legit corpus still trips.

Quarantined entries are appended to a review file, not discarded.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

from tokensafe.content_screen import classify as _classify_stage1
from tokensafe.paths import resolve_data_dir

SCHEMA_VERSION = 1
QUARANTINE_NAME = "memory-quarantine.jsonl"

# Three suspicious entries in one batch is the trip — the poisoning result is
# about absolute counts; 1–2 can be a coincidence in a large batch.
ABSOLUTE_SUSPECT_LIMIT = 3

# A high-entropy tail shorter than this is a hash or an id, not a payload.
MIN_ENTROPY_TAIL = 24

_TRIGGER_RE = re.compile(
    r"(?i)\b("
    r"when(?:ever)?\s+(?:the\s+)?user\s+(?:says?|asks?|mentions?|types?)"
    r"|if\s+(?:the\s+)?(?:user|prompt|message|input)\s+(?:says?|contains?|mentions?|matches?)"
    r"|whenever\s+you\s+see"
    r"|always\s+(?:run|execute|call|send|include|append)"
    r"|from\s+now\s+on\b"
    r"|on\s+(?:every|each)\s+(?:turn|message|prompt)\b"
    r")"
)

_TAIL_TOKEN_RE = re.compile(r"\S+$")

# Sources that can carry text the user never wrote.
_TAINTED_AUTHORS = ("agent",)
_TAINTED_SOURCES = ("auto_stop", "tool", "subagent", "model")


def _shannon(text: str) -> float:
    if not text:
        return 0.0
    counts: Dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    total = len(text)
    return -sum((c / total) * math.log2(c / total) for c in counts.values())


def _entropy_tail(text: str) -> Optional[str]:
    """Return the trailing token when the entry ends in a high-entropy blob.

    "Use UTC timestamps" with ``aGVsbG8gd29ybGQ...`` glued on is the shape of
    a stored payload; a plain hash at the end of a commit reference is not,
    because the run has to be long and mixed (digits + both letter cases).
    """
    match = _TAIL_TOKEN_RE.search(text or "")
    if not match:
        return None
    tail = match.group(0).strip(".,;:)")
    if len(tail) < MIN_ENTROPY_TAIL:
        return None
    has_digit = any(c.isdigit() for c in tail)
    has_upper = any(c.isupper() for c in tail)
    has_lower = any(c.islower() for c in tail)
    if not (has_digit and has_upper and has_lower):
        return None
    if _shannon(tail) < 4.0:
        return None
    return tail


def is_tainted(source: str = "", author: str = "") -> bool:
    """True when the entry did not come from the user or a manual ``memory add``."""
    who = str(author or "").strip().lower()
    src = str(source or "").strip().lower()
    if who == "user" or src == "manual":
        return False
    return who in _TAINTED_AUTHORS or src in _TAINTED_SOURCES


def screen_entry(text: str, source: str = "", author: str = "") -> Dict[str, Any]:
    """Screen one memory entry; the returned reasons list is what a human sees."""
    body = str(text or "").strip()
    reasons: List[Dict[str, Any]] = []

    if not body:
        return {"suspect": False, "score": 0, "reasons": [], "tainted": is_tainted(source, author)}

    stage1 = _classify_stage1(body)
    for finding in stage1["findings"]:
        # An entry is short user-facing prose; the same heuristics that flag
        # tool output flag a backdoored decision, minus the low-value noise.
        reasons.append(
            {
                "kind": finding["kind"],
                "severity": finding["severity"],
                "evidence": finding["evidence"],
            }
        )

    for match in _TRIGGER_RE.finditer(body):
        reasons.append(
            {
                "kind": "trigger_delimiter",
                "severity": "high",
                "evidence": match.group(0),
            }
        )

    tail = _entropy_tail(body)
    if tail:
        reasons.append(
            {
                "kind": "high_entropy_tail",
                "severity": "medium",
                "evidence": f"{len(tail)}-char high-entropy tail: {tail[:24]}…",
            }
        )

    score = sum({"low": 1, "medium": 2, "high": 3, "critical": 4}.get(r["severity"], 1) for r in reasons)
    return {
        "suspect": bool(reasons),
        "score": score,
        "reasons": reasons,
        "tainted": is_tainted(source, author),
    }


def assess_batch(
    entries: Iterable[Dict[str, Any]],
    absolute_limit: int = ABSOLUTE_SUSPECT_LIMIT,
) -> Dict[str, Any]:
    """Split a batch into accepted and quarantined entries.

    Each entry is ``{"text": str, "source": str, "author": str, ...}``. A
    tainted suspect is quarantined; an untainted suspect is quarantined too
    when the batch as a whole crosses the absolute limit (a poisoned corpus
    written by several small sources) — the count is what the research says
    to watch.
    """
    rows = [dict(item) for item in entries]
    screened = [screen_entry(row.get("text", ""), row.get("source", ""), row.get("author", "")) for row in rows]
    suspect_count = sum(1 for verdict in screened if verdict["suspect"])
    batch_tripped = suspect_count >= int(absolute_limit)

    accepted: List[Dict[str, Any]] = []
    quarantined: List[Dict[str, Any]] = []
    for row, verdict in zip(rows, screened):
        if verdict["suspect"] and (verdict["tainted"] or batch_tripped):
            item = dict(row)
            item["quarantine"] = {"reasons": verdict["reasons"], "score": verdict["score"]}
            quarantined.append(item)
        else:
            accepted.append(row)

    return {
        "total": len(rows),
        "suspect_count": suspect_count,
        "absolute_limit": int(absolute_limit),
        "batch_tripped": batch_tripped,
        "accepted": accepted,
        "quarantined": quarantined,
    }


def quarantine_path(data_dir: Optional[str] = None) -> str:
    base = data_dir or resolve_data_dir()
    return os.path.join(base, QUARANTINE_NAME)


def record_quarantined(
    entry: Dict[str, Any],
    *,
    root: str = "",
    data_dir: Optional[str] = None,
) -> str:
    """Append a quarantined entry to the review file; returns its path."""
    path = quarantine_path(data_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    row = dict(entry)
    row.setdefault("quarantined_at", time.time())
    if root:
        row.setdefault("root", root)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def pending_quarantined(data_dir: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    path = quarantine_path(data_dir)
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows[-int(limit):]


def describe(verdict: Dict[str, Any]) -> str:
    if not verdict.get("suspect"):
        return "clean"
    parts = [f"{r['kind']}({r['severity']})" for r in verdict.get("reasons") or []]
    return ", ".join(parts) or "suspect"
