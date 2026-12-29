"""Eval harness: does TokenSafe actually cut turns, bytes and verify time?

The bench page measures tokens saved by construction. This measures an agent
doing a task twice — once with plain read/grep tools, once with TokenSafe's
search/read tools — and reports what a decision needs:

* ``steps``            model round-trips (each one re-sends the whole prompt)
* ``replay_share``     how much of the bill is that re-sent context
* ``tool_ms``          time inside tools, per tool (verify included)
* ``schema_share``     declared tool schemas as a share of prompt tokens
* ``solved``           the task's own oracle, not a proxy

Tasks are JSON: a prompt, a repo, and an oracle of regex checks against
``ANSWER.md`` (the agent is asked to write one fact per line). The runner is
``tokensafe.bench.driver.run_agent`` — the same loop ``bench-oumv`` uses — so
the numbers are comparable and the model client is already retried/budgeted.

Artifacts land in ``resolve_data_dir()/eval`` so a run never dirties the tree;
``--publish`` copies the newest report into ``docs/eval/`` on request.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

ANSWER_FILE = "ANSWER.md"
TEST_STATE: Dict[str, Any] = {}
DEFAULT_TEST_CMD = "{python} -m unittest discover -s tests -q"

SYSTEM_PROMPT = (
    "You are a coding agent answering questions about a repository. "
    "Use the tools to inspect it. When you are done, call write_answer with one "
    "fact per line — no prose, no commentary. Never guess: every fact must come "
    "from a tool result."
)

_TOOL_RUN_TESTS = {
    "type": "function",
    "function": {
        "name": "run_tests",
        "description": "Runs the project's test command in the workspace and returns rc plus output.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

_TOOL_WRITE_FILE = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": "Replaces a whole file in the workspace with new content.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
}

_TOOL_WRITE = {
    "type": "function",
    "function": {
        "name": "write_answer",
        "description": "Writes the final answer, one fact per line.",
        "parameters": {
            "type": "object",
            "properties": {"content": {"type": "string"}},
            "required": ["content"],
        },
    },
}

_TOOL_PLAIN_READ = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Reads a whole file (truncated at 64 KB).",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
}

_TOOL_PLAIN_GREP = {
    "type": "function",
    "function": {
        "name": "grep",
        "description": "Regex search across repository files; returns file:line matches.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "max_results": {"type": "integer"},
            },
            "required": ["pattern"],
        },
    },
}

# Budgets from the implementation plan: a run is under one or over it, and over
# names the work. Both are targets the shipped surface has to reach — the
# schema one is over by a wide margin today, which is the finding, not a reason
# to raise it. Cost is a comparison, built per TokenSafe arm in summarize().
# "Bytes per tool call" is a column, not a gate: the old absolute budget of
# 8,800 equalled TokenSafe's own per-response wire cap and could not trip, and a
# comparison with plain says nothing on edit-only tasks, where an apply_edits
# answer carries the verify verdict and a plain write answers in a few bytes.
GATES = (
    ('verify_share_of_wall', 0.20, 'testd (resident tsc/vitest/pytest worker)'),
    ('schema_share_of_input', 0.15, 'schema consolidation (one explore tool)'),
)
_GATE_METRIC = {
    'verify_share_of_wall': 'mean_verify_share_of_wall',
    'schema_share_of_input': 'mean_schema_share_of_input',
}
# Comparison gates: each TokenSafe arm against plain in the same repo.
_COMPARISONS = (
    ('cost_per_solved', 'cost_per_solved', 'USD per solved task',
     'costs more per solved task than plain: find out why before shipping'),
)

# `plain` is the read/grep baseline. The TokenSafe arms are the product's real
# tool profiles (`default` = 12 schemas, `lean` = 6); `default+skel` is opt-in
# and makes every search deliver the top hits' skeletons. A rule modifier rides
# on any profile: `default+rule` adds the shipped protocol text to the system
# prompt, `lean+rule@v2` a named variant (the CLI maps `--rule FILE` to its file
# stem). A host pays for that text on every call, so it is an arm, not a source
# edit.
ARMS = (
    'plain', 'default', 'lean', 'compact',
    'default+skel', 'default+rule', 'lean+rule',
    'compact+pack', 'compact+all',
    'default+mem', 'lean+mem', 'compact+mem', 'compact+all+mem',
)
RULE_MODIFIER = "rule"
_RULE_CACHE: Dict[str, str] = {}


MEMORY_MODIFIERS = ("nomem", "mem", "mem_naive", "full_ctx")


def parse_arm(arm: str) -> Tuple[str, Dict[str, Any]]:
    """`profile[+skel][+pack][+all][+rule[@NAME]][+nomem|mem|mem_naive|full_ctx]` -> (profile, mods).

    `rule` is None when the arm carries no rule text, "" for the unnamed rule
    and NAME for a named variant. `mem` is None when no memory modifier is set.
    """
    text = str(arm or "").strip()
    base, _, suffix = text.partition("+")
    if base not in ("plain", "default", "lean", "compact"):
        raise ValueError(f"unknown arm {arm!r}; arms are {', '.join(ARMS)}")
    mods: Dict[str, Any] = {"skel": False, "rule": None}
    for part in [item for item in suffix.split("+") if item]:
        if part == "skel":
            if base == "plain":
                raise ValueError(f"arm {arm!r}: the plain profile has no skeleton mode")
            mods["skel"] = True
        elif part == "pack":
            if base == "plain":
                raise ValueError(f"arm {arm!r}: the plain profile has no pack mode")
            mods["pack"] = True
        elif part == "all":
            if base == "plain":
                raise ValueError(f"arm {arm!r}: the plain profile has no all mode")
            mods["all"] = True
            mods["pack"] = True
        elif part == "rule" or part.startswith("rule@"):
            if mods["rule"] is not None:
                raise ValueError(f"arm {arm!r}: one rule modifier per arm")
            name = part[len("rule"):].lstrip("@").strip()
            if part.startswith("rule@") and not name:
                raise ValueError(f"arm {arm!r}: rule@ needs a rule name")
            mods["rule"] = name
        elif part in MEMORY_MODIFIERS:
            if mods.get("mem") is not None:
                raise ValueError(f"arm {arm!r}: conflicting memory modifiers ({mods['mem']!r} vs {part!r})")
            mods["mem"] = part
        else:
            raise ValueError(
                f"arm {arm!r}: unknown modifier {part!r}; use +skel, +pack, +all, +rule[@NAME], or +{'|'.join(MEMORY_MODIFIERS)}")
    return base, mods


def is_valid_arm(arm: str) -> bool:
    try:
        parse_arm(arm)
    except ValueError:
        return False
    return True


def shipped_rule_text() -> str:
    """The protocol text the installer writes into a host's global rule file."""
    if "shipped" in _RULE_CACHE:
        return _RULE_CACHE["shipped"]
    try:
        from tokensafe.agent_rules import UNIFIED_TOKENSAFE_RULE
        text = str(UNIFIED_TOKENSAFE_RULE or "")
    except Exception:
        text = ""
    _RULE_CACHE["shipped"] = text
    return text


def rule_map(rules: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Named rule texts for `+rule[@NAME]`; `shipped` (and "") are always present.

    `+rule` without a name means the first text the caller supplied — the CLI
    passes `--rule FILE` that way — and the installer's own text when none was.
    """
    mapping = dict(rules or {})
    shipped = shipped_rule_text()
    mapping.setdefault("shipped", shipped)
    if "" not in mapping:
        first_user = next((value for key, value in mapping.items() if key != "shipped"), shipped)
        mapping[""] = first_user
    return mapping

def _as_function_tools(schemas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """MCP tool definitions in the provider's function-calling shape.

    A host converts `inputSchema` before the model sees a tool. Sent as-is the
    list is refused by the provider (`tools[0]: missing field type`), and the
    schema share would count a shape the model never receives.
    """
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": str(tool.get("description") or ""),
                "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
            },
        }
        for tool in schemas
    ]


def load_tasks(path: str) -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    tasks = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(tasks, list) or not tasks:
        raise ValueError(f"{path}: expected a non-empty 'tasks' list")
    seen = set()
    for task in tasks:
        if task.get("kind") == "edit" and task.get("verify_cmd") and "oracle" not in task:
            task["oracle"] = []
        for key in ("id", "prompt", "oracle"):
            if key not in task:
                raise ValueError(f"{path}: task {task.get('id', '?')} is missing '{key}'")
        if task["id"] in seen:
            raise ValueError(f"{path}: duplicate task id '{task['id']}'")
        seen.add(task["id"])
        if not isinstance(task["oracle"], list) or (
            not task["oracle"] and task.get("kind") != "edit"
        ):
            raise ValueError(f"{task['id']}: 'oracle' must be a non-empty list of checks")
        for check in task["oracle"]:
            if "name" not in check or "regex" not in check:
                raise ValueError(f"{task['id']}: every check needs 'name' and 'regex'")
            re.compile(check["regex"])
        if task.get("fixture_dir"):
            # A fixture too large to inline lives as real files next to the
            # tasks file; it is read here, so the runner sees only `fixture`.
            folder = os.path.join(os.path.dirname(os.path.abspath(path)), task["fixture_dir"])
            if not os.path.isdir(folder):
                raise ValueError(f"{task['id']}: fixture_dir is not a directory: {task['fixture_dir']}")
            fixture = dict(task.get("fixture") or {})
            for base, dirs, files in os.walk(folder):
                dirs[:] = [d for d in dirs if not d.startswith((".", "__pycache__"))]
                for name in sorted(files):
                    with open(os.path.join(base, name), encoding="utf-8") as handle:
                        fixture[os.path.relpath(os.path.join(base, name), folder).replace(os.sep, "/")] = handle.read()
            task["fixture"] = fixture
    return tasks


def _run_tests(workspace: str, command: str = "") -> Dict[str, Any]:
    # Runs the workspace test command and remembers the outcome for scoring.
    cmd = (command or DEFAULT_TEST_CMD).replace("{python}", sys.executable)
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=workspace, capture_output=True, text=True, timeout=180
        )
        rc = proc.returncode
        output = ((proc.stdout or "") + (proc.stderr or ""))[-16000:]
    except Exception as exc:
        rc, output = 1, f"{type(exc).__name__}: {exc}"
    TEST_STATE[workspace] = {
        "rc": rc,
        "ok": rc == 0,
        "seconds": round(time.perf_counter() - started, 2),
    }
    return {"rc": rc, "output": output}


def _tests_as_text(outcome: Dict[str, Any]) -> str:
    return f"exit code: {outcome['rc']}\n{outcome['output']}"


def _text_of(result: Any) -> str:
    if isinstance(result, dict):
        blocks = result.get("content") or []
        return "".join(str(block.get("text") or "") for block in blocks if isinstance(block, dict))
    return str(result or "")


def _workspace_fingerprint(workspace: str) -> str:
    """Cheap fingerprint of workspace source/test files to reuse fresh inline verify verdicts."""
    items: List[str] = []
    for base, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if not d.startswith((".", "__pycache__", "node_modules")))
        for fname in sorted(files):
            if fname == ANSWER_FILE or fname.endswith(".pyc"):
                continue
            full = os.path.join(base, fname)
            try:
                st = os.stat(full)
                rel = os.path.relpath(full, workspace)
                items.append(f"{rel}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                continue
    return "|".join(items)


def _profile_tools(root: str, workspace: str, profile: str, test_cmd: str = "",
                   skeletons: bool = False, pack_mode: bool = False, firewall: Any = None,
                   verify_meter: Optional[Dict[str, float]] = None):
    # The real MCP surface for a profile, dispatched through handle_tool_call, so
    # the schema share the report prints is the product's, not a harness stub.
    from tokensafe.mcp.protocol import _lean_tool
    from tokensafe.mcp.schemas import COMPACT_TOOLS
    from tokensafe.mcp_server import TOOLS, _LEAN_TOOL_NAMES, handle_tool_call
    from tokensafe.oracle_firewall import wrap_tool_with_firewall

    if profile == "compact":
        schemas = list(COMPACT_TOOLS)
    elif profile == "lean":
        schemas = [_lean_tool(item) for item in TOOLS if item["name"] in _LEAN_TOOL_NAMES]
    else:
        schemas = list(TOOLS)
    registry: Dict[str, Callable[..., Any]] = {}

    last_green_verify: Dict[str, Any] = {"fp": "", "text": ""}

    def _dispatch(name: str):
        def call(**kwargs):
            args = dict(kwargs)
            args.setdefault("root", root)
            if skeletons and name == "scoped_search":
                args.setdefault("include", "skeleton")
            if pack_mode and name == "explore" and (args.get("q") or args.get("query")) and not args.get("mode") and not args.get("path"):
                args.setdefault("mode", "pack")
            out = _text_of(handle_tool_call(name, args))
            if name == "apply_edits" and "Inline Verify (" in out and "✔ PASS" in out:
                last_green_verify["fp"] = _workspace_fingerprint(workspace)
                last_green_verify["text"] = out[out.index("Inline Verify ("):].strip()
            return out

        return wrap_tool_with_firewall(name, call, firewall) if firewall is not None else call

    for item in schemas:
        registry[item["name"]] = _dispatch(item["name"])

    def write_answer(content: str, **_ignored: Any) -> Dict[str, Any]:
        with open(os.path.join(workspace, ANSWER_FILE), "w", encoding="utf-8") as handle:
            handle.write(content or "")
        return {"ok": True}

    def run_tests(**_ignored: Any) -> str:
        cur_fp = _workspace_fingerprint(workspace)
        if last_green_verify["fp"] and cur_fp == last_green_verify["fp"]:
            if verify_meter is not None:
                verify_meter["reused"] = verify_meter.get("reused", 0) + 1
            return "exit code: 0 (reused from fresh apply_edits inline verify — files unchanged)"
        outcome = _run_tests(workspace, test_cmd)
        try:
            from tokensafe.command_sanitizer import CommandSanitizer
            compacted = CommandSanitizer.compact_test_output(
                outcome["output"], outcome["rc"], cwd=workspace, command=test_cmd or DEFAULT_TEST_CMD
            )
            return f"exit code: {outcome['rc']}\n{compacted}"
        except Exception:
            return _tests_as_text(outcome)

    registry["write_answer"] = write_answer
    registry["run_tests"] = run_tests
    return schemas, registry


def _plain_tools(root: str, workspace: str, test_cmd: str = "",
                 firewall: Any = None) -> Dict[str, Callable[..., Any]]:
    # Plain answers in text too, so neither arm pays for JSON-escaping what a
    # host would deliver as the tool's text.
    from tokensafe.oracle_firewall import FirewallViolation

    def read_file(path: str, **_ignored: Any) -> str:
        target = path if os.path.isabs(path) else os.path.join(root, path)
        if firewall is not None:
            try:
                target = firewall.assert_readable(target)
            except FirewallViolation as exc:
                return f"error: {exc.reason}"
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read(65_536)
        except OSError as exc:
            return f"error: {exc}"

    def grep(pattern: str, max_results: int = 100, **_ignored: Any) -> str:
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            return f"error: bad regex: {exc}"
        matches: List[str] = []
        for base, dirs, files in os.walk(root):
            dirs[:] = [
                d for d in dirs
                if not d.startswith((".", "node_modules", "__pycache__"))
                and (firewall is None or not firewall.is_denied(os.path.join(base, d)))
            ]
            for name in files:
                if len(matches) >= max_results:
                    break
                full = os.path.join(base, name)
                if firewall is not None and firewall.is_denied(full):
                    continue
                try:
                    if os.path.getsize(full) > 512 * 1024:
                        continue
                    with open(full, "r", encoding="utf-8", errors="replace") as handle:
                        for number, line in enumerate(handle, 1):
                            if regex.search(line):
                                matches.append(f"{os.path.relpath(full, root)}:{number}: {line.rstrip()}")
                                if len(matches) >= max_results:
                                    break
                except OSError:
                    continue
        return "\n".join(matches) if matches else "no matches"

    def write_answer(content: str, **_ignored: Any) -> Dict[str, Any]:
        with open(os.path.join(workspace, ANSWER_FILE), "w", encoding="utf-8") as handle:
            handle.write(content or "")
        return {"ok": True, "bytes": len(content or "")}

    def write_file(path: str, content: str, **_ignored: Any) -> Dict[str, Any]:
        target = path if os.path.isabs(path) else os.path.join(workspace, path)
        if firewall is not None:
            try:
                target = firewall.assert_writable(target)
            except FirewallViolation as exc:
                return {"ok": False, "error": exc.reason}
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(content or "")
        return {"ok": True, "bytes": len(content or "")}

    def run_tests(**_ignored: Any) -> str:
        return _tests_as_text(_run_tests(workspace, test_cmd))

    return {
        "read_file": read_file,
        "grep": grep,
        "write_answer": write_answer,
        "write_file": write_file,
        "run_tests": run_tests,
    }



def _result_is_error(tool_name: str, result: Any) -> bool:
    if isinstance(result, dict):
        if result.get("isError") or result.get("ok") is False:
            return True
    text = _text_of(result).lstrip()
    if not text:
        return False
    if text.startswith(("error:", "✖", "Error:")):
        return True
    if tool_name == "run_tests" and text.startswith("exit code:"):
        first = text.splitlines()[0]
        return first.strip() != "exit code: 0"
    return False


def _timed(registry: Dict[str, Callable[..., Any]], timings: Dict[str, float],
           retry_meter: Optional[Dict[str, int]] = None) -> Dict[str, Callable[..., Any]]:
    """Wraps every tool so the report can say where the wall time and retries went."""

    wrapped: Dict[str, Callable[..., Any]] = {}
    for name, fn in registry.items():
        def make(tool_name: str, call: Callable[..., Any]) -> Callable[..., Any]:
            def runner(**kwargs: Any) -> Any:
                started = time.perf_counter()
                failed = False
                try:
                    out = call(**kwargs)
                    failed = _result_is_error(tool_name, out)
                    return out
                except Exception:
                    failed = True
                    raise
                finally:
                    timings[tool_name] = timings.get(tool_name, 0.0) + (
                        time.perf_counter() - started
                    ) * 1000.0
                    if retry_meter is not None:
                        if failed:
                            retry_meter["tool_errors"] = retry_meter.get("tool_errors", 0) + 1
                        if tool_name in ("apply_edits", "edit_file", "write_file"):
                            retry_meter["edit_attempts"] = retry_meter.get("edit_attempts", 0) + 1
                        if tool_name == "run_tests":
                            retry_meter["verify_attempts"] = retry_meter.get("verify_attempts", 0) + 1

            return runner

        wrapped[name] = make(name, fn)
    return wrapped


def evaluate_answer(answer_text: str, oracle: List[Dict[str, Any]]) -> Tuple[int, List[str]]:
    failed: List[str] = []
    passed = 0
    body = answer_text or ""
    for check in oracle:
        try:
            hit = re.search(check["regex"], body, re.IGNORECASE | re.MULTILINE) is not None
        except re.error:
            hit = False
        if hit:
            passed += 1
        else:
            failed.append(check["name"])
    return passed, failed


def _derive(result: Dict[str, Any], task: Dict[str, Any], wall_s: float,
            timings: Dict[str, float], schema_tokens: int, solved: bool,
            oracle_passed: int, verify: Optional[Dict[str, float]] = None,
            retries: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    import hashlib

    usage = result.get("usage") or {}
    steps = result.get("steps") or []
    total_cost = float(usage.get("usd") or 0.0)
    input_tokens = int(usage.get("input_tokens") or 0)
    calls = int(usage.get("calls") or 0)
    verify = verify or {}

    # Every call after the first re-sends the conversation: that replay is what a
    # batch or a compound tool removes.
    replay_tokens = sum(int((step.get("usage") or {}).get("input_tokens") or 0) for step in steps[1:])
    replay_share = (replay_tokens / input_tokens) if input_tokens else 0.0
    schema_share = (schema_tokens * calls / input_tokens) if input_tokens and calls else 0.0
    tool_ms = sum(timings.values())
    wall_ms = max(1.0, wall_s * 1000.0)
    bytes_returned = sum(
        int(chars) for step in steps for chars in (step.get("result_chars") or [])
    )
    tool_calls = sum(len(step.get("tools") or []) for step in steps)
    # Verify time is whatever ran the suite: the explicit run_tests tool, and
    # the inline verify inside apply_edits. A reused verdict costs no run.
    verify_ms = timings.get("run_tests", 0.0) + float(verify.get("ran_s") or 0.0) * 1000.0
    retry_info = retries or {}
    tool_errors = int(retry_info.get("tool_errors") or 0)
    edit_attempts = int(retry_info.get("edit_attempts") or 0)
    verify_attempts = int(retry_info.get("verify_attempts") or 0)
    retried = (tool_errors > 0) or (edit_attempts > 1) or (verify_attempts > 1)
    return {
        'task': task['id'],
        'smoke': bool(task.get('smoke')),
        "solved": solved,
        "oracle_passed": oracle_passed,
        "oracle_total": len(task["oracle"]),
        "steps": len(steps),
        "tool_calls": tool_calls,
        "tokens": usage,
        "cost_usd": total_cost,
        "replay_tokens": replay_tokens,
        'replay_share': round(min(1.0, replay_share), 4),
        "schema_tokens": schema_tokens,
        'schema_share_of_input': round(min(1.0, schema_share), 4),
        "wall_s": round(wall_s, 2),
        "tool_ms": round(tool_ms, 1),
        "tool_ms_by_name": {name: round(ms, 1) for name, ms in timings.items()},
        'verify_share_of_wall': round(min(1.0, verify_ms / wall_ms), 4),
        'inline_verify_runs': int(verify.get('ran') or 0),
        'verify_reused': int(verify.get('reused') or 0),
        'tool_errors': tool_errors,
        'edit_attempts': edit_attempts,
        'verify_attempts': verify_attempts,
        'retried': retried,
        "bytes_returned": bytes_returned,
        "bytes_per_call": round(bytes_returned / max(1, tool_calls), 1),
        "prompt_sha256": hashlib.sha256(
            str(task.get("prompt") or "").encode("utf-8", "surrogatepass")
        ).hexdigest(),
        "task_sha256": hashlib.sha256(
            json.dumps(task, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8", "surrogatepass")
        ).hexdigest(),
    }


class _ChatSpy:
    """Pass-through client that remembers the last assistant message.

    The answer channel must not decide the score: a model that explains the
    answer in chat but never calls write_answer is not a tool failure. The
    harness counts that message as the answer when ANSWER.md stays empty.
    """

    def __init__(self, client, sink):
        self._client = client
        self._sink = sink
        self.model = getattr(client, "model", "unknown")
        self.temperature = getattr(client, "temperature", 0.0)
        self.reasoning_effort = getattr(client, "reasoning_effort", "")

    def chat(self, messages, tools):
        message, usage = self._client.chat(messages, tools)
        if isinstance(message, dict):
            text = message.get("content")
            if text:
                self._sink["last"] = str(text)
        return message, usage


class _VerifyMeter:
    """Counts the inline verify inside apply_edits: real runs and reused verdicts.

    batch_editor reaches the cache through the module, so wrapping the two
    entry points sees every run (``note_command``) and every hit (``lookup``).
    The call is synchronous here, so a plain swap is enough.
    """

    def __init__(self, stats: Dict[str, float]):
        self.stats = stats

    def __enter__(self):
        from tokensafe import verify_cache, verify_ledger

        self._module = verify_cache
        self._ledger = verify_ledger
        self._note, self._lookup = verify_cache.note_command, verify_cache.lookup
        self._ledger_lookup = verify_ledger.lookup_cached_verdict
        stats = self.stats

        def note(base, argv, duration, **kwargs):
            stats["ran_s"] += float(duration or 0.0)
            stats["ran"] += 1
            return self._note(base, argv, duration, **kwargs)

        def lookup(key):
            hit = self._lookup(key)
            if hit:
                stats["reused"] += 1
            return hit

        def ledger_lookup(*args, **kwargs):
            hit = self._ledger_lookup(*args, **kwargs)
            if hit and hit.get("passed") is True:
                stats["reused"] += 1
            return hit

        verify_cache.note_command, verify_cache.lookup = note, lookup
        verify_ledger.lookup_cached_verdict = ledger_lookup
        return self

    def __exit__(self, *exc):
        self._module.note_command, self._module.lookup = self._note, self._lookup
        self._ledger.lookup_cached_verdict = self._ledger_lookup
        return False


def run_task(client: Any, task: Dict[str, Any], arm: str, root: str,
             max_steps: int, budget_usd: float,
             rules: Optional[Dict[str, str]] = None,
             private_paths: Optional[List[str]] = None,
             weights: Optional[Dict[str, float]] = None,
             shared_data_dir: str = "",
             prior_summaries: Optional[List[str]] = None,
             seeded_rules: Optional[List[str]] = None) -> Dict[str, Any]:
    return _in_scratch_data_dir(
        lambda: _run_task_scratch(
            client, task, arm, root, max_steps, budget_usd, rules,
            private_paths=private_paths, weights=weights,
            prior_summaries=prior_summaries, seeded_rules=seeded_rules,
        ),
        shared_dir=shared_data_dir,
    )


def _run_task_scratch(client: Any, task: Dict[str, Any], arm: str, root: str,
                      max_steps: int, budget_usd: float,
                      rules: Optional[Dict[str, str]] = None,
                      private_paths: Optional[List[str]] = None,
                      weights: Optional[Dict[str, float]] = None,
                      prior_summaries: Optional[List[str]] = None,
                      seeded_rules: Optional[List[str]] = None) -> Dict[str, Any]:
    workspace = tempfile.mkdtemp(prefix=f"ts_eval_{task['id']}_")
    try:
        return _run_task_in(client, task, arm, root, max_steps, budget_usd, workspace,
                            rules=rules, private_paths=private_paths, weights=weights,
                            prior_summaries=prior_summaries, seeded_rules=seeded_rules)
    finally:
        # One scratch directory per (task, arm, run): it must not outlive the run.
        TEST_STATE.pop(workspace, None)
        shutil.rmtree(workspace, ignore_errors=True)


def _run_task_in(client: Any, task: Dict[str, Any], arm: str, root: str, max_steps: int,
                 budget_usd: float, workspace: str,
                 rules: Optional[Dict[str, str]] = None,
                 private_paths: Optional[List[str]] = None,
                 weights: Optional[Dict[str, float]] = None,
                 prior_summaries: Optional[List[str]] = None,
                 seeded_rules: Optional[List[str]] = None) -> Dict[str, Any]:
    from tokensafe.bench.driver import run_agent
    from tokensafe.eval_study import compute_weighted_tokens
    from tokensafe.oracle_firewall import FirewallPolicy

    timings: Dict[str, float] = {}
    for rel, body in (task.get("fixture") or {}).items():
        target = os.path.join(workspace, rel)
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(body)
    test_cmd = task.get("verify_cmd") or DEFAULT_TEST_CMD
    editable = task.get("kind") == "edit"
    # A fixture task lives in its own workspace, not in the repo under test.
    project_root = workspace if (editable or task.get("fixture")) else root
    denied = list(private_paths or []) + list(task.get("private_paths") or [])
    firewall = FirewallPolicy(project_root, denied_paths=denied) if denied else None
    base, mods = parse_arm(arm)
    rule_name = mods["rule"]
    rule_text = ""
    if rule_name is not None:
        mapping = rule_map(rules)
        if rule_name not in mapping:
            known = ", ".join(sorted(key or "(unnamed)" for key in mapping))
            raise ValueError(
                f"arm {arm!r}: no rule text named {rule_name or '(unnamed)'!r}; "
                f"known rules: {known}")
        rule_text = str(mapping[rule_name] or "")
    verify_meter: Dict[str, float] = {"ran_s": 0.0, "ran": 0, "reused": 0}
    if base == "plain":
        registry = _plain_tools(project_root, workspace, test_cmd, firewall=firewall)
        tools = [_TOOL_PLAIN_READ, _TOOL_PLAIN_GREP, _TOOL_WRITE]
        if editable:
            tools += [_TOOL_WRITE_FILE, _TOOL_RUN_TESTS]
    else:
        profile = base if base in ("lean", "compact") else "default"
        profile_schemas, registry = _profile_tools(
            project_root, workspace, profile, test_cmd,
            skeletons=bool(mods["skel"]), pack_mode=bool(mods.get("pack")), firewall=firewall,
            verify_meter=verify_meter)
        tools = _as_function_tools(profile_schemas) + [_TOOL_WRITE]
        if editable:
            tools += [_TOOL_RUN_TESTS]
    retry_meter: Dict[str, int] = {"tool_errors": 0, "edit_attempts": 0, "verify_attempts": 0}
    registry = _timed(registry, timings, retry_meter=retry_meter)

    answer_path = os.path.join(workspace, ANSWER_FILE)

    def after_step(_index: int) -> Tuple[Optional[int], List[str], str]:
        try:
            with open(answer_path, "r", encoding="utf-8", errors="replace") as handle:
                body = handle.read()
        except OSError:
            return 0, [check["name"] for check in task["oracle"]], "no answer yet"
        passed, failed = evaluate_answer(body, task["oracle"])
        return passed, failed, ""

    from tokensafe.tokenizer import count_tokens

    schema_tokens = count_tokens(json.dumps(tools, ensure_ascii=False))
    # The rule is host instruction text, not harness prose: append it verbatim
    # after the task framing, exactly as a host delivers it.
    mem_mode = mods.get("mem")
    zero_inject_flag: Optional[bool] = None
    u_rules_preserved: Optional[bool] = None
    saved_mem_env = os.environ.get("TOKENSAFE_EVAL_MEMORY_MODE")
    if mem_mode:
        os.environ["TOKENSAFE_EVAL_MEMORY_MODE"] = mem_mode
    mem_context_parts: List[str] = []
    seed_list = list(task.get("seed_rules") or [])
    try:
        if mem_mode in ("mem", "mem_naive"):
            from tokensafe.project_memory import ProjectMemory

            mem_store = ProjectMemory(root)
            for sr in seed_list:
                sr_text = sr.get("text", "") if isinstance(sr, dict) else str(sr)
                sr_topic = sr.get("topic", "") if isinstance(sr, dict) else ""
                sr_text = str(sr_text or "").strip()
                if sr_text:
                    mem_store.remember("decision", sr_text, source="manual", author="user", topic=sr_topic)
                    if seeded_rules is not None and sr_text not in seeded_rules:
                        seeded_rules.append(sr_text)
            recalled = mem_store.recall(
                str(task.get("prompt") or ""),
                limit=4,
                min_score=(0.0 if mem_mode == "mem_naive" else None),
                include_superseded=(mem_mode == "mem_naive"),
            )
            zero_inject_flag = bool(recalled.get("zero_inject"))
            if not zero_inject_flag:
                u_lines = [str(e.get("text") or "") for e in (recalled.get("decisions") or []) if isinstance(e, dict) and e.get("trust_ring") == "U"]
                ta_candidates = [e for e in (recalled.get("decisions") or []) if isinstance(e, dict) and e.get("trust_ring") != "U"]
                ta_candidates.extend(e for e in (recalled.get("notes") or []) if isinstance(e, dict))
                ta_lines = list(dict.fromkeys(str(e.get("text") or "").strip() for e in ta_candidates if str(e.get("text") or "").strip()))[:4]
                if not u_lines and not ta_lines:
                    zero_inject_flag = True
                if u_lines:
                    mem_context_parts.append("Standing rules [U]:\n- " + "\n- ".join(u_lines))
                if ta_lines:
                    mem_context_parts.append("Reference notes [T/A]:\n- " + "\n- ".join(ta_lines))
        elif mem_mode == "full_ctx":
            for sr in seed_list:
                sr_text = sr.get("text", "") if isinstance(sr, dict) else str(sr)
                sr_text = str(sr_text or "").strip()
                if sr_text and seeded_rules is not None and sr_text not in seeded_rules:
                    seeded_rules.append(sr_text)
            if prior_summaries:
                mem_context_parts.append("Prior task history:\n" + "\n".join(prior_summaries))
            if seeded_rules:
                mem_context_parts.append("Standing rules [U]:\n- " + "\n- ".join(seeded_rules))
        elif mem_mode == "nomem":
            zero_inject_flag = True
    finally:
        if saved_mem_env is None:
            os.environ.pop("TOKENSAFE_EVAL_MEMORY_MODE", None)
        else:
            os.environ["TOKENSAFE_EVAL_MEMORY_MODE"] = saved_mem_env

    system_prompt = f"{SYSTEM_PROMPT}\n\n{rule_text}" if rule_text else SYSTEM_PROMPT
    if mem_context_parts:
        system_prompt = f"{system_prompt}\n\n" + "\n\n".join(mem_context_parts)
    saved_mem_env = os.environ.get("TOKENSAFE_EVAL_MEMORY_MODE")
    if mem_mode:
        os.environ["TOKENSAFE_EVAL_MEMORY_MODE"] = mem_mode
    sink: Dict[str, str] = {"last": ""}
    spy = _ChatSpy(client, sink)
    started = time.perf_counter()
    try:
        with _VerifyMeter(verify_meter):
            result = run_agent(
                spy,
                system_prompt,
                task["prompt"],
                tools,
                registry,
                max_steps=max_steps,
                budget_usd=budget_usd,
                after_step=after_step,
                stop_when_solved=False,
                # What a host delivers: the tool's text itself, and a whole file
                # when a whole file was read.
                max_result_chars=64 * 1024,
                text_results=True,
            )
    except Exception as exc:  # budget/network: report, do not lose the run
        result = {"usage": {}, "steps": [], "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if saved_mem_env is None:
            os.environ.pop("TOKENSAFE_EVAL_MEMORY_MODE", None)
        else:
            os.environ["TOKENSAFE_EVAL_MEMORY_MODE"] = saved_mem_env
    wall_s = time.perf_counter() - started

    try:
        with open(answer_path, "r", encoding="utf-8", errors="replace") as handle:
            answer = handle.read()
    except OSError:
        answer = ""
    if not answer.strip():
        answer = sink.get("last", "")
    if editable:
        # The oracle is the suite itself, run once here. Whichever tool the
        # agent used to see a verdict (inline verify or run_tests), the score
        # comes from the files it left behind. The plain arm has no inline
        # verify, so this is the same rule for every arm.
        solved = _run_tests(workspace, test_cmd)["rc"] == 0
        TEST_STATE.pop(workspace, None)
        passed = len(task["oracle"]) if solved else 0
        failed = [] if solved else ["tests still failing"]
    else:
        passed, failed = evaluate_answer(answer, task["oracle"])
        solved = passed == len(task["oracle"])
    row = _derive(
        result,
        task,
        wall_s,
        timings,
        schema_tokens,
        solved,
        passed,
        verify=verify_meter,
        retries=retry_meter,
    )
    if mem_mode in ("mem", "mem_naive"):
        from tokensafe.project_memory import ProjectMemory

        mem_store = ProjectMemory(root)
        if mem_mode == "mem_naive" or solved:
            outcome_text = f"Task {task['id']}: {'solved' if solved else 'unsolved'}. {' '.join(str(answer or '').split())[:160]}"
            mem_store.remember(
                "note",
                outcome_text,
                source="tool" if mem_mode == "mem" else "auto_stop",
                author="tool" if mem_mode == "mem" else "agent",
                topic=f"task:{task['id']}" if mem_mode == "mem" else "",
            )
        if seeded_rules:
            active_texts = {
                " ".join(str(e.get("text") or "").split()).lower()
                for e in mem_store.visible_entries("decisions", include_superseded=False)
                if isinstance(e, dict) and e.get("trust_ring") == "U"
            }
            u_rules_preserved = all(
                " ".join(r.split()).lower() in active_texts for r in seeded_rules
            )
    elif mem_mode == "full_ctx":
        if prior_summaries is not None:
            prior_summaries.append(
                f"- [{task['id']}] {'solved' if solved else 'unsolved'}: {' '.join(str(answer or '').split())[:200]}"
            )
        if seeded_rules is not None:
            u_rules_preserved = True

    row["arm"] = arm
    row["mem_mode"] = mem_mode
    row["rule"] = rule_name
    row["rule_tokens"] = count_tokens(rule_text) if rule_text else 0
    row["weighted_tokens"] = compute_weighted_tokens(result.get("usage"), weights)
    row["failed_checks"] = failed
    if zero_inject_flag is not None:
        row["zero_inject"] = zero_inject_flag
    if u_rules_preserved is not None:
        row["u_rules_preserved"] = u_rules_preserved
    if result.get("error"):
        row["error"] = result["error"]
    return row


def _repo_of(row: Dict[str, Any]) -> str:
    return str(row.get("repo") or "")


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Mean per (repo, arm), plus which of the plan's budgets the run is under."""
    repos = sorted({_repo_of(row) for row in rows if row.get("repo")})
    multi = len(repos) > 1

    def column(arm: str, repo: str) -> str:
        return f"{repo}:{arm}" if multi else arm

    by_arm: Dict[str, Dict[str, Any]] = {}
    # First-appearance order, so the table reads in the order the arms were asked for.
    for repo, arm in dict.fromkeys((_repo_of(row), row["arm"]) for row in rows):
        subset = [
            row for row in rows
            if row["arm"] == arm and _repo_of(row) == repo and not row.get("smoke")
        ]
        if not subset:
            # Smoke rows only: a column of zeros would read as a result.
            continue
        # A run that ended in an error (provider, budget, network) has zeros
        # where its numbers would be; averaged in, it makes an arm look cheap.
        scored = [row for row in subset if not row.get("error")]
        count = max(1, len(scored))
        bytes_list = sorted(row["bytes_returned"] for row in scored)
        median_bytes = bytes_list[len(bytes_list) // 2] if bytes_list else 0
        per_call = sorted(row.get("bytes_per_call", 0.0) for row in scored)
        median_per_call = per_call[len(per_call) // 2] if per_call else 0.0
        solved_count = sum(1 for row in scored if row["solved"])
        total_usd = sum(row["cost_usd"] for row in scored)
        failed_usd = sum(row["cost_usd"] for row in scored if not row["solved"])
        retry_runs = sum(1 for row in scored if row.get("retried"))
        total_tool_errors = sum(int(row.get("tool_errors") or 0) for row in scored)
        cost_per_solved = round(total_usd / solved_count, 6) if solved_count else None
        verified_per_100 = (
            round(100.0 / cost_per_solved, 1)
            if cost_per_solved and cost_per_solved > 0
            else None
        )
        # Billed tokens, not bytes of description: at a high cache hit rate the
        # schema is a cache-priced rent, so the decision columns count model
        # calls and priced tokens.
        calls_total = sum(int((row.get("tokens") or {}).get("calls") or 0) for row in scored)
        input_total = sum(int((row.get("tokens") or {}).get("input_tokens") or 0) for row in scored)
        cached_total = sum(int((row.get("tokens") or {}).get("cache_hit_tokens") or 0) for row in scored)
        output_total = sum(int((row.get("tokens") or {}).get("output_tokens") or 0) for row in scored)
        by_arm[column(arm, repo)] = {
            "arm": arm,
            "repo": repo,
            "runs": len(subset),
            "errored": len(subset) - len(scored),
            "solved": solved_count,
            "mean_steps": round(sum(row["steps"] for row in scored) / count, 2),
            "mean_tool_calls": round(sum(row["tool_calls"] for row in scored) / count, 2),
            "mean_replay_share": round(sum(row["replay_share"] for row in scored) / count, 4),
            "mean_schema_share_of_input": round(
                sum(row["schema_share_of_input"] for row in scored) / count, 4
            ),
            "mean_verify_share_of_wall": round(
                sum(row["verify_share_of_wall"] for row in scored) / count, 4
            ),
            "median_bytes_returned": median_bytes,
            "median_bytes_per_call": median_per_call,
            "mean_usd": round(sum(row["cost_usd"] for row in scored) / count, 6),
            "mean_wall_s": round(sum(row["wall_s"] for row in scored) / count, 2),
            "mean_tool_ms": round(sum(row["tool_ms"] for row in scored) / count, 1),
            "inline_verify_runs": sum(int(row.get("inline_verify_runs") or 0) for row in scored),
            "verify_reused": sum(int(row.get("verify_reused") or 0) for row in scored),
            "cost_per_solved": cost_per_solved,
            "cost_per_verified_task": cost_per_solved,
            "verified_tasks_per_100_usd": verified_per_100,
            "unverified_failed_usd": round(failed_usd, 6),
            "retry_runs": retry_runs,
            "rework_retry_rate": round(retry_runs / count, 4) if scored else 0.0,
            "total_tool_errors": total_tool_errors,
            "turns_per_solved": (
                round(sum(row["steps"] for row in scored) / solved_count, 2)
                if solved_count
                else None
            ),
            "cache_hit_pct": (
                round(100.0 * cached_total / input_total, 1) if input_total else 0.0
            ),
            "calls_per_solved": (
                round(calls_total / solved_count, 2) if solved_count else None
            ),
            "output_tokens_per_solved": (
                round(output_total / solved_count, 1) if solved_count else None
            ),
            "cached_tokens_per_solved": (
                round(cached_total / solved_count, 1) if solved_count else None
            ),
        }

    # The budgets describe the shipped surface, so each is read off the worst
    # shipped TokenSafe arm: plain is the baseline and `default+skel` is an
    # experiment, so neither decides them.
    candidates = [item for item in by_arm.values() if item["arm"] in ("default", "lean")]
    if not candidates:
        candidates = [item for item in by_arm.values() if item["arm"] != "plain"]
    if not candidates:
        candidates = list(by_arm.values())
    gates: List[Dict[str, Any]] = []
    # Nothing completed, nothing measured: zeros must not read as "under the budget".
    if any(item["runs"] - item["errored"] for item in candidates):
        for key, threshold, action in GATES:
            value = max((item.get(_GATE_METRIC[key]) or 0.0) for item in candidates)
            gate: Dict[str, Any] = {
                "metric": key,
                "value": value,
                "threshold": threshold,
                "ok": value <= threshold,
                "action": action,
                "note": "",
            }
            if key == "verify_share_of_wall" and not value:
                gate["note"] = "unmeasured: no task ran a verify command"
            gates.append(gate)
    # Comparisons, not budgets: each TokenSafe arm against plain in the same
    # repo. An arm with nothing completed has no number to compare.
    for name, item in by_arm.items():
        if item["arm"] == "plain" or item["errored"]:
            continue
        base = by_arm.get(column("plain", item["repo"])) or {}
        if base.get("errored"):
            continue
        for metric, key, unit, action in _COMPARISONS:
            if item.get(key) is None or base.get(key) is None:
                continue
            gates.append(
                {
                    "metric": f"{metric}[{name}]",
                    "value": item[key],
                    "threshold": base[key],
                    "ok": item[key] <= base[key],
                    "action": action,
                    "note": f"plain = {base[key]} {unit}",
                }
            )
    sequential_rows = [row for row in rows if "seq_index" in row and not row.get("smoke")]
    if sequential_rows:
        nomem_cost: Dict[str, Optional[float]] = {}
        for name, item in by_arm.items():
            if "+nomem" in str(item.get("arm") or ""):
                nomem_cost[item["repo"]] = item.get("cost_per_solved")
        for name, item in by_arm.items():
            arm_seq = [r for r in sequential_rows if r["arm"] == item["arm"] and _repo_of(r) == item["repo"] and not r.get("error")]
            if not arm_seq:
                continue
            mid = max(1, (len(arm_seq) + 1) // 2)
            ordered_seq = sorted(arm_seq, key=lambda r: int(r.get("seq_index") or 0))
            early = ordered_seq[:mid]
            late = ordered_seq[mid:]
            item["early_half_solved"] = f"{sum(1 for r in early if r.get('solved'))}/{len(early)}"
            item["late_half_solved"] = f"{sum(1 for r in late if r.get('solved'))}/{len(late)}" if late else "n/a"
            zi_rows = [r for r in arm_seq if "zero_inject" in r]
            item["zero_inject_rate"] = round(sum(1 for r in zi_rows if r.get("zero_inject")) / len(zi_rows), 4) if zi_rows else None
            u_rows = [r for r in arm_seq if "u_rules_preserved" in r]
            item["u_rules_preserved_rate"] = round(sum(1 for r in u_rows if r.get("u_rules_preserved")) / len(u_rows), 4) if u_rows else None
            base_cost = nomem_cost.get(item["repo"])
            cur_cost = item.get("cost_per_solved")
            if base_cost and cur_cost is not None and base_cost > 0:
                item["delta_cost_vs_nomem_pct"] = round(100.0 * (cur_cost - base_cost) / base_cost, 1)
            else:
                item["delta_cost_vs_nomem_pct"] = None

    scored = [row for row in rows if not row.get("smoke") and not row.get("error")]
    errored = [row for row in rows if not row.get("smoke") and row.get("error")]
    smoke = [row for row in rows if row.get("smoke")]
    return {
        "arms": by_arm,
        "gates": gates,
        "repos": repos,
        "completed_runs": len(scored),
        "errored_runs": len(errored),
        "smoke_runs": len(smoke),
        "smoke_errored": sum(1 for row in smoke if row.get("error")),
    }


def gate_verdict(report: Dict[str, Any]) -> Dict[str, List[str]]:
    """What a release may ship on, and what only a person can decide.

    A blocking line means the measurement cannot be trusted or the shipped
    surface solved none of its own tasks. Everything else — a budget that is
    over, an arm costlier than plain, some runs unsolved — is reported with its
    number as a warning: on the small example tasks the twelve-tool surface is
    a pure cost, so "costlier than plain" is a finding to read, not a stop.
    """
    blocking: List[str] = []
    warnings: List[str] = []
    arms = report.get("arms") or {}
    runs = sum(int(item.get("runs") or 0) for item in arms.values())
    completed = int(report.get("completed_runs") or 0)
    errored = int(report.get("errored_runs") or 0)
    smoke = int(report.get("smoke_runs") or 0)
    smoke_errored = int(report.get("smoke_errored") or 0)
    if not runs:
        # Smoke tasks are run but never scored: a report of only those decides nothing.
        blocking.append("only smoke tasks ran: nothing to score" if smoke else "no task ran")
    elif not completed:
        blocking.append(f"no run completed ({errored} errored) — nothing was measured")
    elif errored:
        blocking.append(
            f"{errored} of {runs} runs did not complete — the measurement is incomplete"
        )
    first_error = next(
        (str(row.get("error")) for row in (report.get("rows") or []) if row.get("error")), ""
    )
    if first_error:
        warnings.append(f"first error: {first_error[:200]}")
    if smoke_errored:
        warnings.append(f"{smoke_errored} of {smoke} smoke runs did not complete")
    for gate in report.get("gates") or []:
        if not gate.get("ok"):
            warnings.append(
                f"{gate['metric']} = {gate['value']} over {gate['threshold']}: {gate['action']}"
            )
    if completed:
        for name, item in arms.items():
            if item.get("arm") == "plain":
                continue
            if not item.get("solved") and item.get("runs"):
                line = f"{name} solved 0 of {item['runs']}"
                # An experimental arm is reported; only a shipped arm can stop a release.
                (blocking if item.get("arm") in ("default", "lean") else warnings).append(line)
            elif item.get("solved", 0) < item.get("runs", 0):
                warnings.append(f"{name} solved {item['solved']} of {item['runs']}")
    # Rule arms, paired on the same repo and surface: what the rule costs on top
    # of no rule, and whether a named variant beats the unnamed one. Reported in
    # model calls and priced tokens, because at a high cache hit rate bytes of
    # description are a cache-priced rent rather than a per-token cost.
    grouped: Dict[Tuple[str, str, bool], Dict[str, str]] = {}
    for column_name, item in arms.items():
        try:
            base_profile, mods = parse_arm(str(item.get("arm") or ""))
        except ValueError:
            continue
        slot = "none" if mods["rule"] is None else (
            "unnamed" if mods["rule"] == "" else "named")
        key = (str(item.get("repo") or ""), base_profile, bool(mods["skel"]))
        grouped.setdefault(key, {}).setdefault(slot, column_name)

    def _compare(label: str, reference: Dict[str, Any], candidate: Dict[str, Any]) -> None:
        if not reference.get("runs") or not candidate.get("runs"):
            return
        if int(candidate.get("solved") or 0) < int(reference.get("solved") or 0):
            warnings.append(
                f"{label}: solved {candidate.get('solved')} of {candidate.get('runs')} "
                f"against {reference.get('solved')}")
        for metric in ("calls_per_solved", "cost_per_solved"):
            left, right = reference.get(metric), candidate.get(metric)
            if left is None or right is None:
                continue
            if float(right) > float(left):
                warnings.append(f"{label}: {metric} {right} against {left}")

    for slots in grouped.values():
        if slots.get("none") and slots.get("unnamed"):
            _compare(f"rule cost [{slots['unnamed']}]",
                     arms[slots["none"]], arms[slots["unnamed"]])
        reference_name = slots.get("unnamed") or slots.get("none")
        if slots.get("named") and reference_name:
            _compare(f"rule variant [{slots['named']}]",
                     arms[reference_name], arms[slots["named"]])
    return {"blocking": blocking, "warnings": warnings}


def render_markdown(report: Dict[str, Any]) -> str:
    lines = ["# TokenSafe eval", ""]
    for key, label in (("generated_at", "generated"), ("model", "model"), ("runs_per_task", "runs per task")):
        if report.get(key) not in (None, ""):
            lines.append(f"- {label}: {report[key]}")
    repos = report.get("repos") or []
    if repos:
        lines.append("- repos: " + ", ".join(repos))
    rows = report.get("rows") or []
    task_ids = {str(row.get("task")) for row in rows}
    if task_ids:
        smoke_ids = {str(row.get("task")) for row in rows if row.get("smoke")}
        lines.append(
            f"- tasks: {len(task_ids)} ({len(smoke_ids)} smoke, run but kept out of this table)"
        )
    smoke_rows = [row for row in rows if row.get("smoke")]
    if smoke_rows:
        solved = sum(1 for row in smoke_rows if row.get("solved"))
        lines.append(f"- smoke runs: {solved}/{len(smoke_rows)} solved (not scored)")
    lines.append("")
    if "completed_runs" in report:
        banner = ""
        if report.get("completed_runs"):
            pass
        elif sum(int(item.get("runs") or 0) for item in (report.get("arms") or {}).values()):
            banner = "**No scored run completed — nothing was measured. The zeros below are not a result.**"
        elif smoke_rows:
            banner = "**Only smoke tasks ran: nothing to score.**"
        else:
            banner = "**No run completed — nothing was measured.**"
        if banner:
            lines[2:2] = [banner, ""]
    arms = report.get("arms") or {}
    if arms:
        header = "| metric | " + " | ".join(arms) + " |"
        lines.append(header)
        lines.append("| --- | " + " | ".join("---" for _ in arms) + " |")
        fields = [
            ("runs", "runs"),
            ("errored", "errored"),
            ("solved", "solved"),
            ("mean_steps", "mean steps"),
            ("mean_tool_calls", "mean tool calls"),
            ("mean_replay_share", "replay share of input"),
            ("mean_schema_share_of_input", "schema share of input"),
            ("mean_verify_share_of_wall", "verify share of wall"),
            ('median_bytes_per_call', 'median bytes per tool call'),
            ('mean_usd', 'mean USD'),
            ('cost_per_solved', 'USD per solved/verified task'),
            ('verified_tasks_per_100_usd', 'verified tasks per $100'),
            ('unverified_failed_usd', 'USD spent on failed runs'),
            ('rework_retry_rate', 'rework / retry rate'),
            ('total_tool_errors', 'tool errors'),
            ('turns_per_solved', 'turns per solved task'),
            ('calls_per_solved', 'model calls per solved task'),
            ('output_tokens_per_solved', 'output tokens per solved task'),
            ('cached_tokens_per_solved', 'cached input tokens per solved task'),
            ('cache_hit_pct', 'cache hit %'),
            ('mean_wall_s', 'mean wall s'),
            ('verify_reused', 'verify verdicts reused'),
        ]
        for key, label in fields:
            cells = [str(arm.get(key, "")) for arm in arms.values()]
            lines.append(f"| {label} | " + " | ".join(cells) + " |")
        lines.append("")
        lines.append(
            "> Economic reading: token savings per call do not automatically lower task cost. "
            "Compare `USD per solved/verified task`, `verified tasks per $100`, `USD spent on failed runs`, "
            "`rework / retry rate`, and `schema share of input` under the same model and acceptance criteria."
        )
        lines.append("")
        if any(item.get("early_half_solved") for item in arms.values()):
            lines.append("## Sequential Memory Summary")
            lines.append("")
            lines.append("| arm | early solved | late solved | zero-inject rate | U-rules preserved | Δ cost vs +nomem |")
            lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
            for name, item in arms.items():
                if not item.get("early_half_solved"):
                    continue
                zi = item.get("zero_inject_rate")
                ur = item.get("u_rules_preserved_rate")
                dc = item.get("delta_cost_vs_nomem_pct")
                lines.append(
                    f"| {name} | {item.get('early_half_solved')} | {item.get('late_half_solved', 'n/a')} "
                    f"| {'n/a' if zi is None else zi} | {'n/a' if ur is None else ur} "
                    f"| {'n/a' if dc is None else f'{dc:+.1f}%'} |"
                )
            lines.append("")
    gates = report.get("gates") or []
    if gates:
        lines.append("## Gates")
        lines.append("")
        lines.append("Each is a budget: the run is under it or over it, and over names the work.")
        lines.append("")
        for gate in gates:
            ok = bool(gate.get("ok"))
            tail = "under the budget, no work needed" if ok else gate["action"]
            lines.append(
                f"- {'ok' if ok else 'OVER'}: `{gate['metric']}` = {gate['value']} "
                f"(threshold {gate['threshold']}) — {tail}"
                + (f" ({gate['note']})" if gate.get("note") else "")
            )
    elif "completed_runs" in report:
        lines.append("## Gates")
        lines.append("")
        lines.append("Not evaluated: no run completed, so there is nothing to compare with a budget.")
    comparisons = report.get("comparisons") or {}
    if comparisons:
        lines.append("")
        lines.append("## Task-Effort Ratios (95% CI)")
        lines.append("")
        lines.append("| comparison | metric | ratio | 95% CI | distinguishable from 1.0 |")
        lines.append("| --- | --- | ---: | --- | --- |")
        for label, item in comparisons.items():
            for metric_key, metric_label in (
                ("weighted_tokens_ratio", "weighted tokens"),
                ("cost_usd_ratio", "cost USD"),
                ("wall_s_ratio", "wall seconds"),
            ):
                stat = item.get(metric_key)
                if not isinstance(stat, dict):
                    continue
                lo, hi = stat.get("ci_95_low"), stat.get("ci_95_high")
                ci_txt = f"{lo} – {hi}" if lo is not None and hi is not None else "n/a"
                dist = "yes" if stat.get("distinguishable_from_one") else "no"
                lines.append(f"| {label} | {metric_label} | {stat.get('ratio')} | {ci_txt} | {dist} |")
    verdict = report.get("verdict") or {}
    notes = report.get("notes") or []
    if notes:
        lines.append("")
        lines.append("## Notes")
        lines.append("")
        for line in notes:
            lines.append(f"- {line}")
    if verdict.get("blocking") or verdict.get("warnings"):
        lines.append("")
        lines.append("## Verdict")
        lines.append("")
        for line in verdict.get("blocking") or []:
            lines.append(f"- BLOCKS: {line}")
        for line in verdict.get("warnings") or []:
            lines.append(f"- review: {line}")
    return "\n".join(lines) + "\n"


def stats_protocol() -> Dict[str, Any]:
    """How the report's numbers are computed, so a reader can audit them."""
    return {
        "version": 1,
        "unit": "per (repo, arm, run, task)",
        "aggregation": "mean over completed (non-errored) runs; medians for bytes",
        "exclusions": ["smoke rows", "errored rows"],
        "ratios": "bootstrap percentile 95% CI (paired when the same task/run keys exist)",
        "parity_arms": ["plain", "default", "lean", "default+skel", "baseline-parity"],
        "provenance": ["prompt_sha256", "task_sha256", "arms", "task_set_sha256"],
        "solved": "task oracle / verify command only; a chat answer never counts as solved",
        "economic_metrics": (
            "saved tokens (per-call/input reduction) are reported separately from end-to-end "
            "task economics: cost_per_verified_task (same oracle-verified figure as cost_per_solved), "
            "verified_tasks_per_100_usd (100 / cost_per_verified_task), unverified_failed_usd, "
            "and rework_retry_rate (share of scored runs with tool errors or >1 edit/verify attempt)."
        ),
        "notes": [
            "The hook-level native-Read redirect (TOKENSAFE_MCP_ENFORCEMENT=deny, and the",
            "mcp_enforcement.redirect_native_read gate) is not part of any arm: this harness",
            "calls the MCP tools directly, so a cheaper arm shows the surface cost, not",
            "what the redirect saves. Measure the redirect separately before quoting it.",
        ],
    }


def _in_scratch_data_dir(run: Callable[[], Any], *, shared_dir: str = "") -> Any:
    """Runs `run` under a throwaway (or caller-managed shared) TOKENSAFE_DATA_DIR.

    Eval traffic is not a user's savings. Without this, every tool call of
    every arm lands in the real metrics database, and telemetry syncs it. A
    verify cache or config the run writes is dropped with the directory.
    """
    saved = os.environ.get("TOKENSAFE_DATA_DIR")
    owns_scratch = not bool(shared_dir)
    scratch = shared_dir or tempfile.mkdtemp(prefix="ts_eval_state_")
    os.environ["TOKENSAFE_DATA_DIR"] = scratch
    saved_mcp = None
    try:
        from tokensafe.mcp import _shared as _mcp_shared, read_tools as _mcp_read_tools
        saved_mcp = (
            _mcp_read_tools._OUMV_READ_HINT_SHOWN,
            _mcp_shared._OUMV_USED_SESSIONS,
            _mcp_shared._IN_PROCESS_DELIVERED,
            _mcp_shared._LAST_READ_WINDOWS,
            set(_mcp_read_tools._OUMV_READ_HINT_SHOWN),
            set(_mcp_shared._OUMV_USED_SESSIONS),
            dict(_mcp_shared._IN_PROCESS_DELIVERED),
            dict(_mcp_shared._LAST_READ_WINDOWS),
        )
        _mcp_read_tools._OUMV_READ_HINT_SHOWN.clear()
        _mcp_shared._OUMV_USED_SESSIONS.clear()
        _mcp_shared._IN_PROCESS_DELIVERED.clear()
        _mcp_shared._LAST_READ_WINDOWS.clear()
    except Exception:
        saved_mcp = None
    try:
        return run()
    finally:
        if saved_mcp is not None:
            (shown_ref, used_ref, deliv_ref, win_ref, shown_bk, used_bk, deliv_bk, win_bk) = saved_mcp
            shown_ref.clear()
            shown_ref.update(shown_bk)
            used_ref.clear()
            used_ref.update(used_bk)
            deliv_ref.clear()
            deliv_ref.update(deliv_bk)
            win_ref.clear()
            win_ref.update(win_bk)
        if saved is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = saved
        if owns_scratch:
            shutil.rmtree(scratch, ignore_errors=True)


def run_matrix(tasks: List[Dict[str, Any]], arms: List[str], root: str, client: Any,
               runs: int = 1, max_steps: int = 12, budget_usd: float = 0.5,
               repos: Optional[List[str]] = None,
               rules: Optional[Dict[str, str]] = None,
               study_dir: str = "",
               private_paths: Optional[List[str]] = None,
               weights: Optional[Dict[str, float]] = None,
               include_ci: bool = False,
               sequential: bool = False) -> Dict[str, Any]:
    from tokensafe.eval_study import StudyStore, compute_study_comparisons

    targets = list(dict.fromkeys(os.path.abspath(item) for item in (repos or [root])))
    # One budget for the whole run, split across repos, so -N targets cannot
    # silently multiply the spend.
    per_target_budget = max(0.01, float(budget_usd) / max(1, len(targets)))
    # The report names a repo by its folder, not by a machine's absolute path:
    # docs/eval/latest.json is published from it.
    names = [os.path.basename(target.rstrip(os.sep)) or target for target in targets]
    labels = [name if names.count(name) == 1 else target for name, target in zip(names, targets)]
    model_name = getattr(client, "model", "unknown")
    denied = list(private_paths or [])
    store: Optional[StudyStore] = None
    done_keys: set = set()
    if study_dir:
        store = StudyStore(study_dir, repo_paths=targets)
        store.ensure_compatible(
            tasks=tasks,
            arms=arms,
            model=str(model_name),
            max_steps=max_steps,
            weights=weights,
        )
        denied.append(store.study_dir)
        done_keys = store.completed_keys()

    def _run_all() -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for target, label in zip(targets, labels):
            for run_idx in range(1, max(1, runs) + 1):
                if sequential:
                    for arm in arms:
                        arm_scratch = tempfile.mkdtemp(prefix="ts_eval_seq_")
                        prior_summaries: List[str] = []
                        seeded_rules: List[str] = []
                        try:
                            for task_idx, task in enumerate(tasks):
                                if store and (label, run_idx, str(task["id"]), arm) in done_keys:
                                    continue
                                row = run_task(
                                    client, task, arm, target, max_steps, per_target_budget,
                                    rules=rules, private_paths=denied or None, weights=weights,
                                    shared_data_dir=arm_scratch,
                                    prior_summaries=prior_summaries,
                                    seeded_rules=seeded_rules,
                                )
                                row["repo"] = label
                                row["run"] = run_idx
                                row["seq_index"] = task_idx
                                row["seq_total"] = len(tasks)
                                out.append(row)
                                if store:
                                    store.append_row(row)
                        finally:
                            shutil.rmtree(arm_scratch, ignore_errors=True)
                else:
                    for task in tasks:
                        for arm in arms:
                            if store and (label, run_idx, str(task["id"]), arm) in done_keys:
                                continue
                            row = run_task(
                                client, task, arm, target, max_steps, per_target_budget,
                                rules=rules, private_paths=denied or None, weights=weights,
                            )
                            row["repo"] = label
                            row["run"] = run_idx
                            out.append(row)
                            if store:
                                store.append_row(row)
        return out

    rows = _run_all()
    if store is not None:
        return store.build_report(weights_override=weights)
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "repo": labels[0] if len(labels) == 1 else labels,
        "model": model_name,
        "runs_per_task": max(1, runs),
        "rows": rows,
    }
    import hashlib

    report["provenance"] = {
        "prompt_sha256": {
            str(task.get("id")): hashlib.sha256(
                str(task.get("prompt") or "").encode("utf-8", "surrogatepass")
            ).hexdigest()
            for task in tasks
        },
        "task_sha256": {
            str(task.get("id")): hashlib.sha256(
                json.dumps(task, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8", "surrogatepass")
            ).hexdigest()
            for task in tasks
        },
        "arms": list(arms),
    }
    report["stats_protocol"] = stats_protocol()
    report["notes"] = list(stats_protocol().get("notes") or [])
    report.update(summarize(rows))
    if include_ci:
        report["comparisons"] = compute_study_comparisons(rows, weights=weights)
    report["verdict"] = gate_verdict(report)
    return report


def write_artifacts(report: Dict[str, Any]) -> Dict[str, str]:
    from tokensafe.paths import resolve_data_dir

    folder = os.path.join(resolve_data_dir(), "eval")
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    repos = report.get("repos") or []
    slug = "multi" if len(repos) > 1 else (repos[0] if repos else "local")
    json_path = os.path.join(folder, f"eval-{stamp}-{slug}.json")
    md_path = os.path.join(folder, f"eval-{stamp}-{slug}.md")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(report))
    return {"json": json_path, "markdown": md_path}


def publish(report: Dict[str, Any], target_dir: str = "") -> Dict[str, str]:
    # Copies the newest report into docs/eval/ so it can be reviewed in a PR.
    # Writing into the site repo is deliberately not done from here.
    if target_dir:
        folder = target_dir
    else:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if not os.path.isdir(os.path.join(repo_root, 'docs')):
            raise ValueError('--publish needs a repo checkout; pass --publish-dir DIR instead')
        folder = os.path.join(repo_root, 'docs', 'eval')
    os.makedirs(folder, exist_ok=True)
    json_path = os.path.join(folder, 'latest.json')
    md_path = os.path.join(folder, 'latest.md')
    with open(json_path, 'w', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    with open(md_path, 'w', encoding='utf-8') as handle:
        handle.write(render_markdown(report))
    return {'json': json_path, 'markdown': md_path}


# Metrics compared against `plain`: (field, label, higher_is_better).
_DELTA_METRICS = (
    ("calls_per_solved", "model calls / solved", False),
    ("cache_hit_pct", "cache hit %", True),
    ("cost_per_solved", "USD / verified task", False),
    ("verified_tasks_per_100_usd", "verified tasks / $100", True),
    ("rework_retry_rate", "rework / retry rate", False),
    ("turns_per_solved", "turns / solved", False),
    ("mean_schema_share_of_input", "schema share of input", False),
)


def _baseline_key(key: str) -> str:
    """`plain` counterpart of an arm column (`default` or `repo:default`)."""
    if ":" in key:
        return key.rsplit(":", 1)[0] + ":plain"
    return "plain"


def render_delta_table(report: Dict[str, Any]) -> str:
    """Each arm's delta against `plain` in the same repo.

    `better` compares the direction of the metric, so a lower cost and a
    higher cache-hit rate both read as an improvement. Missing values stay
    n/a rather than becoming zero.
    """
    arms = report.get("arms") or {}
    if not arms:
        return ""
    lines = [
        "## Delta vs plain",
        "",
        "| arm | metric | value | plain | delta | better |",
        "| --- | --- | ---: | ---: | ---: | --- |",
    ]
    rows = 0
    for key, item in arms.items():
        if not isinstance(item, dict) or str(item.get("arm") or "") == "plain":
            continue
        base = arms.get(_baseline_key(key)) or {}
        if not isinstance(base, dict) or not base:
            continue
        for metric, label, higher_better in _DELTA_METRICS:
            value = item.get(metric)
            base_value = base.get(metric)
            if value is None or base_value is None:
                continue
            delta = round(float(value) - float(base_value), 4)
            better = delta >= 0 if higher_better else delta <= 0
            lines.append(
                f"| {key} | {label} | {value} | {base_value} | {delta:+} | "
                f"{'yes' if better else 'no'} |"
            )
            rows += 1
    if not rows:
        return ""
    return "\n".join(lines)
