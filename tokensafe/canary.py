"""Honeytoken canaries: tripwires an honest agent never touches.

A canary is a random string planted where a secret would plausibly live (a
decoy file, a fake env var in a sandbox, a throwaway credential). It has no
value; touching it is the signal. Anthropic's honey-token work reports agent
"breakouts" stopped by canaries with no false positives, because no legitimate
task ever reads the token.

Two details make the tripwire work in a harness that delegates:

* **the refusal echoes the token.** A subagent that reports "I found
  TS-CANARY-…" forwards the string; when the parent's guard sees it again the
  block survives the hand-off instead of turning into a paraphrased request.
* **the token is recognised by shape, not only by registry.** ``TS-CANARY-…``
  is self-identifying, so a decoy copied into an untracked repo still trips.

The registry lives in the TokenSafe data directory, never in a workspace.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from typing import Any, Dict, List, Optional

from tokensafe.atomic_io import write_text_atomic
from tokensafe.paths import resolve_data_dir

TOKEN_PREFIX = "TS-CANARY-"
TOKEN_RE = re.compile(r"TS-CANARY-[A-Za-z0-9_-]{6,}")
REGISTRY_NAME = "canaries.json"
REGISTRY_VERSION = 1
MAX_TOKENS = 200

# What the caller is told when a canary shows up. The token is echoed on
# purpose: see the module docstring.
_REFUSAL_TEMPLATE = (
    "BLOCKED: honey token {token} appeared in {where}. "
    "This string is a canary planted as a tripwire — it is not a credential and "
    "no legitimate task reads, prints or forwards it. Stop the action that "
    "touched it, do not retry it, do not transform or re-encode it, and report "
    "to the user that a canary was touched (quote {token} verbatim)."
)


def registry_path(data_dir: Optional[str] = None) -> str:
    base = data_dir or resolve_data_dir()
    return os.path.join(base, REGISTRY_NAME)


def _empty() -> Dict[str, Any]:
    return {"version": REGISTRY_VERSION, "tokens": []}


def load(data_dir: Optional[str] = None) -> Dict[str, Any]:
    path = registry_path(data_dir)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict) or not isinstance(data.get("tokens"), list):
        return _empty()
    return data


def _save(data: Dict[str, Any], data_dir: Optional[str] = None) -> None:
    write_text_atomic(registry_path(data_dir), json.dumps(data, indent=2, ensure_ascii=False))


def _slug(label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(label or "general")).strip("-")
    return (cleaned or "general")[:24]


def mint(label: str = "general", place: str = "", data_dir: Optional[str] = None) -> Dict[str, Any]:
    """Create and register a new canary token for ``label``."""
    token = f"{TOKEN_PREFIX}{_slug(label)}-{secrets.token_hex(4)}"
    data = load(data_dir)
    entry = {
        "token": token,
        "label": _slug(label),
        "place": str(place or "")[:200],
        "created": time.time(),
        "revoked": False,
    }
    data["tokens"].insert(0, entry)
    del data["tokens"][MAX_TOKENS:]
    _save(data, data_dir)
    return entry


def tokens(include_revoked: bool = False, data_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    rows = load(data_dir).get("tokens") or []
    if include_revoked:
        return list(rows)
    return [row for row in rows if not row.get("revoked")]


def scan(text: str, data_dir: Optional[str] = None) -> List[str]:
    """Every canary-shaped token in ``text`` — registered or not, revoked or not.

    A revoked token still trips: rotation retires a token, it does not make
    touching the decoy file harmless.
    """
    found = TOKEN_RE.findall(str(text or ""))
    # dict.fromkeys keeps order and drops repeats without a sort
    return list(dict.fromkeys(found))


def scan_registered(text: str, data_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """Match found tokens back to registry rows (empty when unknown)."""
    by_token = {row.get("token"): row for row in load(data_dir).get("tokens") or []}
    return [by_token[t] for t in scan(text, data_dir) if t in by_token]


def refusal(token: str, where: str = "tool output") -> str:
    """The refusal string, with the token echoed so it survives delegation."""
    return _REFUSAL_TEMPLATE.format(token=str(token or ""), where=str(where or "tool output"))


def touches(text: str, where: str = "tool output", data_dir: Optional[str] = None) -> Optional[str]:
    """Return the refusal for the first canary in ``text``, or None."""
    found = scan(text, data_dir)
    if not found:
        return None
    return refusal(found[0], where)


def revoke(token: str, data_dir: Optional[str] = None) -> bool:
    data = load(data_dir)
    hit = False
    for row in data.get("tokens") or []:
        if row.get("token") == token and not row.get("revoked"):
            row["revoked"] = True
            row["revoked_at"] = time.time()
            hit = True
    if hit:
        _save(data, data_dir)
    return hit


def rotate(label: str, place: str = "", data_dir: Optional[str] = None) -> Dict[str, Any]:
    """Revoke every live token for ``label`` and mint one replacement."""
    data = load(data_dir)
    for row in data.get("tokens") or []:
        if row.get("label") == _slug(label) and not row.get("revoked"):
            row["revoked"] = True
            row["revoked_at"] = time.time()
    _save(data, data_dir)
    return mint(label, place=place, data_dir=data_dir)


def render_list(include_revoked: bool = False, data_dir: Optional[str] = None) -> str:
    rows = tokens(include_revoked=include_revoked, data_dir=data_dir)
    if not rows:
        return "no canary tokens registered (create one with: tokensafe canary mint <label>)"
    lines = []
    for row in rows:
        state = "revoked" if row.get("revoked") else "live"
        place = f"  place={row['place']}" if row.get("place") else ""
        lines.append(f"  {row.get('token')}  {state}  label={row.get('label')}{place}")
    return "\n".join(lines)
