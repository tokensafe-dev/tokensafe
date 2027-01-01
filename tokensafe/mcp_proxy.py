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
COMPACT_PROFILE_TOOLS = frozenset({
    "explore", "apply_edits", "oumv", "ops",
})


def _looks_like_tokensafe(cmd: List[str]) -> bool:
    """Only our own server may have its tools/list filtered."""
    parts = [str(p).lower().replace("\\", "/") for p in cmd if str(p).strip()]
    if not parts:
        return False
    exe = os.path.basename(parts[0])
    if exe in ("tokensafe", "tokensafe.exe", "tokensafe-mcp", "tokensafe-mcp.exe"):
        return True
    for idx, p in enumerate(parts):
        if p.endswith("/tokensafe/mcp_server.py") or p == "mcp_server.py" and idx == 1:
            return True
        if p == "-m" and idx + 1 < len(parts) and parts[idx + 1] in ("tokensafe", "tokensafe.mcp_server"):
            return True
    return False


def _filter_tools_list(tools: List[Any], profile: str) -> List[Any]:
    if profile == "compact":
        keep = COMPACT_PROFILE_TOOLS
    elif profile in ("lean", "ultra-lean"):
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

    def _fits_budget(candidate: str) -> bool:
        return len(candidate.encode("utf-8")) <= MAX_UNFOLDED_BYTES

    # A string catalog (i18n messages) is 100% payload: head/tail keeps the
    # boilerplate and drops the middle, while a digest says what is inside.
    try:
        from tokensafe.format_parsers.i18n_strings import StringCatalogReducer, sniff
        if sniff(text):
            digest, was_reduced = StringCatalogReducer.reduce(text, "catalog.ts")
            if was_reduced and _fits_budget(digest):
                return digest, True
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)

    try:
        from tokensafe.format_parsers.blender import BlenderLogReducer
        if BlenderLogReducer.detect("", text):
            compacted_blender, was_blender = BlenderLogReducer.reduce(text, 0)
            if was_blender and _fits_budget(compacted_blender):
                return compacted_blender, True
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)

    # Structural non-code reducers (v5.25): JSON arrays -> table, DOM/a11y,
    # linter/compiler/CI cascades, CSV/SQL/HAR before generic head/tail fold.
    try:
        from tokensafe.format_parsers.json_tabular import JsonTabularReducer
        compacted_json, was_json = JsonTabularReducer.reduce(text)
        if was_json and _fits_budget(compacted_json):
            return compacted_json, True
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)

    try:
        from tokensafe.format_parsers.dom_compactor import DomCompactor
        compacted_dom, was_dom = DomCompactor.reduce(text)
        if was_dom and _fits_budget(compacted_dom):
            return compacted_dom, True
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)

    try:
        from tokensafe.format_parsers.compiler_errors import CompilerErrorCompactor
        compacted_lint, was_lint = CompilerErrorCompactor.compact_linter_and_build(text)
        if was_lint and _fits_budget(compacted_lint):
            return compacted_lint, True
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)

    try:
        from tokensafe.format_parsers.tabular import TabularReducer
        if any(marker in text[:500].upper() for marker in ("INSERT INTO", "CREATE TABLE")) or (text.count(",") > 80 and "\n" in text):
            reduced_tab, was_tab = TabularReducer.reduce_sql_dump(text) if "INSERT INTO" in text.upper() else TabularReducer.reduce_csv(text)
            if was_tab and _fits_budget(reduced_tab):
                return reduced_tab, True
    except Exception as _ts_exc:
        _ts_record_swallowed('mcp_proxy', _ts_exc)

    try:
        from tokensafe.format_parsers.structured_data import StructuredDataReducer
        reduced_sd, was_sd = StructuredDataReducer.reduce(text)
        if was_sd and _fits_budget(reduced_sd):
            return reduced_sd, True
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


def _redact_strings(value: Any) -> Any:
    """Copy of a JSON value with secrets masked in every string."""
    if isinstance(value, str):
        from tokensafe.secret_redactor import SecretRedactor
        return SecretRedactor.redact_text(value)[0]
    if isinstance(value, list):
        return [_redact_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_strings(item) for key, item in value.items()}
    return value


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
                folded_text, _ = fold_tool_text(raw_text, tool_name or "mcp_tool")
                # A reply too short to fold can still have had a secret masked.
                if folded_text != raw_text:
                    new_block = dict(block)
                    new_block["text"] = folded_text
                    new_content.append(new_block)
                    content_changed = True
                else:
                    new_content.append(block)
            elif isinstance(block, dict) and isinstance(block.get("resource"), dict):
                resource = block["resource"]
                text = _redact_strings(resource.get("text"))
                if text != resource.get("text"):
                    block = {**block, "resource": {**resource, "text": text}}
                    content_changed = True
                new_content.append(block)
            else:
                new_content.append(block)
        if content_changed:
            new_result = dict(new_result or result)
            new_result["content"] = new_content
            modified = True
    if not toolsafe_server and result.get("structuredContent") is not None:
        structured = _redact_strings(result["structuredContent"])
        if structured != result["structuredContent"]:
            new_result = dict(new_result or result)
            new_result["structuredContent"] = structured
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
    if not isinstance(msg, dict) or msg.get("method") != "tools/call" or msg.get("id") is None:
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
    # A request of the server's own numbers its ids apart from the client's.
    if not isinstance(msg, dict) or "method" in msg:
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
        try:
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        sys.exit(proc.returncode or 0)


# --- MCP Multiplexer / Meta-Tool Gateway (v5.25) ---
GATEWAY_META_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "mcp_discover",
        "description": "Find tools across connected MCP servers; returns top matches with inputSchema.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "server": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "mcp_call",
        "description": "Call a tool discovered via mcp_discover; oversized outputs are structurally compacted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string"},
                "tool": {"type": "string"},
                "arguments": {"type": "object"},
            },
            "required": ["server", "tool"],
        },
    },
]


class MCPMultiplexer:
    """Multiplexes N stdio MCP servers behind 2 meta-tools (~220 tokens total).

    Eliminates 10K-35K tokens/turn of foreign MCP schema tax even on Layer 1
    hosts without an HTTP proxy. Responses pass through `fold_tool_text()`.
    """

    def __init__(self, catalog: Optional[Dict[str, List[Dict[str, Any]]]] = None, invoker=None):
        self._catalog: Dict[str, List[Dict[str, Any]]] = dict(catalog or {})
        self._invoker = invoker

    def register_tools(self, server_name: str, tools: List[Dict[str, Any]]) -> None:
        self._catalog[str(server_name)] = [t for t in (tools or []) if isinstance(t, dict)]

    def list_meta_tools(self) -> List[Dict[str, Any]]:
        return list(GATEWAY_META_TOOLS)

    def discover(self, query: str, server: Optional[str] = None, limit: int = 5) -> Dict[str, Any]:
        q_tokens = [tok for tok in (query or "").lower().split() if tok]
        limit = max(1, min(15, int(limit or 5)))
        scored: List[Tuple[float, str, Dict[str, Any]]] = []
        for sname, tools in self._catalog.items():
            if server and sname != server:
                continue
            for tool in tools:
                tname = str(tool.get("name") or "")
                tdesc = str(tool.get("description") or "")
                hay = f"{sname} {tname} {tdesc}".lower()
                score = 0.0
                for qt in q_tokens:
                    if qt in tname.lower():
                        score += 3.0
                    elif qt in hay:
                        score += 1.0
                if not q_tokens:
                    score = 1.0
                if score > 0:
                    scored.append((score, sname, tool))
        scored.sort(key=lambda item: (-item[0], item[1], str(item[2].get("name") or "")))
        matches = [
            {
                "server": sname,
                "tool": t.get("name"),
                "description": (t.get("description") or "")[:180],
                "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}},
            }
            for _sc, sname, t in scored[:limit]
        ]
        return {"matches": matches, "total_indexed": sum(len(v) for v in self._catalog.values())}

    def call_tool(self, server: str, tool: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self._invoker:
            return {"isError": True, "content": [{"type": "text", "text": f"No live invoker registered for MCP server '{server}'"}]}
        raw_resp = self._invoker(server, tool, arguments or {})
        if isinstance(raw_resp, dict):
            return compact_mcp_response(
                {"jsonrpc": "2.0", "id": 1, "result": raw_resp},
                toolsafe_server=False,
                tool_name=f"{server}.{tool}",
                tool_args=arguments or {},
            ).get("result") or raw_resp
        text, _ = fold_tool_text(str(raw_resp), tool_name=f"{server}.{tool}")
        return {"content": [{"type": "text", "text": text}]}

    @staticmethod
    def estimate_schema_savings(catalog: Dict[str, List[Dict[str, Any]]]) -> Dict[str, int]:
        from tokensafe.tokenizer import count_tokens
        raw_tok = count_tokens(json.dumps(catalog, ensure_ascii=False))
        meta_tok = count_tokens(json.dumps(GATEWAY_META_TOOLS, ensure_ascii=False))
        return {"raw_tokens": raw_tok, "gateway_tokens": meta_tok, "saved_tokens": max(0, raw_tok - meta_tok)}
