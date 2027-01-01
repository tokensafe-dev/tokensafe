"""Hook configuration, skill symlink, and rule injection mixin."""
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
    get_installer,
)
from tokensafe.win_paths import quote_hook_command


if TYPE_CHECKING:
    from tokensafe.install._types import _AgentInstallerHost as _InstallerMixinBase
else:
    _InstallerMixinBase = object

class _HooksMixin(_InstallerMixinBase):
    """Hook configuration, skill symlink, and rule injection mixin."""

    @staticmethod
    def _tokensafe_hook_command(script_name: str) -> str:
        """Shell command string for a bundled hook adapter (platform-quoted).

        ``shlex.quote`` single-quotes any path with a space; cmd.exe does not
        treat ``'`` as quoting, so a Windows profile like ``C:\\Users\\Oleg
        Savelev`` registered a hook that could never start.
        """
        assets = fget("_asset_root", _asset_root)()
        hooks_root = assets if assets != fget("PROJECT_ROOT", PROJECT_ROOT) else get_installer()._install_root()
        script = fget("os", os).path.join(hooks_root, "hooks", script_name)
        return fget("quote_hook_command", quote_hook_command)([fget("PYTHON_BIN", PYTHON_BIN), script])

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
            hooks[event_name] = [fget("json", json).loads(fget("json", json).dumps(e)) for e in canonical]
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
                new_entries.append(fget("json", json).loads(fget("json", json).dumps(entry)))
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
            return True, "Codex CLI has no lifecycle hooks — MCP + AGENTS.md stay the integration"
        from tokensafe.host_capabilities import supports
        if not supports(agent_key, "hooks"):
            return True, "hooks not applicable for this agent"
        host_info = fget("AGENTS_REGISTRY", AGENTS_REGISTRY).get(agent_key) or {}
        if host_info.get("type") == "plugin":
            # Plugin hosts declare hooks in their manifest. Falling through
            # used to write Cursor's hooks.json on every Antigravity install.
            return True, "hooks are declared by the plugin manifest"

        claude_cmd = cls._tokensafe_hook_command("claude_code_hook.py")
        cursor_cmd = cls._tokensafe_hook_command("cursor_hook.py")
        kimi_cmd = cls._tokensafe_hook_command("kimi_hook.py")

        if agent_key == "kimi":
            config_file = fget("os", os).path.join(fget("HOME", HOME), ".kimi-code", "config.toml")
            fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)
            content = ""
            if fget("os", os).path.exists(config_file):
                try:
                    with open(config_file, "r", encoding="utf-8") as f:
                        content = f.read()
                except Exception as e:
                    # Writing after a failed read would replace the user's config.
                    return False, f"Could not read {config_file} ({e}); left untouched"

            toml_hook_cmd = fget("json", json).dumps(kimi_cmd)

            def _kimi_section(event: str, matcher: str = "") -> str:
                m = f'matcher = "{matcher}"\n' if matcher else ""
                return f'[[hooks]]\nevent = "{event}"\n{m}command = {toml_hook_cmd}\ntimeout = 10\n'

            if "kimi_hook.py" in content:
                # Refresh command path/interpreter on upgrade + add missing events.
                migrated = False
                new_content, cmd_replacements = fget("re", re).subn(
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
                cls._backup_config(config_file)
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
            cls._backup_config(config_file)
            cls._atomic_write_text(config_file, content)
            return True, "hooks registered in ~/.kimi-code/config.toml (SessionStart + UserPromptSubmit + PreToolUse Bash/Write/Read + PostToolUse compact)"

        if agent_key == "claude_code":
            config_file = fget("os", os).path.join(fget("HOME", HOME), ".claude", "settings.json")
            fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)
            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"
            # Zero-token savings statusline: register only when the field is free
            # or already ours; a user's custom statusline is left untouched.
            status_cmd = fget("quote_hook_command", quote_hook_command)([
                fget("PYTHON_BIN", PYTHON_BIN),
                fget("os", os).path.join(cls._install_root(), "bin", "tokensafe"),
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
            raw_claude_hooks = data.get("hooks")
            hooks: Dict[str, Any] = raw_claude_hooks if isinstance(raw_claude_hooks, dict) else {}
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
                # Subagents are a fresh context window too: same orientation
                # (resume card, dead ends, provenance) as a SessionStart, with
                # no project banner so the subagent budget stays free.
                cls._sync_claude_event(hooks, "SubagentStart", [session_entry], claude_cmd),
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
            config_file = fget("os", os).path.join(fget("HOME", HOME), ".zcode", "cli", "config.json")
            data, err = cls._load_json_with_backup(config_file)
            if err or data is None:
                return False, err or f"Failed to parse {config_file}"
            # ZCode configuration-file hooks are disabled by default and only run
            # with enabled=true. Register the dedicated zcode_hook.py adapter
            # (Claude-Code-compatible PreToolUse/PostToolUse/SessionStart contract
            # + live burn alerts) and upgrade any legacy Antigravity script entries.
            raw_hooks_block = data.get("hooks")
            hooks_block: Dict[str, Any] = raw_hooks_block if isinstance(raw_hooks_block, dict) else {}
            hooks_block["enabled"] = True
            raw_events = hooks_block.get("events")
            events: Dict[str, Any] = raw_events if isinstance(raw_events, dict) else {}

            legacy_scripts = ("session_start.py", "pre_invocation.py", "pre_tool_use.py", "post_tool_use.py", "stop_hook.py")
            expected = fget("os", os).path.join(cls._install_root(), "hooks", "zcode_hook.py")

            def _zcode_entry() -> dict:
                return {"hooks": [{
                    "type": "process",
                    "command": fget("PYTHON_BIN", PYTHON_BIN),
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
                                if args[-1] != expected or h.get("command") != fget("PYTHON_BIN", PYTHON_BIN):
                                    h["command"] = fget("PYTHON_BIN", PYTHON_BIN)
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
        config_file = fget("os", os).path.join(fget("HOME", HOME), ".cursor", "hooks.json")
        fget("os", os).makedirs(fget("os", os).path.dirname(config_file), exist_ok=True)
        data, err = cls._load_json_with_backup(config_file)
        if err or data is None:
            return False, err or f"Failed to parse {config_file}"
        raw_hooks = data.get("hooks")
        hooks = raw_hooks if isinstance(raw_hooks, dict) else {}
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
            if fget("re", re).match(r'\[\[\s*hooks\s*\]\]', header) and "kimi_hook.py" in chunk:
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
            config_file = fget("os", os).path.join(fget("HOME", HOME), ".kimi-code", "config.toml")
            if not fget("os", os).path.exists(config_file):
                return True, "Kimi Code config.toml not found"
            cls._backup_config(config_file)
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                return False, f"Could not read {config_file}"

            new_content, removed = cls._strip_kimi_hook_tables(content)
            new_content = fget("re", re).sub(r'(?m)^[ \t]*#[ \t]*TokenSafe[^\n]*\n?', '', new_content)
            cleaned = new_content.strip()
            if not cleaned:
                try:
                    fget("os", os).remove(config_file)
                    return True, "Removed hooks from ~/.kimi-code/config.toml (file removed)"
                except Exception as _ts_exc:
                    _ts_record_swallowed('install.hooks', _ts_exc)

            if not removed:
                return True, "No TokenSafe hooks in config.toml"
            cls._atomic_write_text(config_file, cleaned + "\n")
            return True, "Removed TokenSafe hooks from ~/.kimi-code/config.toml" if removed else "No TokenSafe hooks in config.toml"

        if agent_key == "claude_code":
            config_file = fget("os", os).path.join(fget("HOME", HOME), ".claude", "settings.json")
            if not fget("os", os).path.exists(config_file):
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
            config_file = fget("os", os).path.join(fget("HOME", HOME), ".zcode", "cli", "config.json")
            if not fget("os", os).path.exists(config_file):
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
        config_file = fget("os", os).path.join(fget("HOME", HOME), ".cursor", "hooks.json")
        if not fget("os", os).path.exists(config_file):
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
            if not hooks and set(data) <= {"hooks", "version"}:
                try:
                    fget("os", os).remove(config_file)
                except Exception:
                    cls._atomic_write_json(config_file, {})
            else:
                data["hooks"] = hooks
                cls._atomic_write_json(config_file, data)
            return True, "Removed TokenSafe guards from Cursor hooks.json"
        return True, "No TokenSafe guards found in Cursor hooks.json"

    @classmethod
    def _symlink_dir(cls, source_path: str, target_path: str, allow_symlink: bool = True) -> bool:
        """Creates a symlink, or a copy when symlinks are unavailable.

        Returns True only when the target is usable; callers must not report
        "installed" after a swallowed copy failure."""
        if not fget("os", os).path.exists(source_path):
            return False
        parent = fget("os", os).path.dirname(target_path)
        if parent:
            try:
                fget("os", os).makedirs(fget("_win_long", _win_long)(parent), exist_ok=True)
            except OSError:
                return False
        # Remove previous link, junction, or directory cleanly
        if fget("_is_dir_link", _is_dir_link)(target_path) or fget("os", os).path.lexists(target_path):
            try:
                if fget("_is_dir_link", _is_dir_link)(target_path):
                    fget("_remove_dir_link", _remove_dir_link)(target_path)
                elif fget("os", os).path.isfile(target_path):
                    fget("os", os).unlink(target_path)
                else:
                    fget("shutil", shutil).rmtree(fget("_win_long", _win_long)(target_path))
            except Exception as _ts_exc:
                _ts_record_swallowed('install.hooks', _ts_exc)
        if allow_symlink:
            try:
                fget("os", os).symlink(source_path, target_path)
                return True
            except Exception as _ts_exc:
                _ts_record_swallowed('install.hooks', _ts_exc)
        try:
            fget("shutil", shutil).copytree(
                fget("_win_long", _win_long)(source_path), fget("_win_long", _win_long)(target_path),
                dirs_exist_ok=True,
                ignore=fget("shutil", shutil).ignore_patterns(".git", "__pycache__", "node_modules", "*.pyc"),
            )
            return fget("os", os).path.isdir(target_path)
        except Exception:
            return False

    @classmethod
    def _inject_global_rule(cls, file_path: str, rule_snippet: str, tag: str = "tokensafe",
                            version: Optional[str] = None) -> Tuple[bool, str]:
        """Injects or updates a delimited rule block in a markdown instruction file.

        Returns (changed, reason). A read failure never writes: treating an
        unreadable file as empty used to replace the user's file with the block.
        Duplicate blocks collapse to one and a truncated (start-tag-only) block
        is repaired instead of being left in front of the new text."""
        parent = fget("os", os).path.dirname(file_path)
        if parent:
            fget("os", os).makedirs(parent, exist_ok=True)
        content = ""
        existed = fget("os", os).path.exists(file_path)
        if existed:
            try:
                # Strict decoding: a cp1251/UTF-16 file read with replacement
                # characters would be written back with the user's text destroyed.
                with open(file_path, "r", encoding="utf-8") as f:
                    content = f.read()
            except (OSError, UnicodeDecodeError):
                return False, "unreadable"
        start_tag = f"<!-- {tag} -->"
        end_tag = f"<!-- /{tag} -->"
        wrapped = cls._wrapped_rule(rule_snippet, version or cls._rule_version())
        if wrapped in content:
            return False, "current"
        pattern = fget("re", re).compile(rf"{fget('re', re).escape(start_tag)}.*?{fget('re', re).escape(end_tag)}", fget("re", re).DOTALL)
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
            if len(matches) > 1:
                new_content = fget("re", re).sub(r"\n{3,}", "\n\n", new_content)
            reason = "updated"
        elif start_tag in content:
            start = content.index(start_tag)
            end = cls._truncated_rule_end(content, start + len(start_tag))
            new_content = content[:start] + wrapped + ("\n\n" if end < len(content) else "") + content[end:]
            new_content = fget("re", re).sub(r"\n{3,}", "\n\n", new_content)
            reason = "repaired-truncated"
        else:
            legacy = cls._legacy_rule_sections(content)
            if len(legacy) > 1:
                return False, "legacy-ambiguous"
            if legacy:
                start, end = legacy[0]
                new_content = content[:start] + wrapped + ("\n\n" if end < len(content) else "") + content[end:]
                new_content = fget("re", re).sub(r"\n{3,}", "\n\n", new_content)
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

    @staticmethod
    def _truncated_rule_end(content: str, body_start: int) -> int:
        """Where a block without its end tag stops: the next foreign heading or EOF."""
        for heading in re.finditer(r"(?m)^#{1,3}[ \t]+\S.*$", content[body_start:]):
            if not re.search(r"token\s*safe", heading.group(0), re.IGNORECASE):
                return body_start + heading.start()
        return len(content)

    @classmethod
    def _remove_global_rule(cls, file_path: Optional[str], tag: str = "tokensafe") -> bool:
        """Removes a delimited rule block from a markdown instruction file.
        Returns True if a rule block was found and stripped."""
        if not file_path or not fget("os", os).path.exists(file_path):
            return False
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception:
            return False

        start_tag = f"<!-- {tag} -->"
        end_tag = f"<!-- /{tag} -->"
        pattern = fget("re", re).compile(rf"[ \t]*{fget('re', re).escape(start_tag)}.*?{fget('re', re).escape(end_tag)}[ \t]*\n?", fget("re", re).DOTALL)
        if not fget("re", re).search(pattern, content) and start_tag not in content:
            return False

        new_content = pattern.sub("", content)
        if start_tag in new_content:
            start = new_content.index(start_tag)
            new_content = new_content[:start] + new_content[cls._truncated_rule_end(new_content, start + len(start_tag)):]

        cleaned = new_content.strip("\n") if new_content.strip() else ""
        if not cleaned:
            try:
                fget("os", os).remove(file_path)
                return True
            except Exception as _ts_exc:
                _ts_record_swallowed('install.hooks', _ts_exc)

        try:
            cls._atomic_write_text(file_path, cleaned + "\n" if cleaned else "")
            return True
        except Exception:
            return False

    @staticmethod
    def _bundled_skill_links(skills_path: str) -> List[Tuple[str, str]]:
        """(skill name, link path) for every bundled skill. The first skill is
        linked at skills_path itself, the others beside it."""
        parent = fget("os", os).path.dirname(skills_path)
        return [
            (name, skills_path if i == 0 else fget("os", os).path.join(parent, name))
            for i, name in enumerate(fget("BUNDLED_SKILLS", BUNDLED_SKILLS))
        ]

    @staticmethod
    def _skill_owned_by_tokensafe(link_path: str, name: str) -> bool:
        """True when link_path is a skill this installer put there: a symlink to
        <some tokensafe package>/skills/<name> (this one or an older install,
        e.g. under another Node version), a dangling symlink, or a marked copy.
        A user's own directory or a link to another checkout is not ours."""
        if fget("os", os).path.islink(link_path):
            resolved = fget("os", os).path.realpath(link_path)
            if not fget("os", os).path.exists(resolved):
                return True
            if fget("os", os).path.basename(resolved) != name:
                return False
            package_root = fget("os", os).path.dirname(fget("os", os).path.dirname(resolved))
            return fget("os", os).path.isfile(fget("os", os).path.join(package_root, "tokensafe", "installer.py"))
        return fget("os", os).path.isfile(fget("os", os).path.join(link_path, fget("SKILL_COPY_MARKER", SKILL_COPY_MARKER)))

    # Links the host being wired could not get; host_result() takes them.
    _link_failures: List[str] = []

    @classmethod
    def host_result(cls, name: str, ok: bool, message: str) -> Dict[str, Any]:
        """One host's outcome. MCP works without the skill files, so a failed
        link is "partial": shown as a warning, without an endless self-heal."""
        failed = list(cls._link_failures)
        cls._link_failures.clear()
        result: Dict[str, Any] = {"name": name, "success": ok, "message": message}
        if ok and failed:
            os_mod = fget("os", os)
            folder = os_mod.path.dirname(failed[0])
            result["partial"] = True
            result["message"] += (
                f"; PARTIAL: could not install {', '.join(os_mod.path.basename(p) for p in failed)} "
                f"into {folder}"
            )
            if os_mod.path.isdir(folder) and not os_mod.access(folder, os_mod.W_OK):
                result["message"] += " (no write permission: make your user the folder's owner, then run `tokensafe repair`)"
        return result

    @staticmethod
    def result_mark(item: Dict[str, Any]) -> str:
        if not item["success"]:
            return "\033[31m✖\033[0m"
        return "\033[33m⚠\033[0m" if item.get("partial") else "\033[32m✔\033[0m"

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
            skill_src = fget("os", os).path.join(fget("_asset_root", _asset_root)(), "skills", name)
            if not fget("os", os).path.isdir(skill_src):
                continue
            if i > 0 and fget("os", os).path.lexists(link_path) and not cls._skill_owned_by_tokensafe(link_path, name):
                continue
            if not cls._symlink_dir(skill_src, link_path):
                cls._link_failures.append(link_path)
                continue
            if fget("os", os).path.isdir(link_path) and not fget("os", os).path.islink(link_path):
                try:
                    with open(fget("os", os).path.join(link_path, fget("SKILL_COPY_MARKER", SKILL_COPY_MARKER)), "w", encoding="utf-8") as f:
                        f.write("Copied by the TokenSafe installer; removed by `tokensafe uninstall`.\n")
                except OSError:
                    pass
        parent = fget("os", os).path.dirname(target_path)
        for legacy in fget("LEGACY_SKILL_NAMES", LEGACY_SKILL_NAMES):
            old = fget("os", os).path.join(parent, legacy)
            if fget("os", os).path.lexists(old) and cls._skill_owned_by_tokensafe(old, legacy):
                cls._remove_path_safely(old)

    @classmethod
    def _remove_skills(cls, skills_path: Optional[str]) -> None:
        """Removes the bundled skills installed by _symlink_skill(skills_path)."""
        if not skills_path:
            return
        for i, (name, link_path) in enumerate(cls._bundled_skill_links(skills_path)):
            if i == 0 or cls._skill_owned_by_tokensafe(link_path, name):
                cls._remove_path_safely(link_path)
        parent = fget("os", os).path.dirname(skills_path)
        for legacy in fget("LEGACY_SKILL_NAMES", LEGACY_SKILL_NAMES):
            old = fget("os", os).path.join(parent, legacy)
            if fget("os", os).path.lexists(old) and cls._skill_owned_by_tokensafe(old, legacy):
                cls._remove_path_safely(old)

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
        return fget("_engine_version", _engine_version)() or "0"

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
        headings = list(fget("re", re).finditer(r"(?m)^(#{1,3})[ \t]*(.+)$", content))
        sections: List[Tuple[int, int]] = []
        for i, heading in enumerate(headings):
            if not fget("re", re).search(r"token\s*safe|proof-of-savings", heading.group(2), fget("re", re).IGNORECASE):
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
            for info in fget("AGENTS_REGISTRY", AGENTS_REGISTRY).values()
            for key in ("agents_md_path", "rules_path")
        ]
        candidates.extend(fget("os", os).path.join(fget("HOME", HOME), rel) for rel in cls._LEGACY_RULE_PATHS)
        seen, targets = set(), []
        for path in candidates:
            if not path:
                continue
            key = fget("os", os).path.normcase(fget("os", os).path.abspath(path))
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
            if not fget("os", os).path.isfile(path):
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
        text = fget("CURSOR_MDC_HEADER", CURSOR_MDC_HEADER) + cls._wrapped_rule(rule_snippet, cls._rule_version()) + "\n"
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                if f.read() == text:
                    return False
        except OSError:
            pass
        parent = fget("os", os).path.dirname(path)
        if parent:
            fget("os", os).makedirs(parent, exist_ok=True)
        if fget("os", os).path.exists(path):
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
            if not fget("os", os).path.isfile(path):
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
                    did = cls._write_cursor_rule(path, fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE))
                except OSError as exc:
                    errors[path] = str(exc)
                    continue
            else:
                if not has_marker and not cls._legacy_rule_sections(content):
                    continue
                try:
                    did, reason = cls._inject_global_rule(path, fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE), version=version)
                except OSError as exc:
                    errors[path] = str(exc)
                    continue
                if reason == "legacy-ambiguous":
                    errors[path] = "multiple unmarked TokenSafe rule sections; run `tokensafe doctor` and fix manually"
                    continue
            (changed if did else current).append(path)
        return {"changed": changed, "current": current, "errors": errors, "version": version}

    @classmethod
    def _write_agents_plugins_config(cls, project_dir: str, plugin_path: str) -> None:
        """Writes/merges .agents/plugins.json declaring the tokensafe plugin
        directory. Stored relative to the project root when the plugin lives
        inside it (team-shareable), otherwise as an absolute path."""
        config_path = fget("os", os).path.join(project_dir, ".agents", "plugins.json")
        config, err = cls._load_json_with_backup(config_path)
        if err or config is None:
            return

        abs_path = fget("os", os).path.abspath(plugin_path if fget("os", os).path.isabs(plugin_path) else fget("os", os).path.join(fget("os", os).getcwd(), plugin_path))
        if abs_path == project_dir or abs_path.startswith(project_dir + fget("os", os).sep):
            stored = fget("os", os).path.relpath(abs_path, project_dir).replace(fget("os", os).sep, "/")
        else:
            stored = abs_path

        entries = config.get("entries")
        if not isinstance(entries, list):
            entries = []
        if not any(isinstance(e, dict) and e.get("path") == stored for e in entries):
            entries.append({"path": stored})
        config["entries"] = entries
        cls._atomic_write_json(config_path, config)
