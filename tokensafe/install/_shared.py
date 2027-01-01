"""Shared constants, registry definitions, and facade helpers for ``tokensafe.install``."""

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from tokensafe.agent_rules import UNIFIED_TOKENSAFE_RULE
from tokensafe.win_paths import quote_hook_command


def fget(name: str, fallback: Any) -> Any:
    """Resolve ``name`` through ``tokensafe.installer`` facade so test patches apply."""
    mod = sys.modules.get("tokensafe.installer")
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return fallback


def fset(name: str, value: Any) -> None:
    """Update ``name`` on the ``tokensafe.installer`` facade if loaded."""
    mod = sys.modules.get("tokensafe.installer")
    if mod is not None:
        mod.__dict__[name] = value


def get_installer() -> Any:
    """Resolve ``AgentInstaller`` through facade without circular import."""
    mod = sys.modules.get("tokensafe.installer")
    if mod is not None and "AgentInstaller" in mod.__dict__:
        return mod.__dict__["AgentInstaller"]
    from tokensafe.install.repair import AgentInstaller

    return AgentInstaller

RESET = "\033[0m"


BOLD = "\033[1m"


GREEN = "\033[32m"


CYAN = "\033[36m"


YELLOW = "\033[33m"


RED = "\033[31m"


DIM = "\033[2m"


HOME = os.path.expanduser("~")


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


MCP_SERVER_PATH = os.path.join(PROJECT_ROOT, "tokensafe", "mcp_server.py")


PYTHON_BIN = sys.executable


BUNDLED_SKILLS = ("tokensafe-context", "oumv-protocol", "blender")


LEGACY_SKILL_NAMES = ("token-optimizer",)


SKILL_COPY_MARKER = ".tokensafe-managed"


def _app_data_dir(*parts: str) -> str:
    if fget("sys", sys).platform == "darwin":
        base = fget("os", os).path.join(fget("HOME", HOME), "Library", "Application Support")
    elif fget("sys", sys).platform == "win32":
        base = fget("os", os).environ.get("APPDATA") or fget("os", os).path.join(fget("HOME", HOME), "AppData", "Roaming")
    else:
        base = fget("os", os).environ.get("XDG_CONFIG_HOME") or fget("os", os).path.join(fget("HOME", HOME), ".config")
    return fget("os", os).path.join(base, *parts)


POINTER_RULE = (
    "## TOKENSAFE GRAPH-FIRST OPTIMIZATION PROTOCOL\n"
    "The full protocol is installed globally in the agent-level instructions "
    "(~/.zcode/AGENTS.md, ~/.claude/CLAUDE.md, ~/.codex/AGENTS.md, ~/.kimi-code/AGENTS.md) and applies to this project. "
    "Core tools: `tokensafe:repo_map(view='graph'|'api'|'tree')` for architecture & directory trees, "
    "`tokensafe:scoped_search` (single or `queries` batch, never raw grep/find), `tokensafe:smart_read_file` (symbol, `targets` bundle, or `.d.ts` `package_name`), "
    "`tokensafe:apply_edits` for edits and text-free structural changes (`op='delete'|'move'|'rename'`), `tokensafe:oumv` (first on OUMV-supported React/Vue/Solid/Angular/Next, Go/Gin+Chi, FastAPI/Starlette (Flask/Django via explicit WSGI mount), Express/Fastify/Elysia, Spring/Laravel, ASP.NET Core — live or static offline; when the brief says `runtime: LIVE`, observe/understand/verify first; check `status` in mixed monorepos), "
    "`tokensafe:session_context(action='budget'|'compact'|'prune'|'mistakes'|'remember'|'recall'|'recall_transcript')` for context, memory & anti-stuck hygiene, and "
    "`tokensafe:run_helper(action='sanitize'|'guard'|'diff'|'deps'|'web'|'expand'|'image'|'compress'|'dict'|'bundle-probe'|'compute'|'review')` "
    "(string catalogs: `dict lint --locale <l>`, then `dict apply`, never read whole catalogs); "
    "never hardcode secret fallbacks; on tool-using turns append the `⚡ **TokenSafe**` footer that ends the last TokenSafe tool result (or the same `footer` from `session_context(action='turn')`); print `MCP not attached` only when the tool is absent from your tool list.\n"
)


CURSOR_MDC_HEADER = (
    "---\n"
    "description: TokenSafe token economy, graph-first navigation and context optimization protocol\n"
    "globs: *\n"
    "alwaysApply: true\n"
    "---\n\n"
)


AGENTS_REGISTRY = {
    "antigravity": {
        "name": "Google Antigravity",
        "type": "plugin",
        "target_path": os.path.join(HOME, ".gemini", "config", "plugins", "tokensafe"),
        "legacy_path": os.path.join(HOME, ".gemini", "config", "plugins", "agy-token-optimizer"),
        "detect_path": os.path.join(HOME, ".gemini")
    },
    "claude_desktop": {
        "name": "Claude Desktop",
        "type": "mcp_json",
        "config_path": _app_data_dir("Claude", "claude_desktop_config.json"),
        "detect_path": _app_data_dir("Claude")
    },
    "cursor": {
        "name": "Cursor",
        "type": "cursor_env",
        "config_path": os.path.join(HOME, ".cursor", "mcp.json"),
        "skills_path": os.path.join(HOME, ".cursor", "skills", "tokensafe-context"),
        "rules_path": os.path.join(HOME, ".cursor", "rules", "tokensafe.mdc"),
        "extension_path": os.path.join(HOME, ".cursor", "extensions", "tokensafe-1.0.0"),
        "detect_path": os.path.join(HOME, ".cursor")
    },
    # Grok Build is Cursor under a new name: same bundle id, same
    # `~/Library/Application Support/Cursor` state and the same `.cursor/mcp.json`
    # (its TUI additionally reads `~/.grok/config.toml` and compat-loads this
    # file), so the MCP wiring is shared and only detection is its own.
    "grok": {
        "name": "Grok Build (Cursor)",
        "type": "cursor_env",
        "config_path": os.path.join(HOME, ".cursor", "mcp.json"),
        "skills_path": os.path.join(HOME, ".cursor", "skills", "tokensafe-context"),
        "rules_path": os.path.join(HOME, ".cursor", "rules", "tokensafe.mdc"),
        "extension_path": os.path.join(HOME, ".cursor", "extensions", "tokensafe-1.0.0"),
        "detect_path": os.path.join(HOME, ".grok")
    },
    "windsurf": {
        "name": "Windsurf",
        "type": "mcp_json",
        "config_path": os.path.join(HOME, ".codeium", "windsurf", "mcp_config.json"),
        "rules_path": os.path.join(HOME, ".codeium", "windsurf", "memories", "global_rules.md"),
        "detect_path": os.path.join(HOME, ".codeium", "windsurf")
    },
    "cline": {
        "name": "Cline / Roo Code (VS Code)",
        "type": "mcp_json",
        "config_path": _app_data_dir("Code", "User", "globalStorage", "saoudrizwan.claude-dev", "settings", "cline_mcp_settings.json"),
        "rules_path": _app_data_dir("Code", "User", "globalStorage", "saoudrizwan.claude-dev", "settings", "Rule_TokenSafe.md"),
        "detect_path": _app_data_dir("Code", "User", "globalStorage", "saoudrizwan.claude-dev")
    },
    "claude_code": {
        "name": "Claude Code CLI",
        "type": "claude_md",
        "config_path": os.path.join(HOME, ".claude.json"),
        "agents_md_path": os.path.join(HOME, ".claude", "CLAUDE.md"),
        "skills_path": os.path.join(HOME, ".claude", "skills", "tokensafe-context"),
        "detect_path": os.path.join(HOME, ".claude")
    },
    "codex": {
        "name": "OpenAI Codex",
        "type": "codex_toml",
        "config_path": os.path.join(HOME, ".codex", "config.toml"),
        "skills_path": os.path.join(HOME, ".codex", "skills", "tokensafe-context"),
        "agents_md_path": os.path.join(HOME, ".codex", "AGENTS.md"),
        "plugin_path": os.path.join(HOME, ".codex", "plugins", "tokensafe"),
        "detect_path": os.path.join(HOME, ".codex")
    },
    "copilot": {
        "name": "GitHub Copilot",
        "type": "copilot_json",
        "config_path": os.path.join(HOME, ".copilot", "mcp-config.json"),
        "detect_path": os.path.join(HOME, ".copilot")
    },
    "zcode": {
        "name": "ZCode (Z.ai Code)",
        "type": "zcode_json",
        "config_path": os.path.join(HOME, ".zcode", "cli", "config.json"),
        "skills_path": os.path.join(HOME, ".zcode", "skills", "tokensafe-context"),
        "plugin_path": os.path.join(HOME, ".zcode", "cli", "plugins", "tokensafe"),
        "agents_md_path": os.path.join(HOME, ".zcode", "AGENTS.md"),
        "detect_path": os.path.join(HOME, ".zcode")
    },
    "kimi": {
        "name": "Kimi Code",
        "type": "kimi_plugin",
        "config_path": os.path.join(HOME, ".kimi-code", "mcp.json"),
        "installed_json_path": os.path.join(HOME, ".kimi-code", "plugins", "installed.json"),
        "managed_plugin_path": os.path.join(HOME, ".kimi-code", "plugins", "managed", "tokensafe"),
        "skills_path": os.path.join(HOME, ".kimi-code", "skills", "tokensafe-context"),
        "agents_md_path": os.path.join(HOME, ".kimi-code", "AGENTS.md"),
        "detect_path": os.path.join(HOME, ".kimi-code")
    }
}


_DEFAULT_DETECT_PATHS = {k: v["detect_path"] for k, v in AGENTS_REGISTRY.items()}


def _has_vscode_extension(prefixes: Tuple[str, ...]) -> bool:
    ext_root = fget("os", os).path.join(fget("HOME", HOME), ".vscode", "extensions")
    if fget("os", os).path.isdir(ext_root):
        try:
            for entry in fget("os", os).listdir(ext_root):
                low = entry.lower()
                if any(low.startswith(p) for p in prefixes):
                    return True
        except OSError:
            pass
    return False


STABLE_LINK_NAME = "current"


AGENTS_SYNC_MARKER = "agents_synced_version"


SELF_HEAL_LOCK = ".self_heal.lock"


SELF_HEAL_LOCK_STALE_SECONDS = 600


PROXY_OPT_OUT_FILE = "proxy_opt_out.json"


def _tokensafe_home() -> str:
    return fget("os", os).environ.get("TOKENSAFE_HOME") or fget("os", os).path.join(fget("HOME", HOME), ".tokensafe")


def _asset_root() -> str:
    """Where hooks/skills/manifests live for this install layout.

    npm and .exe trees carry them at the package root; a pip wheel ships
    them inside ``tokensafe/_bundle`` (see setup.py)."""
    if fget("os", os).path.isfile(fget("os", os).path.join(fget("PROJECT_ROOT", PROJECT_ROOT), "mcp_config.json")):
        return fget("PROJECT_ROOT", PROJECT_ROOT)
    bundle = fget("os", os).path.join(fget("PROJECT_ROOT", PROJECT_ROOT), "tokensafe", "_bundle")
    return bundle if fget("os", os).path.isdir(bundle) else fget("PROJECT_ROOT", PROJECT_ROOT)


def _win_long(path: str) -> str:
    """Extended-length prefix for Windows when a path approaches MAX_PATH.

    Only long paths get the prefix: it changes ``os.path`` semantics for
    relative and UNC edge cases, so short paths stay untouched."""
    if fget("os", os).name != "nt" or not path:
        return path
    absolute = fget("os", os).path.abspath(path)
    if absolute.startswith("\\\\?\\"):
        return absolute
    if len(absolute) < 240:
        return path
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def _is_dir_link(path: str) -> bool:
    """A symlink or (Windows) a directory junction."""
    try:
        if fget("os", os).path.islink(path):
            return True
        isjunction = getattr(fget("os", os).path, "isjunction", None)
        if isjunction is not None:
            return bool(isjunction(path))
        if fget("os", os).name == "nt":
            # Python < 3.12 has no os.path.isjunction. A junction is a
            # reparse point of MOUNT_POINT type; rmtree would follow it.
            import stat as _stat

            st = fget("os", os).lstat(path)
            attrs = getattr(st, "st_file_attributes", 0)
            tag = getattr(st, "st_reparse_tag", 0)
            return bool(
                attrs & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                and tag == getattr(_stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
            )
        return False
    except OSError:
        return False


def _same_path(a: str, b: str) -> bool:
    try:
        return fget("os", os).path.normcase(fget("os", os).path.realpath(a)) == fget("os", os).path.normcase(fget("os", os).path.realpath(b))
    except (OSError, ValueError):
        return False


def _remove_dir_link(path: str) -> None:
    """Removes a symlink/junction without ever touching a real directory."""
    try:
        fget("os", os).unlink(path)
    except OSError:
        fget("os", os).rmdir(path)  # Windows directory symlink / junction


def _replace_dir_link(link: str, target: str) -> bool:
    """Atomically points ``link`` at ``target`` (temp link + rename).

    Windows cannot rename over an existing directory link and may lack the
    symlink privilege: the old link is removed first there, and a junction
    (no privilege needed) is the fallback."""
    tmp = f"{link}.tmp.{fget('os', os).getpid()}"
    try:
        if fget("os", os).path.lexists(tmp):
            fget("_remove_dir_link", _remove_dir_link)(tmp)
    except OSError:
        pass
    try:
        fget("os", os).symlink(target, tmp, target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError):
        if fget("os", os).name != "nt":
            return False
        try:
            import _winapi
            if fget("os", os).path.lexists(link):
                fget("_remove_dir_link", _remove_dir_link)(link)
            getattr(_winapi, "CreateJunction")(target, link)
            return True
        except Exception:
            return False
    try:
        fget("os", os).replace(tmp, link)
        return True
    except OSError:
        if fget("os", os).name == "nt":
            try:
                if fget("_is_dir_link", _is_dir_link)(link):
                    fget("_remove_dir_link", _remove_dir_link)(link)
                fget("os", os).replace(tmp, link)
                return True
            except OSError:
                pass
        try:
            fget("_remove_dir_link", _remove_dir_link)(tmp)
        except OSError:
            pass
        return False


def _keeps_released_root(link: str, root: str) -> bool:
    """True when re-pointing ``link`` at ``root`` would swap a working released
    package for a linked git worktree.

    A worktree is a scratch checkout that is deleted with its branch. One
    self-heal or test run started in it used to move every agent host onto
    it, and removing the worktree then broke all hooks and MCP servers."""
    if not os.path.isfile(os.path.join(root, ".git")):
        return False  # a linked worktree has a .git file, a clone a directory
    target = os.path.realpath(link)
    return (os.path.isfile(os.path.join(target, "tokensafe", "mcp_server.py"))
            and not os.path.lexists(os.path.join(target, ".git")))


def ensure_stable_root(package_root: Optional[str] = None, explicit: bool = False) -> str:
    """Returns the version-independent path agents should reference.

    ``<TOKENSAFE_HOME>/current`` when that link points (or could be re-pointed)
    at ``package_root``; the real package root otherwise (a real directory
    already sits there, links are unsupported, or the package itself lives at
    or above TOKENSAFE_HOME, e.g. a git clone at ~/.tokensafe, which would make
    the link point at its own parent).

    A link to a released package is moved to a linked git worktree only when
    ``explicit`` is set (`tokensafe install` / `tokensafe repair` typed there)."""
    root = package_root or fget("PROJECT_ROOT", PROJECT_ROOT)
    if fget("_asset_root", _asset_root)() != fget("PROJECT_ROOT", PROJECT_ROOT) and fget("os", os).path.normcase(fget("os", os).path.abspath(root)) == fget("os", os).path.normcase(fget("os", os).path.abspath(fget("PROJECT_ROOT", PROJECT_ROOT))):
        # pip layout: site-packages is the package root and the bundle lives
        # inside it; a stable link to a venv path would dangle on recreation.
        return fget("PROJECT_ROOT", PROJECT_ROOT)
    if fget("os", os).environ.get("TOKENSAFE_NO_STABLE_LINK", "").strip().lower() in ("1", "true", "yes"):
        return root
    home = fget("_tokensafe_home", _tokensafe_home)()
    link = fget("os", os).path.join(home, fget("STABLE_LINK_NAME", STABLE_LINK_NAME))
    try:
        real_root = fget("os", os).path.normcase(fget("os", os).path.realpath(root))
        real_home = fget("os", os).path.normcase(fget("os", os).path.realpath(home))
        if real_home == real_root or real_home.startswith(real_root.rstrip(fget("os", os).sep) + fget("os", os).sep):
            return root
        if fget("_is_dir_link", _is_dir_link)(link):
            if fget("_same_path", _same_path)(link, root):
                return link
            if not explicit and _keeps_released_root(link, root):
                return link
        elif fget("os", os).path.lexists(link):
            return root  # not ours: never replace a real file/directory
        fget("os", os).makedirs(home, exist_ok=True)
        if fget("_replace_dir_link", _replace_dir_link)(link, real_root if fget("os", os).name != "nt" else fget("os", os).path.realpath(root)):
            return link
    except OSError:
        pass
    return root


def _read_text_file(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _engine_version() -> str:
    try:
        from tokensafe.version_checker import CURRENT_VERSION
        return str(CURRENT_VERSION)
    except Exception:
        return ""

