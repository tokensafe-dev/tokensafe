"""Config backup, atomic write, and wiring state mixin."""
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

class _BackupsMixin(_InstallerMixinBase):
    """Config backup, atomic write, and wiring state mixin."""

    @staticmethod
    def _wiring_state_path() -> str:
        from tokensafe.wiring_state import wiring_state_path

        return wiring_state_path()

    @classmethod
    def _read_wiring_state(cls) -> Dict[str, Any]:
        from tokensafe.wiring_state import read_wiring_state

        return read_wiring_state()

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
        state["engine_version"] = fget("_engine_version", _engine_version)()
        state["rules_version"] = (rules or {}).get("version") or cls._rule_version()
        state["updated_at"] = int(fget("time", time).time())
        if details is not None:
            state["hosts"] = {
                key: {
                    "success": bool(value.get("success")),
                    "message": value.get("message", ""),
                    "partial": bool(value.get("partial")),
                }
                for key, value in details.items()
            }
        if failures is not None:
            state["failures"] = failures
            state["last_attempt"] = int(fget("time", time).time())
        if rules is not None:
            state["rules"] = {
                "changed": rules.get("changed", []),
                "current": rules.get("current", []),
                "errors": rules.get("errors", {}),
            }
        if notice:
            state["notice"] = {"text": notice, "at": int(fget("time", time).time())}
        try:
            fget("os", os).makedirs(fget("os", os).path.dirname(cls._wiring_state_path()), exist_ok=True)
            cls._atomic_write_text(cls._wiring_state_path(), fget("json", json).dumps(state, indent=2) + "\n")
        except OSError:
            pass

    @classmethod
    def mark_wiring_notice_seen(cls, conversation_id: str) -> None:
        """Remember that this conversation already saw the repair notice."""
        from tokensafe.wiring_state import mark_wiring_notice_seen

        mark_wiring_notice_seen(conversation_id)

    @staticmethod
    def _agents_sync_marker_path() -> str:
        return fget("os", os).path.join(fget("_tokensafe_home", _tokensafe_home)(), fget("AGENTS_SYNC_MARKER", AGENTS_SYNC_MARKER))

    @classmethod
    def record_agents_synced(cls, version: Optional[str] = None) -> None:
        """Records which engine version last synchronized the agent configs."""
        version = version or fget("_engine_version", _engine_version)()
        if not version:
            return
        path = cls._agents_sync_marker_path()
        try:
            fget("os", os).makedirs(fget("os", os).path.dirname(path), exist_ok=True)
            cls._atomic_write_text(path, version + "\n")
        except OSError:
            pass

    @classmethod
    def any_agent_configured(cls) -> bool:
        for key, info in fget("AGENTS_REGISTRY", AGENTS_REGISTRY).items():
            try:
                if cls._is_agent_configured(key, info):
                    return True
            except Exception as _ts_exc:
                _ts_record_swallowed('install.backups', _ts_exc)
                continue
        return False

    @staticmethod
    def _proxy_opt_out_path() -> str:
        return fget("os", os).path.join(fget("_tokensafe_home", _tokensafe_home)(), fget("PROXY_OPT_OUT_FILE", PROXY_OPT_OUT_FILE))

    @classmethod
    def proxy_opted_out(cls) -> bool:
        return fget("os", os).path.isfile(cls._proxy_opt_out_path())

    @classmethod
    def set_proxy_opt_out(cls, opted_out: bool) -> None:
        path = cls._proxy_opt_out_path()
        try:
            if opted_out:
                fget("os", os).makedirs(fget("os", os).path.dirname(path), exist_ok=True)
                cls._atomic_write_json(path, {"opted_out": True, "at": int(fget("time", time).time()), "via": "tokensafe proxy off"})
            elif fget("os", os).path.exists(path):
                fget("os", os).unlink(path)
        except OSError:
            pass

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
                if fget("os", os).path.isdir(src):
                    continue
                if fget("os", os).path.exists(src):
                    dest = f"{first}.{i}"
                    if fget("os", os).path.isdir(dest):
                        dest = cls._free_backup_slot(first)
                    fget("os", os).replace(src, dest)
            target = first
            if fget("os", os).path.isdir(target):
                target = cls._free_backup_slot(first)
            fget("shutil", shutil).copy2(config_file, target)
        except OSError:
            pass

    @classmethod
    def _free_backup_slot(cls, first: str) -> str:
        """First `.backup[.N]` name that is neither a file nor a directory."""
        i = 1
        while i < 10 * cls.BACKUP_KEEP:
            candidate = f"{first}.{i}"
            if not fget("os", os).path.exists(candidate):
                return candidate
            i += 1
        return f"{first}.{int(fget('time', time).time())}"

    @staticmethod
    def _load_json_with_backup(config_file: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Reads a JSON config file for an edit.

        If parsing fails or root is non-dict, refuses to overwrite existing data
        and saves a .backup copy. A readable file is backed up by
        `_atomic_write_json`, only when it really changes: backing it up on every
        read rotated the user's pre-TokenSafe copy out after a few repairs."""
        if not fget("os", os).path.exists(config_file):
            return {}, None
        try:
            # utf-8-sig: PowerShell and Notepad save JSON with a BOM.
            with open(config_file, "r", encoding="utf-8-sig") as f:
                data = fget("json", json).load(f)
            if not isinstance(data, dict):
                get_installer()._backup_config(config_file)
                return None, f"Existing JSON config '{config_file}' is not an object; left untouched (.backup saved)."
            return data, None
        except Exception as e:
            get_installer()._backup_config(config_file)
            return None, f"Could not parse existing JSON config '{config_file}' ({e}); left untouched (.backup saved)."

    @staticmethod
    def _atomic_write_json(config_file: str, data: Dict[str, Any]) -> None:
        """Atomic JSON write in the file's own style.

        Keeps the existing indent, final newline and readable non-ASCII text,
        and leaves the file alone when the data did not change. A user's config
        is backed up first; TokenSafe's own state files are not."""
        indent: Any = 2
        tail = ""
        try:
            with open(config_file, "r", encoding="utf-8-sig") as existing:
                old = existing.read()
            if json.dumps(json.loads(old)) == json.dumps(data):
                return
            match = re.search(r"\n([ \t]+)\S", old)
            if match:
                indent = match.group(1)
            tail = "\n" if old.endswith("\n") else ""
        except (OSError, ValueError):
            pass
        text = json.dumps(data, indent=indent, ensure_ascii=False)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate survives only as \\uXXXX
            text = json.dumps(data, indent=indent)
        own_state = os.path.join(os.path.realpath(fget("_tokensafe_home", _tokensafe_home)()), "")
        if not os.path.realpath(config_file).startswith(own_state):
            get_installer()._backup_config(config_file)
        get_installer()._atomic_write_text(config_file, text + tail)

    @staticmethod
    def _atomic_write_text(config_file: str, content: str) -> None:
        """Write via a temp file + rename so a crash never leaves a truncated config.

        A symlinked config (dotfiles repo) is written THROUGH to its target, so
        the link survives; the original file mode is kept (a 0600 config that
        holds an apiKey must not come back 0644)."""
        target = config_file
        if fget("os", os).path.islink(config_file):
            target = fget("os", os).path.realpath(config_file)
        # Hosts watch these files: rewriting identical bytes bumps the mtime and
        # makes the host reload/re-register MCP servers for nothing. A repair
        # that changes nothing must leave the file alone.
        newline: Optional[str] = None
        try:
            with open(target, "rb") as existing:
                raw = existing.read()
            crlf = raw.count(b"\r\n")
            newline = "\r\n" if crlf * 2 > raw.count(b"\n") else "\n"
            content = content.replace("\r\n", "\n")
            if raw == content.replace("\n", newline).encode("utf-8", "surrogatepass"):
                return
        except OSError:
            pass
        parent = fget("os", os).path.dirname(target)
        if parent:
            fget("os", os).makedirs(parent, exist_ok=True)
        mode: Optional[int] = None
        try:
            import stat as _stat
            mode = _stat.S_IMODE(fget("os", os).stat(target).st_mode)
        except OSError:
            mode = None
        tmp = f"{target}.tmp.{fget('os', os).getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8", newline=newline) as f:
                f.write(content)
                f.flush()
                try:
                    fget("os", os).fsync(f.fileno())
                except OSError:
                    pass
            if mode is not None:
                try:
                    fget("os", os).chmod(tmp, mode)
                except OSError:
                    pass
            fget("os", os).replace(tmp, target)
        except BaseException:
            try:
                fget("os", os).unlink(tmp)
            except OSError:
                pass
            raise

    @classmethod
    def _wiring_backup_path(cls) -> str:
        return fget("os", os).path.join(fget("HOME", HOME), ".tokensafe", "data", cls._WIRING_BACKUP)

    @classmethod
    def _remember_wiring_value(cls, section: str, key: str, value: Optional[str]) -> None:
        """Persists a pre-TokenSafe value for `proxy off` to restore."""
        try:
            backup_path = cls._wiring_backup_path()
            fget("os", os).makedirs(fget("os", os).path.dirname(backup_path), exist_ok=True)
            backup: Dict[str, Any] = {}
            if fget("os", os).path.exists(backup_path):
                try:
                    with open(backup_path, "r", encoding="utf-8") as f:
                        loaded = fget("json", json).load(f)
                    backup = loaded if isinstance(loaded, dict) else {}
                except Exception:
                    backup = {}
            backup.setdefault(section, {})[key] = value
            cls._atomic_write_json(backup_path, backup)
        except Exception as _ts_exc:
            _ts_record_swallowed('install.backups', _ts_exc)

    @staticmethod
    def _remove_path_safely(target_path: Optional[str]) -> bool:
        """Safely removes a file, symlink, junction, or directory. Returns True if removed."""
        if not target_path:
            return False
        if fget("_is_dir_link", _is_dir_link)(target_path):
            try:
                fget("_remove_dir_link", _remove_dir_link)(target_path)
                return True
            except Exception:
                return False
        if fget("os", os).path.islink(target_path) or fget("os", os).path.isfile(target_path):
            try:
                fget("os", os).unlink(target_path)
                return True
            except Exception:
                return False
        elif fget("os", os).path.isdir(target_path):
            try:
                fget("shutil", shutil).rmtree(target_path)
                return True
            except Exception:
                return False
        return False

    @classmethod
    def _write_file_safely(cls, file_path: str, content: str):
        """Safely writes content creating parent directories."""
        parent = fget("os", os).path.dirname(file_path)
        if parent:
            fget("os", os).makedirs(parent, exist_ok=True)
        cls._atomic_write_text(file_path, content)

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
