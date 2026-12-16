"""Modular agent installer package."""

from tokensafe.install._shared import (
    RESET, BOLD, GREEN, CYAN, YELLOW, RED, DIM, HOME, PROJECT_ROOT, MCP_SERVER_PATH, PYTHON_BIN, BUNDLED_SKILLS, LEGACY_SKILL_NAMES, SKILL_COPY_MARKER, _app_data_dir, POINTER_RULE, CURSOR_MDC_HEADER, AGENTS_REGISTRY, _DEFAULT_DETECT_PATHS, _has_vscode_extension, STABLE_LINK_NAME, AGENTS_SYNC_MARKER, SELF_HEAL_LOCK, SELF_HEAL_LOCK_STALE_SECONDS, PROXY_OPT_OUT_FILE, _tokensafe_home, _asset_root, _win_long, _is_dir_link, _same_path, _remove_dir_link, _replace_dir_link, ensure_stable_root, _read_text_file, _engine_version, UNIFIED_TOKENSAFE_RULE, quote_hook_command,
)
from tokensafe.install.repair import AgentInstaller, main

__all__ = [
    "AGENTS_REGISTRY",
    "AgentInstaller",
    "BUNDLED_SKILLS",
    "HOME",
    "MCP_SERVER_PATH",
    "PROJECT_ROOT",
    "PYTHON_BIN",
    "UNIFIED_TOKENSAFE_RULE",
    "ensure_stable_root",
    "main",
]
