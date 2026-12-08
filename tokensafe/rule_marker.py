"""Does this host already carry the full rule block in its global instructions?

The SessionStart hook used to re-send the 5.3 KB directive block on every
session, while the installer had already written the same rules into the
host's global AGENTS.md / CLAUDE.md. The hook now skips the block when the
installed copy is current, and sends only the dynamic state.

A *pointer* block (project-level rule files when the global one is current)
carries the same version marker, so the marker alone is not proof: the file
must also contain a fingerprint sentence that only the full rule has.
"""

from __future__ import annotations

import os
from typing import List

HOME = os.path.expanduser("~")

# Only the full rule carries this sentence; POINTER_RULE does not.
FULL_RULE_FINGERPRINT = "Zero Hardcoded Fallbacks"

_AGENT_RULE_FILES = {
    "zcode": ("~/.zcode/AGENTS.md",),
    "claude_code": ("~/.claude/CLAUDE.md",),
    "codex": ("~/.codex/AGENTS.md",),
    "kimi": ("~/.kimi-code/AGENTS.md",),
    "cursor": ("~/.cursor/rules/tokensafe.mdc", "~/.cursorrules"),
    "windsurf": ("~/.codeium/windsurf/memories/global_rules.md",),
    "gemini": ("~/.gemini/GEMINI.md", "~/.gemini/antigravity/GEMINI.md"),
}

_ALIASES = {
    "claude": "claude_code",
    "claude-code": "claude_code",
    "claudecode": "claude_code",
    "kimi-code": "kimi",
    "kimi_code": "kimi",
    "antigravity": "gemini",
}


def rule_files_for(agent: str) -> List[str]:
    """Absolute global rule files the given host reads, in priority order."""
    key = _ALIASES.get((agent or "").strip().lower(), (agent or "").strip().lower())
    return [os.path.expanduser(p) for p in _AGENT_RULE_FILES.get(key, ())]


def rule_block_current(agent: str, version: str = "") -> bool:
    """True when a global rule file for `agent` carries THIS engine's full block."""
    if not version:
        try:
            from tokensafe.version_checker import CURRENT_VERSION
            version = CURRENT_VERSION
        except Exception:
            return False
    marker = f"<!-- tokensafe:rules v{version} -->"
    for path in rule_files_for(agent):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        if marker in text and FULL_RULE_FINGERPRINT in text:
            return True
    return False
