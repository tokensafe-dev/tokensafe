"""
Environment Auditor & Context Bloat Guard for Antigravity Token Optimizer.
Detects heavy MCP servers, redundant tool schemas, and excessive skills that bloat
the system prompt on every API turn. Provides one-click enable/disable toggles.
Also audits always-on rule files against the Antigravity limits (rules.md):
24 KB per file after @[label](path) expansion, 20,000-token shared budget.
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import re
import json
import hashlib
import shlex
import shutil
import sys
import time
from typing import Dict, List, Any, Optional, Tuple

from tokensafe.tokenizer import count_tokens
from tokensafe import toml_mcp_config as toml_mcp

EST_TOKENS_PER_TOOL = 25
EST_TOKENS_PER_SKILL = 180
CRITICAL_TOOL_COUNT_THRESHOLD = 40

# Antigravity caches one JSON per advertised tool under
# ~/.gemini/antigravity/mcp/<dir>_<server>/ and drops the schemas that exceed
# its own byte cap. Measured 2026-12-13 on 2.40.0: 2328 B registered, 2493 B
# did not, so a schema at or above this size may never reach the model. A
# dropped tool is invisible, not merely expensive: report it, do not score it.
HOST_TOOL_SCHEMA_CAP_BYTES = 2328

# Cross-IDE rule files at or below this size that mention AGENTS.md are pointer
# stubs ("rules live in AGENTS.md") — the canonical dedup pattern written by the
# installer and repo hygiene, not ghost mass.
POINTER_RULE_MAX_TOKENS = 250

# rules.md contract limits
RULE_FILE_LIMIT_BYTES = 24000   # per rule file, after @[label](path) expansion
RULES_BUDGET_TOKENS = 20000     # shared always-on/global rules budget
RULE_FILE_BUDGET_TOKENS = 4000  # per always-on file; overlap is a separate audit

def _is_home_dir(path: str) -> bool:
    try:
        return os.path.realpath(path) == os.path.realpath(os.path.expanduser("~"))
    except Exception:
        return False


def _unique_backup_path(backup_dir: str, rel: str) -> str:
    """Timestamped backup name: a second --fix run must never overwrite the only
    copy of the user's original file with an already-rewritten one."""
    base = os.path.join(backup_dir, f"{rel.replace(os.sep, '__')}.{time.strftime('%Y%m%d-%H%M%S')}")
    target, n = base + ".bak", 1
    while os.path.exists(target):
        target, n = f"{base}-{n}.bak", n + 1
    return target


_RULE_INCLUDE_RE = re.compile(r"@\[[^\]]*\]\(([^)]+)\)")
_SUBTABLE_RE = re.compile(r'^\s*\[mcp_servers\.(?:"([^"]+)"|\'([^\']+)\'|([A-Za-z0-9_-]+))(?:\.|\])')


def _parse_codex_toml_servers(raw_bytes: bytes) -> Tuple[Dict[str, Any], Optional[str]]:
    """Parses [mcp_servers.*] top-level server entries from Codex config.toml.
    Returns (servers_dict, parse_error). Never treats nested subtables like
    .env or .http_headers as separate MCP servers."""
    text = raw_bytes.decode("utf-8", errors="replace")
    parse_err: Optional[str] = None
    try:
        from tokensafe import toml_compat
    except ImportError:
        toml_compat = None
    if toml_compat is not None:
        try:
            loaded_toml = toml_compat.loads(text)
            mcp_tbl = loaded_toml.get("mcp_servers")
            return (dict(mcp_tbl) if isinstance(mcp_tbl, dict) else {}), None
        except ImportError:
            pass
        except Exception as exc:
            parse_err = str(exc)

    servers: Dict[str, Any] = {}
    for line in text.splitlines():
        m = _SUBTABLE_RE.match(line)
        if m:
            s_name = next((g for g in m.groups() if g), "").strip()
            if s_name:
                servers.setdefault(s_name, {})
    return servers, parse_err


def _schema_cap_remedy(server: str) -> str:
    """What a user can do about a schema the host refuses to register.

    `doctor --fix` cannot shrink a schema: the bytes live in the server that
    advertises it, so the only remedies are upgrading that server or turning it
    off. TokenSafe 5.15.0 shipped every schema under the cap (the 12 tools peaked
    at 4,191 B in 5.14.x), so an oversized TokenSafe schema means the host is
    still running an older install and a restart alone will not help.
    """
    remedy = (
        " Upgrade the server that advertises them, then restart the host so it "
        "re-caches the tool list."
    )
    if server.split("_", 1)[0] == "tokensafe":
        remedy += (
            " TokenSafe 5.15.0+ ships every schema under the cap: run "
            "`npm i -g tokensafe@latest` before restarting."
        )
    return remedy


class EnvironmentAuditor:
    """Scans and audits static context overhead (MCP servers, skills, rules)."""

    @classmethod
    def get_config_files(cls) -> List[Dict[str, str]]:
        """Every host config file this machine could read, with its host label.

        Discovery used to know only Antigravity, Claude Code, Cursor, Kimi,
        ZCode and Codex, so a Claude Desktop or Gemini CLI user saw a 0-token
        tax. Paths and home are resolved at call time (never at import), which
        keeps a temp HOME in tests authoritative. The host label is the literal
        scope a disable must name: a server may exist in two hosts with
        different settings, and editing "the one called github" everywhere is
        how a panel click silently breaks a second tool.
        """
        home = os.path.expanduser("~")
        if sys.platform == "darwin":
            claude_desktop = os.path.join(
                home, "Library", "Application Support", "Claude", "claude_desktop_config.json")
        elif os.name == "nt":
            claude_desktop = os.path.join(
                os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"),
                "Claude", "claude_desktop_config.json")
        else:
            claude_desktop = os.path.join(home, ".config", "Claude", "claude_desktop_config.json")

        candidates: List[Tuple[str, str]] = [
            ("Antigravity", os.path.join(home, ".gemini", "config", "mcp_config.json")),
            ("Antigravity (legacy)", os.path.join(home, ".gemini", "antigravity", "mcp_config.json")),
            ("Gemini CLI", os.path.join(home, ".gemini", "settings.json")),
            ("ZCode", os.path.join(home, ".zcode", "cli", "config.json")),
            ("Claude Code", os.path.join(home, ".claude.json")),
            ("Claude Desktop", claude_desktop),
            ("Cursor", os.path.join(home, ".cursor", "mcp.json")),
            ("Kimi Code", os.path.join(home, ".kimi-code", "mcp.json")),
            ("Codex CLI", os.path.join(home, ".codex", "config.toml")),
            ("Project .mcp.json", os.path.join(os.getcwd(), ".mcp.json")),
        ]
        try:
            from tokensafe.mcp_config_manager import CONFIG_CANDIDATES
            candidates += [(name, path) for name, path in CONFIG_CANDIDATES]
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)

        files: List[Dict[str, str]] = []
        seen = set()
        for host, path in candidates:
            key = os.path.normcase(os.path.abspath(path))
            if key in seen:
                continue
            seen.add(key)
            files.append({"host": host, "path": path})
        return files

    @classmethod
    def get_config_paths(cls) -> List[str]:
        return [entry["path"] for entry in cls.get_config_files()]

    @classmethod
    def get_mcp_schemas_dir(cls) -> str:
        return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity", "mcp")

    @classmethod
    def get_skills_dirs(cls, workspace_root: Optional[str] = None) -> List[str]:
        """Global skill roots plus the workspace `.agents/` customization dir
        (json_configs.md: one level deep, entries scanned for SKILL.md)."""
        home = os.path.expanduser("~")
        dirs = [
            os.path.join(home, ".gemini", "config", "skills"),
            os.path.join(home, ".gemini", "config", "plugins"),
            os.path.join(home, ".gemini", "antigravity", "builtin", "skills"),
            os.path.join(workspace_root or os.getcwd(), ".agents"),
        ]
        return [d for d in dirs if os.path.isdir(d)]

    @classmethod
    def get_plugins_dir(cls) -> str:
        return os.path.join(os.path.expanduser("~"), ".gemini", "config", "plugins")

    @classmethod
    def get_enable_state_path(cls) -> str:
        return os.path.join(os.path.expanduser("~"), ".gemini", "config", "config.json")

    @classmethod
    def _user_level_tokensafe_runnable(cls) -> bool:
        """True when a user-level Antigravity config carries a startable tokensafe entry."""
        home = os.path.expanduser("~")
        for path in (
            os.path.join(home, ".gemini", "antigravity", "mcp_config.json"),
            os.path.join(home, ".gemini", "config", "mcp_config.json"),
        ):
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                server = (data.get("mcpServers") or {}).get("tokensafe") or {}
                command = str(server.get("command") or "")
                args = server.get("args") if isinstance(server.get("args"), list) else []
                first = str(args[0]) if args else ""
                if not command or command in ("sh", "python3", "python"):
                    continue
                if not (os.path.isfile(command) or shutil.which(command)):
                    continue
                if first and not os.path.isfile(first):
                    continue
                return True
            except Exception as _ts_exc:
                _ts_record_swallowed('environment_auditor', _ts_exc)
                continue
        return False

    @classmethod
    def antigravity_registration(cls) -> Dict[str, Any]:
        """Which MCP registrations Antigravity loads and the tool prefix each yields.

        The plugin directory is named `tokensafe`; a plugin-declared server is
        mounted as `<plugin>_<server>` = `tokensafe_tokensafe`, so the model sees
        `mcp_tokensafe_tokensafe_*`. A user-level entry under `tokensafe` yields
        the plain `mcp_tokensafe_*`. Both together register the server twice.
        """
        plugin_manifest = os.path.isfile(
            os.path.join(cls.get_plugins_dir(), "tokensafe", "mcp_config.json"))
        disabled = cls._get_disabled_plugin_names()
        if "tokensafe" in disabled:
            plugin_manifest = False
        user_level = False
        home = os.path.expanduser("~")
        for path in (
            os.path.join(home, ".gemini", "antigravity", "mcp_config.json"),
            os.path.join(home, ".gemini", "config", "mcp_config.json"),
        ):
            if not os.path.isfile(path):
                continue
            active, _disabled = cls.read_host_servers(path)
            if "tokensafe" in active:
                user_level = True
        prefixes: List[str] = []
        if user_level:
            prefixes.append("mcp_tokensafe_")
        if plugin_manifest:
            prefixes.append("mcp_tokensafe_tokensafe_")
        return {
            "user_level": user_level,
            "plugin_manifest": plugin_manifest,
            "plugin_disabled": "tokensafe" in disabled,
            "prefixes": prefixes,
            "double": bool(plugin_manifest and user_level),
        }

    @classmethod
    def mcp_registration_sources(cls) -> List[Dict[str, Any]]:
        """Every place a host reads an MCP server from, with its source path.

        Config files and plugin-declared manifests are both listed: the same
        process launched from two of them is what `mcp_duplicates` collapses.
        Disabled entries and disabled plugins are not listed."""
        sources: List[Dict[str, Any]] = []
        for entry in cls.get_config_files():
            path = entry["path"]
            if not os.path.isfile(path):
                continue
            host = "Antigravity" if entry["host"].startswith("Antigravity") else entry["host"]
            active, _disabled = cls.read_host_servers(path)
            for name, cfg in active.items():
                sources.append({"host": host, "name": str(name), "path": path,
                                "kind": "config", "cfg": cfg})
        disabled = cls._get_disabled_plugin_names()
        plugins_dir = cls.get_plugins_dir()
        if os.path.isdir(plugins_dir):
            for plugin in sorted(os.listdir(plugins_dir)):
                if plugin in disabled or plugin.endswith(".disabled"):
                    continue
                cfg_path = os.path.join(plugins_dir, plugin, "mcp_config.json")
                if not os.path.isfile(cfg_path):
                    continue
                try:
                    with open(cfg_path, "r", encoding="utf-8") as handle:
                        loaded = json.load(handle)
                except (OSError, ValueError):
                    continue
                servers = loaded.get("mcpServers") if isinstance(loaded, dict) else None
                if not isinstance(servers, dict):
                    continue
                for name, cfg in servers.items():
                    sources.append({"host": "Antigravity", "name": f"{plugin}_{name}",
                                    "raw_name": str(name), "path": cfg_path,
                                    "kind": "plugin", "cfg": cfg})
        zcode_plugin = os.path.join(os.path.expanduser("~"), ".zcode", "cli", "plugins",
                                    "tokensafe", "mcp_config.json")
        if os.path.isfile(zcode_plugin):
            try:
                with open(zcode_plugin, "r", encoding="utf-8") as handle:
                    loaded = json.load(handle)
                servers = loaded.get("mcpServers") if isinstance(loaded, dict) else None
                if isinstance(servers, dict):
                    for name, cfg in servers.items():
                        sources.append({"host": "ZCode", "name": str(name), "path": zcode_plugin,
                                        "kind": "plugin", "cfg": cfg})
            except (OSError, ValueError):
                pass
        return sources

    @classmethod
    def duplicate_mcp_servers(cls) -> List[Dict[str, Any]]:
        """Servers launched twice for one host (config + plugin, or two files)."""
        from tokensafe import mcp_duplicates
        return mcp_duplicates.find_duplicates(cls.mcp_registration_sources())

    @classmethod
    def _get_disabled_plugin_names(cls) -> set:
        """Plugin directory names that are switched off. plugins.md: the
        enable-state lives in config.json under a `plugins` map keyed by the
        plugin's directory name; a `plugin.json` `"disabled": true` also ships
        a plugin switched off."""
        disabled = set()
        state_path = cls.get_enable_state_path()
        if os.path.isfile(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as f:
                    plugins_state = json.load(f).get("plugins", {})
                for name, state in plugins_state.items():
                    if isinstance(state, dict) and state.get("enabled") is False:
                        disabled.add(name)
            except Exception as _ts_exc:
                _ts_record_swallowed('environment_auditor', _ts_exc)
        plugins_dir = cls.get_plugins_dir()
        if os.path.isdir(plugins_dir):
            for entry in os.listdir(plugins_dir):
                manifest = os.path.join(plugins_dir, entry, "plugin.json")
                if os.path.isfile(manifest):
                    try:
                        with open(manifest, "r", encoding="utf-8") as f:
                            if json.load(f).get("disabled") is True:
                                disabled.add(entry)
                    except Exception as _ts_exc:
                        _ts_record_swallowed('environment_auditor', _ts_exc)
        return disabled

    @classmethod
    def _json_scopes(cls, data: Dict[str, Any]) -> List[Tuple[Dict[str, Any], str, Dict[str, Any]]]:
        """(active servers, disabled key, parent table) for each JSON layout.

        Claude/Cursor keep `mcpServers` at the root; ZCode nests them under
        `mcp.servers`. Returning both lets discovery see every declared server
        and a disable write back into exactly the table it read from."""
        scopes: List[Tuple[Dict[str, Any], str, Dict[str, Any]]] = []
        if isinstance(data.get("mcpServers"), dict):
            scopes.append((data["mcpServers"], "disabledMcpServers", data))
        nested = data.get("mcp")
        if isinstance(nested, dict) and isinstance(nested.get("servers"), dict):
            scopes.append((nested["servers"], "disabledServers", nested))
        return scopes

    @classmethod
    def read_host_servers(cls, path: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """(active, disabled) server definitions declared by one host config.

        Malformed or non-object files answer an empty pair instead of raising:
        discovery must not fail because one host has a hand-edited config."""
        if toml_mcp.is_toml_path(path):
            try:
                text = toml_mcp.read_text(path)
            except OSError:
                return {}, {}
            active = {entry["server_name"]: entry for entry in toml_mcp.list_servers(text)}
            disabled = {
                name: {"disabled": True}
                for name in toml_mcp.disabled_server_names(text)
            }
            return active, disabled
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except (OSError, ValueError):
            return {}, {}
        if not isinstance(loaded, dict):
            return {}, {}
        active: Dict[str, Any] = {}
        disabled: Dict[str, Any] = {}
        for servers, disabled_key, parent in cls._json_scopes(loaded):
            active.update(servers)
            stored = parent.get(disabled_key)
            if isinstance(stored, dict):
                disabled.update(stored)
        return active, disabled

    @classmethod
    def get_configured_mcp_servers(cls) -> Dict[str, Any]:
        configured: Dict[str, Any] = {}
        # Merge EVERY present config file: both ~/.gemini/config and the
        # antigravity dir can legitimately carry servers (they are merged by
        # Antigravity too), so breaking on the first one undercounts.
        for p in cls.get_config_paths():
            if not os.path.isfile(p):
                continue
            active, _disabled = cls.read_host_servers(p)
            configured.update(active)
        # Plugin-declared servers (plugins/<name>/mcp_config.json) are loaded
        # by Antigravity together with the plugin — audit them too, unless the
        # plugin itself is disabled.
        disabled = cls._get_disabled_plugin_names()
        plugins_dir = cls.get_plugins_dir()
        if os.path.isdir(plugins_dir):
            for entry in sorted(os.listdir(plugins_dir)):
                if entry in disabled or entry.endswith(".disabled"):
                    continue
                plugin_cfg = os.path.join(plugins_dir, entry, "mcp_config.json")
                if not os.path.isfile(plugin_cfg):
                    continue
                try:
                    with open(plugin_cfg, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict) and isinstance(loaded.get("mcpServers"), dict):
                        for s_name, s_cfg in loaded["mcpServers"].items():
                            configured[s_name] = s_cfg
                            # Antigravity namespaces plugin MCP servers as <plugin_name>_<server_name>
                            configured[f"{entry}_{s_name}"] = s_cfg
                except Exception as _ts_exc:
                    _ts_record_swallowed('environment_auditor', _ts_exc)
                    continue
        return configured

    @classmethod
    def list_mcp_hosts(cls) -> List[Dict[str, Any]]:
        """One row per (host, server) pair actually declared on disk.

        Unlike `get_configured_mcp_servers` this keeps the host and the config
        path, which the panel needs to render a disable button whose scope is
        exact, and includes disabled entries so a disabled server is visible
        instead of vanishing."""
        rows: List[Dict[str, Any]] = []
        for entry in cls.get_config_files():
            path = entry["path"]
            if not os.path.isfile(path):
                continue
            active, disabled = cls.read_host_servers(path)
            for name, cfg in active.items():
                rows.append({
                    "name": str(name),
                    "host": entry["host"],
                    "config_path": path,
                    "disabled": False,
                    "definition": cfg,
                })
            for name in disabled:
                rows.append({
                    "name": str(name),
                    "host": entry["host"],
                    "config_path": path,
                    "disabled": True,
                    "definition": disabled[name],
                })
        return rows

    @classmethod
    def _load_rule_text(cls, path: str, depth: int = 1) -> str:
        """Reads a rule file with one level of @[label](path) include expansion."""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception:
            return ""

        if depth <= 0:
            return text

        def _sub(match: "re.Match[str]") -> str:
            inc = match.group(1)
            if inc.startswith(("http://", "https://")):
                return match.group(0)
            if not os.path.isabs(inc):
                inc = os.path.join(os.path.dirname(path), inc)
            try:
                with open(inc, "r", encoding="utf-8", errors="replace") as f:
                    return f.read()
            except Exception:
                return match.group(0)

        return _RULE_INCLUDE_RE.sub(_sub, text)

    @classmethod
    def audit_rules(cls, workspace_root: Optional[str] = None) -> Dict[str, Any]:
        """Audits workspace rule files against the rules.md limits.

        Scans AGENTS.md / GEMINI.md at the workspace root and .agents/rules/*.md.
        Per-file: effective byte size after include expansion vs the 24 KB cap.
        Aggregate: token count vs the 20,000-token always-on rules budget
        (exceeding it demotes rules to file-path pointers)."""
        root = workspace_root or os.getcwd()
        candidates = [
            os.path.join(root, "AGENTS.md"),
            os.path.join(root, "GEMINI.md"),
        ]
        rules_dir = os.path.join(root, ".agents", "rules")
        if os.path.isdir(rules_dir):
            for entry in sorted(os.listdir(rules_dir)):
                if entry.endswith(".md"):
                    candidates.append(os.path.join(rules_dir, entry))

        violations: List[Dict[str, Any]] = []
        total_tokens = 0
        files_count = 0
        for path in candidates:
            if not os.path.isfile(path):
                continue
            files_count += 1
            text = cls._load_rule_text(path)
            effective_bytes = len(text.encode("utf-8", errors="replace"))
            total_tokens += count_tokens(text)
            if effective_bytes > RULE_FILE_LIMIT_BYTES:
                violations.append({
                    "path": os.path.relpath(path, root),
                    "effective_bytes": effective_bytes,
                    "limit_bytes": RULE_FILE_LIMIT_BYTES,
                })

        return {
            "files": files_count,
            "total_tokens": total_tokens,
            "budget_exceeded": total_tokens > RULES_BUDGET_TOKENS,
            "violations": violations,
        }

    @classmethod
    def audit_always_on_files(cls, workspace_root: Optional[str] = None) -> Dict[str, Any]:
        """Per-file cost of every always-on rule file, separate from overlap.

        A single CLAUDE.md or .cursorrules is injected on every turn even when
        there is no duplicate to fold. Budget each file on its own so a heavy
        always-on prefix is visible without waiting for a second IDE file."""
        root = workspace_root or os.getcwd()
        candidates = [
            os.path.join(root, "AGENTS.md"),
            os.path.join(root, "GEMINI.md"),
            os.path.join(root, "CLAUDE.md"),
            os.path.join(root, ".claude", "CLAUDE.md"),
            os.path.join(root, ".cursorrules"),
            os.path.join(root, ".windsurfrules"),
            os.path.join(root, ".clinerules"),
            os.path.join(root, ".github", "copilot-instructions.md"),
        ]
        rules_dir = os.path.join(root, ".agents", "rules")
        if os.path.isdir(rules_dir):
            for entry in sorted(os.listdir(rules_dir)):
                if entry.endswith(".md"):
                    candidates.append(os.path.join(rules_dir, entry))

        per_file: List[Dict[str, Any]] = []
        total_tokens = 0
        for path in candidates:
            if not os.path.isfile(path):
                continue
            text = cls._load_rule_text(path)
            tokens = count_tokens(text)
            total_tokens += tokens
            per_file.append({
                "path": os.path.relpath(path, root),
                "tokens": tokens,
                "budget_tokens": RULE_FILE_BUDGET_TOKENS,
                "budget_exceeded": tokens > RULE_FILE_BUDGET_TOKENS,
            })
        return {
            "files": len(per_file),
            "total_tokens": total_tokens,
            "budget_tokens": RULE_FILE_BUDGET_TOKENS,
            "per_file": per_file,
            "over_budget": [p for p in per_file if p["budget_exceeded"]],
        }

    @staticmethod
    def _tool_owner(tool_name: str) -> str:
        try:
            from tokensafe.burn_monitor import tool_schema_owner
            return tool_schema_owner(tool_name)
        except Exception:
            raw = str(tool_name or "")
            return raw[5:].split("__", 1)[0] if raw.startswith("mcp__") else "host"

    @staticmethod
    def _match_owner_to_server(owner: str, names: List[str]) -> Optional[str]:
        """Resolves a live tool prefix to a configured server name.

        Plugin tools carry `plugin_<dir>_<server>` as one opaque owner, so an
        exact hit is tried first and then the longest server name the owner
        ends with. A wrong guess would attribute rent to the wrong server, so
        host-native tools never match."""
        if not owner or owner == "host":
            return None
        if owner in names:
            return owner
        for name in sorted(names, key=len, reverse=True):
            if name and owner.endswith("_" + name):
                return name
        return None

    @classmethod
    def _recent_mcp_usage(cls, server_names: List[str]) -> Dict[str, Optional[str]]:
        """Last TOOL_CALL timestamp per server, read-only from the metrics ledger.

        The panel asks on every poll and the events table can hold thousands of
        rows, so the scan is capped and opens the database read-only. A server
        with no recorded call stays None: "never seen" is information, an
        invented timestamp is not."""
        result: Dict[str, Optional[str]] = {name: None for name in server_names}
        # Resolve the canonical path without `resolve_data_dir()`, whose
        # migration writes a sentinel: auditing must not mutate the data dir.
        data_dir = os.environ.get("TOKENSAFE_DATA_DIR") or os.path.join(
            os.path.expanduser("~"), ".tokensafe", "data")
        db_path = os.environ.get("TOKENSAFE_DB_PATH") or os.path.join(data_dir, "metrics.db")
        if not db_path or not os.path.isfile(db_path):
            return result
        import sqlite3
        rows: List[Tuple[Any, Any]] = []
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                rows = conn.execute(
                    "SELECT timestamp, details FROM events "
                    "WHERE event_type = 'TOOL_CALL' AND details LIKE '%mcp__%' "
                    "ORDER BY id DESC LIMIT 2000"
                ).fetchall()
            finally:
                conn.close()
        except Exception:
            return result
        for timestamp, details in rows:
            try:
                parsed = json.loads(details or "{}")
            except (TypeError, ValueError):
                continue
            tool = str((parsed or {}).get("tool") or (parsed or {}).get("name") or "")
            if "mcp__" not in tool:
                continue
            matched = cls._match_owner_to_server(cls._tool_owner(tool), server_names)
            if not matched:
                continue
            stamp = str(timestamp or "")
            if stamp and (result[matched] is None or stamp > result[matched]):
                result[matched] = stamp
        return result

    @classmethod
    def audit(cls, workspace_root: Optional[str] = None) -> Dict[str, Any]:
        """Audits all active MCP servers, skills and rules for context footprint."""
        configured = cls.get_configured_mcp_servers()
        schemas_dir = cls.get_mcp_schemas_dir()

        servers = {}
        # 1. Discover all servers from schema directories
        if os.path.isdir(schemas_dir):
            for entry in os.listdir(schemas_dir):
                entry_path = os.path.join(schemas_dir, entry)
                if not os.path.isdir(entry_path):
                    continue

                is_disabled = entry.endswith(".disabled")
                srv_name = entry[:-9] if is_disabled else entry

                # Count tool schemas. When the cached JSON exists its bytes are
                # the real schema the host sent; a per-tool constant invented
                # 25 tokens for a 4,000-byte inputSchema. The constant survives
                # only as a labelled fallback for a server with no cache.
                tool_files = [f for f in os.listdir(entry_path) if f.endswith(".json")]
                tool_count = len(tool_files)
                schema_bytes = 0
                oversized_tools = []
                for filename in tool_files:
                    try:
                        tool_bytes = os.path.getsize(os.path.join(entry_path, filename))
                    except OSError:
                        continue
                    schema_bytes += tool_bytes
                    if tool_bytes >= HOST_TOOL_SCHEMA_CAP_BYTES:
                        oversized_tools.append({
                            "tool": filename[:-5],
                            "bytes": tool_bytes,
                        })
                measured = schema_bytes > 0

                is_active = (not is_disabled) and (srv_name in configured)
                est_tokens = (schema_bytes // 4) if measured else tool_count * EST_TOKENS_PER_TOOL

                servers[srv_name] = {
                    "name": srv_name,
                    "active": is_active,
                    "disabled": is_disabled,
                    "tool_count": tool_count,
                    "est_tokens_per_turn": est_tokens,
                    "schema_bytes": schema_bytes,
                    "oversized_tools": sorted(oversized_tools, key=lambda t: -t["bytes"]),
                    "estimated": not measured,
                    "is_bloat": is_active and (tool_count >= CRITICAL_TOOL_COUNT_THRESHOLD)
                }

        # Include configured servers that might not have a schema dir cached yet
        # Skip un-namespaced aliases if their namespaced counterpart already matched a schema
        seen_plugin_suffixes = {
            s_name.split("_", 1)[1] for s_name in servers.keys() if "_" in s_name
        }
        for srv_name in configured:
            if srv_name not in servers:
                if srv_name in seen_plugin_suffixes:
                    continue
                servers[srv_name] = {
                    "name": srv_name,
                    "active": True,
                    "disabled": False,
                    "tool_count": 5,  # default estimate
                    "est_tokens_per_turn": 5 * EST_TOKENS_PER_TOOL,
                    "schema_bytes": 0,
                    # No local cache: 5 tools x 25 is a placeholder, and the
                    # panel must label it as one rather than print it as fact.
                    "estimated": True,
                    "oversized_tools": [],
                    "is_bloat": False
                }

        # 3. Which servers the host actually called recently. A server that is
        # configured but never used is the cheapest one to turn off; no ledger
        # row means None, never a made-up timestamp.
        usage = cls._recent_mcp_usage(list(servers))
        for srv_name, srv in servers.items():
            srv["used_recently"] = usage.get(srv_name)

        # 2. Count skills (follow symlinked plugins/skills with cycle protection; skip disabled plugins)
        skills_count = 0
        skills_breakdown: Dict[str, int] = {}
        disabled_plugins = cls._get_disabled_plugin_names()
        plugins_dir = os.path.abspath(cls.get_plugins_dir())
        seen_skill_dirs = set()
        for sdir in cls.get_skills_dirs(workspace_root):
            is_plugins_root = os.path.abspath(sdir) == plugins_dir
            dir_skills = 0
            for root, dirs, files in os.walk(sdir, followlinks=True):
                real_root = os.path.realpath(root)
                if real_root in seen_skill_dirs:
                    dirs[:] = []
                    continue
                seen_skill_dirs.add(real_root)
                if is_plugins_root and os.path.abspath(root) == plugins_dir:
                    dirs[:] = [d for d in dirs if d not in disabled_plugins and not d.endswith(".disabled")]
                else:
                    dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "__pycache__", ".venv", "venv") and not d.endswith(".disabled")]
                if "SKILL.md" in files:
                    skills_count += 1
                    dir_skills += 1
            if dir_skills > 0:
                skills_breakdown[sdir] = dir_skills

        # Detect config & schema hygiene issues fixable via `tokensafe doctor --fix`
        config_issues: List[Dict[str, str]] = []
        for p in cls.get_config_paths():
            if p.endswith(".toml") and os.path.isfile(p):
                try:
                    with open(p, "rb") as f:
                        raw = f.read()
                    _, parse_err = _parse_codex_toml_servers(raw)
                    if parse_err:
                        config_issues.append({
                            "type": "CORRUPTED_CODEX_TOML",
                            "path": p,
                            "description": f"Invalid TOML syntax in {os.path.basename(p)} ({parse_err[:80]})"
                        })
                    else:
                        from tokensafe.installer import AgentInstaller
                        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                        if AgentInstaller._dedupe_codex_tables(text) != text:
                            config_issues.append({
                                "type": "CORRUPTED_CODEX_TOML",
                                "path": p,
                                "description": (f"Duplicate table in {os.path.basename(p)} "
                                                "([model_providers.tokensafe] or [mcp_servers.tokensafe] declared twice)")
                            })
                except Exception as _ts_exc:
                    _ts_record_swallowed('environment_auditor', _ts_exc)
        # Surface when TokenSafe itself is in disabledMcpServers in an active host config
        _disabled_tokensafe_paths = []
        for p in cls.get_config_paths():
            if not os.path.isfile(p) or p.endswith(".toml"):
                continue
            try:
                _act, _dis = cls.read_host_servers(p)
                if "tokensafe" in _dis and "tokensafe" not in _act:
                    _disabled_tokensafe_paths.append(p)
            except Exception as _ts_exc:
                _ts_record_swallowed('environment_auditor', _ts_exc)
        if _disabled_tokensafe_paths:
            for dp in _disabled_tokensafe_paths:
                config_issues.append({
                    "type": "MCP_SERVER_DISABLED",
                    "path": dp,
                    "description": "TokenSafe MCP server is disabled under disabledMcpServers in host config (all TokenSafe MCP tools are unavailable)",
                })
            ts_entry = servers.get("tokensafe")
            if isinstance(ts_entry, dict):
                ts_entry["active"] = False
                ts_entry["disabled"] = True
                ts_entry["disabled_in_host"] = True
                ts_entry["is_bloat"] = False

        # Secret hygiene audit of host MCP/permission configs (NEVER emits secret values)
        config_issues.extend(cls._audit_config_secrets())

        if os.path.isdir(schemas_dir):
            if os.path.isdir(os.path.join(schemas_dir, "tokensafe_tokensafe")) and os.path.isdir(os.path.join(schemas_dir, "tokensafe_tokensafe-mcp")):
                config_issues.append({
                    "type": "STALE_MCP_SCHEMA",
                    "path": os.path.join(schemas_dir, "tokensafe_tokensafe-mcp"),
                    "description": "Legacy schema directory tokensafe_tokensafe-mcp duplicates tokensafe_tokensafe"
                })

        # A schema at or above the host cap may be dropped from the tool list
        # entirely (2026-12-13: apply_edits, session_context and run_helper were
        # uncallable while the server stayed healthy). Name the tools, not just
        # the byte total: the model cannot call what the host never registered.
        # One issue per server, top three by size: a server with fifty fat
        # schemas must not bury the rest of the report.
        oversized_tool_schemas: List[Dict[str, Any]] = []
        for srv_name, srv in servers.items():
            oversized = srv.get("oversized_tools") or []
            if not oversized or not srv.get("active"):
                continue
            for item in oversized:
                oversized_tool_schemas.append({"server": srv_name, **item})
            named = ", ".join(f"{i['tool']} ({i['bytes']:,} B)" for i in oversized[:3])
            more = len(oversized) - min(3, len(oversized))
            config_issues.append({
                "type": "TOOL_SCHEMA_OVER_HOST_CAP",
                "path": os.path.join(schemas_dir, srv_name),
                "description": (
                    f"{srv_name}: {len(oversized)} tool schema(s) at or above the ~"
                    f"{HOST_TOOL_SCHEMA_CAP_BYTES:,} B host cap, so the host may never "
                    f"register them: {named}" + (f" and {more} more" if more > 0 else "")
                    + _schema_cap_remedy(srv_name)
                ),
            })

        plugin_issues = cls._audit_antigravity_plugin(configured)
        config_issues.extend(plugin_issues)
        config_issues.extend(cls.audit_wiring())
        config_issues.extend(cls.audit_hook_manifests())
        config_issues.extend(cls.audit_stale_rules(workspace_root))
        if any(pi.get("type") in ("WINDOWS_PLUGIN_SYMLINK", "WINDOWS_UNRUNNABLE_PLUGIN_MCP") for pi in plugin_issues):
            # A user-level fallback entry can be the working MCP path: only
            # mark the server broken when no runnable USER-LEVEL entry exists.
            # (configured also contains the broken plugin-declared entry.)
            if not cls._user_level_tokensafe_runnable():
                for srv_key in ("tokensafe", "tokensafe_tokensafe"):
                    if srv_key in servers:
                        servers[srv_key]["active"] = False
                        servers[srv_key]["unrunnable"] = True

        # 3. Rule files (rules.md limits)
        rules = cls.audit_rules(workspace_root)

        # 4. Ghost Tokens audit
        ghost_tokens = cls.audit_ghost_tokens(workspace_root)

        total_mcp_tools = sum(s["tool_count"] for s in servers.values() if s["active"])
        total_mcp_tokens = sum(s["est_tokens_per_turn"] for s in servers.values() if s["active"])
        total_skills_tokens = skills_count * EST_TOKENS_PER_SKILL
        total_static_tokens = total_mcp_tokens + total_skills_tokens

        bloated_servers = [s for s in servers.values() if s["is_bloat"]]

        treesitter_info: Dict[str, Any] = {"available": False, "active": 0, "total": 0, "missing": []}
        try:
            from tokensafe.treesitter_backend import TreeSitterBackend
            ts_status = TreeSitterBackend.check_all_languages()
            ok_cnt = sum(1 for v in ts_status.values() if v)
            tot_cnt = len(ts_status)
            missing = [k for k, v in ts_status.items() if not v]
            treesitter_info = {
                "available": TreeSitterBackend.is_available(),
                "active": ok_cnt,
                "total": tot_cnt,
                "all_ok": ok_cnt == tot_cnt and tot_cnt > 0,
                "missing": missing,
            }
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)

        return {
            "servers": servers,
            "total_active_servers": len([s for s in servers.values() if s["active"]]),
            "total_tools": total_mcp_tools,
            "total_skills": skills_count,
            "skills_breakdown": skills_breakdown,
            "mcp_tokens_per_turn": total_mcp_tokens,
            "skills_tokens_per_turn": total_skills_tokens,
            "total_static_tokens_per_turn": total_static_tokens,
            "bloated_servers": bloated_servers,
            "oversized_tool_schemas": oversized_tool_schemas,
            "host_tool_schema_cap_bytes": HOST_TOOL_SCHEMA_CAP_BYTES,
            "has_critical_bloat": len(bloated_servers) > 0,
            "config_issues": config_issues,
            "rules": rules,
            "always_on_files": cls.audit_always_on_files(workspace_root),
            "ghost_tokens": ghost_tokens,
            "treesitter": treesitter_info,
        }

    @classmethod
    def audit_ghost_tokens(cls, workspace_root: Optional[str] = None) -> Dict[str, Any]:
        """
        Audits the workspace and configuration for 'Ghost Tokens':
        1. Multi-IDE duplicate rule files (e.g. both CLAUDE.md and .cursorrules / AGENTS.md repeating rules).
        2. Commented-out dead code blocks in rule files (HTML comments, hash comments).
        3. Stale or orphaned agent instruction files.
        4. Oversized prompt config files (>2,500 tokens).
        """
        root = workspace_root or os.getcwd()
        # The home directory is not a project: ~/.claude/CLAUDE.md there is the
        # agent-GLOBAL instruction file, never a cross-IDE duplicate to fold.
        if _is_home_dir(root):
            return {
                "ghost_tokens_per_turn": 0,
                "ghost_files": [],
                "total_rule_files": 0,
                "has_ghost_tokens": False,
                "skipped": "home directory is not a project root",
            }

        rule_candidates = [
            ("AGENTS.md", os.path.join(root, "AGENTS.md"), "Universal"),
            ("GEMINI.md", os.path.join(root, "GEMINI.md"), "Gemini CLI"),
            ("CLAUDE.md", os.path.join(root, "CLAUDE.md"), "Claude Code"),
            (".claude/CLAUDE.md", os.path.join(root, ".claude", "CLAUDE.md"), "Claude Code"),
            (".cursorrules", os.path.join(root, ".cursorrules"), "Cursor"),
            (".windsurfrules", os.path.join(root, ".windsurfrules"), "Windsurf"),
            (".clinerules", os.path.join(root, ".clinerules"), "Cline"),
            (".github/copilot-instructions.md", os.path.join(root, ".github", "copilot-instructions.md"), "Copilot"),
        ]

        found_rules = []
        for name, path, agent_type in rule_candidates:
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        content = f.read()
                    toks = count_tokens(content)
                    found_rules.append({
                        "name": name,
                        "path": path,
                        "rel_path": os.path.relpath(path, root),
                        "agent": agent_type,
                        "tokens": toks,
                        "content": content
                    })
                except Exception as _ts_exc:
                    _ts_record_swallowed('environment_auditor', _ts_exc)

        ghost_files = []
        ghost_tokens = 0

        # Check for multi-IDE redundant rule files
        if len(found_rules) >= 2:
            canonical = next((r for r in found_rules if r["name"] in ("AGENTS.md", "CLAUDE.md")), found_rules[0])
            for r in found_rules:
                if r != canonical:
                    if (
                        r["tokens"] <= POINTER_RULE_MAX_TOKENS
                        and "agents.md" in r["content"].lower()
                    ):
                        continue
                    ghost_files.append({
                        "file": r["rel_path"],
                        "type": "DUPLICATE_CROSS_IDE_RULE",
                        "tokens": r["tokens"],
                        "description": f"Redundant across IDEs ({r['agent']} vs {canonical['name']})"
                    })
                    ghost_tokens += r["tokens"]

        # Check for dead commented-out rule blocks
        comment_re = re.compile(r"<!--[\s\S]*?-->|^(?:#\s*.*\n){4,}", re.MULTILINE)
        for r in found_rules:
            dead_matches = comment_re.findall(r["content"])
            dead_chars = sum(len(m) for m in dead_matches)
            if dead_chars > 300:
                dead_toks = count_tokens("".join(dead_matches))
                ghost_files.append({
                    "file": r["rel_path"],
                    "type": "DEAD_COMMENT_BLOCKS",
                    "tokens": dead_toks,
                    "description": f"Commented-out inactive rule text in {r['rel_path']} (~{dead_toks} tokens)"
                })
                ghost_tokens += dead_toks

        # Check for oversized config files (>2,500 tokens)
        for cfg in ["package.json", "pyproject.toml", "Cargo.toml", "tsconfig.json"]:
            cfg_path = os.path.join(root, cfg)
            if os.path.isfile(cfg_path):
                try:
                    with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
                        cfg_content = f.read()
                    cfg_tokens = count_tokens(cfg_content)
                    if cfg_tokens > 2500:
                        ghost_files.append({
                            "file": cfg,
                            "type": "OVERSIZED_CONFIG",
                            "tokens": cfg_tokens,
                            "description": f"Heavy config file ({cfg_tokens:,} tokens) loaded repeatedly"
                        })
                except Exception as _ts_exc:
                    _ts_record_swallowed('environment_auditor', _ts_exc)

        return {
            "ghost_tokens_per_turn": ghost_tokens,
            "ghost_files": ghost_files,
            "total_rule_files": len(found_rules),
            "has_ghost_tokens": len(ghost_files) > 0
        }

    @classmethod
    def get_bloat_warning(cls, workspace_root: Optional[str] = None) -> Optional[str]:
        """Returns a formatted warning string if critical context bloat or
        rule-file overruns are detected."""
        report = cls.audit(workspace_root)
        parts: List[str] = []

        if report["has_critical_bloat"]:
            bloated = report["bloated_servers"]
            names = ", ".join([f"`{b['name']}` ({b['tool_count']} tools, ~{b['est_tokens_per_turn']:,} tokens/turn)" for b in bloated])
            parts.append(
                f"Heavy MCP server detected: {names}. "
                f"Static context overhead per turn: **~{report['total_static_tokens_per_turn']:,} tokens**. "
                f"Disable unused servers via `tokensafe mcp disable <name>`."
            )

        rules = report.get("rules") or {}
        if rules.get("budget_exceeded"):
            parts.append(
                f"Always-on rule files total ~{rules['total_tokens']:,} tokens — over the "
                f"{RULES_BUDGET_TOKENS:,}-token rules budget; over-budget rules degrade to file-path pointers. "
                f"Trim AGENTS.md / .agents/rules/*.md."
            )
        for v in rules.get("violations", []):
            parts.append(
                f"Rule file `{v['path']}` is {v['effective_bytes']:,} bytes after @[label](path) expansion — "
                f"over the {RULE_FILE_LIMIT_BYTES:,}-byte per-file cap; it will be truncated."
            )

        always = report.get("always_on_files") or {}
        for item in always.get("over_budget", []):
            parts.append(
                f"Always-on file `{item['path']}` is ~{item['tokens']:,} tokens — over the "
                f"{RULE_FILE_BUDGET_TOKENS:,}-token per-file budget; trim it or move task-specific notes into skills."
            )

        if not parts:
            return None
        return "⚠️ **TokenSafe Bloat Alert**: " + " ".join(parts)

    @classmethod
    def _target_config_files(cls, host: str) -> List[Dict[str, str]]:
        """Existing config files in scope, labelled with their host.

        `get_config_paths` (not `get_config_files`) supplies the paths so a
        caller that narrows discovery — tests, doctor — keeps control. An empty
        `host` means every host, which is exactly what the legacy CLI command
        expressed; a named host that matches nothing is an error, because
        silently editing a different file is worse than failing."""
        labels = {
            os.path.normcase(os.path.abspath(entry["path"])): entry["host"]
            for entry in cls.get_config_files()
        }
        wanted = (host or "").strip()

        def _norm(value: str) -> str:
            return "".join(ch for ch in value.lower() if ch.isalnum())

        # A CLI user types `--host codex`, not the display label "Codex CLI".
        # Aliases are exact so "claude" can never fan out to Desktop as well.
        aliases = {
            "claude": "claudecode",
            "claudecode": "claudecode",
            "desktop": "claudedesktop",
            "claudedesktop": "claudedesktop",
            "codex": "codexcli",
            "codexcli": "codexcli",
            "gemini": "geminicli",
            "geminicli": "geminicli",
            "kimi": "kimicode",
            "kimicode": "kimicode",
            "project": "projectmcpjson",
            "mcpjson": "projectmcpjson",
        }
        wanted_norm = aliases.get(_norm(wanted), _norm(wanted))

        def _matches(label: str) -> bool:
            label_norm = _norm(label)
            if label_norm == wanted_norm:
                return True
            # The Antigravity pair (current + legacy path) is one product.
            return wanted_norm == "antigravity" and label_norm.startswith("antigravity")

        targets: List[Dict[str, str]] = []
        for path in cls.get_config_paths():
            if not os.path.isfile(path):
                continue
            label = labels.get(os.path.normcase(os.path.abspath(path)), os.path.basename(path))
            if wanted and not _matches(label):
                continue
            targets.append({"host": label, "path": path})
        if wanted and not targets:
            raise ValueError(f"unknown host: {wanted}")
        return targets

    @classmethod
    def _json_disable_servers(cls, data: Dict[str, Any], server_name: str) -> bool:
        changed = False
        for servers, disabled_key, parent in cls._json_scopes(data):
            if server_name not in servers:
                continue
            stored = parent.get(disabled_key)
            if not isinstance(stored, dict):
                stored = {}
                parent[disabled_key] = stored
            stored[server_name] = servers.pop(server_name)
            changed = True
        return changed

    @classmethod
    def _json_enable_servers(cls, data: Dict[str, Any], server_name: str) -> bool:
        scopes = cls._json_scopes(data)
        if not scopes and isinstance(data.get("disabledMcpServers"), dict):
            # A config that only ever carried the disabled map (a host that
            # started empty): recreate the normal root container.
            data["mcpServers"] = {}
            scopes = cls._json_scopes(data)
        changed = False
        for servers, disabled_key, parent in scopes:
            stored = parent.get(disabled_key)
            if not isinstance(stored, dict) or server_name not in stored:
                continue
            servers[server_name] = stored.pop(server_name)
            if not stored:
                parent.pop(disabled_key, None)
            changed = True
        return changed

    @classmethod
    def _server_schema_tokens(cls, server_name: str) -> int:
        """Best local estimate of one server's per-turn schema rent."""
        schemas_dir = cls.get_mcp_schemas_dir()
        for base in (server_name, f"{server_name}.disabled"):
            path = os.path.join(schemas_dir, base)
            if not os.path.isdir(path):
                continue
            try:
                names = [n for n in os.listdir(path) if n.endswith(".json")]
            except OSError:
                names = []
            total = 0
            for name in names:
                try:
                    total += os.path.getsize(os.path.join(path, name))
                except OSError:
                    continue
            if total:
                return total // 4
            if names:
                return len(names) * EST_TOKENS_PER_TOOL
        return 5 * EST_TOKENS_PER_TOOL

    @classmethod
    def disable_mcp(cls, server_name: str, host: str = "") -> Dict[str, Any]:
        """Removes one server from its host config(s), reversibly.

        `host` scopes the edit to one config file; the empty default means all
        hosts and keeps `tokensafe mcp disable <name>` working. JSON keeps the
        definition in the host's disabled map, TOML comments the table out
        line-for-line, and both go through the installer's backup + atomic
        write so a host never reloads a half-written config. A second call on
        an already-disabled server writes nothing.
        """
        server_name = server_name.strip()
        schemas_dir = cls.get_mcp_schemas_dir()
        from tokensafe.installer import AgentInstaller

        targets = cls._target_config_files(host)
        changed_hosts: List[str] = []
        backups: Dict[str, str] = {}
        for target in targets:
            path = target["path"]
            try:
                if toml_mcp.is_toml_path(path):
                    text = toml_mcp.read_text(path)
                    updated = toml_mcp.disable_server_text(text, server_name)
                    if updated == text:
                        continue
                    AgentInstaller._backup_config(path)
                    AgentInstaller._atomic_write_text(path, updated)
                else:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict) or not cls._json_disable_servers(data, server_name):
                        continue
                    AgentInstaller._backup_config(path)
                    AgentInstaller._atomic_write_json(path, data)
            except (OSError, ValueError):
                continue
            changed_hosts.append(target["host"])
            backup = f"{path}.backup"
            if os.path.isfile(backup):
                backups[target["host"]] = backup

        # 2. Rename the cached schema directory so a stale cache is not read back.
        active_dir = os.path.join(schemas_dir, server_name)
        disabled_dir = os.path.join(schemas_dir, f"{server_name}.disabled")
        renamed = False
        if os.path.isdir(active_dir):
            try:
                os.rename(active_dir, disabled_dir)
                renamed = True
            except OSError:
                pass

        success = bool(changed_hosts) or renamed
        before = cls._server_schema_tokens(server_name)
        return {
            "success": success,
            "server_name": server_name,
            "config_updated": bool(changed_hosts),
            "directory_renamed": renamed,
            "host": host,
            "hosts": changed_hosts,
            "backup_path": next(iter(backups.values()), "") if backups else "",
            "backups": backups,
            "before": before,
            "after": 0 if success else before,
        }

    @classmethod
    def enable_mcp(cls, server_name: str, host: str = "") -> Dict[str, Any]:
        """Restores a previously disabled server in the same host(s)."""
        server_name = server_name.strip()
        schemas_dir = cls.get_mcp_schemas_dir()
        from tokensafe.installer import AgentInstaller

        targets = cls._target_config_files(host)
        changed_hosts: List[str] = []
        backups: Dict[str, str] = {}
        for target in targets:
            path = target["path"]
            try:
                if toml_mcp.is_toml_path(path):
                    text = toml_mcp.read_text(path)
                    updated = toml_mcp.enable_server_text(text, server_name)
                    if updated == text:
                        continue
                    AgentInstaller._backup_config(path)
                    AgentInstaller._atomic_write_text(path, updated)
                else:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict) or not cls._json_enable_servers(data, server_name):
                        continue
                    AgentInstaller._backup_config(path)
                    AgentInstaller._atomic_write_json(path, data)
            except (OSError, ValueError):
                continue
            changed_hosts.append(target["host"])
            backup = f"{path}.backup"
            if os.path.isfile(backup):
                backups[target["host"]] = backup

        # 2. Rename the schema directory back.
        disabled_dir = os.path.join(schemas_dir, f"{server_name}.disabled")
        active_dir = os.path.join(schemas_dir, server_name)
        renamed = False
        if os.path.isdir(disabled_dir):
            try:
                os.rename(disabled_dir, active_dir)
                renamed = True
            except OSError:
                pass

        success = bool(changed_hosts) or renamed
        after = cls._server_schema_tokens(server_name)
        return {
            "success": success,
            "server_name": server_name,
            "config_updated": bool(changed_hosts),
            "directory_renamed": renamed,
            "host": host,
            "hosts": changed_hosts,
            "backup_path": next(iter(backups.values()), "") if backups else "",
            "backups": backups,
            "before": 0 if success else after,
            "after": after,
        }

    @classmethod
    def _audit_antigravity_plugin(cls, configured: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
        """Detects unrunnable Windows plugin manifests (symlink / sh / python3) or disabled plugin."""
        issues: List[Dict[str, str]] = []
        plugins_dir = cls.get_plugins_dir()
        plugin_dir = os.path.join(plugins_dir, "tokensafe")
        if not os.path.lexists(plugin_dir):
            return issues

        is_link = os.path.islink(plugin_dir)
        isjunction = getattr(os.path, "isjunction", None)
        if not is_link and isjunction:
            try:
                is_link = bool(isjunction(plugin_dir))
            except OSError:
                is_link = False

        if os.name == "nt":
            if is_link:
                issues.append({
                    "type": "WINDOWS_PLUGIN_SYMLINK",
                    "path": plugin_dir,
                    "description": "Antigravity tokensafe plugin is a symlink/junction on Windows; POSIX sh/python3 manifests cannot start",
                })
            mcp_cfg = os.path.join(plugin_dir, "mcp_config.json")
            if os.path.isfile(mcp_cfg):
                try:
                    with open(mcp_cfg, "r", encoding="utf-8") as f:
                        mcp_data = json.load(f)
                    srv = ((mcp_data.get("mcpServers") or {}).get("tokensafe") or {})
                    cmd = str(srv.get("command") or "")
                    args = srv.get("args") if isinstance(srv.get("args"), list) else []
                    first_arg = str(args[0]) if args else ""
                    if cmd in ("sh", "python3", "python") or not first_arg or (cmd != "node" and not os.path.isfile(first_arg)):
                        issues.append({
                            "type": "WINDOWS_UNRUNNABLE_PLUGIN_MCP",
                            "path": mcp_cfg,
                            "description": f"Antigravity tokensafe plugin mcp_config.json uses '{cmd or 'empty'}' or missing script on Windows",
                        })
                except Exception as _ts_exc:
                    _ts_record_swallowed('environment_auditor', _ts_exc)
            hooks_cfg = os.path.join(plugin_dir, "hooks.json")
            if os.path.isfile(hooks_cfg):
                try:
                    with open(hooks_cfg, "r", encoding="utf-8") as f:
                        hooks_data = json.load(f)
                    bad_hook = False

                    def _scan_hooks(node: Any) -> None:
                        nonlocal bad_hook
                        if bad_hook:
                            return
                        if isinstance(node, dict):
                            cmd = node.get("command")
                            if isinstance(cmd, str) and cmd.strip():
                                stripped = cmd.strip()
                                try:
                                    parts = [p.strip('"') for p in shlex.split(stripped, posix=False)]
                                except ValueError:
                                    parts = stripped.split()
                                head = parts[0].lower() if parts else ""
                                arg1 = parts[1].replace("\\", "/") if len(parts) > 1 else ""
                                if head in ("python3", "python") or (arg1 and not os.path.isabs(arg1) and arg1.startswith("hooks/")):
                                    bad_hook = True
                                    return
                            for v in node.values():
                                _scan_hooks(v)
                        elif isinstance(node, list):
                            for v in node:
                                _scan_hooks(v)

                    _scan_hooks(hooks_data)
                    if bad_hook:
                        issues.append({
                            "type": "WINDOWS_UNRUNNABLE_PLUGIN_HOOKS",
                            "path": hooks_cfg,
                            "description": "Antigravity tokensafe plugin hooks.json uses bare python3 or relative hook paths on Windows",
                        })
                except Exception as _ts_exc:
                    _ts_record_swallowed('environment_auditor', _ts_exc)

        # POSIX default: the plugin ships hooks/skills only. A plugin-declared
        # MCP server is mounted by Antigravity as `<plugin>_<server>` =
        # `tokensafe_tokensafe` — the double prefix the model then calls as
        # `mcp_tokensafe_tokensafe_*`. TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP=1 opts
        # back into that legacy layout.
        if os.name != "nt" and os.environ.get("TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP", "").strip() != "1":
            plugin_mcp_cfg = os.path.join(plugin_dir, "mcp_config.json")
            if os.path.isfile(plugin_mcp_cfg):
                issues.append({
                    "type": "ANTIGRAVITY_DOUBLE_PREFIX_MCP",
                    "path": plugin_mcp_cfg,
                    "description": (
                        "Antigravity plugin 'tokensafe' also declares MCP server 'tokensafe', so the "
                        "host mounts it as tokensafe_tokensafe (mcp_tokensafe_tokensafe_*); "
                        "`tokensafe doctor --fix` removes the plugin manifest and keeps the "
                        "single user-level 'tokensafe' server"
                    ),
                })

        # A renamed bundled skill can survive an upgrade inside the plugin copy
        # (`token-optimizer` -> `tokensafe-context` in 5.11): Antigravity loads
        # every SKILL.md under skills/, so the model kept reading the old one.
        try:
            from tokensafe.install._shared import LEGACY_SKILL_NAMES
        except Exception:
            LEGACY_SKILL_NAMES = ()
        for legacy_name in LEGACY_SKILL_NAMES:
            legacy_dir = os.path.join(plugin_dir, "skills", legacy_name)
            if os.path.isdir(legacy_dir) or os.path.islink(legacy_dir):
                issues.append({
                    "type": "LEGACY_BUNDLED_SKILL",
                    "path": legacy_dir,
                    "description": (
                        f"Stale legacy skill '{legacy_name}' is still installed in the "
                        "Antigravity plugin; `tokensafe doctor --fix` removes it"
                    ),
                })

        disabled = cls._get_disabled_plugin_names()
        if "tokensafe" in disabled:
            gemini_md = os.path.join(os.path.expanduser("~"), ".gemini", "GEMINI.md")
            has_rule = False
            if os.path.isfile(gemini_md):
                try:
                    with open(gemini_md, "r", encoding="utf-8", errors="replace") as f:
                        has_rule = "<!-- tokensafe -->" in f.read()
                except OSError:
                    has_rule = False
            cfg_map = configured if configured is not None else cls.get_configured_mcp_servers()
            if has_rule and "tokensafe" not in cfg_map:
                issues.append({
                    "type": "DISABLED_ANTIGRAVITY_PLUGIN",
                    "path": cls.get_enable_state_path(),
                    "description": "Antigravity tokensafe plugin is disabled while GEMINI.md references TokenSafe",
                })
        return issues

    @staticmethod
    def _stable_root_path() -> str:
        """Real path of ~/.tokensafe/current when it is our stable link."""
        link = os.path.join(os.path.expanduser("~"), ".tokensafe", "current")
        try:
            if os.path.islink(link):
                return os.path.realpath(link)
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)
        return ""

    @staticmethod
    def _package_version(root: str) -> str:
        """Version of an installed package root, or "" when unreadable."""
        try:
            with open(os.path.join(root, "package.json"), "r", encoding="utf-8") as handle:
                return str(json.load(handle).get("version") or "")
        except Exception:
            return ""

    @classmethod
    def _stale_mcp_issues(cls, records: List[Dict[str, Any]], current_version: str,
                          expected_root: str, stable_root: str) -> List[Dict[str, str]]:
        """Classify running servers against both the CLI root and the host link.

        A server is current when its version matches and its package root is either
        the CLI that runs this audit or the stable link the host actually launches.
        Comparing only with the CLI root flagged identical /usr/local + nvm trees
        as stale and recommended a restart that changed nothing."""
        issues: List[Dict[str, str]] = []
        valid_roots = set()
        for root in (expected_root, stable_root):
            if not root:
                continue
            try:
                valid_roots.add(os.path.normcase(os.path.realpath(root)))
            except Exception:
                valid_roots.add(os.path.normcase(str(root)))
        for record in records or []:
            version = str(record.get("version") or "")
            reason = str(record.get("reason") or "")
            package_root = str(record.get("package_root") or "")
            try:
                root_key = os.path.normcase(os.path.realpath(package_root)) if package_root else ""
            except Exception:
                root_key = os.path.normcase(package_root)
            if version and current_version and version == current_version and root_key in valid_roots:
                continue
            if not reason and version and current_version and version == current_version and root_key:
                reason = "path"
            if not (version or reason):
                continue
            if reason == "unregistered":
                description = (
                    "running TokenSafe MCP server is not registered with this install; "
                    "restart the host, or run `tokensafe repair --restart-mcp` and then restart the host"
                )
            elif reason == "path":
                description = (
                    f"running MCP server is v{version or '?'} from '{package_root or 'unknown'}', "
                    f"but the host link/CLI root is '{stable_root or expected_root}'; "
                    "restart the host, or run `tokensafe repair --restart-mcp` and then restart the host"
                )
            elif version and current_version and version != current_version:
                description = (
                    f"running MCP server is v{version}, installed v{current_version}; "
                    "restart the host, or run `tokensafe repair --restart-mcp` and then restart the host"
                )
            else:
                continue
            issues.append({
                "type": "STALE_MCP_SERVER",
                "path": f"pid {record.get('pid')}",
                "description": description,
            })
        return issues

    @classmethod
    def audit_mcp_script_paths(cls, current_version: str) -> List[Dict[str, str]]:
        """Host configs whose `tokensafe` server starts a missing or other-version script.

        A config written by an install under another Node version keeps that
        path: the host then runs the old engine, or none at all."""
        issues: List[Dict[str, str]] = []
        for path in cls.get_config_paths():
            try:
                with open(path, "r", encoding="utf-8-sig") as handle:
                    data = json.load(handle)
                args = data["mcpServers"]["tokensafe"]["args"]
                script = next(str(a) for a in args if str(a).replace("\\", "/").endswith("/mcp_server.py"))
            except (OSError, ValueError, KeyError, TypeError, StopIteration):
                continue
            if not os.path.isfile(script):
                problem = f"starts a missing script: {script}"
            else:
                version = cls._package_version(os.path.dirname(os.path.dirname(script)))
                if not version or not current_version or version == current_version:
                    continue
                problem = f"starts v{version} ({script}), installed v{current_version}"
            issues.append({
                "type": "STALE_MCP_PATH",
                "path": path,
                "description": f"the tokensafe server in {path} {problem}; run `tokensafe repair`",
            })
        return issues

    @classmethod
    def audit_hook_manifests(cls) -> List[Dict[str, str]]:
        """Hook files the host parses as a whole or drops as a whole.

        Antigravity rejects an entire hooks file on the first malformed entry,
        so one plugin with the wrong nesting silently disables every other
        plugin's hooks (2026-12-13: `invalid hook "iai-pme": PreInvocation[0]:
        command hook must specify 'command'`, after which TokenSafe's own
        PreInvocation never ran). Nothing here executes a hook: only the shape
        the host validates is checked.
        """
        issues: List[Dict[str, str]] = []
        flat_events = ("SessionStart", "PreInvocation", "UserPromptSubmit", "Stop")
        tool_events = ("PreToolUse", "PostToolUse", "PreCompact", "PostCompact")
        home = os.path.expanduser("~")
        candidates = [
            os.path.join(home, ".gemini", "config", "hooks.json"),
            os.path.join(home, ".gemini", "config", "plugins", "tokensafe", "hooks.json"),
            os.path.join(home, ".cursor", "hooks.json"),
        ]
        for path in candidates:
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError) as exc:
                issues.append({
                    "type": "INVALID_HOOKS_MANIFEST",
                    "path": path,
                    "description": f"{path} is not valid JSON ({exc}); the host ignores every hook in it",
                })
                continue
            if not isinstance(data, dict):
                continue
            for hook_name, spec in data.items():
                if not isinstance(spec, dict):
                    continue
                for event, entries in spec.items():
                    if event not in flat_events + tool_events or not isinstance(entries, list):
                        continue
                    for index, entry in enumerate(entries):
                        if not isinstance(entry, dict):
                            continue
                        problem = ""
                        if event in flat_events:
                            if "hooks" in entry:
                                problem = "a flat event must not nest `hooks`"
                            elif entry.get("type", "command") != "command":
                                problem = "unsupported hook type"
                            elif not entry.get("command"):
                                problem = "command hook must specify 'command'"
                        else:
                            nested = entry.get("hooks")
                            if not isinstance(nested, list):
                                problem = "a tool event needs `matcher` + `hooks`"
                            else:
                                for hook in nested:
                                    if not isinstance(hook, dict) or not hook.get("command"):
                                        problem = "nested command hook must specify 'command'"
                                        break
                        if problem:
                            issues.append({
                                "type": "INVALID_HOOKS_MANIFEST",
                                "path": path,
                                "description": (
                                    f"{path}: hook '{hook_name}' {event}[{index}]: {problem}. "
                                    "The host drops the whole file, so no hook in it runs"
                                ),
                            })
        return issues

    @classmethod
    def audit_wiring(cls) -> List[Dict[str, str]]:
        """Stale running MCP servers and persisted wiring failures."""
        issues: List[Dict[str, str]] = []
        try:
            from tokensafe.version_checker import CURRENT_VERSION
        except Exception:
            CURRENT_VERSION = ""
        try:
            from tokensafe import mcp_status
            expected_root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
            stable_root = cls._stable_root_path()
            try:
                records = mcp_status.stale_servers(
                    CURRENT_VERSION, expected_root, include_unregistered=True
                )
            except Exception:
                records = mcp_status.list_servers()
            issues.extend(cls._stale_mcp_issues(
                records, CURRENT_VERSION, expected_root, stable_root
            ))
            # A same-version duplicate is harmless; report a split only when the
            # host link actually points at a different engine version.
            if stable_root:
                try:
                    target_version = cls._package_version(stable_root)
                    same_root = (
                        os.path.normcase(os.path.realpath(stable_root))
                        == os.path.normcase(os.path.realpath(expected_root))
                    )
                    if (target_version and CURRENT_VERSION
                            and target_version != CURRENT_VERSION and not same_root):
                        issues.append({
                            "type": "SPLIT_INSTALL",
                            "path": os.path.join(os.path.expanduser("~"), ".tokensafe", "current"),
                            "description": (
                                f"~/.tokensafe/current -> {stable_root} (v{target_version}), "
                                f"but this CLI is v{CURRENT_VERSION} at {expected_root}; "
                                "repair repoints the host link"
                            ),
                        })
                except Exception as _ts_exc:
                    _ts_record_swallowed('environment_auditor', _ts_exc)
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)
        issues.extend(cls.audit_mcp_script_paths(CURRENT_VERSION))
        try:
            from tokensafe.wiring_state import read_wiring_state
            state = read_wiring_state()
            for key, message in (state.get("failures") or {}).items():
                issues.append({"type": "BROKEN_WIRING", "path": str(key), "description": str(message)})
            for key, host in (state.get("hosts") or {}).items():
                if isinstance(host, dict) and host.get("partial"):
                    issues.append({"type": "PARTIAL_WIRING", "path": str(key),
                                   "description": str(host.get("message", ""))})
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)
        if os.name == "nt":
            try:
                from tokensafe import install_hygiene
                installs = install_hygiene.find_installs()
                versions = {item.get("version") for item in installs if item.get("version")}
                if len(installs) > 1 and len(versions) > 1:
                    issues.append({
                        "type": "DUPLICATE_TOKENSAFE_INSTALLS",
                        "path": "; ".join(item["path"] for item in installs),
                        "description": (
                            "multiple tokensafe launchers with different versions; run "
                            "`tokensafe repair` from the .exe (it moves that bin to the front "
                            "of PATH) or `tokensafe repair --dedupe --yes` to remove the others"
                        ),
                    })
                downloads = install_hygiene.scan_setup_downloads()
                older = [item for item in downloads if item["stale"]]
                # A plain alias without a version cannot be classified; a
                # browser duplicate ("TokenSafe-Setup (1).exe") means at least
                # one earlier download is still around, so it is worth a look.
                duplicates = [
                    item for item in downloads
                    if item["stale"] is None and " (" in os.path.basename(item["path"])
                ]
                flagged = older + duplicates
                if flagged:
                    details = []
                    if older:
                        details.append(
                            "older than this engine: " + ", ".join(
                                f"{os.path.basename(item['path'])} (v{item['version']})"
                                for item in older
                            )
                        )
                    if duplicates:
                        details.append(
                            "version unknown (Properties > Details): " + ", ".join(
                                os.path.basename(item["path"]) for item in duplicates
                            )
                        )
                    issues.append({
                        "type": "STALE_SETUP_DOWNLOADS",
                        "path": "; ".join(item["path"] for item in flagged),
                        "description": (
                            "stale TokenSafe Setup files in Downloads - " + "; ".join(details) +
                            ". A stale Setup reuses the AppId and overwrites the installed tree "
                            "(ignoreversion), so delete it; the updater downloads to %TEMP%"
                        ),
                    })
            except Exception as _ts_exc:
                _ts_record_swallowed('environment_auditor', _ts_exc)
        try:
            home = os.path.expanduser("~")
            zcode_cfg = os.path.join(home, ".zcode", "cli", "config.json")
            zcode_plugin = os.path.join(home, ".zcode", "cli", "plugins", "tokensafe", "mcp_config.json")
            if os.path.isfile(zcode_cfg) and os.path.isfile(zcode_plugin):
                with open(zcode_cfg, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                servers = ((data.get("mcp") or {}).get("servers") or {})
                if isinstance(servers, dict) and "tokensafe" in servers:
                    issues.append({
                        "type": "DUPLICATE_ZCODE_MCP",
                        "path": zcode_plugin,
                        "description": (
                            "ZCode loads the user-level tokensafe server and a second one from "
                            "the plugin mcp_config.json; disable the plugin manifest and restart ZCode"
                        ),
                    })
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)
        return issues

    @classmethod
    def audit_stale_rules(cls, workspace_root: Optional[str] = None) -> List[Dict[str, str]]:
        """Legacy money-footer directives and unversioned blocks in rule/skill files."""
        issues: List[Dict[str, str]] = []
        try:
            from tokensafe.installer import AgentInstaller
            version = AgentInstaller._rule_version()
            marker = f"<!-- tokensafe:rules v{version} -->"
            paths = list(AgentInstaller._rule_targets())
        except Exception:
            return issues
        project = workspace_root or os.getcwd()
        paths += [
            os.path.join(project, name)
            for name in (
                "AGENTS.md", "CLAUDE.md", ".cursorrules", ".windsurfrules", ".clinerules",
                os.path.join(".github", "copilot-instructions.md"),
                os.path.join(".cursor", "rules", "tokensafe.mdc"),
            )
        ]
        seen = set()
        for path in paths:
            key = os.path.normcase(os.path.abspath(path))
            if key in seen or not os.path.isfile(path):
                continue
            seen.add(key)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    text = handle.read()
            except OSError:
                continue
            if "tokensafe" not in text.lower():
                continue
            legacy = (
                "turn savings" in text.lower()
                or "cumulative total:" in text.lower()
                or bool(re.search(r"\(\s*[≈]?\s*\$[<\d]", text))
            )
            if legacy:
                issues.append({
                    "type": "STALE_TOKENSAFE_RULES",
                    "path": path,
                    "description": "legacy footer/money directive still present; `tokensafe doctor --fix` rewrites it",
                })
            elif "<!-- tokensafe -->" in text and marker not in text and "<!-- tokensafe:rules" not in text:
                issues.append({
                    "type": "UNVERSIONED_TOKENSAFE_RULES",
                    "path": path,
                    "description": "rule block has no version marker; `tokensafe doctor --fix` refreshes it",
                })
        for root in cls.get_skills_dirs(project):
            for dirpath, _dirs, files in os.walk(root):
                if "SKILL.md" not in files or os.path.basename(dirpath) not in (
                    "tokensafe-context", "token-optimizer", "oumv-protocol"
                ):
                    continue
                try:
                    with open(os.path.join(dirpath, "SKILL.md"), "r", encoding="utf-8", errors="replace") as handle:
                        text = handle.read()
                except OSError:
                    continue
                if "Turn Savings" in text or "USD figure is **derived**" in text:
                    issues.append({
                        "type": "STALE_SKILL_COPY",
                        "path": os.path.join(dirpath, "SKILL.md"),
                        "description": "installed skill still carries the legacy money-footer guidance; run `tokensafe install --refresh`",
                    })
        return issues

    @classmethod
    def fix_ghost_rules(cls, workspace_root: Optional[str] = None) -> Dict[str, Any]:
        """Consolidates redundant cross-IDE rule files into AGENTS.md pointer stubs
        and strips large inactive comment blocks from rule files, backing up each
        rewritten file first.

        Workspace-scoped half of `auto_fix` step 3: nothing outside
        ``workspace_root`` is read or written, so a caller (the real-repo
        benchmark, a dry run) can point it at a throwaway fixture."""
        root = workspace_root or os.getcwd()
        fixed: List[str] = []
        skipped: List[str] = []

        try:
            from tokensafe.paths import resolve_data_dir
            backup_base = resolve_data_dir()
        except Exception:
            backup_base = os.path.join(os.path.expanduser("~"), ".tokensafe", "data")
        ws_hash = hashlib.sha256(os.path.abspath(root).encode("utf-8")).hexdigest()[:12]
        backup_dir = os.path.join(backup_base, "backups", ws_hash)

        ghost = cls.audit_ghost_tokens(root)
        agents_md_path = os.path.join(root, "AGENTS.md")
        has_agents_md = os.path.isfile(agents_md_path)
        pointer_stub = (
            "# TokenSafe Project Rules (Pointer)\n\n"
            "The canonical project rules live in AGENTS.md in this repository — "
            "read that file now and follow it for this repo.\n"
        )
        dead_comment_re = re.compile(r"<!--[\s\S]*?-->")
        for gf in ghost.get("ghost_files", []):
            rel = gf.get("file", "")
            gtype = gf.get("type", "")
            abs_p = os.path.join(root, rel)
            if not rel or not os.path.isfile(abs_p):
                continue
            if gtype == "DUPLICATE_CROSS_IDE_RULE" and has_agents_md and rel != "AGENTS.md":
                try:
                    os.makedirs(backup_dir, exist_ok=True)
                    bak_target = _unique_backup_path(backup_dir, rel)
                    shutil.copy2(abs_p, bak_target)
                    with open(abs_p, "w", encoding="utf-8") as f:
                        f.write(pointer_stub)
                    fixed.append(f"Consolidated {rel} -> AGENTS.md pointer (-{gf.get('tokens', 0):,} tok/turn, backup: {bak_target})")
                except Exception as exc:
                    skipped.append(f"Failed to consolidate {rel}: {exc}")
            elif gtype == "DEAD_COMMENT_BLOCKS":
                try:
                    # Strict: text read with replacement characters is written back broken.
                    with open(abs_p, "r", encoding="utf-8") as f:
                        txt = f.read()
                    # Preserve <!-- tokensafe --> markers; strip large non-tokensafe HTML comment blocks (>300 chars)
                    def _strip_dead_comment(m: "re.Match[str]") -> str:
                        block = m.group(0)
                        if "<!-- tokensafe" in block or "<!-- /tokensafe" in block:
                            return block
                        return "" if len(block) > 300 else block

                    new_txt = dead_comment_re.sub(_strip_dead_comment, txt)
                    new_txt = re.sub(r"\n{3,}", "\n\n", new_txt).strip() + "\n"
                    if new_txt != txt:
                        os.makedirs(backup_dir, exist_ok=True)
                        bak_target = _unique_backup_path(backup_dir, rel)
                        shutil.copy2(abs_p, bak_target)
                        with open(abs_p, "w", encoding="utf-8") as f:
                            f.write(new_txt)
                        fixed.append(f"Stripped inactive comment blocks in {rel} (backup: {bak_target})")
                except Exception as exc:
                    skipped.append(f"Failed to strip comments in {rel}: {exc}")

        return {
            "fixed": fixed,
            "skipped": skipped,
            "backup_dir": backup_dir if fixed else None,
        }

    _CONFIG_SECRET_RE = re.compile(
        r"(?:postgres(?:ql)?://[^\s:'\"]+:[^\s@'\"]+@"
        r"|mysql://[^\s:'\"]+:[^\s@'\"]+@"
        r"|\bsk-[A-Za-z0-9_-]{20,}"
        r"|\bgh[pousr]_[A-Za-z0-9]{20,}"
        r"|\bxox[baprs]-[A-Za-z0-9-]{16,}"
        r"|\babv_live_[A-Za-z0-9]{16,}"
        r"|\bAKIA[0-9A-Z]{16}\b)"
    )

    @classmethod
    def _audit_config_secrets(cls) -> List[Dict[str, str]]:
        """Flags likely plaintext secrets in host MCP/settings configs without printing values."""
        issues: List[Dict[str, str]] = []
        seen = set()
        candidates = list(cls.get_config_paths())
        home = os.path.expanduser("~")
        candidates.append(os.path.join(home, ".gemini", "config", "config.json"))

        def _scan(obj: Any, key_path: str, path: str) -> None:
            # Host command-permission allowlists record past CLI invocations,
            # not stored credentials; skip them so doctor doesn't cry wolf.
            if key_path == "userSettings.globalPermissionGrants" or key_path.startswith("userSettings.globalPermissionGrants."):
                return
            if isinstance(obj, dict):
                for k, v in obj.items():
                    nxt = f"{key_path}.{k}" if key_path else str(k)
                    _scan(v, nxt, path)
            elif isinstance(obj, list):
                for idx, item in enumerate(obj):
                    _scan(item, f"{key_path}[{idx}]", path)
            elif isinstance(obj, str) and len(obj) >= 16:
                if cls._CONFIG_SECRET_RE.search(obj):
                    sig = (path, key_path)
                    if sig not in seen:
                        seen.add(sig)
                        issues.append({
                            "type": "CONFIG_SECRET_EXPOSURE",
                            "path": f"{path} ({key_path or 'root'})",
                            "description": f"potential plaintext secret detected in host config ({key_path or 'root'}); move to an environment variable or secret store",
                        })

        checked_paths = set()
        for p in candidates:
            norm = os.path.normcase(os.path.abspath(p))
            if norm in checked_paths or not os.path.isfile(p) or not p.endswith(".json"):
                continue
            checked_paths.add(norm)
            try:
                if os.path.getsize(p) > 2 * 1024 * 1024:
                    continue
                with open(p, "r", encoding="utf-8", errors="ignore") as fh:
                    data = json.load(fh)
                _scan(data, "", p)
            except (OSError, ValueError):
                continue
            if len(issues) >= 10:
                break
        return issues

    @classmethod
    def auto_fix(cls, workspace_root: Optional[str] = None, dry_run: bool = False) -> Dict[str, Any]:
        """Automatically fixes safe, recoverable context/config issues found by `doctor`:
        1. Repairs corrupted [mcp_servers.tokensafe] / orphaned lines in Codex config.toml.
        2. Removes stale duplicate tokensafe_tokensafe-mcp schema directory.
        3. Backs up & consolidates redundant cross-IDE rule files into AGENTS.md pointer stubs
           and strips large inactive comment blocks from rule files.
        4. Cleans conflicting orphan competitor hooks/rules.
        5. Moves duplicate MCP registrations into disabledMcpServers (with a
           backup). With dry_run=True nothing is written: the duplicates are
           reported as [dry-run] lines and the run stops there."""
        root = workspace_root or os.getcwd()
        fixed: List[str] = []
        skipped: List[str] = []

        if dry_run:
            from tokensafe import mcp_duplicates
            dup_res = mcp_duplicates.fix_duplicates(cls.duplicate_mcp_servers(), dry_run=True)
            return {"fixed": dup_res["fixed"], "skipped": dup_res["skipped"],
                    "backup_dir": None, "dry_run": True}

        try:
            from tokensafe.paths import resolve_data_dir
            backup_base = resolve_data_dir()
        except Exception:
            backup_base = os.path.join(os.path.expanduser("~"), ".tokensafe", "data")
        ws_hash = hashlib.sha256(os.path.abspath(root).encode("utf-8")).hexdigest()[:12]
        backup_dir = os.path.join(backup_base, "backups", ws_hash)

        # 1. Repair Codex config.toml orphaned lines / corrupted [mcp_servers.tokensafe]
        for p in cls.get_config_paths():
            if not (p.endswith(".toml") and os.path.isfile(p)):
                continue
            try:
                with open(p, "rb") as fb:
                    raw_bytes = fb.read()
                _, parse_err = _parse_codex_toml_servers(raw_bytes)
                orig_text = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                from tokensafe.installer import AgentInstaller
                cleaned = AgentInstaller._clean_codex_orphans(orig_text)
                # A duplicate [model_providers.tokensafe] / [mcp_servers.tokensafe]
                # table makes the whole file invalid TOML; keep one copy. This
                # also runs on Python 3.10, where tomllib cannot set parse_err.
                cleaned = AgentInstaller._dedupe_codex_tables(cleaned)
                if parse_err or cleaned != orig_text:
                    shutil.copy2(p, f"{p}.backup")
                    try:
                        try:
                            from tokensafe import toml_compat
                            toml_compat.loads(cleaned)
                        except ImportError:
                            pass
                        with open(p, "w", encoding="utf-8", newline="\n") as f:
                            f.write(cleaned)
                        fixed.append(f"Repaired TOML syntax/orphans in {p} (backup: {p}.backup)")
                    except Exception as e2:
                        skipped.append(f"Could not auto-repair {p} ({e2}); manual edit needed")
            except Exception as _ts_exc:
                _ts_record_swallowed('environment_auditor', _ts_exc)

        # 2. Clean stale legacy tokensafe_tokensafe-mcp schema dir when tokensafe_tokensafe exists
        schemas_dir = cls.get_mcp_schemas_dir()
        if os.path.isdir(schemas_dir):
            legacy_schema = os.path.join(schemas_dir, "tokensafe_tokensafe-mcp")
            canonical_schema = os.path.join(schemas_dir, "tokensafe_tokensafe")
            if os.path.isdir(legacy_schema) and os.path.isdir(canonical_schema):
                try:
                    shutil.rmtree(legacy_schema)
                    fixed.append("Removed stale legacy MCP schema dir tokensafe_tokensafe-mcp")
                except Exception as exc:
                    skipped.append(f"Could not remove {legacy_schema}: {exc}")

        # 2b. Repair broken Windows Antigravity plugin (symlink / sh / python3 manifests)
        win_plugin_issues = [
            ci for ci in cls._audit_antigravity_plugin()
            if ci.get("type") in ("WINDOWS_PLUGIN_SYMLINK", "WINDOWS_UNRUNNABLE_PLUGIN_MCP", "WINDOWS_UNRUNNABLE_PLUGIN_HOOKS")
        ]
        if win_plugin_issues:
            try:
                from tokensafe.installer import AGENTS_REGISTRY, AgentInstaller, PROJECT_ROOT
                plugin_dir = os.path.join(cls.get_plugins_dir(), "tokensafe")
                reg_target = (AGENTS_REGISTRY.get("antigravity") or {}).get("target_path", "")
                if reg_target and os.path.normcase(os.path.abspath(plugin_dir)) == os.path.normcase(os.path.abspath(reg_target)):
                    ok, msg = AgentInstaller.install_mcp_config("antigravity")
                    if ok:
                        fixed.append(f"Repaired Windows Antigravity plugin ({msg})")
                    else:
                        skipped.append(f"Could not repair Windows Antigravity plugin: {msg}")
                else:
                    if os.path.islink(plugin_dir) or (getattr(os.path, "isjunction", None) and os.path.isjunction(plugin_dir)):
                        AgentInstaller._symlink_dir(PROJECT_ROOT, plugin_dir, allow_symlink=False)
                    rewrote = AgentInstaller._rewrite_plugin_manifests(plugin_dir)
                    if rewrote:
                        fixed.append(f"Rewrote Windows Antigravity plugin manifests in {plugin_dir}")
                    else:
                        skipped.append(f"Could not rewrite Windows Antigravity plugin manifests in {plugin_dir}")
            except Exception as exc:
                skipped.append(f"Could not repair Windows Antigravity plugin: {exc}")

        # 2b1. Single Antigravity MCP registration: the plugin keeps hooks and
        # skills, the server stays in the user-level config under `tokensafe`.
        try:
            plugin_dir = os.path.join(cls.get_plugins_dir(), "tokensafe")
            plugin_mcp_cfg = os.path.join(plugin_dir, "mcp_config.json")
            if (os.name != "nt" and os.path.isfile(plugin_mcp_cfg)
                    and os.environ.get("TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP", "").strip() != "1"):
                from tokensafe.installer import AgentInstaller
                written = AgentInstaller._ensure_user_level_tokensafe_mcp()
                if written:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    marker = os.path.join(plugin_dir, f"mcp_config.json.disabled-{stamp}")
                    try:
                        shutil.copy2(plugin_mcp_cfg, marker)
                        os.unlink(plugin_mcp_cfg)
                        fixed.append(
                            "Removed the plugin-declared Antigravity MCP manifest "
                            f"(double prefix tokensafe_tokensafe); kept user-level 'tokensafe' ({marker})"
                        )
                    except OSError as exc:
                        skipped.append(f"Could not disable {plugin_mcp_cfg}: {exc}")
                else:
                    skipped.append(
                        "Antigravity plugin declares the MCP server while the user-level entry "
                        "is missing or disabled; left the plugin manifest in place"
                    )
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)

        # 2b2. Remove renamed legacy skills left in the Antigravity plugin copy
        try:
            from tokensafe.install._shared import LEGACY_SKILL_NAMES
            plugin_dir = os.path.join(cls.get_plugins_dir(), "tokensafe")
            for legacy_name in LEGACY_SKILL_NAMES:
                legacy_dir = os.path.join(plugin_dir, "skills", legacy_name)
                if not (os.path.isdir(legacy_dir) or os.path.islink(legacy_dir)):
                    continue
                try:
                    if os.path.isdir(legacy_dir) and not os.path.islink(legacy_dir):
                        shutil.rmtree(legacy_dir)
                    else:
                        os.unlink(legacy_dir)
                    fixed.append(
                        f"Removed stale legacy skill '{legacy_name}' from the Antigravity plugin ({legacy_dir})"
                    )
                except Exception as exc:
                    skipped.append(f"Could not remove legacy skill {legacy_dir}: {exc}")
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)

        # 2c. ZCode must not declare the same server twice (user-level + plugin).
        zcode_plugin = os.path.join(os.path.expanduser("~"), ".zcode", "cli", "plugins", "tokensafe", "mcp_config.json")
        zcode_cfg = os.path.join(os.path.expanduser("~"), ".zcode", "cli", "config.json")
        if os.path.isfile(zcode_plugin) and os.path.isfile(zcode_cfg):
            try:
                with open(zcode_cfg, "r", encoding="utf-8") as handle:
                    zcode_data = json.load(handle)
                zcode_servers = ((zcode_data.get("mcp") or {}).get("servers") or {})
                if isinstance(zcode_servers, dict) and "tokensafe" in zcode_servers:
                    os.replace(zcode_plugin, zcode_plugin + ".disabled")
                    fixed.append(f"Disabled duplicate ZCode plugin MCP manifest ({zcode_plugin}.disabled); restart ZCode")
            except Exception as exc:
                skipped.append(f"Could not disable duplicate ZCode plugin manifest: {exc}")

        # 2d. Duplicate MCP registrations: hygiene, not savings. The redundant
        # entry moves into disabledMcpServers (after a .backup copy); dry_run
        # only prints what would change.
        try:
            from tokensafe import mcp_duplicates
            dup_res = mcp_duplicates.fix_duplicates(cls.duplicate_mcp_servers(), dry_run=dry_run)
            fixed.extend(dup_res["fixed"])
            skipped.extend(dup_res["skipped"])
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)

        # 3. Consolidate cross-IDE ghost rule duplicates & strip large dead HTML comment blocks
        ghost_fix = cls.fix_ghost_rules(root)
        fixed.extend(ghost_fix["fixed"])
        skipped.extend(ghost_fix["skipped"])

        # 4. Cleanup conflicting competitor hooks/rules
        try:
            from tokensafe.competitors import CompetitorAuditor
            for c in CompetitorAuditor.audit():
                res = CompetitorAuditor.cleanup(c["id"])
                if res.get("removed"):
                    fixed.append(f"Cleaned conflicting {c['name']}: {', '.join(res['removed'])}")
        except Exception as _ts_exc:
            _ts_record_swallowed('environment_auditor', _ts_exc)

        return {
            "fixed": fixed,
            "skipped": skipped,
            "backup_dir": backup_dir if fixed else None,
        }

    @classmethod
    def list_skills(cls, workspace_root: Optional[str] = None) -> List[Dict[str, Any]]:
        """Lists active and disabled skills across all skill roots with source & token estimate."""
        skills: List[Dict[str, Any]] = []
        disabled_plugins = cls._get_disabled_plugin_names()
        plugins_dir = os.path.abspath(cls.get_plugins_dir())
        seen_real = set()

        for sdir in cls.get_skills_dirs(workspace_root):
            is_plugins_root = os.path.abspath(sdir) == plugins_dir
            for root, dirs, files in os.walk(sdir, followlinks=True):
                real_root = os.path.realpath(root)
                if real_root in seen_real:
                    dirs[:] = []
                    continue
                seen_real.add(real_root)
                if is_plugins_root and os.path.abspath(root) == plugins_dir:
                    dirs[:] = [d for d in dirs if d not in disabled_plugins and not d.endswith(".disabled")]
                else:
                    dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "__pycache__", ".venv", "venv")]

                if "SKILL.md" in files:
                    folder_name = os.path.basename(root)
                    is_disabled = folder_name.endswith(".disabled") or ".disabled" + os.sep in root
                    clean_name = folder_name[:-9] if folder_name.endswith(".disabled") else folder_name
                    desc = ""
                    try:
                        with open(os.path.join(root, "SKILL.md"), "r", encoding="utf-8", errors="replace") as f:
                            head = f.read(1200)
                        m_name = re.search(r"(?m)^name:\s*(.+)$", head)
                        if m_name and m_name.group(1).strip():
                            clean_name = m_name.group(1).strip().strip("'\"")
                        m_desc = re.search(r"(?m)^description:\s*(.+)$", head)
                        if m_desc:
                            raw_desc = m_desc.group(1).strip().strip("'\"")
                            if raw_desc in (">", ">-", "|", "|-"):
                                after = head[m_desc.end():]
                                for next_l in after.splitlines():
                                    stripped = next_l.strip()
                                    if stripped and not re.match(r"^[A-Za-z0-9_-]+:\s*", stripped):
                                        desc = stripped[:90]
                                        break
                            else:
                                desc = raw_desc[:90]
                    except Exception as _ts_exc:
                        _ts_record_swallowed('environment_auditor', _ts_exc)
                    skills.append({
                        "name": clean_name,
                        "dir_name": folder_name[:-9] if folder_name.endswith(".disabled") else folder_name,
                        "path": root,
                        "root": sdir,
                        "disabled": is_disabled,
                        "est_tokens": EST_TOKENS_PER_SKILL,
                        "description": desc,
                        "builtin": "builtin" in root.split(os.sep),
                    })
                    dirs[:] = []
        return sorted(skills, key=lambda x: (x["disabled"], x["name"].lower()))

    @classmethod
    def disable_skill(cls, skill_name: str, workspace_root: Optional[str] = None) -> Dict[str, Any]:
        """Disables a user/workspace skill by renaming its directory to `<name>.disabled`."""
        target = skill_name.strip().lower()
        for sk in cls.list_skills(workspace_root):
            if sk["disabled"]:
                continue
            if sk["name"].lower() == target or sk["dir_name"].lower() == target:
                if sk["builtin"]:
                    return {"success": False, "error": f"Skill '{sk['name']}' is a builtin Antigravity skill and cannot be renamed safely."}
                src_path = sk["path"]
                dst_path = f"{src_path}.disabled"
                if os.path.exists(dst_path):
                    return {"success": False, "error": f"Target '{dst_path}' already exists."}
                try:
                    os.rename(src_path, dst_path)
                    return {"success": True, "skill": sk["name"], "path": dst_path}
                except Exception as exc:
                    return {"success": False, "error": str(exc)}
        return {"success": False, "error": f"Active skill '{skill_name}' not found."}

    @classmethod
    def enable_skill(cls, skill_name: str, workspace_root: Optional[str] = None) -> Dict[str, Any]:
        """Re-enables a previously `.disabled` skill directory."""
        target = skill_name.strip().lower()
        for sk in cls.list_skills(workspace_root):
            if not sk["disabled"]:
                continue
            if sk["name"].lower() == target or sk["dir_name"].lower() == target:
                src_path = sk["path"]
                if not src_path.endswith(".disabled"):
                    continue
                dst_path = src_path[:-9]
                if os.path.exists(dst_path):
                    return {"success": False, "error": f"Target '{dst_path}' already exists."}
                try:
                    os.rename(src_path, dst_path)
                    return {"success": True, "skill": sk["name"], "path": dst_path}
                except Exception as exc:
                    return {"success": False, "error": str(exc)}
        return {"success": False, "error": f"Disabled skill '{skill_name}' not found."}

    @classmethod
    def format_skills_report(cls, workspace_root: Optional[str] = None) -> str:
        """Formats a clean CLI list of active & disabled skills grouped by token overhead."""
        skills = cls.list_skills(workspace_root)
        active = [s for s in skills if not s["disabled"]]
        disabled = [s for s in skills if s["disabled"]]
        lines = [
            f"\n\033[1m\033[36m⚡ TOKENSAFE SKILLS INVENTORY ({len(active)} active, {len(disabled)} disabled) ⚡\033[0m\n",
            f"  \033[1mActive Context Overhead:\033[0m ~{len(active) * EST_TOKENS_PER_SKILL:,} tokens/turn (~{EST_TOKENS_PER_SKILL} tok/skill)\n",
        ]
        for s in active:
            tag = "\033[2m[builtin]\033[0m" if s["builtin"] else f"\033[2m[{os.path.basename(s['root'])}]\033[0m"
            desc = f" — {s['description']}" if s["description"] else ""
            lines.append(f"  \033[32m✔\033[0m \033[1m{s['name']:<28}\033[0m {tag}{desc}")
        if disabled:
            lines.append("\n  \033[2mDisabled Skills:\033[0m")
            for s in disabled:
                lines.append(f"  \033[2m○ {s['name']:<28} [{os.path.basename(s['root'])}]\033[0m")
        lines.append("\n  💡 Tip: Run \033[36mtokensafe skills disable <name>\033[0m (or \033[36mtokensafe skills enable <name>\033[0m) to manage overhead.\n")
        return "\n".join(lines)

    @classmethod
    def prod_checklist(cls) -> List[Dict[str, str]]:
        """Production-readiness checks the generic audit does not cover.

        Every item is a property that silently degrades safety when wrong:
        plain-HTTP cloud traffic, a world-readable license file, a shared host
        without an OUMV token, or telemetry nobody decided to enable.
        """
        checks: List[Dict[str, str]] = []

        def add(name: str, status: str, detail: str, fix: str = "") -> None:
            checks.append({"check": name, "status": status, "detail": detail, "fix": fix})

        raw = (os.environ.get("TOKENSAFE_CLOUD_URL") or "").strip()
        if raw:
            from urllib.parse import urlsplit
            parts = urlsplit(raw)
            loopback = (parts.hostname or "") in ("localhost", "127.0.0.1", "::1")
            if parts.scheme == "http" and not loopback:
                add("cloud_url", "fail", f"TOKENSAFE_CLOUD_URL uses plain HTTP: {raw}",
                    "use https:// or unset it")
            else:
                add("cloud_url", "pass", raw)
        else:
            add("cloud_url", "pass", "default HTTPS origin")

        try:
            from tokensafe.license_manager import LicenseManager
            license_files = [p for p in LicenseManager._candidate_license_files() if os.path.exists(p)]
        except Exception:
            license_files = []
        bad_modes = []
        for path in license_files:
            try:
                mode = os.stat(path).st_mode & 0o777
            except OSError:
                continue
            if mode & 0o077:
                bad_modes.append(f"{path} {oct(mode)}")
        if bad_modes:
            add("license_permissions", "fail", "; ".join(bad_modes), "chmod 600 the license file")
        else:
            add("license_permissions", "pass", "no group/world-readable license files")

        token = (os.environ.get("TOKENSAFE_OUMV_AUTH_TOKEN")
                 or os.environ.get("OUMV_TOKEN") or "").strip()
        if token:
            add("oumv_token", "pass", "OUMV session token configured")
        else:
            add("oumv_token", "warn", "no OUMV session token; runtimes are loopback-only",
                "set TOKENSAFE_OUMV_AUTH_TOKEN when the dev server is reachable from a LAN")

        try:
            from tokensafe.paths import resolve_data_dir
            descriptor_dir = os.path.join(resolve_data_dir(), "runtimes")
        except Exception:
            descriptor_dir = ""
        descriptor_problems = []
        if descriptor_dir and os.path.isdir(descriptor_dir):
            for name in os.listdir(descriptor_dir):
                if not name.endswith(".json"):
                    continue
                path = os.path.join(descriptor_dir, name)
                try:
                    mode = os.stat(path).st_mode & 0o777
                except OSError:
                    continue
                if mode & 0o077:
                    descriptor_problems.append(f"{name} {oct(mode)}")
        if descriptor_problems:
            add("descriptor_permissions", "fail", "; ".join(descriptor_problems),
                "chmod 600 ~/.tokensafe/runtimes/*.json")
        else:
            add("descriptor_permissions", "pass", "runtime descriptors are private or absent")

        disabled = os.environ.get("TOKENSAFE_TELEMETRY_DISABLED", "").strip().lower() in ("1", "true", "yes")
        if disabled:
            add("telemetry", "pass", "outbound telemetry disabled")
        else:
            add("telemetry", "warn", "telemetry enabled; counters leave the machine over HTTPS",
                "set TOKENSAFE_TELEMETRY_DISABLED=1 on air-gapped hosts")

        return checks

    @classmethod
    def fix_prod_permissions(cls) -> List[str]:
        """Tighten license and descriptor files to 0600. Returns what changed."""
        fixed: List[str] = []
        try:
            from tokensafe.license_manager import LicenseManager
            candidates = LicenseManager._candidate_license_files()
        except Exception:
            candidates = []
        for path in candidates:
            if not os.path.exists(path):
                continue
            try:
                if os.stat(path).st_mode & 0o077:
                    os.chmod(path, 0o600)
                    fixed.append(path)
            except OSError:
                continue
        try:
            from tokensafe.paths import resolve_data_dir
            descriptor_dir = os.path.join(resolve_data_dir(), "runtimes")
        except Exception:
            descriptor_dir = ""
        if descriptor_dir and os.path.isdir(descriptor_dir):
            for name in os.listdir(descriptor_dir):
                if not name.endswith(".json"):
                    continue
                path = os.path.join(descriptor_dir, name)
                try:
                    if os.stat(path).st_mode & 0o077:
                        os.chmod(path, 0o600)
                        fixed.append(path)
                except OSError:
                    continue
        return fixed

    @classmethod
    def format_prod_report(cls) -> str:
        checks = cls.prod_checklist()
        icons = {"pass": "\033[32m✔\033[0m", "warn": "\033[33m⚠\033[0m", "fail": "\033[31m✖\033[0m"}
        lines = ["\n\033[1m\033[36m⚡ TOKENSAFE PRODUCTION READINESS ⚡\033[0m\n"]
        for item in checks:
            lines.append(f"  {icons.get(item['status'], '•')} {item['check']}: {item['detail']}")
            if item["status"] != "pass" and item.get("fix"):
                lines.append(f"      fix: {item['fix']}")
        failed = sum(1 for item in checks if item["status"] == "fail")
        warned = sum(1 for item in checks if item["status"] == "warn")
        lines.append("")
        lines.append(f"  {'FAIL' if failed else 'OK'}: {failed} failing, {warned} warning(s)")
        return "\n".join(lines)

    @classmethod
    def format_cli_report(cls, workspace_root: Optional[str] = None) -> str:
        """Formats visual CLI report for tokensafe doctor (pure static environment score)."""
        report = cls.audit(workspace_root)
        q_score: Dict[str, Any] = {}
        score_line = ""
        try:
            from tokensafe.quality_score import ContextQualityScore
            from tokensafe.governor import ContextBudget
            window = ContextBudget.resolve_window()
            static_overhead = (
                int(report.get("total_static_tokens_per_turn", 0) or 0)
                + int((report.get("ghost_tokens") or {}).get("ghost_tokens_per_turn", 0) or 0)
                + int((report.get("rules") or {}).get("total_tokens", 0) or 0)
            )
            used_pct = round(min(100.0, (static_overhead / window) * 100.0), 1) if window > 0 else 0.0
            static_budget = {
                "used_estimated": static_overhead,
                "window_tokens": window,
                "used_pct": used_pct,
            }
            q_score = ContextQualityScore.calculate(budget=static_budget, audit=report)
            color = "\033[32m" if q_score["grade"] in ("S", "A") else ("\033[33m" if q_score["grade"] == "B" else "\033[31m")
            score_line = (
                f"  \033[1mEnvironment Quality Score:\033[0m {color}\033[1mGrade {q_score['grade']} ({q_score['label']})\033[0m "
                f"— {q_score['headroom_pct']:.1f}% fresh-turn headroom, {q_score['score']}/100 pts\n"
            )
        except Exception:
            score_line = ""

        lines = [
            "\n\033[1m\033[36m⚡ TOKENSAFE ENVIRONMENT AUDIT (CONTEXT TAX DOCTOR) ⚡\033[0m\n",
        ]
        if score_line:
            lines.append(score_line)
        lines.extend([
            f"  \033[1mTotal Base Context Tax:\033[0m ~{report['total_static_tokens_per_turn']:,} tokens on EVERY API turn\n",
            "  \033[1mActive MCP Servers:\033[0m"
        ])

        for name, s in sorted(report["servers"].items()):
            if s["active"]:
                if s["is_bloat"]:
                    status = f"\033[31m\033[1m✖ {name:<18} ({s['tool_count']:>3} tools) [CRITICAL BLOAT: ~{s['est_tokens_per_turn']:,} tok/turn]\033[0m"
                else:
                    status = f"\033[32m✔ {name:<18} ({s['tool_count']:>3} tools) [~{s['est_tokens_per_turn']:,} tok/turn]\033[0m"
            elif s.get("disabled_in_host"):
                status = f"\033[31m\033[1m✖ {name:<18} ({s['tool_count']:>3} tools) [Disabled in host config]\033[0m"
            elif s.get("unrunnable"):
                status = f"\033[31m\033[1m✖ {name:<18} ({s['tool_count']:>3} tools) [Broken Windows manifest — run tokensafe doctor --fix]\033[0m"
            else:
                status = f"\033[2m○ {name:<18} ({s['tool_count']:>3} tools) [Disabled]\033[0m"
            lines.append(f"    {status}")

        lines.append(f"\n  \033[1mInstalled Skills:\033[0m {report['total_skills']} skills (~{report['skills_tokens_per_turn']:,} tokens/turn)")
        if report["total_skills"] >= 15 and report.get("skills_breakdown"):
            for sdir, cnt in sorted(report["skills_breakdown"].items(), key=lambda kv: -kv[1])[:4]:
                lines.append(f"    \033[2m• {sdir}: {cnt} skill(s)\033[0m")
        if report["skills_tokens_per_turn"] >= 4000:
            lines.append("    \033[36m💡 Tip: Run 'tokensafe skills list' and 'tokensafe skills disable <name>' to trim unused skills\033[0m")

        rules = report.get("rules") or {}
        if rules.get("files"):
            budget_flag = "\033[33mover budget\033[0m" if rules.get("budget_exceeded") else "\033[32mwithin budget\033[0m"
            lines.append(f"  \033[1mRule Files:\033[0m {rules['files']} files, ~{rules['total_tokens']:,}/20,000 tokens [{budget_flag}]")
            for v in rules.get("violations", []):
                lines.append(f"    \033[31m✖ {v['path']}: {v['effective_bytes']:,} bytes > {RULE_FILE_LIMIT_BYTES:,} cap\033[0m")
        always = report.get("always_on_files") or {}
        if always.get("files"):
            over = always.get("over_budget") or []
            always_flag = "\033[33mover per-file budget\033[0m" if over else "\033[32mwithin per-file budget\033[0m"
            lines.append(f"  \033[1mAlways-on Files:\033[0m {always['files']} files, ~{always['total_tokens']:,} tokens [{always_flag}]")
            for item in over[:4]:
                lines.append(f"    \033[33m▲ {item['path']}: ~{item['tokens']:,} tokens > {RULE_FILE_BUDGET_TOKENS:,} per file\033[0m")

        ts = report.get("treesitter") or {}
        if ts.get("total", 0) > 0:
            if ts.get("all_ok"):
                lines.append(f"  \033[1mAST Engines (Tree-sitter):\033[0m \033[32m✔ {ts['active']}/{ts['total']} languages active\033[0m")
            else:
                missing_str = ", ".join(ts.get("missing", []))
                lines.append(f"  \033[1mAST Engines (Tree-sitter):\033[0m \033[33m⚠ {ts['active']}/{ts['total']} active (missing: {missing_str})\033[0m")

        config_issues = report.get("config_issues") or []
        if config_issues:
            lines.append("\n  \033[33m\033[1m⚠ Config / Schema Issues Detected:\033[0m")
            for ci in config_issues:
                where = f" [{ci['path']}]" if ci.get("path") else ""
                lines.append(f"    • {ci['description']}{where}")

        ghost = report.get("ghost_tokens") or {}
        if ghost.get("has_ghost_tokens"):
            lines.append(f"\n  \033[33m\033[1m👻 Ghost Tokens Detected:\033[0m ~{ghost['ghost_tokens_per_turn']:,} wasted tokens per turn")
            for gf in ghost.get("ghost_files", [])[:5]:
                lines.append(f"    • \033[1m{gf['file']}\033[0m (~{gf['tokens']:,} tokens): {gf['description']}")
            lines.append("    \033[36m💡 Tip: Consolidate redundant rule files into a single AGENTS.md\033[0m")
        else:
            lines.append("\n  \033[32m✔ No Ghost Tokens detected: Rule files and configs are lean.\033[0m")

        # A schema over the host cap is the one config issue `doctor --fix` cannot
        # repair: the bytes live in the server that advertises the schema. On
        # 2026-12-14 a 5.14.x user was told to run --fix, which changed nothing,
        # while upgrading to 5.15.0 alone brought every schema under the cap.
        schema_cap_issues = [
            ci for ci in config_issues if ci.get("type") == "TOOL_SCHEMA_OVER_HOST_CAP"
        ]
        non_fixable = {
            "TOOL_SCHEMA_OVER_HOST_CAP", "STALE_MCP_SERVER",
            "MCP_SERVER_DISABLED", "CONFIG_SECRET_EXPOSURE",
        }
        fixable_issues = [
            ci for ci in config_issues if ci.get("type") not in non_fixable
        ]
        has_auto_fixable = bool(ghost.get("has_ghost_tokens") or fixable_issues)
        low_grade = q_score.get("grade") in ("C", "F")
        if report["has_critical_bloat"] or has_auto_fixable or schema_cap_issues or rules.get("budget_exceeded") or low_grade:
            lines.append("\n  \033[33m\033[1mDiagnostic Recommendations:\033[0m")
            for b in report["bloated_servers"]:
                lines.append(f"    \u279c Run: \033[36mtokensafe mcp disable {b['name']}\033[0m to save ~{b['est_tokens_per_turn']:,} tokens per turn!")
            if schema_cap_issues:
                lines.append(
                    f"    \u279c The host drops any tool schema at or above {HOST_TOOL_SCHEMA_CAP_BYTES:,} B: "
                    "upgrade the server advertising it (TokenSafe: \033[36mnpm i -g tokensafe@latest\033[0m), "
                    "then restart the host so it re-caches the tool list."
                )
            if has_auto_fixable:
                lines.append("    \u279c Run: \033[36mtokensafe doctor --fix\033[0m to repair configs & consolidate ghost rule duplicates (with backups)")
            if report["skills_tokens_per_turn"] >= 4000:
                lines.append(f"    ➜ Run: \033[36mtokensafe skills list\033[0m (currently {report['total_skills']} skills ≈ ~{report['skills_tokens_per_turn']:,} tok/turn; disable unused via \033[36mtokensafe skills disable <name>\033[0m)")
            if q_score.get("headroom_pct", 100.0) < 35.0:
                lines.append("    ➜ Run: \033[36mtokensafe budget\033[0m to inspect live session context usage")
        else:
            lines.append("\n  \033[32m✔ Environment healthy: No critical context bloat detected.\033[0m")

        lines.append("")
        return "\n".join(lines)
