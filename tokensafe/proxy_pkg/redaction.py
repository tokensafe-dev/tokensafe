"""Team banner cache, team memory guard, audit logging, config caching, and route rules."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import hashlib
import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from tokensafe.graph_engine import GraphEngine
from tokensafe.metrics import MetricsTracker
from tokensafe.paths import resolve_data_dir
from tokensafe.secret_redactor import SecretRedactor
from tokensafe.proxy_pkg._shared import (
    DEFAULT_PORT,
    _LOOPBACK_ORIGIN_HOSTS,
    _SELF_PORTS,
    fget,
    fset,
)


_BRIEF_CACHE: Dict[str, Tuple[float, str]] = {}


_BRIEF_CACHE_TTL_S = 60.0


_BRIEF_CACHE_MAX = 32


_BANNER_CACHE: Dict[str, Tuple[float, str]] = {}


_BANNER_CACHE_TTL_S = 60.0


_TEAM_BANNER_TIMEOUT_S = 0.45


_TEAM_BANNER_STATS = {"hit": 0, "miss": 0, "published": 0, "skipped": 0}
_CACHE_LOCK = threading.Lock()


def _proxy_team_cache_allowed() -> bool:
    """Whether this proxy may read/write the team cache for the banner.

    Consent (owner policy + local opt-out) and a Team tier are both required;
    `TOKENSAFE_PROXY_TEAM_CACHE=0` turns the proxy's participation off without
    touching the MCP server's. Never raises: a proxy request must not depend
    on the licence, the policy file or the cloud answering."""
    if os.environ.get("TOKENSAFE_PROXY_TEAM_CACHE", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    if os.environ.get("TOKENSAFE_TESTS") == "1" and os.environ.get("TOKENSAFE_PROXY_TEAM_CACHE") != "1":
        # A suite run must never publish to the production team cache; opt in
        # explicitly when a test is about this path.
        return False
    try:
        from tokensafe.team_cache import TeamCache

        if not TeamCache._consent_allowed("ARCH_INDEX"):
            return False
        return bool(TeamCache._is_team_tier()[0])
    except Exception:
        return False


def _team_banner_key(ws_root: str) -> str:
    """Repo-scoped team-cache key for the God-Nodes banner.

    The banner is a pure function of committed content, so the key is the
    repository identity plus the current commit: a teammate on the same
    commit gets the same answer, a different commit is a different key. No
    key for a non-git workspace (git is the only cross-machine identity)."""
    try:
        from tokensafe.team_cache import TeamCache

        head = TeamCache._git("rev-parse", "HEAD", cwd=ws_root)
        if not head:
            return ""
        return TeamCache.scoped_key("ARCH_INDEX", f"ARCH_BANNER_V1|{head}", cwd=ws_root)
    except Exception:
        return ""


def _team_cached_banner(key: str) -> str:
    """The banner another machine already published for this commit, or ""."""
    try:
        from tokensafe.team_cache import TeamCache

        text = TeamCache.get("ARCH_INDEX", key, timeout=_TEAM_BANNER_TIMEOUT_S)
    except Exception:
        text = None
    if isinstance(text, str) and text.strip():
        with _CACHE_LOCK:
            _TEAM_BANNER_STATS["hit"] += 1
        return text
    with _CACHE_LOCK:
        _TEAM_BANNER_STATS["miss"] += 1
    return ""


def _publish_team_banner(key: str, text: str) -> None:
    """Queues this machine's banner for the team (async, fire and forget)."""
    if not key or not text.strip():
        return
    try:
        from tokensafe.team_cache import TeamCache
        from tokensafe.tokenizer import count_tokens

        TeamCache.put("ARCH_INDEX", key, text, tokens_saved=max(1, count_tokens(text)))
        with _CACHE_LOCK:
            _TEAM_BANNER_STATS["published"] += 1
    except Exception:
        with _CACHE_LOCK:
            _TEAM_BANNER_STATS["skipped"] += 1


def _workspace_banner(ws_root: str) -> str:
    """Architecture banner for a workspace: local index first, team cache second.

    Only the banner is shared with the team. It is derived from committed
    repository content and holds no prompt, tool result or file body, so it is
    the one artifact the proxy can publish without a privacy question. A
    cold index asks the team instead of crawling on the request thread; a warm
    one answers locally and (when the team cache is on) seeds the entry for
    everybody else. Memoized because the graph index load is not cheap."""
    now = time.time()
    with _CACHE_LOCK:
        entry = _BANNER_CACHE.get(ws_root)
    if entry is not None and (now - entry[0]) < _BANNER_CACHE_TTL_S:
        return entry[1]
    team_on = fget("_proxy_team_cache_allowed", _proxy_team_cache_allowed)()
    key = fget("_team_banner_key", _team_banner_key)(ws_root) if team_on else ""
    banner = ""
    graph = None
    try:
        graph = fget("GraphEngine", GraphEngine).get_cached(ws_root)
    except Exception:
        graph = None
    if graph is not None:
        try:
            banner = graph.format_topology_banner()
        except Exception:
            banner = ""
        if banner and key:
            fget("_publish_team_banner", _publish_team_banner)(key, banner)
    elif key:
        banner = fget("_team_cached_banner", _team_cached_banner)(key)
    with _CACHE_LOCK:
        if len(_BANNER_CACHE) >= _BRIEF_CACHE_MAX:
            _BANNER_CACHE.clear()
        _BANNER_CACHE[ws_root] = (now, banner)
    return banner


_GUARD_CACHE: Dict[str, Tuple[float, str]] = {}


_GUARD_CACHE_TTL_S = 60.0


_GUARD_MAX_TOKENS = 220


def _proxy_team_memory_allowed() -> bool:
    """Whether the proxy may add team-shared dead-ends to the guard.

    Dead-ends this machine recorded are its own data and are always
    injected. The team half additionally needs the proxy's own switch; the
    licence tier and the owner's policy for `TEAM_MISTAKE` are enforced
    inside `TeamCache`, so this only decides whether asking is worth a
    network call. Never raises: a proxy request must not depend on the
    licence, the policy file or the cloud answering."""
    if os.environ.get("TOKENSAFE_PROXY_TEAM_MEMORY", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    if os.environ.get("TOKENSAFE_TESTS") == "1" and os.environ.get("TOKENSAFE_PROXY_TEAM_MEMORY") != "1":
        return False
    try:
        from tokensafe.team_cache import TeamCache

        return bool(TeamCache._consent_allowed("TEAM_MISTAKE")) and bool(TeamCache._is_team_tier()[0])
    except Exception:
        return False


def _cap_guard(text: str, max_tokens: int = _GUARD_MAX_TOKENS) -> str:
    """Trims the guard to its budget by dropping trailing bullets.

    It lands in the system prompt of every request, so an unbounded list of
    dead-ends would cost more than the loop it prevents."""
    lines = [line for line in str(text or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return ""
    try:
        from tokensafe.tokenizer import count_tokens
    except Exception:
        return "\n".join(lines)
    kept = [lines[0]]
    for line in lines[1:]:
        if count_tokens("\n".join(kept + [line])) > max_tokens:
            break
        kept.append(line)
    return "\n".join(kept) if len(kept) > 1 else ""


def _workspace_guard_cached(ws_root: str) -> str:
    """Anti-stuck guard for a workspace: dead-ends this repository already made.

    The SessionStart hooks and MCP `initialize` have always injected it; a
    proxied session did not, so one repository taught an agent two different
    sets of lessons depending on how it reached us. Memoized for a minute
    because the local ledger is a file read and the team half is a network
    call on the request thread. Read-only: a proxy cannot judge whether a
    failure is a dead-end, so it consumes mistakes and never records one."""
    now = time.time()
    with _CACHE_LOCK:
        entry = _GUARD_CACHE.get(ws_root)
    if entry is not None and (now - entry[0]) < _GUARD_CACHE_TTL_S:
        return entry[1]
    text = ""
    try:
        from tokensafe.mistakes import MistakesLedger

        text = _cap_guard(
            MistakesLedger.get_guard_prompt(
                project_root=ws_root, include_team=fget("_proxy_team_memory_allowed", _proxy_team_memory_allowed)()
            ) or ""
        )
    except Exception:
        text = ""
    with _CACHE_LOCK:
        if len(_GUARD_CACHE) >= _BRIEF_CACHE_MAX:
            _GUARD_CACHE.clear()
        _GUARD_CACHE[ws_root] = (now, text)
    return text


def _system_context_blocks(existing: str, banner: str, brief: str, guard: str) -> List[str]:
    """Which workspace blocks a request is still missing, in injection order.

    Each block is skipped when its marker is already in the host's system
    prompt: the hooks put them there for hook-capable hosts, and a second
    copy costs tokens while teaching the agent that the text is noise."""
    blocks: List[str] = []
    if banner and "[TokenSafe Architecture" not in existing:
        blocks.append(banner)
    if brief and "[TokenSafe OUMV routing brief]" not in existing:
        blocks.append(brief)
    if guard and "[TokenSafe Anti-Stuck Guard" not in existing:
        blocks.append(guard)
    return blocks


def _workspace_brief_cached(ws_root: str) -> str:
    """The unified OUMV routing brief for a workspace, memoized for a minute.

    `build_workspace_brief` stats the tree (stack detection, permissions,
    memory/handoff files) and the proxy sits on the hot path of every
    request, so the brief is rebuilt on a TTL instead of per call. The text
    is deterministic for a given workspace, which is also what keeps the
    system prompt — and the KV-cache prefix — stable across turns."""
    now = time.time()
    with _CACHE_LOCK:
        entry = _BRIEF_CACHE.get(ws_root)
    if entry is not None and (now - entry[0]) < fget("_BRIEF_CACHE_TTL_S", _BRIEF_CACHE_TTL_S):
        return entry[1]
    try:
        from tokensafe.session_brief import build_workspace_brief

        text = build_workspace_brief(ws_root, include_live=False)
    except Exception:
        text = ""
    with _CACHE_LOCK:
        if len(_BRIEF_CACHE) >= _BRIEF_CACHE_MAX:
            _BRIEF_CACHE.clear()
        _BRIEF_CACHE[ws_root] = (now, text)
    return text


_DEBUG_BODY_ENV = "TOKENSAFE_PROXY_DEBUG_BODY"


def _debug_body_enabled() -> bool:
    """Raw request-body previews in proxy.log are strictly opt-in."""
    return str(os.environ.get(_DEBUG_BODY_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def _payload_shape_summary(payload: Any) -> str:
    """Structural metadata of a request body, never its text.

    model, message count, per-message role and content block types, total
    serialized bytes, top-level keys and max_tokens: enough to diagnose an
    upstream 400 (shape, size, ordering) without writing prompts, tool inputs
    or tool results to a plain-text log."""
    if not isinstance(payload, dict):
        return f"type={type(payload).__name__}"
    try:
        body_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except Exception:
        body_bytes = -1
    messages = payload.get("messages")
    messages = messages if isinstance(messages, list) else []
    shapes: List[str] = []
    for msg in messages[:40]:
        if not isinstance(msg, dict):
            shapes.append(type(msg).__name__)
            continue
        role = str(msg.get("role") or "?")[:16]
        content = msg.get("content")
        if isinstance(content, list):
            kinds = [
                str(b.get("type") or "?")[:24] if isinstance(b, dict) else type(b).__name__
                for b in content[:12]
            ]
            if len(content) > 12:
                kinds.append(f"+{len(content) - 12}")
            shapes.append(f"{role}[{','.join(kinds)}]")
        elif isinstance(content, str):
            shapes.append(f"{role}[text]")
        else:
            shapes.append(f"{role}[{type(content).__name__}]")
        if msg.get("tool_calls"):
            shapes[-1] += f"+tool_calls:{len(msg.get('tool_calls') or [])}"
    if len(messages) > 40:
        shapes.append(f"...+{len(messages) - 40}")
    keys = ",".join(sorted(str(k) for k in payload.keys()))
    tools = payload.get("tools")
    n_tools = len(tools) if isinstance(tools, list) else 0
    return (
        f"model={str(payload.get('model') or '')[:80]!r} msgs={len(messages)} "
        f"roles={' '.join(shapes)} bytes={body_bytes} tools={n_tools} "
        f"max_tokens={payload.get('max_tokens', payload.get('max_completion_tokens'))!r} keys={keys}"
    )


def _debug_payload_line(label: str, payload: Any, preview_chars: int = 1200) -> str:
    """One proxy.log line describing a rejected payload.

    Default: structural metadata only. With TOKENSAFE_PROXY_DEBUG_BODY=1 a
    raw body preview is appended, secrets redacted first."""
    line = f"[TokenSafe][debug] {label} payload shape: {_payload_shape_summary(payload)}"
    if _debug_body_enabled():
        try:
            raw = json.dumps(payload, ensure_ascii=False)
        except Exception:
            raw = repr(payload)
        redacted = SecretRedactor.redact_text(raw)[0]
        line += f" body[:{preview_chars}]={redacted[:preview_chars]}"
    return line + "\n"


_UPSTREAM_KEY_TAIL_RE = re.compile(r"\*{2,}[A-Za-z0-9_-]{2,}")


def _upstream_error_preview(err_body: bytes, limit: int = 400) -> str:
    """Upstream error text safe for proxy.log.

    Secrets are redacted; provider key hints like "Your api key: ****robe is
    invalid" are masked too — the tail is not a credential, but nothing in a
    plain-text log needs it next to the provider error."""
    text = SecretRedactor.redact_text(err_body[:limit].decode("utf-8", "replace"))[0]
    return _UPSTREAM_KEY_TAIL_RE.sub("****[REDACTED]", text)


_PROXY_AUDIT_LOCK = threading.Lock()


_PROXY_AUDIT_MAX_BYTES = 5 * 1024 * 1024


_PROXY_AUDIT_BACKUPS = 2


def _rotate_audit_file(path: str) -> None:
    try:
        if os.path.exists(path) and os.path.getsize(path) > _PROXY_AUDIT_MAX_BYTES:
            for idx in range(_PROXY_AUDIT_BACKUPS - 1, 0, -1):
                src = f"{path}.{idx}"
                if os.path.exists(src):
                    os.replace(src, f"{path}.{idx + 1}")
            os.replace(path, f"{path}.1")
    except OSError:
        pass


def _extract_wire_system_text(payload: Dict[str, Any]) -> str:
    sys_val = payload.get("system")
    if isinstance(sys_val, str):
        return sys_val
    if isinstance(sys_val, list):
        return "\n".join(str(b.get("text") or "") for b in sys_val if isinstance(b, dict))
    msgs = payload.get("messages")
    if isinstance(msgs, list):
        parts = []
        for m in msgs:
            if isinstance(m, dict) and m.get("role") in ("system", "developer"):
                c = m.get("content")
                if isinstance(c, str):
                    parts.append(c)
                elif isinstance(c, list):
                    parts.extend(str(b.get("text") or "") for b in c if isinstance(b, dict) and isinstance(b.get("text"), str))
        return "\n".join(parts)
    return ""


def _extract_wire_tail_user_text(payload: Dict[str, Any]) -> str:
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return ""
    for m in reversed(msgs):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            parts = [
                str(b.get("text") or "")
                for b in c
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            ]
            if parts:
                return "\n".join(parts)
    return ""


def _record_proxy_audit(
    session_id: str,
    model: str,
    provider: str,
    upstream_url: str,
    payload: Dict[str, Any],
    mutation_kinds: List[str],
    extra_metrics: Optional[Dict[str, Any]] = None,
) -> None:
    """Append an outbound wire audit record (sizes, hashes, mutations) to proxy_audit.jsonl.

    TOKENSAFE_PROXY_AUDIT=full also keeps the secret-redacted system prompt and
    last user message, which `tokensafe injection-check` needs to search what the
    proxy sent upstream. Redaction catches secrets, not private text, so the
    words themselves are never stored by default.
    """
    audit_mode = str(os.environ.get("TOKENSAFE_PROXY_AUDIT", "1")).strip().lower()
    if audit_mode in ("0", "false", "no", "off"):
        return
    keep_text = audit_mode == "full"
    explicit_path = os.environ.get("TOKENSAFE_PROXY_AUDIT_PATH", "").strip()
    if os.environ.get("TOKENSAFE_TESTS") == "1" and not explicit_path and not os.environ.get("TOKENSAFE_DATA_DIR"):
        return
    try:
        import hashlib
        from datetime import datetime, timezone

        path = explicit_path or os.path.join(fget("resolve_data_dir", resolve_data_dir)(), "proxy_audit.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            max_chars = max(512, int(os.environ.get("TOKENSAFE_PROXY_AUDIT_MAX_CHARS", "16384")))
        except ValueError:
            max_chars = 16384

        sys_raw = _extract_wire_system_text(payload)
        user_raw = _extract_wire_tail_user_text(payload)
        sys_redacted = SecretRedactor.redact_text(sys_raw)[0] if keep_text and sys_raw else ""
        user_redacted = SecretRedactor.redact_text(user_raw)[0] if keep_text and user_raw else ""
        parsed_url = urllib.parse.urlsplit(upstream_url or "")
        tools_list = payload.get("tools") if isinstance(payload.get("tools"), list) else []
        wire_tools_bytes = len(json.dumps(tools_list, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) if tools_list else 0
        wire_body_bytes = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "session_id": str(session_id or ""),
            "model": str(model or ""),
            "provider": str(provider or ""),
            "upstream": f"{parsed_url.netloc}{parsed_url.path}",
            "mutation_kinds": list(mutation_kinds or []),
            "msg_count": len(payload.get("messages") or []) if isinstance(payload.get("messages"), list) else 0,
            "wire_body_bytes": wire_body_bytes,
            "wire_tools_bytes": wire_tools_bytes,
            "wire_tools_count": len(tools_list),
            "system_sha256": hashlib.sha256(sys_raw.encode("utf-8", errors="replace")).hexdigest()[:16] if sys_raw else "",
            "tail_user_sha256": hashlib.sha256(user_raw.encode("utf-8", errors="replace")).hexdigest()[:16] if user_raw else "",
        }
        if keep_text:
            entry["system"] = sys_redacted[:max_chars]
            entry["tail_user"] = user_redacted[:max_chars]
        if isinstance(extra_metrics, dict):
            entry.update(extra_metrics)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with _PROXY_AUDIT_LOCK:
            _rotate_audit_file(path)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.redaction', _ts_exc)


def _record_proxy_usage_audit(
    session_id: str,
    model: str,
    provider: str,
    prompt_tokens: int,
    cache_hit_tokens: int,
    output_tokens: int,
) -> None:
    """Append a lightweight post-response usage record to proxy_audit.jsonl."""
    if str(os.environ.get("TOKENSAFE_PROXY_AUDIT", "1")).strip().lower() in ("0", "false", "no", "off"):
        return
    explicit_path = os.environ.get("TOKENSAFE_PROXY_AUDIT_PATH", "").strip()
    if os.environ.get("TOKENSAFE_TESTS") == "1" and not explicit_path and not os.environ.get("TOKENSAFE_DATA_DIR"):
        return
    try:
        from datetime import datetime, timezone
        audit_path = explicit_path or os.path.join(fget("resolve_data_dir", resolve_data_dir)(), "proxy_audit.jsonl")
        path = os.path.join(os.path.dirname(audit_path), "proxy_usage.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pct = round(100.0 * cache_hit_tokens / prompt_tokens, 1) if prompt_tokens > 0 else 0.0
        line = json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "kind": "usage_obs",
            "session_id": str(session_id or ""),
            "model": str(model or ""),
            "provider": str(provider or ""),
            "prompt_tokens": int(prompt_tokens or 0),
            "cache_hit_tokens": int(cache_hit_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "cache_hit_pct": pct,
        }, ensure_ascii=False) + "\n"
        with _PROXY_AUDIT_LOCK:
            _rotate_audit_file(path)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.redaction', _ts_exc)


def _key_fingerprint(api_key: str) -> str:
    """Stable fingerprint of a client API key (never store the key itself)."""
    import hashlib
    return hashlib.sha256((api_key or "").strip().encode("utf-8")).hexdigest()[:16]


_SESSION_HEADERS = (
    "x-session-id",
    "x-claude-code-session-id",
    "x-codex-session-id",
    "x-tokensafe-session",
)


def _session_id_for_request(headers, payload: Dict[str, Any], key_fp: str, model: str) -> str:
    """Best-effort session id for a proxied request.

    Every event the proxy recorded landed under the literal "proxy_session",
    so two conversations from two agents (or two ZCode windows) were the same
    session in the dashboard, in the staging store and in the ledger. Prefer
    what the client says; otherwise group by a stable hash of key + model +
    the first user turn, so consecutive turns of one conversation share an id
    instead of collapsing into one bucket.
    """
    for name in _SESSION_HEADERS:
        try:
            value = str(headers.get(name) or "").strip()
        except Exception:
            value = ""
        if value:
            return value[:64]
    metadata = payload.get("metadata") if isinstance(payload, dict) else None
    if metadata is None and isinstance(payload, dict):
        # An Anthropic request keeps the fields chat has no place for here.
        metadata = (payload.get("_tokensafe_anthropic_extra") or {}).get("metadata")
    if isinstance(metadata, dict):
        user_id = str(metadata.get("user_id") or "").strip()
        if len(user_id) > 64:
            # Claude Code puts the session at the end of a long id; cutting it off
            # made one session of every conversation of that account.
            import hashlib
            return f"{user_id[:47]}-{hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:16]}"
        if user_id:
            return user_id
    seed = ""
    for msg in (payload.get("messages") or []) if isinstance(payload, dict) else []:
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            # Without `cache_control`: clients move that marker between turns.
            seed = content if isinstance(content, str) else json.dumps([
                {k: v for k, v in block.items() if k != "cache_control"} if isinstance(block, dict) else block
                for block in content or []
            ], ensure_ascii=False, sort_keys=True, default=str)
            break
    import hashlib
    digest = hashlib.sha256(
        f"{key_fp}|{model}|{seed[:400]}".encode("utf-8")
    ).hexdigest()[:12]
    return f"proxy-{digest}"


_JSON_FILE_CACHE: Dict[str, Tuple[Tuple[int, int, int, int], Any]] = {}


_JSON_FILE_CACHE_LOCK = threading.Lock()


_JSON_PARSE_FAILED = object()


def _load_json_file_cached(path: str) -> Any:
    """Parsed JSON content of `path`, or None when the file is missing or invalid.

    The parse is cached per path and keyed by the file's (device, inode,
    mtime_ns, size) stamp, so an unchanged file is stat'ed but not re-read;
    any write or atomic replace changes the stamp and forces a re-parse.
    Returns a deep copy: callers may mutate the result freely."""
    import copy

    try:
        st = os.stat(path)
    except OSError:
        with _JSON_FILE_CACHE_LOCK:
            _JSON_FILE_CACHE.pop(path, None)
        return None
    stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    with _JSON_FILE_CACHE_LOCK:
        entry = _JSON_FILE_CACHE.get(path)
    if entry is not None and entry[0] == stamp:
        data = entry[1]
    else:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = fget("json", json).load(f)
        except Exception:
            data = _JSON_PARSE_FAILED
        with _JSON_FILE_CACHE_LOCK:
            _JSON_FILE_CACHE[path] = (stamp, data)
    if data is _JSON_PARSE_FAILED:
        return None
    return copy.deepcopy(data)


def _load_proxy_config() -> Dict[str, Any]:
    """The data dir's config.json (provider keys), cached by file stamp."""
    data = _load_json_file_cached(os.path.join(fget("resolve_data_dir", resolve_data_dir)(), "config.json"))
    return data if isinstance(data, dict) else {}


_SHARED_TRACKER_LOCK = threading.Lock()


_SHARED_TRACKER: Optional[Tuple[Tuple[Any, ...], Any]] = None


def _shared_metrics_tracker() -> Any:
    """One MetricsTracker reused across proxy requests, created lazily.

    Keyed by everything fget("MetricsTracker", MetricsTracker)() reads at construction (the database
    path from TOKENSAFE_DB_PATH or the data dir, and the retention env), so a
    changed data dir or env yields a fresh tracker exactly as before. The
    tracker has no per-request state; request threads are worker threads, so
    each call opens and closes its own connection (see MetricsTracker)."""
    global _SHARED_TRACKER
    db_path = os.environ.get("TOKENSAFE_DB_PATH", os.path.join(fget("resolve_data_dir", resolve_data_dir)(), "metrics.db"))
    key = (
        fget("MetricsTracker", MetricsTracker),
        os.path.abspath(db_path),
        os.environ.get("TOKENSAFE_RETENTION_DAYS", "30"),
        os.environ.get("TOKENSAFE_MAX_EVENTS", "5000"),
    )
    with _SHARED_TRACKER_LOCK:
        entry = fget("_SHARED_TRACKER", _SHARED_TRACKER)
        if entry is not None and entry[0] == key:
            tracker = entry[1]
        else:
            tracker = fget("MetricsTracker", MetricsTracker)()
            _SHARED_TRACKER = (key, tracker)
            fset("_SHARED_TRACKER", _SHARED_TRACKER)
            return tracker
    # A fresh tracker re-creates the schema when the database file was deleted
    # or emptied; keep that for the reused one (a stat-only no-op otherwise).
    try:
        tracker._init_db()
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.redaction', _ts_exc)
    return tracker


def _load_proxy_routes() -> Dict[str, Any]:
    """Per-agent upstream route table written by the installer
    (fingerprint -> {upstream_url, label}). Checked per request so routes
    added by `tokensafe proxy on` are picked up without a daemon restart; the
    parse is cached until the file's stamp changes."""
    try:
        data = _load_json_file_cached(os.path.join(fget("resolve_data_dir", resolve_data_dir)(), "proxy_routes.json"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except Exception as _ts_exc:
        _ts_record_swallowed('proxy_pkg.redaction', _ts_exc)
    return {}


MODEL_ROUTES_KEY = "__models__"


def model_route(model: str) -> str:
    """Upstream for a model name, from the `__models__` map in the routes file.

    A custom provider in ZCode keeps its API key encrypted in
    `credentials.json`, so the installer cannot fingerprint it and cannot build
    a key route. The model name travels in the request body in clear text, and
    the client sends its own key: routing by model lets such a provider go
    through the proxy without TokenSafe ever seeing the secret.
    """
    name = str(model or "").strip()
    if not name:
        return ""
    routes = fget("_load_proxy_routes", _load_proxy_routes)()
    models = routes.get(MODEL_ROUTES_KEY)
    if isinstance(models, dict):
        upstream = models.get(name)
        if isinstance(upstream, str) and upstream.strip():
            return upstream.strip()
    return ""


def has_any_route() -> bool:
    """True when this proxy is wired for at least one key or model.

    The silent-misroute guard only applies to a wired proxy: a manual
    `tokensafe proxy` with its own config keys keeps the old default-upstream
    behaviour.
    """
    routes = fget("_load_proxy_routes", _load_proxy_routes)()
    if not routes:
        return False
    for key, value in routes.items():
        if key == MODEL_ROUTES_KEY:
            if isinstance(value, dict) and value:
                return True
            continue
        if isinstance(value, dict) and value.get("upstream_url"):
            return True
    return False


def unwrap_user_prompt(message: Any):
    """(text, setter) for a user message in either request shape.

    OpenAI keeps the prompt in `content` as a string; Anthropic sends a block
    list where the prompt is a `text` block among `tool_result` and synthetic
    `<system-reminder>` blocks. Returns ("", None) when there is no user text
    block to work on, so callers skip purely synthetic tool-result turns.
    """
    if not isinstance(message, dict):
        return "", None
    content = message.get("content")
    if isinstance(content, str):
        return content, lambda text: message.__setitem__("content", text)
    if isinstance(content, list):
        from tokensafe.injection_frame import extract_user_text

        index = next(
            (
                i
                for i, block in enumerate(content)
                if isinstance(block, dict)
                and block.get("type") == "text"
                and extract_user_text(str(block.get("text") or "")).strip()
            ),
            None,
        )
        if index is None:
            return "", None

        def _set(text: str) -> None:
            blocks = list(message.get("content") or [])
            block = dict(blocks[index])
            block["text"] = text
            blocks[index] = block
            message["content"] = blocks

        return str(content[index].get("text") or ""), _set
    return "", None


def prepend_system_context(payload: Dict[str, Any], messages: List[Any], build,
                           shape: str = "") -> bool:
    """Prepends text to the system prompt in either shape; True when it applied.

    `build(existing_text)` returns the blocks to prepend and is given whatever
    system text is already there, so a marker check keeps the call idempotent.
    OpenAI: `messages[0]` with role "system". Anthropic: a top-level `system`
    field, a string or a block list. Only the first shape used to be handled, so
    Claude Code and ZCode never received the workspace context at all.

    A request with no system prompt at all gets one: `shape="anthropic"` adds
    the top-level `system` field (an Anthropic `messages` list must never
    carry a system turn), everything else prepends a system message."""
    first = messages[0] if messages and isinstance(messages[0], dict) else {}
    if first.get("role") == "system" and isinstance(first.get("content"), str):
        blocks = build(first["content"])
        if blocks:
            first["content"] = "\n".join(blocks) + "\n" + first["content"]
        return True
    if first.get("role") == "system" and isinstance(first.get("content"), list):
        existing = "".join(str(b.get("text") or "") for b in first["content"] if isinstance(b, dict))
        blocks = build(existing)
        if blocks:
            first["content"] = [{"type": "text", "text": "\n".join(blocks)}] + first["content"]
        return True
    system = payload.get("system")
    if isinstance(system, str):
        blocks = build(system)
        if blocks:
            payload["system"] = "\n".join(blocks) + "\n" + system
        return True
    if isinstance(system, list):
        existing = "".join(str(b.get("text") or "") for b in system if isinstance(b, dict))
        blocks = build(existing)
        if blocks:
            payload["system"] = [{"type": "text", "text": "\n".join(blocks)}] + system
        return True
    blocks = build("")
    if not blocks:
        return False
    text = "\n".join(blocks)
    if shape == "anthropic":
        payload["system"] = text
    else:
        messages.insert(0, {"role": "system", "content": text})
    return True


def unrouted_reason(upstream_url: str, incoming_key: str, model: str) -> str:
    """Why this request must not be forwarded, or '' when it has a route.

    A wired proxy that cannot place a request used to fall back to
    DEFAULT_UPSTREAM (api.deepseek.com) and answer an opaque 400: another
    provider's key and model sent to an unrelated account, silently. Saying so
    is the only safe behaviour; TOKENSAFE_ALLOW_UNROUTED=1 restores the fallback
    for a manual proxy.
    """
    if upstream_url or not has_any_route() or _allow_unrouted():
        return ""
    return (
        "TokenSafe proxy: no upstream route for this request "
        f"(model '{model or 'unknown'}', key {'present' if incoming_key else 'absent'}). "
        "Run `tokensafe proxy on` to wire this provider, or "
        f"`tokensafe proxy route add --model {model or '<model>'} --upstream <provider-base-url>`. "
        "Set TOKENSAFE_ALLOW_UNROUTED=1 to forward to the default upstream instead."
    )


def _allow_unrouted() -> bool:
    """Escape hatch for the silent-misroute guard (legacy manual proxy use)."""
    return str(os.environ.get("TOKENSAFE_ALLOW_UNROUTED", "")).strip().lower() in ("1", "true", "yes")


def _is_self_url(url: str) -> bool:
    """True when this upstream is the proxy itself.

    A route written by hand (or by an older version) can name the proxy's own
    address; forwarding to it recurses until the sockets run out, so such a
    route is treated as absent and the misroute guard answers instead.
    """
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    return host in _LOOPBACK_ORIGIN_HOSTS and port in _SELF_PORTS


UPSTREAM_HINT_HEADER = "x-tokensafe-upstream"


def _parse_ip_or_legacy(host: str):
    """Parse standard IPv4/IPv6 literals and legacy inet_aton forms (hex/octal/short)."""
    bare = host.split("%", 1)[0]
    try:
        return ipaddress.ip_address(bare)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(bare))
    except OSError:
        return None


def _is_blocked_upstream_ip(ip: Any, allow_local: bool) -> bool:
    addr = getattr(ip, "ipv4_mapped", None) or ip
    if addr.is_link_local or addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return True
    if not allow_local and (addr.is_loopback or addr.is_private):
        return True
    return False


def upstream_hint(headers: Any) -> str:
    """The upstream a host named for this request, or ''.

    ZCode plans (Start Plan, Coding Plan) are account providers: the app keeps
    their key encrypted and two plans serve the same model ids, so neither a key
    route nor a model route can tell them apart. The installer points the plan at
    the proxy and names its real base URL in this request header instead. Only
    an http(s) URL that is not the proxy itself is honoured; anything else is
    ignored and the route tables answer as before.
    """
    try:
        raw = str(headers.get(UPSTREAM_HINT_HEADER) or "").strip() if hasattr(headers, "get") else ""
    except Exception:
        raw = ""
    if not raw or "\n" in raw or "\r" in raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return ""
    if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname.strip().lower().rstrip(".")
    allow_local = os.environ.get("TOKENSAFE_ALLOW_LOCAL_UPSTREAM", "").strip().lower() in ("1", "true", "yes")
    if not allow_local and (host in ("localhost", "localhost.localdomain") or host.endswith(".localhost")):
        return ""
    ip = _parse_ip_or_legacy(host)
    if ip is not None:
        if _is_blocked_upstream_ip(ip, allow_local):
            return ""
    elif not allow_local:
        try:
            infos = socket.getaddrinfo(host, None)
            for info in infos:
                sock_addr = info[4][0] if info and len(info) > 4 and info[4] else ""
                res_ip = _parse_ip_or_legacy(str(sock_addr)) if sock_addr else None
                if res_ip is not None and _is_blocked_upstream_ip(res_ip, False):
                    return ""
        except OSError:
            pass
    if _is_self_url(raw):
        return ""
    return raw


def _apply_route_override(incoming_key: str, custom_url: str, model: str = "", hint: str = "") -> str:
    """Returns the upstream URL for this request, in order: the upstream the host
    named in `x-tokensafe-upstream`, installer-registered key route, explicit
    model route, TOKENSAFE_UPSTREAM_URL env, then the default provider resolution
    (the caller)."""
    if hint:
        return hint
    if incoming_key:
        route = fget("_load_proxy_routes", _load_proxy_routes)().get(_key_fingerprint(incoming_key))
        if isinstance(route, dict) and route.get("upstream_url"):
            upstream = str(route["upstream_url"])
            if not _is_self_url(upstream):
                return upstream
    by_model = model_route(model)
    if by_model and not _is_self_url(by_model):
        return by_model
    # TOKENSAFE_UPSTREAM_URL is hand-written and used to bypass the self-route
    # guard, so a value naming the proxy looped until the sockets ran out.
    return "" if _is_self_url(custom_url) else custom_url

