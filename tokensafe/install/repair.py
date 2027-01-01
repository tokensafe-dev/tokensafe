"""Repair, self-heal, interactive install/uninstall, and self-update orchestrator."""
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
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple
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
    _keeps_released_root,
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
from tokensafe.install.backups import _BackupsMixin
from tokensafe.install.hooks import _HooksMixin
from tokensafe.install.hosts import _HostsMixin
from tokensafe.install.mcp_wiring import _McpWiringMixin
from tokensafe.paths import safe_getcwd


if TYPE_CHECKING:
    from tokensafe.install._types import _AgentInstallerHost as _InstallerMixinBase
else:
    _InstallerMixinBase = object

class _RepairMixin(_InstallerMixinBase):
    """Self-heal, install, uninstall, and self-update mixin."""

    @classmethod
    def _install_root(cls, explicit: bool = False) -> str:
        """Package path written into agent configs (see ensure_stable_root)."""
        return fget("ensure_stable_root", ensure_stable_root)(
            fget("PROJECT_ROOT", PROJECT_ROOT), explicit=explicit)

    @classmethod
    def _mcp_server_path(cls) -> str:
        return fget("os", os).path.join(cls._install_root(), "tokensafe", "mcp_server.py")

    @classmethod
    def self_heal_needed(cls, version: Optional[str] = None) -> bool:
        """Cheap gate: one small file read. True when the agents were last
        synchronized by a different engine version (or never recorded)."""
        if fget("os", os).environ.get("TOKENSAFE_NO_SELF_HEAL", "").strip().lower() in ("1", "true", "yes"):
            return False
        link = os.path.join(fget("_tokensafe_home", _tokensafe_home)(), STABLE_LINK_NAME)
        if _keeps_released_root(link, fget("PROJECT_ROOT", PROJECT_ROOT)):
            # Hooks and MCP servers started from a git worktree must not
            # re-wire the machine from that scratch checkout.
            return False
        version = version or fget("_engine_version", _engine_version)()
        if not version:
            return False
        if fget("_read_text_file", _read_text_file)(cls._agents_sync_marker_path()) != version:
            return True
        state = cls._read_wiring_state()
        if state.get("failures"):
            return True
        if state.get("rules_version") and state.get("rules_version") != version:
            return True
        return False

    @classmethod
    def _acquire_self_heal_lock(cls) -> Optional[str]:
        lock = fget("os", os).path.join(fget("_tokensafe_home", _tokensafe_home)(), fget("SELF_HEAL_LOCK", SELF_HEAL_LOCK))
        try:
            fget("os", os).makedirs(fget("os", os).path.dirname(lock), exist_ok=True)
        except OSError:
            return None
        for _ in range(2):
            try:
                fd = fget("os", os).open(lock, fget("os", os).O_CREAT | fget("os", os).O_EXCL | fget("os", os).O_WRONLY, 0o600)
                with fget("os", os).fdopen(fd, "w") as f:
                    f.write(f"{fget('os', os).getpid()} {int(fget('time', time).time())}\n")
                return lock
            except FileExistsError:
                try:
                    if fget("time", time).time() - fget("os", os).path.getmtime(lock) <= fget("SELF_HEAL_LOCK_STALE_SECONDS", SELF_HEAL_LOCK_STALE_SECONDS):
                        return None
                    # Atomically claim the stale lock via rename before inspecting/unlinking,
                    # avoiding a stat-then-unlink race against a concurrent acquirer.
                    claimed = f"{lock}.stale.{fget('os', os).getpid()}.{fget('time', time).monotonic_ns()}"
                    fget("os", os).replace(lock, claimed)
                except OSError:
                    continue
                try:
                    if fget("time", time).time() - fget("os", os).path.getmtime(claimed) > fget("SELF_HEAL_LOCK_STALE_SECONDS", SELF_HEAL_LOCK_STALE_SECONDS):
                        fget("os", os).unlink(claimed)
                        continue
                    try:
                        fget("os", os).link(claimed, lock)
                    except OSError:
                        pass
                    try:
                        fget("os", os).unlink(claimed)
                    except OSError:
                        pass
                    return None
                except OSError:
                    continue
            except OSError:
                return None
        return None

    @classmethod
    def _release_self_heal_lock(cls, lock: str) -> None:
        try:
            content = (fget("_read_text_file", _read_text_file)(lock) or "").strip()
            owner_pid = content.split(None, 1)[0] if content else ""
            if not owner_pid or owner_pid == str(fget("os", os).getpid()):
                fget("os", os).unlink(lock)
        except OSError:
            pass

    @classmethod
    def maybe_self_heal(cls, version: Optional[str] = None) -> Dict[str, Any]:
        """Re-syncs the configured agents once after an upgrade that bypassed
        `tokensafe update` (plain `npm i -g tokensafe@latest`).

        Never configures anything on a machine where TokenSafe was never wired
        into an agent (or was uninstalled): the marker is recorded and nothing
        else happens. Concurrent hook/MCP/CLI processes race for one lock; the
        losers skip. Prints nothing (safe for MCP stdio parents)."""
        version = version or fget("_engine_version", _engine_version)()
        from tokensafe.context_index import ContextIndex
        need_heal = cls.self_heal_needed(version)
        try:
            need_maint = ContextIndex.maintenance_needed()
        except Exception:
            need_maint = False
        if not need_heal and not need_maint:
            return {"action": "up-to-date"}
        lock = cls._acquire_self_heal_lock()
        if not lock:
            return {"action": "locked"}
        try:
            # Index compaction is versioned separately from agent wiring: it
            # must still run when only the engine's index layout changed.
            if need_maint:
                try:
                    ContextIndex.maintain_all()
                except Exception as _ts_exc:
                    _ts_record_swallowed('install.repair', _ts_exc)
            if not cls.self_heal_needed(version):
                return {"action": "up-to-date"}
            state = cls._read_wiring_state()
            last_attempt = int(state.get("last_attempt") or 0)
            if state.get("failures") and fget("time", time).time() - last_attempt < 600:
                return {"action": "deferred", "retry_in": int(600 - (fget("time", time).time() - last_attempt))}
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
            cls._release_self_heal_lock(lock)

    @classmethod
    def spawn_self_heal_background(cls, version: Optional[str] = None) -> bool:
        """Non-blocking self-heal for long-lived parents (MCP server): the
        version gate runs in-process, the sync itself in a detached child whose
        stdio is discarded, so it can never write into the MCP stdout stream."""
        try:
            if not cls.self_heal_needed(version):
                from tokensafe.context_index import ContextIndex
                if not ContextIndex.maintenance_needed():
                    return False
            # -m works for npm, .exe and pip layouts alike: an installed wheel
            # has no <package-root>/bin/tokensafe to execute.
            cmd = [fget("PYTHON_BIN", PYTHON_BIN) or fget("sys", sys).executable, "-m", "tokensafe.cli", "install", "--self-heal"]
            env = fget("os", os).environ.copy()
            env["PYTHONPATH"] = fget("PROJECT_ROOT", PROJECT_ROOT) + (fget("os", os).pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            kwargs: Dict[str, Any] = {
                "stdin": fget("subprocess", subprocess).DEVNULL,
                "stdout": fget("subprocess", subprocess).DEVNULL,
                "stderr": fget("subprocess", subprocess).DEVNULL,
                "cwd": fget("_tokensafe_home", _tokensafe_home)() if fget("os", os).path.isdir(fget("_tokensafe_home", _tokensafe_home)()) else fget("HOME", HOME),
                "env": env,
                "close_fds": True,
            }
            if fget("os", os).name == "nt":
                kwargs["creationflags"] = getattr(fget("subprocess", subprocess), "DETACHED_PROCESS", 0) | getattr(fget("subprocess", subprocess), "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True
            fget("subprocess", subprocess).Popen(cmd, **kwargs)
            return True
        except Exception:
            return False

    @staticmethod
    def _is_ci_environment(environ: Any) -> bool:
        """True when running inside a CI system where interactive stdin can hang."""
        ci_flags = (
            "CI",
            "GITHUB_ACTIONS",
            "GITLAB_CI",
            "TF_BUILD",
            "BUILDKITE",
            "CIRCLECI",
            "CONTINUOUS_INTEGRATION",
        )
        if any(str(environ.get(var, "")).strip().lower() in ("1", "true", "yes") for var in ci_flags):
            return True
        return bool(str(environ.get("JENKINS_URL", "")).strip())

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

            env = fget("os", os).environ
            if env.get("TOKENSAFE_NONINTERACTIVE", "").strip().lower() in ("1", "true", "yes"):
                return
            if not env.get("TOKENSAFE_TEST_PROMPT", "").strip():
                if cls._is_ci_environment(env):
                    return
                if "unittest" in fget("sys", sys).modules:
                    return

            has_tty = fget("sys", sys).stdin.isatty() or (fget("os", os).path.exists("/dev/tty") and fget("sys", sys).stdout.isatty())
            if not has_tty:
                print(f"  {CYAN}ℹ{RESET} Run {BOLD}tokensafe login{RESET} anytime to activate your Community license & web dashboard.\n")
                return

            def _read_input(prompt_text: str) -> str:
                fget("sys", sys).stdout.write(prompt_text)
                fget("sys", sys).stdout.flush()
                if fget("sys", sys).stdin.isatty():
                    return fget("sys", sys).stdin.readline().strip()
                if fget("os", os).path.exists("/dev/tty"):
                    with open("/dev/tty", "r") as tty_in:
                        return tty_in.readline().strip()
                raise EOFError("No interactive TTY")

            guest_limit = LicenseManager.tier_monthly_limit("guest")
            free_limit = LicenseManager.tier_monthly_limit("free")
            if context == "update":
                used_tokens = 0
                try:
                    from tokensafe.metrics import MetricsTracker
                    quota = LicenseManager.check_quota(MetricsTracker())
                    used_tokens = int(quota.get("monthly_saved", 0))
                    guest_limit = int(quota.get("monthly_limit") or guest_limit)
                except Exception:
                    used_tokens = 0
                pct = min(100.0, (used_tokens / guest_limit) * 100) if guest_limit > 0 else 0.0
                try:
                    from tokensafe.version_checker import CURRENT_VERSION
                    ver_label = f"v{CURRENT_VERSION}"
                except Exception:
                    ver_label = ""
                header_text = f"⚡ TOKENSAFE UPDATED {ver_label} ⚡".strip()

                print(f"\n{BOLD}{CYAN}╔════════════════════════════════════════════════════════════════════╗{RESET}")
                print(f"{BOLD}{CYAN}║{header_text.center(68)}║{RESET}")
                print(f"{BOLD}{CYAN}╚════════════════════════════════════════════════════════════════════╝{RESET}\n")
                print(f"  • Current Status:  Local Guest ({guest_limit:,} tokens/month)  [{GREEN}Active Now{RESET}]")
                print(f"  • Monthly Usage:   {used_tokens:,} / {guest_limit:,} tokens used ({pct:.1f}%)\n")
                print("  Connect your free account to unlock:")
                print(f"  ✔ {free_limit:,} free tokens every month (10x boost)")
                print("  ✔ Cloud Web Dashboard & live analytics (tokensafe.dev/dashboard)")
                print("  ✔ Full code search & AST slicing across all AI agents\n")

                answer = _read_input(f"  {CYAN}→ Activate your free {free_limit // 1000}k Community license now? [{GREEN}Y{RESET}/n]: {RESET}").lower()
                if answer in ("", "y", "yes"):
                    from tokensafe.cli import main as cli_main
                    cli_main(["login"])
                else:
                    # Strict 1-step polite decline (no nagging on update)
                    print(f"\n  {CYAN}ℹ{RESET} Continuing in Guest Mode ({guest_limit:,} tokens/mo limit).")
                    print(f"    Run {BOLD}tokensafe login{RESET} anytime in your terminal to unlock {free_limit:,} free tokens/mo!\n")
                return

            print(f"\n{BOLD}{CYAN}╔════════════════════════════════════════════════════════════════════╗{RESET}")
            print(f"{BOLD}{CYAN}║                  ⚡ TOKENSAFE TIERS & LIMITS                      ║{RESET}")
            print(f"{BOLD}{CYAN}╚════════════════════════════════════════════════════════════════════╝{RESET}\n")
            print(f"  • Local Guest (No account):    {guest_limit:,} tokens/month  [{GREEN}Active Now{RESET}]")
            print(f"  • Free Community Account:     {free_limit:,} tokens/month  ({CYAN}10x Boost + Dashboard{RESET})\n")
            print("  Authorizing takes 5 seconds (opens your browser) and gives you:")
            print(f"  ✔ {free_limit:,} free tokens every month")
            print("  ✔ Cloud Web Dashboard & live analytics (tokensafe.dev/dashboard)")
            print("  ✔ Full code search (scoped_search) & AST slicing\n")

            answer = _read_input(f"  {CYAN}→ Activate your free {free_limit // 1000}k Community license now? [{GREEN}Y{RESET}/n]: {RESET}").lower()
            if answer in ("", "y", "yes"):
                from tokensafe.cli import main as cli_main
                cli_main(["login"])
            else:
                # Intelligent One-More-Chance nudge highlighting quick exhaustion of guest quota
                print(f"\n  {YELLOW}⚠️  Are you sure?{RESET} In Guest mode, optimizations pause after only {guest_limit:,} tokens (~1-2 days of coding).")
                second_chance = _read_input(f"  {CYAN}→ Connect your free account now for {free_limit:,} tokens/month? [{GREEN}y{RESET}/N]: {RESET}").lower()
                if second_chance in ("y", "yes"):
                    from tokensafe.cli import main as cli_main
                    cli_main(["login"])
                else:
                    print(f"\n  {CYAN}ℹ{RESET} Continuing in Guest Mode ({guest_limit:,} tokens/mo limit).")
                    print(f"    Run {BOLD}tokensafe login{RESET} anytime in your terminal to unlock {free_limit:,} free tokens/mo!\n")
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
        except Exception as _ts_exc:
            _ts_record_swallowed('install.repair', _ts_exc)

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
            project_dir = fget("os", os).getcwd()
        project_dir = fget("os", os).path.abspath(project_dir)

        rule_files = [
            fget("os", os).path.join(project_dir, "AGENTS.md"),
            fget("os", os).path.join(project_dir, "CLAUDE.md"),
            fget("os", os).path.join(project_dir, ".cursorrules"),
            fget("os", os).path.join(project_dir, ".windsurfrules"),
            fget("os", os).path.join(project_dir, ".clinerules"),
            fget("os", os).path.join(project_dir, ".github", "copilot-instructions.md"),
            fget("os", os).path.join(project_dir, ".cursor", "rules", "tokensafe.mdc"),
        ]

        # Rules dedup: only a CURRENT global block lets project files shrink to
        # the pointer. A stale global block must never displace the full rule.
        project_rule = fget("POINTER_RULE", POINTER_RULE) if cls._global_rule_current() else fget("UNIFIED_TOKENSAFE_RULE", UNIFIED_TOKENSAFE_RULE)

        created = []
        for rf in rule_files:
            try:
                if rf.endswith(".mdc"):
                    cls._write_cursor_rule(rf, project_rule)
                else:
                    cls._inject_global_rule(rf, project_rule)
                created.append(fget("os", os).path.relpath(rf, project_dir))
            except Exception as _ts_exc:
                _ts_record_swallowed('install.repair', _ts_exc)

        # Also inject project-local .cursor/mcp.json
        cursor_mcp = fget("os", os).path.join(project_dir, ".cursor", "mcp.json")
        try:
            fget("os", os).makedirs(fget("os", os).path.dirname(cursor_mcp), exist_ok=True)
            # Idempotency exception: when the project ALREADY carries a
            # tokensafe entry (committed by the repo authors or injected
            # earlier), leave it verbatim — rewriting the machine-specific
            # PYTHON_BIN command churns tracked project files on every
            # `install --all` run (the tokensafe repo itself shipped exactly
            # this dirt: a .cursor/mcp.json diff + .backup after each run).
            already_present = False
            try:
                with open(cursor_mcp, "r", encoding="utf-8") as f:
                    loaded = fget("json", json).load(f)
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
                        "command": fget("PYTHON_BIN", PYTHON_BIN),
                        "args": [cls._mcp_server_path()]
                    }
                    data["mcpServers"].pop("tokensafe-mcp", None)
                    cls._atomic_write_json(cursor_mcp, data)
                    created.append(".cursor/mcp.json")
        except Exception as _ts_exc:
            _ts_record_swallowed('install.repair', _ts_exc)

        if agents_plugin_path:
            cls._write_agents_plugins_config(project_dir, agents_plugin_path)
            created.append(".agents/plugins.json")

        try:
            from tokensafe.paths import ensure_tokensafe_gitignore
            if ensure_tokensafe_gitignore(project_dir):
                created.append(".gitignore (.tokensafe/ registered)")
        except Exception as _ts_exc:
            _ts_record_swallowed('install.repair', _ts_exc)

        return {
            "success": True,
            "project_dir": project_dir,
            "created_rules": created
        }

    _PROJECT_MARKERS = (".git", "package.json", "pyproject.toml", "Cargo.toml", "go.mod", "AGENTS.md", "CLAUDE.md")

    @classmethod
    def _looks_like_project(cls, path: str) -> bool:
        """True only for a directory that is plausibly a user's project.

        Inno runs `setup --all` with System32 as the working directory; without
        this guard install_project tried (and silently failed) to write rule
        files there, and never touched the user's repositories."""
        if not path or not fget("os", os).path.isdir(path):
            return False
        return any(fget("os", os).path.exists(fget("os", os).path.join(path, marker)) for marker in cls._PROJECT_MARKERS)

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
                    if not h_ok:
                        ok = False
                        failures[f"{key}:hooks"] = h_msg
                else:
                    failures[key] = msg
            except Exception as exc:
                ok, msg = cls._host_wiring_outcome(exc)
                if not ok:
                    failures[key] = msg
            results[key] = cls.host_result(info["name"], ok, msg)
        cls._refresh_gemini_cli_mcp()
        rules = cls._refresh_global_rules()
        for path, err in (rules.get("errors") or {}).items():
            failures[f"rules:{path}"] = err
        cls._write_wiring_state(details=results, rules=rules, failures=failures,
                                clear_notice=True)
        # Also configure project rules and ensure zero-footprint tokensafe-ui companion CLI
        cls._ensure_tokensafe_ui_global(install_if_missing=True)
        cwd = safe_getcwd()
        engine_root = fget("os", os).path.normcase(fget("os", os).path.abspath(fget("PROJECT_ROOT", PROJECT_ROOT)))
        if cwd and fget("os", os).path.normcase(fget("os", os).path.abspath(cwd)) == engine_root:
            # The installer runs `install --all` from {app}; never write project
            # rule files into the installed engine tree.
            proj_res: Dict[str, Any] = {"created_rules": []}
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
                    if not h_ok:
                        ok = False
                        failures[f"{key}:hooks"] = h_msg
                else:
                    failures[key] = msg
            except Exception as exc:
                ok, msg = cls._host_wiring_outcome(exc)
                if not ok:
                    failures[key] = msg
            results[key] = cls.host_result(info["name"], ok, msg)
        cls._refresh_gemini_cli_mcp()
        rules = cls._refresh_global_rules()
        for path, err in (rules.get("errors") or {}).items():
            failures[f"rules:{path}"] = err
        project_rules: List[str] = []
        if include_project:
            target = project_dir or safe_getcwd()
            if cls._looks_like_project(target):
                project_rules = cls.install_project(target).get("created_rules", [])
        notice = None
        if not failures and not any(item.get("partial") for item in results.values()):
            version = fget("_engine_version", _engine_version)() or ""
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
                    msg = f"{msg}; {h_msg}"
                    if not h_ok:
                        ok = False
                item = cls.host_result(name, ok, msg)
                print(f"  {cls.result_mark(item)} \033[1m{name}\033[0m: {item['message']}")
                installed_count += bool(ok)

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
            project_dir = fget("os", os).getcwd()
        project_dir = fget("os", os).path.abspath(project_dir)

        rule_files = [
            fget("os", os).path.join(project_dir, "AGENTS.md"),
            fget("os", os).path.join(project_dir, "CLAUDE.md"),
            fget("os", os).path.join(project_dir, ".cursorrules"),
            fget("os", os).path.join(project_dir, ".windsurfrules"),
            fget("os", os).path.join(project_dir, ".clinerules"),
            fget("os", os).path.join(project_dir, ".github", "copilot-instructions.md"),
        ]
        cleaned = []
        for rf in rule_files:
            try:
                if cls._remove_global_rule(rf):
                    cleaned.append(fget("os", os).path.relpath(rf, project_dir))
            except Exception as _ts_exc:
                _ts_record_swallowed('install.repair', _ts_exc)

        # Remove .cursor/rules/tokensafe.mdc if present
        cursor_mdc = fget("os", os).path.join(project_dir, ".cursor", "rules", "tokensafe.mdc")
        if cls._remove_path_safely(cursor_mdc):
            cleaned.append(".cursor/rules/tokensafe.mdc")

        # Clean project-local .cursor/mcp.json
        cursor_mcp = fget("os", os).path.join(project_dir, ".cursor", "mcp.json")
        if fget("os", os).path.exists(cursor_mcp):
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
                            fget("os", os).remove(cursor_mcp)
                        else:
                            cls._atomic_write_json(cursor_mcp, data)
                        cleaned.append(".cursor/mcp.json")
            except Exception as _ts_exc:
                _ts_record_swallowed('install.repair', _ts_exc)

        # Clean .agents/plugins.json
        agents_plugins = fget("os", os).path.join(project_dir, ".agents", "plugins.json")
        if fget("os", os).path.exists(agents_plugins):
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
                            fget("os", os).remove(agents_plugins)
                        else:
                            cls._atomic_write_json(agents_plugins, data)
                        cleaned.append(".agents/plugins.json")
            except Exception as _ts_exc:
                _ts_record_swallowed('install.repair', _ts_exc)

        # Clean .gitignore
        root_gitignore = fget("os", os).path.join(project_dir, ".gitignore")
        if fget("os", os).path.isfile(root_gitignore):
            try:
                with open(root_gitignore, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                new_lines = [
                    line for line in lines
                    if not line.strip().startswith((".tokensafe", "!.tokensafe/", "/.tokensafe", "!/.tokensafe/"))
                    and not ("TokenSafe" in line and ("runtime" in line or "metric" in line or "cache" in line))
                ]
                if len(new_lines) != len(lines):
                    cls._atomic_write_text(root_gitignore, "".join(new_lines))
                    cleaned.append(".gitignore")
            except Exception as _ts_exc:
                _ts_record_swallowed('install.repair', _ts_exc)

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
        cwd = safe_getcwd()
        proj_report: Dict[str, Any] = cls.uninstall_project(cwd) if cwd else {}

        purged = False
        if purge:
            try:
                from tokensafe.paths import resolve_data_dir
                d_dir = resolve_data_dir()
                if fget("os", os).path.isdir(d_dir):
                    fget("shutil", shutil).rmtree(d_dir, ignore_errors=True)
                ts_home = fget("_tokensafe_home", lambda: fget("os", os).path.join(fget("HOME", HOME), ".tokensafe"))()
                current_link = fget("os", os).path.join(ts_home, "current")
                if fget("os", os).path.lexists(current_link):
                    # Remove the symlink/junction before rmtree so Python 3.10-3.11
                    # on Windows never follows it into the target repo or package.
                    from tokensafe.install._shared import _remove_dir_link
                    _remove_dir_link(current_link)
                if fget("os", os).path.isdir(ts_home):
                    fget("shutil", shutil).rmtree(ts_home, ignore_errors=True)
                purged = True
            except Exception as _ts_exc:
                _ts_record_swallowed('install.repair', _ts_exc)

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
        cwd = safe_getcwd()
        proj_rep: Dict[str, Any] = cls.uninstall_project(cwd) if cwd else {}
        if proj_rep.get("cleaned_rules"):
            print(f"\n\033[32m✔ Cleaned project rules from: {', '.join(proj_rep['cleaned_rules'])}\033[0m")

        if purge:
            try:
                from tokensafe.paths import resolve_data_dir
                d_dir = resolve_data_dir()
                if fget("os", os).path.isdir(d_dir):
                    fget("shutil", shutil).rmtree(d_dir, ignore_errors=True)
                ts_home = fget("_tokensafe_home", lambda: fget("os", os).path.join(fget("HOME", HOME), ".tokensafe"))()
                current_link = fget("os", os).path.join(ts_home, "current")
                if fget("os", os).path.lexists(current_link):
                    # Remove the symlink/junction before rmtree so Python 3.10-3.11
                    # on Windows never follows it into the target repo or package.
                    from tokensafe.install._shared import _remove_dir_link
                    _remove_dir_link(current_link)
                if fget("os", os).path.isdir(ts_home):
                    fget("shutil", shutil).rmtree(ts_home, ignore_errors=True)
                print("  \033[32m✔\033[0m Local data directory purged (~/.tokensafe)")
            except Exception as _ts_exc:
                _ts_record_swallowed('install.repair', _ts_exc)

        print(f"\n\033[32m\033[1m✅ TokenSafe uninstalled from {uninstalled_count} agent(s)!\033[0m")
        print("   To completely remove the CLI, run:\n     npm uninstall -g @tokensafe/cli   (or pip uninstall tokensafe)\n")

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
            fget("os", os).makedirs(data_dir, exist_ok=True)
            with open(fget("os", os).path.join(data_dir, ".mcp_reload"), "w", encoding="utf-8") as f:
                f.write(str(fget("time", time).time()))
        except Exception as _ts_exc:
            _ts_record_swallowed('install.repair', _ts_exc)

        if not kill_running:
            return 0
        if stale_only:
            try:
                from tokensafe import mcp_status
                from tokensafe.version_checker import CURRENT_VERSION
                stopped = 0
                for record in mcp_status.stale_servers(CURRENT_VERSION, fget("PROJECT_ROOT", PROJECT_ROOT), include_unregistered=False):
                    pid = int(record.get("pid") or 0)
                    if pid in (fget("os", os).getpid(), fget("os", os).getppid()):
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
            if fget("os", os).name == "nt":
                return mcp_status.stop_all()
            for record in mcp_status.list_servers():
                pid = int(record.get("pid") or 0)
                if pid in (fget("os", os).getpid(), fget("os", os).getppid()):
                    continue
                if mcp_status.terminate(pid):
                    restarted += 1
        except Exception as _ts_exc:
            _ts_record_swallowed('install.repair', _ts_exc)
        try:
            res = fget("subprocess", subprocess).run(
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
                    if pid in (fget("os", os).getpid(), fget("os", os).getppid()) or pid <= 1:
                        continue
                    if cls._is_tokensafe_mcp_command(parts[1]):
                        target_pids.append(pid)
        except Exception:
            return restarted
        for pid in target_pids:
            try:
                fget("os", os).kill(pid, fget("signal", signal).SIGTERM)
                restarted += 1
            except (ProcessLookupError, PermissionError, OSError):
                continue
        if restarted:
            fget("time", time).sleep(0.2)
        return restarted

    @staticmethod
    def _semver_dir_key(name: str) -> Tuple[int, ...]:
        """Parses a version directory name like 'v24.14.0' into a numeric sort key."""
        parts = fget("re", re).findall(r"\d+", name or "")
        return tuple(int(p) for p in parts[:4]) if parts else (0,)

    @staticmethod
    def _npm_subprocess_env(npm_bin: str) -> Dict[str, str]:
        """Builds an env where `#!/usr/bin/env node` resolves the sibling node binary.

        Under `do shell script` + login shell, nvm's bin dir is missing from PATH
        or shadowed by `/usr/local/bin`. Running `<nvm>/bin/npm` without its own
        bin directory first on PATH causes `env node` to execute `/usr/local/bin/node`,
        making npm look at `/usr/local/lib` instead of the nvm prefix.
        """
        env = fget("os", os).environ.copy()
        bin_dir = fget("os", os).path.dirname(fget("os", os).path.abspath(npm_bin))
        if bin_dir:
            current_path = env.get("PATH", "")
            path_parts = [p for p in current_path.split(fget("os", os).pathsep) if p]
            if not path_parts or fget("os", os).path.normpath(path_parts[0]) != fget("os", os).path.normpath(bin_dir):
                env["PATH"] = f"{bin_dir}{fget('os', os).pathsep}{current_path}" if current_path else bin_dir
        return env

    @staticmethod
    def _find_npm_candidates(home: Optional[str] = None) -> List[str]:
        """Discovers all executable npm binaries across PATH, project prefix, nvm, fnm, volta, and system dirs."""
        base = home or fget("HOME", HOME)
        raw_candidates: List[str] = []

        # 1. If running out of an npm node_modules install, include its own bin/npm first.
        if fget("os", os).path.basename(fget("os", os).path.dirname(fget("PROJECT_ROOT", PROJECT_ROOT))) == "node_modules":
            nm_parent = fget("os", os).path.dirname(fget("os", os).path.dirname(fget("PROJECT_ROOT", PROJECT_ROOT)))
            if fget("os", os).path.basename(nm_parent) == "lib":
                prefix = fget("os", os).path.dirname(nm_parent)
                raw_candidates.append(fget("os", os).path.join(prefix, "bin", "npm"))
            else:
                raw_candidates.append(fget("os", os).path.join(nm_parent, "npm.cmd"))
                raw_candidates.append(fget("os", os).path.join(nm_parent, "bin", "npm"))

        # 2. PATH-resolved npm (note: on macOS login shells this may be /usr/local/bin/npm
        # shadowing nvm, so we must NOT stop after checking only this one).
        for exe in ("npm", "npm.cmd"):
            found = fget("shutil", shutil).which(exe)
            if found:
                raw_candidates.append(found)

        # 3. nvm Node installations (newest semver first).
        nvm_dir = fget("os", os).path.join(base, ".nvm", "versions", "node")
        try:
            if fget("os", os).path.isdir(nvm_dir):
                for version_dir in sorted(
                    fget("os", os).listdir(nvm_dir),
                    key=AgentInstaller._semver_dir_key,
                    reverse=True,
                ):
                    raw_candidates.append(fget("os", os).path.join(nvm_dir, version_dir, "bin", "npm"))
        except OSError:
            pass

        # 4. Other popular Node version managers + system/Homebrew locations.
        raw_candidates.append(fget("os", os).path.join(base, ".volta", "bin", "npm"))
        raw_candidates.append(fget("os", os).path.join(base, ".nodenv", "shims", "npm"))
        raw_candidates.append(fget("os", os).path.join(base, ".fnm", "aliases", "default", "bin", "npm"))
        fnm_versions = fget("os", os).path.join(base, ".local", "share", "fnm", "node-versions")
        try:
            if fget("os", os).path.isdir(fnm_versions):
                for version_dir in sorted(
                    fget("os", os).listdir(fnm_versions),
                    key=AgentInstaller._semver_dir_key,
                    reverse=True,
                ):
                    raw_candidates.append(fget("os", os).path.join(fnm_versions, version_dir, "installation", "bin", "npm"))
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
            norm = fget("os", os).path.normpath(fget("os", os).path.abspath(cand))
            if norm in seen:
                continue
            if fget("os", os).path.isfile(cand) and fget("os", os).access(cand, fget("os", os).X_OK):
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
        cmd = fget("os", os).path.join(bin_dir, "tokensafe.cmd")
        steps = []
        # Default-on like every other install path, but never over the brake that
        # promises to leave the machine untouched.
        if fget("os", os).environ.get("TOKENSAFE_PROXY_DISABLED", "").strip().lower() not in ("1", "true", "yes"):
            steps.append(("proxy on", ["proxy", "on"], 600))
        if restart_mcp:
            steps.append(("MCP restart", ["repair", "--restart-mcp"], 300))
        run_base: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "stdin": fget("subprocess", subprocess).DEVNULL,
        }
        create_no_window = getattr(fget("subprocess", subprocess), "CREATE_NO_WINDOW", 0)
        if create_no_window:
            run_base["creationflags"] = create_no_window
        for label, args, timeout in steps:
            print(f"  Re-claiming with the new engine: {label} ...", flush=True)
            try:
                fget("subprocess", subprocess).run([cmd, *args], timeout=timeout, **run_base)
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

        Runs from the home directory: npm replaces the package tree, and an
        update started inside it (or in an already deleted folder) lost its
        working directory, so npm and every later step failed.
        """
        cwd = safe_getcwd()
        try:
            os.chdir(fget("HOME", HOME))
        except OSError:
            pass
        try:
            cls._self_update(cwd, yes=yes, restart_mcp=restart_mcp)
        finally:
            if cwd and os.path.isdir(cwd):
                os.chdir(cwd)

    @classmethod
    def _self_update(cls, cwd: str, yes: bool, restart_mcp: bool) -> None:
        print(f"\n{BOLD}{CYAN}╔════════════════════════════════════════════════════════════════════╗{RESET}")
        print(f"{BOLD}{CYAN}║             ⚡ TOKENSAFE ONE-CLICK SELF-UPDATE ⚡                 ║{RESET}")
        print(f"{BOLD}{CYAN}╚════════════════════════════════════════════════════════════════════╝{RESET}\n")

        # 0. Inno Setup installs cannot be replaced through npm/pip: download
        # the pinned Setup and run it silently, then exit (the on-disk engine
        # was replaced under this process).
        if fget("os", os).name == "nt":
            from tokensafe import install_hygiene
            if install_hygiene.is_exe_install():
                result = install_hygiene.update_exe(yes=yes)
                action = result.get("action")
                if result.get("ok") and action == "up-to-date":
                    print(f"  {GREEN}✔{RESET} TokenSafe v{result.get('version')} is already current.")
                elif result.get("ok") and action == "installed":
                    print(f"  {GREEN}✔{RESET} TokenSafe v{result.get('version')} installed.")
                    cls._reclaim_after_exe_update(restart_mcp=restart_mcp)
                    print(f"  {CYAN}→{RESET} Restart your agent host to load the new engine.", flush=True)
                    install_hygiene.flush_console_input()
                    fget("sys", sys).exit(0)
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
        is_git_clone = fget("os", os).path.isdir(fget("os", os).path.join(fget("PROJECT_ROOT", PROJECT_ROOT), ".git"))
        if is_git_clone and fget("PROJECT_ROOT", PROJECT_ROOT).endswith((".tokensafe", "agy-token-optimizer")):
            print(f"  {CYAN}→{RESET} Detected local repository at {PROJECT_ROOT}. Pulling latest changes...")
            try:
                res = fget("subprocess", subprocess).run(["git", "pull", "--quiet"], cwd=fget("PROJECT_ROOT", PROJECT_ROOT), capture_output=True, text=True, timeout=10)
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
            norm_seen = {fget("os", os).path.normpath(fget("os", os).path.abspath(p)) for p in npm_candidates}
            if fget("os", os).path.normpath(fget("os", os).path.abspath(primary_npm)) not in norm_seen:
                npm_candidates.insert(0, primary_npm)

            found_npm_install = False
            for npm_bin in npm_candidates:
                npm_env = cls._npm_subprocess_env(npm_bin)
                try:
                    res = fget("subprocess", subprocess).run(
                        [npm_bin, "list", "-g", "--depth=0", "tokensafe"],
                        env=npm_env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    if "tokensafe@" in (res.stdout or ""):
                        found_npm_install = True
                        print(f"  {CYAN}→{RESET} Updating global npm package via {npm_bin} (npm install -g tokensafe@latest)...")
                        up_res = fget("subprocess", subprocess).run(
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
        pip_cmds: List[List[str]] = [[fget("sys", sys).executable, "-m", "pip"]]
        pip_bin = fget("shutil", shutil).which("pip3") or fget("shutil", shutil).which("pip")
        if pip_bin:
            pip_cmds.append([pip_bin])
        upgraded_pip = False
        seen_pip_bins: Set[str] = set()
        for pip_base in pip_cmds:
            if upgraded_pip:
                break
            try:
                res = fget("subprocess", subprocess).run([*pip_base, "list"], capture_output=True, text=True, timeout=15)
                if "tokensafe" in (res.stdout or ""):
                    # pip caches PyPI's simple index for ~10 minutes: right after
                    # a release `--upgrade` can answer "already satisfied" from the
                    # stale page and silently keep the old version. Bypass the cache
                    # and report the version that actually landed on disk.
                    print(f"  {CYAN}→{RESET} Updating Python package ({' '.join(pip_base)} install --upgrade --no-cache-dir tokensafe)...")
                    up_res = fget("subprocess", subprocess).run(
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
                    res = fget("subprocess", subprocess).run([npm_bin, "list", "-g", "--depth=0", pkg], env=npm_env, capture_output=True, text=True, timeout=10)
                    if f"{pkg}@" in (res.stdout or ""):
                        print(f"    {CYAN}→{RESET} Updating global {pkg} ({npm_bin} install -g {pkg}@latest)...")
                        up_res = fget("subprocess", subprocess).run([npm_bin, "install", "-g", f"{pkg}@latest"], env=npm_env, capture_output=True, text=True, timeout=120)
                        if up_res.returncode == 0:
                            print(f"    {GREEN}✔{RESET} {pkg} upgraded successfully.")
                except Exception as _ts_exc:
                    _ts_record_swallowed('install.repair', _ts_exc)

        # The Python backend runtime is installed per project from git
        # (`tokensafe-backend-python @ git+…`), not as a global pip distribution —
        # there is no `tokensafe-python` package to upgrade here.

        # Project-level dependencies update (if inside a TokenSafe project)
        for cand_pkg in ([os.path.join(cwd, "package.json"), os.path.join(cwd, "frontend", "package.json")] if cwd else []):
            if fget("os", os).path.isfile(cand_pkg):
                try:
                    with open(cand_pkg, "r", encoding="utf-8") as f:
                        txt = f.read()
                    if "tokensafe-ui" in txt:
                        pdir = fget("os", os).path.dirname(cand_pkg)
                        pm = "pnpm" if fget("shutil", shutil).which("pnpm") else ("npm" if fget("shutil", shutil).which("npm") else None)
                        if pm:
                            print(f"    {CYAN}→{RESET} Updating local tokensafe-ui in {pdir} ({pm} update tokensafe-ui)...")
                            fget("subprocess", subprocess).run([pm, "update", "tokensafe-ui"], cwd=pdir, capture_output=True, text=True, timeout=60)
                            print(f"    {GREEN}✔{RESET} Local tokensafe-ui updated.")
                except Exception as _ts_exc:
                    _ts_record_swallowed('install.repair', _ts_exc)

        # Per-project Python backend installs come from git; nothing global to update.

        # 4. Re-synchronize active/configured agents using the FRESHLY upgraded binary when available
        # (so plugins, hooks, skills, and rules come from the new release instead of the old process).
        print(f"\n  {CYAN}→{RESET} Re-synchronizing AI Agent plugins, hooks, MCP configs & rules...")
        fresh_bin = None
        for npm_bin in upgraded_npm_bins:
            cand_bin = fget("os", os).path.join(fget("os", os).path.dirname(npm_bin), "tokensafe.cmd" if fget("os", os).name == "nt" else "tokensafe")
            if fget("os", os).path.isfile(cand_bin) and fget("os", os).access(cand_bin, fget("os", os).X_OK):
                fresh_bin = cand_bin
                break
        if not fresh_bin:
            fresh_bin = fget("shutil", shutil).which("tokensafe")

        agents = cls.detect_available_agents()
        synced_count = 0
        if fresh_bin and (upgraded_npm_bins or upgraded_pip) and agents:
            try:
                sync_env = cls._npm_subprocess_env(fresh_bin)
                ref_res = fget("subprocess", subprocess).run(
                    [fresh_bin, "install", "--refresh"],
                    env=sync_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if ref_res.returncode == 0:
                    m_cnt = fget("re", re).search(r"Synchronized\s+(\d+)", ref_res.stdout or "")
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
                        msg = f"{msg}; {h_msg}"
                        if not h_ok:
                            ok = False
                    if ok:
                        print(f"    {GREEN}✔{RESET} {info['name']}: {msg}")
                        synced_count += 1
                    else:
                        print(f"    {YELLOW}⚠{RESET} {info['name']}: {msg}")

        # 5. Refresh local version cache and report the newly installed version in a fresh process
        try:
            from tokensafe.paths import resolve_data_dir
            cache_file = fget("os", os).path.join(resolve_data_dir(), "version_cache.json")
            if fget("os", os).path.exists(cache_file):
                fget("os", os).remove(cache_file)
        except Exception as _ts_exc:
            _ts_record_swallowed('install.repair', _ts_exc)
        try:
            tokensafe_bin = fresh_bin or fget("shutil", shutil).which("tokensafe")
            sync_cmd = [tokensafe_bin, "version", "--check"] if tokensafe_bin else [fget("sys", sys).executable, fget("os", os).path.join(fget("PROJECT_ROOT", PROJECT_ROOT), "tokensafe", "cli.py"), "version", "--check"]
            check_env: Optional[Dict[str, str]] = cls._npm_subprocess_env(tokensafe_bin) if tokensafe_bin else None
            fget("subprocess", subprocess).run(sync_cmd, env=check_env, capture_output=True, text=True, timeout=5)
        except Exception as _ts_exc:
            _ts_record_swallowed('install.repair', _ts_exc)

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



class AgentInstaller(
    _HostsMixin,
    _BackupsMixin,
    _HooksMixin,
    _McpWiringMixin,
    _RepairMixin,
):
    """Manages multi-agent detection and configuration injection."""


def main():
    args = fget("sys", sys).argv[1:]
    if args and args[0] in ("update", "--update", "upgrade", "--upgrade"):
        AgentInstaller.self_update()
    else:
        AgentInstaller.run_interactive()

