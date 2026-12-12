#!/usr/bin/env python3
"""Antigravity UserPromptSubmit hook: open the turn at the prompt.

PreInvocation fires before every LLM step, i.e. after the first tool batch has
already run. In the 2026-12-08 paidz replay the turn boundary landed at
14:42:17.52, half a second after three scoped_search calls completed, so their
4,318 estimated tokens were attributed to the session but not to the turn.
UserPromptSubmit fires before the model starts: record TURN_START here and
PreInvocation keeps the continuation/fallback logic.
"""

import hashlib
import json
import os
import sys

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


def _prompt_text(payload: dict) -> str:
    for key in ("prompt", "lastUserInput", "userPrompt", "userMessage", "message", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, dict):
            nested = value.get("text") or value.get("content")
            if isinstance(nested, str) and nested.strip():
                return nested
    return ""


def _root(payload: dict) -> str:
    paths = payload.get("workspacePaths")
    if isinstance(paths, list) and paths:
        return str(paths[0])
    return str(payload.get("cwd") or os.getcwd())


def main() -> None:
    try:
        from tokensafe.stdio_io import read_stdin_text
        raw = read_stdin_text()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    conversation_id = str(payload.get("conversationId") or "default_session")
    root = _root(payload)
    text = _prompt_text(payload)
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16] if text else ""

    try:
        from tokensafe.metrics import MetricsTracker
        from tokensafe.adapter_core import record_turn_start
        from tokensafe.host_session import record_prompt

        host_pid = os.getppid()
        tracker = MetricsTracker()
        try:
            record_prompt(conversation_id, root, "antigravity", host_pid=host_pid)
        except Exception:
            pass

        # Observability: a prompt that arrives while the previous turn is still
        # open supersedes it. The latest TURN_START already anchors the sum;
        # this marker closes the old turn in the event stream without a fake
        # final TURN_END.
        try:
            recent = tracker.get_last_events(conversation_id, ("TURN_START", "TURN_END"))
            last_start = recent.get("TURN_START") or {}
            last_end = recent.get("TURN_END") or {}
            previous_hash = str((last_start.get("details") or {}).get("prompt_hash") or "")
            still_open = bool(
                last_start
                and int(last_start.get("id", 0) or 0) > int(last_end.get("id", 0) or 0)
            )
            if still_open and digest and previous_hash and digest != previous_hash:
                tracker.record_event(
                    session_id=conversation_id,
                    event_type="TURN_SUPERSEDED",
                    original_tokens=0,
                    optimized_tokens=0,
                    details={"turn_id": int(last_start.get("id") or 0)},
                )
        except Exception:
            pass

        record_turn_start(
            tracker,
            conversation_id,
            root=root,
            agent="antigravity",
            source="prompt",
            prompt_hash=digest or None,
            host_pid=host_pid,
        )
    except Exception:
        pass

    print(json.dumps({}))


if __name__ == "__main__":
    main()
    # Skip interpreter finalization: a worker thread may still be inside
    # OpenSSL, and OPENSSL_cleanup under it is a SIGSEGV (see
    # tokensafe/hook_exit.py). The response is already flushed.
    from tokensafe.hook_exit import exit_hook
    exit_hook(0)

