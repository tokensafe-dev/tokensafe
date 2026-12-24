"""
TokenSafe MCP Response Proxy (v3.3.0).

Transparent stdio JSON-RPC 2.0 proxy for third-party MCP servers.
Spawns the target MCP server as a subprocess, relays messages bidirectionally,
and intercepts oversized tool responses (e.g. GitHub, Linear, Slack, Context7).
When a tool response exceeds MAX_UNFOLDED_CHARS (1500 chars / ~400 tokens), it
folds the payload, saves the raw original into TokenSafe Reversible Stash, and
attaches a hash anchor:
    [TokenSafe folded: #a1b2c3d4 — call run_helper(action="expand", hash="a1b2c3d4") to restore raw content]
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import sys
import os
import json
import subprocess
import threading
from typing import Dict, Any, Optional, List, Tuple

from tokensafe.stash import stash_block
from tokensafe.stdio_io import ensure_utf8_stdio

ensure_utf8_stdio()

MAX_UNFOLDED_CHARS = 1500
MAX_UNFOLDED_LINES = 35
MAX_UNFOLDED_BYTES = 8800
HEAD_LINES = 15
TAIL_LINES = 10

# Tool-surface profiles. Mirrors `_LEAN_TOOL_NAMES` / `TOOLS` in mcp_server.py;
# kept local so the stdio proxy never imports the whole server module.
# tests/test_mcp_proxy.py asserts both lists stay in sync.
DEFAULT_PROFILE_TOOLS = frozenset({
    "explore", "smart_read_file", "scoped_search", "apply_edits", "repo_map",
    "session_context", "oumv", "run_helper",
})
LEAN_PROFILE_TOOLS = frozenset({
    "smart_read_file", "scoped_search", "apply_edits", "oumv",
})
ULTRA_LEAN_PROFILE_TOOLS = frozenset({
    "explore", "apply_edits", "oumv", "session_context",
})


def _looks_like_tokensafe(cmd: List[str]) -> bool:
    """Only our own server may have its tools/list filtered."""
    joined = " ".join(str(part) for part in cmd).lower()
    return "tokensafe" in joined or "mcp_server.py" in joined


def _filter_tools_list(tools: List[Any], profile: str) -> List[Any]:
    if profile == "ultra-lean":
        keep = ULTRA_LEAN_PROFILE_TOOLS
    elif profile == "lean":
        keep = LEAN_PROFILE_TOOLS
    else:
        keep = DEFAULT_PROFILE_TOOLS
    return [t for t in tools if isinstance(t, dict) and t.get("name") in keep]


def _is_expand_call(tool_name: str, args: Optional[Dict[str, Any]]) -> bool:
    if tool_name == "expand_ref":
        return True
    return tool_name == "run_helper" and str((args or {}).get("action") or "").strip().lower() == "expand"


def fold_tool_text(text: str, tool_name: str = "mcp_tool") -> Tuple[str, bool]:
    """Folds oversized text and returns (folded_text, was_folded).
    Strictly enforces MAX_UNFOLDED_BYTES (8800 bytes) to prevent disk spills."""
    if not text:
        return text, False
    try:
        from tokensafe.secret_redactor import SecretRedactor
        _redacted = SecretRedactor.redact_text(text)
        text = _redacted[0] if isinstance(_redacted, tuple) else _redacted
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)
    from tokensafe.format_parsers.ansi import strip_ansi
    text = strip_ansi(text)
    raw_bytes = len(text.encode("utf-8"))
    lines = text.splitlines()

    if raw_bytes <= MAX_UNFOLDED_BYTES and len(text) <= MAX_UNFOLDED_CHARS and len(lines) <= MAX_UNFOLDED_LINES:
        return text, False

    # A string catalog (i18n messages) is 100% payload: head/tail keeps the
    # boilerplate and drops the middle, while a digest says what is inside.
    try:
        from tokensafe.format_parsers.i18n_strings import StringCatalogReducer, sniff
        if sniff(text):
            digest, was_reduced = StringCatalogReducer.reduce(text, "catalog.ts")
            if was_reduced:
                return digest, True
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)

    try:
        from tokensafe.format_parsers.blender import BlenderLogReducer
        if BlenderLogReducer.detect("", text):
            compacted_blender, was_blender = BlenderLogReducer.reduce(text, 0)
            if was_blender:
                return compacted_blender, True
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)

    hash8, marker = stash_block(text, source=f"mcp:{tool_name}")
    from tokensafe.output_fold import fold_lines
    folded_lines = fold_lines(
        lines, head=HEAD_LINES, tail=TAIL_LINES, max_lines=HEAD_LINES + TAIL_LINES + 5,
        label="lines folded by TokenSafe MCP Proxy",
    )
    folded_lines.append(marker)
    folded_res = "\n".join(folded_lines)

    if len(folded_res.encode("utf-8")) > MAX_UNFOLDED_BYTES:
        allowed = MAX_UNFOLDED_BYTES - len(marker.encode("utf-8")) - 100
        folded_res = text.encode("utf-8")[:allowed].decode("utf-8", errors="ignore") + f"\n... [folded]\n{marker}"

    return folded_res, True


def compact_mcp_response(
    resp: Dict[str, Any],
    toolsafe_server: bool = False,
    tool_name: str = "",
    tool_args: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compacts tools/call content blocks, and (for our own server only) trims
    `tools/list` to the declared profile so a host never pays for tool schemas
    the user turned off."""
    if not isinstance(resp, dict):
        return resp
    if _is_expand_call(tool_name, tool_args):
        # expand_ref restores exactly the bytes a fold marker pointed at; folding
        # it again creates a new hash and tells the caller to expand the expand.
        return resp

    result = resp.get("result")
    if not isinstance(result, dict):
        return resp

    modified = False
    new_result: Optional[Dict[str, Any]] = None

    if toolsafe_server and isinstance(result.get("tools"), list):
        # TOKENSAFE_TOOL_PROFILE is an alias of TOKENSAFE_MCP_PROFILE (mcp_server._tool_profile).
        profile = (
            os.environ.get("TOKENSAFE_MCP_PROFILE") or os.environ.get("TOKENSAFE_TOOL_PROFILE") or ""
        ).strip().lower()
        if profile != "full":
            kept = _filter_tools_list(result["tools"], profile)
            if len(kept) != len(result["tools"]):
                new_result = dict(result)
                new_result["tools"] = kept
                modified = True

    # Our own server already enforces the 8.6KB wire budget and keeps the
    # requested symbol; folding its response again dropped the declaration
    # the caller paid for (2026-12-08 paidz: TelegramStarsDto, 52KB → marker).
    content = result.get("content")
    if isinstance(content, list) and not toolsafe_server:
        new_content = []
        content_changed = False
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                raw_text = block.get("text", "")
                folded_text, was_folded = fold_tool_text(raw_text, tool_name or "mcp_tool")
                if was_folded:
                    new_block = dict(block)
                    new_block["text"] = folded_text
                    new_content.append(new_block)
                    content_changed = True
                else:
                    new_content.append(block)
            else:
                new_content.append(block)
        if content_changed:
            new_result = dict(new_result or result)
            new_result["content"] = new_content
            modified = True

    if not modified:
        return resp

    new_resp = dict(resp)
    new_resp["result"] = new_result
    return new_resp


_CALL_META: Dict[Any, Tuple[str, Dict[str, Any]]] = {}
_CALL_META_LOCK = threading.Lock()


def _remember_call(msg: Any) -> None:
    """Keeps the tool name/args for a tools/call request, keyed by JSON-RPC id.

    The response carries no tool name; without this map the proxy cannot know
    that an oversized payload is an expand_ref restore and must not be folded.
    """
    if not isinstance(msg, dict) or msg.get("method") != "tools/call":
        return
    params = msg.get("params") or {}
    name = params.get("name")
    if not name:
        return
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    with _CALL_META_LOCK:
        _CALL_META[msg.get("id")] = (str(name), dict(args))
        if len(_CALL_META) > 256:
            _CALL_META.pop(next(iter(_CALL_META)), None)


def _take_call(msg: Any) -> Tuple[str, Dict[str, Any]]:
    if not isinstance(msg, dict):
        return "", {}
    with _CALL_META_LOCK:
        return _CALL_META.pop(msg.get("id"), ("", {}))


def run_proxy(target_cmd: List[str]):
    """Runs the stdio proxy bridging sys.stdin/stdout with target_cmd."""
    if not target_cmd:
        sys.stderr.write("TokenSafe MCP Proxy Error: No target command specified.\n")
        sys.exit(1)
    toolsafe_server = _looks_like_tokensafe(target_cmd)

    try:
        proc = subprocess.Popen(
            target_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            bufsize=0,
        )
    except Exception as e:
        sys.stderr.write(f"TokenSafe MCP Proxy Error: Failed to spawn {' '.join(target_cmd)}: {e}\n")
        sys.exit(1)

    def _forward_stdin():
        try:
            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                try:
                    _remember_call(json.loads(line))
                except Exception as _ts_exc:
                    _ts_record_swallowed('mcp_proxy', _ts_exc)
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.write(line.encode("utf-8"))
                    proc.stdin.flush()
        except Exception as _ts_exc:
            _ts_record_swallowed('mcp_proxy', _ts_exc)
        finally:
            if proc.stdin and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

    t_in = threading.Thread(target=_forward_stdin, daemon=True)
    t_in.start()

    try:
        while True:
            line_bytes = proc.stdout.readline()
            if not line_bytes:
                break
            line_str = line_bytes.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue

            # Parse JSON-RPC line
            try:
                msg = json.loads(line_str)
                call_name, call_args = _take_call(msg)
                compacted = compact_mcp_response(
                    msg, toolsafe_server=toolsafe_server,
                    tool_name=call_name, tool_args=call_args,
                )
                out_line = json.dumps(compacted, ensure_ascii=False) + "\n"
            except Exception:
                out_line = line_str + "\n"

            sys.stdout.write(out_line)
            sys.stdout.flush()
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)
    finally:
        proc.wait()
        sys.exit(proc.returncode or 0)
