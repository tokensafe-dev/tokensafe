"""Auto-modularized CLI command handlers for ``tokensafe.cli``."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

from typing import Any, List

import json
import sys
import time
from typing import List


def _print_partial(agents: Any) -> None:
    for item in agents.values():
        if item.get("partial"):
            print(f"  \033[33m⚠\033[0m {item['name']}: {item['message']}")


def _run_config_command(args: List[str]) -> None:
    """`tokensafe config`: show/path/set/unset/restore for data/config.json.

    Every write is snapshotted first, so a `set` is reversible: the file is
    small, and settings are exactly the edits a user cannot diff by hand.
    """
    from tokensafe import config_store

    as_json = "--json" in args
    positional = [a for a in args[1:] if not a.startswith("-")]
    sub = positional[0] if positional else "show"

    if sub in ("show", "list"):
        raw, overrides = config_store.effective_config()
        effective = {k: raw.get(k) for k in config_store.CONFIG_KEYS}
        if as_json:
            print(json.dumps({
                "path": config_store.config_path(),
                "config": effective,
                "env_overrides": [o for o in overrides if o["wins"]],
                "snapshots": len(config_store.list_snapshots()),
            }, indent=2, ensure_ascii=False))
            return
        print("\n\033[1m\033[36m\u26a1 TOKENSAFE CONFIG \u26a1\033[0m\n")
        print(f"  File: \033[2m{config_store.config_path()}\033[0m")
        for key in config_store.CONFIG_KEYS:
            value = effective.get(key)
            shown = "(unset)" if value in (None, "") else str(value)
            winner = next((o for o in overrides if o["key"] == key and o["wins"]), None)
            source = f"  \033[33m\u2190 {winner['var']} wins\033[0m" if winner else ""
            print(f"  {key:<22} {shown}{source}")
        snapshots = len(config_store.list_snapshots())
        print(f"  \033[2mSnapshots: {snapshots} (tokensafe config restore --list)\033[0m\n")
        return

    if sub == "path":
        print(config_store.config_path())
        return

    if sub in ("set", "unset"):
        if len(positional) < 2 or (sub == "unset" and len(positional) > 2):
            print("Usage: tokensafe config set KEY VALUE | unset KEY")
            sys.exit(1)
        key = positional[1]
        text = " ".join(positional[2:]) if sub == "set" else ""
        try:
            value = config_store.parse_value(key, text)
        except ValueError as exc:
            print(f"\n\033[31m\u2716 {exc}\033[0m\n")
            sys.exit(1)
        before = config_store.read_config().get(key)
        try:
            config_store.write_config({key: value}, reason=f"cli {sub} {key}")
        except Exception as exc:
            print(f"\n\033[31m\u2716 could not write {config_store.config_path()}: {exc}\033[0m\n")
            sys.exit(1)
        if as_json:
            print(json.dumps({"key": key, "before": before, "after": value,
                              "path": config_store.config_path()}, indent=2, ensure_ascii=False))
            return
        shown = "(unset)" if value is None else str(value)
        previous = "(unset)" if before is None else before
        print(f"  \033[32m\u2714\033[0m {key} = {shown}  \033[2m(previous: {previous})\033[0m")
        _raw, overrides = config_store.effective_config()
        winner = next((o for o in overrides if o["key"] == key and o["wins"]), None)
        if winner:
            # The file is written, but the env var still wins at runtime:
            # stopping at "done" would be the lie.
            print(f"  \033[33m\u26a0 {winner['var']}={winner['value']} overrides it in this shell.\033[0m")
        print("  \033[2mUndo with: tokensafe config restore\033[0m")
        return

    if sub == "restore":
        if "--list" in args:
            snapshots = config_store.list_snapshots()
            if as_json:
                print(json.dumps(snapshots, indent=2, ensure_ascii=False))
                return
            if not snapshots:
                print("\n  \033[33mNo snapshots yet\033[0m \u2014 one is written before every change.\n")
                return
            print("")
            for item in snapshots:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(item["saved_at"]))
                reason = item["reason"] or "config change"
                print(f"  {item['id']}  {when}  {reason:<28} keys: {', '.join(item['keys']) or '-'}")
            print("")
            return
        wanted = positional[1] if len(positional) > 1 else ""
        try:
            result = config_store.restore(wanted)
        except FileNotFoundError:
            print("\n  \033[33mNo snapshots to restore\033[0m\n")
            sys.exit(1)
        except ValueError as exc:
            print(f"\n\033[31m\u2716 {exc}\033[0m\n")
            sys.exit(1)
        if as_json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return
        print(f"  \033[32m\u2714\033[0m restored {config_store.config_path()} from {result['restored_from']}")
        print("  \033[2mThe pre-restore state was snapshotted too, so `config restore` undoes it.\033[0m\n")
        return

    print("Usage: tokensafe config [show | path | set KEY VALUE | unset KEY | restore [ID] [--list]] [--json]")
    sys.exit(1)



def handle_setup(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.installer import AgentInstaller
    skip_login_prompt = "--no-login" in args or "--non-interactive" in args
    if not any(a in args for a in ("--project", "--self-heal", "--refresh", "--sync-installed")):
        AgentInstaller._install_root(explicit=True)
    if "--all" in args or "-a" in args or "-y" in args or "--auto" in args:
        print("\n\033[1m\033[36m⚡ TOKENSAFE UNIVERSAL MULTI-AGENT INSTALLER (--all) ⚡\033[0m\n")
        res = AgentInstaller.install_all(force=True)
        print("Configured AI agent environments:")
        for k, r in res["agents"].items():
            status = AgentInstaller.result_mark(r)
            print(f"  {status} \033[1m{r['name']:<28}\033[0m: {r['message']}")
        print(f"\n\033[32m✔ Universal project rules injected into: {', '.join(res['project_rules'])}\033[0m\n")
        # Proxy default-on is asserted INSIDE install_all (_ensure_proxy_default);
        # the retired interactive prompt must never be referenced here again.
        if not skip_login_prompt:
            AgentInstaller.maybe_prompt_account_login(context="install")
    elif "--all-detected" in args:
        res = AgentInstaller.install_all(force=False)
        configured = sum(1 for item in res["agents"].values() if item["success"])
        print(f"\n\033[32m✔ Configured {configured} detected agent(s) (--all-detected).\033[0m\n")
        _print_partial(res["agents"])
        if not skip_login_prompt:
            AgentInstaller.maybe_prompt_account_login(context="install")
    elif "--project" in args:
        agents_plugin = None
        if "--agents-plugin" in args:
            idx = args.index("--agents-plugin")
            if idx + 1 < len(args):
                agents_plugin = args[idx + 1]
        res = AgentInstaller.install_project(os.getcwd(), agents_plugin_path=agents_plugin)
        print(f"\n\033[32m✔ TokenSafe rules injected into project: {', '.join(res['created_rules'])}\033[0m\n")
    elif "--self-heal" in args:
        AgentInstaller.maybe_self_heal()
    elif "--refresh" in args or "--sync-installed" in args:
        res = AgentInstaller.refresh_installed_agents()
        print(f"\n\033[32m✔ Synchronized {res['synced_count']} installed/configured agent environment(s).\033[0m\n")
        _print_partial(res.get("agents") or {})
        # A fresh binary reached through `tokensafe update` may still have
        # per-workspace indexes built by the old version; compact them in a
        # detached child so this command never waits on a large VACUUM.
        AgentInstaller.spawn_self_heal_background()
    elif not sys.stdin.isatty():
        res = AgentInstaller.install_all(force=False)
        configured = sum(1 for item in res["agents"].values() if item["success"])
        print(f"\n\033[32m✔ No terminal: configured {configured} detected agent(s).\033[0m\n")
        _print_partial(res["agents"])
        if not skip_login_prompt:
            AgentInstaller.maybe_prompt_account_login(context="install")
    else:
        AgentInstaller.run_interactive()
    AgentInstaller.print_team_cloud_notice()
    if "--open-panel" in args:
        # The install already printed what changed; the panel is where the
        # numbers land, so open it instead of asking the user to type another
        # command. Never automatic: CI and headless shells run `--all`.
        from tokensafe import panel as _panel
        sys.exit(_panel.run(open_browser=True))
    print(f"\n  Control panel: \033[36mtokensafe panel\033[0m"
          f"   desktop app: \033[36mtokensafe desktop\033[0m\n")


def handle_uninstall(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.installer import AgentInstaller
    purge = "--purge" in args
    if "--all" in args or "-a" in args or "-y" in args or "--auto" in args:
        print("\n\033[1m\033[36m⚡ TOKENSAFE UNIVERSAL MULTI-AGENT UNINSTALLER (--all) ⚡\033[0m\n")
        res = AgentInstaller.uninstall_all(force=True, purge=purge)
        print("Uninstalled AI agent configurations:")
        for k, r in res["agents"].items():
            status = "\033[32m✔\033[0m" if r["success"] else "\033[33m–\033[0m"
            print(f"  {status} \033[1m{r['name']:<28}\033[0m: {r['message']}")
        if res.get("project_rules"):
            print(f"\n\033[32m✔ Project rules cleaned from: {', '.join(res['project_rules'])}\033[0m")
        if res.get("proxy"):
            print(f"  \033[32m✔\033[0m Proxy daemon stopped and routing restored")
        if purge:
            print(f"  \033[32m✔\033[0m Local data directory purged (~/.tokensafe)")
        print("\n\033[32m✔ TokenSafe uninstallation complete.\033[0m\n")
    elif "--project" in args:
        res = AgentInstaller.uninstall_project(os.getcwd())
        cleaned = res.get("cleaned_rules", [])
        msg = f"TokenSafe rules cleaned from project: {', '.join(cleaned)}" if cleaned else "No TokenSafe rules found in project workspace"
        print(f"\n\033[32m✔ {msg}\033[0m\n")
    else:
        AgentInstaller.run_interactive_uninstall()


def handle_repair(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.installer import AgentInstaller
    import json as _json
    hygiene = {}
    if os.name == "nt":
        from tokensafe import install_hygiene
        canonical = install_hygiene.canonical_bin_dir()
        if canonical:
            hygiene["path"] = install_hygiene.prepend_user_path(canonical)
        if "--dedupe" in args:
            keep = "exe" if canonical else "other"
            hygiene["dedupe"] = install_hygiene.dedupe(keep, yes="--yes" in args)
        hygiene["installs"] = install_hygiene.find_installs()
    AgentInstaller._install_root(explicit=True)
    res = AgentInstaller.repair_all(
        restart_mcp="--restart-mcp" in args or "--restart-all-mcp" in args,
        restart_all_mcp="--restart-all-mcp" in args,
        include_project="--project" in args or "--all" in args,
    )
    res["hygiene"] = hygiene
    if "--json" in args:
        print(_json.dumps(res, indent=2))
    else:
        print("\n\033[1m\033[36m🔧 TOKENSAFE WIRING REPAIR 🔧\033[0m\n")
        for key, item in res["agents"].items():
            status = AgentInstaller.result_mark(item)
            print(f"  {status} \033[1m{item['name']:<28}\033[0m: {item['message']}")
        for path in res["rules"].get("changed", []):
            print(f"  \033[32m✔\033[0m rules refreshed: {path}")
        for path in res.get("project_rules", []):
            print(f"  \033[32m✔\033[0m project rules refreshed: {path}")
        for path, err in res.get("failures", {}).items():
            print(f"  \033[31m✖\033[0m {path}: {err}")
        if res.get("restarted_mcp"):
            print(f"  \033[32m✔\033[0m stopped {res['restarted_mcp']} stale MCP server(s)")
        path_result = hygiene.get("path") or {}
        if path_result.get("changed"):
            print("  \033[32m✔\033[0m PATH: the running install was moved to the front (new terminals only)")
        installs = hygiene.get("installs") or []
        if installs:
            print("  \033[2mDetected launchers:\033[0m")
            for item in installs:
                print(f"    {item['version'] or '?':<8} {item['channel']:<6} {item['path']}")
        if hygiene.get("dedupe"):
            dedupe = hygiene["dedupe"]
            for item in dedupe.get("removed", []):
                where = item.get("root") or item.get("path")
                print(f"  \033[32m✔\033[0m removed {item['channel']} copy: {where}")
            for item in dedupe.get("skipped", []):
                where = item.get("root") or item.get("path")
                print(f"  \033[33m–\033[0m kept (pass --yes to remove): {item['channel']} {where}")
        if res.get("failures"):
            print("\n\033[33m⚠ Repair finished with failures — fix them and rerun `tokensafe repair`.\033[0m\n")
        elif any(item.get("partial") for item in res["agents"].values()):
            print("\n\033[33m⚠ MCP entries and rules are current, but some skill files could not be installed (see ⚠ above).\033[0m\n")
        else:
            print("\n\033[32m✔ Wiring, rules and MCP entries are current. Restart your agent host to load them.\033[0m\n")


def handle_config(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    _run_config_command(args)


def handle_update(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.installer import AgentInstaller
    AgentInstaller.self_update(
        yes="--yes" in args or "--force" in args,
        restart_mcp="--no-restart-mcp" not in args,
    )


def handle_check_update(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.version_checker import CURRENT_VERSION, VersionChecker
    print(f"\n\033[1m\033[36m⚡ CHECKING FOR TOKENSAFE UPDATES ⚡\033[0m\n")
    print(f"  Current version: v{CURRENT_VERSION}")
    info = VersionChecker.check_version(force_fetch=True)
    latest = info.get("latest_version", CURRENT_VERSION)
    avail = info.get("update_available", False)
    print(f"  Latest version:  v{latest}")
    try:
        from tokensafe.license_manager import LicenseManager
        tier, lic = LicenseManager.get_active_license()
        if tier == "guest":
            # NOTE: no function-local MetricsTracker import here — it would
            # shadow the module-level import (L20) for the WHOLE main()
            # and crash `tokensafe status` with UnboundLocalError.
            quota = LicenseManager.check_quota(MetricsTracker())
            saved = int(quota.get("monthly_saved", 0))
            limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("guest"))
            free_limit = LicenseManager.tier_monthly_limit("free")
            pct = min(100.0, (saved / limit) * 100) if limit > 0 else 0.0
            print(f"  \033[2mQuota:\033[0m           \033[33mGuest Mode\033[0m ({saved:,} / {limit:,} tokens used, {pct:.1f}%) • Run '\033[36mtokensafe login\033[0m' for {free_limit // 1000}k/mo.")
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.install', _ts_exc)
    banner = VersionChecker.get_banner()
    if banner:
        print(banner)
    else:
        print("\n  \033[32m✔ TokenSafe is up to date.\033[0m\n")
    if avail or "--notify" in args or "--prompt" in args or "-p" in args:
        print("  \033[36mTriggering native OS update dialog...\033[0m")
        VersionChecker.notify_os_update(force=True)


def handle_create(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.scaffold import ProjectScaffolder
    project_name = None
    template = "fullstack"
    force = False

    if "--list" in args:
        print("\nAvailable recipes:")
        print("  react-fastapi   React 18 + Vite + FastAPI (recommended)")
        print("  react-go        React 18 + Vite + Go/Gin")
        print("  vue-gin         Vue 3 + Vite + Go/Gin")
        print("  react / vue     frontend only (OUMV via `tokensafe dev`)")
        print("  fastapi / gin   backend only (auto-mount)")
        print("  backend, ui, fullstack   legacy TokenSafe-native templates\n")
        return

    i = 1
    while i < len(args):
        arg = args[i]
        if arg in ("--help", "-h"):
            print("\n⚡ TokenSafe Project Scaffolder\n")
            print("Usage:")
            print("  tokensafe create <project-name> [options]\n")
            print("Options:")
            print("  --template <type>   recipe or stack:")
            print("                        react-fastapi (recommended), react-go, vue-gin,")
            print("                        react, vue, fastapi, gin, backend, ui, fullstack")
            print("  --force, -f         Overwrite existing files")
            print("  --help, -h          Show this help screen\n")
            print("Examples:")
            print("  tokensafe create my-app")
            print("  tokensafe create my-dashboard --template ui")
            print("  tokensafe create store-api --template fastapi")
            print("  tokensafe create shop --template react-fastapi")
            print("  tokensafe create edge-api --template gin\n")
            return
        elif arg in ("--template", "-t") and i + 1 < len(args):
            template = args[i + 1]
            i += 2
            continue
        elif arg.startswith("--template="):
            template = arg.split("=", 1)[1]
        elif arg in ("--force", "-f"):
            force = True
        elif not arg.startswith("-") and project_name is None:
            project_name = arg
        i += 1

    if not project_name:
        print("\n❌ Error: Project name is required.")
        print("Usage: tokensafe create <project-name> [--template fullstack|ui|backend]\n")
        sys.exit(2)

    target_dir = os.path.abspath(project_name)
    try:
        res = ProjectScaffolder.scaffold(
            target_dir=target_dir,
            project_name=project_name,
            template=template,
            force=force,
        )
        print(f"\n\033[1m\033[36m⚡ TOKENSAFE GREENFIELD SCAFFOLDER ⚡\033[0m\n")
        print(f"  ✔ Created project: \033[1m{res['project_name']}\033[0m")
        print(f"  ✔ Template:       \033[32m{res['template']}\033[0m")
        print(f"  ✔ Location:       {res['target_dir']}")
        print(f"  ✔ Files created:  {len(res['created_files'])}\n")
        print("Next steps:")
        print(f"  cd {project_name}")
        if template in ("fullstack", "ui"):
            sub = "frontend" if template == "fullstack" else "."
            print(f"  cd {sub} && npm install && npm run dev")
        if template in ("fullstack", "backend", "python", "fastapi"):
            sub = "backend" if template == "fullstack" else "."
            print(f"  cd {sub} && pip install -e . && python main.py")
        print("\n  OUMV runtime and agent directives are pre-configured out-of-the-box.\n")
    except Exception as e:
        print(f"\n❌ Scaffolding failed: {e}\n")
        sys.exit(1)


def handle_init(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.scaffold import ProjectScaffolder
    if "--team-plugin" in args:
        target_dir = os.path.abspath(_first_path_arg(args) or os.getcwd())
        claude_dir = os.path.join(target_dir, ".claude")
        os.makedirs(claude_dir, exist_ok=True)
        settings_path = os.path.join(claude_dir, "settings.json")
        settings: Dict[str, Any] = {}
        if os.path.isfile(settings_path):
            from tokensafe.installer import AgentInstaller
            existing, err = AgentInstaller._load_json_with_backup(settings_path)
            if existing is None:
                # Writing over a file we cannot parse would drop the team's settings.
                print(f"\033[31m✖ {err}\033[0m", file=sys.stderr)
                sys.exit(1)
            settings = existing
        mkts = settings.setdefault("extraKnownMarketplaces", {})
        mkts["tokensafe"] = {
            "source": {"source": "github", "repo": "tokensafe-dev/tokensafe"}
        }
        perms = settings.setdefault("permissions", {})
        allow = list(perms.get("allow") or [])
        if "mcp__plugin_tokensafe_tokensafe__*" not in allow:
            allow.append("mcp__plugin_tokensafe_tokensafe__*")
        perms["allow"] = allow
        from tokensafe.installer import AgentInstaller
        AgentInstaller._atomic_write_json(settings_path, settings)
        from tokensafe.census import run_census, write_repo_graph_config
        report = run_census(target_dir)
        graph_cfg_path = write_repo_graph_config(target_dir, report)
        if "--json" in args:
            print(json.dumps({
                "settings_path": settings_path,
                "graph_config_path": graph_cfg_path,
                "repo_id": report.repo_id,
            }, indent=2))
        else:
            print("✔ Team plugin rollout configured:")
            print(f"  - {settings_path}")
            print(f"  - {graph_cfg_path}")
        return
    template = "fullstack"
    force = False

    i = 1
    while i < len(args):
        arg = args[i]
        if arg in ("--help", "-h"):
            print("\n⚡ TokenSafe Project Initializer\n")
            print("Usage:")
            print("  tokensafe init [options]\n")
            print("Options:")
            print("  --template <type>   recipe or stack:")
            print("                        react-fastapi (recommended), react-go, vue-gin,")
            print("                        react, vue, fastapi, gin, backend, ui, fullstack")
            print("  --force, -f         Overwrite existing files\n")
            return
        elif arg in ("--template", "-t") and i + 1 < len(args):
            template = args[i + 1]
            i += 2
            continue
        elif arg.startswith("--template="):
            template = arg.split("=", 1)[1]
        elif arg in ("--force", "-f"):
            force = True
        i += 1

    cwd = os.getcwd()
    project_name = os.path.basename(cwd)
    try:
        res = ProjectScaffolder.scaffold(
            target_dir=cwd,
            project_name=project_name,
            template=template,
            force=force,
        )
        print(f"\n\033[1m\033[36m⚡ TOKENSAFE PROJECT INITIALIZED ⚡\033[0m\n")
        print(f"  ✔ Initialized:    \033[1m{res['project_name']}\033[0m")
        print(f"  ✔ Template:       \033[32m{res['template']}\033[0m")
        print(f"  ✔ Files created:  {len(res['created_files'])}\n")
    except Exception as e:
        print(f"\n❌ Initialization failed: {e}\n")
        sys.exit(1)


def handle_integrate(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.retrofit import detect_project_stack, generate_config
    dry_run = "--dry-run" in args
    force = "--force" in args or "-f" in args
    cwd = os.getcwd()

    print(f"\n\033[1m\033[36m⚡ TOKENSAFE OUMV RETROFIT INTEGRATION ⚡\033[0m\n")
    stack = detect_project_stack(cwd)
    fe = stack.get("frontend")
    be = stack.get("backend")

    print(f"  Workspace:  {cwd}")
    print(f"  Frontend:   \033[32m{fe['framework']} ({fe['provider']})\033[0m" if fe else "  Frontend:   \033[33mNone detected\033[0m")
    print(f"  Backend:    \033[32m{be['framework']} ({be['provider']})\033[0m" if be else "  Backend:    \033[33mNone detected\033[0m")
    print(f"  Manifests:  {', '.join(stack.get('detected_files', [])) or 'None'}\n")

    cfg, conf_file, created = generate_config(cwd, stack, dry_run=dry_run, force=force)
    if dry_run:
        print(f"  \033[33m[DRY-RUN]\033[0m Proposed configuration (.tokensafe/oumv.json):")
        print(json.dumps(cfg, indent=4))
    elif not conf_file:
        print("  ○ No OUMV profile detected: nothing to configure (no .tokensafe/oumv.json written)\n")
    elif created:
        mutate_enabled = cfg.get("permissions", {}).get("mutate", True)
        policy = (
            "\033[32menabled out-of-the-box (OCC + syntax guard + backups)\033[0m"
            if mutate_enabled
            else "\033[33mread-only (mutate: false)\033[0m"
        )
        print(f"  ✔ Generated OUMV config: \033[1m{conf_file}\033[0m")
        print(f"  ✔ Mutation policy:       {policy}")
        print(f"  ✔ Profiles enabled:      {', '.join(cfg.get('oumv', {}).get('profiles', []))}")
        print("\n  Project is now retrofitted for OUMV. AI coding agents can inspect components and endpoints.\n")
    else:
        print(f"  ✔ Existing configuration preserved: \033[1m{conf_file}\033[0m (use --force to overwrite)\n")


def handle_inject(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe import auto_inject

    if "--status" in args:
        sub = "status"
    elif "--revert" in args:
        sub = "revert"
    else:
        positional = [a for a in args[1:] if not a.startswith("-")]
        sub = positional[0] if positional and positional[0] in ("status", "apply", "revert") else "apply"
    dry_run = "--dry-run" in args
    workspace = os.getcwd()

    if sub == "status":
        data = auto_inject.plan(workspace)
        print(f"\n\033[1m\033[36m⚡ TOKENSAFE OUMV INJECT PLAN ⚡\033[0m\n")
        print(f"  Profiles:        {', '.join(data['profiles']) or 'none detected'}")
        for action in data["actions"]:
            writes = "writes repo" if action["writes_repo"] else "zero repo footprint"
            app = action.get("app")
            where = f" [{app}]" if app not in (None, ".", "") else ""
            status = f" ({action['status']})" if action.get("status") else ""
            print(f"  - {action['kind']:<24} {action['profile']:<9}{where} {writes}{status}")
            if action.get("entrypoint"):
                print(f"      entrypoint: {action['entrypoint']} (patched: {action.get('already_patched')})")
            if action.get("install"):
                print(f"      install:    {action['install']}")
            if action.get("run"):
                print(f"      run:        {action['run']}")
            middleware = action.get("middleware") or {}
            if middleware:
                files = ", ".join(middleware.get("files") or []) or "-"
                print(f"      middleware: {middleware.get('status')}  ({files})")
            if action.get("reason"):
                print(f"      reason:     {action['reason']}")
            if action.get("snippet"):
                print("      snippet:")
                for line in action["snippet"].splitlines():
                    print(f"        {line}")
        print(f"  Python autoload: {'✔ installed' if data['python_autoload_present'] else '○ not installed'}")
        print(f"  Revertable:      {'✔ yes' if data['revertable'] else '○ no'}\n")
    elif sub == "revert":
        result = auto_inject.revert(workspace)
        for key, value in result.items():
            if key == "workspace" or not isinstance(value, dict):
                continue
            print(f"  {key}: {value.get('status', '?')}")
            if value.get("entrypoint"):
                print(f"      entrypoint: {value['entrypoint']}")
            if value.get("removed"):
                print(f"      removed:    {', '.join(value['removed'])}")
            if value.get("restored"):
                print(f"      restored:   {', '.join(value['restored'])}")
            if value.get("modules"):
                for module in value["modules"]:
                    print(f"      module:     {module.get('path')} ({module.get('status')})")
            if value.get("project"):
                print(f"      project:    {value['project']}")
            if value.get("kept"):
                for kept in value["kept"]:
                    print(f"      kept:       {kept.get('path')} ({kept.get('reason')})")
            if value.get("reason"):
                print(f"      reason:     {value['reason']}")
    else:
        result = auto_inject.apply(workspace, dry_run=dry_run, include_go=True)
        prefix = "[DRY-RUN] " if dry_run else ""
        cfg = result.get("config", {})
        if cfg.get("skipped"):
            print(f"\n{prefix}OUMV config: not written ({cfg['skipped']})")
        else:
            print(f"\n{prefix}OUMV config: {cfg.get('path')} ({'created' if cfg.get('created') else 'preserved'}), mutate={cfg.get('mutate')}")
        for action in result.get("actions", []):
            status = action.get("status", "?")
            app = action.get("app")
            where = f" [{app}]" if app not in (None, ".", "") else ""
            print(f"  {prefix}{action['kind']}{where}: {status}")
            middleware = action.get("middleware") or {}
            if middleware:
                files = ", ".join(middleware.get("files") or []) or "-"
                print(f"      middleware: {middleware.get('status')}  ({files})")
            if action.get("run"):
                print(f"      run: {action['run']}")
            if action.get("reason"):
                print(f"      reason: {action['reason']}")
            if action.get("snippet"):
                print("      snippet:")
                for line in action["snippet"].splitlines():
                    print(f"        {line}")
        print()


def handle_skills(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    from tokensafe.environment_auditor import EnvironmentAuditor
    sub = args[1] if len(args) > 1 else "list"
    if sub in ("disable", "off", "rm"):
        if len(args) < 3:
            print("Usage: tokensafe skills disable <skill_name>")
            sys.exit(1)
        target = args[2].strip()
        res = EnvironmentAuditor.disable_skill(target)
        if res.get("success"):
            print(f"\n\033[32m✔ Skill '{res['skill']}' disabled ({res['path']}).\033[0m\n")
        else:
            print(f"\n\033[31m✖ {res.get('error', 'Failed to disable skill')}\033[0m\n")
            sys.exit(1)
    elif sub in ("enable", "on", "add"):
        if len(args) < 3:
            print("Usage: tokensafe skills enable <skill_name>")
            sys.exit(1)
        target = args[2].strip()
        res = EnvironmentAuditor.enable_skill(target)
        if res.get("success"):
            print(f"\n\033[32m✔ Skill '{res['skill']}' re-enabled ({res['path']}).\033[0m\n")
        else:
            print(f"\n\033[31m✖ {res.get('error', 'Failed to enable skill')}\033[0m\n")
            sys.exit(1)
    else:
        print(EnvironmentAuditor.format_skills_report())


def handle_reset(command: str, args: List[str], cli: Any) -> None:
    sys, os, re, json, shutil, shlex, subprocess, time = (
        cli.sys, cli.os, cli.re, cli.json, cli.shutil, cli.shlex, cli.subprocess, cli.time
    )
    Optional, List, Dict, Any, Tuple = cli.Optional, cli.List, cli.Dict, cli.Any, cli.Tuple
    MetricsTracker = cli.MetricsTracker
    oumv_policy = cli.oumv_policy
    command_registry = cli.command_registry
    SCRIPT_DIR = cli.SCRIPT_DIR
    PROJECT_ROOT = cli.PROJECT_ROOT
    _run_wrapped_command = cli._run_wrapped_command
    summarize_unittest_output = cli.summarize_unittest_output
    _describe_age = cli._describe_age
    _first_path_arg = cli._first_path_arg
    _run_config_command = cli._run_config_command

    assume_yes = any(a in ("--yes", "-y", "--force", "-f") for a in args[1:])
    if assume_yes:
        confirm = "y"
    elif not sys.stdin.isatty():
        print("\n\033[33m○ Refusing to delete every local metric without confirmation in a non-interactive shell.\033[0m")
        print("  Re-run with: tokensafe reset --yes\n")
        sys.exit(2)
    else:
        try:
            confirm = input("Are you sure you want to reset all token metrics? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            confirm = ""
    if confirm == "y":
        MetricsTracker().reset()
        print("Metrics database reset successfully.")
    else:
        print("Reset cancelled.")

