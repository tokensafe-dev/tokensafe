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

# Only the full rule carries one of these markers; POINTER_RULE does not.
FULL_RULE_FINGERPRINT = "Zero Hardcoded Fallbacks"
FULL_RULE_FINGERPRINTS = (
    "Zero Hardcoded Fallbacks",
    "TOKENSAFE GRAPH-FIRST PROTOCOL",
)

_AGENT_RULE_FILES = {
    "zcode": ("~/.zcode/AGENTS.md",),
    "claude_code": ("~/.claude/CLAUDE.md",),
    "codex": ("~/.codex/AGENTS.md",),
    "kimi": ("~/.kimi-code/AGENTS.md",),
    "cursor": ("~/.cursor/rules/tokensafe.mdc", "~/.cursorrules"),
    "windsurf": ("~/.codeium/windsurf/memories/global_rules.md",),
    "gemini": (
        "~/.gemini/GEMINI.md",
        "~/.gemini/antigravity/GEMINI.md",
        "~/.gemini/antigravity/global_rules.md",
    ),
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


def _has_full_rule_fingerprint(text: str) -> bool:
    low = (text or "").lower()
    return any(fp.lower() in low for fp in FULL_RULE_FINGERPRINTS)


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
        if marker in text and _has_full_rule_fingerprint(text):
            return True
    return False


def rule_block_major_current(agent: str, version: str = "") -> bool:
    """True when a global rule file carries a full block for this MAJOR version.

    Avoids re-injecting ~5 KB of duplicate SessionStart directives on every
    patch release (e.g. v6.0.0 -> v6.0.2) while keeping rule_block_current()
    strict for installers/upgrades.
    """
    if not version:
        try:
            from tokensafe.version_checker import CURRENT_VERSION
            version = CURRENT_VERSION
        except Exception:
            return False
    major = str(version).lstrip("v").split(".", 1)[0].strip()
    if not major.isdigit():
        return False
    prefix = f"<!-- tokensafe:rules v{major}."
    for path in rule_files_for(agent):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        if prefix in text and _has_full_rule_fingerprint(text):
            return True
    return False
