"""Command-layer accuracy classification and rollout analyzer.

Measures the concrete failure modes surfaced in CLI/panel sessions:
- invalid_input (malformed tool parameters, missing path/root)
- retried_identical (back-to-back identical calls)
- masked_exit (test/build runner piped to tail/head/grep without pipefail)
- raw_search (terminal grep/rg/find or native Grep/Glob instead of scoped_search)
- timeout_darwin / unescaped_pkill / manual_test_runner
- read_vs_smart_read ratio & server restart loops
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.command_sanitizer import CommandSanitizer

_RAW_SEARCH_CMDS = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "ack", "find"})
_NATIVE_SEARCH_TOOLS = frozenset({"grep", "grep_search", "glob", "find_by_name", "find_files"})
_BASH_TOOLS = frozenset({"bash", "run_command", "execute_command", "shell", "terminal"})
_HOST_READ_TOOLS = frozenset({"read", "read_file", "view_file"})
_SMART_READ_TOOLS = frozenset({"smart_read_file", "smart_bundle"})
_RESTART_CMD_RE = re.compile(
    r"\b(?:tokensafe\s+(?:panel|dev)|pkill\b|kill\b|lsof\b[^|;&]*-ti|uvicorn\b|vite\b)"
)
_INVALID_INPUT_RE = re.compile(
    r"(?:InputValidationError|✖\s+\w+:|is required|missing required|does not exist|"
    r"unknown (?:view|action)|must be|invalid '|not a directory|not a regular file)",
    re.IGNORECASE,
)

TARGETS = {
    "apply_edits_invalid_input_pct_max": 0.5,
    "retry_pct_max": 2.0,
    "masked_exit_pct_max": 5.0,
    "restart_loops_max": 0,
    "smart_read_pct_min": 40.0,
}


def _tail_tool_name(name: str) -> str:
    raw = str(name or "").strip().lower()
    if not raw:
        return ""
    return re.split(r"[:/]+|__", raw)[-1]


def classify_command(cmd: str, platform: Optional[str] = None) -> Dict[str, Any]:
    """Classify a shell command into deterministic accuracy/shape flags."""
    text = str(cmd or "").strip()
    plat = platform or sys.platform
    flags = {
        "masked_exit": False,
        "raw_search": False,
        "timeout_darwin": False,
        "unescaped_pkill": False,
        "manual_test_runner": False,
        "repairable": False,
    }
    if not text:
        return flags

    pairs = CommandSanitizer.split_stages(text)
    if "pipefail" not in text:
        for idx in range(len(pairs) - 1):
            _op_l, stage_l = pairs[idx]
            op_r, stage_r = pairs[idx + 1]
            if (
                op_r == "|"
                and CommandSanitizer._PIPE_RUNNER_RE.match(stage_l.strip())
                and CommandSanitizer._PIPE_MASK_RE.match(stage_r.strip())
            ):
                flags["masked_exit"] = True
                break

    for _op, stage in pairs:
        cmd_tok, _args = CommandSanitizer._primary_cmd_and_args(stage)
        if cmd_tok in _RAW_SEARCH_CMDS:
            flags["raw_search"] = True
        if CommandSanitizer._repair_timeout_stage(stage, plat):
            flags["timeout_darwin"] = True
        if CommandSanitizer._repair_pkill_stage(stage):
            flags["unescaped_pkill"] = True
        if CommandSanitizer._repair_python_test_stage(stage):
            flags["manual_test_runner"] = True

    if plat == "darwin" and not flags["timeout_darwin"]:
        # Also detect `timeout` in tests/hosts where shutil.which isn't mocked.
        for _op, stage in pairs:
            cmd_tok, _args = CommandSanitizer._primary_cmd_and_args(stage)
            if cmd_tok == "timeout" and not shutil.which("timeout"):
                flags["timeout_darwin"] = True
                break

    flags["repairable"] = any(
        flags[k] for k in ("masked_exit", "timeout_darwin", "unescaped_pkill", "manual_test_runner")
    )
    return flags


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content") or ""
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    if isinstance(content, dict):
        return str(content.get("text") or content.get("error") or "")
    return str(content or "")


def _normalize_args(args: Any) -> str:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return args.strip()
    if isinstance(args, dict):
        return json.dumps(args, sort_keys=True, ensure_ascii=False)
    return str(args or "")


def _parse_args_dict(args: Any) -> Dict[str, Any]:
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            loaded = json.loads(args)
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}
    return {}


_FALSE_STRINGS = frozenset({"", "0", "false", "no", "n", "none", "null", "off", "undefined"})


def _truthy(*values: Any) -> bool:
    """Any-of truthiness that survives JSON booleans serialized as strings.

    ZCode writes tool results as ``{"isError": "False"}``; a plain ``bool()``
    reads every such result as a failure and drags the accuracy score to 0.
    """
    for value in values:
        if isinstance(value, bool):
            if value:
                return True
            continue
        if value is None:
            continue
        if isinstance(value, (int, float)):
            if value != 0:
                return True
            continue
        if isinstance(value, str):
            if value.strip().lower() not in _FALSE_STRINGS:
                return True
            continue
        if value:
            return True
    return False


def _as_int(value: Any) -> Optional[int]:
    """Exit codes arrive as int, "0", or True/False depending on the host."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def analyze_rollout(path: str) -> Dict[str, Any]:
    """Analyze a rollout/transcript JSONL file for command-layer accuracy."""
    if not os.path.isfile(path):
        return {"error": f"File not found: {path}"}

    calls: List[Dict[str, Any]] = []
    calls_by_id: Dict[str, Dict[str, Any]] = {}
    anon_seq = 0

    def _add_call(call_id: str, name: str, args: Any) -> Dict[str, Any]:
        nonlocal anon_seq
        cid = str(call_id or "").strip()
        if cid and cid in calls_by_id:
            return calls_by_id[cid]
        if not cid:
            anon_seq += 1
            cid = f"_anon_{anon_seq}"
        entry = {
            "id": cid,
            "name": str(name or "unknown"),
            "args": _parse_args_dict(args),
            "args_key": _normalize_args(args),
            "is_error": False,
            "result_text": "",
            "exit_code": None,
        }
        calls.append(entry)
        calls_by_id[cid] = entry
        return entry

    def _attach_result(call_id: str, is_err: bool, text: str, exit_code: Optional[int] = None) -> None:
        cid = str(call_id or "").strip()
        target = calls_by_id.get(cid) if cid else (calls[-1] if calls else None)
        if not target:
            return
        if is_err:
            target["is_error"] = True
        if text:
            target["result_text"] = text
        if exit_code is not None:
            target["exit_code"] = exit_code

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    step = json.loads(line)
                except Exception as _ts_exc:
                    _ts_record_swallowed('command_accuracy', _ts_exc)
                    continue
                if not isinstance(step, dict):
                    continue

                # Simplified call-result pair format: {"tool": ..., "args": ..., "isError": ...}
                if "tool" in step and ("args" in step or "input" in step or "arguments" in step):
                    c = _add_call(
                        str(step.get("id") or ""),
                        str(step.get("tool") or "unknown"),
                        step.get("args") if "args" in step else (step.get("input") or step.get("arguments")),
                    )
                    res_obj = step.get("result") if isinstance(step.get("result"), dict) else step
                    res_text = _extract_text(res_obj.get("content") or res_obj.get("text") or res_obj.get("output") or "")
                    is_err = _truthy(
                        step.get("isError"),
                        step.get("is_error"),
                        res_obj.get("isError"),
                        res_obj.get("is_error"),
                    )
                    rc = _as_int(
                        step.get("exit_code") if step.get("exit_code") is not None else res_obj.get("exit_code")
                    )
                    _attach_result(c["id"], is_err, res_text, rc)
                    continue

                # ZCode model_io schema
                if step.get("type") == "model_io" or ("request" in step and "response" in step):
                    req_msgs = ((step.get("request") or {}).get("body") or {}).get("messages") or []
                    if isinstance(req_msgs, list):
                        for msg in req_msgs:
                            if not isinstance(msg, dict):
                                continue
                            if msg.get("role") == "tool":
                                _attach_result(
                                    str(msg.get("toolCallId") or msg.get("tool_call_id") or ""),
                                    _truthy(msg.get("isError"), msg.get("is_error")),
                                    _extract_text(msg.get("content")),
                                    _as_int(
                                        msg.get("exitCode") if msg.get("exitCode") is not None else msg.get("exit_code")
                                    ),
                                )
                            elif isinstance(msg.get("content"), list):
                                for blk in msg["content"]:
                                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                                        _attach_result(
                                            str(blk.get("tool_use_id") or blk.get("toolCallId") or ""),
                                            _truthy(blk.get("is_error"), blk.get("isError")),
                                            _extract_text(blk.get("content")),
                                        )
                    resp = step.get("response") or {}
                    for tc in resp.get("toolCalls") or []:
                        if isinstance(tc, dict):
                            _add_call(
                                str(tc.get("toolCallId") or tc.get("id") or ""),
                                str(tc.get("toolName") or tc.get("name") or "unknown"),
                                tc.get("arguments") if "arguments" in tc else (tc.get("args") or tc.get("input")),
                            )
                    for tr in step.get("toolResults") or step.get("tool_results") or []:
                        if isinstance(tr, dict):
                            _attach_result(
                                str(tr.get("toolCallId") or tr.get("tool_use_id") or tr.get("id") or ""),
                                _truthy(tr.get("isError"), tr.get("is_error")),
                                _extract_text(tr.get("content") or tr.get("output")),
                                _as_int(
                                    tr.get("exitCode") if tr.get("exitCode") is not None else tr.get("exit_code")
                                ),
                            )
                    continue

                # Claude Code / Kimi message schema
                msg = step.get("message") if isinstance(step.get("message"), dict) else None
                if msg is not None and isinstance(msg.get("content"), list):
                    for blk in msg["content"]:
                        if not isinstance(blk, dict):
                            continue
                        btype = blk.get("type")
                        if btype == "tool_use":
                            _add_call(
                                str(blk.get("id") or ""),
                                str(blk.get("name") or "unknown"),
                                blk.get("input"),
                            )
                        elif btype == "tool_result":
                            _attach_result(
                                str(blk.get("tool_use_id") or ""),
                                _truthy(blk.get("is_error"), blk.get("isError")),
                                _extract_text(blk.get("content")),
                            )
                    continue

                # Antigravity tool_calls schema
                tool_calls = step.get("tool_calls") or []
                if isinstance(tool_calls, list):
                    for tc in tool_calls:
                        if isinstance(tc, dict):
                            c = _add_call(
                                str(tc.get("id") or ""),
                                str(tc.get("name") or tc.get("tool") or "unknown"),
                                tc.get("args") or tc.get("arguments") or tc.get("input"),
                            )
                            if _truthy(tc.get("isError"), tc.get("is_error")):
                                _attach_result(c["id"], True, _extract_text(tc.get("result") or tc.get("output")))
    except Exception as exc:
        return {"error": f"Failed to parse rollout: {exc}"}

    total_calls = len(calls)
    is_error_count = 0
    invalid_input = 0
    retried_identical = 0
    masked_exit = 0
    raw_search = 0
    timeout_darwin = 0
    unescaped_pkill = 0
    manual_test_runner = 0
    apply_edits_calls = 0
    apply_edits_failures = 0
    apply_edits_invalid_input = 0
    smart_read_count = 0
    host_read_count = 0
    restart_loops = 0
    failed_calls = 0

    recent_sigs: List[Tuple[str, str]] = []
    consecutive_restarts = 0
    # In rollouts captured on macOS or Linux, infer darwin when macOS cues appear.
    platform_hint = "darwin" if any("/Users/" in c["args_key"] for c in calls) else sys.platform

    for call in calls:
        tail = _tail_tool_name(call["name"])
        args_dict = call["args"]
        sig = (tail, call["args_key"])
        is_err = bool(call["is_error"])
        res_text = call["result_text"]
        rc = call["exit_code"]

        is_retry = sig in recent_sigs[-2:]
        recent_sigs.append(sig)
        if is_retry:
            retried_identical += 1

        is_invalid = bool(is_err and _INVALID_INPUT_RE.search(res_text))
        if is_err:
            is_error_count += 1
        if is_invalid:
            invalid_input += 1

        if tail == "apply_edits":
            apply_edits_calls += 1
            if is_err or "✖ Batch edits failed" in res_text or "✖ apply_edits:" in res_text:
                apply_edits_failures += 1
                if is_invalid:
                    apply_edits_invalid_input += 1

        if tail in _SMART_READ_TOOLS:
            smart_read_count += 1
        elif tail in _HOST_READ_TOOLS:
            host_read_count += 1

        if tail in _NATIVE_SEARCH_TOOLS:
            raw_search += 1

        cmd_defect = False
        if tail in _BASH_TOOLS:
            cmd = str(args_dict.get("command") or args_dict.get("CommandLine") or args_dict.get("cmd") or "")
            shape = classify_command(cmd, platform=platform_hint)
            if shape["masked_exit"]:
                masked_exit += 1
            if shape["raw_search"]:
                raw_search += 1
            if shape["timeout_darwin"]:
                timeout_darwin += 1
                cmd_defect = True
            if shape["unescaped_pkill"]:
                unescaped_pkill += 1
                cmd_defect = True
            if shape["manual_test_runner"]:
                manual_test_runner += 1
            if _RESTART_CMD_RE.search(cmd):
                consecutive_restarts += 1
                if consecutive_restarts == 2:
                    restart_loops += 1
            else:
                consecutive_restarts = 0
        elif tail not in _HOST_READ_TOOLS and tail not in _SMART_READ_TOOLS:
            consecutive_restarts = 0

        rc_int = _as_int(rc)
        nonzero_rc = rc_int is not None and rc_int != 0
        if is_err or nonzero_rc or cmd_defect or is_retry:
            failed_calls += 1

    total_reads = smart_read_count + host_read_count
    smart_read_ratio = round(smart_read_count / total_reads, 4) if total_reads else 0.0
    accuracy = round(max(0.0, 1.0 - (failed_calls / total_calls)), 4) if total_calls else 1.0

    apply_invalid_pct = round((apply_edits_invalid_input / apply_edits_calls) * 100.0, 2) if apply_edits_calls else 0.0
    retry_pct = round((retried_identical / total_calls) * 100.0, 2) if total_calls else 0.0
    masked_pct = round((masked_exit / total_calls) * 100.0, 2) if total_calls else 0.0
    smart_read_pct = round(smart_read_ratio * 100.0, 2)

    return {
        "file_path": path,
        "total_calls": total_calls,
        "failed_calls": failed_calls,
        "accuracy": accuracy,
        "isError": is_error_count,
        "invalid_input": invalid_input,
        "retried_identical": retried_identical,
        "masked_exit": masked_exit,
        "raw_search": raw_search,
        "timeout_darwin": timeout_darwin,
        "unescaped_pkill": unescaped_pkill,
        "manual_test_runner": manual_test_runner,
        "apply_edits": {
            "calls": apply_edits_calls,
            "failures": apply_edits_failures,
            "invalid_input": apply_edits_invalid_input,
            "invalid_input_pct": apply_invalid_pct,
        },
        "read_vs_smart_read": {
            "smart_read_file": smart_read_count,
            "host_read": host_read_count,
            "smart_read_ratio": smart_read_ratio,
            "smart_read_pct": smart_read_pct,
        },
        "restart_loops": restart_loops,
        "rates_pct": {
            "apply_edits_invalid_input": apply_invalid_pct,
            "retried_identical": retry_pct,
            "masked_exit": masked_pct,
            "smart_read_share": smart_read_pct,
        },
        "targets_met": {
            "apply_edits_invalid_input": apply_invalid_pct <= TARGETS["apply_edits_invalid_input_pct_max"],
            "retried_identical": retry_pct <= TARGETS["retry_pct_max"],
            "masked_exit": masked_pct <= TARGETS["masked_exit_pct_max"],
            "restart_loops": restart_loops <= TARGETS["restart_loops_max"],
            "smart_read_share": (smart_read_pct >= TARGETS["smart_read_pct_min"]) if total_reads else True,
        },
    }


def render_accuracy_report(results: List[Dict[str, Any]]) -> str:
    """Render a terminal table of command-accuracy metrics."""
    if not results:
        return "No transcripts analyzed."
    lines = [
        f"{'Session':<24} | {'Calls':>5} | {'Acc%':>6} | {'isErr':>5} | {'EditFail':>8} | {'Masked':>6} | {'RawSrch':>7} | {'SmartRd%':>8}",
        "-" * 92,
    ]
    for r in results:
        if "error" in r:
            lines.append(f"Error: {r['error']}")
            continue
        name = os.path.basename(r.get("file_path", "session"))[:24]
        acc = f"{r.get('accuracy', 1.0) * 100:.1f}%"
        ed_fail = (r.get("apply_edits") or {}).get("failures", 0)
        sr_pct = f"{(r.get('read_vs_smart_read') or {}).get('smart_read_pct', 0.0):.1f}%"
        lines.append(
            f"{name:<24} | {r.get('total_calls', 0):>5} | {acc:>6} | {r.get('isError', 0):>5} | "
            f"{ed_fail:>8} | {r.get('masked_exit', 0):>6} | {r.get('raw_search', 0):>7} | {sr_pct:>8}"
        )
    return "\n".join(lines)
