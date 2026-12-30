"""Per-session and per-subagent call / token budgets (proxy stage 1.65).

A runaway subagent fan-out (five children each re-reading the same 200 KB of
context) is invisible to the parent's own accounting: every child is a fresh
session with a fresh context window. This module keeps a small local ledger of
what each session has spent so the proxy can warn once, compact, and finally
stop a session that blew its budget.

Defaults are 0 = accounting only (no behaviour change until a budget is set):
  TOKENSAFE_SESSION_TOKEN_BUDGET   / config session_token_budget
  TOKENSAFE_SESSION_CALL_BUDGET    / config session_call_budget
  TOKENSAFE_SUBAGENT_TOKEN_BUDGET  / config subagent_token_budget
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import time
from typing import Any, Dict, Optional

from tokensafe.atomic_io import write_text_atomic
from tokensafe.bounded_flock import lock_file, unlock_file


STATE_FILENAME = "session_budgets.json"
TTL_SECONDS = 6 * 3600
MAX_SESSIONS = 500
WARN_RATIO = 0.8


def state_path() -> str:
    from tokensafe.paths import resolve_data_dir

    return os.path.join(resolve_data_dir(), STATE_FILENAME)


_SUBAGENT_STATE_CACHE: Dict[str, Any] = {"path": "", "mtime_ns": -1, "data": {}}


def _cached_load_state(path: str) -> Dict[str, Any]:
    """mtime-keyed read of session_budgets.json so classify_session stays cheap."""
    try:
        st = os.stat(path)
        mtime_ns = st.st_mtime_ns
    except OSError:
        return {}
    if _SUBAGENT_STATE_CACHE["path"] == path and _SUBAGENT_STATE_CACHE["mtime_ns"] == mtime_ns:
        return _SUBAGENT_STATE_CACHE["data"]
    loaded = _load_state(path)
    _SUBAGENT_STATE_CACHE["path"] = path
    _SUBAGENT_STATE_CACHE["mtime_ns"] = mtime_ns
    _SUBAGENT_STATE_CACHE["data"] = loaded
    return loaded


def _update_state_cache(path: str, state: Dict[str, Any]) -> None:
    try:
        mtime_ns = os.stat(path).st_mtime_ns
    except OSError:
        mtime_ns = -1
    _SUBAGENT_STATE_CACHE["path"] = path
    _SUBAGENT_STATE_CACHE["mtime_ns"] = mtime_ns
    _SUBAGENT_STATE_CACHE["data"] = state


def mark_subagent(session_id: str, parent_id: str = "") -> None:
    """Persistently tag a child session id (e.g. Antigravity UUID) as a subagent."""
    sid = str(session_id or "").strip()
    if not sid:
        return
    now = time.time()
    path = state_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lock_handle = None
    lock_kind = ""
    try:
        lock_handle = open(path + ".lock", "a+", encoding="utf-8")
        lock_kind = lock_file(lock_handle, 2.0)
    except Exception:
        lock_handle = None
    try:
        state = _prune(_load_state(path), now)
        row = state.get(sid)
        if not isinstance(row, dict):
            row = {"calls": 0, "est_tokens": 0, "kind": "subagent",
                   "started": now, "last_seen": now, "warned": False}
        row["kind"] = "subagent"
        row["is_subagent"] = True
        if parent_id:
            row["parent_id"] = str(parent_id)
        row["last_seen"] = now
        state[sid] = row
        try:
            write_text_atomic(path, json.dumps(state), fsync=False)
            _update_state_cache(path, state)
        except Exception as _ts_exc:
            _ts_record_swallowed('session_budgets', _ts_exc)
    finally:
        if lock_handle is not None:
            unlock_file(lock_handle, lock_kind)
            try:
                lock_handle.close()
            except Exception:
                pass


def is_antigravity_subagent_transcript(transcript_path: str) -> bool:
    """Detect an Antigravity child transcript from its head records (fail-open False).

    Subagent transcripts never open with USER_INPUT; they receive their brief via
    a SYSTEM_MESSAGE (source="SYSTEM") containing "[Message]" and "sender=".
    """
    tp = str(transcript_path or "").strip()
    if not tp or not os.path.isfile(tp):
        return False
    try:
        with open(tp, "rb") as fh:
            chunk = fh.read(16384)
    except OSError:
        return False
    saw_parent_msg = False
    seen = 0
    for raw_ln in chunk.splitlines():
        line = raw_ln.strip()
        if not line:
            continue
        try:
            rec = json.loads(line.decode("utf-8", errors="replace"))
        except (ValueError, TypeError):
            continue
        if not isinstance(rec, dict):
            continue
        seen += 1
        rtype = str(rec.get("type") or "")
        if rtype == "USER_INPUT":
            return False
        if rtype == "SYSTEM_MESSAGE" and str(rec.get("source") or "") == "SYSTEM":
            content = str(rec.get("content") or "")
            if "[Message]" in content and "sender=" in content:
                saw_parent_msg = True
        if seen >= 6:
            break
    return saw_parent_msg


def classify_session(session_id: str) -> str:
    """'subagent' for child session ids, 'main' otherwise."""
    sid_raw = str(session_id or "")
    sid = sid_raw.lower()
    if re.search(r"(?:^|[:_\-/])subagents?(?:$|[:_\-/])", sid) or "/subagents/agent-" in sid:
        return "subagent"
    if sid_raw:
        entry = _cached_load_state(state_path()).get(sid_raw)
        if isinstance(entry, dict) and entry.get("is_subagent"):
            if time.time() - _safe_last_seen(entry.get("last_seen")) <= TTL_SECONDS:
                return "subagent"
    return "main"


def _env_or_config_int(env_name: str, config_key: str) -> int:
    raw: Any = os.environ.get(env_name)
    if raw is None or str(raw).strip() == "":
        try:
            from tokensafe.config_store import read_config
            raw = read_config().get(config_key)
        except Exception:
            raw = None
    if raw is None or str(raw).strip() == "":
        return 0
    try:
        return max(0, int(float(str(raw))))
    except (TypeError, ValueError):
        return 0


def limits() -> Dict[str, int]:
    """Configured budgets; 0 means unlimited (accounting only)."""
    return {
        "session_tokens": _env_or_config_int("TOKENSAFE_SESSION_TOKEN_BUDGET", "session_token_budget"),
        "session_calls": _env_or_config_int("TOKENSAFE_SESSION_CALL_BUDGET", "session_call_budget"),
        "subagent_tokens": _env_or_config_int("TOKENSAFE_SUBAGENT_TOKEN_BUDGET", "subagent_token_budget"),
    }


def _load_state(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
            return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _safe_last_seen(val: Any) -> float:
    try:
        return float(val or 0)
    except (TypeError, ValueError):
        return 0.0


def _prune(state: Dict[str, Any], now: float) -> Dict[str, Any]:
    fresh = {
        sid: row for sid, row in state.items()
        if isinstance(row, dict) and now - _safe_last_seen(row.get("last_seen")) <= TTL_SECONDS
    }
    if len(fresh) > MAX_SESSIONS:
        ordered = sorted(fresh.items(), key=lambda kv: _safe_last_seen(kv[1].get("last_seen")))
        fresh = dict(ordered[-MAX_SESSIONS:])
    return fresh


def session_state(session_id: str) -> Dict[str, Any]:
    """Current ledger row for a session (read-only view)."""
    row = _load_state(state_path()).get(str(session_id or ""))
    return dict(row) if isinstance(row, dict) else {}


def record_usage(session_id: str, tokens: int = 0, calls: int = 1) -> Dict[str, Any]:
    """Add one request's (tokens, calls) to the session ledger; returns the row."""
    sid = str(session_id or "")
    now = time.time()
    path = state_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lock_handle = None
    lock_kind = ""
    try:
        lock_handle = open(path + ".lock", "a+", encoding="utf-8")
        lock_kind = lock_file(lock_handle, 2.0)
    except Exception:
        lock_handle = None
    try:
        state = _prune(_load_state(path), now)
        row = state.get(sid)
        if not isinstance(row, dict):
            row = {"calls": 0, "est_tokens": 0, "kind": classify_session(sid),
                   "started": now, "last_seen": now, "warned": False}
        row["calls"] = int(row.get("calls") or 0) + max(0, int(calls))
        row["est_tokens"] = int(row.get("est_tokens") or 0) + max(0, int(tokens))
        row["kind"] = row.get("kind") or classify_session(sid)
        row["last_seen"] = now
        state[sid] = row
        try:
            write_text_atomic(path, json.dumps(state), fsync=False)
        except Exception as _ts_exc:
            _ts_record_swallowed('session_budgets', _ts_exc)
        return dict(row)
    finally:
        if lock_handle is not None:
            unlock_file(lock_handle, lock_kind)
            try:
                lock_handle.close()
            except Exception:
                pass


def evaluate(session_id: str, tokens_this_request: int = 0) -> Dict[str, Any]:
    """Account this request and return the budget verdict atomically.

    {"decision": "allow"|"warn"|"exhausted", "kind", "reason", "state", "limits"}
    """
    sid = str(session_id or "")
    lim = limits()
    kind_guess = classify_session(sid)
    token_limit = lim["subagent_tokens"] if kind_guess == "subagent" else lim["session_tokens"]
    call_limit = 0 if kind_guess == "subagent" else lim["session_calls"]
    if kind_guess == "subagent" and not token_limit:
        try:
            from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
            _qa = _qa_eval()
            if _qa.enabled and _qa.gear >= 2:
                token_limit = 40_000 if _qa.gear == 2 else 15_000
        except Exception as _ts_exc:
            _ts_record_swallowed("session_budgets", _ts_exc)

    now = time.time()
    path = state_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lock_handle = None
    lock_kind = ""
    try:
        lock_handle = open(path + ".lock", "a+", encoding="utf-8")
        lock_kind = lock_file(lock_handle, 2.0)
    except Exception:
        lock_handle = None
    try:
        state = _prune(_load_state(path), now)
        row = state.get(sid)
        if not isinstance(row, dict):
            row = {"calls": 0, "est_tokens": 0, "kind": kind_guess,
                   "started": now, "last_seen": now, "warned": False}
        row["calls"] = int(row.get("calls") or 0) + 1
        row["est_tokens"] = int(row.get("est_tokens") or 0) + max(0, int(tokens_this_request))
        row["last_seen"] = now
        kind = row.get("kind") or kind_guess
        est = int(row.get("est_tokens") or 0)
        calls = int(row.get("calls") or 0)

        reason = ""
        exhausted = False
        if token_limit and est > token_limit:
            exhausted = True
            reason = f"token budget exceeded: ~{est:,} estimated tokens > {token_limit:,} allowed"
        elif call_limit and calls > call_limit:
            exhausted = True
            reason = f"call budget exceeded: {calls} requests > {call_limit} allowed"

        soft = False
        if not exhausted:
            if token_limit and est >= token_limit * WARN_RATIO:
                soft = True
                reason = f"token budget at ~{est:,} of {token_limit:,} estimated tokens"
            elif call_limit and calls >= call_limit * WARN_RATIO:
                soft = True
                reason = f"call budget at {calls} of {call_limit} requests"

        if exhausted:
            decision = "exhausted"
        elif soft and not row.get("warned"):
            decision = "warn"
            row["warned"] = True
        else:
            decision = "allow"
        if decision == "allow" and soft and not reason:
            reason = "budget close"

        state[sid] = row
        if lock_kind or lock_handle is None:
            try:
                write_text_atomic(path, json.dumps(state), fsync=False)
            except Exception as _ts_exc:
                _ts_record_swallowed('session_budgets', _ts_exc)
        return {"decision": decision, "kind": kind, "reason": reason, "state": dict(row), "limits": lim}
    finally:
        if lock_handle is not None:
            unlock_file(lock_handle, lock_kind)
            try:
                lock_handle.close()
            except Exception:
                pass


_SUBAGENT_GEAR_LIMITS = {
    1: (60_000, 20),
    2: (40_000, 12),
    3: (25_000, 8),
}


def subagent_gear_advisory(
    session_id: str,
    *,
    context_tokens: int = 0,
    llm_turns: int = 0,
    provider: str = "",
) -> Optional[str]:
    """Return a concise wrap-up advisory for subagents under Autopilot Gear >= 1."""
    if classify_session(session_id) != "subagent":
        return None
    try:
        from tokensafe.quota_autopilot import evaluate_autopilot as _qa_eval
        _qa = _qa_eval(provider=provider)
    except Exception:
        return None
    if not _qa.enabled or _qa.gear < 1:
        return None
    max_ctx, max_turns = _SUBAGENT_GEAR_LIMITS.get(_qa.gear, (60_000, 20))
    if int(context_tokens or 0) < max_ctx and int(llm_turns or 0) < max_turns:
        return None
    ctx_k = int(context_tokens or 0) // 1000
    return (
        f"[TokenSafe Subagent Budget · Gear {_qa.gear} ({_qa.gear_name})]: "
        f"~{ctx_k}k ctx / {int(llm_turns or 0)} turns — wrap up now and return a concise summary to parent."
    )


def _mark_warned(session_id: str) -> None:
    path = state_path()
    lock_handle = None
    lock_kind = ""
    try:
        lock_handle = open(path + ".lock", "a+", encoding="utf-8")
        lock_kind = lock_file(lock_handle, 2.0)
    except Exception:
        lock_handle = None
    try:
        state = _prune(_load_state(path), time.time())
        row = state.get(str(session_id or ""))
        if isinstance(row, dict):
            row["warned"] = True
            state[str(session_id or "")] = row
            try:
                write_text_atomic(path, json.dumps(state), fsync=False)
            except Exception as _ts_exc:
                _ts_record_swallowed('session_budgets', _ts_exc)
    finally:
        if lock_handle is not None:
            unlock_file(lock_handle, lock_kind)
            try:
                lock_handle.close()
            except Exception:
                pass


def budget_note(kind: str, reason: str, limits: Dict[str, int]) -> str:
    """The one-time system nudge appended to the tail of a warning request."""
    who = "This subagent" if kind == "subagent" else "This session"
    return (
        f"[TokenSafe Budget] {who} is approaching its budget ({reason}). "
        "Wrap up: summarize findings inline, stop re-reading files you already "
        "have, and hand the result back to the caller instead of expanding the task."
    )


def stop_message(kind: str, reason: str) -> str:
    who = "Subagent" if kind == "subagent" else "Session"
    return (
        f"TokenSafe budget stop ({who.lower()}): {reason}. "
        "The request was not sent upstream — summarize what you have and finish."
    )
