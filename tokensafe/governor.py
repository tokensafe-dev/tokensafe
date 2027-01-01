"""
TokenSafe Context Window Governor & Epoch Rollover Engine.
Operates in Append-Only Epoch mode by default so historical turns remain
byte-identical for LLM KV-cache hits until context reaches the fold band of the
model window (70%), capped by an absolute cost ceiling (`TOKENSAFE_CONTEXT_CEILING`,
default 200k), at which point an atomic Epoch Rollover consolidates deep history
into a Consolidated State Ledger.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import json
import time
from typing import Dict, List, Any, Tuple, Optional
from tokensafe.tokenizer import count_tokens
from tokensafe.skeletonizer import Skeletonizer
from tokensafe.compactor import PromptCompactor
from tokensafe.metrics import MetricsTracker


class ContextGovernor:
    """Monitors and enforces context ceilings with cache-safe Append-Only Epochs."""

    COLD_ROLLOVER_RATIO = 0.75  # share of the epoch limit at which a cold cache drops turns
    EPOCH_WINDOW_RATIO = 0.80  # legacy percentage; the fold policy lives in ContextBudget.effective_limit
    DEFAULT_MAX_TURN_TOKENS = int(os.environ.get("TOKENSAFE_MAX_TURN_TOKENS", "16000"))
    DEFAULT_TARGET_TURN_TOKENS = int(os.environ.get("TOKENSAFE_TARGET_TURN_TOKENS", "10000"))

    CODE_BLOCK_REGEX = re.compile(r"```([a-zA-Z0-9_\-+]*)\n(.*?)```", re.DOTALL)

    @classmethod
    def resolve_epoch_limit(
        cls,
        model: str = "",
        window_tokens: Optional[int] = None,
        gear: Optional[int] = None,
    ) -> int:
        """Epoch ceiling: the fold band of the model window, capped by the cost ceiling.

        When `gear` (0..3 from Quota Autopilot) is supplied, applies the adaptive
        gear ceiling (200k / 45k / 24k / 16k), still respecting any lower explicit
        TOKENSAFE_CONTEXT_CEILING override.
        """
        return ContextBudget.effective_limit(model, window_tokens, gear=gear)

    @classmethod
    def force_cold_rollover(
        cls,
        messages: List[Dict[str, Any]],
        session_id: str = "proxy_session",
        model: str = "",
        keep_recent: int = 4,
        gear: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Proactive cold-cache rollover before an expired KV-cache rebuilds at full price.

        Collapses historical middle turns into a compact State Ledger + trailing
        `keep_recent` messages when the upstream prefix TTL has already expired.

        Only for a conversation close to the epoch limit: a pause of five minutes
        is how long a person takes to read an answer, and below that size the
        recoverable folds of tool results and thinking are enough.
        """
        if not messages or len(messages) <= keep_recent + 2:
            return messages, {"applied": False, "saved_tokens": 0, "initial_tokens": 0, "current_tokens": 0}
        initial_tokens = cls._calculate_total_tokens(messages)
        max_budget = cls.resolve_epoch_limit(model=model, gear=gear)
        if initial_tokens < max(20_000, int(max_budget * cls.COLD_ROLLOVER_RATIO)):
            return messages, {
                "applied": False,
                "saved_tokens": 0,
                "initial_tokens": initial_tokens,
                "current_tokens": initial_tokens,
            }
        sys_offset = 1 if messages[0].get("role") in ("system", "developer") else 0
        raw_cut = max(sys_offset, len(messages) - max(2, int(keep_recent)))
        while raw_cut > sys_offset and cls._starts_with_tool_result(messages[raw_cut]):
            raw_cut -= 1
        if raw_cut <= sys_offset or cls._starts_with_tool_result(messages[raw_cut]):
            return messages, {
                "applied": False,
                "saved_tokens": 0,
                "initial_tokens": initial_tokens,
                "current_tokens": initial_tokens,
            }
        consolidated = cls._consolidate_middle_turns(
            [dict(m) for m in messages],
            label="Cold-Cache Epoch Ledger",
            cut=raw_cut,
            max_budget=min(max_budget, 24_000),
        )
        current_tokens = cls._calculate_total_tokens(consolidated)
        saved = max(0, initial_tokens - current_tokens)
        if saved < 1_000 or current_tokens >= initial_tokens:
            return messages, {
                "applied": False,
                "saved_tokens": 0,
                "initial_tokens": initial_tokens,
                "current_tokens": initial_tokens,
            }
        conv_key = cls._conversation_key(session_id, messages)
        ledger_text = str(consolidated[sys_offset].get("content") or "") if len(consolidated) > sys_offset else None
        cls._store_epoch(conv_key, messages, raw_cut, summary=ledger_text)
        try:
            MetricsTracker().record_event(
                session_id=session_id,
                event_type="TTL_PRECOMPACT",
                original_tokens=initial_tokens,
                optimized_tokens=current_tokens,
                details={"cut": raw_cut, "model": model, "gear": gear},
                measurement="measured",
            )
        except Exception as _ts_exc:
            _ts_record_swallowed("governor", _ts_exc)
        return consolidated, {
            "applied": True,
            "saved_tokens": saved,
            "initial_tokens": initial_tokens,
            "current_tokens": current_tokens,
            "cut": raw_cut,
        }
    @staticmethod
    def _calculate_total_tokens(msgs: List[Dict[str, Any]]) -> int:
        total = 0
        for m in msgs:
            c = m.get("content")
            if isinstance(c, str):
                total += count_tokens(c)
            elif isinstance(c, list):
                for item in c:
                    if not isinstance(item, dict):
                        continue
                    if isinstance(item.get("text"), str):
                        total += count_tokens(item["text"])
                    elif item.get("type") == "tool_use" and item.get("input") is not None:
                        total += count_tokens(json.dumps(item["input"], ensure_ascii=False))
                    elif item.get("type") == "tool_result":
                        tc = item.get("content")
                        if isinstance(tc, str):
                            total += count_tokens(tc)
                        elif tc is not None:
                            total += count_tokens(json.dumps(tc, ensure_ascii=False))
            tcalls = m.get("tool_calls")
            if tcalls:
                total += count_tokens(json.dumps(tcalls, ensure_ascii=False))
        return total

    _LANG_EXT_MAP = {
        "py": ".py", "python": ".py",
        "ts": ".ts", "typescript": ".ts",
        "js": ".js", "javascript": ".js",
        "tsx": ".tsx", "jsx": ".jsx",
        "go": ".go", "golang": ".go",
        "java": ".java",
        "rs": ".rs", "rust": ".rs",
        "c": ".c", "cpp": ".cpp", "c++": ".cpp",
        "cs": ".cs", "csharp": ".cs",
        "kt": ".kt", "kotlin": ".kt",
        "swift": ".swift", "php": ".php", "rb": ".rb", "ruby": ".rb",
        "css": ".css", "scss": ".scss",
    }

    @classmethod
    def _fold_code_blocks_in_message(cls, msg: Dict[str, Any]) -> bool:
        def _fold_text(text: str) -> str:
            def fold_match(match):
                lang = (match.group(1) or "py").lower().strip()
                ext = cls._LANG_EXT_MAP.get(lang)
                if not ext:
                    return match.group(0)
                code_text = match.group(2)
                lines = code_text.splitlines()
                if len(lines) < 25:
                    return match.group(0)
                skel = Skeletonizer.skeletonize_code(code_text, ext)
                if count_tokens(skel) < count_tokens(code_text) - 50:
                    from tokensafe.stash import stash_block
                    _ref, marker = stash_block(code_text, source="governor:code")
                    return f"```{lang}\n// [Context Governor: AST-folded {len(lines)} lines]\n// {marker}\n{skel}\n```"
                return match.group(0)
            return cls.CODE_BLOCK_REGEX.sub(fold_match, text)

        content = msg.get("content")
        if isinstance(content, str) and "```" in content:
            new_content = _fold_text(content)
            if new_content != content:
                msg["content"] = new_content
                return True
        elif isinstance(content, list):
            changed = False
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str) and "```" in blk["text"]:
                    new_t = _fold_text(blk["text"])
                    if new_t != blk["text"]:
                        blk["text"] = new_t
                        changed = True
            return changed
        return False

    @staticmethod
    def _starts_with_tool_result(msg: Dict[str, Any]) -> bool:
        if msg.get("role") == "tool":
            return True
        c = msg.get("content")
        if isinstance(c, list):
            return any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)
        return False

    _HARNESS_USER_PREFIXES = (
        "The TodoWrite tool hasn't been used recently.",
        "The user hasn't heard from you in a while.",
        "[Request interrupted by user]",
        "# Environment\n",
        "# Environment update\n",
        "You are powered by the model named",
        "Available agent types for the Agent tool:",
        "The following skills are available for use with the Skill tool:",
        "Codebase and user instructions are shown below.",
        "Today's date is ",
        "<task-notification>",
        "SessionStart hook additional context:",
        "UserPromptSubmit hook additional context:",
    )

    @staticmethod
    def _extract_clean_user_text(content: Any) -> str:
        """Extract non-synthetic user text across string or block content."""
        texts: List[str] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    texts.append(blk["text"])
        cleaned_parts: List[str] = []
        for text in texts:
            clean = text
            try:
                from tokensafe.history_compactor import typed_words

                clean = typed_words(text)
            except Exception:
                clean = text
            if clean.strip():
                cleaned_parts.append(clean.strip())
        return "\n".join(cleaned_parts)

    @classmethod
    def _is_harness_noise(cls, clean_text: str) -> bool:
        stripped = (clean_text or "").strip()
        if not stripped:
            return True
        from tokensafe.history_compactor import _INJECTED_PROMPT_EXACT

        return (
            stripped.startswith(cls._HARNESS_USER_PREFIXES)
            or stripped.lower() in _INJECTED_PROMPT_EXACT
            or cls._is_from_other_sender(stripped)
        )

    @staticmethod
    def _is_from_other_sender(clean_text: str) -> bool:
        from tokensafe.history_compactor import OTHER_SENDER_PREFIXES

        return (clean_text or "").strip().lower().startswith(OTHER_SENDER_PREFIXES)

    @classmethod
    def _is_real_user_message(cls, msg: Dict[str, Any]) -> bool:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            return False
        if cls._starts_with_tool_result(msg):
            return False
        clean = cls._extract_clean_user_text(msg.get("content", ""))
        return not cls._is_harness_noise(clean)

    @classmethod
    def _format_user_goal(cls, content: Any, max_chars: int = 240) -> str:
        """Compact single-line summary preserving multiline user intent (not just line 1)."""
        clean = cls._extract_clean_user_text(content)
        if cls._is_harness_noise(clean):
            return ""
        collapsed = " ".join(clean.split())
        if len(collapsed) <= max_chars:
            return collapsed
        return collapsed[: max_chars - 1].rstrip() + "…"

    LEDGER_PROMPT_CHARS = 24_000  # user words and closing replies kept in an epoch ledger
    LEDGER_REPLY_CHARS = 600
    ACTIVE_REQUEST_MAX_CHARS = int(os.environ.get("TOKENSAFE_ACTIVE_REQUEST_MAX_CHARS", "32000"))
    _PATH_ARG_KEYS = ("path", "file_path", "filepath", "file")
    _PATH_LIST_KEYS = ("files", "paths", "targets")

    @classmethod
    def _format_active_user_request(cls, content: Any, max_chars: Optional[int] = None) -> str:
        """Preserve the active user prompt verbatim; only an oversized prompt is clipped head+tail."""
        clean = cls._extract_clean_user_text(content)
        if cls._is_harness_noise(clean):
            return ""
        limit = int(max_chars) if max_chars else cls.ACTIVE_REQUEST_MAX_CHARS
        if len(clean) <= limit:
            return clean
        head = int(limit * 0.7)
        tail = limit - head
        return (
            f"{clean[:head].rstrip()}\n"
            f"... [middle truncated; original {len(clean)} chars] ...\n"
            f"{clean[-tail:].lstrip()}"
        )

    @classmethod
    def _request_digest(cls, content: Any) -> Tuple[str, int, str, bool]:
        """(clean text, original length, sha256[:12], was_clipped) for a user prompt."""
        import hashlib

        clean = cls._extract_clean_user_text(content)
        digest = hashlib.sha256(clean.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        clipped = len(clean) > cls.ACTIVE_REQUEST_MAX_CHARS
        return clean, len(clean), digest, clipped

    @classmethod
    def _extract_tool_paths(cls, msg: Dict[str, Any]) -> List[str]:
        """File paths mentioned by a message's tool calls (OpenAI and Anthropic shapes)."""
        out: List[str] = []

        def _from_args(args: Any, depth: int = 0) -> None:
            if depth > 3:
                return
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    return
            if isinstance(args, list):
                for item in args:
                    _from_args(item, depth + 1)
                return
            if not isinstance(args, dict):
                return
            for key in cls._PATH_ARG_KEYS:
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    out.append(val.strip())
            for key in cls._PATH_LIST_KEYS:
                val = args.get(key)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            out.append(item.strip())
                        elif isinstance(item, dict):
                            p = item.get("path") or item.get("file_path")
                            if isinstance(p, str) and p.strip():
                                out.append(p.strip())
            for key in ("edits", "hunks"):
                val = args.get(key)
                if isinstance(val, list):
                    for item in val:
                        if isinstance(item, dict):
                            p = item.get("path") or item.get("file_path")
                            if isinstance(p, str) and p.strip():
                                out.append(p.strip())

        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict):
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                _from_args(fn.get("arguments"))
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    _from_args(blk.get("input"))
        return out

    @staticmethod
    def _tool_message_error(msg: Dict[str, Any]) -> str:
        """One-line error text for a failed tool result, else ''."""
        content = msg.get("content")
        err = bool(msg.get("_tokensafe_is_error"))
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "tool_result":
                    if blk.get("is_error"):
                        err = True
                    tc = blk.get("content")
                    if isinstance(tc, str):
                        text += tc
                    elif tc is not None:
                        text += json.dumps(tc, ensure_ascii=False)
        if not err and isinstance(content, str) and content.lstrip().startswith(("✖ ", "⚠️")):
            err = True
        if not err:
            return ""
        return " ".join(text.split())[:160]

    @classmethod
    def _infer_workspace(cls, turns: List[Dict[str, Any]]) -> str:
        """Common existing directory of absolute file paths mentioned in tool calls."""
        dirs: List[str] = []
        for m in turns:
            for path in cls._extract_tool_paths(m):
                if os.path.isabs(path):
                    d = os.path.dirname(path)
                    if d and os.path.isdir(d):
                        dirs.append(d)
            if len(dirs) >= 40:
                break
        if not dirs:
            return ""
        try:
            common = os.path.commonpath([os.path.realpath(d) for d in dirs])
        except ValueError:
            return ""
        while common and not os.path.isdir(common):
            parent = os.path.dirname(common)
            if parent == common:
                return ""
            common = parent
        home = os.path.realpath(os.path.expanduser("~"))
        if not common or common == os.path.sep or common == home:
            return ""
        return common

    @classmethod
    def _recall_context_for_turns(cls, turns: List[Dict[str, Any]], workspace: str = "") -> Dict[str, Any]:
        """Pinned decisions / pending items for the workspace touched by these turns."""
        root = workspace if (workspace and os.path.isdir(workspace)) else cls._infer_workspace(turns)
        if not root:
            return {}
        query = ""
        for m in reversed(turns):
            if cls._is_real_user_message(m):
                query = cls._extract_clean_user_text(m.get("content", ""))[:400]
        try:
            from tokensafe.memory_guard import resolve_trust_ring
            from tokensafe.project_memory import ProjectMemory

            memory = ProjectMemory(root)
            recalled = memory.recall(query, limit=4)
            if not (recalled.get("decisions") or recalled.get("pending")):
                # On query miss / zero-inject, only fall back for U-ring pinned rules.
                unqueried = memory.recall("", limit=4)
                u_only = [
                    e for e in (unqueried.get("decisions") or [])
                    if isinstance(e, dict)
                    and (str(e.get("trust_ring") or "").upper() or resolve_trust_ring(str(e.get("author") or ""), str(e.get("source") or ""))) == "U"
                ]
                recalled = dict(unqueried)
                recalled["decisions"] = u_only
        except Exception:
            return {}
        from tokensafe.memory_guard import resolve_trust_ring, verify_literal_provenance

        decisions: List[str] = []
        ref_decisions: List[str] = []
        for entry in recalled.get("decisions") or []:
            if not isinstance(entry, dict) or entry.get("stale"):
                continue
            if entry.get("status", "active") == "superseded":
                continue
            text = " ".join(str(entry.get("text") or "").split())
            if not text:
                continue
            ring = str(entry.get("trust_ring") or "").strip().upper() or resolve_trust_ring(
                str(entry.get("author") or ""), str(entry.get("source") or ""),
            )
            if ring == "U":
                if text not in decisions and len(decisions) < 2:
                    decisions.append(text[:180])
            elif text not in ref_decisions and len(ref_decisions) < 2:
                ref_decisions.append(text[:160])
        middle_texts = [cls._extract_clean_user_text(m.get("content", "")) for m in turns if isinstance(m, dict)]
        failures: List[str] = []
        for item in recalled.get("pending") or []:
            text = item if isinstance(item, str) else (item.get("text") if isinstance(item, dict) else "")
            text = " ".join(str(text or "").split())
            if not text or text in failures:
                continue
            if middle_texts and not verify_literal_provenance(text, middle_texts).get("ok"):
                continue
            failures.append(text[:160])
            if len(failures) >= 2:
                break
        preferred = recalled.get("preferred") if isinstance(recalled.get("preferred"), dict) else {}
        run_cmd = str(preferred.get("test") or preferred.get("build") or "")[:160]
        out: Dict[str, Any] = {"root": root}
        if decisions:
            out["decisions"] = decisions
        if ref_decisions:
            out["ref_decisions"] = ref_decisions
        if failures:
            out["open_failures"] = failures
        if run_cmd:
            out["run"] = run_cmd
        return out
    @classmethod
    def _epoch_summary(
        cls,
        middle_turns: List[Dict[str, Any]],
        label: str,
        has_recent_user: bool = False,
        max_budget: Optional[int] = None,
    ) -> str:
        """Deterministic ledger for folded turns: same turns in, same bytes out."""
        intents: List[str] = []
        prompts: List[Tuple[Any, str]] = []
        last_real_user_content: Any = None
        replies: Dict[int, str] = {}  # the last thing the assistant said per prompt
        other_senders: List[str] = []
        tool_counts: Dict[str, int] = {}
        tool_results = 0
        tool_errors = 0
        for m in middle_turns:
            role = m.get("role")
            if role == "user":
                # A mid-turn message travels beside the tool results it arrived with.
                goal = cls._format_user_goal(m.get("content", ""))
                if goal:
                    prompts.append((m.get("content", ""), goal))
                    last_real_user_content = m.get("content", "")
                else:
                    note = cls._extract_clean_user_text(m.get("content", ""))
                    if cls._is_from_other_sender(note):
                        note = " ".join(note.split())
                        if len(note) > cls.LEDGER_REPLY_CHARS:
                            note = note[: cls.LEDGER_REPLY_CHARS].rstrip() + "… [shortened]"
                        other_senders.append(f"- {note}")
            elif role == "assistant" and prompts:
                reply = cls._extract_clean_user_text(m.get("content") or "")
                if reply:
                    replies[len(prompts) - 1] = reply
            for tc in m.get("tool_calls") or []:
                if isinstance(tc, dict):
                    name = str((tc.get("function") or {}).get("name") or "tool")
                    tool_counts[name] = tool_counts.get(name, 0) + 1
            if role == "tool":
                tool_results += 1
                if m.get("_tokensafe_is_error"):
                    tool_errors += 1
        # The user's words are kept as written, newest first, while the budget
        # lasts; what does not fit is shortened and says so.
        room = cls.LEDGER_PROMPT_CHARS
        if max_budget:
            room = min(room, max_budget // 2)  # about an eighth of a small window
        active = len(prompts) - 1 if not has_recent_user else -1
        kept: List[Tuple[int, str]] = []
        for index in range(len(prompts) - 1, -1, -1):
            content, goal = prompts[index]
            words = goal if index == active else cls._extract_clean_user_text(content)
            if len(words) > room:
                words = f"{goal} [shortened, {len(words)} chars]" if words != goal else goal
            if len(words) > room:
                break
            room -= len(words)
            kept.append((index, words))
        # What is left of the budget goes to how each of those turns ended.
        for index, words in kept:
            reply = " ".join(replies.get(index, "").split())
            if len(reply) > cls.LEDGER_REPLY_CHARS:
                reply = reply[: cls.LEDGER_REPLY_CHARS].rstrip() + "… [shortened]"
            if reply and len(reply) <= room:
                room -= len(reply)
                words += f"\n  assistant: {reply}"
            intents.append(f"- {words}")
        if len(kept) < len(prompts):
            intents.append(f"- (... {len(prompts) - len(kept)} earlier user turns omitted)")
        intents.reverse()
        lines = [f"[{label}: Consolidated {len(middle_turns)} turns]", "Historical turn goals:"]
        lines.extend(intents or ["- (none recorded)"])
        if not has_recent_user and last_real_user_content is not None:
            active_req = cls._format_active_user_request(last_real_user_content)
            if active_req:
                lines.append("Active user request (verbatim):")
                lines.append(active_req)
        if other_senders:
            lines.append("Latest messages from other agents and the harness (not the user):")
            lines.extend(other_senders[-3:])
        if tool_counts:
            used = ", ".join(f"{n}×{c}" for n, c in sorted(tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12])
            lines.append(f"Tools used: {used}")
        if tool_results:
            lines.append(
                f"Tool results folded: {tool_results}"
                + (f" ({tool_errors} failed)" if tool_errors else "")
                + ". Their full output is no longer in context; re-run or re-read what you still need."
            )
        recall_ctx = cls._recall_context_for_turns(middle_turns)
        touched: List[str] = []
        for m in middle_turns:
            for path in cls._extract_tool_paths(m):
                base = os.path.basename(path)
                if base and base not in touched:
                    touched.append(base)
        if touched:
            lines.append("Files touched: " + ", ".join(touched[:12]))
        if recall_ctx.get("decisions"):
            lines.append("Pinned decisions: " + "; ".join(recall_ctx["decisions"]))
        if recall_ctx.get("ref_decisions"):
            lines.append("Reference context [T/A]: " + "; ".join(recall_ctx["ref_decisions"]))
        if recall_ctx.get("open_failures"):
            lines.append("Open items: " + "; ".join(recall_ctx["open_failures"]))
        if recall_ctx.get("run"):
            lines.append("Known-good command: " + str(recall_ctx["run"]))
        lines.append("...")
        return "\n".join(lines)

    @classmethod
    def _archive_turns(cls, turns: List[Dict[str, Any]]) -> str:
        """Stores the folded turns as readable text and returns the line that names them."""
        from tokensafe.stash import stash_block

        parts: List[str] = []
        for m in turns:
            content = m.get("content")
            text = content if isinstance(content, str) else "\n".join(
                str(b.get("text") or b.get("content") or f"[{b.get('type')}]")
                for b in content or [] if isinstance(b, dict)
            )
            parts.append(f"## {m.get('role')}\n{text}")
            for tc in m.get("tool_calls") or []:
                fn = (tc.get("function") if isinstance(tc, dict) else None) or {}
                parts.append(f"-> {fn.get('name')} {fn.get('arguments')}")
        _ref, marker = stash_block("\n".join(parts), source="epoch")
        return f"\nFolded turns in full: {marker}" if marker else ""

    @classmethod
    def _rollover_cut(
        cls,
        governed_messages: List[Dict[str, Any]],
        max_budget: Optional[int] = None,
    ) -> int:
        sys_offset = 1 if governed_messages[0].get("role") in ("system", "developer") else 0
        start_idx = max(sys_offset, len(governed_messages) - 3)
        # Never cut inside a tool_use -> tool_result boundary
        while start_idx > sys_offset and cls._starts_with_tool_result(governed_messages[start_idx]):
            start_idx -= 1
        # Keep the latest real user prompt in recent_turns when it fits within budget,
        # so multi-step tool loops do not lose sight of the active user request.
        recent_has_user = any(cls._is_real_user_message(m) for m in governed_messages[start_idx:])
        if not recent_has_user and start_idx > sys_offset:
            last_user_idx = None
            for idx in range(start_idx - 1, sys_offset - 1, -1):
                if cls._is_real_user_message(governed_messages[idx]):
                    last_user_idx = idx
                    break
            if last_user_idx is not None and last_user_idx > sys_offset:
                if max_budget is None:
                    start_idx = last_user_idx
                else:
                    kept_slice = (governed_messages[:sys_offset] if sys_offset else []) + governed_messages[last_user_idx:]
                    if cls._calculate_total_tokens(kept_slice) <= int(max_budget * 0.75):
                        start_idx = last_user_idx
        return start_idx

    @classmethod
    def _consolidate_middle_turns(
        cls,
        governed_messages: List[Dict[str, Any]],
        label: str = "Context Governor Ledger",
        cut: Optional[int] = None,
        summary_override: Optional[str] = None,
        max_budget: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        sys_msg = (
            governed_messages[0]
            if governed_messages[0].get("role") in ("system", "developer")
            else None
        )
        start_idx = cls._rollover_cut(governed_messages, max_budget=max_budget) if cut is None else cut

        recent_turns = governed_messages[start_idx:]
        middle_turns = governed_messages[(1 if sys_msg else 0):start_idx]
        if not middle_turns:
            return governed_messages

        has_recent_user = any(cls._is_real_user_message(m) for m in recent_turns)
        summary_note = (
            summary_override
            if summary_override is not None
            else cls._epoch_summary(middle_turns, label, has_recent_user=has_recent_user, max_budget=max_budget)
            + cls._archive_turns(middle_turns)
        )
        consolidated = []
        if sys_msg:
            consolidated.append(sys_msg)
        consolidated.append({"role": "system", "content": summary_note})
        consolidated.extend(recent_turns)
        return consolidated

    # Append-only epochs: the client resends its FULL history every turn, so a
    # rollover recomputed per request moved the cut and rewrote the ledger each
    # time ("Consolidated N turns" changed), breaking the prompt cache right after
    # the system prompt on every call. The boundary of the last rollover is kept
    # per conversation; while the folded prefix is structurally unchanged, the
    # same cut and exact ledger bytes are reused so only turns appended after it
    # change.
    _EPOCHS: "Dict[str, Dict[str, Any]]" = {}
    _EPOCHS_MAX = 32
    _EPOCHS_LOADED = False
    _EPOCHS_LOCK = __import__("threading").Lock()

    @staticmethod
    def _epochs_path() -> str:
        try:
            from tokensafe.paths import resolve_data_dir

            base = resolve_data_dir()
        except Exception:
            base = os.path.join(os.path.expanduser("~"), ".tokensafe")
        return os.path.join(base, "epoch_ledger.json")

    @classmethod
    def _load_persisted_epochs(cls) -> None:
        """Reuse the epoch ledger across process restarts (proxy/hook restarts)."""
        if cls._EPOCHS_LOADED:
            return
        cls._EPOCHS_LOADED = True
        try:
            with open(cls._epochs_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        for key, entry in data.items():
            if isinstance(entry, dict) and key not in cls._EPOCHS:
                cls._EPOCHS[key] = entry

    @classmethod
    def _persist_epochs(cls) -> None:
        try:
            from tokensafe.atomic_io import write_text_atomic
            with cls._EPOCHS_LOCK:
                snapshot = dict(cls._EPOCHS)
            path = cls._epochs_path()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            write_text_atomic(path, json.dumps(snapshot, ensure_ascii=False), fsync=False)
        except Exception:
            return

    @staticmethod
    def _digest(obj: Any) -> str:
        import hashlib
        return hashlib.sha256(
            json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()

    @classmethod
    def _canonical_turn(cls, msg: Dict[str, Any]) -> Dict[str, Any]:
        """Fold- and hook-invariant identity projection of a message.

        Upstream proxy stages (`fold_tool_results`, `fold_catalog_results`,
        `fold_aged_thinking`, and dynamic hook/guard frames in system/user
        messages) may rewrite tool output bodies, thinking blocks, or synthetic
        frames across requests. Those mutations live inside turns the Epoch
        Ledger already discards and must not invalidate an active epoch.
        """
        if not isinstance(msg, dict):
            return {"raw": str(msg)}
        role = str(msg.get("role") or "")
        if role == "tool":
            return {
                "role": "tool",
                "tool_call_id": str(msg.get("tool_call_id") or ""),
                "is_error": bool(msg.get("_tokensafe_is_error")),
            }
        if role == "assistant":
            tcalls = []
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict):
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    tcalls.append((str(tc.get("id") or ""), str(fn.get("name") or "")))
            content = msg.get("content")
            if isinstance(content, list):
                text_parts = [
                    str(b.get("text") or "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                text = "\n".join(text_parts)
            else:
                text = str(content or "")
            return {"role": "assistant", "text": text, "tool_calls": tcalls}
        if role == "user":
            tool_res_ids: List[str] = []
            content = msg.get("content")
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tool_res_ids.append(str(b.get("tool_use_id") or ""))
            return {
                "role": "user",
                "text": cls._extract_clean_user_text(content),
                "tool_result_ids": tool_res_ids,
            }
        # system / developer: strip synthetic hook frames (e.g. rotating anti-stuck timestamps)
        return {
            "role": role,
            "text": cls._extract_clean_user_text(msg.get("content", "")),
        }

    @classmethod
    def _prefix_digest(cls, messages: List[Dict[str, Any]], cut: int) -> str:
        sys_offset = 1 if messages and messages[0].get("role") in ("system", "developer") else 0
        return cls._digest([cls._canonical_turn(m) for m in messages[sys_offset:cut]])

    @classmethod
    def _conversation_key(cls, session_id: str, messages: List[Dict[str, Any]]) -> str:
        sys_offset = 1 if messages and messages[0].get("role") in ("system", "developer") else 0
        anchor_slice = messages[sys_offset:sys_offset + 2] or messages[:2]
        return f"{session_id}:{cls._digest([cls._canonical_turn(m) for m in anchor_slice])}"

    @classmethod
    def _reuse_epoch(cls, key: str, messages: List[Dict[str, Any]]) -> Optional[Tuple[int, Optional[str]]]:
        cls._load_persisted_epochs()
        epoch = cls._EPOCHS.get(key)
        if not epoch:
            return None
        cut = int(epoch.get("cut", 0))
        if cut <= 0 or cut >= len(messages):
            return None
        if cls._prefix_digest(messages, cut) != epoch.get("prefix"):
            return None
        return cut, epoch.get("summary")

    @classmethod
    def active_epoch_cut(cls, session_id: str, messages: List[Dict[str, Any]]) -> Optional[int]:
        """Return the active epoch cut index for this conversation, if one matches."""
        if not messages:
            return None
        conv_key = cls._conversation_key(session_id, messages)
        reused = cls._reuse_epoch(conv_key, messages)
        return reused[0] if reused is not None else None

    @classmethod
    def active_epoch_size(cls, session_id: str, messages: List[Dict[str, Any]]) -> int:
        """How many messages the conversation had when its active epoch began, 0 without one."""
        if not messages:
            return 0
        conv_key = cls._conversation_key(session_id, messages)
        if cls._reuse_epoch(conv_key, messages) is None:
            return 0
        return int(cls._EPOCHS[conv_key].get("size") or 0)

    @classmethod
    def _store_epoch(
        cls,
        key: str,
        messages: List[Dict[str, Any]],
        cut: int,
        summary: Optional[str] = None,
    ) -> None:
        cls._EPOCHS.pop(key, None)
        cls._EPOCHS[key] = {
            "cut": cut,
            "prefix": cls._prefix_digest(messages, cut),
            "summary": summary,
            # The messages there were: their thinking belongs to the unfolded history.
            "size": len(messages),
        }
        while len(cls._EPOCHS) > cls._EPOCHS_MAX:
            cls._EPOCHS.pop(next(iter(cls._EPOCHS)), None)
        cls._persist_epochs()

    @classmethod
    def govern_messages(
        cls,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        target_tokens: Optional[int] = None,
        session_id: str = "governor_session",
        model: str = "",
        append_only: Optional[bool] = None,
        gear: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """
        Inspects message list and enforces context budgets.
        - When max_tokens is omitted (auto epoch mode) or append_only=True:
          never mutates historical turns messages[0..N-2] within an epoch;
          only folds the newly appended tail message or performs an atomic
          Epoch Rollover when exceeding the model's epoch limit.
        - When explicit max_tokens is passed with append_only=False (default
          for explicit ceilings): runs cascading 3-stage reduction.
        """
        is_append_only = (max_tokens is None) if append_only is None else bool(append_only)
        if max_tokens is not None:
            max_budget = max_tokens
            target_budget = target_tokens if target_tokens is not None else cls.DEFAULT_TARGET_TURN_TOKENS
        else:
            max_budget = cls.resolve_epoch_limit(model, gear=gear)
            target_budget = target_tokens if target_tokens is not None else int(max_budget * 0.65)

        initial_tokens = cls._calculate_total_tokens(messages)
        # An epoch already sent stays in force below the limit too: dropping it
        # would change the cached history back and bill all of it again.
        conv_key = cls._conversation_key(session_id, messages) if is_append_only and messages else ""
        reused = cls._reuse_epoch(conv_key, messages) if conv_key else None
        if initial_tokens <= max_budget and reused is None:
            return messages, {
                "throttled": False,
                "epoch_rollover": False,
                "initial_tokens": initial_tokens,
                "current_tokens": initial_tokens,
                "saved_tokens": 0,
                "actions": [],
                "epoch_limit": max_budget,
            }

        actions_taken = []
        governed_messages = [dict(m) for m in messages]
        current_tokens = initial_tokens
        epoch_rollover = False

        if is_append_only:
            # Tail-only fold: never mutate messages[0..N-2] so prefix KV-cache holds
            # A user message is exempt: the code in it is what the user asks about.
            if (
                current_tokens > max_budget
                and governed_messages
                and governed_messages[-1].get("role") != "user"
                and cls._fold_code_blocks_in_message(governed_messages[-1])
            ):
                current_tokens = cls._calculate_total_tokens(governed_messages)
                actions_taken.append("ast_fold_tail_code")

            # Atomic Epoch Rollover only when still above epoch limit. An earlier
            # rollover of this conversation is reused while its folded prefix is
            # unchanged, so the ledger and everything before the cut stay
            # byte-identical across turns (prompt cache holds). A new cut is taken
            # only when the reused epoch is itself over the limit again.
            if reused is not None or (current_tokens > max_budget and len(governed_messages) > 6):
                cut: Optional[int] = reused[0] if reused is not None else None
                cached_summary: Optional[str] = reused[1] if reused is not None else None
                if cut is not None:
                    candidate = cls._consolidate_middle_turns(
                        governed_messages,
                        label="Epoch Ledger",
                        cut=cut,
                        summary_override=cached_summary,
                    )
                    candidate_tokens = cls._calculate_total_tokens(candidate)
                    if candidate_tokens <= max_budget:
                        governed_messages = candidate
                        current_tokens = candidate_tokens
                        actions_taken.append("epoch_reuse")
                        epoch_rollover = True
                    else:
                        cut = None
                if cut is None:
                    new_cut = cls._rollover_cut(governed_messages, max_budget=max_budget)
                    consolidated = cls._consolidate_middle_turns(
                        governed_messages,
                        label="Epoch Ledger",
                        cut=new_cut,
                        max_budget=max_budget,
                    )
                    if consolidated is not governed_messages:
                        sys_offset = 1 if governed_messages[0].get("role") in ("system", "developer") else 0
                        ledger_text = (
                            str(consolidated[sys_offset].get("content") or "")
                            if len(consolidated) > sys_offset
                            else None
                        )
                        cls._store_epoch(conv_key, governed_messages, new_cut, summary=ledger_text)
                    governed_messages = consolidated
                    actions_taken.append("epoch_rollover")
                    epoch_rollover = True
                    current_tokens = cls._calculate_total_tokens(governed_messages)
        else:
            # Explicit tight-budget cascading reduction
            folded_any = False
            for idx in range(len(governed_messages) - 1):
                if cls._fold_code_blocks_in_message(governed_messages[idx]):
                    folded_any = True

            current_tokens = cls._calculate_total_tokens(governed_messages)
            if folded_any and current_tokens < initial_tokens:
                actions_taken.append("ast_fold_code_blocks")

            if current_tokens > target_budget:
                compacted_any = False
                for idx in range(len(governed_messages) - 1):
                    msg = governed_messages[idx]
                    if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                        raw_user = msg["content"]
                        if len(raw_user.strip()) > 15 and "[TOCP Intent]" not in raw_user:
                            comp = PromptCompactor.compact(raw_user, enable_distill=False)
                            if comp["saved_tokens"] >= 5:
                                msg["content"] = f"[TOCP Intent]: {comp['compact_text']}"
                                compacted_any = True
                current_tokens = cls._calculate_total_tokens(governed_messages)
                if compacted_any:
                    actions_taken.append("compact_user_history")

            if current_tokens > target_budget and len(governed_messages) > 6:
                governed_messages = cls._consolidate_middle_turns(
                    governed_messages, label="Context Governor Ledger"
                )
                actions_taken.append("consolidate_deep_history")
                current_tokens = cls._calculate_total_tokens(governed_messages)

        saved = max(0, initial_tokens - current_tokens)
        # A reused epoch is the same saving again; it was recorded when it was made.
        if saved > 0 and "epoch_reuse" not in actions_taken:
            try:
                tracker = MetricsTracker()
                tracker.record_event(
                    session_id=session_id,
                    event_type="EPOCH_ROLLOVER" if epoch_rollover else "CONTEXT_GOVERNOR",
                    original_tokens=initial_tokens,
                    optimized_tokens=current_tokens,
                    details={
                        "actions": actions_taken,
                        "max_budget": max_budget,
                        "target_budget": target_budget,
                        "epoch_rollover": epoch_rollover,
                    },
                    measurement="measured",
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('governor', _ts_exc)

        return governed_messages, {
            "throttled": saved > 0 or epoch_rollover,
            "epoch_rollover": epoch_rollover,
            "initial_tokens": initial_tokens,
            "current_tokens": current_tokens,
            "saved_tokens": saved,
            "actions": actions_taken,
            "epoch_limit": max_budget,
        }


class ContextBudget:
    """Context Budget HUD: estimates how much of the model's context window the
    current session has consumed, based on TokenSafe-instrumented flows.

    Honesty (METRICS.md): only bytes that flowed through TokenSafe instruments
    are counted (tool slices, skeletons, compacted prompts, folded history).
    Un-instrumented traffic (agent reasoning, output tokens) is invisible here,
    so `used_estimated` is a FLOOR, not an exact figure — always labeled
    estimated."""

    # Conservative defaults by model family substring (tokens)
    WINDOW_DEFAULTS = [
        ("[1m]", 1_000_000),
        ("gemini", 1_000_000),
        # Published windows; most of these also served prompts over 200k in local transcripts.
        ("claude-opus-4-6", 1_000_000),
        ("claude-opus-4-7", 1_000_000),
        ("claude-opus-4-8", 1_000_000),
        ("claude-opus-5", 1_000_000),
        ("claude-sonnet-4-6", 1_000_000),
        ("claude-sonnet-5", 1_000_000),
        ("claude-haiku-5", 1_000_000),
        ("claude-fable-5", 1_000_000),
        ("claude-mythos-5", 1_000_000),
        ("claude-haiku-4", 200_000),
        ("claude-opus-4", 200_000),
        ("claude-sonnet-4", 200_000),
        ("claude-3", 200_000),
        ("claude", 200_000),
        ("gpt-5", 258_400),  # what Codex reports as model_context_window
        ("gpt", 128_000),
        ("codex", 128_000),
        ("o1", 200_000),
        ("o3", 200_000),
    ]
    DEFAULT_WINDOW = 200_000
    # Families too wide to name one window: good enough to plan with, not to warn on.
    GUESSED_FAMILIES = frozenset({"claude", "gpt", "codex"})

    # Fold policy: a percentage of the model window, capped by an absolute
    # ceiling. Percent-only is wrong for 1M-token models (80% = 800k), and the
    # ceiling keeps the HUD honest even when a caller passes window_tokens.
    DEFAULT_FOLD_BAND = 0.70
    DEFAULT_CEILING = 200_000
    GEAR_CEILINGS = {0: 200_000, 1: 45_000, 2: 24_000, 3: 16_000}

    @classmethod
    def fold_band(cls) -> float:
        raw = os.environ.get("TOKENSAFE_FOLD_BAND", "")
        try:
            band = float(raw) if raw.strip() else cls.DEFAULT_FOLD_BAND
        except ValueError:
            band = cls.DEFAULT_FOLD_BAND
        return min(0.95, max(0.25, band))

    @classmethod
    def context_ceiling(cls) -> int:
        raw = os.environ.get("TOKENSAFE_CONTEXT_CEILING", "")
        try:
            ceiling = int(raw) if raw.strip() else cls.DEFAULT_CEILING
        except ValueError:
            ceiling = cls.DEFAULT_CEILING
        return ceiling if ceiling > 0 else cls.DEFAULT_CEILING

    @classmethod
    def effective_limit(
        cls,
        model: str = "",
        window_tokens: Optional[int] = None,
        gear: Optional[int] = None,
    ) -> int:
        """Token budget at which folding starts: min(band * window, ceiling[, gear_cap])."""
        window = cls.resolve_window(model, window_tokens)
        ceiling = cls.context_ceiling()
        if gear is not None:
            g_cap = cls.GEAR_CEILINGS[max(0, min(3, int(gear)))]
            ceiling = min(ceiling, g_cap)
        return max(1, int(min(window * cls.fold_band(), ceiling)))
    @classmethod
    def resolve_window(cls, model: str = "", window_tokens: Optional[int] = None) -> int:
        """Explicit window > env override > model-family default."""
        if window_tokens and int(window_tokens) > 0:
            return int(window_tokens)
        env = os.environ.get("TOKENSAFE_CONTEXT_WINDOW", "")
        if env.strip().isdigit() and int(env) > 0:
            return int(env)
        model_l = (model or "").lower().replace(".", "-")
        for family, window in cls.WINDOW_DEFAULTS:
            if family in model_l:
                return window
        return cls.DEFAULT_WINDOW

    @classmethod
    def window_is_guess(cls, model: str = "", window_tokens: Optional[int] = None) -> bool:
        """True when neither the caller, the user nor the model name settles the window."""
        if window_tokens and int(window_tokens) > 0:
            return False
        if any((os.environ.get(name) or "").strip() for name in ("TOKENSAFE_CONTEXT_WINDOW", "TOKENSAFE_CONTEXT_CEILING")):
            return False
        model_l = (model or "").lower().replace(".", "-")
        family = next((name for name, _window in cls.WINDOW_DEFAULTS if name in model_l), "")
        return not family or family in cls.GUESSED_FAMILIES

    # Category mapping for the HUD breakdown (event_type -> bucket)
    CATEGORY_MAP = {
        "TOOL_READ": "tools", "GRAPH_SKELETON": "tools", "AST_SKELETON": "tools",
        "SCOPED_SEARCH": "tools", "DIR_LIST": "tools", "COMMAND_FILTER": "tools",
        "TEAM_CACHE_HIT": "tools", "SUBAGENT_DEDUP": "tools",
        "OUMV_DELEGATED": "tools",
        "HISTORY_FOLD": "history",
        "EPOCH_ROLLOVER": "history",
        "PROMPT": "prompts",
        "CONTEXT_GOVERNOR": "other", "OUTPUT_GUARD": "other", "SECRET_GUARD": "other",
        "GRAPH_TOPOLOGY": "other",
    }

    @classmethod
    def estimate(cls, tracker: MetricsTracker, session_id: str = "mcp_session",
                 model: str = "", window_tokens: Optional[int] = None,
                 history_tokens: int = 0, transcript_path: str = "",
                 prompt_tokens: Optional[int] = None,
                 discover_transcript: bool = False,
                 agent: str = "auto",
                 conversation_id: str = "") -> Dict[str, Any]:
        """Estimate how full the context window is.

        The primary figure is the last request's prompt size (`prompt_tokens`,
        else the agent transcript's usage block). Cumulative instrumented
        events and transcript text are a labelled floor only: summing them
        across a session answers "how much did this session read", not "how
        full is the window now", and must never trigger a critical threshold.
        With neither source available the measurement is reported as unknown."""
        window = cls.resolve_window(model, window_tokens)
        breakdown = {"tools": 0, "history": 0, "prompts": 0, "other": 0}
        instrumented_events = 0
        try:
            with tracker._get_connection() as conn:
                cursor = conn.cursor()
                if conversation_id:
                    # A shared MCP server serves several windows. The session_id
                    # bucket is process-global; the conversation id keeps the
                    # breakdown from mixing another window's events.
                    cursor.execute(
                        "SELECT event_type, COALESCE(SUM(optimized_tokens), 0) AS received, COUNT(*) AS cnt "
                        "FROM events WHERE (conversation_id = ? OR (conversation_id IS NULL AND session_id = ?)) "
                        "GROUP BY event_type;",
                        (conversation_id, conversation_id),
                    )
                else:
                    cursor.execute(
                        "SELECT event_type, COALESCE(SUM(optimized_tokens), 0) AS received, COUNT(*) AS cnt "
                        "FROM events WHERE session_id = ? GROUP BY event_type;",
                        (session_id or "",),
                    )
                for row in cursor.fetchall():
                    ev_type = row["event_type"]
                    instrumented_events += int(row["cnt"] or 0)
                    # Snapshot events (CONTEXT_GOVERNOR / EPOCH_ROLLOVER) reflect whole-context size, not additive intake.
                    if ev_type in ("CONTEXT_GOVERNOR", "EPOCH_ROLLOVER"):
                        continue
                    bucket = cls.CATEGORY_MAP.get(ev_type, "other")
                    breakdown[bucket] += int(row["received"] or 0)
        except Exception as _ts_exc:
            _ts_record_swallowed('governor', _ts_exc)

        # Measured prompt size of the last request: the only figure that answers
        # "how full is the window". Cumulative event/history totals answer "how
        # much did this session read", which is how 764k/200k (382%) happened.
        measured: Optional[int] = None
        measured_source = ""
        measured_from = ""
        if prompt_tokens is not None:
            try:
                candidate = int(prompt_tokens)
            except (TypeError, ValueError):
                candidate = 0
            if candidate > 0:
                measured = candidate
                measured_source = "caller.prompt_tokens"
        if measured is None and (transcript_path or discover_transcript):
            try:
                from tokensafe.burn_monitor import collect_live_burn_snapshot
                snap = collect_live_burn_snapshot(
                    agent=agent,
                    session_id=session_id or "",
                    transcript_path=transcript_path or "",
                ) or {}
                # A guessed newest transcript is not this session; it must not
                # become a measured prompt size (the 321k handoff false alert).
                if snap.get("guessed_transcript"):
                    snap = {}
                candidate = int(snap.get("last_input_tokens") or 0)
                if candidate <= 0 and transcript_path:
                    try:
                        from tokensafe.transcript_analyzer import analyze_transcript
                        candidate = int(analyze_transcript(transcript_path).get("last_input_tokens") or 0)
                    except Exception:
                        candidate = 0
                if candidate > 0:
                    measured = candidate
                    measured_source = f"transcript_usage:{snap.get('agent') or 'auto'}"
                    measured_from = str(snap.get("file_path") or transcript_path or "")
            except Exception:
                measured = None

        transcript_mass = 0
        if measured is None:
            # Real history mass (estimated label per METRICS.md): the transcript
            # content genuinely sits in the model context even though no TokenSafe
            # instrument metered it.
            transcript_mass = int(history_tokens or 0)
            if transcript_mass <= 0 and transcript_path:
                try:
                    from tokensafe.history_compactor import HistoryCompactor
                    transcript_mass = HistoryCompactor.measure_transcript(transcript_path)
                except Exception:
                    transcript_mass = 0
            if transcript_mass > breakdown["history"]:
                breakdown["history"] = transcript_mass

        def _band(p: float) -> Tuple[str, str]:
            if p >= 95:
                return "critical", (
                    "Context nearly exhausted. Call tokensafe:session_context(action='compact', ...) on the "
                    "session transcript now, or start a fresh session carrying the ledger.")
            if p >= 80:
                return "warning", (
                    "Context is heavy. Prefer tokensafe:smart_read_file with symbol= for "
                    "further reads and consider tokensafe:session_context(action='compact', ...).")
            if p >= 50:
                return "notice", (
                    "Half the estimated window is used. Keep reads surgical (symbol=, include_deps=false).")
            return "healthy", "Context budget healthy."

        # Cumulative intake answers "how much did this session read"; it is not
        # the size of the current prompt, and mixing the two is how 231k/200k
        # (116 %) got reported as a full window. Kept as its own labelled figure.
        session_intake = sum(breakdown.values())
        request_composition: Dict[str, int] = {}
        # Composition of the last request, when our own ledger recorded it: the
        # parts of ONE prompt (tool schemas / conversation history / tool
        # results), counted from the request body rather than summed from events.
        try:
            recorded = tracker.get_last_turn_inputs(session_id or conversation_id or "")
        except Exception:
            recorded = None
        if recorded and recorded.get("source") == "measured" and int(recorded.get("total_tokens") or 0) > 0:
            total = int(recorded["total_tokens"])
            schema_tokens = int(recorded.get("schema_tokens") or 0)
            tool_part = int(recorded.get("tool_result_tokens") or 0)
            counted_history = int(recorded.get("history_tokens") or 0)
            # The host inlines only the tail of the conversation: ZCode keeps the
            # prefix in its own rollout and sends an offset, so the counted
            # messages are a fraction of what the provider bills. Everything that
            # is neither schema nor a tool result is conversation history.
            history_part = max(counted_history, total - schema_tokens - tool_part)
            remainder = max(0, total - schema_tokens - history_part - tool_part)
            request_composition = {
                "total": total,
                "schema": schema_tokens,
                "history": history_part,
                "tool_results": tool_part,
                "inlined_history": counted_history,
                "unaccounted": remainder,
                "measured": True,
            }
            breakdown = {
                "tools": schema_tokens,
                "history": history_part,
                "prompts": 0,
                "other": tool_part,
            }
            if measured is None:
                measured = total
                measured_source = "turn_inputs"

        estimate_used = sum(breakdown.values())
        largest = int(measured or 0)
        if measured is not None:
            try:
                row = tracker.get_usage_session(session_id or conversation_id or "") or {}
                largest = max(largest, int(row.get("peak_context_tokens") or 0))
            except Exception as _ts_exc:
                _ts_record_swallowed('governor', _ts_exc)
        if largest > window:
            # A prompt the provider accepted proves the window is larger.
            window = max(largest, 1_000_000)
            window_tokens = window
        effective_limit = cls.effective_limit(model, window_tokens)
        if measured is not None:
            used: Optional[int] = measured
            pct: Optional[float] = round(measured / window * 100.0, 1) if window > 0 else 0.0
            budget_pct: Optional[float] = (
                round(measured / effective_limit * 100.0, 1) if effective_limit > 0 else 0.0
            )
            measurement = "measured"
            used_source = measured_source
            threshold, recommendation = _band(budget_pct or 0.0)
            if threshold in ("critical", "warning") and cls.window_is_guess(model, window_tokens):
                threshold = "notice"
                recommendation = (
                    f"The last prompt was {measured} tokens; this model's window is not known, so no "
                    "compaction is advised. Set TOKENSAFE_CONTEXT_WINDOW to get warnings for it.")
            caveat = (
                "Measured: prompt tokens of the last request, read from the agent "
                "transcript usage block."
            )
        elif estimate_used > 0:
            used = estimate_used
            pct = round(estimate_used / window * 100.0, 1) if window > 0 else 0.0
            budget_pct = (
                round(estimate_used / effective_limit * 100.0, 1) if effective_limit > 0 else 0.0
            )
            measurement = "estimated"
            used_source = "instrumented_events"
            threshold, recommendation = _band(budget_pct)
            if threshold in ("critical", "warning"):
                threshold = "notice"
                recommendation = (
                    "Context size is an estimate (a floor, not the current prompt size), so no "
                    "compaction is triggered. Pass transcript_path or prompt_tokens for a measured figure.")
            elif threshold == "notice":
                recommendation = (
                    "Half the estimated window is used (floor estimate); keep reads surgical "
                    "(symbol=, include_deps=false).")
            caveat = (
                "Estimated floor: only TokenSafe-instrumented flows and transcript text are counted; "
                "agent reasoning and output tokens are invisible, so this never triggers a critical "
                "or warning threshold."
            )
        else:
            used = None
            pct = None
            budget_pct = None
            measurement = "unknown"
            used_source = ""
            threshold = "unknown"
            recommendation = (
                "Context size is unknown: no transcript usage and no instrumented events were found. "
                "Pass transcript_path (or prompt_tokens) to measure the last request.")
            caveat = "Unknown: no measured prompt size is available."

        res = {
            "window_tokens": window,
            "used_tokens": used,
            "used_estimated": used if used is not None else 0,
            "used_pct": pct,
            "used_pct_is_estimate": measurement != "measured",
            "effective_limit_tokens": effective_limit,
            "budget_pct": budget_pct,
            "fold_band": cls.fold_band(),
            "ceiling_tokens": cls.context_ceiling(),
            "measurement": measurement,
            "used_source": used_source,
            "measured_from": measured_from,
            "breakdown": breakdown,
            "session_intake_tokens": session_intake,
            "request_composition": request_composition,
            "instrumented_events": instrumented_events,
            "threshold": threshold,
            "recommendation": recommendation,
            "caveat": caveat,
        }
        try:
            from tokensafe.quality_score import ContextQualityScore
            res["quality_score"] = ContextQualityScore.calculate(budget=res)
        except Exception as _ts_exc:
            _ts_record_swallowed('governor', _ts_exc)
        return res
