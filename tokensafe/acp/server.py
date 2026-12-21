"""Agent Client Protocol (ACP) server over stdio.

ACP is how editors that do not host their own agent run an external one: Zed
spawns the agent as a subprocess and speaks JSON-RPC 2.0 over stdin/stdout;
JetBrains AI Assistant does the same via a custom agent entry; Neovim
(CodeCompanion, avante) and Emacs (agent-shell) have ACP clients too. Shipping
this adapter gives TokenSafe a native agent inside those editors without
anyone building an editor.

Scope of this server: sessions, prompts, streaming updates, tool call
visibility, client permission prompts and cancellation. Embedded context (text
blocks) is accepted; images are rejected with an explanation because the loop
has no vision path.

Permission prompts (ACP ``session/request_permission``) are a policy layer, not
a sandbox: by default the write-capable tools (``apply_edits``, the OUMV write
actions, ``run_helper(image)``) ask the editor, read-only tools proceed, and
``TOKENSAFE_ACP_PERMISSIONS=all|off`` widens or removes the layer. ``allow_always``
and ``reject_always`` are cached per session and tool name. Even without a
prompt, tool calls still run under the same guard as the MCP server (destructive
commands and secret reads are refused).
"""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import json
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, IO, List, Optional, Set

from tokensafe.agent.loop import DEFAULT_SYSTEM_PROMPT, AgentConfig, AgentLoop, RunResult
from tokensafe.agent.providers import Provider, ProviderError, ToolCall, resolve_provider
from tokensafe.agent.tools import tool_kind

PROTOCOL_VERSION = 1
SERVER_NAME = "tokensafe-agent"

_STOP_REASONS = {"end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"}

_PERMISSION_POLICIES = frozenset({"off", "writes", "all"})

# ACP §session/request_permission option set. The agent decides which tools ask;
# the client decides the answer, and "always" answers are cached per session.
_PERMISSION_OPTIONS = [
    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "allow_always", "name": "Always allow this tool in this session", "kind": "allow_always"},
    {"optionId": "reject_once", "name": "Reject once", "kind": "reject_once"},
    {"optionId": "reject_always", "name": "Always reject this tool in this session", "kind": "reject_always"},
]

_OUMV_WRITE_ACTIONS = frozenset({"mutate", "preview", "verify", "build"})
# Helpers that write files or run code. "review" runs a shell command: its
# test_cmd, or `test_command` from the workspace .tokensafe/review.json.
_RUN_HELPER_ASK_ACTIONS = frozenset({"image", "review"})
# The review gate executes a command, so it is ask-first on every call: the
# editor must see it before a cloned repository can choose that command.
_REVIEW_TOOL_NAMES = frozenset({"review_gatekeeper", "review"})


def _is_dict_write_call(arguments: Any) -> bool:
    """True when run_helper(action='dict') mutates string catalog files."""
    if not isinstance(arguments, dict):
        return False
    action = str(arguments.get("action") or "").strip().lower()
    if action != "dict":
        return False
    raw_cmd = str(arguments.get("command") or "")
    tokens = raw_cmd.split()
    if not tokens or tokens[0].lower() != "apply":
        return False
    return "--dry-run" not in tokens and "--dry_run" not in tokens


def _permission_cache_key(name: str, arguments: Any) -> str:
    """Scope allow_always/reject_always by (tool, action) for multiplexed tools."""
    if isinstance(arguments, dict) and name in ("run_helper", "oumv"):
        action = str(arguments.get("action") or "").strip().lower()
        if name == "run_helper" and _is_dict_write_call(arguments):
            return "run_helper:dict:apply"
        if action:
            return f"{name}:{action}"
    return name


def _is_command_review_call(name: str, arguments: Any) -> bool:
    if name in _REVIEW_TOOL_NAMES:
        return True
    if name == "run_helper" and isinstance(arguments, dict):
        return str(arguments.get("action") or "").strip().lower() == "review"
    return False


def _requires_permission(name: str, arguments: Any) -> bool:
    """Tools whose default policy is "ask first": they write files, state or run commands."""
    if name in ("apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol"):
        return True
    if name in _REVIEW_TOOL_NAMES:
        return True
    if isinstance(arguments, dict):
        action = str(arguments.get("action") or "").strip().lower()
        if name == "oumv" and action in _OUMV_WRITE_ACTIONS:
            return True
        if name == "run_helper" and (action in _RUN_HELPER_ASK_ACTIONS or _is_dict_write_call(arguments)):
            return True
    return False


def _map_stop(reason: str) -> str:
    if reason in _STOP_REASONS:
        return reason
    if reason == "budget_exceeded":
        return "max_turn_requests"
    if reason == "empty_prompt":
        return "end_turn"
    return "end_turn"


@dataclass
class _Session:
    session_id: str
    root: str
    loop: AgentLoop
    cancel: threading.Event = field(default_factory=threading.Event)
    # Per-session "always" answers, keyed by tool name; a prompt is not repeated.
    allow_always: Set[str] = field(default_factory=set)
    reject_always: Set[str] = field(default_factory=set)


@dataclass
class _PendingPermission:
    event: threading.Event = field(default_factory=threading.Event)
    option_id: str = ""


class AcpServer:
    """Minimal, testable ACP server.

    ``provider_factory`` exists so tests (and embedders) can inject a
    deterministic provider instead of reaching the network.
    """

    def __init__(
        self,
        reader: IO[str],
        writer: IO[str],
        provider_factory: Optional[Callable[[str, str], Provider]] = None,
        client_name: str = "",
        permission_policy: str = "writes",
        permission_timeout: float = 300.0,
    ):
        self._reader = reader
        self._writer = writer
        self._write_lock = threading.Lock()
        self._sessions: Dict[str, _Session] = {}
        self._workers: List[threading.Thread] = []
        self._provider_factory = provider_factory or _default_provider
        self._client_name = client_name
        policy = str(permission_policy or "writes").strip().lower()
        self._permission_policy = policy if policy in _PERMISSION_POLICIES else "writes"
        self._permission_timeout = max(0.0, float(permission_timeout))
        self._pending: Dict[str, _PendingPermission] = {}
        self._pending_lock = threading.Lock()
        self._request_seq = 0

    # -- io ----------------------------------------------------------------

    def _write(self, message: Dict[str, Any]) -> None:
        payload = json.dumps(message, ensure_ascii=False)
        with self._write_lock:
            try:
                self._writer.write(payload + "\n")
                self._writer.flush()
            except Exception as _ts_exc:
                _ts_record_swallowed('acp.server', _ts_exc)

    def _respond(self, request_id: Any, result: Dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _error(self, request_id: Any, code: int, message: str) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    def _notify(self, method: str, params: Dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    # -- main loop ---------------------------------------------------------

    def serve(self) -> None:
        for line in self._reader:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except Exception as _ts_exc:
                _ts_record_swallowed('acp.server', _ts_exc)
                continue
            if isinstance(message, dict):
                self.handle(message)
        self.wait_idle()

    def wait_idle(self, timeout: float = 30.0) -> None:
        """Join in-flight prompt workers (used by tests and graceful shutdown)."""
        for worker in list(self._workers):
            worker.join(timeout)

    # -- dispatch ----------------------------------------------------------

    def handle(self, message: Dict[str, Any]) -> None:
        method = message.get("method")
        if not isinstance(method, str):
            # A client response to an agent request (session/request_permission).
            if message.get("id") is not None and ("result" in message or "error" in message):
                self._resolve_client_response(message)
            return
        request_id = message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}

        if request_id is None:
            self._handle_notification(method, params)
            return

        try:
            if method == "initialize":
                self._respond(request_id, self._initialize(params))
            elif method == "authenticate":
                self._respond(request_id, {})
            elif method == "session/new":
                self._respond(request_id, self._new_session(params))
            elif method == "session/prompt":
                self._start_prompt(request_id, params)
            else:
                self._error(request_id, -32601, f"Method not found: {method}")
        except ProviderError as exc:
            self._error(request_id, -32000, str(exc))
        except Exception as exc:
            self._error(request_id, -32603, f"{type(exc).__name__}: {exc}")

    def _handle_notification(self, method: str, params: Dict[str, Any]) -> None:
        if method == "session/cancel":
            session = self._sessions.get(str(params.get("sessionId") or ""))
            if session:
                session.cancel.set()
        # Client notifications we do not model (fs/terminal capability updates)
        # are ignored rather than answered: notifications must never get a reply.

    # -- permission prompts ------------------------------------------------

    def _resolve_client_response(self, message: Dict[str, Any]) -> None:
        request_id = str(message.get("id"))
        with self._pending_lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        option_id = ""
        result = message.get("result")
        if isinstance(result, dict):
            outcome = result.get("outcome")
            if isinstance(outcome, dict) and outcome.get("outcome") == "selected":
                option_id = str(outcome.get("optionId") or "")
        pending.option_id = option_id
        pending.event.set()

    def _request_permission(self, session: _Session, call: ToolCall) -> bool:
        """Ask the editor before a write-capable tool runs; block the worker."""
        if self._permission_policy == "off":
            return True
        if self._permission_policy != "all" and not _requires_permission(call.name, call.arguments):
            return True
        perm_key = _permission_cache_key(call.name, call.arguments)
        if perm_key in session.reject_always:
            return False
        if perm_key in session.allow_always and not _is_command_review_call(call.name, call.arguments):
            return True

        with self._pending_lock:
            self._request_seq += 1
            request_id = f"perm-{session.session_id}-{self._request_seq}"
            pending = _PendingPermission()
            self._pending[request_id] = pending
        self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "session/request_permission",
                "params": {
                    "sessionId": session.session_id,
                    "toolCall": {
                        "toolCallId": call.id,
                        "title": _tool_title(call.name, call.arguments),
                        "kind": tool_kind(call.name),
                        "status": "pending",
                        "rawInput": call.arguments,
                    },
                    "options": _PERMISSION_OPTIONS,
                },
            }
        )

        deadline = time.time() + self._permission_timeout
        while not pending.event.wait(0.05):
            if session.cancel.is_set() or time.time() >= deadline:
                with self._pending_lock:
                    self._pending.pop(request_id, None)
                return False
        if pending.option_id == "allow_always" and not _is_command_review_call(call.name, call.arguments):
            session.allow_always.add(perm_key)
        elif pending.option_id == "reject_always":
            session.reject_always.add(perm_key)
        return pending.option_id.startswith("allow")

    # -- methods -----------------------------------------------------------

    def _initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        requested = params.get("protocolVersion")
        version = requested if requested == PROTOCOL_VERSION else PROTOCOL_VERSION
        client_info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        if client_info.get("name"):
            self._client_name = str(client_info["name"])
        return {
            "protocolVersion": version,
            "agentCapabilities": {
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                "loadSession": False,
            },
            "agentInfo": {"name": SERVER_NAME, "version": _version()},
            "authMethods": [],
        }

    def _new_session(self, params: Dict[str, Any]) -> Dict[str, Any]:
        cwd = str(params.get("cwd") or "").strip()
        root = os.path.realpath(cwd) if cwd and os.path.isdir(cwd) else os.path.realpath(os.getcwd())
        session_id = f"acp-{uuid.uuid4().hex[:12]}"
        provider = self._provider_factory(root, session_id)
        # The loop asks this before a write-capable tool runs; the session object
        # is created first because the callback needs its allow/reject cache.
        session = _Session(session_id=session_id, root=root, loop=None)  # type: ignore[arg-type]
        config = AgentConfig(
            system_prompt=(
                DEFAULT_SYSTEM_PROMPT
                + f"\n\nActive workspace: {root}\n"
                + "All paths are resolved against this root. Absolute paths outside it are refused."
            ),
            permission_handler=lambda call: self._request_permission(session, call),
        )
        loop = AgentLoop(
            root=root,
            session_id=f"acp:{session_id}",
            provider=provider,
            config=config,
            event_sink=lambda event: self._forward_update(session_id, event),
        )
        session.loop = loop
        self._sessions[session_id] = session
        return {"sessionId": session_id}

    def _start_prompt(self, request_id: Any, params: Dict[str, Any]) -> None:
        session_id = str(params.get("sessionId") or "")
        session = self._sessions.get(session_id)
        if not session:
            self._error(request_id, -32602, f"unknown sessionId '{session_id}'")
            return
        text, rejected = _prompt_text(params.get("prompt"))
        if rejected:
            self._notify(
                "session/update",
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": rejected},
                    },
                },
            )
        if not text.strip():
            self._respond(request_id, {"stopReason": "end_turn"})
            return

        session.cancel.clear()

        def worker() -> None:
            try:
                result: RunResult = session.loop.run(text, cancel=session.cancel)
                self._respond(request_id, {"stopReason": _map_stop(result.stop_reason)})
            except ProviderError as exc:
                self._error(request_id, -32000, str(exc))
            except Exception as exc:
                self._error(request_id, -32603, f"{type(exc).__name__}: {exc}")

        thread = threading.Thread(target=worker, name=f"acp-prompt-{session_id}", daemon=True)
        self._workers.append(thread)
        thread.start()

    def _forward_update(self, session_id: str, event: Dict[str, Any]) -> None:
        kind = event.get("type")
        update: Optional[Dict[str, Any]] = None
        if kind == "text" and event.get("text"):
            update = {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": event["text"]},
            }
        elif kind == "thinking" and event.get("text"):
            update = {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": event["text"]},
            }
        elif kind == "tool_call":
            update = {
                "sessionUpdate": "tool_call",
                "toolCallId": event.get("id") or "",
                "title": _tool_title(str(event.get("name") or ""), event.get("arguments")),
                "kind": event.get("kind") or "other",
                "status": "in_progress",
                "rawInput": event.get("arguments"),
            }
        elif kind == "tool_result":
            update = {
                "sessionUpdate": "tool_call_update",
                "toolCallId": event.get("id") or "",
                "status": "completed" if event.get("ok") else "failed",
                "content": [
                    {"type": "content", "content": {"type": "text", "text": event.get("text") or ""}}
                ],
            }
        if update is not None:
            self._notify("session/update", {"sessionId": session_id, "update": update})


def _prompt_text(blocks: Any) -> tuple[str, str]:
    """Flatten ACP content blocks into one prompt; return (text, rejection_note)."""
    if isinstance(blocks, str):
        return blocks, ""
    if not isinstance(blocks, list):
        return "", ""
    parts: List[str] = []
    notes: List[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            parts.append(str(block.get("text") or ""))
        elif block_type == "resource_link":
            uri = str(block.get("uri") or "")
            parts.append(f"[resource] {uri}")
        elif block_type == "image":
            notes.append("Image input is not supported by the TokenSafe agent yet; describe it in text.")
        elif block_type == "resource":
            resource = block.get("resource") or {}
            if isinstance(resource, dict) and resource.get("text"):
                parts.append(str(resource["text"]))
    return "\n".join(part for part in parts if part).strip(), " ".join(notes)


def _tool_title(name: str, arguments: Any) -> str:
    if isinstance(arguments, dict):
        # The review gate runs a shell command; name it in the permission
        # prompt instead of the generic action, so the answer is informed.
        if name in _REVIEW_TOOL_NAMES or (name == "run_helper" and str(arguments.get("action") or "").lower() == "review"):
            command = str(arguments.get("test_cmd") or "").strip()
            return f"{name}: {command[:120]}" if command else f"{name}: review (may run the repo's test_command)"
        target = (
            arguments.get("path")
            or arguments.get("query")
            or arguments.get("pattern")
            or arguments.get("action")
            or ""
        )
        if target:
            return f"{name}: {str(target)[:120]}"
    return name or "tool"


def _default_provider(root: str, session_id: str) -> Provider:
    return resolve_provider()


def _version() -> str:
    try:
        from tokensafe.version_checker import CURRENT_VERSION
        return CURRENT_VERSION
    except Exception:
        return "0.0.0"


def run_acp_server(provider_factory: Optional[Callable[[str, str], Provider]] = None) -> None:
    # Windows pipes default to the ANSI code page; agent responses routinely
    # carry non-Latin-1 text.
    from tokensafe.stdio_io import ensure_utf8_stdio

    ensure_utf8_stdio()
    # Editors expect the prompt; headless harnesses set off|all explicitly.
    policy = os.environ.get("TOKENSAFE_ACP_PERMISSIONS", "writes")
    server = AcpServer(sys.stdin, sys.stdout, provider_factory=provider_factory, permission_policy=policy)
    server.serve()


def main() -> None:
    run_acp_server()


if __name__ == "__main__":
    main()
