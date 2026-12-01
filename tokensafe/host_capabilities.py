"""Per-host capability matrix for TokenSafe features.

One table answers "what can this host actually enforce?" so the installer
registers only events the host contract supports and ``tokensafe doctor`` can
report the truth instead of a wish list.

Feature keys
------------
hooks               Lifecycle-hook surface installed by TokenSafe.
precompact          Host emits a PreCompact event we can hook.
postcompact         Host emits a PostCompact event we can hook.
session_injection   SessionStart can carry additional context.
prompt_injection    UserPromptSubmit can carry additional context.
statusline          Host exposes a status-line surface.
transcript          Transcript file exists and is parseable by the engine.
compaction_fallback The usage ledger can infer a compaction from prompt shrink.
"""

from __future__ import annotations

from typing import Any, Dict, List

HOST_CAPABILITIES: Dict[str, Dict[str, Any]] = {
    "claude_code": {
        "name": "Claude Code CLI",
        "hooks": True,
        "precompact": True,
        "postcompact": True,
        "session_injection": True,
        "prompt_injection": True,
        "statusline": True,
        "transcript": True,
        "compaction_fallback": True,
    },
    "zcode": {
        "name": "ZCode (Z.ai Code)",
        "hooks": True,
        "precompact": False,
        "postcompact": False,
        "session_injection": True,
        "prompt_injection": True,
        "statusline": False,
        "transcript": True,
        "compaction_fallback": True,
    },
    "kimi": {
        "name": "Kimi Code",
        "hooks": True,
        "precompact": False,
        "postcompact": False,
        "session_injection": True,
        "prompt_injection": True,
        "statusline": False,
        "transcript": True,
        "compaction_fallback": True,
    },
    "antigravity": {
        "name": "Google Antigravity",
        "hooks": True,
        "precompact": False,
        "postcompact": False,
        "session_injection": True,
        "prompt_injection": True,
        "statusline": False,
        "transcript": True,
        "compaction_fallback": True,
    },
    "cursor": {
        "name": "Cursor",
        "hooks": True,
        "precompact": False,
        "postcompact": False,
        "session_injection": False,
        "prompt_injection": False,
        "statusline": False,
        "transcript": True,
        "compaction_fallback": True,
    },
    "codex": {
        "name": "OpenAI Codex",
        "hooks": False,
        "precompact": False,
        "postcompact": False,
        "session_injection": False,
        "prompt_injection": False,
        "statusline": False,
        "transcript": True,
        "compaction_fallback": True,
    },
    "claude_desktop": {
        "name": "Claude Desktop",
        "hooks": False,
        "precompact": False,
        "postcompact": False,
        "session_injection": False,
        "prompt_injection": False,
        "statusline": False,
        "transcript": False,
        "compaction_fallback": False,
    },
    "windsurf": {
        "name": "Windsurf",
        "hooks": False,
        "precompact": False,
        "postcompact": False,
        "session_injection": False,
        "prompt_injection": False,
        "statusline": False,
        "transcript": False,
        "compaction_fallback": False,
    },
    "cline": {
        "name": "Cline / Roo Code",
        "hooks": False,
        "precompact": False,
        "postcompact": False,
        "session_injection": False,
        "prompt_injection": False,
        "statusline": False,
        "transcript": False,
        "compaction_fallback": False,
    },
    "copilot": {
        "name": "GitHub Copilot",
        "hooks": False,
        "precompact": False,
        "postcompact": False,
        "session_injection": False,
        "prompt_injection": False,
        "statusline": False,
        "transcript": False,
        "compaction_fallback": False,
    },
}

# Aliases used by hooks and CLI entry points.
ALIASES = {
    "claude": "claude_code",
    "claude-code": "claude_code",
    "kimi_code": "kimi",
    "kimi-code": "kimi",
    "agy": "antigravity",
    "roo": "cline",
    "roo_code": "cline",
    "cline_roo": "cline",
}


def canonical(host: str) -> str:
    key = (host or "").strip().lower().replace(" ", "_")
    return ALIASES.get(key, key)


def capabilities(host: str) -> Dict[str, Any]:
    """Capability dict for a host; unknown hosts answer all-False."""
    return dict(HOST_CAPABILITIES.get(canonical(host), {}))


def supports(host: str, feature: str) -> bool:
    return bool(capabilities(host).get(feature, False))


def matrix_rows() -> List[Dict[str, Any]]:
    """Stable rows for doctor/README rendering."""
    rows = []
    for key, caps in HOST_CAPABILITIES.items():
        rows.append({"host": key, **caps})
    return rows


def summarize(host: str) -> str:
    """One-line human summary used by `tokensafe doctor`."""
    caps = capabilities(host)
    if not caps:
        return f"{host}: unknown host"
    enabled = [name for name in (
        "precompact", "postcompact", "session_injection", "prompt_injection",
        "statusline", "transcript", "compaction_fallback",
    ) if caps.get(name)]
    return f"{caps.get('name', host)}: hooks={bool(caps.get('hooks'))} · " + ", ".join(enabled)
