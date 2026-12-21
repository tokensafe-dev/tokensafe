"""Read-only measurement of model-visible hook injections against token budgets.

The hook payload is what the model pays for on every event: a lean hook does
not help if its SessionStart banner is 900 tokens. This module runs the real
hook scripts as subprocesses with isolated state (same pattern as
``scripts/bench_hooks.py``) and counts only the text the model actually sees,
never ``render_info.markdown`` or metadata.

Report-first: nothing here changes a hook's output or exit path. ``doctor
--hook-budget`` prints the report and exits 0 unless ``--strict`` is passed;
CI uses ``scripts/bench_hook_budget.py`` with a committed ratchet baseline.
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from tokensafe.tokenizer import estimate_tokens

ROOT = Path(__file__).resolve().parents[1]

# Target budgets in tokens. SessionStart and PreInvocation are the contract
# values; the rest start as ceilings that keep per-event injections from
# creeping back in. All are overridable through a JSON file (see load_budgets).
DEFAULT_BUDGETS: Dict[str, int] = {
    "antigravity:SessionStart:default": 350,
    "antigravity:PreInvocation:new_turn": 80,
    "antigravity:PreInvocation:tool_loop": 0,
    "antigravity:PreToolUse:allow": 0,
    "antigravity:PreToolUse:deny": 160,
    "antigravity:Stop:budget_nudge": 40,
    "claude_code:SessionStart:default": 350,
    "claude_code:UserPromptSubmit:default": 120,
    "claude_code:PreToolUse:allow": 0,
    "claude_code:PreToolUse:deny": 160,
    "claude_code:PostToolUse:default": 200,
    "kimi:SessionStart:default": 350,
    "kimi:UserPromptSubmit:default": 120,
    "kimi:PreToolUse:deny": 160,
    "kimi:PostToolUse:default": 200,
    "zcode:SessionStart:default": 350,
    "zcode:UserPromptSubmit:default": 120,
    "zcode:PreToolUse:deny": 160,
    "zcode:PostToolUse:default": 200,
}

HOSTS_WITHOUT_INJECTION = ("cursor", "codex")

_DENY_BASH = {"command": "rm -rf /"}
_LONG_PYTEST_OUTPUT = "\n".join(f"ok line {i}" for i in range(40)) + "\n==== 40 passed in 0.10s ===="
_PROMPT = (
    "Could you please help me refactor the payment service file src/payments/processor.py "
    "and specifically the charge_customer function so that it properly handles retries "
    "and idempotency keys without ever double charging a customer when the request is repeated"
)


def _key(host: str, event: str, phase: str) -> str:
    return f"{host}:{event}:{phase}"


def _specs(root: str) -> List[Dict[str, Any]]:
    """Hook invocations whose model-visible payload is measured."""
    ws = root
    agy = {
        "workspacePaths": [ws],
        "conversationId": "tokensafe-hook-budget",
        "cwd": ws,
    }
    claude = {
        "hook_event_name": "SessionStart",
        "session_id": "tokensafe-hook-budget",
        "cwd": ws,
        "source": "startup",
    }

    def cc(event: str, **extra: Any) -> Dict[str, Any]:
        payload = {
            "hook_event_name": event,
            "session_id": "tokensafe-hook-budget",
            "cwd": ws,
        }
        payload.update(extra)
        return payload

    def agy_event(**extra: Any) -> Dict[str, Any]:
        payload = dict(agy)
        payload.update(extra)
        return payload

    return [
        {
            "host": "antigravity",
            "event": "SessionStart",
            "phase": "default",
            "script": "session_start.py",
            "payload": agy,
        },
        {
            "host": "antigravity",
            "event": "PreInvocation",
            "phase": "new_turn",
            "script": "pre_invocation.py",
            "payload": agy_event(lastUserInput=_PROMPT, invocationNum=1),
            # Exercise the supported TOCP hint path too; otherwise a fresh
            # session legitimately injects nothing on PreInvocation.
            "env": {"TOKENSAFE_TOCP_HOOK_HINT": "1"},
        },
        {
            "host": "antigravity",
            "event": "PreInvocation",
            "phase": "tool_loop",
            "script": "pre_invocation.py",
            "payload": agy_event(lastUserInput=_PROMPT, invocationNum=1),
            "prime": [("pre_invocation.py", agy_event(lastUserInput=_PROMPT, invocationNum=1))],
        },
        {
            "host": "antigravity",
            "event": "PreToolUse",
            "phase": "allow",
            "script": "pre_tool_use.py",
            "payload": agy_event(
                toolCall={"name": "read_file", "args": {"Path": os.path.join(ws, "README.md")}}
            ),
        },
        {
            "host": "antigravity",
            "event": "PreToolUse",
            "phase": "deny",
            "script": "pre_tool_use.py",
            "payload": agy_event(toolCall={"name": "bash", "args": _DENY_BASH}),
        },
        {
            "host": "antigravity",
            "event": "Stop",
            "phase": "budget_nudge",
            "script": "stop_hook.py",
            "payload": agy_event(
                terminationReason="MAX_TOKEN_BUDGET_EXCEEDED",
                fullyIdle=False,
            ),
        },
        {
            "host": "claude_code",
            "event": "SessionStart",
            "phase": "default",
            "script": "claude_code_hook.py",
            "payload": claude,
        },
        {
            "host": "claude_code",
            "event": "UserPromptSubmit",
            "phase": "default",
            "script": "claude_code_hook.py",
            "payload": cc("UserPromptSubmit", prompt=_PROMPT),
        },
        {
            "host": "claude_code",
            "event": "PreToolUse",
            "phase": "allow",
            "script": "claude_code_hook.py",
            "payload": cc("PreToolUse", tool_name="Bash", tool_input={"command": "ls"}),
        },
        {
            "host": "claude_code",
            "event": "PreToolUse",
            "phase": "deny",
            "script": "claude_code_hook.py",
            "payload": cc("PreToolUse", tool_name="Bash", tool_input=_DENY_BASH),
        },
        {
            "host": "claude_code",
            "event": "PostToolUse",
            "phase": "default",
            "script": "claude_code_hook.py",
            "payload": cc(
                "PostToolUse",
                tool_name="Bash",
                tool_input={"command": "pytest -q"},
                tool_response={"stdout": _LONG_PYTEST_OUTPUT, "exit_code": 0},
            ),
        },
        {
            "host": "kimi",
            "event": "SessionStart",
            "phase": "default",
            "script": "kimi_hook.py",
            "payload": claude,
        },
        {
            "host": "kimi",
            "event": "UserPromptSubmit",
            "phase": "default",
            "script": "kimi_hook.py",
            "payload": cc("UserPromptSubmit", prompt=_PROMPT),
        },
        {
            "host": "kimi",
            "event": "PreToolUse",
            "phase": "deny",
            "script": "kimi_hook.py",
            "payload": cc("PreToolUse", tool_name="Bash", tool_input=_DENY_BASH),
        },
        {
            "host": "kimi",
            "event": "PostToolUse",
            "phase": "default",
            "script": "kimi_hook.py",
            "payload": cc(
                "PostToolUse",
                tool_name="Bash",
                tool_input={"command": "pytest -q"},
                tool_response={"stdout": _LONG_PYTEST_OUTPUT, "exit_code": 0},
            ),
        },
        {
            "host": "zcode",
            "event": "SessionStart",
            "phase": "default",
            "script": "zcode_hook.py",
            "payload": claude,
        },
        {
            "host": "zcode",
            "event": "UserPromptSubmit",
            "phase": "default",
            "script": "zcode_hook.py",
            "payload": cc("UserPromptSubmit", prompt=_PROMPT),
        },
        {
            "host": "zcode",
            "event": "PreToolUse",
            "phase": "deny",
            "script": "zcode_hook.py",
            "payload": cc("PreToolUse", tool_name="Bash", tool_input=_DENY_BASH),
        },
        {
            "host": "zcode",
            "event": "PostToolUse",
            "phase": "default",
            "script": "zcode_hook.py",
            "payload": cc(
                "PostToolUse",
                tool_name="Bash",
                tool_input={"command": "pytest -q"},
                tool_response={"stdout": _LONG_PYTEST_OUTPUT, "exit_code": 0},
            ),
        },
    ]


def extract_model_visible_text(response: Any) -> str:
    """Only the strings a host shows to the model, never user-facing banners."""
    if not isinstance(response, dict):
        return ""
    parts: List[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            parts.append(value)

    hso = response.get("hookSpecificOutput")
    if isinstance(hso, dict):
        add(hso.get("additionalContext"))
        add(hso.get("permissionDecisionReason"))

    steps = response.get("injectSteps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            message = step.get("systemMessage")
            if isinstance(message, dict):
                # render_info.markdown is user-visible only and must not count.
                add(message.get("systemMessage"))
            else:
                add(message)

    add(response.get("additionalContext"))
    if str(response.get("decision") or "") in ("deny", "ask", "force_ask", "continue", "block"):
        add(response.get("reason"))
    return "\n".join(parts)


def _run_hook(script: str, payload: Dict[str, Any], env: Dict[str, str]) -> Dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "hooks" / script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(ROOT),
        env=env,
        check=False,
        timeout=60,
    )
    raw = (proc.stdout or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _measure_spec(spec: Dict[str, Any]) -> Dict[str, Any]:
    workdir = tempfile.mkdtemp(prefix="tokensafe_hook_budget_")
    try:
        env = dict(os.environ)
        env["TOKENSAFE_HOME"] = workdir
        env["TOKENSAFE_DATA_DIR"] = workdir
        env["TOKENSAFE_DB_PATH"] = os.path.join(workdir, "metrics.db")
        # Some hooks read ~/.tokensafe state through Path.home(); isolate HOME
        # too or prior-session digests leak into the measurement and grow it.
        env["HOME"] = workdir
        env["USERPROFILE"] = workdir
        env["XDG_CONFIG_HOME"] = os.path.join(workdir, ".config")
        env["XDG_DATA_HOME"] = os.path.join(workdir, ".local", "share")
        # The measured hook must not leave background work behind: a detached
        # warm child crawls the real checkout into this one-shot workdir and
        # outlives the cleanup below (see tokensafe.startup_warm), and the
        # telemetry outbox keeps writing into it after the hook has answered.
        env["TOKENSAFE_STARTUP_WARM"] = "0"
        env["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
        env.update({str(k): str(v) for k, v in (spec.get("env") or {}).items()})
        for script, payload in spec.get("prime") or []:
            _run_hook(script, payload, env)
        response = _run_hook(spec["script"], spec["payload"], env)
        text = extract_model_visible_text(response)
        return {**spec, "tokens": estimate_tokens(text), "response_keys": sorted(response.keys())}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def measure_hook_payloads(root: Optional[str] = None) -> List[Dict[str, Any]]:
    """Measure every known hook event; no hook is modified."""
    workspace = os.path.abspath(root or str(ROOT))
    rows: List[Dict[str, Any]] = []
    for spec in _specs(workspace):
        measured = _measure_spec(spec)
        key = _key(spec["host"], spec["event"], spec["phase"])
        budget = DEFAULT_BUDGETS.get(key)
        tokens = int(measured.pop("tokens"))
        rows.append(
            {
                "host": spec["host"],
                "event": spec["event"],
                "phase": spec["phase"],
                "script": spec["script"],
                "key": key,
                "tokens": tokens,
                "budget": budget,
                "ok": True if budget is None else tokens <= budget,
                "response_keys": measured.get("response_keys", []),
            }
        )
    return rows


def load_budgets(path: Optional[str] = None) -> Dict[str, int]:
    budgets = dict(DEFAULT_BUDGETS)
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                custom = json.load(fh)
            if isinstance(custom, dict):
                for key, value in custom.items():
                    if isinstance(value, (int, float)):
                        budgets[str(key)] = int(value)
        except Exception as _ts_exc:
            _ts_record_swallowed('hook_budget', _ts_exc)
    return budgets


def load_baseline(path: Optional[str] = None) -> Dict[str, int]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    raw = data.get("rows") if isinstance(data.get("rows"), dict) else data
    out: Dict[str, int] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, (int, float)):
                out[str(key)] = int(value)
    return out


def apply_baseline(rows: List[Dict[str, Any]], baseline: Dict[str, int]) -> List[Dict[str, Any]]:
    """Annotate rows with the ratchet ceiling: max(target, frozen baseline).

    A row already over its target stays at its baseline until it is fixed, but
    any growth above that baseline fails. Rows within target fail on regression
    past the target.
    """
    for row in rows:
        base = baseline.get(row["key"])
        budget = row.get("budget")
        base_tokens = int(base or 0)
        budget_tokens = int(budget or 0)
        if base is not None and base_tokens > budget_tokens:
            # A row already over target may carry volatile bits (version/tip
            # lines); keep a small band so the gate catches growth, not noise.
            ceiling = base_tokens + max(4, base_tokens // 20)
        else:
            ceiling = max(budget_tokens, base_tokens)
        row["baseline"] = base
        row["gate_ok"] = row["tokens"] <= ceiling if (budget is not None or base is not None) else True
    return rows


def report_payload(rows: List[Dict[str, Any]], *, baseline: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    baseline = baseline or {}
    annotated = apply_baseline([dict(r) for r in rows], baseline)
    return {
        "hosts_without_injection": list(HOSTS_WITHOUT_INJECTION),
        "rows": annotated,
        "ok": all(bool(r.get("ok")) for r in annotated),
        "gate_ok": all(bool(r.get("gate_ok")) for r in annotated),
        "over_budget": [r["key"] for r in annotated if not r.get("ok")],
    }


def render_report(payload: Dict[str, Any]) -> str:
    lines = ["", "TokenSafe hook injection budget (model-visible text only)", ""]
    header = f"  {'host':<12} {'event':<17} {'phase':<13} {'tokens':>7} {'budget':>7} {'status':<8}"
    lines.append(header)
    lines.append("  " + "-" * (len(header) - 2))
    for row in payload.get("rows", []):
        budget = row.get("budget")
        budget_s = "-" if budget is None else str(budget)
        status = "ok" if row.get("ok") else "OVER"
        lines.append(
            f"  {row['host']:<12} {row['event']:<17} {row['phase']:<13} "
            f"{row['tokens']:>7} {budget_s:>7} {status:<8}"
        )
    skipped = payload.get("hosts_without_injection") or []
    if skipped:
        lines.append(f"  No injection by design: {', '.join(skipped)}")
    over = payload.get("over_budget") or []
    if over:
        lines.append("")
        lines.append(f"  Over target budget: {len(over)} row(s) — {', '.join(over)}")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    strict = "--strict" in argv
    baseline_path = None
    for idx, arg in enumerate(argv):
        if arg == "--baseline" and idx + 1 < len(argv):
            baseline_path = argv[idx + 1]
        elif arg.startswith("--baseline="):
            baseline_path = arg.split("=", 1)[1]
        elif arg == "--budgets" and idx + 1 < len(argv):
            global DEFAULT_BUDGETS
            DEFAULT_BUDGETS.update(load_budgets(argv[idx + 1]))
    rows = measure_hook_payloads()
    payload = report_payload(rows, baseline=load_baseline(baseline_path))
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(render_report(payload))
    return 1 if strict and not payload.get("gate_ok") else 0


if __name__ == "__main__":
    raise SystemExit(main())
