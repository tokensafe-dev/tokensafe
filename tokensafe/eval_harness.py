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

Artifacts land in ``resolve_data_dir()/eval`` so a run never dirties the tree.
"""

from __future__ import annotations

import json
import os
import re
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

_TOOL_EDIT_HUNKS = {
    "type": "function",
    "function": {
        "name": "edit_hunks",
        "description": "Replaces exact text inside a file (TokenSafe apply_edits, verify off).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old": {"type": "string"},
                "new": {"type": "string"},
            },
            "required": ["path", "old", "new"],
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

_TOOL_SEARCH = {
    "type": "function",
    "function": {
        "name": "scoped_search",
        "description": "TokenSafe search: query + scope, ranked results with file:line.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "path": {"type": "string"},
                "max_results": {"type": "integer"},
                "include": {"type": "string"},
            },
            "required": ["query"],
        },
    },
}

_TOOL_READ = {
    "type": "function",
    "function": {
        "name": "smart_read_file",
        "description": "TokenSafe read: AST skeleton of a file, or a symbol/line slice.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "symbol": {"type": "string"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
            },
            "required": ["path"],
        },
    },
}

# Thresholds from the implementation plan; a run either clears a gate or not.
GATES = (
    ("verify_share_of_wall", 0.20, "testd (resident tsc/vitest/pytest worker)"),
    ("replay_share", 0.50, "DAG pipeline (one call, several dependent steps)"),
    ("schema_share_of_input", 0.15, "schema consolidation (one explore tool)"),
    ("median_bytes_per_call", 8_800, "compress tool output, not add tools"),
)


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
        output = ((proc.stdout or "") + (proc.stderr or ""))[-4000:]
    except Exception as exc:
        rc, output = 1, f"{type(exc).__name__}: {exc}"
    TEST_STATE[workspace] = {
        "rc": rc,
        "ok": rc == 0,
        "seconds": round(time.perf_counter() - started, 2),
    }
    return {"rc": rc, "output": output[-1500:]}


def _text_of(result: Any) -> str:
    if isinstance(result, dict):
        blocks = result.get("content") or []
        return "".join(str(block.get("text") or "") for block in blocks if isinstance(block, dict))
    return str(result or "")


def _plain_tools(root: str, workspace: str, test_cmd: str = "") -> Dict[str, Callable[..., Any]]:
    def read_file(path: str, **_ignored: Any) -> Dict[str, Any]:
        target = path if os.path.isabs(path) else os.path.join(root, path)
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                return {"path": path, "text": handle.read(65_536)}
        except OSError as exc:
            return {"error": str(exc)}

    def grep(pattern: str, max_results: int = 100, **_ignored: Any) -> Dict[str, Any]:
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            return {"error": f"bad regex: {exc}"}
        matches: List[str] = []
        for base, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith((".", "node_modules", "__pycache__"))]
            for name in files:
                if len(matches) >= max_results:
                    break
                full = os.path.join(base, name)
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
        return {"matches": matches, "count": len(matches)}

    def write_answer(content: str, **_ignored: Any) -> Dict[str, Any]:
        with open(os.path.join(workspace, ANSWER_FILE), "w", encoding="utf-8") as handle:
            handle.write(content or "")
        return {"ok": True, "bytes": len(content or "")}

    def write_file(path: str, content: str, **_ignored: Any) -> Dict[str, Any]:
        target = path if os.path.isabs(path) else os.path.join(workspace, path)
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(content or "")
        return {"ok": True, "bytes": len(content or "")}

    def run_tests(**_ignored: Any) -> Dict[str, Any]:
        return _run_tests(workspace, test_cmd)

    return {
        "read_file": read_file,
        "grep": grep,
        "write_answer": write_answer,
        "write_file": write_file,
        "run_tests": run_tests,
    }


def _tokensafe_tools(root: str, workspace: str, experimental: bool, test_cmd: str = "") -> Dict[str, Callable[..., Any]]:
    from tokensafe.mcp_server import handle_tool_call

    def scoped_search(query: str, path: str = "", max_results: int = 10,
                      include: str = "", **_ignored: Any) -> str:
        args: Dict[str, Any] = {"query": query, "root": root, "max_results": max_results,
                                "scope": "code"}
        if path:
            args["path"] = path
        if experimental:
            args["include"] = include or "skeleton"
            args["skeleton_top"] = 3
        return _text_of(handle_tool_call("scoped_search", args))

    def smart_read_file(path: str, symbol: str = "", start_line: Optional[int] = None,
                        end_line: Optional[int] = None, **_ignored: Any) -> str:
        args: Dict[str, Any] = {"path": path, "root": root}
        if symbol:
            args["symbol"] = symbol
        if start_line is not None:
            args["start_line"] = start_line
        if end_line is not None:
            args["end_line"] = end_line
        return _text_of(handle_tool_call("smart_read_file", args))

    def write_answer(content: str, **_ignored: Any) -> Dict[str, Any]:
        with open(os.path.join(workspace, ANSWER_FILE), "w", encoding="utf-8") as handle:
            handle.write(content or "")
        return {"ok": True, "bytes": len(content or "")}

    def edit_hunks(path: str, old: str, new: str, **_ignored: Any) -> str:
        return _text_of(
            handle_tool_call(
                "apply_edits",
                {
                    "edits": [
                        {"path": path, "hunks": [{"target": old, "replacement": new}]}
                    ],
                    "root": workspace,
                    "verify": "off",
                },
            )
        )

    def run_tests(**_ignored: Any) -> Dict[str, Any]:
        return _run_tests(workspace, test_cmd)

    return {
        "scoped_search": scoped_search,
        "smart_read_file": smart_read_file,
        "write_answer": write_answer,
        "edit_hunks": edit_hunks,
        "run_tests": run_tests,
    }


def _timed(registry: Dict[str, Callable[..., Any]], timings: Dict[str, float]) -> Dict[str, Callable[..., Any]]:
    """Wraps every tool so the report can say where the wall time went."""

    wrapped: Dict[str, Callable[..., Any]] = {}
    for name, fn in registry.items():
        def make(tool_name: str, call: Callable[..., Any]) -> Callable[..., Any]:
            def runner(**kwargs: Any) -> Any:
                started = time.perf_counter()
                try:
                    return call(**kwargs)
                finally:
                    timings[tool_name] = timings.get(tool_name, 0.0) + (
                        time.perf_counter() - started
                    ) * 1000.0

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
            oracle_passed: int) -> Dict[str, Any]:
    usage = result.get("usage") or {}
    steps = result.get("steps") or []
    total_cost = float(usage.get("usd") or 0.0)
    input_tokens = int(usage.get("input_tokens") or 0)
    calls = int(usage.get("calls") or 0)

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
    return {
        "task": task["id"],
        "solved": solved,
        "oracle_passed": oracle_passed,
        "oracle_total": len(task["oracle"]),
        "steps": len(steps),
        "tool_calls": tool_calls,
        "tokens": usage,
        "cost_usd": total_cost,
        "replay_tokens": replay_tokens,
        "replay_share": round(replay_share, 4),
        "schema_tokens": schema_tokens,
        "schema_share_of_input": round(schema_share, 4),
        "wall_s": round(wall_s, 2),
        "tool_ms": round(tool_ms, 1),
        "tool_ms_by_name": {name: round(ms, 1) for name, ms in timings.items()},
        "verify_share_of_wall": round(timings.get("run_tests", 0.0) / wall_ms, 4),
        "bytes_returned": bytes_returned,
        "bytes_per_call": round(bytes_returned / max(1, tool_calls), 1),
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


def run_task(client: Any, task: Dict[str, Any], arm: str, root: str,
             max_steps: int, budget_usd: float) -> Dict[str, Any]:
    from tokensafe.bench.driver import run_agent

    workspace = tempfile.mkdtemp(prefix=f"ts_eval_{task['id']}_")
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
    if arm == "plain":
        registry = _plain_tools(project_root, workspace, test_cmd)
        tools = [_TOOL_PLAIN_READ, _TOOL_PLAIN_GREP, _TOOL_WRITE]
        if editable:
            tools += [_TOOL_WRITE_FILE, _TOOL_RUN_TESTS]
    else:
        registry = _tokensafe_tools(
            project_root, workspace, experimental=(arm == "tokensafe+exp"), test_cmd=test_cmd
        )
        tools = [_TOOL_SEARCH, _TOOL_READ, _TOOL_WRITE]
        if editable:
            tools += [_TOOL_EDIT_HUNKS, _TOOL_RUN_TESTS]
    registry = _timed(registry, timings)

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
    sink: Dict[str, str] = {"last": ""}
    spy = _ChatSpy(client, sink)
    started = time.perf_counter()
    try:
        result = run_agent(
            spy,
            SYSTEM_PROMPT,
            task["prompt"],
            tools,
            registry,
            max_steps=max_steps,
            budget_usd=budget_usd,
            after_step=after_step,
            stop_when_solved=False,
        )
    except Exception as exc:  # budget/network: report, do not lose the run
        result = {"usage": {}, "steps": [], "error": f"{type(exc).__name__}: {exc}"}
    wall_s = time.perf_counter() - started

    try:
        with open(answer_path, "r", encoding="utf-8", errors="replace") as handle:
            answer = handle.read()
    except OSError:
        answer = ""
    if not answer.strip():
        answer = sink.get("last", "")
    if editable:
        verify_state = TEST_STATE.get(workspace) or {}
        solved = bool(verify_state.get("ok"))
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
    )
    row["arm"] = arm
    row["failed_checks"] = failed
    if result.get("error"):
        row["error"] = result["error"]
    return row


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Mean per arm, plus which of the plan's gates the data clears."""
    by_arm: Dict[str, Dict[str, Any]] = {}
    for arm in sorted({row["arm"] for row in rows}):
        subset = [row for row in rows if row["arm"] == arm]
        count = max(1, len(subset))
        bytes_list = sorted(row["bytes_returned"] for row in subset)
        median_bytes = bytes_list[len(bytes_list) // 2] if bytes_list else 0
        per_call = sorted(row.get("bytes_per_call", 0.0) for row in subset)
        median_per_call = per_call[len(per_call) // 2] if per_call else 0.0
        by_arm[arm] = {
            "runs": len(subset),
            "solved": sum(1 for row in subset if row["solved"]),
            "mean_steps": round(sum(row["steps"] for row in subset) / count, 2),
            "mean_tool_calls": round(sum(row["tool_calls"] for row in subset) / count, 2),
            "mean_replay_share": round(sum(row["replay_share"] for row in subset) / count, 4),
            "mean_schema_share_of_input": round(
                sum(row["schema_share_of_input"] for row in subset) / count, 4
            ),
            "mean_verify_share_of_wall": round(
                sum(row["verify_share_of_wall"] for row in subset) / count, 4
            ),
            "median_bytes_returned": median_bytes,
            "median_bytes_per_call": median_per_call,
            "mean_usd": round(sum(row["cost_usd"] for row in subset) / count, 6),
            "mean_wall_s": round(sum(row["wall_s"] for row in subset) / count, 2),
            "mean_tool_ms": round(sum(row["tool_ms"] for row in subset) / count, 1),
        }
    worst = max(by_arm.values(), key=lambda item: item["mean_usd"]) if by_arm else {}
    notes = {
        "replay_share": "structural: any multi-turn loop approaches 1.0, so compare arms instead of the threshold",
        "verify_share_of_wall": "unmeasured when no task edits files (nothing ran verify)",
    }
    gates = []
    for key, threshold, action in GATES:
        value = (
            worst.get("mean_verify_share_of_wall")
            if key == "verify_share_of_wall"
            else worst.get("mean_replay_share")
            if key == "replay_share"
            else worst.get("mean_schema_share_of_input")
            if key == "schema_share_of_input"
            else worst.get("median_bytes_per_call")
        )
        if value is None:
            continue
        gates.append(
            {
                "metric": key,
                "value": value,
                "threshold": threshold,
                "clear": value > threshold,
                "action": action,
                "note": notes.get(key, ""),
            }
        )
    return {"arms": by_arm, "gates": gates}


def render_markdown(report: Dict[str, Any]) -> str:
    lines = ["# TokenSafe eval", ""]
    arms = report.get("arms") or {}
    if arms:
        header = "| metric | " + " | ".join(arms) + " |"
        lines.append(header)
        lines.append("| --- | " + " | ".join("---" for _ in arms) + " |")
        fields = [
            ("runs", "runs"),
            ("solved", "solved"),
            ("mean_steps", "mean steps"),
            ("mean_tool_calls", "mean tool calls"),
            ("mean_replay_share", "replay share of input"),
            ("mean_schema_share_of_input", "schema share of input"),
            ("mean_verify_share_of_wall", "verify share of wall"),
            ("median_bytes_returned", "median bytes returned"),
            ("median_bytes_per_call", "median bytes per tool call"),
            ("mean_usd", "mean USD"),
            ("mean_wall_s", "mean wall s"),
        ]
        for key, label in fields:
            cells = [str(arm.get(key, "")) for arm in arms.values()]
            lines.append(f"| {label} | " + " | ".join(cells) + " |")
        lines.append("")
    gates = report.get("gates") or []
    if gates:
        lines.append("## Gates")
        lines.append("")
        for gate in gates:
            mark = "clears" if gate["clear"] else "below"
            lines.append(
                f"- `{gate['metric']}` = {gate['value']} (threshold {gate['threshold']}) — "
                f"{mark}: {gate['action'] if gate['clear'] else 'no work needed'}"
                + (f" ({gate['note']})" if gate.get("note") else "")
            )
    return "\n".join(lines) + "\n"


def run_matrix(tasks: List[Dict[str, Any]], arms: List[str], root: str, client: Any,
               runs: int = 1, max_steps: int = 12, budget_usd: float = 0.5) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    for task in tasks:
        for arm in arms:
            for _ in range(max(1, runs)):
                rows.append(run_task(client, task, arm, root, max_steps, budget_usd))
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "repo": root,
        "model": getattr(client, "model", "unknown"),
        "arms": arms,
        "runs_per_task": max(1, runs),
        "rows": rows,
    }
    report.update(summarize(rows))
    return report


def write_artifacts(report: Dict[str, Any]) -> Dict[str, str]:
    from tokensafe.paths import resolve_data_dir

    folder = os.path.join(resolve_data_dir(), "eval")
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    json_path = os.path.join(folder, f"eval-{stamp}.json")
    md_path = os.path.join(folder, f"eval-{stamp}.md")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(report))
    return {"json": json_path, "markdown": md_path}
