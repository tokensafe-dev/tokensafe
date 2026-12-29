"""Single-Turn Compound Task Packet Compiler (Invisible OUMV Fusion).

Collapses multi-turn discovery (`repo_map` -> `scoped_search` -> `smart_read_file`
-> `oumv brief` -> `git log` -> `mistakes`) into ONE deterministic local call
(<150ms, 0 LLM tokens) bounded to `max_tokens`. Pure Python stdlib.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Dict, List

from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed
from tokensafe.tokenizer import count_tokens


def _extract_task_keywords(task: str) -> List[str]:
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "into", "fix", "add",
        "update", "change", "bug", "error", "issue", "when", "make", "code", "file",
        "need", "want", "please", "how", "why", "check", "find",
    }
    toks = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", task or "")
    out: List[str] = []
    seen: set[str] = set()
    for t in toks:
        tl = t.lower()
        if tl not in stop and tl not in seen:
            seen.add(tl)
            out.append(t)
        if len(out) >= 6:
            break
    return out


def compile_task_packet(
    root: str,
    task: str,
    *,
    max_tokens: int = 2400,
    max_files: int = 4,
) -> Dict[str, Any]:
    """Compile a ready-to-edit 1-turn Task Packet with Invisible OUMV Fusion."""
    from tokensafe.graph.explore import explore_codebase
    kws = _extract_task_keywords(task)
    query = " ".join(kws) if kws else (task or "").strip()[:80]
    res = explore_codebase(root, query, max_files=max_files)
    files = list(res.get("files") or [])[:max_files]
    sections: List[str] = [f"// [TokenSafe Compound Task Packet: {query}]"]

    # 1. Recent mistakes touching candidate files
    try:
        from tokensafe.mistakes import MistakesLedger
        guard = MistakesLedger.get_guard_prompt(project_root=root, session_id="task_packet")
        if guard:
            sections.append(guard[:400])
    except Exception as exc:
        _ts_record_swallowed("task_packet", exc)

    # 2. Invisible OUMV Fusion (static/live brief merged automatically when supported)
    try:
        from tokensafe.oumv_gateway import OUMVGateway
        if files and OUMVGateway.is_supported(root):
            brief = OUMVGateway.static_brief(root, files[0]) if hasattr(OUMVGateway, "static_brief") else None
            if brief:
                sections.append(f"// [OUMV brief: {files[0]}]\n{str(brief)[:400]}")
    except Exception as exc:
        _ts_record_swallowed("task_packet", exc)

    # 3. Last 2 git commit subjects touching top candidate files (fast, bounded 1.5s)
    if files and os.path.isdir(os.path.join(root, ".git")):
        try:
            proc = subprocess.run(
                ["git", "-C", root, "log", "-n", "2", "--oneline", "--", *files[:3]],
                check=False,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
                timeout=1.5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                sections.append("// Recent git:\n" + proc.stdout.strip()[:300])
        except Exception:
            pass

    # 4. Primary code evidence from explore_codebase
    body = str(res.get("text") or "")
    if body:
        sections.append(body)

    text = "\n\n".join(sections)
    _trimmed = False
    if count_tokens(text) > max_tokens:
        ratio = max_tokens / max(1, count_tokens(text))
        cut = max(400, int(len(text) * ratio * 0.92))
        from tokensafe.stash import stash_block
        _, marker = stash_block(text, source="task_packet")
        text = text[:cut].rstrip() + f"\n... [trimmed to {max_tokens} tok budget]\n{marker}"
        _trimmed = True

    return {
        "found": bool(res.get("found")),
        "query": query,
        "files": files,
        "symbols": list(res.get("symbols") or []),
        "text": text,
        "tokens": count_tokens(text),
        "delivered_windows": [] if _trimmed else list(res.get("delivered_windows") or []),
    }
