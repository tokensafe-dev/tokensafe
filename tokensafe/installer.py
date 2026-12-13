"""
Universal Interactive Agent Installer for TokenSafe.
Scans and automatically configures MCP integration for:
- Google Antigravity
- Claude Desktop
- Cursor
- Windsurf
- Cline / Roo Code (VS Code)
- OpenAI Codex
- Z.ai Code
"""

import os
import sys
import json
import hashlib
import shutil
import re
import shlex
from tokensafe.win_paths import quote_hook_command
import signal
import subprocess
import time
from urllib.parse import urlparse
from typing import Dict, List, Any, Optional, Tuple

RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[32m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
RED = "\033[31m"
DIM = "\033[2m"

HOME = os.path.expanduser("~")
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
MCP_SERVER_PATH = os.path.join(PROJECT_ROOT, "tokensafe", "mcp_server.py")
PYTHON_BIN = sys.executable

# Skills shipped in <package>/skills/ and linked into every agent that gets
# tokensafe-context. A registry entry's skills_path names that first link;
# the other skills land beside it in the same skills directory. oumv-protocol is a
# copy of oumv/skills/oumv-protocol (scripts/sync_oumv_skill.py keeps them equal).
BUNDLED_SKILLS = ("tokensafe-context", "oumv-protocol", "blender")
# Skill directory names that older installs left behind; removed when they are
# ours (a link into a tokensafe package or a marked copy), never when the user
# installed a skill of that name from another project.
LEGACY_SKILL_NAMES = ("token-optimizer",)
# Written into a skill directory the installer had to copy (no symlink support),
# so uninstall can tell its own copy from a user's directory of the same name.
SKILL_COPY_MARKER = ".tokensafe-managed"

def _app_data_dir(*parts: str) -> str:
    if sys.platform == "darwin":
        base = os.path.join(HOME, "Library", "Application Support")
    elif sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.join(HOME, "AppData", "Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config")
    return os.path.join(base, *parts)

UNIFIED_TOKENSAFE_RULE = """
## TOKENSAFE GRAPH-FIRST OPTIMIZATION PROTOCOL
A host re-sends its tool surface on every request, so each tool below exists to make one kind of work cheaper than its raw form. Use it for that work, and skip it when the task already names the target.

1. **Search (`scoped_search`)**: for a keyword, symbol or config lookup use `query` + `scope` (or `queries=[...]`, up to 20 at once); the guard blocks a raw `grep`/`rg`/`find` over a source tree because an unbounded match list costs more than the hits, while a search of one named existing file is fine. Pass `root`/`cwd` when the target repo is not the session root: a 0-match or `partial` scan means the wrong root or too wide a scope, not absent code.
2. **Read (`smart_read_file`)**: ask for the unit you need and get the declaration with its line range instead of the file — `(path, symbol)`, `targets=[{path, symbol}]` for 2-8 at once, `package_name`+`symbol` for third-party `.d.ts`, `endpoint='POST /api/x'` for a route's handler. `dep_mode='signature'` keeps dependencies inert, `force_full=true` after a pointer hit or a compaction (the restore card names what to re-read). Never re-read an unchanged file: reuse the skeleton or the pointer.
3. **Map (`repo_map`)**: `view='graph'` answers how a repo is shaped (God Nodes, <250 tokens), `view='api'` lists exported types, `view='tree'` replaces `ls -la`. Skip it when the task already names the failing endpoint, symbol or file.
4. **Edit (`apply_edits` / `edit_file`)**: send the smallest hunk that states the change. `start_line`/`end_line` from the slice header (`// --- Lx-Ly`) replace exactly those lines with no old text, and a range this session never received is refused (read it, or pass `allow_unread_range=true`); a repeated `target` is rejected with its occurrence lines, so retry scoped to them. `delete_range`/`move_range`/`rename_symbol` carry no source text, which makes them the safe shape for structural changes and for quote-dense code: one hunk per call, and after `could not be parsed as JSON` retry a line range with no target. A hunk may take its text from `replacement_file` (a path, cap 256 KB). `verify` runs the project-declared test command and returns the verdict in the same call, so do not re-run the suite; use `verify='off'` for a slow one. If a native Edit answers "file has not been read yet", call the host's own Read once and retry: that registry does not see MCP reads. Never `sed -i`, `perl -i` or `2>/dev/null`.
5. **Tests & output**: Run tests via 'tokensafe tests [cmd]' or 'tokensafe wrap "<cmd>"' (auto-detects the project runner; 1-line verdict with rc preserved). Never leave `vitest`/`jest`/`bun` in watch mode.
6. **Context (`session_context`)**: the harness measures the window and warns once per band at the fold threshold; on `warning`/`critical` call `compact` to fold past turns before continuing. `budget` is for a figure on demand and only `measurement: 'measured'` justifies `compact` (`estimated`/`unknown` are floors). `prune` drops superseded reads, `mistakes` is worth one call before retrying a dead end, `recall`/`recall_transcript` answer why an earlier choice was made, `metrics` or `tokensafe stats` show savings. When the user rejects an approach or states a constraint ("не надо", "instead of", "because"), record their reason at that moment with `remember(kind='decision', text='chose X because Y')` — not a retelling of your own prose; agent guesses go to the confirm queue (brief line `memory pending`), never straight into decisions.
7. **Secret Leak Prevention (Zero Hardcoded Fallbacks)**: never hardcode real keys, API secrets or webhook secrets as fallback arguments in `os.environ.get()`, `os.getenv()` or `process.env`. When blocked, state `🛡️ **TokenSafe Security Guard**: Prevented secret / private key leak into git (<target_file>: <details>)`.
8. **Proof-of-Savings Footer (strictly English)**: on every tool-using turn call `session_context(action='turn')` once at the end and append its `footer` field verbatim. The footer labels the Session split (`measured + est.`) and may include `ctx <peak>/<window>` after the context block; never quote `Session` as if it were measured-only. Print "MCP not attached" only when `session_context` is absent from your advertised tool list; if the call fails, say `turn boundary unknown` and do not invent numbers.
9. **OUMV (`oumv`)**: when the routing brief marks the workspace OUMV-supported, call `action='brief'` before a first read, `action='status'` only when the root or stack is unknown, and `action='understand', query='impact'` before edits. When the brief says `runtime: LIVE`, `action='observe'|'understand'` answers route/component/state questions and `action='verify'` checks an edit; `smart_read_file` delegates supported file and symbol reads to `oumv brief`. `DISCONNECTED` means no live runtime, not unavailable: the static graph still serves reads whenever it is warm, while writes need Solo+. `tokensafe dev --detach` starts a zero-footprint live Vite bridge.
10. **String Catalogs (`dict`)**: a whole `messages/<locale>/*.ts` or `locales/*.json` catalog read costs thousands of tokens for the few keys in question, so run `tokensafe dict lint --locale <l> --base en --json` (MCP: `run_helper(action='dict', command='lint --locale <l>')`) and patch only the suspect keys with `tokensafe dict apply --locale <l> --patch @patch.json` after `--dry-run`; `--add --after <key>` creates a new flat key. Edits are byte-preserving, `smart_read_file` on a catalog returns a digest on purpose, and `dict show --keys a.b` returns exact values.
"""

# Short pointer written into PROJECT-level rule files when the full protocol is
# already installed at the agent-global level (~/.zcode/AGENTS.md etc.).
# Keeps every session's meta-context lean: ~360 tokens instead of ~1,000.
POINTER_RULE = (
    "## TOKENSAFE GRAPH-FIRST OPTIMIZATION PROTOCOL\n"
    "The full protocol is installed globally in the agent-level instructions "
    "(~/.zcode/AGENTS.md, ~/.claude/CLAUDE.md, ~/.codex/AGENTS.md, ~/.kimi-code/AGENTS.md) and applies to this project. "
    "Core tools: `tokensafe:repo_map(view='graph'|'api'|'tree')` for architecture & directory trees, "
    "`tokensafe:scoped_search` (single or `queries` batch, never raw grep/find), `tokensafe:smart_read_file` (symbol, `targets` bundle, or `.d.ts` `package_name`), "
    "`tokensafe:apply_edits`/`edit_file` for edits and `tokensafe:delete_range`/`move_range`/`rename_symbol` for text-free structural changes, `tokensafe:oumv` (first on OUMV-supported React/Vue/Solid/Angular/Next, Go/Gin+Chi, FastAPI/Starlette (Flask/Django via explicit WSGI mount), Express/Fastify/Elysia, Spring/Laravel, ASP.NET Core — live or static offline; when the brief says `runtime: LIVE`, observe/understand/verify first; check `status` in mixed monorepos), "
    "`tokensafe:session_context(action='budget'|'compact'|'prune'|'mistakes'|'remember'|'recall'|'recall_transcript')` for context, memory & anti-stuck hygiene, and "
    "`tokensafe:run_helper(action='sanitize'|'guard'|'diff'|'deps'|'web'|'expand'|'image'|'compress'|'dict'|'bundle-probe'|'compute'|'review')` "
    "(string catalogs: `dict lint --locale <l>`, then `dict apply`, never read whole catalogs); "
    "never hardcode secret fallbacks; on tool-using turns append the `⚡ **TokenSafe**` footer from `session_context(action='turn')`; print `MCP not attached` only when the tool is absent from your tool list.\n"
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
    ext_root = os.path.join(HOME, ".vscode", "extensions")
    if os.path.isdir(ext_root):
        try:
            for entry in os.listdir(ext_root):
                low = entry.lower()
                if any(low.startswith(p) for p in prefixes):
                    return True
        except OSError:
            pass
    return False


# ---------------------------------------------------------------------------
# TokenSafe home state: stable package link, agent-sync marker, proxy opt-out.
# ---------------------------------------------------------------------------

# <TOKENSAFE_HOME>/current -> the package root this engine runs from. Agent
# configs (hooks, MCP args, skill links, plugin links) are written through it,
# so switching or removing a Node version (~/.nvm/versions/node/vX/...) never
# leaves every agent pointing at a deleted directory: the next `tokensafe` run
# (bin/tokensafe.js) or install re-points the link.
STABLE_LINK_NAME = "current"
# Version that last synchronized the agent configs (self-heal after a plain
# `npm i -g tokensafe@latest`, which never runs `install --refresh`).
AGENTS_SYNC_MARKER = "agents_synced_version"
SELF_HEAL_LOCK = ".self_heal.lock"
SELF_HEAL_LOCK_STALE_SECONDS = 600
# Written by an explicit `tokensafe proxy off`; install/update respect it.
PROXY_OPT_OUT_FILE = "proxy_opt_out.json"


def _tokensafe_home() -> str:
    return os.environ.get("TOKENSAFE_HOME") or os.path.join(HOME, ".tokensafe")
def _asset_root() -> str:
    """Where hooks/skills/manifests live for this install layout.

    npm and .exe trees carry them at the package root; a pip wheel ships
    them inside ``tokensafe/_bundle`` (see setup.py)."""
    if os.path.isfile(os.path.join(PROJECT_ROOT, "mcp_config.json")):
        return PROJECT_ROOT
    bundle = os.path.join(PROJECT_ROOT, "tokensafe", "_bundle")
    return bundle if os.path.isdir(bundle) else PROJECT_ROOT

def _win_long(path: str) -> str:
    """Extended-length prefix for Windows when a path approaches MAX_PATH.

    Only long paths get the prefix: it changes ``os.path`` semantics for
    relative and UNC edge cases, so short paths stay untouched."""
    if os.name != "nt" or not path:
        return path
    absolute = os.path.abspath(path)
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
        if os.path.islink(path):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if isjunction is not None:
            return bool(isjunction(path))
        if os.name == "nt":
            # Python < 3.12 has no os.path.isjunction. A junction is a
            # reparse point of MOUNT_POINT type; rmtree would follow it.
            import stat as _stat

            st = os.lstat(path)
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
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError):
        return False


def _remove_dir_link(path: str) -> None:
    """Removes a symlink/junction without ever touching a real directory."""
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)  # Windows directory symlink / junction


def _replace_dir_link(link: str, target: str) -> bool:
    """Atomically points ``link`` at ``target`` (temp link + rename).

    Windows cannot rename over an existing directory link and may lack the
    symlink privilege: the old link is removed first there, and a junction
    (no privilege needed) is the fallback."""
    tmp = f"{link}.tmp.{os.getpid()}"
    try:
        if os.path.lexists(tmp):
            _remove_dir_link(tmp)
    except OSError:
        pass
    try:
        os.symlink(target, tmp, target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError):
        if os.name != "nt":
            return False
        try:
            import _winapi  # type: ignore[import-not-found]
            if os.path.lexists(link):
                _remove_dir_link(link)
            _winapi.CreateJunction(target, link)
            return True
        except Exception:
            return False
    try:
        os.replace(tmp, link)
        return True
    except OSError:
        if os.name == "nt":
            try:
                if _is_dir_link(link):
                    _remove_dir_link(link)
                os.replace(tmp, link)
                return True
            except OSError:
                pass
        try:
            _remove_dir_link(tmp)
        except OSError:
            pass
        return False


def ensure_stable_root(package_root: Optional[str] = None) -> str:
    """Returns the version-independent path agents should reference.

    ``<TOKENSAFE_HOME>/current`` when that link points (or could be re-pointed)
    at ``package_root``; the real package root otherwise (a real directory
    already sits there, links are unsupported, or the package itself lives at
    or above TOKENSAFE_HOME, e.g. a git clone at ~/.tokensafe, which would make
    the link point at its own parent)."""
    root = package_root or PROJECT_ROOT
    if _asset_root() != PROJECT_ROOT and os.path.normcase(os.path.abspath(root)) == os.path.normcase(os.path.abspath(PROJECT_ROOT)):
        # pip layout: site-packages is the package root and the bundle lives
        # inside it; a stable link to a venv path would dangle on recreation.
        return PROJECT_ROOT
    if os.environ.get("TOKENSAFE_NO_STABLE_LINK", "").strip().lower() in ("1", "true", "yes"):
        return root
    home = _tokensafe_home()
    link = os.path.join(home, STABLE_LINK_NAME)
    try:
        real_root = os.path.normcase(os.path.realpath(root))
        real_home = os.path.normcase(os.path.realpath(home))
        if real_home == real_root or real_home.startswith(real_root.rstrip(os.sep) + os.sep):
            return root
        if _is_dir_link(link):
            if _same_path(link, root):
                return link
        elif os.path.lexists(link):
            return root  # not ours: never replace a real file/directory
        os.makedirs(home, exist_ok=True)
        if _replace_dir_link(link, real_root if os.name != "nt" else os.path.realpath(root)):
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


class AgentInstaller:
    """Manages multi-agent detection and configuration injection."""

    # The tokensafe section ends at the next TOML table header: dotted bare or
    # quoted keys, where a quoted key may hold any character. The old character
    # class had no '/', so `[projects."/Users/me/repo"]` (Codex trust tables) was
    # not seen as a header and every table after the section was deleted. A line
    # whose FIRST key is a quoted path (`["/path/mcp_server.py"]`) is still an
    # item of a multi-line array, not a header.
    _TOML_KEY = r'(?:[A-Za-z0-9_-]+|"[^"\n]*"|\'[^\'\n]*\')'
    _CODEX_SECTION_RE = re.compile(
        r'(?ms)^\[mcp_servers\.tokensafe\]\s*\n'
        r'(?:(?!^\[{1,2}[ \t]*(?!["\']?(?:/|[A-Za-z]:\\))'
        + _TOML_KEY + r'(?:[ \t]*\.[ \t]*' + _TOML_KEY + r')*'
        r'[ \t]*\]{1,2}[ \t]*(?:#[^\n]*)?$).)*'
    )
    _CODEX_ORPHAN_LINE_RE = re.compile(r'(?m)^\s*\["[^"\n]*(?:mcp_server\.py|tokensafe[^"\n]*)"\]\s*\n?')

    @classmethod
    def _clean_codex_orphans(cls, content: str) -> str:
        """Removes orphaned array lines left by legacy Codex TOML regex bugs."""
        return cls._CODEX_ORPHAN_LINE_RE.sub("", content)

    @classmethod
    def _is_real_agent_installed(cls, key: str, info: Dict[str, Any]) -> bool:
        """Checks genuine IDE/CLI installation artifacts rather than empty/installer-created dirs."""
        detect_path = info.get("detect_path", "")
        if detect_path != _DEFAULT_DETECT_PATHS.get(key):
            return bool(detect_path and os.path.exists(detect_path))

        if key == "antigravity":
            return any((
                os.path.exists("/Applications/Antigravity.app"),
                os.path.exists("/Applications/Antigravity IDE.app"),
                os.path.exists(os.path.join(HOME, "Applications", "Antigravity.app")),
                os.path.exists(os.path.join(HOME, ".gemini", "antigravity")),
                os.path.exists(os.path.join(HOME, ".gemini", "antigravity-ide")),
                shutil.which("agy") is not None,
            ))
        if key == "claude_desktop":
            return any((
                os.path.exists("/Applications/Claude.app"),
                os.path.exists(os.path.join(HOME, "Applications", "Claude.app")),
                os.path.exists(_app_data_dir("Claude", "claude_desktop_config.json")),
                os.path.exists(_app_data_dir("Claude", "IndexedDB")),
                os.path.exists(_app_data_dir("Claude", "Session Storage")),
            ))
        if key == "cursor":
            if sys.platform == "darwin":
                return any((
                    os.path.exists("/Applications/Cursor.app"),
                    os.path.exists(os.path.join(HOME, "Applications", "Cursor.app")),
                    shutil.which("cursor") is not None,
                ))
            return any((
                os.path.exists(_app_data_dir("Cursor")),
                os.path.exists(os.path.join(HOME, ".cursor", "projects")),
                shutil.which("cursor") is not None,
            ))
        if key == "grok":
            # Never infer Grok Build from Cursor's data folder: the two share it,
            # and a leftover `~/Library/Application Support/Cursor` from an old
            # Cursor install would otherwise report Grok Build as present.
            return any((
                os.path.exists("/Applications/Grok Build.app"),
                os.path.exists(os.path.join(HOME, "Applications", "Grok Build.app")),
                os.path.exists(os.path.join(HOME, ".grok")),
                shutil.which("grok") is not None,
            ))
        if key == "windsurf":
            if sys.platform == "darwin":
                return any((
                    os.path.exists("/Applications/Windsurf.app"),
                    os.path.exists(os.path.join(HOME, "Applications", "Windsurf.app")),
                    shutil.which("windsurf") is not None,
                ))
            return any((
                os.path.exists(_app_data_dir("Windsurf")),
                os.path.exists(os.path.join(HOME, ".codeium", "windsurf", "User")),
                os.path.exists(os.path.join(HOME, ".codeium", "windsurf", "globalStorage")),
                shutil.which("windsurf") is not None,
            ))
        if key == "cline":
            # Require the actual installed extension (not bare VS Code or deleted globalStorage).
            return _has_vscode_extension(("saoudrizwan.claude-dev", "rooveterinaryinc.roo-cline"))
        if key == "claude_code":
            return any((
                shutil.which("claude") is not None,
                os.path.exists(os.path.join(HOME, ".claude", "projects")),
                os.path.exists(os.path.join(HOME, ".claude", "statsig")),
                os.path.exists(os.path.join(HOME, ".claude", ".credentials.json")),
            ))
        if key == "codex":
            codex_dir = os.path.join(HOME, ".codex")
            has_logs = os.path.isdir(codex_dir) and any(
                n.startswith("logs") or n in ("auth.json", "sessions", "history.jsonl")
                for n in os.listdir(codex_dir)
            )
            return any((
                os.path.exists("/Applications/Codex.app"),
                os.path.exists(os.path.join(HOME, "Applications", "Codex.app")),
                shutil.which("codex") is not None,
                has_logs,
            ))
        if key == "copilot":
            return any((
                shutil.which("github-copilot-cli") is not None,
                shutil.which("copilot") is not None,
                os.path.exists(os.path.join(HOME, ".local", "share", "gh", "extensions", "gh-copilot")),
                _has_vscode_extension(("github.copilot",)),
            ))
        if key == "zcode":
            return any((
                os.path.exists("/Applications/ZCode.app"),
                os.path.exists(os.path.join(HOME, "Applications", "ZCode.app")),
                os.path.exists(os.path.join(HOME, ".zcode", "v2")),
                os.path.exists(os.path.join(HOME, ".zcode", "workspace")),
                # A Windows install may only have the CLI config, without v2/.
                os.path.exists(os.path.join(HOME, ".zcode", "cli", "config.json")),
                os.path.isdir(os.path.join(HOME, ".zcode", "cli")),
                os.path.exists(_app_data_dir("ZCode")),
                shutil.which("zcode") is not None,
            ))
        if key == "kimi":
            return any((
                os.path.exists("/Applications/Kimi Code.app"),
                os.path.exists(os.path.join(HOME, "Applications", "Kimi Code.app")),
                os.path.exists(os.path.join(HOME, ".kimi-code", "sessions")),
                os.path.exists(os.path.join(HOME, ".kimi-code", "oauth")),
                shutil.which("kimi") is not None,
            ))
        return bool(detect_path and os.path.exists(detect_path))

    @classmethod
    def _is_agent_configured(cls, key: str, info: Dict[str, Any]) -> bool:
        """True if TokenSafe MCP/plugin is currently wired into this agent."""
        if info.get("type") == "plugin":
            t = info.get("target_path", "")
            if t and os.path.exists(t):
                return True
            for cfg_path in (
                os.path.join(HOME, ".gemini", "antigravity", "mcp_config.json"),
                os.path.join(HOME, ".gemini", "config", "mcp_config.json"),
            ):
                if os.path.isfile(cfg_path):
                    try:
                        with open(cfg_path, "r", encoding="utf-8") as f:
                            d = json.load(f)
                        if isinstance(d, dict) and "tokensafe" in (d.get("mcpServers") or {}):
                            return True
                    except Exception:
                        continue
            return False
        if key == "codex":
            p = info.get("config_path", "")
            if os.path.isfile(p):
                try:
                    return "[mcp_servers.tokensafe]" in open(p, "r", encoding="utf-8", errors="replace").read()
                except Exception:
                    return False
            return False
        if key == "zcode":
            p = info.get("config_path", "")
            if os.path.isfile(p):
                try:
                    d = json.load(open(p, "r", encoding="utf-8"))
                    return "tokensafe" in ((d.get("mcp") or {}).get("servers") or {})
                except Exception:
                    return False
            return False
        p = info.get("config_path", "")
        if os.path.isfile(p):
            try:
                d = json.load(open(p, "r", encoding="utf-8"))
                return "tokensafe" in (d.get("mcpServers") or {})
            except Exception:
                return False
        return False

    @classmethod
    def refresh_installed_agents(cls, configured_only: bool = False) -> Dict[str, Any]:
        """Re-synchronizes MCP, plugins, skills, rules, and hooks for genuinely installed or already-configured agents.

        configured_only (self-heal): touch only agents TokenSafe is already
        wired into, never an installed agent the user left unconfigured.
        The sync marker advances only when every configured host and every
        existing global rules file succeeded; failures are persisted so the
        next start retries instead of believing a half-done upgrade."""
        agents = cls.detect_available_agents()
        synced_count = 0
        details: Dict[str, Any] = {}
        failures: Dict[str, str] = {}
        for key, info in agents.items():
            configured = cls._is_agent_configured(key, info)
            if not (configured or (info.get("installed") and not configured_only)):
                continue
            try:
                ok, msg = cls.install_mcp_config(key)
                if ok:
                    h_ok, h_msg = cls.install_hooks_config(key)
                    msg = f"{msg}; {h_msg}"
                    synced_count += 1
                else:
                    failures[key] = msg
            except Exception as exc:
                ok, msg = cls._host_wiring_outcome(exc)
                if not ok:
                    failures[key] = msg
            details[key] = {"name": info["name"], "success": ok, "message": msg}
        rules = cls._refresh_global_rules()
        for path, err in (rules.get("errors") or {}).items():
            failures[f"rules:{path}"] = err
        cls._write_wiring_state(details=details, rules=rules, failures=failures,
                                clear_notice=True)
        if not failures:
            cls.record_agents_synced()
        return {
            "synced_count": synced_count,
            "agents": details,
            "rules": rules,
            "failures": failures,
        }

    # ---- Wiring state + honest self-heal ------------------------------

    @staticmethod
    def _wiring_state_path() -> str:
        return os.path.join(_tokensafe_home(), "data", "wiring_state.json")

    @classmethod
    def _read_wiring_state(cls) -> Dict[str, Any]:
        try:
            with open(cls._wiring_state_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @classmethod
    def _write_wiring_state(
        cls, *, details=None, rules=None, failures=None, notice=None,
        clear_notice: bool = False,
    ) -> None:
        state = cls._read_wiring_state()
        state["schema"] = 1
        if clear_notice:
            state.pop("notice", None)
            state.pop("seen", None)
        state["engine_version"] = _engine_version()
        state["rules_version"] = (rules or {}).get("version") or cls._rule_version()
        state["updated_at"] = int(time.time())
        if details is not None:
            state["hosts"] = {
                key: {
                    "success": bool(value.get("success")),
                    "message": value.get("message", ""),
                }
                for key, value in details.items()
            }
        if failures is not None:
            state["failures"] = failures
            state["last_attempt"] = int(time.time())
        if rules is not None:
            state["rules"] = {
                "changed": rules.get("changed", []),
                "current": rules.get("current", []),
                "errors": rules.get("errors", {}),
            }
        if notice:
            state["notice"] = {"text": notice, "at": int(time.time())}
        try:
            os.makedirs(os.path.dirname(cls._wiring_state_path()), exist_ok=True)
            cls._atomic_write_text(cls._wiring_state_path(), json.dumps(state, indent=2) + "\n")
        except OSError:
            pass

    @classmethod
    def mark_wiring_notice_seen(cls, conversation_id: str) -> None:
        """Remember that this conversation already saw the repair notice.

        The notice used to be re-read from wiring_state.json on every turn call
        for seven days (11 identical payloads in the 2026-12-08 session).
        """
        conv = str(conversation_id or "")
        if not conv:
            return
        state = cls._read_wiring_state()
        notice = state.get("notice") or {}
        at = notice.get("at") if isinstance(notice, dict) else None
        if not at:
            return
        seen = state.get("seen") if isinstance(state.get("seen"), dict) else {}
        if str(seen.get(conv)) == str(at):
            return
        seen[conv] = at
        state["seen"] = seen
        try:
            os.makedirs(os.path.dirname(cls._wiring_state_path()), exist_ok=True)
            cls._atomic_write_text(cls._wiring_state_path(), json.dumps(state, indent=2) + "\n")
        except OSError:
            pass

    # ---- Stable install root + post-upgrade self-heal -----------------

    @classmethod
    def _install_root(cls) -> str:
        """Package path written into agent configs (see ensure_stable_root)."""
        return ensure_stable_root(PROJECT_ROOT)

    @classmethod
    def _mcp_server_path(cls) -> str:
        return os.path.join(cls._install_root(), "tokensafe", "mcp_server.py")

    @staticmethod
    def _agents_sync_marker_path() -> str:
        return os.path.join(_tokensafe_home(), AGENTS_SYNC_MARKER)

    @classmethod
    def record_agents_synced(cls, version: Optional[str] = None) -> None:
        """Records which engine version last synchronized the agent configs."""
        version = version or _engine_version()
        if not version:
            return
        path = cls._agents_sync_marker_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            cls._atomic_write_text(path, version + "\n")
        except OSError:
            pass

    @classmethod
    def any_agent_configured(cls) -> bool:
        for key, info in AGENTS_REGISTRY.items():
            try:
                if cls._is_agent_configured(key, info):
                    return True
            except Exception:
                continue
        return False

    @classmethod
    def self_heal_needed(cls, version: Optional[str] = None) -> bool:
        """Cheap gate: one small file read. True when the agents were last
        synchronized by a different engine version (or never recorded)."""
        if os.environ.get("TOKENSAFE_NO_SELF_HEAL", "").strip().lower() in ("1", "true", "yes"):
            return False
        version = version or _engine_version()
        if not version:
            return False
        if _read_text_file(cls._agents_sync_marker_path()) != version:
            return True
        state = cls._read_wiring_state()
        if state.get("failures"):
            return True
        if state.get("rules_version") and state.get("rules_version") != version:
            return True
        return False

    @classmethod
    def _acquire_self_heal_lock(cls) -> Optional[str]:
        lock = os.path.join(_tokensafe_home(), SELF_HEAL_LOCK)
        try:
            os.makedirs(os.path.dirname(lock), exist_ok=True)
        except OSError:
            return None
        for _ in range(2):
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(f"{os.getpid()} {int(time.time())}\n")
                return lock
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(lock) > SELF_HEAL_LOCK_STALE_SECONDS:
                        os.unlink(lock)
                        continue
                except OSError:
                    continue
                return None
            except OSError:
                return None
        return None

    @classmethod
    def maybe_self_heal(cls, version: Optional[str] = None) -> Dict[str, Any]:
        """Re-syncs the configured agents once after an upgrade that bypassed
        `tokensafe update` (plain `npm i -g tokensafe@latest`).

        Never configures anything on a machine where TokenSafe was never wired
        into an agent (or was uninstalled): the marker is recorded and nothing
        else happens. Concurrent hook/MCP/CLI processes race for one lock; the
        losers skip. Prints nothing (safe for MCP stdio parents)."""
        version = version or _engine_version()
        if not cls.self_heal_needed(version):
            return {"action": "up-to-date"}
        state = cls._read_wiring_state()
        last_attempt = int(state.get("last_attempt") or 0)
        if state.get("failures") and time.time() - last_attempt < 600:
            return {"action": "deferred", "retry_in": int(600 - (time.time() - last_attempt))}
        lock = cls._acquire_self_heal_lock()
        if not lock:
            return {"action": "locked"}
        try:
            if not cls.self_heal_needed(version):
                return {"action": "up-to-date"}
            if not cls.any_agent_configured():
                cls.record_agents_synced(version)
                return {"action": "not-installed"}
            res = cls.refresh_installed_agents(configured_only=True)
            if res.get("failures"):
                return {"action": "partial", "version": version, "failures": res["failures"]}
            return {"action": "refreshed", "synced_count": res.get("synced_count", 0), "version": version}
        except Exception as e:
            return {"action": "error", "error": str(e)}
        finally:
            try:
                os.unlink(lock)
            except OSError:
                pass

    @classmethod
    def spawn_self_heal_background(cls, version: Optional[str] = None) -> bool:
        """Non-blocking self-heal for long-lived parents (MCP server): the
        version gate runs in-process, the sync itself in a detached child whose
        stdio is discarded, so it can never write into the MCP stdout stream."""
        try:
            if not cls.self_heal_needed(version):
                return False
            # -m works for npm, .exe and pip layouts alike: an installed wheel
            # has no <package-root>/bin/tokensafe to execute.
            cmd = [PYTHON_BIN or sys.executable, "-m", "tokensafe.cli", "install", "--self-heal"]
            env = os.environ.copy()
            env["PYTHONPATH"] = PROJECT_ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            kwargs: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "cwd": _tokensafe_home() if os.path.isdir(_tokensafe_home()) else HOME,
                "env": env,
                "close_fds": True,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True
            subprocess.Popen(cmd, **kwargs)
            return True
        except Exception:
            return False

    # ---- Persistent proxy opt-out -----------------------------------

    @staticmethod
    def _proxy_opt_out_path() -> str:
        return os.path.join(_tokensafe_home(), PROXY_OPT_OUT_FILE)

    @classmethod
    def proxy_opted_out(cls) -> bool:
        return os.path.isfile(cls._proxy_opt_out_path())

    @classmethod
    def set_proxy_opt_out(cls, opted_out: bool) -> None:
        path = cls._proxy_opt_out_path()
        try:
            if opted_out:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                cls._atomic_write_json(path, {"opted_out": True, "at": int(time.time()), "via": "tokensafe proxy off"})
            elif os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass

    @classmethod
    def detect_available_agents(cls) -> Dict[str, Dict[str, Any]]:
        """Scans filesystem to find which AI agent platforms are genuinely installed."""
        detected = {}
        for key, info in AGENTS_REGISTRY.items():
            detected[key] = {
                **info,
                "installed": cls._is_real_agent_installed(key, info)
            }
        return detected

    @staticmethod
    def _tokensafe_hook_command(script_name: str) -> str:
        """Shell command string for a bundled hook adapter (platform-quoted).

        ``shlex.quote`` single-quotes any path with a space; cmd.exe does not
        treat ``'`` as quoting, so a Windows profile like ``C:\\Users\\Oleg
        Savelev`` registered a hook that could never start.
        """
        assets = _asset_root()
        hooks_root = assets if assets != PROJECT_ROOT else AgentInstaller._install_root()
        script = os.path.join(hooks_root, "hooks", script_name)
        return quote_hook_command([PYTHON_BIN, script])

    BACKUP_KEEP = 5

    @classmethod
    def _backup_config(cls, config_file: str) -> None:
        """Keeps the last BACKUP_KEEP distinct copies (.backup, .backup.1 ...).

        A single .backup overwritten on every run lost the user's original
        config after the second install. Identical content is not rotated, so
        repeated runs never push the pre-TokenSafe copy out.

        A directory named like one of our backups belongs to the user (some
        setups keep `<config>.backup.2/` snapshots): rotation steps over it
        and keeps going, and the new copy lands in the first free slot. Treating
        it as a backup file aborted the whole rotation, so the config being
        rewritten ended up with no backup at all."""
        try:
            with open(config_file, "rb") as f:
                current = f.read()
        except OSError:
            return
        first = f"{config_file}.backup"
        try:
            with open(first, "rb") as f:
                if f.read() == current:
                    return
        except OSError:
            pass
        try:
            for i in range(cls.BACKUP_KEEP - 1, 0, -1):
                src = first if i == 1 else f"{first}.{i - 1}"
                if os.path.isdir(src):
                    continue
                if os.path.exists(src):
                    dest = f"{first}.{i}"
                    if os.path.isdir(dest):
                        dest = cls._free_backup_slot(first)
                    os.replace(src, dest)
            target = first
            if os.path.isdir(target):
                target = cls._free_backup_slot(first)
            shutil.copy2(config_file, target)
        except OSError:
            pass

    @classmethod
    def _free_backup_slot(cls, first: str) -> str:
        """First `.backup[.N]` name that is neither a file nor a directory."""
        i = 1
        while i < 10 * cls.BACKUP_KEEP:
            candidate = f"{first}.{i}"
            if not os.path.exists(candidate):
                return candidate
            i += 1
        return f"{first}.{int(time.time())}"

    @staticmethod
    def _load_json_with_backup(config_file: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Reads a JSON config file after creating a .backup copy.
        If parsing fails or root is non-dict, refuses to overwrite existing data."""
        if not os.path.exists(config_file):
            return {}, None
        AgentInstaller._backup_config(config_file)
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None, f"Existing JSON config '{config_file}' is not an object; left untouched (.backup saved)."
            return data, None
        except Exception as e:
            return None, f"Could not parse existing JSON config '{config_file}' ({e}); left untouched (.backup saved)."

    @staticmethod
    def _atomic_write_json(config_file: str, data: Dict[str, Any]) -> None:
        AgentInstaller._atomic_write_text(config_file, json.dumps(data, indent=2))

    @staticmethod
    def _atomic_write_text(config_file: str, content: str) -> None:
        """Write via a temp file + rename so a crash never leaves a truncated config.

        A symlinked config (dotfiles repo) is written THROUGH to its target, so
        the link survives; the original file mode is kept (a 0600 config that
        holds an apiKey must not come back 0644)."""
        target = config_file
        if os.path.islink(config_file):
            target = os.path.realpath(config_file)
        # Hosts watch these files: rewriting identical bytes bumps the mtime and
        # makes the host reload/re-register MCP servers for nothing. A repair
        # that changes nothing must leave the file alone.
        try:
            with open(target, "r", encoding="utf-8") as existing:
                if existing.read() == content:
                    return
        except OSError:
            pass
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        mode: Optional[int] = None
        try:
            import stat as _stat
            mode = _stat.S_IMODE(os.stat(target).st_mode)
        except OSError:
            mode = None
        tmp = f"{target}.tmp.{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            if mode is not None:
                try:
                    os.chmod(tmp, mode)
                except OSError:
                    pass
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # A plain tool-name alternation ("Write|Edit|MultiEdit"); anything else is
    # a regex whose coverage we cannot prove, so such an entry is kept.
    _SIMPLE_MATCHER_RE = re.compile(r'^[A-Za-z0-9_]+(?:\|[A-Za-z0-9_]+)*$')

    @staticmethod
    def _is_tokensafe_claude_hook(h: Any) -> bool:
        return isinstance(h, dict) and "claude_code_hook.py" in str(h.get("command", ""))

    @classmethod
    def _sync_claude_event(cls, hooks: Dict[str, Any], event_name: str, canonical: List[dict], claude_cmd: str) -> bool:
        """Brings one Claude Code hook event to the canonical TokenSafe entries.

        - every TokenSafe hook command (any matcher, any older install path) is
          rewritten to ``claude_cmd``;
        - a legacy TokenSafe entry whose matcher is fully covered by the
          canonical matchers (e.g. PostToolUse "Write|Edit|MultiEdit" vs
          "Read|Edit|MultiEdit|Write") loses its TokenSafe hook, as do repeated
          canonical entries, so one tool call never runs the hook twice;
        - missing canonical entries are appended;
        - user hooks (not claude_code_hook.py) are never touched; an entry that
          mixes user and TokenSafe hooks keeps the user hooks.
        Returns True when ``hooks`` changed."""
        entries = hooks.get(event_name)
        if not isinstance(entries, list):
            hooks[event_name] = [json.loads(json.dumps(e)) for e in canonical]
            return True
        canon_matchers = [str(e.get("matcher") or "") for e in canonical]
        match_all = any(m in ("", "*") for m in canon_matchers)
        covered_tools = {t for m in canon_matchers for t in m.split("|") if t}

        def _covered(matcher: str) -> bool:
            if match_all:
                return True
            if not cls._SIMPLE_MATCHER_RE.match(matcher):
                return False
            return set(matcher.split("|")) <= covered_tools

        seen: set = set()
        dirty = False
        new_entries: List[Any] = []
        for entry in entries:
            if not (isinstance(entry, dict) and isinstance(entry.get("hooks"), list)):
                new_entries.append(entry)
                continue
            if not any(cls._is_tokensafe_claude_hook(h) for h in entry["hooks"]):
                new_entries.append(entry)
                continue
            matcher = str(entry.get("matcher") or "")
            if matcher in canon_matchers:
                keep_ts = matcher not in seen
                seen.add(matcher)
            else:
                keep_ts = not _covered(matcher)
            new_hooks: List[Any] = []
            kept_one = False
            for h in entry["hooks"]:
                if not cls._is_tokensafe_claude_hook(h):
                    new_hooks.append(h)
                    continue
                if not keep_ts or kept_one:
                    dirty = True
                    continue
                kept_one = True
                if h.get("command") != claude_cmd:
                    h["command"] = claude_cmd
                    dirty = True
                new_hooks.append(h)
            if new_hooks:
                entry["hooks"] = new_hooks
                new_entries.append(entry)
            else:
                dirty = True
        for matcher, entry in zip(canon_matchers, canonical):
            if matcher not in seen:
                new_entries.append(json.loads(json.dumps(entry)))
                seen.add(matcher)
                dirty = True
        if dirty:
            hooks[event_name] = new_entries
        return dirty

    @classmethod
    def install_hooks_config(cls, agent_key: str) -> Tuple[bool, str]:
        """Registers TokenSafe lifecycle-hook adapters with agents that support them.
        Claude Code: SessionStart (one-shot directives) + UserPromptSubmit (TOCP
        injection) + PreToolUse (shell guard) + PostToolUse (stdout compaction).
        Cursor: beforeShellExecution / beforeReadFile guards.
        Codex has no lifecycle hooks (MCP + AGENTS.md remain the integration)."""
        if agent_key == "codex":
            return False, "Codex CLI has no lifecycle hooks — MCP + AGENTS.md stay the integration"
        from tokensafe.host_capabilities import supports
        if not supports(agent_key, "hooks"):
            return False, "hooks not applicable for this agent"
        host_info = AGENTS_REGISTRY.get(agent_key) or {}
        if host_info.get("type") == "plugin":
            # Plugin hosts declare hooks in their manifest. Falling through
            # used to write Cursor's hooks.json on every Antigravity install.
            return True, "hooks are declared by the plugin manifest"

        claude_cmd = cls._tokensafe_hook_command("claude_code_hook.py")
        cursor_cmd = cls._tokensafe_hook_command("cursor_hook.py")
        kimi_cmd = cls._tokensafe_hook_command("kimi_hook.py")

        if agent_key == "kimi":
            config_file = os.path.join(HOME, ".kimi-code", "config.toml")
            os.makedirs(os.path.dirname(config_file), exist_ok=True)
            content = ""
            if os.path.exists(config_file):
                cls._backup_config(config_file)
                try:
                    with open(config_file, "r", encoding="utf-8") as f:
                        content = f.read()
                except Exception as e:
                    # Writing after a failed read would replace the user's config.
                    return False, f"Could not read {config_file} ({e}); left untouched"

            toml_hook_cmd = json.dumps(kimi_cmd)

            def _kimi_section(event: str, matcher: str = "") -> str:
                m = f'matcher = "{matcher}"\n' if matcher else ""
                return f'[[hooks]]\nevent = "{event}"\n{m}command = {toml_hook_cmd}\ntimeout = 10\n'

            if "kimi_hook.py" in content:
                # Refresh command path/interpreter on upgrade + add missing events.
                migrated = False
                new_content, cmd_replacements = re.subn(
                    r'(?m)^command\s*=\s*".*kimi_hook\.py[^"\n]*"\s*$',
                    f'command = {toml_hook_cmd}',
                    content,
                )
                if new_content != content and cmd_replacements > 0:
                    content = new_content
                    migrated = True
                if 'event = "PostToolUse"' not in content:
                    content = content.rstrip() + "\n\n# TokenSafe PostToolUse stdout compaction (migration)\n" + _kimi_section("PostToolUse")
                    migrated = True
                if 'matcher = "Edit"' not in content:
                    content = content.rstrip() + "\n\n# TokenSafe PreToolUse Edit guard (migration)\n" + _kimi_section("PreToolUse", "Edit")
                    migrated = True
                if 'event = "Stop"' not in content:
                    content = content.rstrip() + "\n\n# TokenSafe Stop telemetry/fold (migration)\n" + _kimi_section("Stop")
                    migrated = True
                if not migrated:
                    return True, "TokenSafe Kimi Code hooks already registered in config.toml"
                cls._atomic_write_text(config_file, content)
                return True, "Kimi Code hooks updated in ~/.kimi-code/config.toml (Edit/PostToolUse/Stop)"

            hook_sections = (
                '\n# TokenSafe Lifecycle Hooks\n'
                + _kimi_section("SessionStart") + "\n"
                + _kimi_section("UserPromptSubmit") + "\n"
                + _kimi_section("PreToolUse", "Bash") + "\n"
                + _kimi_section("PreToolUse", "Write") + "\n"
                + _kimi_section("PreToolUse", "Edit") + "\n"
                + _kimi_section("PreToolUse", "Read") + "\n"
                + _kimi_section("PostToolUse") + "\n"
                + _kimi_section("Stop")
            )
            content = (content.rstrip() + "\n" + hook_sections) if content.strip() else hook_sections.lstrip()
            cls._atomic_write_text(config_file, content)
            return True, "hooks registered in ~/.kimi-code/config.toml (SessionStart + UserPromptSubmit + PreToolUse Bash/Write/Read + PostToolUse compact)"

        if agent_key == "claude_code":
            config_file = os.path.join(HOME, ".claude", "settings.json")
            os.makedirs(os.path.dirname(config_file), exist_ok=True)
            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"
            # Zero-token savings statusline: register only when the field is free
            # or already ours; a user's custom statusline is left untouched.
            status_cmd = quote_hook_command([
                PYTHON_BIN,
                os.path.join(cls._install_root(), "bin", "tokensafe"),
                "statusline",
            ])
            current_status = data.get("statusLine")
            status_owned = (
                isinstance(current_status, dict)
                and "tokensafe" in str(current_status.get("command", "")).lower()
            )
            status_changed = False
            if (not current_status or status_owned) and (
                not isinstance(current_status, dict) or current_status.get("command") != status_cmd
            ):
                data["statusLine"] = {"type": "command", "command": status_cmd, "padding": 0}
                status_changed = True
            hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
            prompt_entry = {"hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            bash_entry = {"matcher": "Bash", "hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            write_entry = {"matcher": "Write", "hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            read_entry = {"matcher": "Read", "hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            # Native search: without this matcher Claude's Grep/Glob never reach
            # the hook, so strict MCP enforcement cannot redirect them.
            search_entry = {"matcher": "Grep|Glob", "hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            # TokenSafe's own MCP tools: without their own matcher they never
            # reach PreToolUse, so their TOOL_CALL rows carry no conversation_id
            # and a bound turn window looks empty. The footer then prints "no
            # TokenSafe calls this turn" while the calls happened.
            mcp_entry = {"matcher": "mcp__tokensafe__.*", "hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            session_entry = {"hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            post_bash_entry = {"matcher": "Bash", "hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            # Stale-edit guard: PreToolUse asks on externally-changed targets;
            # PostToolUse snapshots the on-disk hash after every read/write.
            stale_edit_entry = {"matcher": "Edit|MultiEdit", "hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            post_track_entry = {"matcher": "Read|Edit|MultiEdit|Write", "hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            # Fold-at-rest: Stop hook prunes superseded reads from the idle
            # transcript (opt-in via TOKENSAFE_FOLD_AT_REST=1; the hook itself
            # is a no-op while the flag is off).
            stop_entry = {"hooks": [{"type": "command", "command": claude_cmd, "timeout": 15}]}
            # Compaction survival: PreCompact arms the marker, PostCompact
            # injects the recovery digest (one-shot). Hosts without these events
            # fall back to the usage-ledger prompt-shrink detector.
            precompact_entry = {"hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}
            postcompact_entry = {"hooks": [{"type": "command", "command": claude_cmd, "timeout": 10}]}

            changed = any([
                cls._sync_claude_event(hooks, "SessionStart", [session_entry], claude_cmd),
                cls._sync_claude_event(hooks, "UserPromptSubmit", [prompt_entry], claude_cmd),
                cls._sync_claude_event(hooks, "PreToolUse", [bash_entry, write_entry, read_entry, stale_edit_entry, search_entry, mcp_entry], claude_cmd),
                cls._sync_claude_event(hooks, "PostToolUse", [post_bash_entry, post_track_entry], claude_cmd),
                cls._sync_claude_event(hooks, "PreCompact", [precompact_entry], claude_cmd),
                cls._sync_claude_event(hooks, "PostCompact", [postcompact_entry], claude_cmd),
                cls._sync_claude_event(hooks, "Stop", [stop_entry], claude_cmd),
            ]) or status_changed
            if not changed:
                return True, "TokenSafe Claude Code hooks already registered"
            data["hooks"] = hooks
            cls._atomic_write_json(config_file, data)
            return True, "hooks registered (SessionStart + UserPromptSubmit + PreToolUse guard/write/stale + PostToolUse compact/tracking + PreCompact/PostCompact recovery + Stop fold-at-rest)"

        if agent_key == "zcode":
            config_file = os.path.join(HOME, ".zcode", "cli", "config.json")
            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"
            # ZCode configuration-file hooks are disabled by default and only run
            # with enabled=true. Register the dedicated zcode_hook.py adapter
            # (Claude-Code-compatible PreToolUse/PostToolUse/SessionStart contract
            # + live burn alerts) and upgrade any legacy Antigravity script entries.
            hooks_block = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
            hooks_block["enabled"] = True
            events = hooks_block.get("events") if isinstance(hooks_block.get("events"), dict) else {}

            legacy_scripts = ("session_start.py", "pre_invocation.py", "pre_tool_use.py", "post_tool_use.py", "stop_hook.py")
            expected = os.path.join(cls._install_root(), "hooks", "zcode_hook.py")

            def _zcode_entry() -> dict:
                return {"hooks": [{
                    "type": "process",
                    "command": PYTHON_BIN,
                    "args": [expected],
                    "timeoutMs": 10000,
                }]}

            def _sync_zcode_event(event_name: str) -> bool:
                entry = _zcode_entry()
                entries = events.get(event_name)
                if not isinstance(entries, list):
                    events[event_name] = [entry]
                    return True
                seen = False
                dirty = False
                for e in entries:
                    if isinstance(e, dict) and isinstance(e.get("hooks"), list):
                        for h in e["hooks"]:
                            args = h.get("args") if isinstance(h, dict) else None
                            if not isinstance(args, list):
                                continue
                            if any(isinstance(a, str) and (a.endswith("zcode_hook.py") or any(a.endswith(s) for s in legacy_scripts)) for a in args):
                                seen = True
                                if args[-1] != expected or h.get("command") != PYTHON_BIN:
                                    h["command"] = PYTHON_BIN
                                    args[-1] = expected
                                    dirty = True
                if not seen:
                    entries.append(entry)
                    dirty = True
                return dirty

            changed = any([
                _sync_zcode_event("SessionStart"),
                _sync_zcode_event("UserPromptSubmit"),
                _sync_zcode_event("PreToolUse"),
                _sync_zcode_event("PostToolUse"),
                _sync_zcode_event("Stop"),
            ])
            if changed:
                hooks_block["events"] = events
                data["hooks"] = hooks_block
                cls._atomic_write_json(config_file, data)
                return True, "ZCode hooks registered in ~/.zcode/cli/config.json (SessionStart + UserPromptSubmit + PreToolUse guard + PostToolUse compact + Stop) — restart the app to take effect"
            return True, "TokenSafe ZCode hooks already registered"

        # cursor
        config_file = os.path.join(HOME, ".cursor", "hooks.json")
        os.makedirs(os.path.dirname(config_file), exist_ok=True)
        data, err = cls._load_json_with_backup(config_file)
        if err or data is None:
            return False, err or f"Failed to parse {config_file}"
        hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
        shell_entry = {"command": cursor_cmd, "timeout": 10}

        def _sync_cursor_event(event_name: str) -> bool:
            entries = hooks.get(event_name)
            if not isinstance(entries, list):
                hooks[event_name] = [dict(shell_entry)]
                return True
            seen = False
            dirty = False
            for entry in entries:
                if isinstance(entry, dict) and "cursor_hook.py" in str(entry.get("command", "")):
                    seen = True
                    if entry.get("command") != cursor_cmd:
                        entry["command"] = cursor_cmd
                        dirty = True
            if not seen:
                entries.append(dict(shell_entry))
                dirty = True
            return dirty

        changed = any([
            _sync_cursor_event("beforeShellExecution"),
            _sync_cursor_event("beforeReadFile"),
            _sync_cursor_event("beforeEditFile"),
            _sync_cursor_event("beforeSubmitPrompt"),
            _sync_cursor_event("afterFileEdit"),
            _sync_cursor_event("stop"),
        ])
        if not changed:
            return True, "TokenSafe Cursor hooks already registered"
        data["hooks"] = hooks
        cls._atomic_write_json(config_file, data)
        return True, "guards registered (shell + junk-read + prompt pipeline)"

    # Any TOML table header: [table], [[array]], dotted/quoted keys included.
    _TOML_HEADER_RE = re.compile(r'(?m)^(?=[ \t]*\[)')

    @classmethod
    def _strip_kimi_hook_tables(cls, content: str) -> Tuple[str, bool]:
        """Drops only the [[hooks]] tables whose command runs kimi_hook.py.

        Splitting on ``[[hooks]]`` alone glued every following table (``[mcp]``,
        the user's own settings) onto the last TokenSafe hook, so uninstall
        deleted them too.
        """
        keep = []
        removed = False
        for chunk in cls._TOML_HEADER_RE.split(content):
            header = chunk.lstrip().split("\n", 1)[0].strip()
            if re.match(r'\[\[\s*hooks\s*\]\]', header) and "kimi_hook.py" in chunk:
                removed = True
                continue
            keep.append(chunk)
        return "".join(keep), removed

    @classmethod
    def uninstall_hooks_config(cls, agent_key: str) -> Tuple[bool, str]:
        """Removes TokenSafe lifecycle hooks from agents that support them."""
        if agent_key not in ("claude_code", "cursor", "kimi", "zcode"):
            return True, ""

        if agent_key == "kimi":
            config_file = os.path.join(HOME, ".kimi-code", "config.toml")
            if not os.path.exists(config_file):
                return True, "Kimi Code config.toml not found"
            cls._backup_config(config_file)
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                return False, f"Could not read {config_file}"

            new_content, removed = cls._strip_kimi_hook_tables(content)
            new_content = re.sub(r'(?m)^[ \t]*#[ \t]*TokenSafe[^\n]*\n?', '', new_content)
            cleaned = new_content.strip()
            if not cleaned:
                try:
                    os.remove(config_file)
                    return True, "Removed hooks from ~/.kimi-code/config.toml (file removed)"
                except Exception:
                    pass

            if not removed:
                return True, "No TokenSafe hooks in config.toml"
            cls._atomic_write_text(config_file, cleaned + "\n")
            return True, "Removed TokenSafe hooks from ~/.kimi-code/config.toml" if removed else "No TokenSafe hooks in config.toml"

        if agent_key == "claude_code":
            config_file = os.path.join(HOME, ".claude", "settings.json")
            if not os.path.exists(config_file):
                return True, "Claude Code settings.json not found"
            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"
            status_changed = False
            current_status = data.get("statusLine")
            if isinstance(current_status, dict) and "tokensafe" in str(current_status.get("command", "")).lower():
                data.pop("statusLine", None)
                status_changed = True
            hooks = data.get("hooks")
            if not isinstance(hooks, dict):
                if status_changed:
                    cls._atomic_write_json(config_file, data)
                    return True, "Removed TokenSafe status line from Claude Code settings.json"
                return True, "No hooks in Claude Code settings.json"

            changed = False
            for event_name in list(hooks.keys()):
                entries = hooks.get(event_name)
                if not isinstance(entries, list):
                    continue
                new_entries = []
                for entry in entries:
                    if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                        remaining = [
                            h for h in entry["hooks"]
                            if not (isinstance(h, dict) and "claude_code_hook.py" in str(h.get("command", "")))
                        ]
                        if len(remaining) != len(entry["hooks"]):
                            changed = True
                        if remaining:
                            entry["hooks"] = remaining
                            new_entries.append(entry)
                    else:
                        new_entries.append(entry)
                if new_entries:
                    hooks[event_name] = new_entries
                else:
                    hooks.pop(event_name, None)
                    changed = True

            if changed or status_changed:
                if not hooks:
                    data.pop("hooks", None)
                else:
                    data["hooks"] = hooks
                cls._atomic_write_json(config_file, data)
                return True, "Removed TokenSafe hooks/status line from Claude Code settings.json"
            return True, "No TokenSafe hooks found in Claude Code settings.json"

        if agent_key == "zcode":
            config_file = os.path.join(HOME, ".zcode", "cli", "config.json")
            if not os.path.exists(config_file):
                return True, "ZCode config.json not found"
            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"
            hooks_block = data.get("hooks")
            if not isinstance(hooks_block, dict):
                return True, "No hooks in ZCode config.json"
            events = hooks_block.get("events")
            if not isinstance(events, dict):
                return True, "No events in ZCode hooks"

            tokensafe_scripts = ("zcode_hook.py", "session_start.py", "pre_invocation.py", "pre_tool_use.py", "post_tool_use.py", "stop_hook.py")
            changed = False
            for event_name in list(events.keys()):
                entries = events.get(event_name)
                if not isinstance(entries, list):
                    continue
                new_entries = []
                for entry in entries:
                    if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                        remaining = []
                        for h in entry["hooks"]:
                            args = h.get("args") if isinstance(h, dict) else []
                            is_ts = False
                            if isinstance(args, list):
                                for a in args:
                                    if isinstance(a, str) and (any(a.endswith(s) for s in tokensafe_scripts) or "tokensafe" in a):
                                        is_ts = True
                                        break
                            if not is_ts:
                                remaining.append(h)
                            else:
                                changed = True
                        if remaining:
                            entry["hooks"] = remaining
                            new_entries.append(entry)
                    else:
                        new_entries.append(entry)
                if new_entries:
                    events[event_name] = new_entries
                else:
                    events.pop(event_name, None)
                    changed = True

            if changed:
                if not events:
                    hooks_block.pop("events", None)
                    if list(hooks_block.keys()) == ["enabled"]:
                        data.pop("hooks", None)
                    else:
                        data["hooks"] = hooks_block
                else:
                    hooks_block["events"] = events
                    data["hooks"] = hooks_block
                cls._atomic_write_json(config_file, data)
                return True, "Removed TokenSafe hooks from ZCode config.json"
            return True, "No TokenSafe hooks found in ZCode config.json"

        # cursor
        config_file = os.path.join(HOME, ".cursor", "hooks.json")
        if not os.path.exists(config_file):
            return True, "Cursor hooks.json not found"
        data, err = cls._load_json_with_backup(config_file)
        if err or data is None:
            return False, err or f"Failed to parse {config_file}"
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return True, "No hooks in Cursor hooks.json"

        changed = False
        for event_name in list(hooks.keys()):
            entries = hooks.get(event_name)
            if not isinstance(entries, list):
                continue
            new_entries = [
                e for e in entries
                if not (isinstance(e, dict) and "cursor_hook.py" in str(e.get("command", "")))
            ]
            if len(new_entries) != len(entries):
                changed = True
            if new_entries:
                hooks[event_name] = new_entries
            else:
                hooks.pop(event_name, None)
                changed = True

        if changed:
            if not hooks:
                try:
                    os.remove(config_file)
                except Exception:
                    cls._atomic_write_json(config_file, {})
            else:
                data["hooks"] = hooks
                cls._atomic_write_json(config_file, data)
            return True, "Removed TokenSafe guards from Cursor hooks.json"
        return True, "No TokenSafe guards found in Cursor hooks.json"

    # ------------------------------------------------------------------
    # Proxy auto-wiring (v3.0.0): daemon + per-agent base URL override with
    # one-command rollback. Only agents that CAN be wired programmatically
    # are touched (Claude Code via settings.json env); everything else gets
    # printed manual steps instead of silent failure.
    # ------------------------------------------------------------------

    PROXY_PORT = 8765
    PROXY_BASE_URL = f"http://127.0.0.1:{PROXY_PORT}"
    PROXY_ENV_KEY = "ANTHROPIC_BASE_URL"
    _PLIST_LABEL = "dev.tokensafe.proxy"
    _SERVICE_NAME = "tokensafe-proxy"
    _TASK_NAME = "TokenSafeProxy"
    _WIRING_BACKUP = "proxy_wiring_backup.json"
    # ZCode desktop provider registry (separate from the CLI's ~/.zcode/cli/config.json
    # which only holds mcp/plugins): model providers live in the v2 config.
    ZCODE_V2_CONFIG = os.path.join(HOME, ".zcode", "v2", "config.json")
    # Custom providers: rules with base URL + model ids. Their API keys are
    # encrypted in credentials.json and are never read here.
    ZCODE_PROVIDER_CONFIG = os.path.join(HOME, ".zcode", "v2", "provider_config.json")
    _ZCODE_CLONE_SUFFIX = "-tokensafe"

    @classmethod
    def proxy_health(cls, timeout: float = 1.5) -> bool:
        """True when the local proxy answers /health."""
        try:
            import urllib.request
            with urllib.request.urlopen(f"{cls.PROXY_BASE_URL}/health", timeout=timeout) as resp:
                return resp.status == 200
        except Exception:
            return False

    @classmethod
    def _wait_proxy_health(cls, timeout: float = 15.0) -> bool:
        """Waits for the daemon to bind /health instead of one-shot probing.

        A launchd/systemd restart imports the engine before listen(); the old
        4.8 s budget produced a false "proxy did not answer" on slower
        machines even though the daemon came up seconds later."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cls.proxy_health(timeout=1.5):
                return True
            time.sleep(0.5)
        return False

    @classmethod
    def _wiring_backup_path(cls) -> str:
        return os.path.join(HOME, ".tokensafe", "data", cls._WIRING_BACKUP)

    @classmethod
    def wire_proxy_config(cls) -> Tuple[bool, str]:
        """Points Claude Code at the local proxy via settings.json env.
        Backs up the previous value for `tokensafe proxy off`."""
        if not cls.proxy_health():
            return False, "proxy is not running on 127.0.0.1:8765 — start it first (`tokensafe proxy on` installs a daemon)"
        config_file = os.path.join(HOME, ".claude", "settings.json")
        os.makedirs(os.path.dirname(config_file), exist_ok=True)
        data, err = cls._load_json_with_backup(config_file)
        if err or data is None:
            return False, err or f"Failed to parse {config_file}"
        env = data.get("env") if isinstance(data.get("env"), dict) else {}
        previous = env.get(cls.PROXY_ENV_KEY)
        if previous == cls.PROXY_BASE_URL:
            return True, "Claude Code already points at the local proxy"
        # Persist rollback info before mutating user config
        try:
            backup_path = cls._wiring_backup_path()
            os.makedirs(os.path.dirname(backup_path), exist_ok=True)
            backup = {}
            if os.path.exists(backup_path):
                try:
                    with open(backup_path, "r", encoding="utf-8") as f:
                        backup = json.load(f)
                except Exception:
                    backup = {}
            backup.setdefault("claude_code", {})["ANTHROPIC_BASE_URL"] = previous
            with open(backup_path, "w", encoding="utf-8") as f:
                json.dump(backup, f)
        except Exception:
            pass
        env[cls.PROXY_ENV_KEY] = cls.PROXY_BASE_URL
        data["env"] = env
        cls._atomic_write_json(config_file, data)
        return True, "Claude Code wired: ANTHROPIC_BASE_URL=http://127.0.0.1:8765 (rollback: tokensafe proxy off)"

    @classmethod
    def unwire_proxy_config(cls) -> Tuple[bool, str]:
        """Removes the proxy override and restores the pre-wiring value."""
        config_file = os.path.join(HOME, ".claude", "settings.json")
        if not os.path.exists(config_file):
            return True, "nothing to unwire"
        data, err = cls._load_json_with_backup(config_file)
        if err or data is None:
            return False, err or f"Failed to parse {config_file}"
        env = data.get("env") if isinstance(data.get("env"), dict) else {}
        if env.get(cls.PROXY_ENV_KEY) != cls.PROXY_BASE_URL:
            return True, "Claude Code was not wired to the proxy"
        restored = None
        try:
            backup_path = cls._wiring_backup_path()
            if os.path.exists(backup_path):
                with open(backup_path, "r", encoding="utf-8") as f:
                    backup = json.load(f)
                restored = (backup.get("claude_code") or {}).get("ANTHROPIC_BASE_URL")
        except Exception:
            restored = None
        if restored:
            env[cls.PROXY_ENV_KEY] = restored
        else:
            env.pop(cls.PROXY_ENV_KEY, None)
        if env:
            data["env"] = env
        else:
            data.pop("env", None)
        cls._atomic_write_json(config_file, data)
        return True, "Claude Code unwired (previous base URL restored)"

    # ---- Multi-agent proxy wiring (one daemon, per-key upstream routes) ----

    @staticmethod
    def _proxy_routes_path() -> str:
        try:
            from tokensafe.paths import resolve_data_dir
            return os.path.join(resolve_data_dir(), "proxy_routes.json")
        except Exception:
            return os.path.join(HOME, ".tokensafe", "data", "proxy_routes.json")

    @classmethod
    def _models_key(cls) -> str:
        # Mirrors `proxy.MODEL_ROUTES_KEY`; kept a literal so the installer does
        # not import the proxy module (which starts a server on import paths).
        return "__models__"

    @classmethod
    def _is_proxy_url(cls, url: str) -> bool:
        """True when this URL points back at the proxy daemon itself."""
        try:
            parsed = urlparse(str(url or "").strip())
            host = (parsed.hostname or "").lower()
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except Exception:
            return False
        return host in ("localhost", "127.0.0.1", "::1") and port == cls.PROXY_PORT

    @classmethod
    def register_model_route(cls, model: str, upstream_url: str) -> Tuple[bool, str]:
        """Routes one model name to a provider base URL.

        Custom providers in ZCode keep their API key encrypted, so the installer
        cannot fingerprint it; the model name is the only clear-text handle.
        The client keeps sending its own key, which the proxy forwards.
        """
        model = str(model or "").strip()
        url = str(upstream_url or "").strip()
        if not model or not url:
            return (False, "model and upstream URL are both required")
        if not url.startswith(("http://", "https://")):
            return (False, f"upstream must be an http(s) URL: {url}")
        if cls._is_proxy_url(url):
            return (False, f"upstream is the proxy itself ({url}) — that would loop; use the provider's real base URL")
        path = cls._proxy_routes_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            routes: Dict[str, Any] = {}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    routes = loaded if isinstance(loaded, dict) else {}
                except Exception:
                    routes = {}
            models = routes.get(cls._models_key())
            if not isinstance(models, dict):
                models = {}
            models[model] = url
            routes[cls._models_key()] = models
            tmp_path = f"{path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(routes, f, indent=2)
            os.replace(tmp_path, path)
            return (True, f"{model} -> {url}")
        except Exception as e:
            return (False, f"could not write the route table: {e}")

    @classmethod
    def list_model_routes(cls) -> Dict[str, str]:
        try:
            with open(cls._proxy_routes_path(), "r", encoding="utf-8") as f:
                routes = json.load(f)
        except Exception:
            return {}
        models = routes.get(cls._models_key()) if isinstance(routes, dict) else None
        return {str(k): str(v) for k, v in models.items()} if isinstance(models, dict) else {}

    @classmethod
    def remove_model_route(cls, model: str) -> Tuple[bool, str]:
        model = str(model or "").strip()
        path = cls._proxy_routes_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                routes = json.load(f)
        except Exception:
            return (False, "no route table yet")
        models = routes.get(cls._models_key()) if isinstance(routes, dict) else None
        if not isinstance(models, dict) or model not in models:
            return (False, f"no model route '{model}'")
        del models[model]
        if models:
            routes[cls._models_key()] = models
        else:
            routes.pop(cls._models_key(), None)
        tmp_path = f"{path}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(routes, f, indent=2)
        os.replace(tmp_path, path)
        return (True, f"removed {model}")

    @classmethod
    def zcode_custom_providers(cls) -> List[Dict[str, Any]]:
        """Custom providers ZCode defines itself: id, base URL and model ids.

        Their API keys are encrypted in `credentials.json`, but the upstream base
        URL and the model ids sit in `provider_config.json` in clear text — which
        is exactly what a model route needs. Nothing here reads or needs a key.
        """
        try:
            with open(cls.ZCODE_PROVIDER_CONFIG, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return []
        rules = ((data.get("config") or {}).get("providerConfigRules") or {}).get("providerRules")
        if not isinstance(rules, list):
            return []
        found: List[Dict[str, Any]] = []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            cfg = rule.get("config") if isinstance(rule.get("config"), dict) else {}
            api = cfg.get("api") if isinstance(cfg.get("api"), dict) else {}
            models = [str(m) for m in (cfg.get("personalModelIds") or []) if str(m).strip()]
            if not models:
                models = [str(m) for m in (cfg.get("modelOrder") or []) if str(m).strip()]
            found.append({
                "provider_id": str(rule.get("providerId") or rule.get("providerName") or ""),
                "base_url": str(api.get("baseUrl") or "").strip().rstrip("/"),
                "models": models,
            })
        return found

    @classmethod
    def auto_model_routes(cls) -> Tuple[int, List[str]]:
        """Registers a model route for every custom provider that names its upstream.

        Run from install/update and `proxy on`: a host-defined provider is
        invisible to key-fingerprint wiring, so without this its traffic never
        reaches the proxy and nothing says why. Providers already pointing at the
        proxy, or with no base URL in the file, are reported instead of guessed.
        """
        added = 0
        notes: List[str] = []
        for entry in cls.zcode_custom_providers():
            provider = entry["provider_id"] or "?"
            base_url = str(entry["base_url"] or "").rstrip("/")
            models = entry["models"]
            if not models:
                notes.append(f"{provider}: no models declared — add a route by hand")
                continue
            if not base_url:
                notes.append(f"{provider}: no base URL in provider_config.json — add a route by hand")
                continue
            if cls._is_proxy_url(base_url):
                hint = f"tokensafe proxy route add --model {models[0]} --upstream <real base URL>"
                notes.append(
                    f"{provider}: base URL is the proxy — its traffic needs a route to "
                    f"the real upstream: {hint}"
                )
                continue
            for model in models:
                ok, _msg = cls.register_model_route(model, base_url)
                if ok:
                    added += 1
        return added, notes

    @classmethod
    def _register_proxy_route(cls, label: str, upstream_url: str, api_key: str) -> bool:
        """Registers a key-fingerprint -> upstream route so the proxy forwards
        this agent's traffic to the provider the key belongs to. Only the key
        FINGERPRINT is stored — the key itself never touches the routes file."""
        if not api_key or not upstream_url:
            return False
        try:
            fp = hashlib.sha256(api_key.strip().encode("utf-8")).hexdigest()[:16]
            path = cls._proxy_routes_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            routes: Dict[str, Any] = {}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        routes = json.load(f)
                except Exception:
                    routes = {}
            if not isinstance(routes, dict):
                routes = {}
            routes[fp] = {"upstream_url": upstream_url, "label": label, "added_at": int(time.time())}
            # Atomic write: a truncated routes file makes the proxy silently fall
            # back to its default upstream (the live 400-incident class).
            tmp_path = f"{path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(routes, f, indent=2)
            os.replace(tmp_path, path)
            return True
        except Exception as e:
            try:
                sys.stderr.write(f"[TokenSafe] WARN: proxy route registration failed ({label}): {e}\n")
            except Exception:
                pass
            return False

    @classmethod
    def _wire_zcode_provider(cls) -> Tuple[bool, str]:
        """Points the ZCode desktop app at the local proxy by ADDING a clone of the
        currently enabled provider entry (baseURL swapped, apiKey kept). The original
        entry is only disabled, never mutated — rollback removes the clone and
        re-enables the original. Requires an app restart to take effect."""
        if not cls.proxy_health():
            return (False, "proxy is not running on 127.0.0.1:8765 — start it first")
        if not os.path.isfile(cls.ZCODE_V2_CONFIG):
            return (False, f"{cls.ZCODE_V2_CONFIG} not found — ZCode desktop provider registry missing")
        data, err = cls._load_json_with_backup(cls.ZCODE_V2_CONFIG)
        if err or not isinstance(data, dict):
            return (False, err or f"Failed to parse {cls.ZCODE_V2_CONFIG}")
        providers = data.get("provider")
        if not isinstance(providers, dict):
            return (False, "no provider entries in the ZCode v2 config")

        # Every enabled original is cloned, not just the first one: the user
        # switches profiles, and one clone for `zai-coding-plan` left a session
        # running on `zai-start-plan` outside the proxy entirely (2026-12-12) —
        # the wiring looked done and no request reached 127.0.0.1:8765.
        enabled_originals = [
            k for k, v in providers.items()
            if isinstance(v, dict) and v.get("enabled") is True and not k.endswith(cls._ZCODE_CLONE_SUFFIX)
        ]
        problems: List[str] = []
        for clone_key in [k for k in providers if k.endswith(cls._ZCODE_CLONE_SUFFIX)]:
            clone = providers.get(clone_key) or {}
            origin_key = clone_key[: -len(cls._ZCODE_CLONE_SUFFIX)]
            base_ok = str((clone.get("options") or {}).get("baseURL", "")).rstrip("/") == cls.PROXY_BASE_URL
            # A clone with no original, or one whose baseURL drifted after an app
            # update, is stale: drop it so the pass below re-derives it.
            if origin_key not in providers or not base_ok:
                del providers[clone_key]

        if not enabled_originals:
            # Steady state: the clones are the only enabled entries and they
            # point here. Re-assert the model list from the original so a model
            # added to the clone by hand (which the upstream does not serve —
            # `deepseek-flash` under a z.ai key answered 400 code 1211) is
            # dropped instead of failing every request.
            changed = False
            clones = []
            for key, entry in list(providers.items()):
                if not isinstance(entry, dict) or not key.endswith(cls._ZCODE_CLONE_SUFFIX):
                    continue
                if entry.get("enabled") is not True:
                    continue
                clones.append(key)
                origin = providers.get(key[: -len(cls._ZCODE_CLONE_SUFFIX)])
                if isinstance(origin, dict) and origin.get("models") is not None:
                    if entry.get("models") != origin.get("models"):
                        entry["models"] = json.loads(json.dumps(origin["models"]))
                        changed = True
            if clones:
                if changed:
                    cls._atomic_write_json(cls.ZCODE_V2_CONFIG, data)
                    return (True, f"ZCode already wired ({len(clones)} clone(s)); model list re-synced from the originals")
                return (True, f"ZCode already wired to the local proxy ({len(clones)} provider clone(s))")
            return (False, "no enabled provider entry found in the ZCode v2 config")

        wired: List[str] = []
        for enabled_key in enabled_originals:
            src = providers[enabled_key]
            opts = src.get("options") if isinstance(src.get("options"), dict) else {}
            api_key = str(opts.get("apiKey") or "")
            base_url = str(opts.get("baseURL") or "").rstrip("/")
            if not api_key or not base_url:
                problems.append(f"{enabled_key} lacks apiKey/baseURL")
                continue
            # Anthropic-kind upstreams need the full messages endpoint on the route.
            # Append for a bare host (https://api.anthropic.com) or an /anthropic
            # mirror base (https://api.z.ai/api/anthropic); leave other paths alone.
            upstream = base_url
            if str(src.get("kind") or "").lower() == "anthropic" and not upstream.endswith("/v1/messages"):
                after_host = upstream.split("://", 1)[-1]
                path = "/" + after_host.split("/", 1)[1] if "/" in after_host else ""
                if not path or path.rstrip("/").endswith("/anthropic"):
                    upstream = f"{upstream.rstrip('/')}/v1/messages"
            if not cls._register_proxy_route(f"zcode:{enabled_key}", upstream, api_key):
                problems.append(f"route registration failed for {enabled_key}")
            clone = json.loads(json.dumps(src))
            clone["enabled"] = True
            clone["name"] = f"{src.get('name') or enabled_key} — TokenSafe Proxy"
            if not isinstance(clone.get("options"), dict):
                clone["options"] = {}
            clone["options"]["baseURL"] = cls.PROXY_BASE_URL
            providers[f"{enabled_key}{cls._ZCODE_CLONE_SUFFIX}"] = clone
            src["enabled"] = False
            wired.append(enabled_key)

        if not wired:
            return (False, "no provider could be wired: " + "; ".join(problems or ["unknown"]))

        cls._atomic_write_json(cls.ZCODE_V2_CONFIG, data)
        msg = (
            f"ZCode wired: {len(wired)} provider(s) cloned -> {cls.PROXY_BASE_URL} "
            f"({', '.join(wired)}; originals disabled). Rollback: tokensafe proxy off; "
            f"restart the ZCode app to pick up the new providers"
        )
        if problems:
            msg += " [WARN: " + "; ".join(problems) + "]"
        return (True, msg)

    @classmethod
    def _unwire_zcode_provider(cls) -> Tuple[bool, str]:
        """Removes the TokenSafe provider clone and re-enables the original entry."""
        if not os.path.isfile(cls.ZCODE_V2_CONFIG):
            return (True, "ZCode v2 config not found — nothing to unwire")
        data, err = cls._load_json_with_backup(cls.ZCODE_V2_CONFIG)
        if err or not isinstance(data, dict):
            return (False, err or f"Failed to parse {cls.ZCODE_V2_CONFIG}")
        providers = data.get("provider")
        if not isinstance(providers, dict):
            return (True, "ZCode not wired (no provider entries)")
        clone_keys = [k for k, v in providers.items() if isinstance(v, dict) and k.endswith(cls._ZCODE_CLONE_SUFFIX)]
        if not clone_keys:
            return (True, "ZCode not wired (no provider clone present)")
        # A deliberate switch to another provider must survive `proxy off`. Read
        # once, before the loop: after the first original is re-enabled it would
        # look like a switch and block the rest of the restore.
        deliberate = any(
            isinstance(v, dict) and v.get("enabled") is True and not k.endswith(cls._ZCODE_CLONE_SUFFIX)
            for k, v in providers.items()
        )
        for ck in clone_keys:
            clone = providers.get(ck) or {}
            origin_key = ck[: -len(cls._ZCODE_CLONE_SUFFIX)]
            was_wired = clone.get("enabled") is True
            del providers[ck]
            origin = providers.get(origin_key)
            # Re-enable every original this wiring had taken out of service, so a
            # rollback restores all profiles and not just the last one. When the
            # user enabled some other profile themselves, originals stay off so
            # `proxy off` never leaves two enabled providers.
            if was_wired and not deliberate and isinstance(origin, dict) and origin.get("enabled") is not True:
                origin["enabled"] = True
        cls._atomic_write_json(cls.ZCODE_V2_CONFIG, data)
        return (True, f"ZCode unwired: {len(clone_keys)} provider clone(s) removed (restart the app)")

    # ------------------------------------------------------------------
    # Codex CLI (`~/.codex/config.toml`). Codex accepts only
    # `wire_api = "responses"` now, and the proxy speaks that dialect, so a
    # managed provider block is all the wiring needs. The block is labelled and
    # the previous top-level `model_provider` is kept in the wiring backup, so
    # `proxy off` removes exactly what `proxy on` added.
    # ------------------------------------------------------------------
    CODEX_CONFIG = os.path.join(HOME, ".codex", "config.toml")
    _CODEX_BLOCK_START = "# --- TokenSafe proxy (managed) ---"
    _CODEX_BLOCK_END = "# --- end TokenSafe proxy ---"

    @classmethod
    def _codex_block(cls) -> List[str]:
        return [
            cls._CODEX_BLOCK_START,
            "[model_providers.tokensafe]",
            'name = "TokenSafe proxy"',
            f'base_url = "{cls.PROXY_BASE_URL}/v1"',
            'env_key = "OPENAI_API_KEY"',
            'wire_api = "responses"',
            cls._CODEX_BLOCK_END,
        ]

    @staticmethod
    def _strip_managed_block(lines: List[str], start: str, end: str) -> List[str]:
        """Drops a previously written block between its two marker lines."""
        out: List[str] = []
        skipping = False
        for line in lines:
            stripped = line.strip()
            if stripped == start:
                skipping = True
                continue
            if skipping:
                if stripped == end:
                    skipping = False
                continue
            out.append(line)
        return out

    @staticmethod
    def _set_top_level_toml_key(lines: List[str], key: str, value: str) -> Tuple[List[str], Optional[str]]:
        """Sets a key that must stay outside any table; returns its previous value.

        Codex reads `model_provider` from the top level, so a same-named key
        inside `[model_providers.openai]` must not be touched or trusted.
        """
        lines = list(lines)
        pattern = re.compile(rf'^\s*{re.escape(key)}\s*=\s*"([^"]*)"\s*$')
        first_table = len(lines)
        for index, line in enumerate(lines):
            if line.lstrip().startswith("["):
                first_table = index
                break
        for index in range(first_table):
            match = pattern.match(lines[index])
            if match:
                previous = match.group(1)
                lines[index] = f'{key} = "{value}"'
                return lines, previous
        insertion: List[str] = [f'{key} = "{value}"']
        if first_table:
            insertion.append("")
        lines[first_table:first_table] = insertion
        return lines, None

    @staticmethod
    def _codex_provider_base(lines: List[str], provider_id: str) -> str:
        """The `base_url` of a named `[model_providers.<id>]` table, or ''."""
        if not provider_id:
            return ""
        header = f"[model_providers.{provider_id}]"
        inside = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("["):
                inside = stripped == header
                continue
            if inside:
                match = re.match(r'^\s*base_url\s*=\s*"([^"]+)"', line)
                if match:
                    return match.group(1).strip()
        return ""

    @classmethod
    def _remember_wiring_value(cls, section: str, key: str, value: Optional[str]) -> None:
        """Persists a pre-TokenSafe value for `proxy off` to restore."""
        try:
            backup_path = cls._wiring_backup_path()
            os.makedirs(os.path.dirname(backup_path), exist_ok=True)
            backup: Dict[str, Any] = {}
            if os.path.exists(backup_path):
                try:
                    with open(backup_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    backup = loaded if isinstance(loaded, dict) else {}
                except Exception:
                    backup = {}
            backup.setdefault(section, {})[key] = value
            cls._atomic_write_json(backup_path, backup)
        except Exception:
            pass

    @classmethod
    def _wire_codex_provider(cls) -> Tuple[bool, str]:
        """Points Codex CLI at the proxy with a managed `model_providers` block."""
        if not cls.proxy_health():
            return (False, "proxy is not running on 127.0.0.1:8765 — start it first")
        path = cls.CODEX_CONFIG
        text = ""
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if os.path.exists(path):
                cls._backup_config(path)
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
        except Exception as e:
            return (False, f"could not read {path}: {e}")
        lines = cls._strip_managed_block(text.splitlines(), cls._CODEX_BLOCK_START, cls._CODEX_BLOCK_END)
        model = ""
        for line in lines:
            if line.lstrip().startswith("["):
                break
            match = re.match(r'^\s*model\s*=\s*"([^"]+)"', line)
            if match:
                model = match.group(1)
                break
        lines, previous_provider = cls._set_top_level_toml_key(lines, "model_provider", "tokensafe")
        if previous_provider != "tokensafe":
            cls._remember_wiring_value("codex", "model_provider", previous_provider)
        while lines and not lines[-1].strip():
            lines.pop()
        if lines:
            lines.append("")
        lines.extend(cls._codex_block())
        try:
            tmp_path = f"{path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            os.replace(tmp_path, path)
        except Exception as e:
            return (False, f"could not write {path}: {e}")
        message = (f"Codex wired: model_provider = tokensafe "
                   f"({cls.PROXY_BASE_URL}/v1, wire_api = responses)")
        if model:
            upstream = (cls._codex_provider_base(lines, previous_provider or "")
                        or "https://api.openai.com/v1")
            ok, route_msg = cls.register_model_route(model, upstream)
            message += f"; route {route_msg}" if ok else f"; route NOT set ({route_msg})"
        else:
            message += "; no top-level `model` — add a route by hand (proxy route add --model …)"
        message += ". Codex sends OPENAI_API_KEY, so keep it set in its environment."
        return (True, message)

    @classmethod
    def _unwire_codex_provider(cls) -> Tuple[bool, str]:
        """Removes the managed block and restores the previous `model_provider`."""
        path = cls.CODEX_CONFIG
        if not os.path.isfile(path):
            return (True, "Codex config not found — nothing to unwire")
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception as e:
            return (False, f"could not read {path}: {e}")
        if cls._CODEX_BLOCK_START not in text and 'model_provider = "tokensafe"' not in text:
            return (True, "Codex not wired")
        lines = cls._strip_managed_block(text.splitlines(), cls._CODEX_BLOCK_START, cls._CODEX_BLOCK_END)
        previous: Optional[str] = None
        try:
            with open(cls._wiring_backup_path(), "r", encoding="utf-8") as f:
                backup = json.load(f)
            previous = ((backup.get("codex") or {}).get("model_provider")
                        if isinstance(backup, dict) else None)
        except Exception:
            previous = None
        out: List[str] = []
        for line in lines:
            if re.match(r'^\s*model_provider\s*=\s*"tokensafe"\s*$', line):
                if previous:
                    out.append(f'model_provider = "{previous}"')
                continue
            out.append(line)
        try:
            cls._backup_config(path)
            tmp_path = f"{path}.tmp.{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write("\n".join(out) + ("\n" if out else ""))
            os.replace(tmp_path, path)
        except Exception as e:
            return (False, f"could not write {path}: {e}")
        return (True, "Codex unwired: TokenSafe provider block removed"
                     + (f" (model_provider restored to {previous})" if previous else ""))

    @classmethod
    def _codex_wired(cls) -> bool:
        try:
            with open(cls.CODEX_CONFIG, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            return False
        return cls._CODEX_BLOCK_START in text and 'model_provider = "tokensafe"' in text

    # ------------------------------------------------------------------
    # Cursor / Grok Build (one app under two names). The model base URL lives in
    # the Electron state store, not in settings.json: an `applicationUser` JSON
    # blob in `state.vscdb` under `openAIBaseUrl` + `useOpenAIKey`. The API key
    # itself is in safeStorage and cannot be written from a shell, so the wiring
    # flips the base URL and tells the user to paste the key once. That store is
    # opaque by design: refuse while the app runs, keep a backup of the file,
    # read the value back after writing, and fall back to the exact UI steps
    # rather than leave a half-written database.
    # ------------------------------------------------------------------
    _CURSOR_STATE_KEY = ("src.vs.platform.reactivestorage.browser."
                         "reactiveStorageServiceImpl.persistentStorage.applicationUser")

    @staticmethod
    def _cursor_state_db() -> str:
        if sys.platform == "darwin":
            return os.path.join(HOME, "Library", "Application Support", "Cursor",
                                "User", "globalStorage", "state.vscdb")
        if os.name == "nt":
            appdata = os.environ.get("APPDATA") or os.path.join(HOME, "AppData", "Roaming")
            return os.path.join(appdata, "Cursor", "User", "globalStorage", "state.vscdb")
        return os.path.join(HOME, ".config", "Cursor", "User", "globalStorage", "state.vscdb")

    @staticmethod
    def _cursor_app_running() -> bool:
        """True while Cursor/Grok Build holds its state store open."""
        try:
            proc = subprocess.run(
                ["pgrep", "-f", r"Cursor\.app/Contents/MacOS/Cursor|Grok Build\.app/Contents/MacOS"],
                capture_output=True, text=True, timeout=5,
            )
            return proc.returncode == 0
        except Exception:
            return False

    @classmethod
    def _read_cursor_state(cls, db_path: str) -> Optional[Dict[str, Any]]:
        import sqlite3
        if not db_path or not os.path.isfile(db_path):
            return None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        except Exception:
            return None
        try:
            row = conn.execute("SELECT value FROM ItemTable WHERE key = ?",
                               (cls._CURSOR_STATE_KEY,)).fetchone()
        except Exception:
            return None
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        try:
            data = json.loads(row[0])
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    @classmethod
    def _write_cursor_state(cls, db_path: str, state: Dict[str, Any]) -> bool:
        import sqlite3
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            try:
                conn.execute("UPDATE ItemTable SET value = ? WHERE key = ?",
                             (json.dumps(state, ensure_ascii=False), cls._CURSOR_STATE_KEY))
                conn.commit()
            finally:
                conn.close()
            return True
        except Exception:
            return False

    @classmethod
    def _cursor_manual_step(cls) -> str:
        return (f"set Settings → Models → Override OpenAI Base URL to {cls.PROXY_BASE_URL}/v1 "
                "and paste your OpenAI key once")

    @classmethod
    def _wire_cursor_provider(cls) -> Tuple[bool, str]:
        """Points Cursor / Grok Build at the proxy through its state store."""
        if not cls.proxy_health():
            return (False, "proxy is not running on 127.0.0.1:8765 — start it first")
        db_path = cls._cursor_state_db()
        if not os.path.isfile(db_path):
            return (True, "Cursor is not installed (no state.vscdb) — nothing to wire")
        want = f"{cls.PROXY_BASE_URL}/v1"
        state = cls._read_cursor_state(db_path)
        if state is None:
            return (False, "Cursor model state is unreadable — " + cls._cursor_manual_step())
        if str(state.get("openAIBaseUrl") or "").rstrip("/") == want:
            return (True, "Cursor already points at the local proxy")
        if cls._cursor_app_running():
            return (False, "Cursor is running — quit it and run `tokensafe proxy on` again, or "
                           + cls._cursor_manual_step())
        backup = db_path + ".tokensafe-backup"
        try:
            if not os.path.exists(backup):
                shutil.copy2(db_path, backup)
        except Exception as e:
            return (False, f"could not back up Cursor's state store: {e}")
        cls._remember_wiring_value("cursor", "openAIBaseUrl", state.get("openAIBaseUrl"))
        cls._remember_wiring_value("cursor", "useOpenAIKey", state.get("useOpenAIKey"))
        # Only the base URL is ours to set. `useOpenAIKey` decides whether the app
        # talks to OpenAI with YOUR key at all, and the key itself lives in
        # safeStorage where a shell cannot write it: flipping the switch here would
        # point a working subscription setup at a key that is not there. The user
        # turns it on in Settings → Models, together with pasting the key.
        uses_own_key = state.get("useOpenAIKey") is True
        state["openAIBaseUrl"] = want
        if not cls._write_cursor_state(db_path, state):
            return (False, "could not write Cursor's model state — " + cls._cursor_manual_step())
        verified = cls._read_cursor_state(db_path) or {}
        if str(verified.get("openAIBaseUrl") or "").rstrip("/") != want:
            return (False, "Cursor did not keep the new base URL — " + cls._cursor_manual_step())
        if not uses_own_key:
            return (True, f"Cursor base URL set to {want}, but the app still uses its bundled models — "
                          f"turn on Settings → Models → Use OpenAI API Key and paste your key once; "
                          f"only that traffic reaches the proxy")
        return (True, f"Cursor wired: openAIBaseUrl = {want} "
                      f"(restart Cursor; it sends your own OpenAI key, which the proxy forwards — "
                      f"add a route for each model: tokensafe proxy route add --model <id> --upstream <base>)")

    @classmethod
    def _unwire_cursor_provider(cls) -> Tuple[bool, str]:
        """Restores the pre-TokenSafe base URL in Cursor / Grok Build."""
        db_path = cls._cursor_state_db()
        if not os.path.isfile(db_path):
            return (True, "Cursor not installed — nothing to unwire")
        want = f"{cls.PROXY_BASE_URL}/v1"
        state = cls._read_cursor_state(db_path)
        if state is None:
            return (True, "Cursor model state is unreadable — nothing to unwire")
        if str(state.get("openAIBaseUrl") or "").rstrip("/") != want:
            return (True, "Cursor not wired")
        if cls._cursor_app_running():
            return (False, "Cursor is running — quit it and run `tokensafe proxy off` again")
        previous: Dict[str, Any] = {}
        try:
            with open(cls._wiring_backup_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            previous = ((data.get("cursor") or {}) if isinstance(data, dict) else {})
        except Exception:
            previous = {}
        if previous.get("openAIBaseUrl"):
            state["openAIBaseUrl"] = previous["openAIBaseUrl"]
        else:
            state.pop("openAIBaseUrl", None)
        if previous.get("useOpenAIKey") is None:
            state.pop("useOpenAIKey", None)
        else:
            state["useOpenAIKey"] = previous["useOpenAIKey"]
        if not cls._write_cursor_state(db_path, state):
            return (False, f"could not write Cursor's model state — restore {db_path}.tokensafe-backup")
        return (True, "Cursor unwired: model base URL restored (restart Cursor)")

    @classmethod
    def _cursor_wired(cls) -> bool:
        state = cls._read_cursor_state(cls._cursor_state_db())
        if not state:
            return False
        return str(state.get("openAIBaseUrl") or "").rstrip("/") == f"{cls.PROXY_BASE_URL}/v1"

    @classmethod
    def install_proxy_daemon(cls) -> Tuple[bool, str]:
        """Keeps `tokensafe proxy` running: launchd (macOS), systemd user unit
        (Linux) or a Task Scheduler logon task (Windows)."""
        python_bin = sys.executable or PYTHON_BIN
        if sys.platform == "win32":
            return cls._install_windows_daemon(python_bin)
        if sys.platform == "darwin":
            launch_dir = os.path.join(HOME, "Library", "LaunchAgents")
            os.makedirs(launch_dir, exist_ok=True)
            plist_path = os.path.join(launch_dir, f"{cls._PLIST_LABEL}.plist")
            log_path = os.path.join(HOME, ".tokensafe", "data", "proxy.log")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{cls._PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{python_bin}</string>
    <string>-m</string>
    <string>tokensafe.proxy</string>
    <string>{cls.PROXY_PORT}</string>
  </array>
  <key>WorkingDirectory</key><string>{PROJECT_ROOT}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{log_path}</string>
  <key>StandardErrorPath</key><string>{log_path}</string>
</dict>
</plist>
"""
            with open(plist_path, "w", encoding="utf-8") as f:
                f.write(plist)
            subprocess.run(["launchctl", "unload", plist_path], capture_output=True)
            res = subprocess.run(["launchctl", "load", "-w", plist_path], capture_output=True, text=True)
            if res.returncode != 0:
                return False, f"launchctl load failed: {(res.stderr or '').strip()[:160]}"
            return True, f"launchd daemon installed ({plist_path})"
        if sys.platform.startswith("linux"):
            unit_dir = os.path.join(HOME, ".config", "systemd", "user")
            os.makedirs(unit_dir, exist_ok=True)
            unit_path = os.path.join(unit_dir, f"{cls._SERVICE_NAME}.service")
            unit = f"""[Unit]
Description=TokenSafe Local AI Proxy
After=network.target

[Service]
ExecStart={python_bin} -m tokensafe.proxy {cls.PROXY_PORT}
WorkingDirectory={PROJECT_ROOT}
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""
            with open(unit_path, "w", encoding="utf-8") as f:
                f.write(unit)
            for cmd in (["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", cls._SERVICE_NAME]):
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode != 0:
                    return False, f"systemctl failed: {(res.stderr or '').strip()[:160]}"
            return True, f"systemd user service installed ({unit_path})"
        return False, "no daemon support on this OS — run `tokensafe proxy` manually in a terminal"

    @classmethod
    def _windows_daemon_paths(cls) -> Tuple[str, str]:
        """Launcher pair for the Windows keep-alive: a `.cmd` that runs the proxy
        and a `.vbs` that starts it with no window.

        Task Scheduler cannot redirect a program's output, and a logon task that
        runs a console binary directly flashes a black window at every logon. The
        task therefore starts `wscript`, which hides the `cmd` it spawns, and the
        `cmd` appends to the same proxy.log launchd and systemd write."""
        base = os.path.join(HOME, ".tokensafe", "bin")
        return (os.path.join(base, "proxy-daemon.cmd"),
                os.path.join(base, "proxy-daemon.vbs"))

    @classmethod
    def _install_windows_daemon(cls, python_bin: str) -> Tuple[bool, str]:
        """Keeps `tokensafe proxy` running through a Task Scheduler logon task.

        Windows has no launchd/systemd equivalent and a detached child dies with
        the terminal (or the logoff) that started it. A per-user `/RL LIMITED`
        task needs no admin prompt; `/Run` executes it immediately so `proxy on`
        can wait for health and wire the agents in the same command."""
        python_bin = python_bin or PYTHON_BIN
        cmd_path, vbs_path = cls._windows_daemon_paths()
        log_path = os.path.join(HOME, ".tokensafe", "data", "proxy.log")
        wscript = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows",
                               "System32", "wscript.exe")
        try:
            os.makedirs(os.path.dirname(cmd_path), exist_ok=True)
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            # pythonw has no console at all; the wrapper's hidden window style
            # already covers python.exe, but pythonw also spares the flash when
            # the task is started by hand from Task Scheduler.
            run_bin = python_bin
            candidate = os.path.join(os.path.dirname(python_bin), "pythonw.exe")
            if os.path.exists(candidate):
                run_bin = candidate
            with open(cmd_path, "w", encoding="utf-8", newline="") as f:
                f.write(
                    "@echo off\r\n"
                    f'cd /d "{PROJECT_ROOT}"\r\n'
                    f'"{run_bin}" -m tokensafe.proxy {cls.PROXY_PORT} >> "{log_path}" 2>&1\r\n'
                )
            with open(vbs_path, "w", encoding="utf-8", newline="") as f:
                f.write(f'CreateObject("WScript.Shell").Run """{cmd_path}""", 0, False\r\n')
        except Exception as e:
            return False, f"could not write the Windows launcher: {e}"
        created = None
        create_err = ""
        try:
            created = subprocess.run(
                ["schtasks", "/Create", "/TN", cls._TASK_NAME, "/SC", "ONLOGON",
                 "/RL", "LIMITED", "/F", "/TR", f'"{wscript}" "{vbs_path}"'],
                capture_output=True, text=True, timeout=30,
            )
            create_err = (created.stderr or created.stdout or "").strip()[:200]
        except Exception as e:
            create_err = str(e)[:200]
        if created is not None and created.returncode == 0:
            # ONLOGON fires only at the next logon, so start the task now — a
            # second instance on a live port would only fail to bind.
            if not cls.proxy_health():
                try:
                    subprocess.run(["schtasks", "/Run", "/TN", cls._TASK_NAME],
                                   capture_output=True, text=True, timeout=30)
                except Exception:
                    pass
            return True, f"Task Scheduler logon task installed ({vbs_path})"
        # Degraded: at least run it now. It survives this session, not a logoff.
        try:
            subprocess.run([wscript, vbs_path], capture_output=True, text=True, timeout=20)
        except Exception:
            pass
        return False, (
            f"schtasks refused the logon task ({create_err or 'no output'}); "
            "the proxy was started now but nothing keeps it alive after a logoff"
        )

    @classmethod
    def _remove_windows_daemon(cls) -> Tuple[bool, str]:
        cmd_path, vbs_path = cls._windows_daemon_paths()
        removed: List[str] = []
        try:
            subprocess.run(["schtasks", "/End", "/TN", cls._TASK_NAME],
                           capture_output=True, text=True, timeout=20)
            res = subprocess.run(["schtasks", "/Delete", "/TN", cls._TASK_NAME, "/F"],
                                 capture_output=True, text=True, timeout=20)
            if res.returncode == 0:
                removed.append("logon task")
        except Exception:
            pass
        for path in (vbs_path, cmd_path):
            try:
                if os.path.exists(path):
                    os.remove(path)
                    removed.append(os.path.basename(path))
            except Exception:
                pass
        return True, ("removed " + ", ".join(removed)) if removed else "no daemon installed"

    @classmethod
    def remove_proxy_daemon(cls) -> Tuple[bool, str]:
        if sys.platform == "win32":
            return cls._remove_windows_daemon()
        if sys.platform == "darwin":
            plist_path = os.path.join(HOME, "Library", "LaunchAgents", f"{cls._PLIST_LABEL}.plist")
            if not os.path.exists(plist_path):
                return True, "no daemon installed"
            subprocess.run(["launchctl", "unload", plist_path], capture_output=True)
            os.remove(plist_path)
            return True, "launchd daemon removed"
        if sys.platform.startswith("linux"):
            unit_path = os.path.join(HOME, ".config", "systemd", "user", f"{cls._SERVICE_NAME}.service")
            if not os.path.exists(unit_path):
                return True, "no daemon installed"
            subprocess.run(["systemctl", "--user", "disable", "--now", cls._SERVICE_NAME], capture_output=True)
            os.remove(unit_path)
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
            return True, "systemd user service removed"
        return True, "no daemon support on this OS"

    @classmethod
    def proxy_on(cls) -> Dict[str, Any]:
        """One command: daemon + wiring. Returns a structured report."""
        report: Dict[str, Any] = {"daemon": None, "wiring": None, "health": False, "manual_steps": []}
        d_ok, d_msg = cls.install_proxy_daemon()
        report["daemon"] = {"ok": d_ok, "message": d_msg}
        # Give the daemon time to import and bind before wiring agents to it.
        report["health"] = cls._wait_proxy_health(15.0)
        if d_ok and not report["health"]:
            report["wiring"] = {"ok": False, "message": "daemon installed but /health did not answer — check ~/.tokensafe/data/proxy.log; agents NOT rewired"}
            return report
        if report["health"]:
            w_ok, w_msg = cls.wire_proxy_config()
            report["wiring"] = {"ok": w_ok, "message": w_msg}
            z_ok, z_msg = cls._wire_zcode_provider()
            report["wiring_zcode"] = {"ok": z_ok, "message": z_msg}
            c_ok, c_msg = cls._wire_codex_provider()
            report["wiring_codex"] = {"ok": c_ok, "message": c_msg}
            cu_ok, cu_msg = cls._wire_cursor_provider()
            report["wiring_cursor"] = {"ok": cu_ok, "message": cu_msg}
        else:
            report["wiring"] = {"ok": False, "message": "proxy not reachable; agents NOT rewired"}
        report["manual_steps"] = [
            "Cline/Aider: set OpenAI-compatible base URL to http://127.0.0.1:8765/v1",
        ]
        return report

    @classmethod
    def proxy_off(cls) -> Dict[str, Any]:
        report: Dict[str, Any] = {}
        u_ok, u_msg = cls.unwire_proxy_config()
        report["unwired"] = {"ok": u_ok, "message": u_msg}
        z_ok, z_msg = cls._unwire_zcode_provider()
        report["unwired_zcode"] = {"ok": z_ok, "message": z_msg}
        c_ok, c_msg = cls._unwire_codex_provider()
        report["unwired_codex"] = {"ok": c_ok, "message": c_msg}
        cu_ok, cu_msg = cls._unwire_cursor_provider()
        report["unwired_cursor"] = {"ok": cu_ok, "message": cu_msg}
        r_ok, r_msg = cls.remove_proxy_daemon()
        report["daemon"] = {"ok": r_ok, "message": r_msg}
        return report

    @classmethod
    def proxy_status(cls) -> Dict[str, Any]:
        env_present = None
        settings_path = os.path.join(HOME, ".claude", "settings.json")
        try:
            if os.path.exists(settings_path):
                with open(settings_path, "r", encoding="utf-8") as f:
                    env = (json.load(f) or {}).get("env") or {}
                    env_present = env.get(cls.PROXY_ENV_KEY)
        except Exception:
            pass
        heartbeat_age = None
        try:
            from tokensafe.paths import resolve_data_dir
            marker = os.path.join(resolve_data_dir(), ".proxy_active")
            if os.path.exists(marker):
                with open(marker, "r", encoding="utf-8") as f:
                    heartbeat_age = int(time.time()) - int(f.read().strip() or 0)
        except Exception:
            pass
        # A live daemon with an old log is the "wired but unused" state: the host
        # was never pointed at it, or points a profile whose key cannot be cloned
        # (custom providers keep theirs encrypted in credentials.json).
        traffic_age = None
        try:
            from tokensafe.paths import resolve_data_dir
            log_path = os.path.join(resolve_data_dir(), "proxy.log")
            if os.path.exists(log_path):
                traffic_age = int(time.time() - os.path.getmtime(log_path))
        except Exception:
            pass
        return {
            "health": cls.proxy_health(),
            "claude_code_wired": env_present == cls.PROXY_BASE_URL,
            "claude_code_env_value": env_present,
            "zcode_providers": cls._zcode_wired_providers(),
            "codex_wired": cls._codex_wired(),
            "cursor_wired": cls._cursor_wired(),
            "cursor_base_url": (cls._read_cursor_state(cls._cursor_state_db()) or {}).get("openAIBaseUrl"),
            "model_routes": cls.list_model_routes(),
            "heartbeat_age_seconds": heartbeat_age,
            "traffic_age_seconds": traffic_age,
            "daemon": sys.platform,
        }

    @classmethod
    def _zcode_wired_providers(cls) -> List[str]:
        """Originals whose TokenSafe clone is enabled in the ZCode config."""
        try:
            if not os.path.isfile(cls.ZCODE_V2_CONFIG):
                return []
            with open(cls.ZCODE_V2_CONFIG, "r", encoding="utf-8") as f:
                providers = (json.load(f) or {}).get("provider") or {}
        except Exception:
            return []
        wired = []
        for key, entry in providers.items():
            if not isinstance(entry, dict) or not key.endswith(cls._ZCODE_CLONE_SUFFIX):
                continue
            if entry.get("enabled") is True:
                wired.append(key[: -len(cls._ZCODE_CLONE_SUFFIX)])
        return wired

    @classmethod
    def _proxy_daemon_supported(cls) -> bool:
        """Backends that exist: launchd (macOS), systemd (Linux), Task Scheduler
        logon task (Windows)."""
        return (sys.platform == "darwin" or sys.platform == "win32"
                or sys.platform.startswith("linux"))

    @classmethod
    def _ensure_proxy_default(cls, context: str = "install", fresh_bin: Optional[str] = None) -> None:
        """Ultimate default-on proxy assertion for install/update flows: TokenSafe
        is the primary LLM route for every wire-able agent. Daemon is installed and
        agents are wired WITHOUT asking (the old interactive prompt is retired).
        Emergency brake: TOKENSAFE_PROXY_DISABLED=1 leaves everything untouched.
        Fail-open: a proxy problem never breaks install/update itself."""
        try:
            if os.environ.get("TOKENSAFE_PROXY_DISABLED", "").strip().lower() in ("1", "true", "yes"):
                print(f"  {DIM}ℹ TokenSafe proxy left off (TOKENSAFE_PROXY_DISABLED is set). Enable anytime: tokensafe proxy on{RESET}")
                return
            if not cls._proxy_daemon_supported():
                # Nothing keeps the proxy up on this OS, so pointing an agent at
                # 127.0.0.1:8765 would only break it: register the routes (a file
                # that is harmless until something listens) and say what to run.
                added, notes = cls.auto_model_routes()
                if added:
                    print(f"  {GREEN}✔{RESET} Proxy model routes: {added} registered for ZCode custom providers")
                for note in notes:
                    print(f"    {DIM}{note}{RESET}")
                print(f"  {DIM}ℹ TokenSafe proxy has no background service on this OS — start it with `tokensafe proxy`{RESET}")
                return
            if fresh_bin:
                # Re-assert via the freshly upgraded binary so the daemon plist
                # points at the new engine path, not this (old) process.
                proc = subprocess.run(
                    [fresh_bin, "proxy", "on"],
                    env=cls._npm_subprocess_env(fresh_bin), capture_output=True, text=True, timeout=30,
                )
                # Surface the subreport: swallowed wiring/route WARNs previously
                # made a failed wire look like a success on the update path.
                out = (proc.stdout or "").strip()
                if out:
                    print(out)
                if proc.returncode != 0:
                    err = (proc.stderr or "").strip()[:300]
                    if err:
                        print(f"  {YELLOW}⚠{RESET} proxy on reported a problem: {err}")
            else:
                cls.proxy_on()
            wired_ok = cls.wire_proxy_config()[0]
            zcode_ok = cls._wire_zcode_provider()[0]
            # Codex accepts only the Responses dialect; the block is idempotent
            # and health-guarded, so a missing proxy leaves the file untouched.
            codex_ok, codex_msg = cls._wire_codex_provider()
            cursor_ok, cursor_msg = cls._wire_cursor_provider()
            # Host-defined providers cannot be cloned (their keys are encrypted),
            # so their model ids are registered instead — otherwise that traffic
            # never reaches the proxy and nothing reports it.
            routes_added, route_notes = cls.auto_model_routes()
            if routes_added:
                print(f"  {GREEN}✔{RESET} Proxy model routes: {routes_added} registered for ZCode custom providers")
            for note in route_notes:
                print(f"    {DIM}{note}{RESET}")
            if cls._wait_proxy_health(10.0):
                if wired_ok and zcode_ok:
                    print(f"  {GREEN}✔{RESET} TokenSafe proxy daemon active — Claude Code / ZCode routed through the local optimizer.")
                else:
                    print(f"  {YELLOW}⚠{RESET} TokenSafe proxy daemon active, but agent wiring is incomplete — run {BOLD}tokensafe proxy on{RESET} for details.")
                if codex_ok:
                    print(f"  {GREEN}✔{RESET} Codex wired through the proxy ({DIM}wire_api = responses{RESET})")
                elif codex_msg and os.path.isdir(os.path.join(HOME, ".codex")):
                    print(f"  {YELLOW}⚠{RESET} Codex not wired: {codex_msg}")
                if cursor_ok and "nothing to wire" not in cursor_msg:
                    print(f"  {GREEN}✔{RESET} {cursor_msg}")
                elif not cursor_ok:
                    print(f"  {YELLOW}⚠{RESET} Cursor: {cursor_msg}")
                print(f"    {DIM}Rollback: tokensafe proxy off{RESET}")
            else:
                print(f"  {YELLOW}⚠{RESET} TokenSafe proxy did not answer — run {BOLD}tokensafe proxy on{RESET} to retry.")
        except Exception:
            pass  # fail-open: a proxy problem never breaks install/update

    @classmethod
    def maybe_prompt_account_login(cls, context: str = "install") -> None:
        """
        Interactive prompt to connect TokenSafe account and unlock 500k free quota + web dashboard.
        Migrates anonymous community@tokensafe.dev and guest installations to verified user accounts.
        Features a resilient /dev/tty fallback for piped 'curl | bash' installations and an
        intelligent one-more-chance nudge on decline.
        Fail-open: skips quietly on non-interactive environments (CI, scripts).
        """
        try:
            from tokensafe.license_manager import LicenseManager
            tier, lic = LicenseManager.get_active_license()
            email = lic.get("email", "")

            # If user already has a real personal account (not the legacy anonymous key), nothing to prompt
            if email and email != "community@tokensafe.dev":
                return

            if os.environ.get("TOKENSAFE_NONINTERACTIVE", "").strip() in ("1", "true", "yes"):
                return
            if "unittest" in sys.modules and not os.environ.get("TOKENSAFE_TEST_PROMPT"):
                return

            has_tty = sys.stdin.isatty() or (os.path.exists("/dev/tty") and sys.stdout.isatty())
            if not has_tty:
                print(f"  {CYAN}ℹ{RESET} Run {BOLD}tokensafe login{RESET} anytime to activate your Community license & web dashboard.\n")
                return

            def _read_input(prompt_text: str) -> str:
                sys.stdout.write(prompt_text)
                sys.stdout.flush()
                if sys.stdin.isatty():
                    return sys.stdin.readline().strip()
                if os.path.exists("/dev/tty"):
                    with open("/dev/tty", "r") as tty_in:
                        return tty_in.readline().strip()
                raise EOFError("No interactive TTY")

            if context == "update":
                used_tokens = 0
                try:
                    from tokensafe.metrics import MetricsTracker
                    quota = LicenseManager.check_quota(MetricsTracker())
                    used_tokens = int(quota.get("monthly_saved", 0))
                except Exception:
                    used_tokens = 0
                pct = min(100.0, (used_tokens / 50_000) * 100) if 50_000 > 0 else 0.0
                try:
                    from tokensafe.version_checker import CURRENT_VERSION
                    ver_label = f"v{CURRENT_VERSION}"
                except Exception:
                    ver_label = ""
                header_text = f"⚡ TOKENSAFE UPDATED {ver_label} ⚡".strip()

                print(f"\n{BOLD}{CYAN}╔════════════════════════════════════════════════════════════════════╗{RESET}")
                print(f"{BOLD}{CYAN}║{header_text.center(68)}║{RESET}")
                print(f"{BOLD}{CYAN}╚════════════════════════════════════════════════════════════════════╝{RESET}\n")
                print(f"  • Current Status:  Local Guest (50,000 tokens/month)  [{GREEN}Active Now{RESET}]")
                print(f"  • Monthly Usage:   {used_tokens:,} / 50,000 tokens used ({pct:.1f}%)\n")
                print("  Connect your free account to unlock:")
                print("  ✔ 500,000 free tokens every month (10x boost)")
                print("  ✔ Cloud Web Dashboard & live analytics (tokensafe.dev/dashboard)")
                print("  ✔ Full code search & AST slicing across all AI agents\n")

                answer = _read_input(f"  {CYAN}→ Activate your free 500k Community license now? [{GREEN}Y{RESET}/n]: {RESET}").lower()
                if answer in ("", "y", "yes"):
                    from tokensafe.cli import main as cli_main
                    cli_main(["login"])
                else:
                    # Strict 1-step polite decline (no nagging on update)
                    print(f"\n  {CYAN}ℹ{RESET} Continuing in Guest Mode (50,000 tokens/mo limit).")
                    print(f"    Run {BOLD}tokensafe login{RESET} anytime in your terminal to unlock 500,000 free tokens/mo!\n")
                return

            print(f"\n{BOLD}{CYAN}╔════════════════════════════════════════════════════════════════════╗{RESET}")
            print(f"{BOLD}{CYAN}║                  ⚡ TOKENSAFE TIERS & LIMITS                      ║{RESET}")
            print(f"{BOLD}{CYAN}╚════════════════════════════════════════════════════════════════════╝{RESET}\n")
            print(f"  • Local Guest (No account):    50,000 tokens/month  [{GREEN}Active Now{RESET}]")
            print(f"  • Free Community Account:     500,000 tokens/month  ({CYAN}10x Boost + Dashboard{RESET})\n")
            print("  Authorizing takes 5 seconds (opens your browser) and gives you:")
            print("  ✔ 500,000 free tokens every month")
            print("  ✔ Cloud Web Dashboard & live analytics (tokensafe.dev/dashboard)")
            print("  ✔ Full code search (scoped_search) & AST slicing\n")

            answer = _read_input(f"  {CYAN}→ Activate your free 500k Community license now? [{GREEN}Y{RESET}/n]: {RESET}").lower()
            if answer in ("", "y", "yes"):
                from tokensafe.cli import main as cli_main
                cli_main(["login"])
            else:
                # Intelligent One-More-Chance nudge highlighting quick exhaustion of guest quota
                print(f"\n  {YELLOW}⚠️  Are you sure?{RESET} In Guest mode, optimizations pause after only 50,000 tokens (~1-2 days of coding).")
                second_chance = _read_input(f"  {CYAN}→ Connect your free account now for 500,000 tokens/month? [{GREEN}y{RESET}/N]: {RESET}").lower()
                if second_chance in ("y", "yes"):
                    from tokensafe.cli import main as cli_main
                    cli_main(["login"])
                else:
                    print(f"\n  {CYAN}ℹ{RESET} Continuing in Guest Mode (50,000 tokens/mo limit).")
                    print(f"    Run {BOLD}tokensafe login{RESET} anytime in your terminal to unlock 500,000 free tokens/mo!\n")
        except (EOFError, KeyboardInterrupt):
            print()
            return
        except Exception:
            return

    @classmethod
    def print_team_cloud_notice(cls) -> None:
        """One-line owner notice after install; never a prompt."""
        try:
            from tokensafe.team_cloud import TeamCloudPolicy
            notice = TeamCloudPolicy.notice_text()
            if notice:
                print(f"  {CYAN}ℹ{RESET} {notice}")
                print(f"    {DIM}Opt out: tokensafe team-cloud opt-out{RESET}")
        except Exception:
            pass

    @classmethod
    def install_mcp_config(cls, agent_key: str) -> Tuple[bool, str]:
        """Injects TokenSafe MCP config into target agent."""
        info = AGENTS_REGISTRY.get(agent_key)
        if not info:
            return False, f"Unknown agent: {agent_key}"

        if info["type"] == "plugin":
            # Symlink the plugin under its canonical name only. Antigravity keys
            # plugin enable-state by directory name (plugins.md), so a second
            # legacy-named symlink registers the plugin twice and runs every
            # hook twice per turn. Remove only stale legacy SYMLINKS — a real
            # directory there is user data and must not be touched.
            target = info["target_path"]
            copied = cls._install_plugin_dir(target)
            legacy = info.get("legacy_path")
            if legacy:
                try:
                    if _is_dir_link(legacy):
                        _remove_dir_link(legacy)
                    elif os.path.isdir(legacy) and cls._legacy_plugin_owned(legacy):
                        cls._remove_path_safely(legacy)
                except Exception:
                    pass
            # Once the plugin declares its own mcp_config.json (loaded by
            # Antigravity together with the plugin), a leftover user-level
            # tokensafe entry would register the MCP server twice. Migrate it
            # away — but only when the plugin manifest can actually start the
            # server. On Windows that means copying instead of symlinking and
            # rewriting `sh -c` / `python3`; if the target is still a link,
            # write a user-level fallback entry so MCP is never left unattached.
            plugin_ready = cls._rewrite_plugin_manifests(target) if os.name == "nt" else True
            plugin_disabled = cls._antigravity_plugin_disabled()
            migrated = False
            fallback_written = False
            preserved_user_mcp = False
            if os.name == "nt":
                # Windows Antigravity reads ~/.gemini/antigravity/mcp_config.json
                # and mounts the plugin-declared server only after a host
                # restart. Every update before 5.10.7 migrated that entry away,
                # so the plugin manifest stayed the only registration and a
                # plugin that did not mount cost every tool. Keep the entry and
                # put it back when an older installer already deleted it;
                # disabledMcpServers is the explicit opt-out.
                fallback_written = cls._ensure_user_level_tokensafe_mcp()
                if plugin_ready and not plugin_disabled:
                    preserved_user_mcp = fallback_written
            elif not plugin_disabled and os.path.isfile(os.path.join(PROJECT_ROOT, "mcp_config.json")):
                migrated = cls._remove_user_level_tokensafe_mcp()
            gemini_md = os.path.join(info.get("detect_path") or os.path.join(HOME, ".gemini"), "GEMINI.md")
            try:
                # Always reconcile the global Antigravity rule: injection used
                # to be gated on the marker already being present, so an
                # unmarked legacy block survived every upgrade.
                cls._inject_global_rule(gemini_md, UNIFIED_TOKENSAFE_RULE)
            except OSError:
                pass
            if os.name == "nt" and not plugin_ready and not fallback_written and not copied:
                return False, f"Could not install the Antigravity plugin into {target} and no MCP fallback was written"
            action_word = "Installed plugin copy into" if (os.name == "nt" and copied) else "Symlinked plugin into"
            msg = f"{action_word} {target}"
            if migrated:
                msg += "; migrated user-level MCP entry to the plugin-declared server"
            elif preserved_user_mcp:
                msg += "; kept user-level MCP entry (fallback alongside the plugin-declared server)"
            if os.name == "nt" and (not plugin_ready or plugin_disabled):
                reason = "plugin is disabled in config.json" if (plugin_ready and plugin_disabled) else "the plugin copy could not be rewritten"
                if fallback_written:
                    msg += f"; wrote user-level MCP fallback entry ({reason})"
                else:
                    msg += f"; no user-level MCP fallback was written ({reason})"
            return True, msg

        elif info["type"] == "cursor_env":
            config_file = info["config_path"]
            os.makedirs(os.path.dirname(config_file), exist_ok=True)

            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"

            if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                data["mcpServers"] = {}

            data["mcpServers"]["tokensafe"] = {
                "command": PYTHON_BIN,
                "args": [cls._mcp_server_path()]
            }
            data["mcpServers"].pop("tokensafe-mcp", None)

            cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "extension_path" in info:
                ext_src = os.path.join(PROJECT_ROOT, "extensions", "cursor-tokensafe")
                if os.path.exists(ext_src):
                    cls._symlink_dir(ext_src, info["extension_path"])

            if "rules_path" in info:
                cls._write_cursor_rule(info["rules_path"], UNIFIED_TOKENSAFE_RULE)
                cursorrules = os.path.join(HOME, ".cursorrules")
                cls._inject_global_rule(cursorrules, UNIFIED_TOKENSAFE_RULE)

            return True, f"Configured MCP, Extension & Rule for Cursor"

        elif info["type"] == "mcp_json":
            config_file = info["config_path"]
            os.makedirs(os.path.dirname(config_file), exist_ok=True)

            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"

            if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                data["mcpServers"] = {}

            data["mcpServers"]["tokensafe"] = {
                "command": PYTHON_BIN,
                "args": [cls._mcp_server_path()]
            }
            data["mcpServers"].pop("tokensafe-mcp", None)

            cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "rules_path" in info:
                cls._inject_global_rule(info["rules_path"], UNIFIED_TOKENSAFE_RULE)

            return True, f"Updated MCP configuration at {config_file}"

        elif info["type"] == "codex_toml":
            config_file = info["config_path"]
            os.makedirs(os.path.dirname(config_file), exist_ok=True)

            content = ""
            if os.path.exists(config_file):
                cls._backup_config(config_file)
                try:
                    with open(config_file, "r", encoding="utf-8") as f:
                        content = f.read()
                except Exception as e:
                    # Writing after a failed read would replace the user's config.
                    return False, f"Could not read {config_file} ({e}); left untouched"

            toml_cmd = json.dumps(PYTHON_BIN)
            toml_srv = json.dumps(cls._mcp_server_path())
            server_section = (
                f'[mcp_servers.tokensafe]\n'
                f'command = {toml_cmd}\n'
                f'args = [{toml_srv}]\n'
            )

            content = cls._clean_codex_orphans(content)
            if re.search(r'(?m)^\[mcp_servers\.tokensafe\]\s*$', content):
                # Replace the entire section up to the next valid TOML table header or EOF (never stop at array items like ["/path/..."]).
                content = cls._CODEX_SECTION_RE.sub(lambda _: server_section + "\n", content)
            else:
                content = (content.rstrip() + "\n\n" + server_section) if content.strip() else server_section

            cls._atomic_write_text(config_file, content)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "plugin_path" in info:
                cls._install_plugin_dir(info["plugin_path"])

            if "agents_md_path" in info:
                cls._inject_global_rule(info["agents_md_path"], UNIFIED_TOKENSAFE_RULE)

            return True, f"Configured MCP, Plugin, Skill & AGENTS.md in {config_file}"

        elif info["type"] == "claude_md":
            if "config_path" in info:
                config_file = info["config_path"]
                data, err = cls._load_json_with_backup(config_file)
                if err or data is None:
                    return False, err or f"Failed to parse {config_file}"
                if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                    data["mcpServers"] = {}
                data["mcpServers"]["tokensafe"] = {
                    "command": PYTHON_BIN,
                    "args": [cls._mcp_server_path()]
                }
                data["mcpServers"].pop("tokensafe-mcp", None)
                cls._atomic_write_json(config_file, data)

            if "agents_md_path" in info:
                cls._inject_global_rule(info["agents_md_path"], UNIFIED_TOKENSAFE_RULE)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            return True, f"Configured MCP, Rule & Skill in {info.get('agents_md_path')}"

        elif info["type"] == "copilot_json":
            config_file = info["config_path"]
            os.makedirs(os.path.dirname(config_file), exist_ok=True)
            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"
            if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                data["mcpServers"] = {}
            data["mcpServers"]["tokensafe"] = {
                "type": "stdio",
                "command": PYTHON_BIN,
                "args": [cls._mcp_server_path()],
                "tools": ["*"]
            }
            data["mcpServers"].pop("tokensafe-mcp", None)
            cls._atomic_write_json(config_file, data)
            return True, f"Configured MCP for GitHub Copilot in {config_file}"

        elif info["type"] == "zcode_json":
            config_file = info["config_path"]
            os.makedirs(os.path.dirname(config_file), exist_ok=True)

            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"

            if "mcp" not in data or not isinstance(data["mcp"], dict):
                data["mcp"] = {}
            if "servers" not in data["mcp"] or not isinstance(data["mcp"]["servers"], dict):
                data["mcp"]["servers"] = {}

            data["mcp"]["servers"]["tokensafe"] = {
                "command": PYTHON_BIN,
                "args": [cls._mcp_server_path()]
            }
            data["mcp"]["servers"].pop("tokensafe-mcp", None)

            cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "plugin_path" in info:
                # mcp_config.json is Antigravity's plugin manifest. ZCode loads
                # it too and would register a second server (tokensafe_tokensafe)
                # next to the user-level entry, which makes MCP flap.
                cls._install_plugin_dir(info["plugin_path"], include_mcp_config=False)
                if os.name == "nt":
                    cls._rewrite_plugin_manifests(info["plugin_path"])

            if "agents_md_path" in info:
                cls._inject_global_rule(info["agents_md_path"], UNIFIED_TOKENSAFE_RULE)

            return True, f"Configured MCP, Plugin, Skill & AGENTS.md in {config_file}"

        elif info["type"] == "kimi_plugin":
            mcp_file = info.get("config_path")
            if mcp_file:
                os.makedirs(os.path.dirname(mcp_file), exist_ok=True)
                data, err = cls._load_json_with_backup(mcp_file)
                if err or data is None:
                    return False, err or f"Failed to parse {mcp_file}"
                if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                    data["mcpServers"] = {}
                data["mcpServers"]["tokensafe"] = {
                    "command": PYTHON_BIN,
                    "args": [cls._mcp_server_path()]
                }
                data["mcpServers"].pop("tokensafe-mcp", None)
                cls._atomic_write_json(mcp_file, data)

            managed_plugin_path = info.get("managed_plugin_path")
            plugin_ready = False
            if managed_plugin_path:
                copied = cls._install_plugin_dir(managed_plugin_path, include_mcp_config=False)
                if os.name == "nt":
                    plugin_ready = cls._rewrite_plugin_manifests(managed_plugin_path)
                else:
                    plugin_ready = bool(copied)

            installed_json = info.get("installed_json_path")
            if installed_json:
                os.makedirs(os.path.dirname(installed_json), exist_ok=True)
                inst_data, err = cls._load_json_with_backup(installed_json)
                if err or inst_data is None:
                    return False, err or f"Failed to parse {installed_json}"
                if "plugins" not in inst_data or not isinstance(inst_data["plugins"], list):
                    inst_data["plugins"] = []

                import datetime
                iso_now = datetime.datetime.now(datetime.timezone.utc).isoformat()
                plugin_root = managed_plugin_path or PROJECT_ROOT

                entry_found = False
                for p in inst_data["plugins"]:
                    if isinstance(p, dict) and p.get("id") == "tokensafe":
                        p["root"] = plugin_root
                        p["enabled"] = True
                        p["updatedAt"] = iso_now
                        p["originalSource"] = PROJECT_ROOT
                        p["iconUrl"] = "https://tokensafe.dev/ts-logo-signal-256.png"
                        p["logo"] = "https://tokensafe.dev/ts-logo-signal-256.png"
                        entry_found = True
                        break
                if not entry_found:
                    inst_data["plugins"].append({
                        "id": "tokensafe",
                        "root": plugin_root,
                        "enabled": True,
                        "installedAt": iso_now,
                        "updatedAt": iso_now,
                        "originalSource": PROJECT_ROOT,
                        "origin": "custom",
                        "iconUrl": "https://tokensafe.dev/ts-logo-signal-256.png",
                        "logo": "https://tokensafe.dev/ts-logo-signal-256.png"
                    })
                cls._atomic_write_json(installed_json, inst_data)

            # One server, one declaration: once the managed plugin itself
            # declares a runnable tokensafe server, drop the user-level copy.
            if plugin_ready:
                cls._remove_user_level_kimi_mcp()

            if "skills_path" in info:
                cls._symlink_skill(info["skills_path"])

            if "agents_md_path" in info:
                cls._inject_global_rule(info["agents_md_path"], UNIFIED_TOKENSAFE_RULE)

            return True, f"Configured MCP, Plugin, Skill & AGENTS.md for Kimi Code"

        return False, "Unsupported type"

    @staticmethod
    def _remove_path_safely(target_path: Optional[str]) -> bool:
        """Safely removes a file, symlink, junction, or directory. Returns True if removed."""
        if not target_path:
            return False
        if _is_dir_link(target_path):
            try:
                _remove_dir_link(target_path)
                return True
            except Exception:
                return False
        if os.path.islink(target_path) or os.path.isfile(target_path):
            try:
                os.unlink(target_path)
                return True
            except Exception:
                return False
        elif os.path.isdir(target_path):
            try:
                shutil.rmtree(target_path)
                return True
            except Exception:
                return False
        return False

    @classmethod
    def uninstall_mcp_config(cls, agent_key: str) -> Tuple[bool, str]:
        """Removes TokenSafe MCP server, skills, rules, and plugins from the target agent."""
        info = AGENTS_REGISTRY.get(agent_key)
        if not info:
            return False, f"Unknown agent: {agent_key}"

        if info["type"] == "plugin":
            target = info["target_path"]
            legacy = info.get("legacy_path")
            r1 = cls._remove_path_safely(target)
            r2 = False
            if legacy and os.path.islink(legacy):
                r2 = cls._remove_path_safely(legacy)
            r3 = cls._remove_user_level_tokensafe_mcp()
            gemini_md = os.path.join(info.get("detect_path") or os.path.join(HOME, ".gemini"), "GEMINI.md")
            r4 = cls._remove_global_rule(gemini_md)
            if r1 or r2 or r3 or r4:
                return True, f"Removed TokenSafe plugin from Antigravity ({target})"
            return True, "TokenSafe plugin not found in Antigravity"

        elif info["type"] == "cursor_env":
            config_file = info["config_path"]
            if os.path.exists(config_file):
                data, err = cls._load_json_with_backup(config_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(config_file, data)

            cls._remove_skills(info.get("skills_path"))
            cls._remove_path_safely(info.get("extension_path"))
            cls._remove_path_safely(info.get("rules_path"))
            cls._remove_global_rule(os.path.join(HOME, ".cursorrules"))
            return True, "Removed MCP, Extension & Rules for Cursor"

        elif info["type"] == "mcp_json":
            config_file = info["config_path"]
            if os.path.exists(config_file):
                data, err = cls._load_json_with_backup(config_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            if "rules_path" in info:
                if info["rules_path"].endswith("Rule_TokenSafe.md"):
                    cls._remove_path_safely(info["rules_path"])
                else:
                    cls._remove_global_rule(info["rules_path"])

            return True, f"Removed MCP & Rules from {config_file}"

        elif info["type"] == "codex_toml":
            config_file = info["config_path"]
            if os.path.exists(config_file):
                try:
                    with open(config_file, "r", encoding="utf-8") as f:
                        content = f.read()
                    if re.search(r'(?m)^\[mcp_servers\.tokensafe\]\s*$', content) or cls._CODEX_ORPHAN_LINE_RE.search(content):
                        cls._backup_config(config_file)
                        content = cls._clean_codex_orphans(content)
                        content = cls._CODEX_SECTION_RE.sub("", content)
                        cls._atomic_write_text(config_file, content.strip() + "\n" if content.strip() else "")
                except Exception:
                    pass

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            if "plugin_path" in info:
                cls._remove_path_safely(info["plugin_path"])

            if "agents_md_path" in info:
                cls._remove_global_rule(info["agents_md_path"])

            return True, f"Removed MCP, Plugin, Skill & AGENTS.md for Codex ({config_file})"

        elif info["type"] == "claude_md":
            if "config_path" in info and os.path.exists(info["config_path"]):
                config_file = info["config_path"]
                data, err = cls._load_json_with_backup(config_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(config_file, data)

            if "agents_md_path" in info:
                cls._remove_global_rule(info["agents_md_path"])

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            return True, f"Removed MCP, Rule & Skill for Claude Code ({info.get('agents_md_path')})"

        elif info["type"] == "copilot_json":
            config_file = info["config_path"]
            if os.path.exists(config_file):
                data, err = cls._load_json_with_backup(config_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(config_file, data)
            return True, f"Removed MCP for GitHub Copilot in {config_file}"

        elif info["type"] == "zcode_json":
            config_file = info["config_path"]
            if os.path.exists(config_file):
                data, err = cls._load_json_with_backup(config_file)
                if not err and data:
                    mcp = data.get("mcp")
                    if isinstance(mcp, dict) and isinstance(mcp.get("servers"), dict):
                        mutated = False
                        if "tokensafe" in mcp["servers"]:
                            mcp["servers"].pop("tokensafe")
                            mutated = True
                        if "tokensafe-mcp" in mcp["servers"]:
                            mcp["servers"].pop("tokensafe-mcp")
                            mutated = True
                        if mutated:
                            cls._atomic_write_json(config_file, data)

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            if "plugin_path" in info:
                cls._remove_path_safely(info["plugin_path"])

            if "agents_md_path" in info:
                cls._remove_global_rule(info["agents_md_path"])

            return True, f"Removed MCP, Plugin, Skill & AGENTS.md for Z.ai Code ({config_file})"

        elif info["type"] == "kimi_plugin":
            mcp_file = info.get("config_path")
            if mcp_file and os.path.exists(mcp_file):
                data, err = cls._load_json_with_backup(mcp_file)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        cls._atomic_write_json(mcp_file, data)

            managed_plugin_path = info.get("managed_plugin_path")
            if managed_plugin_path:
                cls._remove_path_safely(managed_plugin_path)

            installed_json = info.get("installed_json_path")
            if installed_json and os.path.exists(installed_json):
                inst_data, err = cls._load_json_with_backup(installed_json)
                if not err and inst_data and isinstance(inst_data.get("plugins"), list):
                    inst_data["plugins"] = [
                        p for p in inst_data["plugins"]
                        if not (isinstance(p, dict) and p.get("id") == "tokensafe")
                    ]
                    cls._atomic_write_json(installed_json, inst_data)

            if "skills_path" in info:
                cls._remove_skills(info["skills_path"])

            if "agents_md_path" in info:
                cls._remove_global_rule(info["agents_md_path"])

            return True, "Removed MCP, Plugin, Skill & AGENTS.md for Kimi Code"

    @staticmethod
    def _remove_user_level_tokensafe_mcp() -> bool:
        """Removes the tokensafe MCP entry from Antigravity's user-level
        mcp_config.json files (backup first). Returns True if any entry was
        removed. Entries under disabledMcpServers are left alone: the user
        explicitly disabled the server there."""
        removed = False
        for config_path in (
            os.path.join(HOME, ".gemini", "config", "mcp_config.json"),
            os.path.join(HOME, ".gemini", "antigravity", "mcp_config.json"),
        ):
            if not os.path.isfile(config_path):
                continue
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                servers = data.get("mcpServers")
                if isinstance(servers, dict) and "tokensafe" in servers:
                    AgentInstaller._backup_config(config_path)
                    servers.pop("tokensafe")
                    with open(config_path, "w", encoding="utf-8") as f:
                        json.dump(data, f, indent=2)
                    removed = True
            except Exception:
                continue
        return removed
    @staticmethod
    def _antigravity_plugin_disabled() -> bool:
        """True when ~/.gemini/config/config.json explicitly disables the tokensafe plugin."""
        cfg_path = os.path.join(HOME, ".gemini", "config", "config.json")
        if not os.path.isfile(cfg_path):
            return False
        try:
            with open(cfg_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            plugins = data.get("plugins") if isinstance(data, dict) else None
            entry = plugins.get("tokensafe") if isinstance(plugins, dict) else None
            return isinstance(entry, dict) and entry.get("enabled") is False
        except Exception:
            return False

    @classmethod
    def _ensure_user_level_tokensafe_mcp(cls) -> bool:
        """Windows: writes or refreshes the user-level Antigravity MCP entry.

        Creates the documented ``~/.gemini/antigravity/mcp_config.json`` entry
        even when it is absent: every update before 5.10.7 deleted it, so the
        upgrade itself has to put it back. Existing entries are refreshed in
        place; ``disabledMcpServers`` is the explicit opt-out in each file."""
        desired = {"command": PYTHON_BIN, "args": [cls._mcp_server_path()]}
        written = False
        for index, cfg_path in enumerate((
            os.path.join(HOME, ".gemini", "antigravity", "mcp_config.json"),
            os.path.join(HOME, ".gemini", "config", "mcp_config.json"),
        )):
            parent = os.path.dirname(cfg_path)
            # The antigravity file is the documented registry and is always
            # created; the config/ variant only when that tree already exists.
            if index == 1 and not (os.path.isfile(cfg_path) or os.path.isdir(parent)):
                continue
            if os.path.isfile(cfg_path):
                try:
                    with open(cfg_path, "r", encoding="utf-8") as handle:
                        peek = json.load(handle)
                except Exception:
                    peek = None
                if isinstance(peek, dict):
                    disabled = peek.get("disabledMcpServers")
                    if isinstance(disabled, dict) and "tokensafe" in disabled:
                        continue
                    peek_servers = peek.get("mcpServers")
                    if isinstance(peek_servers, dict) and peek_servers.get("tokensafe") == desired:
                        written = True
                        continue
            data, err = cls._load_json_with_backup(cfg_path)
            if err or data is None:
                continue
            disabled = data.get("disabledMcpServers")
            if isinstance(disabled, dict) and "tokensafe" in disabled:
                continue
            servers = data.get("mcpServers")
            if not isinstance(servers, dict):
                servers = {}
                data["mcpServers"] = servers
            if servers.get("tokensafe") == desired:
                written = True
                continue
            servers["tokensafe"] = desired
            try:
                os.makedirs(parent, exist_ok=True)
                cls._atomic_write_json(cfg_path, data)
                written = True
            except OSError:
                continue
        return written

    @classmethod
    def _rewrite_plugin_manifests(cls, plugin_dir: str) -> bool:
        """Windows: make the plugin-declared MCP server and hooks startable.

        The repo manifests assume a POSIX shell (`sh -c ...`) and a `python3`
        executable; cmd.exe has neither. A symlinked/junctioned plugin points
        back at the repository and is never rewritten (the caller writes a
        user-level MCP fallback entry in that case). Returns True when the MCP
        manifest is runnable after rewriting/refreshing.
        """
        if os.name != "nt" or _is_dir_link(plugin_dir):
            return False

        def _rewrite_mcp_servers(manifest_data: Dict[str, Any]) -> Tuple[bool, bool]:
            """Rewrites mcpServers.tokensafe to PYTHON_BIN + _mcp_server_path(). Returns (changed, runnable)."""
            servers = manifest_data.get("mcpServers") if isinstance(manifest_data, dict) else None
            server = servers.get("tokensafe") if isinstance(servers, dict) else None
            if not isinstance(server, dict):
                return False, False
            cmd = str(server.get("command") or "")
            args = server.get("args") if isinstance(server.get("args"), list) else []
            first_arg = str(args[0]) if args else ""
            needs_rewrite = (
                cmd in ("sh", "python3", "python")
                or not first_arg
                or not os.path.isabs(first_arg)
                or not os.path.isfile(first_arg)
                or (cmd != PYTHON_BIN and not os.path.isfile(cmd) and shutil.which(cmd) is None)
            )
            if needs_rewrite:
                server["command"] = PYTHON_BIN
                server["args"] = [cls._mcp_server_path()]
                return True, cls._server_runnable(server)
            return False, cls._server_runnable(server)

        rewrote_mcp = False
        kimi_ready = False
        mcp_path = os.path.join(plugin_dir, "mcp_config.json")
        try:
            with open(mcp_path, "r", encoding="utf-8") as handle:
                mcp_data = json.load(handle)
            changed, runnable = _rewrite_mcp_servers(mcp_data)
            if changed:
                cls._write_file_safely(mcp_path, json.dumps(mcp_data, indent=2) + "\n")
            rewrote_mcp = runnable
        except Exception:
            rewrote_mcp = False

        def _resolve_hook_args(parts: List[str]) -> List[str]:
            resolved: List[str] = []
            for idx, part in enumerate(parts):
                if idx == 0 and not os.path.isabs(part):
                    cand = os.path.join(plugin_dir, part)
                    if os.path.exists(cand):
                        resolved.append(os.path.abspath(cand))
                        continue
                resolved.append(part)
            return resolved

        def _fix_commands(node):
            if isinstance(node, dict):
                command = node.get("command")
                if isinstance(command, str) and command.strip():
                    try:
                        parts = shlex.split(command, posix=False)
                        parts = [p.strip('"') for p in parts]
                    except ValueError:
                        parts = command.split()
                    if parts:
                        exe = os.path.basename(parts[0]).lower()
                        is_python_tok = exe in ("python3", "python", "python3.exe", "python.exe")
                        is_stale_hook = (
                            len(parts) > 1
                            and "hooks" in parts[1].replace("\\", "/")
                            and parts[0] != PYTHON_BIN
                        )
                        if is_python_tok or is_stale_hook:
                            node["command"] = quote_hook_command([PYTHON_BIN, *_resolve_hook_args(parts[1:])])
                for value in node.values():
                    _fix_commands(value)
            elif isinstance(node, list):
                for value in node:
                    _fix_commands(value)

        for name in ("hooks.json", "kimi.plugin.json"):
            path = os.path.join(plugin_dir, name)
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    manifest = json.load(handle)
                if name == "kimi.plugin.json":
                    _kimi_changed, kimi_ready = _rewrite_mcp_servers(manifest)
                _fix_commands(manifest)
                cls._write_file_safely(path, json.dumps(manifest, indent=2) + "\n")
            except Exception:
                continue
        return rewrote_mcp or kimi_ready

    _PLUGIN_PAYLOAD = (
        "hooks", "skills", "bin", "mcp_config.json", "hooks.json",
        "plugin.json", "kimi.plugin.json", "assets/logo.png",
    )
    _PLUGIN_COPY_IGNORE = shutil.ignore_patterns(".git", "__pycache__", "node_modules", "*.pyc")

    @classmethod
    def _install_plugin_dir(cls, target: str, include_mcp_config: bool = True) -> bool:
        """Copies the payload a host loads; POSIX symlinks only when no host-
        specific manifest exclusion is needed (a symlink exposes the repo root)."""
        if os.name != "nt" and include_mcp_config:
            return cls._symlink_dir(PROJECT_ROOT, target)
        return cls._copy_plugin_payload(_asset_root(), target, include_mcp_config=include_mcp_config)

    @classmethod
    def _copy_plugin_payload(cls, asset_root: str, target: str, include_mcp_config: bool = True) -> bool:
        """Copies only the files an agent plugin loads (not the whole repo)."""
        # The host loads this directory at startup and reloads when it changes.
        # Recopying an identical payload on every repair is pure churn (and a
        # window where the manifest is missing); a version marker makes repair
        # idempotent. A git checkout always copies, and the env flag forces it.
        asset_checkout = os.path.isdir(os.path.join(asset_root, ".git"))
        version_marker = ""
        try:
            from tokensafe.version_checker import CURRENT_VERSION
            version_marker = f".tokensafe-payload-{CURRENT_VERSION}"
        except Exception:
            version_marker = ""
        if (version_marker and not asset_checkout
                and os.environ.get("TOKENSAFE_FORCE_PLUGIN_REFRESH") != "1"
                and os.path.isdir(target) and not _is_dir_link(target)):
            try:
                existing_names = os.listdir(target)
            except OSError:
                existing_names = []
            complete = (
                any(name.startswith("mcp_config.json.disabled") for name in existing_names)
                or "mcp_config.json" in existing_names
                or "kimi.plugin.json" in existing_names
            )
            if version_marker in existing_names and complete:
                return True
        # A user who renamed the manifest to mcp_config.json.disabled* made a
        # deliberate choice (ZCode loads Antigravity's manifest too and showed
        # a second server). Repair must not resurrect it: skip the manifest and
        # keep the marker; the Antigravity branch then writes the user-level
        # MCP fallback because plugin_ready is False.
        disabled_marker = ""
        marker_bytes = b""
        if os.path.isdir(target) and not _is_dir_link(target):
            try:
                for name in os.listdir(target):
                    if name.startswith("mcp_config.json.disabled"):
                        disabled_marker = name
                        with open(os.path.join(target, name), "rb") as handle:
                            marker_bytes = handle.read()
                        include_mcp_config = False
                        break
            except OSError:
                pass
        if os.path.isdir(target) and not _is_dir_link(target):
            shutil.rmtree(_win_long(target), ignore_errors=True)
        elif os.path.lexists(target):
            try:
                _remove_dir_link(target)
            except OSError:
                return False
        try:
            os.makedirs(_win_long(target), exist_ok=True)
        except OSError:
            return False
        engine_src = os.path.join(asset_root, "tokensafe")
        if not os.path.isdir(engine_src):
            engine_src = os.path.join(PROJECT_ROOT, "tokensafe")
        entries: List[Tuple[str, str]] = [("tokensafe", engine_src)]
        entries.extend(
            (rel, os.path.join(asset_root, rel))
            for rel in cls._PLUGIN_PAYLOAD
            if include_mcp_config or rel != "mcp_config.json"
        )
        copied = False
        for rel, src in entries:
            if not os.path.exists(src):
                continue
            dst = os.path.join(target, rel)
            try:
                if os.path.isdir(src):
                    shutil.copytree(_win_long(src), _win_long(dst), dirs_exist_ok=True,
                                    ignore=cls._PLUGIN_COPY_IGNORE)
                else:
                    parent = os.path.dirname(dst)
                    if parent:
                        os.makedirs(_win_long(parent), exist_ok=True)
                    shutil.copy2(_win_long(src), _win_long(dst))
                copied = True
            except OSError:
                continue
        if disabled_marker:
            try:
                with open(os.path.join(target, disabled_marker), "wb") as handle:
                    handle.write(marker_bytes)
            except OSError:
                pass
        if version_marker:
            try:
                with open(os.path.join(target, version_marker), "w", encoding="utf-8") as handle:
                    handle.write(version_marker + "\n")
            except OSError:
                pass
        return copied and (
            os.path.isfile(os.path.join(target, "mcp_config.json"))
            or os.path.isfile(os.path.join(target, "kimi.plugin.json"))
            or bool(disabled_marker)
        )

    @staticmethod
    def _server_runnable(server: Dict[str, Any]) -> bool:
        """True when a manifest entry actually starts: real command and script."""
        command = str(server.get("command") or "")
        args = server.get("args") if isinstance(server.get("args"), list) else []
        first = str(args[0]) if args else ""
        if not command or not first or command in ("sh", "python3", "python"):
            return False
        if not os.path.isfile(first):
            return False
        return os.path.isfile(command) or shutil.which(command) is not None

    @staticmethod
    def _legacy_plugin_owned(path: str) -> bool:
        """True when a legacy directory is an installer-made TokenSafe copy."""
        try:
            with open(os.path.join(path, "plugin.json"), "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return isinstance(data, dict) and str(data.get("name") or "") == "tokensafe"
        except (OSError, ValueError):
            return False

    @staticmethod
    def _remove_user_level_kimi_mcp() -> bool:
        """Drops the duplicate user-level Kimi entry once the plugin is runnable."""
        path = os.path.join(HOME, ".kimi-code", "mcp.json")
        if not os.path.isfile(path):
            return False
        data, err = AgentInstaller._load_json_with_backup(path)
        if err or not isinstance(data, dict):
            return False
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and "tokensafe" in servers:
            servers.pop("tokensafe", None)
            AgentInstaller._atomic_write_json(path, data)
            return True
        return False

    @classmethod
    def _symlink_dir(cls, source_path: str, target_path: str, allow_symlink: bool = True) -> bool:
        """Creates a symlink, or a copy when symlinks are unavailable.

        Returns True only when the target is usable; callers must not report
        "installed" after a swallowed copy failure."""
        if not os.path.exists(source_path):
            return False
        parent = os.path.dirname(target_path)
        if parent:
            try:
                os.makedirs(_win_long(parent), exist_ok=True)
            except OSError:
                return False
        # Remove previous link, junction, or directory cleanly
        if _is_dir_link(target_path) or os.path.lexists(target_path):
            try:
                if _is_dir_link(target_path):
                    _remove_dir_link(target_path)
                elif os.path.isfile(target_path):
                    os.unlink(target_path)
                else:
                    shutil.rmtree(_win_long(target_path))
            except Exception:
                pass
        if allow_symlink:
            try:
                os.symlink(source_path, target_path)
                return True
            except Exception:
                pass
        try:
            shutil.copytree(
                _win_long(source_path), _win_long(target_path),
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", "*.pyc"),
            )
            return os.path.isdir(target_path)
        except Exception:
            return False

    @classmethod
    def _write_file_safely(cls, file_path: str, content: str):
        """Safely writes content creating parent directories."""
        parent = os.path.dirname(file_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(content)

    @classmethod
    def _inject_global_rule(cls, file_path: str, rule_snippet: str, tag: str = "tokensafe",
                            version: Optional[str] = None) -> Tuple[bool, str]:
        """Injects or updates a delimited rule block in a markdown instruction file.

        Returns (changed, reason). A read failure never writes: treating an
        unreadable file as empty used to replace the user's file with the block.
        Duplicate blocks collapse to one and a truncated (start-tag-only) block
        is repaired instead of being left in front of the new text."""
        parent = os.path.dirname(file_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        content = ""
        existed = os.path.exists(file_path)
        if existed:
            try:
                with open(file_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except OSError:
                return False, "unreadable"
        start_tag = f"<!-- {tag} -->"
        end_tag = f"<!-- /{tag} -->"
        wrapped = cls._wrapped_rule(rule_snippet, version or cls._rule_version())
        if wrapped in content:
            return False, "current"
        pattern = re.compile(rf"{re.escape(start_tag)}.*?{re.escape(end_tag)}", re.DOTALL)
        matches = list(pattern.finditer(content))
        if matches:
            parts, cursor = [], 0
            for idx, match in enumerate(matches):
                parts.append(content[cursor:match.start()])
                if idx == 0:
                    parts.append(wrapped)
                cursor = match.end()
            parts.append(content[cursor:])
            new_content = "".join(parts)
            new_content = re.sub(r"\n{3,}", "\n\n", new_content)
            reason = "updated"
        elif start_tag in content:
            start = content.index(start_tag)
            tail = content[start + len(start_tag):]
            boundary = None
            for heading in re.finditer(r"(?m)^#{1,3}[ \t]+\S.*$", tail):
                if not re.search(r"token\s*safe", heading.group(0), re.IGNORECASE):
                    boundary = heading.start()
                    break
            end = start + len(start_tag) + (boundary if boundary is not None else len(tail))
            new_content = content[:start] + wrapped + ("\n\n" if end < len(content) else "") + content[end:]
            new_content = re.sub(r"\n{3,}", "\n\n", new_content)
            reason = "repaired-truncated"
        else:
            legacy = cls._legacy_rule_sections(content)
            if len(legacy) > 1:
                return False, "legacy-ambiguous"
            if legacy:
                start, end = legacy[0]
                new_content = content[:start] + wrapped + ("\n\n" if end < len(content) else "") + content[end:]
                new_content = re.sub(r"\n{3,}", "\n\n", new_content)
                reason = "replaced-legacy"
            elif content.strip():
                new_content = content.rstrip() + "\n\n" + wrapped + "\n"
                reason = "appended"
            else:
                new_content = wrapped + "\n"
                reason = "created"
        if new_content == content:
            return False, "current"
        if existed and content:
            cls._backup_config(file_path)
        cls._atomic_write_text(file_path, new_content)
        return True, reason

    @classmethod
    def _remove_global_rule(cls, file_path: Optional[str], tag: str = "tokensafe") -> bool:
        """Removes a delimited rule block from a markdown instruction file.
        Returns True if a rule block was found and stripped."""
        if not file_path or not os.path.exists(file_path):
            return False
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            return False

        start_tag = f"<!-- {tag} -->"
        end_tag = f"<!-- /{tag} -->"
        pattern = re.compile(rf"[ \t]*{re.escape(start_tag)}.*?{re.escape(end_tag)}[ \t]*\n?", re.DOTALL)
        if not re.search(pattern, content) and start_tag not in content:
            return False

        new_content = pattern.sub("", content)
        if start_tag in new_content:
            new_content = re.sub(rf"[ \t]*{re.escape(start_tag)}.*", "", new_content)

        cleaned = new_content.strip()
        if not cleaned:
            try:
                os.remove(file_path)
                return True
            except Exception:
                pass

        try:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(cleaned + "\n" if cleaned else "")
            return True
        except Exception:
            return False

    @staticmethod
    def _bundled_skill_links(skills_path: str) -> List[Tuple[str, str]]:
        """(skill name, link path) for every bundled skill. The first skill is
        linked at skills_path itself, the others beside it."""
        parent = os.path.dirname(skills_path)
        return [
            (name, skills_path if i == 0 else os.path.join(parent, name))
            for i, name in enumerate(BUNDLED_SKILLS)
        ]

    @staticmethod
    def _skill_owned_by_tokensafe(link_path: str, name: str) -> bool:
        """True when link_path is a skill this installer put there: a symlink to
        <some tokensafe package>/skills/<name> (this one or an older install,
        e.g. under another Node version), a dangling symlink, or a marked copy.
        A user's own directory or a link to another checkout is not ours."""
        if os.path.islink(link_path):
            resolved = os.path.realpath(link_path)
            if not os.path.exists(resolved):
                return True
            if os.path.basename(resolved) != name:
                return False
            package_root = os.path.dirname(os.path.dirname(resolved))
            return os.path.isfile(os.path.join(package_root, "tokensafe", "installer.py"))
        return os.path.isfile(os.path.join(link_path, SKILL_COPY_MARKER))

    @classmethod
    def _symlink_skill(cls, target_path: str):
        """Links every bundled skill into the target agent's skills directory.

        The first bundled skill is (re)linked at target_path unconditionally, as
        before. A sibling skill only replaces a missing entry or one this
        installer owns, so a user's own directory of the same name is left
        alone. Directories left by a previous skill name are swept when they
        are ours (a link into a tokensafe package, a dangling link, a marked
        copy) and kept when the user installed that skill from elsewhere."""
        for i, (name, link_path) in enumerate(cls._bundled_skill_links(target_path)):
            skill_src = os.path.join(_asset_root(), "skills", name)
            if not os.path.isdir(skill_src):
                continue
            if i > 0 and os.path.lexists(link_path) and not cls._skill_owned_by_tokensafe(link_path, name):
                continue
            cls._symlink_dir(skill_src, link_path)
            if os.path.isdir(link_path) and not os.path.islink(link_path):
                try:
                    with open(os.path.join(link_path, SKILL_COPY_MARKER), "w", encoding="utf-8") as f:
                        f.write("Copied by the TokenSafe installer; removed by `tokensafe uninstall`.\n")
                except OSError:
                    pass
        parent = os.path.dirname(target_path)
        for legacy in LEGACY_SKILL_NAMES:
            old = os.path.join(parent, legacy)
            if os.path.lexists(old) and cls._skill_owned_by_tokensafe(old, legacy):
                cls._remove_path_safely(old)

    @classmethod
    def _remove_skills(cls, skills_path: Optional[str]) -> None:
        """Removes the bundled skills installed by _symlink_skill(skills_path)."""
        if not skills_path:
            return
        for i, (name, link_path) in enumerate(cls._bundled_skill_links(skills_path)):
            if i == 0 or cls._skill_owned_by_tokensafe(link_path, name):
                cls._remove_path_safely(link_path)
        parent = os.path.dirname(skills_path)
        for legacy in LEGACY_SKILL_NAMES:
            old = os.path.join(parent, legacy)
            if os.path.lexists(old) and cls._skill_owned_by_tokensafe(old, legacy):
                cls._remove_path_safely(old)

    @classmethod
    def _global_rule_installed(cls) -> bool:
        """True if any agent-global rules file already carries the tokensafe block,
        meaning project-level files can reference it instead of duplicating it."""
        candidates = [
            info.get(key)
            for info in AGENTS_REGISTRY.values()
            for key in ("agents_md_path", "rules_path")
        ]
        candidates.append(os.path.join(HOME, ".gemini", "GEMINI.md"))
        for path in candidates:
            if not path or not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    if "<!-- tokensafe -->" in f.read():
                        return True
            except Exception:
                continue
        return False

    _LEGACY_RULE_PATHS = (
        ".gemini/GEMINI.md",
        ".gemini/config/GEMINI.md",
        ".gemini/antigravity/GEMINI.md",
        ".cursorrules",
        ".cursor/rules/tokensafe.mdc",
        ".codeium/windsurf/memories/global_rules.md",
        ".claude/CLAUDE.md",
        ".codex/AGENTS.md",
        ".zcode/AGENTS.md",
        ".kimi-code/AGENTS.md",
    )

    @classmethod
    def _rule_version(cls) -> str:
        return _engine_version() or "0"

    @staticmethod
    def _wrapped_rule(rule_snippet: str, version: str) -> str:
        return (
            "<!-- tokensafe -->\n"
            f"<!-- tokensafe:rules v{version} -->\n"
            f"{rule_snippet.strip()}\n"
            "<!-- /tokensafe -->"
        )

    @staticmethod
    def _legacy_rule_sections(content: str) -> List[Tuple[int, int]]:
        """Unmarked TokenSafe rule sections, heading to next same/higher heading."""
        headings = list(re.finditer(r"(?m)^(#{1,3})[ \t]*(.+)$", content))
        sections: List[Tuple[int, int]] = []
        for i, heading in enumerate(headings):
            if not re.search(r"token\s*safe|proof-of-savings", heading.group(2), re.IGNORECASE):
                continue
            level = len(heading.group(1))
            end = len(content)
            for nxt in headings[i + 1:]:
                if len(nxt.group(1)) <= level:
                    end = nxt.start()
                    break
            lowered = content[heading.start():end].lower()
            if "tokensafe" not in lowered:
                continue
            if not any(marker in lowered for marker in (
                "turn savings", "proof-of-savings", "cumulative total", "graph-first",
            )):
                continue
            sections.append((heading.start(), end))
        return sections

    @classmethod
    def _rule_targets(cls) -> List[str]:
        """Every existing global instruction file that can carry our block."""
        candidates = [
            info.get(key)
            for info in AGENTS_REGISTRY.values()
            for key in ("agents_md_path", "rules_path")
        ]
        candidates.extend(os.path.join(HOME, rel) for rel in cls._LEGACY_RULE_PATHS)
        seen, targets = set(), []
        for path in candidates:
            if not path:
                continue
            key = os.path.normcase(os.path.abspath(path))
            if key in seen:
                continue
            seen.add(key)
            targets.append(path)
        return targets

    @classmethod
    def _global_rule_current(cls, version: Optional[str] = None) -> bool:
        """True when a global rule file already carries THIS engine's rule block."""
        needle = f"<!-- tokensafe:rules v{version or cls._rule_version()} -->"
        for path in cls._rule_targets():
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    if needle in f.read():
                        return True
            except OSError:
                continue
        return False

    @classmethod
    def _write_cursor_rule(cls, path: str, rule_snippet: str) -> bool:
        text = CURSOR_MDC_HEADER + cls._wrapped_rule(rule_snippet, cls._rule_version()) + "\n"
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                if f.read() == text:
                    return False
        except OSError:
            pass
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(path):
            cls._backup_config(path)
        cls._atomic_write_text(path, text)
        return True

    @classmethod
    def _refresh_global_rules(cls) -> Dict[str, Any]:
        """Rewrites every existing global rules file that carries a TokenSafe block.

        An upgrade never creates rule files for hosts the user never configured;
        it only repairs files that already carry our marker or an unmistakable
        legacy section."""
        changed: List[str] = []
        current: List[str] = []
        errors: Dict[str, str] = {}
        version = cls._rule_version()
        for path in cls._rule_targets():
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except OSError as exc:
                errors[path] = str(exc)
                continue
            is_mdc = path.lower().endswith(".mdc")
            has_marker = "<!-- tokensafe -->" in content or "<!-- tokensafe:rules" in content
            if is_mdc:
                if not has_marker and "TOKENSAFE GRAPH-FIRST" not in content:
                    continue
                try:
                    did = cls._write_cursor_rule(path, UNIFIED_TOKENSAFE_RULE)
                except OSError as exc:
                    errors[path] = str(exc)
                    continue
            else:
                if not has_marker and not cls._legacy_rule_sections(content):
                    continue
                try:
                    did, reason = cls._inject_global_rule(path, UNIFIED_TOKENSAFE_RULE, version=version)
                except OSError as exc:
                    errors[path] = str(exc)
                    continue
                if reason == "legacy-ambiguous":
                    errors[path] = "multiple unmarked TokenSafe rule sections; run `tokensafe doctor` and fix manually"
                    continue
            (changed if did else current).append(path)
        return {"changed": changed, "current": current, "errors": errors, "version": version}

    @classmethod
    def install_project(
        cls,
        project_dir: Optional[str] = None,
        agents_plugin_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Injects TokenSafe rules and MCP configs directly into a target project workspace.

        agents_plugin_path (opt-in): declares the tokensafe plugin directory in
        the project's .agents/plugins.json (json_configs.md) so teammates on
        Antigravity load the plugin from the shared repo without running the
        installer themselves."""
        if not project_dir:
            project_dir = os.getcwd()
        project_dir = os.path.abspath(project_dir)

        rule_files = [
            os.path.join(project_dir, "AGENTS.md"),
            os.path.join(project_dir, "CLAUDE.md"),
            os.path.join(project_dir, ".cursorrules"),
            os.path.join(project_dir, ".windsurfrules"),
            os.path.join(project_dir, ".clinerules"),
            os.path.join(project_dir, ".github", "copilot-instructions.md"),
            os.path.join(project_dir, ".cursor", "rules", "tokensafe.mdc"),
        ]

        # Rules dedup: only a CURRENT global block lets project files shrink to
        # the pointer. A stale global block must never displace the full rule.
        project_rule = POINTER_RULE if cls._global_rule_current() else UNIFIED_TOKENSAFE_RULE

        created = []
        for rf in rule_files:
            try:
                if rf.endswith(".mdc"):
                    cls._write_cursor_rule(rf, project_rule)
                else:
                    cls._inject_global_rule(rf, project_rule)
                created.append(os.path.relpath(rf, project_dir))
            except Exception:
                pass

        # Also inject project-local .cursor/mcp.json
        cursor_mcp = os.path.join(project_dir, ".cursor", "mcp.json")
        try:
            os.makedirs(os.path.dirname(cursor_mcp), exist_ok=True)
            # Idempotency exception: when the project ALREADY carries a
            # tokensafe entry (committed by the repo authors or injected
            # earlier), leave it verbatim — rewriting the machine-specific
            # PYTHON_BIN command churns tracked project files on every
            # `install --all` run (the tokensafe repo itself shipped exactly
            # this dirt: a .cursor/mcp.json diff + .backup after each run).
            already_present = False
            try:
                with open(cursor_mcp, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing = (loaded.get("mcpServers") or {}).get("tokensafe")
                    already_present = isinstance(existing, dict) and bool(existing.get("command"))
            except Exception:
                already_present = False
            if not already_present:
                data, err = cls._load_json_with_backup(cursor_mcp)
                if not err and data is not None:
                    if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                        data["mcpServers"] = {}
                    data["mcpServers"]["tokensafe"] = {
                        "command": PYTHON_BIN,
                        "args": [cls._mcp_server_path()]
                    }
                    data["mcpServers"].pop("tokensafe-mcp", None)
                    cls._atomic_write_json(cursor_mcp, data)
                    created.append(".cursor/mcp.json")
        except Exception:
            pass

        if agents_plugin_path:
            cls._write_agents_plugins_config(project_dir, agents_plugin_path)
            created.append(".agents/plugins.json")

        try:
            from tokensafe.paths import ensure_tokensafe_gitignore
            if ensure_tokensafe_gitignore(project_dir):
                created.append(".gitignore (.tokensafe/ registered)")
        except Exception:
            pass

        return {
            "success": True,
            "project_dir": project_dir,
            "created_rules": created
        }

    @classmethod
    def _write_agents_plugins_config(cls, project_dir: str, plugin_path: str) -> None:
        """Writes/merges .agents/plugins.json declaring the tokensafe plugin
        directory. Stored relative to the project root when the plugin lives
        inside it (team-shareable), otherwise as an absolute path."""
        config_path = os.path.join(project_dir, ".agents", "plugins.json")
        config, err = cls._load_json_with_backup(config_path)
        if err or config is None:
            return

        abs_path = os.path.abspath(plugin_path if os.path.isabs(plugin_path) else os.path.join(os.getcwd(), plugin_path))
        if abs_path == project_dir or abs_path.startswith(project_dir + os.sep):
            stored = os.path.relpath(abs_path, project_dir).replace(os.sep, "/")
        else:
            stored = abs_path

        entries = config.get("entries")
        if not isinstance(entries, list):
            entries = []
        if not any(isinstance(e, dict) and e.get("path") == stored for e in entries):
            entries.append({"path": stored})
        config["entries"] = entries
        cls._write_file_safely(config_path, json.dumps(config, indent=2))

    _PROJECT_MARKERS = (".git", "package.json", "pyproject.toml", "Cargo.toml", "go.mod", "AGENTS.md", "CLAUDE.md")

    @classmethod
    def _looks_like_project(cls, path: str) -> bool:
        """True only for a directory that is plausibly a user's project.

        Inno runs `setup --all` with System32 as the working directory; without
        this guard install_project tried (and silently failed) to write rule
        files there, and never touched the user's repositories."""
        if not path or not os.path.isdir(path):
            return False
        return any(os.path.exists(os.path.join(path, marker)) for marker in cls._PROJECT_MARKERS)

    @staticmethod
    def _host_wiring_outcome(exc: Exception) -> Tuple[bool, str]:
        """Classifies a host-wiring exception.

        WinError 448 (ERROR_UNTRUSTED_MOUNT_POINT) is structural: a junction
        such as ~/.zcode -> D:\\... is usable by the host but not traversable
        by Python. Repair reports a skip, not a failure the client is told to
        fix (the only "fix" would be deleting their junction)."""
        if getattr(exc, "winerror", None) == 448 or "untrusted mount point" in str(exc):
            return True, (
                "skipped: Windows refuses to traverse this path (untrusted mount point); "
                "the host's own config is untouched"
            )
        return False, f"{type(exc).__name__}: {exc}"

    @classmethod
    def install_all(cls, force: bool = False) -> Dict[str, Any]:
        """Automatically installs TokenSafe to all detected (or all registered) AI agents."""
        # Repoint ~/.tokensafe/current even when no agent is detected: install
        # from a new npm prefix must not leave the host on the previous tree.
        cls._install_root()
        agents = cls.detect_available_agents()
        results = {}
        failures: Dict[str, str] = {}
        for key, info in agents.items():
            if not (info["installed"] or force):
                continue
            try:
                ok, msg = cls.install_mcp_config(key)
                if ok:
                    h_ok, h_msg = cls.install_hooks_config(key)
                    msg = f"{msg}; {h_msg}"
                else:
                    failures[key] = msg
            except Exception as exc:
                ok, msg = cls._host_wiring_outcome(exc)
                if not ok:
                    failures[key] = msg
            results[key] = {"name": info["name"], "success": ok, "message": msg}
        rules = cls._refresh_global_rules()
        for path, err in (rules.get("errors") or {}).items():
            failures[f"rules:{path}"] = err
        cls._write_wiring_state(details=results, rules=rules, failures=failures,
                                clear_notice=True)
        # Also configure project rules and ensure zero-footprint tokensafe-ui companion CLI
        cls._ensure_tokensafe_ui_global(install_if_missing=True)
        cwd = os.getcwd()
        engine_root = os.path.normcase(os.path.abspath(PROJECT_ROOT))
        if os.path.normcase(os.path.abspath(cwd)) == engine_root:
            # The installer runs `install --all` from {app}; never write project
            # rule files into the installed engine tree.
            proj_res = {"created_rules": []}
        else:
            proj_res = cls.install_project(cwd) if cls._looks_like_project(cwd) else {"created_rules": []}
        # The proxy is the default route for every wire-able agent. Every install
        # entry point funnels through here — `install --all`, `--all-detected`,
        # a non-TTY install, and the .exe bootstrapper's silent Provision — so the
        # daemon, the provider clones and the model routes for custom providers
        # are re-claimed wherever an install happens, not only in the wizard.
        cls._ensure_proxy_default("install")
        return {
            "agents": results,
            "project_rules": proj_res.get("created_rules", []),
            "rules": rules,
            "failures": failures,
        }

    @classmethod
    def repair_all(
        cls,
        restart_mcp: bool = False,
        restart_all_mcp: bool = False,
        include_project: bool = False,
        project_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Forced reconcile used by `tokensafe repair` and `doctor --fix`.

        Unlike self-heal this is not gated on the version marker: it rewrites
        every wired host, every existing global rule block (including legacy
        unmarked ones) and the stable root, then reports per-host failures."""
        cls._install_root()
        agents = cls.detect_available_agents()
        results: Dict[str, Any] = {}
        failures: Dict[str, str] = {}
        for key, info in agents.items():
            if not (info.get("installed") or cls._is_agent_configured(key, info)):
                continue
            try:
                ok, msg = cls.install_mcp_config(key)
                if ok:
                    h_ok, h_msg = cls.install_hooks_config(key)
                    msg = f"{msg}; {h_msg}"
                else:
                    failures[key] = msg
            except Exception as exc:
                ok, msg = cls._host_wiring_outcome(exc)
                if not ok:
                    failures[key] = msg
            results[key] = {"name": info["name"], "success": ok, "message": msg}
        rules = cls._refresh_global_rules()
        for path, err in (rules.get("errors") or {}).items():
            failures[f"rules:{path}"] = err
        project_rules: List[str] = []
        if include_project:
            target = project_dir or os.getcwd()
            if cls._looks_like_project(target):
                project_rules = cls.install_project(target).get("created_rules", [])
        notice = None
        if not failures:
            version = _engine_version() or ""
            notice = (
                f"TokenSafe {version} repaired rules and wiring; "
                "restart your agent host to load them."
            )
        cls._write_wiring_state(details=results, rules=rules, failures=failures, notice=notice)
        if not failures:
            cls.record_agents_synced()
        # --restart-mcp is explicit: stop stale TokenSafe MCP servers by
        # version/package_root so concurrent current sessions keep running.
        # --restart-all-mcp is the uninstall-grade full stop.
        restarted = (
            cls.restart_mcp_daemons(kill_running=True, stale_only=not restart_all_mcp)
            if restart_mcp else 0
        )
        return {
            "agents": results,
            "rules": rules,
            "failures": failures,
            "project_rules": project_rules,
            "restarted_mcp": restarted,
        }

    @classmethod
    def run_interactive(cls):
        """Interactive terminal UI asking developer which agents to connect."""
        agents = cls.detect_available_agents()

        print("\n\033[1m\033[36m╔════════════════════════════════════════════════════════════════════╗\033[0m")
        print("\033[1m\033[36m║         ⚡ TOKENSAFE UNIVERSAL MCP & AGENT INSTALLER ⚡          ║\033[0m")
        print("\033[1m\033[36m╚════════════════════════════════════════════════════════════════════╝\033[0m\n")
        print("Detected AI developer environments on your machine:\n")

        keys = list(agents.keys())
        selected = {}

        for idx, key in enumerate(keys, 1):
            info = agents[key]
            tag = "\033[32m[Detected]\033[0m" if info["installed"] else "\033[2m[Not Found]\033[0m"
            # Auto-select detected platforms
            selected[key] = info["installed"]
            mark = "[\033[32m✓\033[0m]" if selected[key] else "[ ]"
            print(f"  {idx}. {mark} {info['name']:<28} {tag}")

        print("\n\033[2mEnter numbers to toggle (e.g., 2,3), 'A' for all, or press Enter to install:\033[0m")
        choice = input("> ").strip().lower()

        if choice == "a":
            for k in selected:
                selected[k] = True
        elif choice:
            for num in choice.replace(",", " ").split():
                if num.isdigit() and 1 <= int(num) <= len(keys):
                    k = keys[int(num) - 1]
                    selected[k] = not selected[k]

        print("\nInstalling TokenSafe configurations...\n")
        installed_count = 0
        for key, is_sel in selected.items():
            if is_sel:
                name = agents[key]["name"]
                ok, msg = cls.install_mcp_config(key)
                if ok:
                    h_ok, h_msg = cls.install_hooks_config(key)
                    if h_ok:
                        msg = f"{msg}; {h_msg}"
                if ok:
                    print(f"  \033[32m✔\033[0m \033[1m{name}\033[0m: {msg}")
                    installed_count += 1
                else:
                    print(f"  \033[31m✖\033[0m \033[1m{name}\033[0m: {msg}")

        print(f"\n\033[32m\033[1m✅ TokenSafe successfully connected to {installed_count} agent(s)!\033[0m")
        ui_sync = cls._ensure_tokensafe_ui_global(install_if_missing=True)
        if ui_sync.get("ok"):
            print(f"   \033[32m✔\033[0m Zero-footprint Vite+React companion tokensafe-ui {ui_sync['action']} globally.")
        print("   Restart your IDE / Agent to start saving tokens automatically.\n")
        cls.maybe_prompt_account_login(context="install")
        cls._ensure_proxy_default("install")

    @classmethod
    def uninstall_project(cls, project_dir: Optional[str] = None) -> Dict[str, Any]:
        """Removes TokenSafe rules, project MCP configs, and .gitignore references from a project workspace."""
        if not project_dir:
            project_dir = os.getcwd()
        project_dir = os.path.abspath(project_dir)

        rule_files = [
            os.path.join(project_dir, "AGENTS.md"),
            os.path.join(project_dir, "CLAUDE.md"),
            os.path.join(project_dir, ".cursorrules"),
            os.path.join(project_dir, ".windsurfrules"),
            os.path.join(project_dir, ".clinerules"),
            os.path.join(project_dir, ".github", "copilot-instructions.md"),
        ]
        cleaned = []
        for rf in rule_files:
            try:
                if cls._remove_global_rule(rf):
                    cleaned.append(os.path.relpath(rf, project_dir))
            except Exception:
                pass

        # Remove .cursor/rules/tokensafe.mdc if present
        cursor_mdc = os.path.join(project_dir, ".cursor", "rules", "tokensafe.mdc")
        if cls._remove_path_safely(cursor_mdc):
            cleaned.append(".cursor/rules/tokensafe.mdc")

        # Clean project-local .cursor/mcp.json
        cursor_mcp = os.path.join(project_dir, ".cursor", "mcp.json")
        if os.path.exists(cursor_mcp):
            try:
                data, err = cls._load_json_with_backup(cursor_mcp)
                if not err and data and isinstance(data.get("mcpServers"), dict):
                    mutated = False
                    if "tokensafe" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe")
                        mutated = True
                    if "tokensafe-mcp" in data["mcpServers"]:
                        data["mcpServers"].pop("tokensafe-mcp")
                        mutated = True
                    if mutated:
                        if not data["mcpServers"] and list(data.keys()) == ["mcpServers"]:
                            os.remove(cursor_mcp)
                        else:
                            cls._atomic_write_json(cursor_mcp, data)
                        cleaned.append(".cursor/mcp.json")
            except Exception:
                pass

        # Clean .agents/plugins.json
        agents_plugins = os.path.join(project_dir, ".agents", "plugins.json")
        if os.path.exists(agents_plugins):
            try:
                data, err = cls._load_json_with_backup(agents_plugins)
                if not err and data and isinstance(data.get("entries"), list):
                    original_len = len(data["entries"])
                    data["entries"] = [
                        e for e in data["entries"]
                        if not (isinstance(e, dict) and "tokensafe" in str(e.get("path", "")))
                    ]
                    if len(data["entries"]) != original_len:
                        if not data["entries"] and list(data.keys()) == ["entries"]:
                            os.remove(agents_plugins)
                        else:
                            cls._write_file_safely(agents_plugins, json.dumps(data, indent=2))
                        cleaned.append(".agents/plugins.json")
            except Exception:
                pass

        # Clean .gitignore
        root_gitignore = os.path.join(project_dir, ".gitignore")
        if os.path.isfile(root_gitignore):
            try:
                with open(root_gitignore, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                new_lines = [
                    line for line in lines
                    if not line.strip().startswith(".tokensafe")
                    and not ("TokenSafe" in line and ("runtime" in line or "metric" in line or "cache" in line))
                ]
                if len(new_lines) != len(lines):
                    with open(root_gitignore, "w", encoding="utf-8") as f:
                        f.writelines(new_lines)
                    cleaned.append(".gitignore")
            except Exception:
                pass

        return {
            "success": True,
            "project_dir": project_dir,
            "cleaned_rules": cleaned
        }

    @classmethod
    def uninstall_all(cls, force: bool = False, purge: bool = False) -> Dict[str, Any]:
        """Uninstalls TokenSafe from all detected AI agents, unwires proxy, and optionally purges data."""
        proxy_report = cls.proxy_off()

        agents = cls.detect_available_agents()
        results = {}
        for key, info in agents.items():
            if info["installed"] or force:
                m_ok, m_msg = cls.uninstall_mcp_config(key)
                h_ok, h_msg = cls.uninstall_hooks_config(key)
                status_ok = m_ok or h_ok
                msgs = [m for m in (m_msg, h_msg) if m]
                results[key] = {
                    "name": info["name"],
                    "success": status_ok,
                    "message": "; ".join(msgs) if msgs else "Cleaned"
                }

        cls.restart_mcp_daemons(kill_running=True)
        proj_report = cls.uninstall_project(os.getcwd())

        purged = False
        if purge:
            try:
                from tokensafe.paths import resolve_data_dir
                d_dir = resolve_data_dir()
                if os.path.isdir(d_dir):
                    shutil.rmtree(d_dir, ignore_errors=True)
                ts_home = os.path.join(HOME, ".tokensafe")
                if os.path.isdir(ts_home):
                    shutil.rmtree(ts_home, ignore_errors=True)
                purged = True
            except Exception:
                pass

        return {
            "agents": results,
            "project_rules": proj_report.get("cleaned_rules", []),
            "proxy": proxy_report,
            "purged": purged
        }

    @classmethod
    def run_interactive_uninstall(cls):
        """Interactive terminal UI asking developer which agents to disconnect and unwire."""
        agents = cls.detect_available_agents()

        print("\n\033[1m\033[36m╔════════════════════════════════════════════════════════════════════╗\033[0m")
        print("\033[1m\033[36m║        ⚡ TOKENSAFE UNIVERSAL MCP & AGENT UNINSTALLER ⚡         ║\033[0m")
        print("\033[1m\033[36m╚════════════════════════════════════════════════════════════════════╝\033[0m\n")
        print("Detected AI developer environments on your machine:\n")

        keys = list(agents.keys())
        selected = {}

        for idx, key in enumerate(keys, 1):
            info = agents[key]
            tag = "\033[32m[Detected]\033[0m" if info["installed"] else "\033[2m[Not Found]\033[0m"
            selected[key] = info["installed"]
            mark = "[\033[32m✓\033[0m]" if selected[key] else "[ ]"
            print(f"  {idx}. {mark} {info['name']:<28} {tag}")

        print("\n\033[2mEnter numbers to toggle (e.g., 2,3), 'A' for all, or press Enter to uninstall selected:\033[0m")
        try:
            choice = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            return

        if choice == "a":
            for k in selected:
                selected[k] = True
        elif choice:
            for num in choice.replace(",", " ").split():
                if num.isdigit() and 1 <= int(num) <= len(keys):
                    k = keys[int(num) - 1]
                    selected[k] = not selected[k]

        try:
            purge_ans = input("\nAlso purge local metrics database and cache (~/.tokensafe)? [y/N]: ").strip().lower()
            purge = purge_ans in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            purge = False

        print("\nUninstalling TokenSafe configurations...\n")
        p_rep = cls.proxy_off()
        if p_rep.get("unwired", {}).get("ok"):
            print(f"  \033[32m✔\033[0m Proxy daemon & wiring unwound")

        uninstalled_count = 0
        for key, is_sel in selected.items():
            if is_sel:
                name = agents[key]["name"]
                m_ok, m_msg = cls.uninstall_mcp_config(key)
                h_ok, h_msg = cls.uninstall_hooks_config(key)
                if m_ok or h_ok:
                    msg = f"{m_msg}; {h_msg}" if (m_msg and h_msg) else (m_msg or h_msg)
                    print(f"  \033[32m✔\033[0m \033[1m{name}\033[0m: {msg}")
                    uninstalled_count += 1
                else:
                    print(f"  \033[33m–\033[0m \033[1m{name}\033[0m: Nothing to remove")

        cls.restart_mcp_daemons(kill_running=True)
        proj_rep = cls.uninstall_project(os.getcwd())
        if proj_rep.get("cleaned_rules"):
            print(f"\n\033[32m✔ Cleaned project rules from: {', '.join(proj_rep['cleaned_rules'])}\033[0m")

        if purge:
            try:
                from tokensafe.paths import resolve_data_dir
                d_dir = resolve_data_dir()
                if os.path.isdir(d_dir):
                    shutil.rmtree(d_dir, ignore_errors=True)
                ts_home = os.path.join(HOME, ".tokensafe")
                if os.path.isdir(ts_home):
                    shutil.rmtree(ts_home, ignore_errors=True)
                print("  \033[32m✔\033[0m Local data directory purged (~/.tokensafe)")
            except Exception:
                pass

        print(f"\n\033[32m\033[1m✅ TokenSafe uninstalled from {uninstalled_count} agent(s)!\033[0m")
        print("   To completely remove the CLI, run:\n     npm uninstall -g @tokensafe/cli   (or pip uninstall tokensafe)\n")

    @staticmethod
    def _is_tokensafe_mcp_command(cmd: str) -> bool:
        """Returns True if a process command line represents a running TokenSafe MCP server daemon."""
        if not cmd or not cmd.strip():
            return False
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        if not tokens:
            return False

        # Ignore shell wrappers or inline python -c inspection commands
        exe_base = os.path.basename(tokens[0]).lower()
        if exe_base in ("sh", "bash", "zsh", "fish", "dash") and "-c" in tokens:
            return False
        if exe_base.startswith("python") and "-c" in tokens:
            return False

        for idx, tok in enumerate(tokens):
            base = os.path.basename(tok).lower()
            # `src/mcp_server.py` is the location before the package rename;
            # configs written by older installs still launch it.
            norm = tok.replace("\\", "/")
            if base == "mcp_server.py" and ("tokensafe" in tok.lower() or "agy-token-optimizer" in tok.lower()
                                            or "src/mcp_server.py" in norm or "tokensafe/mcp_server.py" in norm):
                return True
            if base in ("tokensafe", "tokensafe.js", "agy-tokens"):
                rest = tokens[idx + 1:]
                if rest and rest[0] == "mcp":
                    subcmd = rest[1] if len(rest) > 1 else "serve"
                    if subcmd not in ("disable", "off", "rm", "enable", "on", "add", "list", "ls", "status"):
                        return True
        return False

    @classmethod
    def restart_mcp_daemons(cls, kill_running: bool = False, stale_only: bool = False) -> int:
        """Touches the MCP reload marker and (opt-in) stops TokenSafe MCP servers.

        stale_only=True is used by `tokensafe repair --restart-mcp`: only
        servers whose recorded engine version/package path differs from the
        installed one are stopped, so concurrent current sessions keep
        running. kill_running without stale_only (uninstall) stops every
        TokenSafe MCP process, including servers started before the version
        records existed."""
        try:
            from tokensafe.paths import resolve_data_dir
            data_dir = resolve_data_dir()
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, ".mcp_reload"), "w", encoding="utf-8") as f:
                f.write(str(time.time()))
        except Exception:
            pass

        if not kill_running:
            return 0
        if stale_only:
            try:
                from tokensafe import mcp_status
                from tokensafe.version_checker import CURRENT_VERSION
                stopped = 0
                for record in mcp_status.stale_servers(CURRENT_VERSION, PROJECT_ROOT, include_unregistered=False):
                    pid = int(record.get("pid") or 0)
                    if pid in (os.getpid(), os.getppid()):
                        continue
                    if mcp_status.terminate(pid):
                        stopped += 1
                return stopped
            except Exception:
                return 0
        # Full stop (uninstall): version records first, then the historical
        # command-line scan for servers started before records existed.
        restarted = 0
        try:
            from tokensafe import mcp_status
            if os.name == "nt":
                return mcp_status.stop_all()
            for record in mcp_status.list_servers():
                pid = int(record.get("pid") or 0)
                if pid in (os.getpid(), os.getppid()):
                    continue
                if mcp_status.terminate(pid):
                    restarted += 1
        except Exception:
            pass
        try:
            res = subprocess.run(
                ["ps", "-ax", "-o", "pid=,command="],
                capture_output=True,
                text=True,
                timeout=3,
            )
            target_pids: List[int] = []
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.strip().split(None, 1)
                    if len(parts) < 2:
                        continue
                    try:
                        pid = int(parts[0])
                    except ValueError:
                        continue
                    if pid in (os.getpid(), os.getppid()) or pid <= 1:
                        continue
                    if cls._is_tokensafe_mcp_command(parts[1]):
                        target_pids.append(pid)
        except Exception:
            return restarted
        for pid in target_pids:
            try:
                os.kill(pid, signal.SIGTERM)
                restarted += 1
            except (ProcessLookupError, PermissionError, OSError):
                continue
        if restarted:
            time.sleep(0.2)
        return restarted

    @classmethod
    def _ensure_tokensafe_ui_global(
        cls,
        npm_bins: Optional[List[str]] = None,
        install_if_missing: bool = True,
    ) -> Dict[str, Any]:
        """Installs or upgrades global `tokensafe-ui` for zero-footprint Vite+React `tokensafe dev`."""
        candidates = npm_bins or ([cls._find_npm()] if cls._find_npm() else [])
        for npm_bin in candidates:
            if not npm_bin:
                continue
            npm_env = cls._npm_subprocess_env(npm_bin)
            try:
                res = subprocess.run(
                    [npm_bin, "list", "-g", "--depth=0", "tokensafe-ui"],
                    env=npm_env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                already_installed = "tokensafe-ui@" in (res.stdout or "")
                if not already_installed and not install_if_missing:
                    continue
                up_res = subprocess.run(
                    [npm_bin, "install", "-g", "tokensafe-ui@latest"],
                    env=npm_env,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if up_res.returncode == 0:
                    return {
                        "ok": True,
                        "action": "upgraded" if already_installed else "installed",
                        "npm": npm_bin,
                    }
            except Exception:
                continue
        return {"ok": False, "action": "skipped"}

    @staticmethod
    def _semver_dir_key(name: str) -> Tuple[int, ...]:
        """Parses a version directory name like 'v24.14.0' into a numeric sort key."""
        parts = re.findall(r"\d+", name or "")
        return tuple(int(p) for p in parts[:4]) if parts else (0,)

    @staticmethod
    def _npm_subprocess_env(npm_bin: str) -> Dict[str, str]:
        """Builds an env where `#!/usr/bin/env node` resolves the sibling node binary.

        Under `do shell script` + login shell, nvm's bin dir is missing from PATH
        or shadowed by `/usr/local/bin`. Running `<nvm>/bin/npm` without its own
        bin directory first on PATH causes `env node` to execute `/usr/local/bin/node`,
        making npm look at `/usr/local/lib` instead of the nvm prefix.
        """
        env = os.environ.copy()
        bin_dir = os.path.dirname(os.path.abspath(npm_bin))
        if bin_dir:
            current_path = env.get("PATH", "")
            path_parts = [p for p in current_path.split(os.pathsep) if p]
            if not path_parts or os.path.normpath(path_parts[0]) != os.path.normpath(bin_dir):
                env["PATH"] = f"{bin_dir}{os.pathsep}{current_path}" if current_path else bin_dir
        return env

    @staticmethod
    def _find_npm_candidates(home: Optional[str] = None) -> List[str]:
        """Discovers all executable npm binaries across PATH, project prefix, nvm, fnm, volta, and system dirs."""
        base = home or HOME
        raw_candidates: List[str] = []

        # 1. If running out of an npm node_modules install, include its own bin/npm first.
        if os.path.basename(os.path.dirname(PROJECT_ROOT)) == "node_modules":
            nm_parent = os.path.dirname(os.path.dirname(PROJECT_ROOT))
            if os.path.basename(nm_parent) == "lib":
                prefix = os.path.dirname(nm_parent)
                raw_candidates.append(os.path.join(prefix, "bin", "npm"))
            else:
                raw_candidates.append(os.path.join(nm_parent, "npm.cmd"))
                raw_candidates.append(os.path.join(nm_parent, "bin", "npm"))

        # 2. PATH-resolved npm (note: on macOS login shells this may be /usr/local/bin/npm
        # shadowing nvm, so we must NOT stop after checking only this one).
        for exe in ("npm", "npm.cmd"):
            found = shutil.which(exe)
            if found:
                raw_candidates.append(found)

        # 3. nvm Node installations (newest semver first).
        nvm_dir = os.path.join(base, ".nvm", "versions", "node")
        try:
            if os.path.isdir(nvm_dir):
                for version_dir in sorted(
                    os.listdir(nvm_dir),
                    key=AgentInstaller._semver_dir_key,
                    reverse=True,
                ):
                    raw_candidates.append(os.path.join(nvm_dir, version_dir, "bin", "npm"))
        except OSError:
            pass

        # 4. Other popular Node version managers + system/Homebrew locations.
        raw_candidates.append(os.path.join(base, ".volta", "bin", "npm"))
        raw_candidates.append(os.path.join(base, ".nodenv", "shims", "npm"))
        raw_candidates.append(os.path.join(base, ".fnm", "aliases", "default", "bin", "npm"))
        fnm_versions = os.path.join(base, ".local", "share", "fnm", "node-versions")
        try:
            if os.path.isdir(fnm_versions):
                for version_dir in sorted(
                    os.listdir(fnm_versions),
                    key=AgentInstaller._semver_dir_key,
                    reverse=True,
                ):
                    raw_candidates.append(os.path.join(fnm_versions, version_dir, "installation", "bin", "npm"))
        except OSError:
            pass

        raw_candidates += [
            "/opt/homebrew/bin/npm",
            "/usr/local/bin/npm",
            "/usr/bin/npm",
        ]

        seen = set()
        unique: List[str] = []
        for cand in raw_candidates:
            if not cand:
                continue
            norm = os.path.normpath(os.path.abspath(cand))
            if norm in seen:
                continue
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                seen.add(norm)
                unique.append(cand)
        return unique

    @staticmethod
    def _find_npm(home: Optional[str] = None) -> Optional[str]:
        """Locates an npm executable even in a clean non-interactive environment.

        The updater dialog runs via `do shell script` + login shell, where .zshrc
        (and therefore nvm) is never sourced; PATH-only discovery made the npm
        channel silently skip updates. Falls back to well-known locations."""
        candidates = AgentInstaller._find_npm_candidates(home=home)
        return candidates[0] if candidates else None

    @classmethod
    def _reclaim_after_exe_update(cls, restart_mcp: bool = True) -> List[str]:
        """Re-claims the proxy with the freshly installed engine after a silent Setup.

        The Inno installer replaces the tree and provisions the Python runtime,
        but its postinstall console is `skipifsilent`: an unattended update runs
        no agent wiring at all. `repair` covers MCP/hooks/rules, and `proxy on`
        covers the rest — daemon on the new code, provider clones and the model
        routes for custom providers. Without it an .exe update leaves the old
        daemon serving and custom providers unrouted.
        """
        from tokensafe import install_hygiene

        ran: List[str] = []
        bin_dir = install_hygiene.canonical_bin_dir()
        if not bin_dir:
            return ran
        cmd = os.path.join(bin_dir, "tokensafe.cmd")
        steps = []
        # Default-on like every other install path, but never over the brake that
        # promises to leave the machine untouched.
        if os.environ.get("TOKENSAFE_PROXY_DISABLED", "").strip().lower() not in ("1", "true", "yes"):
            steps.append(("proxy on", ["proxy", "on"], 600))
        if restart_mcp:
            steps.append(("MCP restart", ["repair", "--restart-mcp"], 300))
        for label, args, timeout in steps:
            try:
                subprocess.run([cmd, *args], capture_output=True, text=True, timeout=timeout)
                ran.append(label)
            except Exception as exc:
                print(f"  {YELLOW}⚠{RESET} {label} failed: {exc}")
        if ran:
            print(f"  {GREEN}✔{RESET} Re-claimed with the new engine: {', '.join(ran)}")
        return ran

    @classmethod
    def self_update(cls, yes: bool = False, restart_mcp: bool = True):
        """
        One-click self update for TokenSafe:
        1. Detects package installation source (git, npm, pip, .exe).
        2. Upgrades TokenSafe engine to latest release.
        3. Re-synchronizes MCP configs and rules for all active agents.
        4. Refreshes local version cache and restarts running MCP daemons.
        """
        print(f"\n{BOLD}{CYAN}╔════════════════════════════════════════════════════════════════════╗{RESET}")
        print(f"{BOLD}{CYAN}║             ⚡ TOKENSAFE ONE-CLICK SELF-UPDATE ⚡                 ║{RESET}")
        print(f"{BOLD}{CYAN}╚════════════════════════════════════════════════════════════════════╝{RESET}\n")

        # 0. Inno Setup installs cannot be replaced through npm/pip: download
        # the pinned Setup and run it silently, then exit (the on-disk engine
        # was replaced under this process).
        if os.name == "nt":
            from tokensafe import install_hygiene
            if install_hygiene.is_exe_install():
                result = install_hygiene.update_exe(yes=yes)
                action = result.get("action")
                if result.get("ok") and action == "up-to-date":
                    print(f"  {GREEN}✔{RESET} TokenSafe v{result.get('version')} is already current.")
                elif result.get("ok") and action == "installed":
                    print(f"  {GREEN}✔{RESET} TokenSafe v{result.get('version')} installed.")
                    cls._reclaim_after_exe_update(restart_mcp=restart_mcp)
                    print(f"  {CYAN}→{RESET} Restart your agent host to load the new engine.")
                    sys.exit(0)
                elif action == "declined":
                    print(f"  {YELLOW}⚠{RESET} Update cancelled.")
                elif action == "confirmation-required":
                    print(f"  {YELLOW}⚠{RESET} Non-interactive shell: rerun with `tokensafe update --yes`.")
                elif action == "check-failed":
                    print(f"  {YELLOW}⚠{RESET} Could not check for updates: {result.get('error')}")
                    print("  Download the latest Setup directly:")
                    print("  https://github.com/tokensafe-dev/tokensafe/releases/latest/download/TokenSafe-Setup.exe")
                else:
                    print(f"  {RED}✖{RESET} .exe update failed: {result.get('error') or action}")
                    print(f"  Manual installer: {result.get('url') or 'https://github.com/tokensafe-dev/tokensafe/releases/latest/download/TokenSafe-Setup.exe'}")
                return

        # 1. Check if git clone installation (e.g. ~/.tokensafe)
        is_git_clone = os.path.isdir(os.path.join(PROJECT_ROOT, ".git"))
        if is_git_clone and PROJECT_ROOT.endswith((".tokensafe", "agy-token-optimizer")):
            print(f"  {CYAN}→{RESET} Detected local repository at {PROJECT_ROOT}. Pulling latest changes...")
            try:
                res = subprocess.run(["git", "pull", "--quiet"], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10)
                if res.returncode == 0:
                    print(f"  {GREEN}✔{RESET} Git repository updated to latest commit.")
            except Exception as e:
                print(f"  {YELLOW}⚠{RESET} Git pull skipped: {e}")

        # 2. Check npm global across all discovered Node/npm prefixes
        # A macOS login shell may have /usr/local/bin/npm on PATH ahead of nvm,
        # and `#!/usr/bin/env node` inside nvm's npm also resolves /usr/local/bin/node
        # unless npm's own bin dir is prepended to PATH.
        primary_npm = cls._find_npm()
        upgraded_npm_bins: List[str] = []
        if primary_npm:
            npm_candidates = cls._find_npm_candidates()
            norm_seen = {os.path.normpath(os.path.abspath(p)) for p in npm_candidates}
            if os.path.normpath(os.path.abspath(primary_npm)) not in norm_seen:
                npm_candidates.insert(0, primary_npm)

            found_npm_install = False
            for npm_bin in npm_candidates:
                npm_env = cls._npm_subprocess_env(npm_bin)
                try:
                    res = subprocess.run(
                        [npm_bin, "list", "-g", "--depth=0", "tokensafe"],
                        env=npm_env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    if "tokensafe@" in (res.stdout or ""):
                        found_npm_install = True
                        print(f"  {CYAN}→{RESET} Updating global npm package via {npm_bin} (npm install -g tokensafe@latest)...")
                        up_res = subprocess.run(
                            [npm_bin, "install", "-g", "tokensafe@latest"],
                            env=npm_env,
                            capture_output=True,
                            text=True,
                            timeout=120,
                        )
                        if up_res.returncode == 0:
                            print(f"  {GREEN}✔{RESET} npm package upgraded successfully.")
                            upgraded_npm_bins.append(npm_bin)
                        else:
                            detail = (up_res.stderr or up_res.stdout or "").strip()[:200]
                            print(f"  {YELLOW}⚠{RESET} npm upgrade failed: {detail}")
                except Exception as e:
                    print(f"  {YELLOW}⚠{RESET} npm update check failed ({npm_bin}): {e}")

            if not found_npm_install:
                print(f"  {CYAN}ℹ{RESET} tokensafe not installed via npm — skipping npm channel.")
        else:
            print(f"  {YELLOW}⚠{RESET} npm not found — skipping npm channel.")

        # 3. Check pip (prefer current interpreter's pip, fallback to pip3/pip)
        pip_cmds: List[List[str]] = [[sys.executable, "-m", "pip"]]
        pip_bin = shutil.which("pip3") or shutil.which("pip")
        if pip_bin:
            pip_cmds.append([pip_bin])
        upgraded_pip = False
        seen_pip_bins = set()
        for pip_base in pip_cmds:
            if upgraded_pip:
                break
            try:
                res = subprocess.run([*pip_base, "list"], capture_output=True, text=True, timeout=15)
                if "tokensafe" in (res.stdout or ""):
                    # pip caches PyPI's simple index for ~10 minutes: right after
                    # a release `--upgrade` can answer "already satisfied" from the
                    # stale page and silently keep the old version. Bypass the cache
                    # and report the version that actually landed on disk.
                    print(f"  {CYAN}→{RESET} Updating Python package ({' '.join(pip_base)} install --upgrade --no-cache-dir tokensafe)...")
                    up_res = subprocess.run(
                        [*pip_base, "install", "--upgrade", "--no-cache-dir", "tokensafe"],
                        capture_output=True, text=True, timeout=180,
                    )
                    if up_res.returncode == 0:
                        installed = ""
                        try:
                            from importlib.metadata import version as _dist_version
                            installed = _dist_version("tokensafe")
                        except Exception:
                            installed = ""
                        from tokensafe.version_checker import CURRENT_VERSION as _running_version
                        if installed and installed == _running_version:
                            print(
                                f"  {YELLOW}⚠{RESET} pip kept tokensafe {installed}: the PyPI index "
                                "has no newer release yet — retry in a few minutes."
                            )
                        else:
                            print(f"  {GREEN}✔{RESET} Python package upgraded successfully"
                                  + (f" (v{installed})." if installed else "."))
                        upgraded_pip = True
                    else:
                        detail = (up_res.stderr or up_res.stdout or "").strip()[:200]
                        print(f"  {YELLOW}⚠{RESET} pip upgrade failed: {detail}")
            except Exception as e:
                print(f"  {YELLOW}⚠{RESET} pip update skipped: {e}")
        pip_cmd = pip_bin

        # 3b. Check and upgrade TokenSafe Ecosystem packages (Frontend & Backend)
        print(f"\n  {CYAN}→{RESET} Checking TokenSafe Ecosystem packages (UI & Backend)...")
        target_npm_bins = upgraded_npm_bins or ([primary_npm] if primary_npm else [])
        ui_sync = cls._ensure_tokensafe_ui_global(npm_bins=target_npm_bins, install_if_missing=False)
        if ui_sync.get("ok"):
            print(f"    {GREEN}✔{RESET} tokensafe-ui {ui_sync['action']} globally ({ui_sync['npm']}).")
        else:
            # `tokensafe dev` and the vite-dev rewrite both need this companion CLI.
            print(
                f"    {YELLOW}⚠{RESET} tokensafe-ui not installed — run "
                f"`tokensafe install` to enable zero-footprint live Vite+React OUMV."
            )
        for npm_bin in target_npm_bins:
            npm_env = cls._npm_subprocess_env(npm_bin)
            for pkg in ("create-tokensafe-ui",):
                try:
                    res = subprocess.run([npm_bin, "list", "-g", "--depth=0", pkg], env=npm_env, capture_output=True, text=True, timeout=10)
                    if f"{pkg}@" in (res.stdout or ""):
                        print(f"    {CYAN}→{RESET} Updating global {pkg} ({npm_bin} install -g {pkg}@latest)...")
                        up_res = subprocess.run([npm_bin, "install", "-g", f"{pkg}@latest"], env=npm_env, capture_output=True, text=True, timeout=120)
                        if up_res.returncode == 0:
                            print(f"    {GREEN}✔{RESET} {pkg} upgraded successfully.")
                except Exception:
                    pass

        # The Python backend runtime is installed per project from git
        # (`tokensafe-backend-python @ git+…`), not as a global pip distribution —
        # there is no `tokensafe-python` package to upgrade here.

        # Project-level dependencies update (if inside a TokenSafe project)
        cwd = os.getcwd()
        for cand_pkg in [os.path.join(cwd, "package.json"), os.path.join(cwd, "frontend", "package.json")]:
            if os.path.isfile(cand_pkg):
                try:
                    with open(cand_pkg, "r", encoding="utf-8") as f:
                        txt = f.read()
                    if "tokensafe-ui" in txt:
                        pdir = os.path.dirname(cand_pkg)
                        pm = "pnpm" if shutil.which("pnpm") else ("npm" if shutil.which("npm") else None)
                        if pm:
                            print(f"    {CYAN}→{RESET} Updating local tokensafe-ui in {pdir} ({pm} update tokensafe-ui)...")
                            subprocess.run([pm, "update", "tokensafe-ui"], cwd=pdir, capture_output=True, text=True, timeout=60)
                            print(f"    {GREEN}✔{RESET} Local tokensafe-ui updated.")
                except Exception:
                    pass

        # Per-project Python backend installs come from git; nothing global to update.

        # 4. Re-synchronize active/configured agents using the FRESHLY upgraded binary when available
        # (so plugins, hooks, skills, and rules come from the new release instead of the old process).
        print(f"\n  {CYAN}→{RESET} Re-synchronizing AI Agent plugins, hooks, MCP configs & rules...")
        fresh_bin = None
        for npm_bin in upgraded_npm_bins:
            cand_bin = os.path.join(os.path.dirname(npm_bin), "tokensafe.cmd" if os.name == "nt" else "tokensafe")
            if os.path.isfile(cand_bin) and os.access(cand_bin, os.X_OK):
                fresh_bin = cand_bin
                break
        if not fresh_bin:
            fresh_bin = shutil.which("tokensafe")

        agents = cls.detect_available_agents()
        synced_count = 0
        if fresh_bin and (upgraded_npm_bins or upgraded_pip) and agents:
            try:
                sync_env = cls._npm_subprocess_env(fresh_bin)
                ref_res = subprocess.run(
                    [fresh_bin, "install", "--refresh"],
                    env=sync_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if ref_res.returncode == 0:
                    m_cnt = re.search(r"Synchronized\s+(\d+)", ref_res.stdout or "")
                    synced_count = int(m_cnt.group(1)) if m_cnt else sum(1 for _, i in agents.items() if i.get("installed"))
                    print(f"    {GREEN}✔{RESET} Refreshed {synced_count} agent environment(s) via upgraded binary ({fresh_bin}).")
                else:
                    ref_res = None
            except Exception:
                ref_res = None
            if ref_res is None:
                refresh_res = cls.refresh_installed_agents()
                synced_count = refresh_res["synced_count"]
        else:
            for key, info in agents.items():
                if info["installed"] or cls._is_agent_configured(key, info):
                    ok, msg = cls.install_mcp_config(key)
                    if ok:
                        h_ok, h_msg = cls.install_hooks_config(key)
                        if h_ok:
                            msg = f"{msg}; {h_msg}"
                    if ok:
                        print(f"    {GREEN}✔{RESET} {info['name']}: {msg}")
                        synced_count += 1
                    else:
                        print(f"    {YELLOW}⚠{RESET} {info['name']}: {msg}")

        # 5. Refresh local version cache and report the newly installed version in a fresh process
        try:
            from tokensafe.paths import resolve_data_dir
            cache_file = os.path.join(resolve_data_dir(), "version_cache.json")
            if os.path.exists(cache_file):
                os.remove(cache_file)
        except Exception:
            pass
        try:
            tokensafe_bin = fresh_bin or shutil.which("tokensafe")
            sync_cmd = [tokensafe_bin, "version", "--check"] if tokensafe_bin else [sys.executable, os.path.join(PROJECT_ROOT, "tokensafe", "cli.py"), "version", "--check"]
            sync_env = cls._npm_subprocess_env(tokensafe_bin) if tokensafe_bin else None
            subprocess.run(sync_cmd, env=sync_env, capture_output=True, text=True, timeout=5)
        except Exception:
            pass

        # 6. Restart running TokenSafe MCP servers by default: an upgrade that
        #    leaves the old process serving the old footer is exactly the bug
        #    this command exists to prevent. --no-restart-mcp opts out.
        if restart_mcp:
            stopped = cls.restart_mcp_daemons(kill_running=True)
            if stopped:
                print(f"  {GREEN}✔{RESET} Stopped {stopped} running TokenSafe MCP server(s); restart your host to respawn them.")
            else:
                print(f"  {CYAN}ℹ{RESET} No running TokenSafe MCP servers to stop; the reload marker is set.")
        else:
            cls.restart_mcp_daemons()
            print(f"  {CYAN}ℹ{RESET} Reload marker written; running servers keep their engine (--no-restart-mcp).")

        # 7. Proxy re-assertion (ultimate, default-on): TokenSafe is the default LLM
        # route for every wire-able agent. Agent/app updates are known to rewrite
        # their own configs and drop third-party routing, so after every update we
        # reinstall the daemon with the FRESH engine binary and re-claim the wiring.
        ensure_bin = fresh_bin
        cls._ensure_proxy_default("update", fresh_bin=ensure_bin)

        print(f"\n{BOLD}{GREEN}✅ Self-update complete!{RESET}")
        print(f"   Synchronized {synced_count} agent environments with zero-loss AST & God Nodes rules.")
        print(f"   Run {BOLD}tokensafe stats{RESET} to view token savings.")
        print(f"   {CYAN}ℹ{RESET} If your terminal still shows the old version, open a new window or run {BOLD}hash -r{RESET}.")
        cls.maybe_prompt_account_login(context="update")

def main():
    args = sys.argv[1:]
    if args and args[0] in ("update", "--update", "upgrade", "--upgrade"):
        AgentInstaller.self_update()
    else:
        AgentInstaller.run_interactive()

if __name__ == "__main__":
    main()
