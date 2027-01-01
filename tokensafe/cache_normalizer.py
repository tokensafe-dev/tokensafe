"""
TokenSafe Prompt Cache Prefix Normalizer.
Normalizes system instructions, tool schemas, architectural banners, and stable
history checkpoints into deterministic prefixes with multi-breakpoint cache_control
to maximize prompt cache hit rates on Anthropic, DeepSeek, OpenAI, and Gemini.
"""

import re
import json
import hashlib
from typing import Dict, List, Any, Tuple, Optional
from tokensafe.tokenizer import count_tokens


def _canonicalize_json(obj: Any) -> Any:
    """Recursively sorts dictionary keys so serialized tool schemas are byte-deterministic."""
    if isinstance(obj, dict):
        return {k: _canonicalize_json(v) for k, v in sorted(obj.items())}
    if isinstance(obj, list):
        return [_canonicalize_json(item) for item in obj]
    return obj


def _tool_name(tool: Dict[str, Any]) -> str:
    if not isinstance(tool, dict):
        return ""
    if tool.get("name"):
        return str(tool["name"])
    fn = tool.get("function")
    if isinstance(fn, dict) and fn.get("name"):
        return str(fn["name"])
    return ""


def _inject_cache_control_on_msg(msg: Dict[str, Any], ttl: str = "") -> bool:
    """Attaches Anthropic cache_control to the last non-empty block of a message."""
    cc: Dict[str, Any] = {"type": "ephemeral"}
    if ttl == "1h":
        cc["ttl"] = "1h"
    content_val = msg.get("content")
    if isinstance(content_val, str):
        if not content_val.strip():
            return False
        msg["content"] = [
            {
                "type": "text",
                "text": content_val,
                "cache_control": cc,
            }
        ]
        return True
    if isinstance(content_val, list) and content_val:
        copied = [dict(b) if isinstance(b, dict) else b for b in content_val]
        for block in reversed(copied):
            if isinstance(block, dict):
                btype = block.get("type")
                if btype in ("thinking", "redacted_thinking"):
                    continue
                if btype == "text" and not str(block.get("text", "")).strip():
                    continue
                if "cache_control" in block:
                    return False
                block["cache_control"] = cc
                msg["content"] = copied
                return True
    return False


def _count_existing_cache_controls(tools: Optional[List[Any]], messages: List[Dict[str, Any]]) -> int:
    count = 0
    if isinstance(tools, list):
        for t in tools:
            if isinstance(t, dict) and "cache_control" in t:
                count += 1
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and "cache_control" in b:
                    count += 1
    return count


def _enforce_monotonic_cache_ttl(tools: Optional[List[Any]], messages: List[Dict[str, Any]]) -> None:
    """Ensure no '1h' cache_control breakpoint appears after a '5m' breakpoint."""
    seen_short = False
    if isinstance(tools, list):
        for t in tools:
            if isinstance(t, dict) and isinstance(t.get("cache_control"), dict):
                cc = t["cache_control"]
                if str(cc.get("ttl") or "5m").strip().lower() != "1h":
                    seen_short = True
                elif seen_short:
                    downgraded = dict(cc)
                    downgraded.pop("ttl", None)
                    t["cache_control"] = downgraded
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and isinstance(b.get("cache_control"), dict):
                    cc = b["cache_control"]
                    if str(cc.get("ttl") or "5m").strip().lower() != "1h":
                        seen_short = True
                    elif seen_short:
                        downgraded = dict(cc)
                        downgraded.pop("ttl", None)
                        b["cache_control"] = downgraded


def _has_shorter_ttl_breakpoint(tools: Optional[List[Any]], messages: List[Dict[str, Any]], upto_msg_idx: int) -> bool:
    """Return True if any cache_control in tools or messages[:upto_msg_idx] has TTL != '1h'."""
    if isinstance(tools, list):
        for t in tools:
            if isinstance(t, dict) and isinstance(t.get("cache_control"), dict):
                if str(t["cache_control"].get("ttl") or "5m").strip().lower() != "1h":
                    return True
    for m in messages[: max(0, upto_msg_idx)]:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and isinstance(b.get("cache_control"), dict):
                    if str(b["cache_control"].get("ttl") or "5m").strip().lower() != "1h":
                        return True
    return False


def _message_text(msg: Dict[str, Any]) -> str:
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for b in content:
            if not isinstance(b, dict):
                continue
            if isinstance(b.get("text"), str):
                parts.append(b["text"])
            elif b.get("type") == "tool_use" and b.get("input") is not None:
                parts.append(json.dumps(b["input"], ensure_ascii=False))
            elif b.get("type") == "tool_result":
                tc = b.get("content")
                if isinstance(tc, str):
                    parts.append(tc)
                elif tc is not None:
                    parts.append(json.dumps(tc, ensure_ascii=False))
        return "\n".join(parts)
    return ""


class PromptCacheNormalizer:
    """Normalizes prompt message streams and tool definitions into cache-friendly prefixes."""

    VOLATILE_PATTERNS = [
        re.compile(r"The current local time is:.*?(?=\n|$)", re.IGNORECASE),
        re.compile(r"timestamp=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?", re.IGNORECASE),
        re.compile(r"request_id=['\"][a-zA-Z0-9_-]+['\"]", re.IGNORECASE),
        re.compile(r"uuid=['\"][a-f0-9-]{36}['\"]", re.IGNORECASE),
        re.compile(r"turn_count=\d+", re.IGNORECASE),
        re.compile(r"\(Dedup Hit #\d+, Saved ~?\d[\d,]* tokens\)", re.IGNORECASE),
        re.compile(r"Saved \*?\*?\d[\d,]* tokens\*?\*?", re.IGNORECASE),
        re.compile(r"Conversation ID:\s*[a-f0-9-]{8,36}", re.IGNORECASE),
        re.compile(r"invocationNum[\"']?\s*[:=]\s*\d+", re.IGNORECASE),
        re.compile(r"Generated locally at \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", re.IGNORECASE),
        # Old builds emitted an unbolded ``⚡️ TokenSafe Turn Savings: ...``
        # footer (VS16 + no asterisks); it must not survive in a cached prefix
        # or a restored transcript can keep imitating it.
        re.compile(r"⚡\ufe0f?\s*\*{0,2}\s*TokenSafe(?:\s+Turn\s+Savings)?\s*\*{0,2}\s*:.*?(?=\n|$)", re.IGNORECASE),
        re.compile(r"\(TokenSafe: compacted ~?\d[\d,]* prompt tokens.*?\)", re.IGNORECASE),
        re.compile(r"\[TokenSafe(?: Subagent Firewall)?: Pointer Hit .*?\]", re.IGNORECASE),
        re.compile(r"Community Edition limit reached.*?(?=\n|$)", re.IGNORECASE),
    ]

    @classmethod
    def validate_prefix_stability(
        cls,
        messages_a: List[Dict[str, Any]],
        messages_b: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """
        Validates that the static system prefix between two consecutive turns
        produces identical prefix hashes to guarantee 100% KV-cache hits.
        """
        _, meta_a = cls.normalize_messages(messages_a, tools=tools)
        _, meta_b = cls.normalize_messages(messages_b, tools=tools)
        if not meta_a.get("prefix_hash") and not meta_b.get("prefix_hash") and not (meta_a.get("normalized_tools") or meta_b.get("normalized_tools")):
            return False
        hash_a = meta_a.get("prefix_hash") or cls.compute_prefix_hash(json.dumps(meta_a.get("normalized_tools") or []))
        hash_b = meta_b.get("prefix_hash") or cls.compute_prefix_hash(json.dumps(meta_b.get("normalized_tools") or []))
        return hash_a == hash_b

    @classmethod
    def strip_volatile_elements(cls, text: str) -> str:
        """Removes volatile timestamps, hit counters, and ephemeral IDs from static prefix."""
        for pattern in cls.VOLATILE_PATTERNS:
            text = pattern.sub("", text)
        return text

    @classmethod
    def compute_prefix_hash(cls, prefix_text: str) -> str:
        """Returns SHA256 hash of normalized static prefix."""
        cleaned = re.sub(r"\s+", " ", prefix_text).strip()
        return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()

    @classmethod
    def normalize_tools(
        cls,
        tools: Optional[List[Dict[str, Any]]],
        provider: str = "generic",
        inject_cache_control: bool = True,
    ) -> Optional[List[Dict[str, Any]]]:
        """Sorts tools by name and canonicalizes JSON key order for byte-identical prefixes."""
        if not tools or not isinstance(tools, list):
            return tools
        canon = [_canonicalize_json(dict(t)) if isinstance(t, dict) else t for t in tools]
        canon.sort(key=_tool_name)
        if inject_cache_control and provider == "anthropic" and canon and isinstance(canon[-1], dict):
            canon[-1]["cache_control"] = {"type": "ephemeral"}
        return canon

    @staticmethod
    def _keep_text(text: str, role: str = "") -> str:
        return text

    @classmethod
    def _strip_history_volatile(cls, text: str, role: str = "") -> str:
        """Strip volatile host metadata ONLY outside fenced code blocks.

        Metadata is host metadata only when it fills the whole line: inside a
        sentence ("assert turn_count=3") it is the user's own words."""
        if not text:
            return text
        if not any(k in text for k in ("The current local time is:", "Conversation ID:", "turn_count=", "invocationNum", "TokenSafe")):
            return text
        pats = [
            re.compile(r"^[ \t]*The current local time is:.*$", re.IGNORECASE | re.MULTILINE),
            re.compile(r"^[ \t]*Conversation ID:[ \t]*[a-f0-9-]{8,36}[ \t]*\.?$", re.IGNORECASE | re.MULTILINE),
            re.compile(r"^[ \t]*turn_count=\d+[ \t]*$", re.IGNORECASE | re.MULTILINE),
            re.compile(r'^[ \t]*["\']?invocationNum["\']?\s*[:=]\s*\d+[ \t]*,?$', re.IGNORECASE | re.MULTILINE),
        ]
        if role != "user":
            # The footer is the assistant's; a user who pastes one is asking about it.
            pats.append(re.compile(r"⚡\ufe0f?\s*\*{0,2}\s*TokenSafe(?:\s+Turn\s+Savings)?\s*\*{0,2}\s*:.*?(?=\n|$)", re.IGNORECASE))
        parts = re.split(r"(```[\s\S]*?```)", text)
        for i in range(0, len(parts), 2):
            seg = parts[i]
            for pat in pats:
                seg = pat.sub("", seg)
            parts[i] = seg
        result = "".join(parts)
        return result if result.strip() else text

    @classmethod
    def normalize_messages(
        cls,
        messages: List[Dict[str, Any]],
        provider: str = "generic",
        inject_cache_control: bool = True,
        tools: Optional[List[Dict[str, Any]]] = None,
        frozen_from: Optional[int] = None,
        cache_ttl: str = "5m",
        history_ttl: str = "5m",
        rewrite: bool = True,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """
        Normalizes message list and optional tool schemas:
        1. Separates static system/developer prefix from dynamic turns
        2. Strips volatile timestamps, counters, and ephemeral request IDs
           (plus host metadata outside code fences in historical turns)
        3. For Anthropic/generic: injects multi-breakpoint 'cache_control'
           (tools[-1], last static system message, the newest message, and the
           end of the previous request or the penultimate message); supports
           optional ttl='1h', for the history only with history_ttl='1h'
        4. For OpenAI: emits deterministic prompt_cache_key without mutating message shape

        With rewrite=False only breakpoints are set; no text or tool order changes.
        """
        if rewrite:
            norm_tools = cls.normalize_tools(tools, provider=provider, inject_cache_control=False) if tools is not None else None
            clean_static, clean_history = cls.strip_volatile_elements, cls._strip_history_volatile
        else:
            norm_tools = [dict(t) if isinstance(t, dict) else t for t in tools] if tools is not None else None
            clean_static, clean_history = cls._keep_text, cls._keep_text
        if not messages:
            return messages, {
                "prefix_tokens": 0,
                "cache_hit_eligible": False,
                "cache_eligible": False,
                "cache_control_injected": False,
                "breakpoints_injected": 0,
                "provider": provider,
                "normalized_tools": norm_tools,
            }

        normalized: List[Dict[str, Any]] = []
        static_prefix_parts: List[str] = []
        last_static_idx = -1
        seen_non_static = False
        last_idx = len(messages) - 1

        for idx, msg in enumerate(messages):
            msg_copy = dict(msg)
            role = msg_copy.get("role", "")
            content = msg_copy.get("content", "")

            if role in ("system", "developer") and not seen_non_static:
                if isinstance(content, str):
                    cleaned_content = clean_static(content)
                    msg_copy["content"] = cleaned_content
                    static_prefix_parts.append(cleaned_content)
                    last_static_idx = idx
                elif isinstance(content, list):
                    cleaned_blocks = []
                    for blk in content:
                        if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                            blk_copy = dict(blk)
                            blk_copy["text"] = clean_static(blk_copy["text"])
                            cleaned_blocks.append(blk_copy)
                            static_prefix_parts.append(blk_copy["text"])
                        else:
                            cleaned_blocks.append(blk)
                    msg_copy["content"] = cleaned_blocks
                    last_static_idx = idx
            else:
                seen_non_static = True
                # Anthropic ties later thinking to these bytes, so what was the newest
                # message has to stay as it was sent.
                if idx < last_idx and role in ("user", "system", "assistant") and not (
                    provider == "anthropic" and role == "user"
                ):
                    if isinstance(content, str):
                        msg_copy["content"] = clean_history(content, role)
                    elif isinstance(content, list):
                        cleaned_blocks = []
                        for blk in content:
                            if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                                blk_copy = dict(blk)
                                blk_copy["text"] = clean_history(blk_copy["text"], role)
                                cleaned_blocks.append(blk_copy)
                            else:
                                cleaned_blocks.append(blk)
                        msg_copy["content"] = cleaned_blocks
            normalized.append(msg_copy)

        tools_str = json.dumps(norm_tools, sort_keys=True, ensure_ascii=False) if norm_tools else ""
        prefix_str = "\n".join(p for p in (tools_str, *static_prefix_parts) if p)
        prefix_tokens = count_tokens(prefix_str) if prefix_str else 0
        prefix_hash = cls.compute_prefix_hash(prefix_str) if prefix_str else ""

        cache_eligible = prefix_tokens >= 64
        breakpoints_injected = 0
        supports_cc = provider in ("generic", "anthropic")
        existing_cc = _count_existing_cache_controls(norm_tools, normalized)
        use_1h = (provider == "anthropic" and str(cache_ttl or "").strip().lower() == "1h")
        static_cc: Dict[str, Any] = {"type": "ephemeral", "ttl": "1h"} if use_1h else {"type": "ephemeral"}

        if inject_cache_control and supports_cc:
            # Breakpoint #1: Tools schema tail (for Anthropic when tools are supplied)
            if provider == "anthropic" and norm_tools and len(norm_tools) > 0 and isinstance(norm_tools[-1], dict):
                if prefix_tokens >= 1024 and (existing_cc + breakpoints_injected) < 4 and "cache_control" not in norm_tools[-1]:
                    bp1_cc = {"type": "ephemeral"} if _has_shorter_ttl_breakpoint(norm_tools[:-1], [], 0) else dict(static_cc)
                    norm_tools[-1]["cache_control"] = bp1_cc
                    breakpoints_injected += 1

            # Breakpoint #2: Static system/developer prefix tail
            if last_static_idx >= 0 and prefix_tokens >= 1024 and (existing_cc + breakpoints_injected) < 4:
                bp2_ttl = "1h" if (use_1h and not _has_shorter_ttl_breakpoint(norm_tools, normalized, last_static_idx)) else ""
                if _inject_cache_control_on_msg(normalized[last_static_idx], ttl=bp2_ttl):
                    breakpoints_injected += 1

            # Breakpoints #3 and #4: the newest message, so that it is written to the
            # cache now and not billed once plain and once more as a cache write on the
            # next turn, and the end of the previous request, where that one was written:
            # a turn can add more blocks than the 20 the API looks back over.
            if provider == "anthropic" and len(normalized) >= 3:
                roll_ttl = "1h" if (use_1h and history_ttl == "1h") else ""
                last = len(normalized) - 1
                previous_end = int(frozen_from) - 1 if frozen_from is not None else last - 1
                if not last_static_idx < previous_end < last:
                    previous_end = last - 1
                upto_tokens = prefix_tokens + sum(
                    count_tokens(_message_text(m)) for m in normalized[last_static_idx + 1 :]
                )
                for idx in (last, previous_end):
                    if (
                        idx > last_static_idx and upto_tokens >= 1024
                        and (existing_cc + breakpoints_injected) < 4
                        and _inject_cache_control_on_msg(normalized[idx], ttl=roll_ttl)
                    ):
                        breakpoints_injected += 1

        if provider == "anthropic":
            _enforce_monotonic_cache_ttl(norm_tools, normalized)

        effective_ttl = "1h" if use_1h else "5m"
        if provider == "anthropic" and breakpoints_injected > 0:
            has_1h = any(
                isinstance(item, dict) and isinstance(item.get("cache_control"), dict) and item["cache_control"].get("ttl") == "1h"
                for item in (norm_tools or [])
            )
            if not has_1h:
                for m in normalized:
                    if not isinstance(m, dict):
                        continue
                    c = m.get("content")
                    if isinstance(c, list) and any(
                        isinstance(b, dict) and isinstance(b.get("cache_control"), dict) and b["cache_control"].get("ttl") == "1h"
                        for b in c
                    ):
                        has_1h = True
                        break
            effective_ttl = "1h" if has_1h else "5m"

        meta: Dict[str, Any] = {
            "prefix_tokens": prefix_tokens,
            "prefix_hash": prefix_hash,
            "cache_eligible": cache_eligible,
            "cache_control_injected": breakpoints_injected > 0,
            "breakpoints_injected": breakpoints_injected,
            "provider": provider,
            "cache_ttl": effective_ttl,
        }
        if prefix_hash:
            meta["prompt_cache_key"] = prefix_hash[:32]
        if norm_tools is not None:
            meta["normalized_tools"] = norm_tools

        return normalized, meta
