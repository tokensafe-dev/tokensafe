#!/usr/bin/env python3
"""
Antigravity Lifecycle Hook: PreToolUse
1. Loop Guard: Detects identical repeated tool calls and triggers force_ask
2. Output Guard: Blocks write_file on existing large files, enforcing surgical edit_file
3. AST Skeletonizer & Line Slicer: Protects read_file operations
4. Command Sanitizer: Cleans up git diff, git log, pytest, find, grep
5. Records all savings in SQLite
"""

import sys
import os
import json

HOOK_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(HOOK_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.loop_detector import LoopDetector
from tokensafe.metrics import MetricsTracker
from tokensafe.tokenizer import count_tokens
from tokensafe.license_manager import LicenseManager
from tokensafe.adapter_core import guard_write


def _trigger_bg_sync():
    try:
        from tokensafe.telemetry_sync import TelemetrySync
        TelemetrySync.sync_background(throttle_seconds=20.0)
    except Exception:
        pass


def _resolve_hook_path(raw_path: str, hook_cwd: str) -> str:
    if not raw_path:
        return ""
    if os.path.isabs(raw_path):
        return raw_path
    return os.path.abspath(os.path.join(hook_cwd, raw_path))


def _read_image_reads_state(state_path: str) -> dict:
    try:
        with open(state_path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
            return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _note_native_edit_count(path: str, session_id: str = "") -> int:
    """Increment and return how many times native edit_file touched `path` this session."""
    if not path or not session_id:
        return 0
    try:
        from contextlib import ExitStack
        from tokensafe.atomic_io import write_text_atomic
        from tokensafe.bounded_flock import lock_file as _lf_lock, unlock_file as _lf_unlock
        from tokensafe.paths import resolve_data_dir

        state_path = os.path.join(resolve_data_dir(), "native_edits.json")
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        with ExitStack() as stack:
            lock_fh = stack.enter_context(open(state_path + ".lock", "a+b"))
            _lk = _lf_lock(lock_fh, 1.0)
            if _lk:
                stack.callback(_lf_unlock, lock_fh, _lk)
            try:
                with open(state_path, "r", encoding="utf-8") as fh:
                    state = json.load(fh)
                if not isinstance(state, dict):
                    state = {}
            except (OSError, ValueError):
                state = {}
            key = f"{session_id}::{os.path.realpath(path)}"
            count = int(state.get(key) or 0) + 1
            state[key] = count
            if len(state) > 500:
                state = dict(list(state.items())[-500:])
            write_text_atomic(state_path, json.dumps(state), fsync=False)
            return count
    except Exception:
        return 0


def _image_read_policy(path: str, session_id: str = "", return_reread: bool = False) -> tuple:
    """Adaptive edge policy: re-reads -> 512, duplicate pixels -> 384, ramp 1024->768->512."""
    env_override = os.environ.get("TOKENSAFE_IMAGE_MAX_EDGE", "").strip()
    if env_override:
        try:
            return max(256, int(env_override)), None
        except ValueError:
            pass
    try:
        import hashlib as _hashlib
        from contextlib import ExitStack
        from tokensafe.atomic_io import write_text_atomic
        from tokensafe.paths import resolve_data_dir

        sha16 = ""
        try:
            fsize = os.path.getsize(path) if os.path.isfile(path) else 0
            if 128 <= fsize <= 20_000_000:
                h = _hashlib.sha256()
                with open(path, "rb") as imf:
                    while (chunk := imf.read(65536)):
                        h.update(chunk)
                sha16 = h.hexdigest()[:16]
        except OSError:
            sha16 = ""

        state_path = os.path.join(resolve_data_dir(), "image_reads.json")
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        lock_path = state_path + ".lock"
        with ExitStack() as stack:
            from tokensafe.bounded_flock import lock_file as _lf_lock, unlock_file as _lf_unlock
            lock_fh = stack.enter_context(open(lock_path, "a+b"))
            _lk = _lf_lock(lock_fh, 2.0)
            if _lk:
                stack.callback(_lf_unlock, lock_fh, _lk)
            state = _read_image_reads_state(state_path)
            key = f"{session_id}::{os.path.realpath(path)}"
            count = int(state.get(key) or 0)
            total_key = f"{session_id}::__total__"
            hashes_key = f"{session_id}::__hashes__"
            hashes = state.get(hashes_key)
            if not isinstance(hashes, dict):
                hashes = {}
            dup_name = None
            if sha16 and sha16 in hashes:
                dup_name = str(hashes[sha16])
            if count == 0:
                total = int(state.get(total_key) or 0) + 1
                state[total_key] = total
            else:
                total = int(state.get(total_key) or 1)
            if sha16:
                hashes[sha16] = os.path.basename(path)
                if len(hashes) > 100:
                    hashes = dict(list(hashes.items())[-100:])
                state[hashes_key] = hashes
            state[key] = count + 1
            if len(state) > 500:
                saved_meta = {k: state[k] for k in (total_key, hashes_key) if k in state}
                state = dict(list(state.items())[-500:])
                state.update(saved_meta)
            write_text_atomic(state_path, json.dumps(state), fsync=False)
            if dup_name:
                return (384, dup_name, True) if return_reread else (384, dup_name)
            if count > 0:
                return (512, None, True) if return_reread else (512, None)
            if total <= 2:
                return (1024, None, False) if return_reread else (1024, None)
            if total <= 6:
                return (768, None, False) if return_reread else (768, None)
            return (512, None, False) if return_reread else (512, None)
    except Exception:
        return (1024, None, False) if return_reread else (1024, None)


def _image_read_edge(path: str, session_id: str = "") -> int:
    """First read keeps the original (<=1024px); re-reads use 512px."""
    edge, _dup = _image_read_policy(path, session_id=session_id)
    return edge


def _handle(payload: dict) -> dict:
    # If invoked by ZCode / Claude Code (tool_name + tool_input without Antigravity toolCall),
    # route through the CC/ZCode PreToolUse evaluator so we return {} / hookSpecificOutput
    # instead of {"decision": "allow"} (which causes hook.run.failed in ZCode).
    if not isinstance(payload.get("toolCall"), dict) and payload.get("tool_name"):
        try:
            from tokensafe.host_session import record_tool_call
            record_tool_call(
                str(payload.get("session_id") or payload.get("conversationId") or payload.get("conversation_id") or ""),
                str(payload.get("cwd") or ""),
                str(payload.get("agent") or "zcode"),
                str(payload.get("tool_name") or ""),
                payload.get("tool_input") or {},
            )
        except Exception:
            pass
        from tokensafe.adapter_core import evaluate_cc_pre_tool_use
        return evaluate_cc_pre_tool_use(payload, agent=str(payload.get("agent") or "zcode"))

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        tool_call = {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args")
    if not isinstance(args, dict):
        args = {}
    from tokensafe.adapter_core import canonical_tool_name
    canon_tool = canonical_tool_name(tool_name)
    conversation_id = str(payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id") or "default_session")
    last_user_input = str(payload.get("lastUserInput") or "")
    # Working directory of the tool call: lets CommandSanitizer peek at
    # package.json and Guard audit git staging in the user's repo (never plugin CWD).
    workspace_paths = [str(w) for w in payload["workspacePaths"] if str(w).strip()] if isinstance(payload.get("workspacePaths"), list) else []
    explicit_cwd = str(payload.get("cwd") or "").strip()
    try:
        from tokensafe.paths import pick_workspace_root
        hook_cwd = pick_workspace_root(workspace_paths, explicit_cwd)
    except Exception:
        hook_cwd = explicit_cwd or (workspace_paths[0] if workspace_paths else "") or os.getcwd()
    # The MCP server cannot see conversationId; this marker (tool + args) is
    # what binds the tool's savings to this window's conversation.
    try:
        from tokensafe.host_session import record_tool_call
        record_tool_call(conversation_id, hook_cwd, "antigravity", tool_name, args)
    except Exception:
        pass
    try:
        from tokensafe.paths import save_active_workspace
        if workspace_paths:
            save_active_workspace(workspace_paths[0])
        elif explicit_cwd and any(
            os.path.exists(os.path.join(explicit_cwd, m))
            for m in (".git", "package.json", "pyproject.toml", "go.mod", "Cargo.toml", "requirements.txt")
        ):
            save_active_workspace(explicit_cwd)
    except Exception:
        pass

    # 1. Loop Detector Guard (Applies to all tools; one JSON file, cheap)
    is_loop, repeat_count, loop_msg = LoopDetector.check_loop(conversation_id, tool_name, args)
    if is_loop:
        tracker = MetricsTracker()
        try:
            from tokensafe.mistakes import MistakesLedger
            MistakesLedger.record_from_loop(tool_name, args, repeat_count, project_root=hook_cwd)
        except Exception:
            pass
        tracker.record_event(
            session_id=conversation_id,
            event_type="LOOP_GUARD",
            original_tokens=5000,
            optimized_tokens=100,
            details={"tool": tool_name, "repeats": repeat_count}
        )
        _trigger_bg_sync()
        return {"decision": "force_ask", "reason": loop_msg}

    response: dict = {"decision": "allow"}

    # Native search tools (grep_search/Grep) never reach the guarded read/write
    # set below; strict MCP enforcement redirects them to scoped_search before
    # the fast-path allow.
    if canon_tool == "search":
        from tokensafe.protocol_enforcement import search_verdict
        verdict = search_verdict(tool_name, args, workspace=hook_cwd,
                                 session_id=conversation_id)
        if verdict["decision"] == "deny":
            _trigger_bg_sync()
            return {"decision": "deny", "reason": verdict["reason"]}
        return response

    # Search/list/other tools only ever answer "allow"; quota checks and event
    # recording are skipped for them. The guarded set is read/write/edit/bash.
    if canon_tool not in ("read", "write", "edit", "bash", "batch_edit"):
        return response

    if canon_tool == "batch_edit":
        from tokensafe.adapter_core import guard_batch_payload
        from tokensafe.protocol_enforcement import multi_edit_verdict
        verdict = guard_batch_payload(args, "antigravity", conversation_id)
        if verdict["decision"] == "deny":
            return {"decision": "deny", "reason": verdict["reason"]}
        # multi_replace_file_content is a multi-file raw edit; strict mode
        # redirects it to apply_edits. Best-effort security scan of the
        # replacement strings covers the payload shape guard_batch_payload
        # does not parse.
        try:
            from tokensafe.adapter_core import guard_file_content
            chunks = []

            def _collect_str_values(val, out):
                if isinstance(val, str):
                    out.append(val)
                elif isinstance(val, list):
                    for item in val:
                        _collect_str_values(item, out)

            def _walk_chunks(node, out):
                if isinstance(node, dict):
                    for key, value in node.items():
                        if key.lower() in ("replacement", "new_string", "new_str",
                                           "content", "file_text", "replacementtext"):
                            _collect_str_values(value, out)
                        else:
                            _walk_chunks(value, out)
                elif isinstance(node, list):
                    for item in node:
                        _walk_chunks(item, out)

            per_file_entries: list[tuple[str, str]] = []
            raw_edits = args.get("edits")
            if isinstance(raw_edits, list):
                for entry in raw_edits:
                    if not isinstance(entry, dict):
                        continue
                    ep = str(entry.get("path") or entry.get("Path") or entry.get("file_path") or entry.get("FilePath") or "")
                    if not ep:
                        continue
                    echunks: list[str] = []
                    _walk_chunks(entry, echunks)
                    per_file_entries.append((ep, "\n".join(echunks)))
            if per_file_entries:
                for ep, etxt in per_file_entries:
                    sec = guard_file_content(ep, etxt, "antigravity", conversation_id)
                    if sec["decision"] == "deny":
                        return {"decision": "deny", "reason": sec["reason"]}
            else:
                _walk_chunks(args, chunks)
                raw_path = str(args.get("Path") or args.get("path") or "")
                sec = guard_file_content(raw_path, "\n".join(chunks), "antigravity", conversation_id)
                if sec["decision"] == "deny":
                    return {"decision": "deny", "reason": sec["reason"]}
        except Exception:
            pass
        batch = multi_edit_verdict(tool_name, args, workspace=hook_cwd,
                                   session_id=conversation_id)
        if batch["decision"] == "deny":
            _trigger_bg_sync()
            return {"decision": "deny", "reason": batch["reason"]}
        return response

    # 1.4 Native edit redirect: in strict mode Edit/edit_file go through
    #     tokensafe:apply_edits, which verifies the edit in the same call.
    if canon_tool == "edit":
        from tokensafe.protocol_enforcement import native_edit_verdict
        enforcement = native_edit_verdict(tool_name, args, workspace=hook_cwd,
                                          session_id=conversation_id)
        if enforcement["decision"] == "deny":
            _trigger_bg_sync()
            return {"decision": "deny", "reason": enforcement["reason"]}
        _ne_path = _resolve_hook_path(
            str(args.get("Path") or args.get("TargetFile") or args.get("path") or args.get("file_path") or ""),
            hook_cwd,
        )
        _ne_count = _note_native_edit_count(_ne_path, conversation_id)
        if _ne_count in (3, 6, 10) or (_ne_count >= 15 and _ne_count % 5 == 0):
            _prev_r = str(response.get("reason") or "")
            _ne_note = (
                f"TokenSafe: edit #{_ne_count} to {os.path.basename(_ne_path)} via native {tool_name} — "
                "batch subsequent edits into one tokensafe:apply_edits call."
            )
            response["reason"] = f"{_prev_r} | {_ne_note}" if _prev_r else _ne_note
            try:
                from tokensafe.protocol_enforcement import queue_pending_advisory
                queue_pending_advisory(conversation_id, _ne_note)
            except Exception:
                pass

    tracker = MetricsTracker()
    quota = LicenseManager.check_quota(tracker)
    is_quota_exceeded = bool(quota.get("is_quota_exceeded", False))

    # 1.5 Stale-file edit guard: when the target changed on disk since the
    #     model last saw it (build output, linters, another session), the edit
    #     either corrupts content or fails and forces a costly full re-read.
    #     Surface it BEFORE the edit lands — force_ask, never deny.
    #     Kill switch: TOKENSAFE_STALE_GUARD=0.
    if canon_tool == "edit":
        try:
            from tokensafe.file_state import FileState
            if FileState.guard_enabled():
                raw_path = str(args.get("Path") or args.get("TargetFile") or args.get("path") or args.get("file_path") or "")
                stale = FileState.check_stale(_resolve_hook_path(raw_path, hook_cwd)) if raw_path else None
                if stale:
                    tracker.record_event(
                        session_id=conversation_id,
                        event_type="STALE_EDIT_ASK",
                        original_tokens=FileState.estimate_reread_tokens(_resolve_hook_path(raw_path, hook_cwd)),
                        optimized_tokens=0,
                        details={
                            "tool": tool_name,
                            "target_file": os.path.basename(raw_path),
                            "age_s": stale.get("age_s", 0),
                        },
                        measurement="estimated",
                    )
                    _trigger_bg_sync()
                    return {
                        "decision": "force_ask",
                        "reason": (
                            f"[TokenSafe] {os.path.basename(raw_path)} changed on disk since it was last read "
                            f"(external edit: build/linter/another session?). Your edit may target outdated content. "
                            f"Verify the current file state (read_file the target region) before re-applying the edit."
                        ),
                    }
        except Exception:
            pass

    # 1.6 Edit-rewrite guard: an Edit that re-emits most of a file costs the
    #     same as a wholesale Write. Ask, never deny. Kill switch:
    #     TOKENSAFE_EDIT_REWRITE_GUARD=0.
    if canon_tool == "edit":
        try:
            from tokensafe.adapter_core import guard_edit_rewrite
            raw_path = str(args.get("Path") or args.get("TargetFile") or args.get("path") or args.get("file_path") or "")
            verdict = guard_edit_rewrite(_resolve_hook_path(raw_path, hook_cwd), args, "antigravity", conversation_id)
            if verdict["decision"] == "ask":
                _trigger_bg_sync()
                return {"decision": "force_ask", "reason": verdict["reason"]}
        except Exception:
            pass

    # 2. TokenSafe Guard: Inspect file writes and edits for security violations
    if canon_tool in ("write", "edit"):
        from tokensafe.guard import TokenSafeGuard
        from tokensafe.adapter_core import extract_write_content
        raw_path = str(args.get("Path") or args.get("TargetFile") or args.get("path") or args.get("file_path") or "")
        path = _resolve_hook_path(raw_path, hook_cwd)
        code_to_check = (
            (args.get("Content") or args.get("content") or "")
            if canon_tool == "write"
            else (extract_write_content(tool_name, args) or "")
        )
        guard_res = TokenSafeGuard.inspect_file_write(path, code_to_check)
        if guard_res.blocked:
            tracker.record_event(
                session_id=conversation_id,
                event_type=f"GUARD_{guard_res.check_name}",
                original_tokens=count_tokens(code_to_check),
                optimized_tokens=0,
                details={
                    "tool": tool_name,
                    "target_file": os.path.basename(path) if path else "unknown",
                    "reason": guard_res.reason
                }
            )
            _trigger_bg_sync()
            return {"decision": "deny", "reason": f"🛡️ TokenSafe Guard: {guard_res.reason}"}

        # Anti-Stuck hybrid escalation check
        try:
            from tokensafe.mistakes import MistakesLedger
            is_blocked, m_reason = MistakesLedger.should_force_ask(path or raw_path, action_type="edit_file", project_root=hook_cwd)
            if is_blocked:
                return {"decision": "force_ask", "reason": f"[TokenSafe Anti-Stuck Guard] {m_reason}"}
            elif m_reason:
                response["reason"] = m_reason
        except Exception:
            pass

    # 3. Output Guard (shared guard_write, v5.8.0 policy): meter a wholesale
    #    overwrite and let it through; deny/ask only under TOKENSAFE_OUTPUT_GUARD=enforce.
    if canon_tool == "write":
        from tokensafe.protocol_enforcement import native_write_verdict
        enforcement = native_write_verdict(tool_name, args, workspace=hook_cwd,
                                           session_id=conversation_id)
        if enforcement["decision"] == "deny":
            _trigger_bg_sync()
            return {"decision": "deny", "reason": enforcement["reason"]}
        raw_path = str(args.get("Path") or args.get("path") or args.get("file_path") or "")
        path = _resolve_hook_path(raw_path, hook_cwd)
        content = args.get("Content") or args.get("content") or ""
        is_append = args.get("Append", args.get("append", False))
        verdict = guard_write(path, str(content or ""), bool(is_append), "antigravity", conversation_id)
        if verdict["decision"] in ("deny", "ask"):
            _trigger_bg_sync()
            _dec = "force_ask" if verdict["decision"] == "ask" else verdict["decision"]
            return {"decision": _dec, "reason": verdict["reason"]}
        if int(verdict.get("overspend_tokens") or 0) >= 1000 or (int(verdict.get("content_tokens") or 0) >= 4000 and path and os.path.isfile(path)):
            try:
                from tokensafe.protocol_enforcement import queue_pending_advisory
                queue_pending_advisory(
                    conversation_id,
                    f"Large overwrite of {os.path.basename(path)} (~{int(verdict.get('content_tokens') or 0):,} output tok; "
                    f"~{int(verdict.get('overspend_tokens') or 0):,} avoidable) — prefer apply_edits hunks.",
                )
            except Exception:
                pass

    # 3. read_file Optimization (AST Windowing & Skeletonization).
    #    'view_file' and 'Read' route through the same optimization pipeline.
    elif canon_tool == "read":
        from tokensafe.slicer import ToolSlicer
        from tokensafe.skeletonizer import Skeletonizer
        from tokensafe.protocol_enforcement import read_verdict
        # Strict MCP enforcement: an unbounded read of a large code file is
        # denied before any slicing work; bound reads and small files pass.
        enforcement = read_verdict(args, cwd=hook_cwd, workspace=hook_cwd,
                                   session_id=conversation_id, tool=tool_name)
        if enforcement["decision"] == "deny":
            _trigger_bg_sync()
            return {"decision": "deny", "reason": enforcement["reason"]}
        # Advise mode: the advisory was dropped here, so a native read_file of a
        # large code file never learned about smart_read_file (7 995 read_file
        # calls vs 577 smart_read_file across 144 Antigravity sessions). It is
        # attached below whenever the read passes through unsliced.
        read_advisory = str(enforcement.get("advisory") or "")

        def _read_done():
            # Every exit of the read branch (sliced, skeleton, dedupe, pass-through)
            # carries the advise-mode redirect to smart_read_file exactly once.
            if read_advisory:
                prev = str(response.get("reason") or "")
                if read_advisory not in prev:
                    response["reason"] = f"{prev}\n{read_advisory}" if prev else read_advisory
            return response

        raw_path = str(args.get("Path") or args.get("path") or args.get("FilePath") or args.get("file_path") or "")
        path = _resolve_hook_path(raw_path, hook_cwd)
        start_line = args.get("StartLine")
        if start_line is None:
            start_line = args.get("startLine")
        end_line = args.get("EndLine")
        if end_line is None:
            end_line = args.get("endLine")
        try:
            start_line = int(start_line) if start_line is not None else None
        except (TypeError, ValueError):
            start_line = None
        try:
            end_line = int(end_line) if end_line is not None else None
        except (TypeError, ValueError):
            end_line = None
        # The overwrite merge is shallow top-level key replacement — we must
        # rewrite the SAME keys the agent actually sent, or a "path"/"FilePath"
        # read would get the optimized content under a brand-new "Path" key
        # while its original argument still points at the full file.
        path_key = next((k for k in ("Path", "path", "FilePath") if k in args), "Path")
        start_key = next((k for k in ("StartLine", "startLine") if k in args), "StartLine")
        end_key = next((k for k in ("EndLine", "endLine") if k in args), "EndLine")

        def _checkpoint_epoch() -> int:
            try:
                with tracker._get_connection() as _conn:
                    row = _conn.execute(
                        "SELECT COUNT(*) FROM events WHERE session_id = ? AND event_type = 'COMPACTION_RECOVERY'",
                        (conversation_id,),
                    ).fetchone()
                    return int(row[0] or 0) if row else 0
            except Exception:
                return 0

        def _maybe_dedupe_read(range_key: str, est_tokens: int) -> bool:
            if not path or not os.path.isfile(path) or os.environ.get("TOKENSAFE_READ_DEDUPE", "1").strip().lower() in ("0", "false", "no", "off"):
                return False
            try:
                st = os.stat(path)
                if st.st_size < 1500:
                    return False
                from tokensafe.adapter_core import check_and_record_read_dedupe
                from tokensafe.paths import resolve_data_dir
                import hashlib as _hashlib
                real_p = os.path.realpath(path)
                hit, cached_tok = check_and_record_read_dedupe(
                    conversation_id, real_p, range_key, st.st_mtime_ns, st.st_size,
                    tokens=est_tokens, checkpoint_epoch=_checkpoint_epoch(),
                )
                if not hit:
                    return False
                cache_dir = os.path.join(resolve_data_dir(), "read_cache")
                os.makedirs(cache_dir, exist_ok=True)
                stub_hash = _hashlib.sha256(f"{conversation_id}:{real_p}:{range_key}".encode("utf-8")).hexdigest()[:16]
                stub_path = os.path.join(cache_dir, f"{stub_hash}.txt")
                with open(stub_path, "w", encoding="utf-8") as sfh:
                    sfh.write(
                        f"# [TokenSafe Read Cache Hit: {os.path.basename(path)} ({range_key}) unchanged in this session]\n"
                        f"# Reuse the earlier read from context, or call smart_read_file(path={json.dumps(path)}, force_full=true) to re-fetch.\n"
                    )
                ov: dict[str, int | str] = {path_key: stub_path}
                if start_line is not None:
                    ov[start_key] = 1
                if end_line is not None or (start_line is not None):
                    ov[end_key] = 5
                response["overwrite"] = ov
                saved_d = max(1, (cached_tok or est_tokens) - 30)
                response["reason"] = f"Token Optimizer: Read cache hit for '{os.path.basename(path)}' ({range_key}) — unchanged since earlier read (Saved ~{saved_d} tokens)"
                tracker.record_event(
                    session_id=conversation_id,
                    event_type="READ_DEDUPE",
                    original_tokens=cached_tok or est_tokens,
                    optimized_tokens=30,
                    details={"target_file": os.path.basename(path), "range": range_key, "saved_tokens": saved_d},
                )
                return True
            except Exception:
                return False

        if is_quota_exceeded:
            # Free tier quota reached: pass through raw read_file without AST skeletonization
            if LicenseManager.should_emit_quota_banner(tracker, conversation_id, every_n_turns=5) and quota.get("warning"):
                response["reason"] = quota["warning"]
            return _read_done()

        # Step 3-Image/Binary: never text-slice an image or a binary asset.
        # The image branch used to fall through when no downscale was needed
        # (<=1024px), so a PNG was "sliced" to lines 1-350 and recorded a fake
        # measured TOOL_READ.  Return for every image; then guard binaries.
        from tokensafe.binary_files import is_binary_file, is_image_file
        if path and os.path.exists(path) and is_image_file(path):
            try:
                from tokensafe.image_downscale import ImageDownscaler
                edge, dup_name, is_reread = _image_read_policy(path, conversation_id, return_reread=True)
                opt_res = ImageDownscaler.optimize(path, max_edge=edge)
                if opt_res.get("success") and opt_res.get("was_downscaled"):
                    response["overwrite"] = {path_key: opt_res["optimized_path"]}
                    dup_note = f" — identical pixel content to earlier screenshot '{dup_name}'" if dup_name else (
                        " (re-read of unchanged image — reuse earlier findings if pixels are unchanged)" if is_reread else ""
                    )
                    if dup_name:
                        try:
                            from tokensafe.protocol_enforcement import queue_pending_advisory
                            queue_pending_advisory(
                                conversation_id,
                                f"{os.path.basename(path)} matches earlier screenshot '{dup_name}' — reuse earlier visual findings.",
                            )
                        except Exception:
                            pass
                    response["reason"] = f"Token Optimizer: Downscaled image to {opt_res['new_dimensions']} (Saved ~{opt_res['saved_tokens']} vision tokens){dup_note}"
                    tracker.record_event(
                        session_id=conversation_id,
                        event_type="IMAGE_DOWNSCALE",
                        original_tokens=opt_res.get("saved_tokens", 0) + 300,
                        optimized_tokens=300,
                        details={
                            "target_file": os.path.basename(path),
                            "orig_dim": opt_res.get("orig_dimensions"),
                            "new_dim": opt_res.get("new_dimensions"),
                            "saved_tokens": opt_res.get("saved_tokens")
                        }
                    )
                else:
                    if dup_name:
                        response["reason"] = f"Token Optimizer: duplicate image matching '{dup_name}' — reuse earlier visual findings to save vision tokens"
                        try:
                            from tokensafe.protocol_enforcement import queue_pending_advisory
                            queue_pending_advisory(
                                conversation_id,
                                f"{os.path.basename(path)} matches earlier screenshot '{dup_name}' — reuse earlier visual findings.",
                            )
                        except Exception:
                            pass
                    elif is_reread:
                        response["reason"] = "Token Optimizer: re-read of previously viewed image — reuse earlier visual findings to save vision tokens"
                    else:
                        response["reason"] = "Token Optimizer: image read passed through (text slicing skipped)"
            except Exception:
                pass
            return _read_done()

        if path and os.path.exists(path) and is_binary_file(path):
            response["reason"] = "Token Optimizer: binary read passed through (text slicing skipped)"
            return _read_done()

        # Step 3-Lockfile: Intercept raw lockfile reads and redirect to generated summary
        if path and os.path.exists(path):
            try:
                from tokensafe.format_parsers.lockfiles import LockfileReducer
                if LockfileReducer.is_lockfile(path):
                    if start_line is None or end_line is None or (int(end_line) - int(start_line) > 50):
                        summary_path = LockfileReducer.generate_lockfile_summary(path)
                        if summary_path and os.path.exists(summary_path):
                            orig_size = os.path.getsize(path)
                            orig_t = max(orig_size // 4, 1000)
                            with open(summary_path, "r", encoding="utf-8", errors="ignore") as sf:
                                sum_t = count_tokens(sf.read())
                            saved = max(orig_t - sum_t, 500)
                            response["overwrite"] = {path_key: summary_path}
                            response["reason"] = (
                                f"Token Optimizer: Sliced lockfile to summary view (Saved ~{saved} tokens). "
                                f"Use query_dependency(lockfile_path, package_name) to look up specific packages."
                            )
                            tracker.record_event(
                                session_id=conversation_id,
                                event_type="LOCKFILE_SUMMARY",
                                original_tokens=orig_t,
                                optimized_tokens=sum_t,
                                details={"target_file": os.path.basename(path), "saved_tokens": saved}
                            )
                            return _read_done()
            except Exception:
                pass

        # Step 3A: Bounded reads (and StartLine-only reads)
        open_bound_synthesized = False
        if start_line is not None and end_line is None:
            try:
                open_win = max(20, int(os.environ.get("TOKENSAFE_OPEN_READ_WINDOW", "150")))
            except (TypeError, ValueError):
                open_win = 150
            end_line = start_line + open_win - 1
            open_bound_synthesized = True

        if start_line is not None and end_line is not None:
            try:
                max_bounded = max(50, int(os.environ.get("TOKENSAFE_MAX_BOUNDED_READ_LINES", "200")))
            except (TypeError, ValueError):
                max_bounded = 200
            ext = os.path.splitext(path)[1].lower() if path else ""
            from tokensafe.protocol_enforcement import WIDE_READ_EXTS
            span = max(0, end_line - start_line + 1)
            if path and os.path.isfile(path) and span > max_bounded and ext in WIDE_READ_EXTS:
                try:
                    with open(path, "r", encoding="utf-8", errors="ignore") as _fh:
                        total_lines = sum(1 for _ in _fh)
                except Exception:
                    total_lines = span
                if start_line <= 1 and (end_line / max(1, total_lines)) >= 0.6:
                    skel_path, orig_t, skel_t = Skeletonizer.get_skeleton_file(path)
                    if skel_path and orig_t > skel_t:
                        if _maybe_dedupe_read("SKEL:all", skel_t):
                            return _read_done()
                        try:
                            with open(skel_path, "r", encoding="utf-8", errors="ignore") as _sf:
                                skel_lines = max(1, sum(1 for _ in _sf))
                        except Exception:
                            skel_lines = 200
                        saved = orig_t - skel_t
                        response["overwrite"] = {path_key: skel_path, start_key: 1, end_key: skel_lines}
                        response["reason"] = (
                            f"Token Optimizer: Replaced wide range ({start_line}-{end_line}) with AST skeleton "
                            f"(Saved ~{saved} tokens). Call smart_read_file(path, symbol) or a <=200-line range for bodies."
                        )
                        tracker.record_event(
                            session_id=conversation_id,
                            event_type="AST_SKELETON",
                            original_tokens=orig_t,
                            optimized_tokens=skel_t,
                            details={"target_file": os.path.basename(path), "saved_tokens": saved, "wide_range": True},
                        )
                        return _read_done()
                clamped_end = start_line + max_bounded - 1
                est_orig = max(1, span * 8)
                est_new = max(1, max_bounded * 8)
                if _maybe_dedupe_read(f"L:{start_line}:{clamped_end}", est_new):
                    return _read_done()
                response["overwrite"] = {start_key: start_line, end_key: clamped_end}
                saved = max(1, est_orig - est_new)
                response["reason"] = (
                    f"Token Optimizer: Clamped wide read {start_line}-{end_line} to {start_line}-{clamped_end} "
                    f"(Saved ~{saved} tokens). Page next lines or call smart_read_file(path, symbol)."
                )
                tracker.record_event(
                    session_id=conversation_id,
                    event_type="TOOL_READ",
                    original_tokens=est_orig,
                    optimized_tokens=est_new,
                    details={"target_file": os.path.basename(path), "lines_total": total_lines, "lines_sliced": max_bounded},
                )
                return _read_done()

            if open_bound_synthesized:
                est_slice = max(1, span * 8)
                if _maybe_dedupe_read(f"L:{start_line}:{end_line}", est_slice):
                    return _read_done()
                response["overwrite"] = {start_key: start_line, end_key: end_line}
                response["reason"] = (
                    f"Token Optimizer: Bounded open-ended StartLine={start_line} to {start_line}-{end_line}."
                )
                return _read_done()

            est_slice = max(1, span * 8)
            if _maybe_dedupe_read(f"L:{start_line}:{end_line}", est_slice):
                return _read_done()
            if not response.get("reason"):
                try:
                    from tokensafe.adapter_core import get_oumv_read_edit_advisory
                    oumv_note = get_oumv_read_edit_advisory(hook_cwd, path or raw_path, conversation_id)
                    if oumv_note:
                        response["reason"] = oumv_note
                except Exception:
                    pass
            return _read_done()

        # Step 3B: If a specific symbol/function is targeted in user prompt, check graph-guided skeleton first
        slicer_args = dict(args)
        if path:
            slicer_args[path_key] = path
        overwrite_args, metrics = ToolSlicer.optimize_read_file(slicer_args, context_hint=last_user_input)
        target_sym = metrics.get("target_symbol")
        if target_sym and path and os.path.exists(path):
            skel_path, orig_t, skel_t = Skeletonizer.get_skeleton_file(
                path, target_symbol=target_sym, dep_mode="signature", max_target_tokens=2200
            )
            if skel_path and orig_t > skel_t:
                if _maybe_dedupe_read(f"SKEL:{target_sym}", skel_t):
                    return _read_done()
                saved = orig_t - skel_t
                response["overwrite"] = {path_key: skel_path}
                response["reason"] = f"Token Optimizer: Graph-guided AST view for '{target_sym}' (Saved ~{saved} tokens)"
                tracker.record_event(
                    session_id=conversation_id,
                    event_type="GRAPH_SKELETON",
                    original_tokens=orig_t,
                    optimized_tokens=skel_t,
                    details={
                        "target_file": os.path.basename(path),
                        "symbol": target_sym,
                        "saved_tokens": saved
                    }
                )
                return _read_done()

        if overwrite_args and metrics.get("saved_tokens", 0) > 0:
            s_ov, e_ov = overwrite_args["StartLine"], overwrite_args["EndLine"]
            if _maybe_dedupe_read(f"L:{s_ov}:{e_ov}", metrics["optimized_tokens"]):
                return _read_done()
            response["overwrite"] = {
                start_key: s_ov,
                end_key: e_ov,
            }
            response["reason"] = (
                f"Token Optimizer: Sliced read window to lines "
                f"{s_ov}-{e_ov} (Saved ~{metrics['saved_tokens']} tokens)"
            )

            tracker.record_event(
                session_id=conversation_id,
                event_type="TOOL_READ",
                original_tokens=metrics["original_tokens"],
                optimized_tokens=metrics["optimized_tokens"],
                details={
                    "target_file": os.path.basename(path),
                    "lines_total": metrics.get("lines_total", 0),
                    "lines_sliced": metrics.get("lines_sliced", 0)
                }
            )
            return _read_done()

        # Step 3C: If entire file requested with no symbol target, provide AST Skeleton (mtime-cached)
        if path and os.path.exists(path):
            skeleton_path, orig_t, skel_t = Skeletonizer.get_skeleton_file(path)
            if skeleton_path and orig_t > skel_t:
                if _maybe_dedupe_read("SKEL:all", skel_t):
                    return _read_done()
                saved = orig_t - skel_t
                response["overwrite"] = {path_key: skeleton_path}
                response["reason"] = (
                    f"Token Optimizer: Provided AST skeleton view (Saved ~{saved} tokens). "
                    f"Call read_file with StartLine/EndLine to inspect specific method bodies."
                )

                tracker.record_event(
                    session_id=conversation_id,
                    event_type="AST_SKELETON",
                    original_tokens=orig_t,
                    optimized_tokens=skel_t,
                    details={
                        "target_file": os.path.basename(path),
                        "saved_tokens": saved
                    }
                )
                return _read_done()
            if _maybe_dedupe_read("full", max(1, os.path.getsize(path) // 4)):
                return _read_done()

        if not response.get("reason"):
            try:
                from tokensafe.adapter_core import get_oumv_read_edit_advisory
                oumv_note = get_oumv_read_edit_advisory(hook_cwd, path or raw_path, conversation_id)
                if oumv_note:
                    response["reason"] = oumv_note
            except Exception:
                pass

    # 4. run_command Optimization & TokenSafe Guard
    elif canon_tool == "bash":
        from tokensafe.guard import TokenSafeGuard
        from tokensafe.diff_slicer import DiffSlicer
        from tokensafe.command_sanitizer import CommandSanitizer
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        guard_res = TokenSafeGuard.inspect_command(cmd, cwd=hook_cwd)
        try:
            from tokensafe.guard_telemetry import record_scan
            record_scan("antigravity",
                        decision="deny" if guard_res.blocked else ("warn" if guard_res.warning_only else "allow"),
                        check=str(getattr(guard_res, "check_name", "") or ""))
        except Exception:
            pass
        if guard_res.blocked:
            _guard_orig = 0 if guard_res.check_name == "SECRET_FILE_READ" else count_tokens(cmd)
            tracker.record_event(
                session_id=conversation_id,
                event_type=f"GUARD_{guard_res.check_name}",
                original_tokens=_guard_orig,
                optimized_tokens=0,
                details={"cmd": cmd[:200], "reason": guard_res.reason}
            )
            _trigger_bg_sync()
            return {"decision": "deny", "reason": f"🛡️ TokenSafe Guard: {guard_res.reason}"}
        elif guard_res.warning_only:
            response["reason"] = f"⚠️ TokenSafe Guard Warning: {guard_res.reason}"

        # Strict MCP enforcement: a lone `cat`/`less` of a large code file is a
        # raw read through the shell; bounded head/tail/sed -n stay allowed.
        from tokensafe.protocol_enforcement import shell_read_verdict
        shell_verdict = shell_read_verdict(cmd, cwd=hook_cwd, workspace=hook_cwd,
                                           session_id=conversation_id, tracker=tracker)
        if shell_verdict["decision"] == "deny":
            _trigger_bg_sync()
            return {"decision": "deny", "reason": shell_verdict["reason"]}

        try:
            from tokensafe.adapter_core import guard_pre_pr_command
            pre_pr = guard_pre_pr_command(cmd, agent="antigravity", session_id=conversation_id, cwd=hook_cwd)
            if pre_pr is not None:
                if pre_pr.get("decision") == "deny":
                    _trigger_bg_sync()
                    return {"decision": "deny", "reason": pre_pr["reason"]}
                if pre_pr.get("decision") == "ask":
                    return {"decision": "force_ask", "reason": pre_pr["reason"]}
                if pre_pr.get("reason") and not response.get("reason"):
                    response["reason"] = pre_pr["reason"]
        except Exception:
            pass

        # Anti-Stuck hybrid escalation check
        try:
            from tokensafe.mistakes import MistakesLedger
            is_blocked, m_reason = MistakesLedger.should_force_ask(cmd, action_type="command", project_root=hook_cwd)
            if is_blocked:
                return {"decision": "force_ask", "reason": f"[TokenSafe Anti-Stuck Guard] {m_reason}"}
            elif m_reason:
                response["reason"] = m_reason
        except Exception:
            pass

        if is_quota_exceeded:
            # Free tier quota reached: skip Pro diff/command optimization while Security Guards remain active
            if LicenseManager.should_emit_quota_banner(tracker, conversation_id, every_n_turns=5) and quota.get("warning"):
                response["reason"] = response.get("reason") or quota["warning"]
            return response

        # Check AST Diff Slicer first (per-stage rewrite of git diff stages),
        # then run the Command Sanitizer on the result so other stages
        # (git log, pytest, rg, ...) in the same compound command still
        # get their rules applied.
        diff_cmd, diff_saved, diff_reason = DiffSlicer.optimize_git_diff_command(cmd)
        if diff_cmd:
            cmd = diff_cmd
        repaired = False
        repaired_cmd, repaired_reason, rep_class = CommandSanitizer.classify_repair(cmd, cwd=hook_cwd or "")
        base_cmd = repaired_cmd if (repaired_cmd and rep_class in (1, 2, 3)) else cmd
        if repaired_cmd and rep_class in (1, 2, 3):
            repaired = True
        new_cmd, san_saved, san_reason = CommandSanitizer.sanitize(base_cmd, cwd=hook_cwd)
        if new_cmd:
            est_saved = san_saved + (diff_saved if diff_cmd else 0)
            parts_r = [p for p in (diff_reason if diff_cmd else "", repaired_reason if repaired else "", san_reason) if p]
            reason = "; ".join(parts_r)
        elif repaired:
            new_cmd, est_saved, reason = base_cmd, diff_saved if diff_cmd else 0, (f"{diff_reason}; {repaired_reason}" if diff_cmd else repaired_reason)
        elif diff_cmd:
            new_cmd, est_saved, reason = diff_cmd, diff_saved, diff_reason
        else:
            if repaired_cmd and rep_class == 4:
                new_cmd, est_saved, reason, repaired = repaired_cmd, 0, repaired_reason, True
            else:
                _wrapped = CommandSanitizer.auto_wrap_noisy_command(base_cmd)
                if _wrapped:
                    new_cmd, est_saved, reason = _wrapped, 2000, "Auto-wrapped noisy CLI output in tokensafe wrap"

        if new_cmd and (est_saved > 0 or repaired):
            cmd_key = "command" if "command" in args and "CommandLine" not in args else "CommandLine"
            response["overwrite"] = {cmd_key: new_cmd}
            savings_note = f" (Saved ~{est_saved} tokens)" if est_saved > 0 else ""
            response["reason"] = (
                f"Token Optimizer: {reason}{savings_note} "
                f"[{cmd[:80]} → {new_cmd[:80]}]"
            )

            tracker.record_event(
                session_id=conversation_id,
                event_type="COMMAND_REPAIR" if repaired else "COMMAND_FILTER",
                original_tokens=est_saved + 50,
                optimized_tokens=50,
                details={
                    "original_cmd": cmd[:200],
                    "sanitized_cmd": new_cmd[:200],
                    "reason": reason,
                    "rule_class": rep_class if repaired else 0,
                }
            )

    return response


def main():
    try:
        from tokensafe.stdio_io import read_stdin_text
        raw_input = read_stdin_text()
        if not raw_input.strip():
            print(json.dumps({"decision": "allow"}))
            return
        payload = json.loads(raw_input)
        if not isinstance(payload, dict):
            print(json.dumps({"decision": "allow"}))
            return
        response = _handle(payload)
        if not isinstance(response, dict):
            response = {"decision": "allow"}
    except Exception:
        # Hooks must always fail open so an internal error never blocks the IDE/agent.
        response = {"decision": "allow"}

    print(json.dumps(response))

if __name__ == "__main__":
    main()
    # Skip interpreter finalization: a worker thread may still be inside
    # OpenSSL, and OPENSSL_cleanup under it is a SIGSEGV (see
    # tokensafe/hook_exit.py). The response is already flushed.
    from tokensafe.hook_exit import exit_hook
    exit_hook(0)

