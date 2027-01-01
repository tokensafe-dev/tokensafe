"""Host detection and installation inspection mixin."""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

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
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from tokensafe.agent_rules import UNIFIED_TOKENSAFE_RULE
from tokensafe.install._shared import (
    AGENTS_REGISTRY,
    AGENTS_SYNC_MARKER,
    BOLD,
    BUNDLED_SKILLS,
    CURSOR_MDC_HEADER,
    CYAN,
    DIM,
    GREEN,
    HOME,
    LEGACY_SKILL_NAMES,
    MCP_SERVER_PATH,
    POINTER_RULE,
    PROJECT_ROOT,
    PROXY_OPT_OUT_FILE,
    PYTHON_BIN,
    RED,
    RESET,
    SELF_HEAL_LOCK,
    SELF_HEAL_LOCK_STALE_SECONDS,
    SKILL_COPY_MARKER,
    STABLE_LINK_NAME,
    YELLOW,
    _DEFAULT_DETECT_PATHS,
    _app_data_dir,
    _asset_root,
    _engine_version,
    _has_vscode_extension,
    _is_dir_link,
    _read_text_file,
    _remove_dir_link,
    _replace_dir_link,
    _same_path,
    _tokensafe_home,
    _win_long,
    ensure_stable_root,
    fget,
    fset,
)
from tokensafe.win_paths import quote_hook_command


if TYPE_CHECKING:
    from tokensafe.install._types import _AgentInstallerHost as _InstallerMixinBase
else:
    _InstallerMixinBase = object

class _HostsMixin(_InstallerMixinBase):
    """Host detection and installation inspection mixin."""

    @classmethod
    def _clean_codex_orphans(cls, content: str) -> str:
        """Removes orphaned array lines left by legacy Codex TOML regex bugs."""
        return cls._CODEX_ORPHAN_LINE_RE.sub("", content)

    @classmethod
    def _is_real_agent_installed(cls, key: str, info: Dict[str, Any]) -> bool:
        """Checks genuine IDE/CLI installation artifacts rather than empty/installer-created dirs."""
        detect_path = info.get("detect_path", "")
        if detect_path != fget("_DEFAULT_DETECT_PATHS", _DEFAULT_DETECT_PATHS).get(key):
            return bool(detect_path and fget("os", os).path.exists(detect_path))

        if key == "antigravity":
            return any((
                fget("os", os).path.exists("/Applications/Antigravity.app"),
                fget("os", os).path.exists("/Applications/Antigravity IDE.app"),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), "Applications", "Antigravity.app")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".gemini", "antigravity")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".gemini", "antigravity-ide")),
                fget("shutil", shutil).which("agy") is not None,
            ))
        if key == "claude_desktop":
            return any((
                fget("os", os).path.exists("/Applications/Claude.app"),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), "Applications", "Claude.app")),
                fget("os", os).path.exists(fget("_app_data_dir", _app_data_dir)("Claude", "claude_desktop_config.json")),
                fget("os", os).path.exists(fget("_app_data_dir", _app_data_dir)("Claude", "IndexedDB")),
                fget("os", os).path.exists(fget("_app_data_dir", _app_data_dir)("Claude", "Session Storage")),
            ))
        if key == "cursor":
            if fget("sys", sys).platform == "darwin":
                return any((
                    fget("os", os).path.exists("/Applications/Cursor.app"),
                    fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), "Applications", "Cursor.app")),
                    fget("shutil", shutil).which("cursor") is not None,
                ))
            return any((
                fget("os", os).path.exists(fget("_app_data_dir", _app_data_dir)("Cursor")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".cursor", "projects")),
                fget("shutil", shutil).which("cursor") is not None,
            ))
        if key == "grok":
            # Never infer Grok Build from Cursor's data folder: the two share it,
            # and a leftover `~/Library/Application Support/Cursor` from an old
            # Cursor install would otherwise report Grok Build as present.
            return any((
                fget("os", os).path.exists("/Applications/Grok Build.app"),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), "Applications", "Grok Build.app")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".grok")),
                fget("shutil", shutil).which("grok") is not None,
            ))
        if key == "windsurf":
            if fget("sys", sys).platform == "darwin":
                return any((
                    fget("os", os).path.exists("/Applications/Windsurf.app"),
                    fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), "Applications", "Windsurf.app")),
                    fget("shutil", shutil).which("windsurf") is not None,
                ))
            return any((
                fget("os", os).path.exists(fget("_app_data_dir", _app_data_dir)("Windsurf")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".codeium", "windsurf", "User")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".codeium", "windsurf", "globalStorage")),
                fget("shutil", shutil).which("windsurf") is not None,
            ))
        if key == "cline":
            # Require the actual installed extension (not bare VS Code or deleted globalStorage).
            return fget("_has_vscode_extension", _has_vscode_extension)(("saoudrizwan.claude-dev", "rooveterinaryinc.roo-cline"))
        if key == "claude_code":
            return any((
                fget("shutil", shutil).which("claude") is not None,
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".claude", "projects")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".claude", "statsig")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".claude", ".credentials.json")),
            ))
        if key == "codex":
            codex_dir = fget("os", os).path.join(fget("HOME", HOME), ".codex")
            has_logs = fget("os", os).path.isdir(codex_dir) and any(
                n.startswith("logs") or n in ("auth.json", "sessions", "history.jsonl")
                for n in fget("os", os).listdir(codex_dir)
            )
            return any((
                fget("os", os).path.exists("/Applications/Codex.app"),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), "Applications", "Codex.app")),
                fget("shutil", shutil).which("codex") is not None,
                has_logs,
            ))
        if key == "copilot":
            return any((
                fget("shutil", shutil).which("github-copilot-cli") is not None,
                fget("shutil", shutil).which("copilot") is not None,
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".local", "share", "gh", "extensions", "gh-copilot")),
                fget("_has_vscode_extension", _has_vscode_extension)(("github.copilot",)),
            ))
        if key == "zcode":
            return any((
                fget("os", os).path.exists("/Applications/ZCode.app"),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), "Applications", "ZCode.app")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".zcode", "v2")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".zcode", "workspace")),
                # A Windows install may only have the CLI config, without v2/.
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".zcode", "cli", "config.json")),
                fget("os", os).path.isdir(fget("os", os).path.join(fget("HOME", HOME), ".zcode", "cli")),
                fget("os", os).path.exists(fget("_app_data_dir", _app_data_dir)("ZCode")),
                fget("shutil", shutil).which("zcode") is not None,
            ))
        if key == "kimi":
            return any((
                fget("os", os).path.exists("/Applications/Kimi Code.app"),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), "Applications", "Kimi Code.app")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".kimi-code", "sessions")),
                fget("os", os).path.exists(fget("os", os).path.join(fget("HOME", HOME), ".kimi-code", "oauth")),
                fget("shutil", shutil).which("kimi") is not None,
            ))
        return bool(detect_path and fget("os", os).path.exists(detect_path))

    @classmethod
    def _is_agent_configured(cls, key: str, info: Dict[str, Any]) -> bool:
        """True if TokenSafe MCP/plugin is currently wired into this agent."""
        if info.get("type") == "plugin":
            t = info.get("target_path", "")
            if t and fget("os", os).path.exists(t):
                return True
            for cfg_path in (
                fget("os", os).path.join(fget("HOME", HOME), ".gemini", "antigravity", "mcp_config.json"),
                fget("os", os).path.join(fget("HOME", HOME), ".gemini", "config", "mcp_config.json"),
            ):
                if fget("os", os).path.isfile(cfg_path):
                    try:
                        with open(cfg_path, "r", encoding="utf-8") as f:
                            d = fget("json", json).load(f)
                        if isinstance(d, dict) and "tokensafe" in (d.get("mcpServers") or {}):
                            return True
                    except Exception as _ts_exc:
                        _ts_record_swallowed('install.hosts', _ts_exc)
                        continue
            return False
        if key == "codex":
            p = info.get("config_path", "")
            if fget("os", os).path.isfile(p):
                try:
                    return "[mcp_servers.tokensafe]" in open(p, "r", encoding="utf-8", errors="replace").read()
                except Exception:
                    return False
            return False
        if info.get("type") == "kimi_plugin" and fget("os", os).path.isdir(info.get("managed_plugin_path") or ""):
            # Install drops the user-level server once the managed plugin
            # declares it, so mcp.json alone reads as "never wired" and
            # self-heal skipped Kimi on every upgrade.
            return True
        if key == "zcode":
            p = info.get("config_path", "")
            if fget("os", os).path.isfile(p):
                try:
                    d = fget("json", json).load(open(p, "r", encoding="utf-8"))
                    return "tokensafe" in ((d.get("mcp") or {}).get("servers") or {})
                except Exception:
                    return False
            return False
        p = info.get("config_path", "")
        if fget("os", os).path.isfile(p):
            try:
                d = fget("json", json).load(open(p, "r", encoding="utf-8"))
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
            details[key] = cls.host_result(info["name"], ok, msg)
        cls._refresh_gemini_cli_mcp()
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

    @classmethod
    def detect_available_agents(cls) -> Dict[str, Dict[str, Any]]:
        """Scans filesystem to find which AI agent platforms are genuinely installed."""
        detected = {}
        for key, info in fget("AGENTS_REGISTRY", AGENTS_REGISTRY).items():
            detected[key] = {
                **info,
                "installed": cls._is_real_agent_installed(key, info)
            }
        return detected

    @classmethod
    def _codex_wired(cls) -> bool:
        try:
            with open(cls.CODEX_CONFIG, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            return False
        return cls._CODEX_BLOCK_START in text and 'model_provider = "tokensafe"' in text

    @classmethod
    def _cursor_wired(cls) -> bool:
        state = cls._read_cursor_state(cls._cursor_state_db())
        if not state:
            return False
        return str(state.get("openAIBaseUrl") or "").rstrip("/") == f"{cls.PROXY_BASE_URL}/v1"

    @classmethod
    def _zcode_wired_providers(cls) -> List[str]:
        """Originals whose TokenSafe clone is enabled in the ZCode config."""
        try:
            if not fget("os", os).path.isfile(cls.ZCODE_V2_CONFIG):
                return []
            with open(cls.ZCODE_V2_CONFIG, "r", encoding="utf-8") as f:
                providers = (fget("json", json).load(f) or {}).get("provider") or {}
        except Exception:
            return []
        wired = []
        for key, entry in providers.items():
            if not isinstance(entry, dict) or not key.endswith(cls._ZCODE_CLONE_SUFFIX):
                continue
            if entry.get("enabled") is True:
                wired.append(key[: -len(cls._ZCODE_CLONE_SUFFIX)])
        return wired

    @staticmethod
    def _server_runnable(server: Dict[str, Any]) -> bool:
        """True when a manifest entry actually starts: real command and script."""
        command = str(server.get("command") or "")
        args = server.get("args") if isinstance(server.get("args"), list) else []
        first = str(args[0]) if args else ""
        if not command or not first or command in ("sh", "python3", "python"):
            return False
        if not fget("os", os).path.isfile(first):
            return False
        return fget("os", os).path.isfile(command) or fget("shutil", shutil).which(command) is not None

    @staticmethod
    def _is_tokensafe_mcp_command(cmd: str) -> bool:
        """Returns True if a process command line represents a running TokenSafe MCP server daemon."""
        if not cmd or not cmd.strip():
            return False
        try:
            tokens = fget("shlex", shlex).split(cmd)
        except ValueError:
            tokens = cmd.split()
        if not tokens:
            return False

        # Ignore shell wrappers or inline python -c inspection commands
        exe_base = fget("os", os).path.basename(tokens[0]).lower()
        if exe_base in ("sh", "bash", "zsh", "fish", "dash") and "-c" in tokens:
            return False
        if exe_base.startswith("python") and "-c" in tokens:
            return False

        for idx, tok in enumerate(tokens):
            base = fget("os", os).path.basename(tok).lower()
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
