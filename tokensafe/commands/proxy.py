"""Auto-modularized CLI command handlers for ``tokensafe.cli``."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

from typing import Any, List

def handle_proxy(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.proxy import run_proxy
    sub = args[1] if len(args) > 1 else ""
    if sub in ("--help", "-h", "help"):
        print("Usage: tokensafe proxy [port]        Run in foreground (default: 8765)")
        print("       tokensafe proxy on            Install daemon + wire agents (one command)")
        print("       tokensafe proxy off           Unwire agents + remove daemon (rollback)")
        print("       tokensafe proxy status        Health, wiring state, heartbeat")
        print("       tokensafe proxy route add|list|remove --model M [--upstream URL]")
        return
    if sub == "route":
        from tokensafe.installer import AgentInstaller

        def _route_flag(flag: str, default: str = "") -> str:
            for i, arg in enumerate(args):
                if arg == flag and i + 1 < len(args):
                    return args[i + 1]
                if arg.startswith(flag + "="):
                    return arg.split("=", 1)[1]
            return default

        action = args[2] if len(args) > 2 else "list"
        model = _route_flag("--model")
        upstream = _route_flag("--upstream")
        if action in ("add", "set"):
            ok, msg = AgentInstaller.register_model_route(model, upstream)
            print(f"\n  {'✔' if ok else '✖'} {msg}\n")
            if not ok:
                sys.exit(1)
            return
        if action in ("remove", "rm", "del"):
            ok, msg = AgentInstaller.remove_model_route(model)
            print(f"\n  {'✔' if ok else '✖'} {msg}\n")
            if not ok:
                sys.exit(1)
            return
        routes = AgentInstaller.list_model_routes()
        if not routes:
            print("\n  No model routes. Add one: tokensafe proxy route add --model deepseek-chat --upstream https://api.deepseek.com/v1\n")
            return
        print("\n  Model routes (a custom provider's key stays with the client):")
        for name, url in sorted(routes.items()):
            print(f"    {name:32} -> {url}")
        print()
        return
    if sub == "on":
        from tokensafe.installer import AgentInstaller
        report = AgentInstaller.proxy_on()
        d, w = report["daemon"], report["wiring"]
        z = report.get("wiring_zcode")
        # Same step install/update run: a custom provider's key is encrypted,
        # so the model name is the only handle that can route it here.
        routes_added, route_notes = AgentInstaller.auto_model_routes()
        print(f"\n\033[1m\033[36m⚡ TOKENSAFE PROXY SETUP ⚡\033[0m\n")
        print(f"  Daemon:    {'✔ ' + d['message'] if d['ok'] else '✖ ' + d['message']}")
        print(f"  Health:    {'✔ proxy answering on 127.0.0.1:8765' if report['health'] else '✖ not reachable'}")
        print(f"  Wiring:    {'✔ ' + w['message'] if w['ok'] else '✖ ' + w['message']}")
        if report.get("claude_desktop_note"):
            print(f"             ⚠ {report['claude_desktop_note']}")
        if z:
            print(f"  ZCode:     {'✔ ' + z['message'] if z['ok'] else '✖ ' + z['message']}")
        zp = report.get("wiring_zcode_plans")
        if zp and (not zp["ok"] or os.path.isfile(AgentInstaller.ZCODE_PROVIDER_CONFIG)):
            # A plan is never pointed at the proxy; ✔ only when 5.17.3's overlay came out.
            mark = "✔ " if zp["ok"] and zp.get("removed") else ("○ " if zp["ok"] else "✖ ")
            print(f"  ZCode plans: {mark}{zp['message']}")
        c = report.get("wiring_codex")
        if c:
            print(f"  Codex:     {'✔ ' + c['message'] if c['ok'] else '✖ ' + c['message']}")
        cu = report.get("wiring_cursor")
        if cu:
            print(f"  Cursor:    {'✔ ' + cu['message'] if cu['ok'] else '✖ ' + cu['message']}")
        if routes_added:
            print(f"  Routes:    ✔ {routes_added} model route(s) registered for ZCode custom providers")
        elif route_notes:
            print("  Routes:    ○ nothing to add")
        for note in route_notes:
            print(f"             {note}")
        if report["manual_steps"]:
            print("  Manual (not auto-wirable):")
            for step in report["manual_steps"]:
                print(f"    • {step}")
        print(f"\n  Rollback anytime: \033[1mtokensafe proxy off\033[0m\n")
        return
    if sub == "off":
        from tokensafe.installer import AgentInstaller
        report = AgentInstaller.proxy_off()
        u, d = report["unwired"], report["daemon"]
        print(f"\n  Unwired:   {'✔ ' + u['message'] if u['ok'] else '✖ ' + u['message']}")
        zc = report.get("unwired_zcode")
        if zc:
            print(f"  ZCode:     {'✔ ' + zc['message'] if zc['ok'] else '✖ ' + zc['message']}")
        zp = report.get("unwired_zcode_plans")
        if zp and (zp["ok"] or os.path.isfile(AgentInstaller.ZCODE_PROVIDER_CONFIG)):
            print(f"  ZCode plans: {'✔ ' + zp['message'] if zp['ok'] else '✖ ' + zp['message']}")
        cx = report.get("unwired_codex")
        if cx:
            print(f"  Codex:     {'✔ ' + cx['message'] if cx['ok'] else '✖ ' + cx['message']}")
        cuw = report.get("unwired_cursor")
        if cuw:
            print(f"  Cursor:    {'✔ ' + cuw['message'] if cuw['ok'] else '✖ ' + cuw['message']}")
        print(f"  Daemon:    {'✔ ' + d['message'] if d['ok'] else '✖ ' + d['message']}")
        print("  Opt-out:   ✔ saved — install and update will not re-enable the proxy until `tokensafe proxy on`\n")
        return
    if sub == "status":
        from tokensafe.installer import AgentInstaller
        st = AgentInstaller.proxy_status()
        print(f"\n  Health:    {'✔ running on 127.0.0.1:8765' if st['health'] else '✖ not running'}")
        if st.get("opted_out"):
            print("  Opt-out:   ✔ proxy stays off across installs/updates (`tokensafe proxy on` clears it)")
        print(f"  Claude Code wired: {'✔ ' + str(st['claude_code_env_value']) if st['claude_code_wired'] else '○ not wired'}")
        if st.get("claude_desktop_note"):
            print(f"                     ⚠ {st['claude_desktop_note']}")
        zcode = st.get("zcode_providers") or []
        print(f"  ZCode wired:       {'✔ ' + ', '.join(zcode) if zcode else '○ not wired'}")
        plans = st.get("zcode_account_plans") or []
        direct = st.get("zcode_direct") or {}
        # A plan is not proxied: its gateway only serves the official ZCode
        # client. Direct plan traffic is the design; a plan still pointing at the
        # proxy is the overlay 5.17.3 left behind.
        plan_direct = {name: count for name, count in direct.items() if name.startswith("account:")}
        other_direct = {name: count for name, count in direct.items() if not name.startswith("account:")}
        if plans:
            print(f"  ZCode plans:       ⚡ {', '.join(plans)} still point at the proxy (left by 5.17.3) "
                  "— `tokensafe proxy on` removes the overlay, then restart ZCode")
        elif plan_direct or os.path.isfile(AgentInstaller.ZCODE_PROVIDER_CONFIG):
            print("  ZCode plans:       ○ direct — the plan gateway only serves the official ZCode client, "
                  "so plans are not proxied")
        if other_direct:
            total = sum(other_direct.values())
            summary = ", ".join(f"{name} ×{count}" for name, count in sorted(other_direct.items(), key=lambda kv: -kv[1]))
            print(f"  ZCode direct:      ⚠ at least {total} model request(s) today went straight to the provider: {summary}")
            print("                     → for a custom provider: set its base URL to http://127.0.0.1:8765 in ZCode, then restart")
        print(f"  Codex wired:       {'✔ model_provider = tokensafe' if st.get('codex_wired') else '○ not wired'}")
        print(f"  Cursor wired:      {'✔ openAIBaseUrl = ' + str(st['cursor_base_url']) if st.get('cursor_wired') else '○ not wired'}")
        model_routes = st.get("model_routes") or {}
        print(f"  Model routes:      {'✔ ' + ', '.join(sorted(model_routes)) if model_routes else '○ none (custom providers need one)'}")
        traffic = st.get("traffic_age_seconds")
        if traffic is None:
            print("  Last traffic:      no request yet")
        else:
            hours = traffic / 3600.0
            label = f"{int(hours)}h ago" if hours >= 1 else f"{int(traffic)}s ago"
            print(f"  Last traffic:      {label}")
            if st.get("health") and hours >= 6:
                print(
                    "  ⚠ The daemon is up but nothing reaches it: the agent you are using is not "
                    "pointed at 127.0.0.1:8765. Run `tokensafe proxy on`, or for a custom provider "
                    "set its base URL to the proxy and add `tokensafe proxy route add --model …`."
                )
        print()
        return
    port_arg = None
    for pi, parg in enumerate(args[1:], start=1):
        if parg == "--port" and pi + 1 < len(args):
            port_arg = args[pi + 1]
        elif parg.startswith("--port="):
            port_arg = parg.split("=", 1)[1]
        elif not parg.startswith("-"):
            port_arg = parg
    port = 8765
    if port_arg is not None:
        try:
            port = int(port_arg)
            if not (1 <= port <= 65535):
                raise ValueError("port out of range")
        except ValueError:
            print(f"Invalid port '{port_arg}'. Expected integer 1..65535 (default: 8765).")
            sys.exit(2)
    run_proxy(port)


def handle_mcp(command: str, args: List[str], cli: Any) -> None:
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

    subcmd = args[1] if len(args) > 1 else "serve"

    def _host_arg() -> str:
        """`--host codex` scopes the toggle to one client's config."""
        if "--host" in args:
            idx = args.index("--host")
            if idx + 1 < len(args):
                return str(args[idx + 1]).strip()
        return ""

    if subcmd in ("disable", "off", "rm"):
        if len(args) < 3:
            print("Usage: tokensafe mcp disable <server_name> [--host <claude|zcode|codex|cursor|antigravity|desktop>]")
            sys.exit(1)
        target = args[2].strip()
        from tokensafe.environment_auditor import EnvironmentAuditor
        res = EnvironmentAuditor.disable_mcp(target, _host_arg())
        if res["success"]:
            hosts = ", ".join(res.get("hosts") or []) or (_host_arg() or "all hosts")
            print(f"\n\033[32m✔ MCP server '{target}' disabled in {hosts}. Removed from active turn overhead.\033[0m")
            if res.get("backup_path"):
                print(f"  Backup: {res['backup_path']}")
            print()
        else:
            print(f"\n\033[31m✖ Server '{target}' not found or already disabled.\033[0m\n")
    elif subcmd in ("enable", "on", "add"):
        if len(args) < 3:
            print("Usage: tokensafe mcp enable <server_name> [--host <host>]")
            sys.exit(1)
        target = args[2].strip()
        from tokensafe.environment_auditor import EnvironmentAuditor
        res = EnvironmentAuditor.enable_mcp(target, _host_arg())
        if res["success"]:
            print(f"\n\033[32m✔ MCP server '{target}' re-enabled successfully.\033[0m\n")
        else:
            print(f"\n\033[31m✖ Server '{target}' not found in disabled servers.\033[0m\n")
    elif subcmd in ("wrap", "proxy-wrap"):
        from tokensafe.mcp_config_manager import MCPConfigManager
        target = args[2].strip() if len(args) > 2 else "--all"
        if target in ("--all", "-a", "all"):
            count = MCPConfigManager.wrap_all()
            print(f"\n\033[32m✔ Wrapped {count} third-party MCP server(s) behind tokensafe mcp-proxy.\033[0m\n")
        else:
            servers = MCPConfigManager.list_servers()
            matched = [s for s in servers if s["server_name"] == target]
            if not matched:
                print(f"\n\033[31m✖ Server '{target}' not found in active agent MCP configs.\033[0m\n")
            else:
                for s in matched:
                    MCPConfigManager.wrap_server(s["config_path"], s["server_name"])
                print(f"\n\033[32m✔ Server '{target}' wrapped behind tokensafe mcp-proxy.\033[0m\n")
    elif subcmd in ("unwrap", "restore"):
        from tokensafe.mcp_config_manager import MCPConfigManager
        target = args[2].strip() if len(args) > 2 else "--all"
        if target in ("--all", "-a", "all"):
            count = MCPConfigManager.unwrap_all()
            print(f"\n\033[32m✔ Unwrapped {count} MCP server(s) back to direct execution.\033[0m\n")
        else:
            servers = MCPConfigManager.list_servers()
            matched = [s for s in servers if s["server_name"] == target]
            if not matched:
                print(f"\n\033[31m✖ Server '{target}' not found in active agent MCP configs.\033[0m\n")
            else:
                for s in matched:
                    MCPConfigManager.unwrap_server(s["config_path"], s["server_name"])
                print(f"\n\033[32m✔ Server '{target}' restored to original command.\033[0m\n")
    elif subcmd in ("list", "ls", "status"):
        from tokensafe.environment_auditor import EnvironmentAuditor
        print(EnvironmentAuditor.format_cli_report())
    else:
        if len(args) > 1:
            print(f"Unknown `tokensafe mcp` subcommand: {subcmd}")
            print("  tokensafe mcp list | disable NAME | enable NAME | wrap [NAME|--all] | unwrap [NAME|--all]")
            print("  (no subcommand starts the MCP stdio server for an agent host)")
            sys.exit(2)
        # A terminal `tokensafe mcp` would block on stdin with no output;
        # agent hosts always launch it with piped stdio.
        if sys.stdin.isatty():
            print("tokensafe mcp — MCP stdio server (started by an agent host, not by hand).\n"
                  "\n  tokensafe mcp list | disable NAME | enable NAME | wrap [NAME|--all]"
                  "\n  tokensafe mcp --help   full usage")
            return
        from tokensafe.mcp_server import run_mcp_server
        run_mcp_server()


def handle_acp(command: str, args: List[str], cli: Any) -> None:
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

    if any(arg in ("--print-command", "--print_command") for arg in args[1:]):
        import shutil as _shutil
        import sys as _sys
        node = _shutil.which("node") or "node"
        shim = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "tokensafe-acp.js")
        print(f'{node} "{shim}"')
        _sys.exit(0)
    from tokensafe.acp.server import run_acp_server
    extra = [a for a in args[1:] if a not in ("--print-command", "--print_command")]
    if extra:
        print(f"Unknown `tokensafe acp` argument(s): {' '.join(extra)}")
        print("  tokensafe acp --print-command   print the command to paste into the editor")
        sys.exit(2)
    if len(args) == 1 and sys.stdin.isatty():
        print("tokensafe acp — ACP agent server over stdio (editors start it, not a terminal).\n"
              "\n  tokensafe acp --print-command   print the command to paste into the editor"
              "\n  tokensafe acp --help           full usage")
        return
    run_acp_server()


def handle_agent(command: str, args: List[str], cli: Any) -> None:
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

    opts = {"model": "", "provider": "", "base_url": "", "root": "", "max_steps": 16, "budget": 1.0}
    prompt_parts: List[str] = []
    index = 1
    while index < len(args):
        arg = args[index]
        if arg in ("--model", "-m") and index + 1 < len(args):
            opts["model"] = args[index + 1]
            index += 2
        elif arg == "--provider" and index + 1 < len(args):
            opts["provider"] = args[index + 1]
            index += 2
        elif arg in ("--base-url", "--base_url") and index + 1 < len(args):
            opts["base_url"] = args[index + 1]
            index += 2
        elif arg in ("--root", "-C") and index + 1 < len(args):
            opts["root"] = args[index + 1]
            index += 2
        elif arg == "--max-steps" and index + 1 < len(args):
            try:
                opts["max_steps"] = int(args[index + 1])
            except ValueError:
                pass
            index += 2
        elif arg == "--budget" and index + 1 < len(args):
            try:
                opts["budget"] = float(args[index + 1])
            except ValueError:
                pass
            index += 2
        elif arg.startswith("-"):
            # A typo like --modle must not become prompt text (and a model call).
            print(f"Unknown option for `tokensafe agent`: {arg}")
            print("Run `tokensafe agent --help` for the supported flags.")
            sys.exit(2)
        else:
            prompt_parts.append(arg)
            index += 1
    prompt = " ".join(prompt_parts).strip()
    if not prompt:
        print("Usage: tokensafe agent [--model M] [--provider P] [--base-url U] [-C dir] "
              "[--max-steps N] [--budget USD] <prompt>")
        sys.exit(1)
    from tokensafe.agent.loop import AgentConfig, AgentLoop
    from tokensafe.agent.providers import ProviderError
    import json as _json

    def _sink(event):
        kind = event.get("type")
        if kind == "text":
            sys.stdout.write(event.get("text") or "")
            sys.stdout.flush()
        elif kind == "tool_call":
            rendered = _json.dumps(event.get("arguments"), ensure_ascii=False)[:160]
            print(f"\n\033[2m→ {event.get('name')} {rendered}\033[0m")
        elif kind == "tool_result":
            state = "ok" if event.get("ok") else "error"
            print(f"\033[2m← {event.get('name')}: {state} ({len(event.get('text') or '')} chars)\033[0m")
        elif kind == "compaction":
            print(f"\033[2m[context compacted: {event.get('before')} → {event.get('after')} tokens]\033[0m")

    loop = AgentLoop(
        root=opts["root"] or None,
        session_id="cli:agent",
        config=AgentConfig(
            model=opts["model"],
            provider=opts["provider"],
            base_url=opts["base_url"],
            max_steps=opts["max_steps"],
            budget_usd=opts["budget"],
        ),
        event_sink=_sink,
    )
    try:
        result = loop.run(prompt)
    except ProviderError as exc:
        print(f"\n\033[31mError:\033[0m {exc}")
        sys.exit(2)
    usage = result.usage
    priced = "" if usage.get("priced") else " · unpriced model"
    print(
        f"\n\033[2m[{result.stop_reason} · {result.steps} step(s) · "
        f"{usage.get('input_tokens', 0)} in / {usage.get('output_tokens', 0)} out · "
        f"${usage.get('usd', 0.0):.4f}{priced}]\033[0m"
    )


def handle_mcp_proxy(command: str, args: List[str], cli: Any) -> None:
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

    target_args = list(args[1:])
    if target_args and target_args[0] == "--":
        target_args.pop(0)
    from tokensafe.mcp_proxy import run_proxy
    run_proxy(target_args)


def handle_gateway(command: str, args: List[str], cli: Any) -> None:
    """CLI entrypoint for `tokensafe gateway [serve|wrap|list|discover]`."""
    json = cli.json
    sub_args = list(args[1:])
    action = sub_args[0].lower() if sub_args and not sub_args[0].startswith("-") else "serve"
    rest = sub_args[1:] if sub_args and sub_args[0].lower() == action else sub_args

    config_path = None
    if "--config" in rest:
        cidx = rest.index("--config")
        if cidx + 1 < len(rest):
            config_path = rest[cidx + 1]
            rest = rest[:cidx] + rest[cidx + 2:]

    from tokensafe.mcp_gateway import (
        MCPGateway,
        absorb_host_mcp_configs,
        default_gateway_config_path,
        load_gateway_config,
        restore_host_mcp_configs,
        serve_gateway_stdio,
        wrap_client_config,
    )
    if action in ("serve", "list", "discover"):
        try:
            load_gateway_config(config_path)
        except ValueError as exc:
            raise SystemExit(f"TokenSafe: {exc}") from exc
    if action == "serve":
        serve_gateway_stdio(config_path=config_path)
    elif action == "list":
        servers = load_gateway_config(config_path)
        print(json.dumps({"config": config_path or default_gateway_config_path(), "servers": sorted(servers.keys())}, indent=2))
    elif action == "discover":
        servers = load_gateway_config(config_path)
        gw = MCPGateway(servers=servers)
        try:
            cat = gw.discover_all(persist=True)
            print(json.dumps({k: len(v) for k, v in cat.items()}, indent=2))
        finally:
            gw.close()
    elif action == "wrap":
        dry_run = "--dry-run" in rest
        targets = [a for a in rest if not a.startswith("-")]
        if not targets:
            raise SystemExit("Usage: tokensafe gateway wrap <client-mcp-config.json> [--config gateway.json] [--dry-run]")
        res = wrap_client_config(targets[0], gateway_config_path=config_path, dry_run=dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif action == "absorb":
        dry_run = "--dry-run" in rest
        hosts = []
        i = 0
        while i < len(rest):
            if rest[i] == "--host" and i + 1 < len(rest):
                hosts.append(rest[i + 1])
                i += 2
            else:
                i += 1
        res = absorb_host_mcp_configs(
            hosts=hosts or None,
            gateway_config_path=config_path,
            dry_run=dry_run,
            min_servers=1 if "--all" in rest else 2,
            discover="--discover" in rest,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif action == "restore":
        hosts = []
        i = 0
        while i < len(rest):
            if rest[i] == "--host" and i + 1 < len(rest):
                hosts.append(rest[i + 1])
                i += 2
            else:
                i += 1
        res = restore_host_mcp_configs(hosts=hosts or None)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        raise SystemExit(f"Unknown gateway subcommand '{action}'. Use: serve | wrap | absorb | restore | list | discover")


def handle_quota(command: str, args: List[str], cli: Any) -> None:
    """CLI handler for Zero-Touch 5h/7d Quota Autopilot (`tokensafe quota ...`)."""
    json_mod = cli.json
    sub = args[1].lower() if len(args) > 1 else "status"
    from tokensafe import quota_autopilot as qa
    if sub == "status":
        snap = qa.summary_all_buckets()
        if "--json" in args:
            print(json_mod.dumps(snap, indent=2, ensure_ascii=False))
            return
        print(f"\n⚡ TokenSafe 5h/7d Quota Autopilot: {'ON' if snap['enabled'] else 'OFF'}")
        buckets = snap.get("buckets") or {}
        if not buckets:
            print("  No turns recorded yet — auto-detects provider & self-calibrates on first 429/usage.\n")
            return
        for key, info in buckets.items():
            cal = " [calibrated]" if info.get("calibrated") else " [preset]"
            print(f"  • {key} ({info.get('plan')}){cal}: {info.get('hud_line')}")
        print()
    elif sub == "set-plan":
        if len(args) < 3:
            raise SystemExit(f"Usage: tokensafe quota set-plan <auto|{','.join(sorted(qa.PLAN_PRESETS))}> [--provider P]")
        prov = ""
        if "--provider" in args:
            idx = args.index("--provider")
            if idx + 1 < len(args):
                prov = args[idx + 1]
        print(json_mod.dumps(qa.set_plan(args[2], provider=prov), indent=2))
    elif sub == "set-budget":
        b5 = b7 = None
        prov = "generic"
        i = 2
        while i < len(args):
            if args[i] == "--5h" and i + 1 < len(args):
                b5 = float(args[i + 1])
                i += 2
            elif args[i] == "--7d" and i + 1 < len(args):
                b7 = float(args[i + 1])
                i += 2
            elif args[i] == "--provider" and i + 1 < len(args):
                prov = args[i + 1]
                i += 2
            else:
                i += 1
        print(json_mod.dumps(qa.set_budget(budget_5h_wqu=b5, budget_7d_wqu=b7, provider=prov), indent=2))
    elif sub == "reset":
        prov = args[2] if len(args) > 2 and not args[2].startswith("-") else ""
        qa.reset_state(provider=prov)
        print("✔ Quota Autopilot state reset.")
    else:
        raise SystemExit("Usage: tokensafe quota [status [--json] | set-plan <plan> | set-budget --5h N --7d N | reset]")


def handle_team_cloud(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.team_cloud import TeamCloudPolicy
    sub = args[1].lower() if len(args) > 1 else "status"
    if sub == "opt-out":
        TeamCloudPolicy.set_opt_out(True)
        print("\033[32m✔ Team Cloud opted out on this device\033[0m")
        return
    elif sub in ("opt-in", "enable", "on"):
        TeamCloudPolicy.set_opt_out(False)
        print("\033[32m✔ Team Cloud opted in on this device\033[0m")
        return
    elif sub == "refresh":
        TeamCloudPolicy.get(force=True)
        sub = "status"
    if sub == "status":
        status = TeamCloudPolicy.status()
        if not status.get("supported"):
            print("\n  Team Cloud: no active Team license.\n")
        else:
            owner_state = "not configured" if not status.get("configured") else ("ON" if status.get("enabled") else "OFF")
            device_state = "managed" if status.get("enforcement") == "managed" else ("opted out" if status.get("opt_out") else "active")
            effective = status.get("effective") or {}
            print(f"\n  Team Cloud: owner={owner_state} | device={device_state} | enforcement={status.get('enforcement')}")
            print(f"    Team Cache: {'ON' if effective.get('team_cache') else 'OFF'}")
            print(f"    Team Memory: {'ON' if effective.get('team_memory') else 'OFF'}")
            print(f"    Team ID: {status.get('team_id') or '(not reported)'}")
            print("    Opt out: tokensafe team-cloud opt-out\n")
    else:
        print("Usage: tokensafe team-cloud [status | opt-out | opt-in | refresh]")
        sys.exit(1)


def handle_consent(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.consent import Consent, FEATURES
    sub = args[1].lower() if len(args) > 1 else "status"
    if sub == "status":
        print("\n\033[1m\033[36m🔐 TOKENSAFE FEATURE CONSENT 🔐\033[0m\n")
        for row in Consent.status():
            state = "\033[32m✔ granted\033[0m" if row["granted"] else "\033[33m○ not granted\033[0m"
            source = {"env": " [env override]", "file": " [file]"}.get(row["source"], "")
            print(f"  {row['feature']:<16} {state}{source}")
            print(f"    {row['description']}")
        from tokensafe.team_cloud import TeamCloudPolicy
        cloud = TeamCloudPolicy.status()
        if cloud.get("supported"):
            owner_state = "not configured" if not cloud.get("configured") else ("ON" if cloud.get("enabled") else "OFF")
            device_state = "opted out" if cloud.get("opt_out") else "active"
            print(f"\n  Team Cloud (owner-managed): {owner_state} | device: {device_state}")
        print("\n  Grant with: tokensafe consent grant team-cache")
        print("  Revoke with: tokensafe consent revoke team-cache\n")
    elif sub in ("grant", "allow", "on", "enable", "revoke", "deny", "off", "disable"):
        if len(args) < 3:
            print(f"Usage: tokensafe consent {sub} <{', '.join(sorted(FEATURES))}>")
            sys.exit(1)
        feature = args[2].strip().lower()
        try:
            if sub in ("grant", "allow", "on", "enable"):
                Consent.grant(feature)
                if feature.replace("-", "_") == "team_cache":
                    from tokensafe.team_cloud import TeamCloudPolicy
                    TeamCloudPolicy.set_opt_out(False)
                print(f"\033[32m✔ Consent granted: {feature}\033[0m (takes effect on the next prompt)")
            else:
                Consent.revoke(feature)
                if feature.replace("-", "_") == "team_cache":
                    from tokensafe.team_cloud import TeamCloudPolicy
                    TeamCloudPolicy.set_opt_out(True)
                if feature.replace("-", "_") == "team_cache":
                    try:
                        from tokensafe.team_cache import TeamCache
                        from tokensafe import team_outbox
                        TeamCache.clear_local_state()
                        team_outbox.drop_all()
                    except Exception as _ts_exc:
                        _ts_record_swallowed('commands.proxy', _ts_exc)
                print(f"\033[32m✔ Consent revoked: {feature}\033[0m")
        except ValueError as exc:
            print(f"\033[31mError: {exc}\033[0m")
            sys.exit(1)
    else:
        print("Usage: tokensafe consent [status | grant <feature> | revoke <feature>]")
        sys.exit(1)


def handle_login(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.license_manager import LicenseManager
    import urllib.request
    import webbrowser
    import platform

    from tokensafe.cloud_url import cloud_base_url
    cloud_url = cloud_base_url()
    active_tier, active_lic = LicenseManager.get_active_license()
    active_email = active_lic.get("email", "")

    print("\n\033[1m\033[36m╔════════════════════════════════════════════════════════════════════╗\033[0m")
    print("\033[1m\033[36m║             ⚡ TOKENSAFE ACCOUNT AUTHORIZATION ⚡                  ║\033[0m")
    print("\033[1m\033[36m╚════════════════════════════════════════════════════════════════════╝\033[0m\n")

    if active_email and active_email != "community@tokensafe.dev":
        print(f"  Currently logged in as: \033[32m{active_email}\033[0m (Tier: {active_tier.upper()})")
        if sys.stdin.isatty():
            ans = input("  Do you want to re-authenticate or switch accounts? [y/N]: ").strip().lower()
            if ans not in ("y", "yes"):
                print("  Keeping current authorization.\n")
                sys.exit(0)

    # 1. Request device code
    from tokensafe.version_checker import CURRENT_VERSION
    machine_fp = LicenseManager.get_machine_fingerprint()
    payload = {
        "machine_fp": machine_fp,
        "platform": platform.system()[:32],
        "arch": platform.machine()[:32],
        "agent": str(LicenseManager.detect_agent())[:32],
        "version": CURRENT_VERSION[:32],
        "hostname": platform.node()[:64]
    }
    try:
        req = urllib.request.Request(
            f"{cloud_url}/api/auth/device/code",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "TokenSafe/CLI-Login"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            init_data = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as exc:
        print(f"\033[31m✖ Could not connect to {cloud_url}: {exc}\033[0m")
        print("  Check your internet connection and try again.\n")
        sys.exit(1)

    if not (init_data.get("success") or init_data.get("ok")):
        print(f"\033[31m✖ Authorization initiation failed: {init_data.get('error')}\033[0m\n")
        sys.exit(1)

    user_code = init_data["user_code"]
    device_code = init_data["device_code"]
    verif_url = init_data.get("verification_uri_complete") or f"{init_data['verification_uri']}?code={user_code}"
    interval = init_data.get("interval", 3)

    print("  To authorize this device and connect your account:")
    print(f"    1. Confirm code:  \033[1m\033[33m{user_code}\033[0m")
    print(f"    2. In browser at: {verif_url}")
    print("    3. Sign in and click Confirm to authorize this device.\n")

    # Attempt to open browser automatically
    try:
        webbrowser.open(verif_url)
        print("  \033[2m(Opened verification page in your default browser)\033[0m")
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.proxy', _ts_exc)

    print("  Waiting for authorization in browser (Ctrl+C to abort)...", end="", flush=True)

    # 2. Polling loop
    spinner = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    spin_idx = 0
    approved_data = None

    try:
        start_time = time.time()
        while time.time() - start_time < 600:
            time.sleep(interval)
            spin_char = spinner[spin_idx % len(spinner)]
            spin_idx += 1
            print(f"\r  {spin_char} Waiting for authorization in browser (Ctrl+C to abort)...", end="", flush=True)

            try:
                poll_req = urllib.request.Request(
                    f"{cloud_url}/api/auth/device/poll",
                    data=json.dumps({"device_code": device_code}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "TokenSafe/CLI-Login"},
                    method="POST"
                )
                with urllib.request.urlopen(poll_req, timeout=4.0) as resp:
                    poll_data = json.loads(resp.read().decode("utf-8") or "{}")
            except Exception as _ts_exc:
                _ts_record_swallowed('commands.proxy', _ts_exc)
                continue

            status = poll_data.get("status")
            if status == "approved":
                approved_data = poll_data
                break
            elif status == "quota_exhausted":
                print(f"\n\n\033[31m✖ {poll_data.get('error')}\033[0m\n")
                sys.exit(1)
            elif status in ("expired", "denied"):
                print(f"\n\n\033[31m✖ Authorization {status}.\033[0m\n")
                sys.exit(1)

    except KeyboardInterrupt:
        print("\n\n\033[33m  Authorization cancelled by user.\033[0m")
        print("  Run 'tokensafe login' whenever you are ready.\n")
        sys.exit(130)

    if not approved_data:
        print("\n\n\033[31m✖ Authorization timed out. Please try again.\033[0m\n")
        sys.exit(1)

    # 3. Save license and device token
    lic_key = approved_data.get("license_key", "")
    dev_tok = approved_data.get("device_token", "")
    auth_email = approved_data.get("email") or approved_data.get("user_email") or ""

    ok, msg = LicenseManager.save_license(lic_key, device_token=dev_tok)
    if ok:
        valid, lic_meta, _ = LicenseManager.validate_license(lic_key)
        detected_tier = (lic_meta.get("tier") or approved_data.get("tier") or "free").lower()
        org_id = lic_meta.get("org")

        print(f"\r\033[K  \033[32m\033[1m✔ Successfully authenticated as {auth_email}!\033[0m")
        if detected_tier == "solo":
            print("  \033[32m✔ Solo Pro license activated (Unlimited tokens).\033[0m")
        elif detected_tier in ("team", "enterprise"):
            org_msg = f" [{org_id}]" if org_id else ""
            print(f"  \033[32m✔ Team license activated (Unlimited tokens, organization workspace{org_msg}).\033[0m")
        else:
            print("  \033[32m✔ Community Edition license activated (500,000 free tokens/month).\033[0m")
        print(f"  \033[36m✔ Web dashboard unlocked at:\033[0m https://tokensafe.dev/dashboard\n")
        try:
            from tokensafe.team_cloud import TeamCloudPolicy
            notice = TeamCloudPolicy.notice_text()
            if notice:
                print(f"  \033[36mℹ\033[0m {notice}")
                print("    Opt out: tokensafe team-cloud opt-out\n")
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.proxy', _ts_exc)

        # Sync local token metrics
        try:
            from tokensafe.telemetry_sync import TelemetrySync
            # 15 s covers a 100-event batch (3.3-4.2 s measured); the old 3 s
            # never completed one and left the dashboard empty.
            sync_res = TelemetrySync.sync(license_key=lic_key, timeout=15.0)
            if sync_res.get("success") and sync_res.get("synced_events", 0) > 0:
                print(f"  \033[36m✔ Synced {sync_res['synced_events']:,} optimization events to your cloud dashboard.\033[0m\n")
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.proxy', _ts_exc)
    else:
        print(f"\n\033[31m✖ Failed to save license: {msg}\033[0m\n")
        sys.exit(1)


def handle_logout(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.license_manager import LicenseManager, LICENSE_FILE, GLOBAL_LICENSE_FILE
    import urllib.request

    from tokensafe.cloud_url import cloud_base_url
    cloud_url = cloud_base_url()
    machine_fp = LicenseManager.get_machine_fingerprint()
    _, active_lic = LicenseManager.get_active_license()
    active_email = active_lic.get("email", "")
    active_key = LicenseManager.get_active_license_key()

    # 1. Unlink on server to free up device slot. The server identifies the
    # caller only from the Authorization header (the body email is honoured
    # for admins alone), so the license key must ride along.
    slot_freed = False
    unlink_error = ""
    if active_email and machine_fp and active_email != "community@tokensafe.dev":
        if not active_key:
            unlink_error = "no license key found to authenticate the request"
        else:
            import urllib.error
            try:
                req = urllib.request.Request(
                    f"{cloud_url}/api/auth/device/unlink",
                    data=json.dumps({"email": active_email, "machine_fp": machine_fp}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {active_key}",
                        "User-Agent": "TokenSafe/CLI-Logout",
                    },
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    body = json.loads(resp.read().decode("utf-8") or "{}")
                slot_freed = bool(body.get("success") or body.get("ok"))
                if not slot_freed:
                    unlink_error = str(body.get("error") or "server did not confirm the unlink")
            except urllib.error.HTTPError as exc:
                try:
                    unlink_error = str(json.loads(exc.read().decode("utf-8") or "{}").get("error") or exc)
                except Exception:
                    unlink_error = str(exc)
            except Exception as exc:
                unlink_error = str(exc)

    # 2. Remove local license files
    try:
        from tokensafe.team_cloud import TeamCloudPolicy
        from tokensafe import team_outbox
        TeamCloudPolicy.clear()
        team_outbox.drop_all()
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.proxy', _ts_exc)
    for p in LicenseManager._candidate_license_files():
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.proxy', _ts_exc)

    if unlink_error:
        print("\n\033[33m⚠ Logged out locally, but the server did not free this device slot.\033[0m")
        print(f"  Reason: {unlink_error}")
        print("  You can unlink it from the Devices list on https://tokensafe.dev/dashboard.")
    else:
        print("\n\033[32m✔ Successfully unlinked this device and logged out.\033[0m")
    if active_email and active_email != "community@tokensafe.dev":
        print(f"  Disconnected account: {active_email}")
    if slot_freed:
        print("  Your device slot has been freed.")
    print("  Run \033[36mtokensafe login\033[0m anytime to connect again.\n")


def handle_activate(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.license_manager import LicenseManager
    if len(args) < 2:
        print("Usage: tokensafe activate <LICENSE_KEY>")
        sys.exit(1)
    key = args[1].strip()
    ok, msg = LicenseManager.save_license(key)
    if ok:
        print(f"\n\033[32m\033[1m✔ {msg}\033[0m")
        # Automatically report version and seat activation to cloud
        try:
            from tokensafe.version_checker import VersionChecker
            VersionChecker.check_version(license_key=key, force_fetch=True)
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.proxy', _ts_exc)
        # Automatically sync existing local token metrics to newly activated license
        try:
            from tokensafe.telemetry_sync import TelemetrySync
            # Same 100-event batch budget as the login path above.
            sync_res = TelemetrySync.sync(license_key=key, timeout=15.0)
            if sync_res.get("success") and sync_res.get("synced_events", 0) > 0:
                print(f"  \033[36m✔ Synced {sync_res['synced_events']:,} past optimization events to cloud dashboard.\033[0m")
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.proxy', _ts_exc)
        print()
    else:
        print(f"\n\033[31m\033[1m✖ {msg}\033[0m\n")
        sys.exit(1)


def handle_sync(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.telemetry_sync import TelemetrySync
    print("\n\033[1m\033[36m⚡ SYNCHRONIZING TOKEN METRICS WITH DASHBOARD ⚡\033[0m\n")
    force_sync = "--force" in args or "-f" in args
    timeout = 30.0
    batch_size = 100
    if "--timeout" in args:
        idx = args.index("--timeout")
        if idx + 1 < len(args):
            try:
                timeout = float(args[idx + 1])
            except ValueError:
                pass
    if "--batch-size" in args:
        idx = args.index("--batch-size")
        if idx + 1 < len(args):
            try:
                batch_size = int(args[idx + 1])
            except ValueError:
                pass
    status_before = TelemetrySync.get_sync_status()
    print(f"  Local recorded events: {status_before['total_local_events']:,}")
    print(f"  Pending sync:          {status_before['pending_events']:,}\n")
    # A single stalled request used to end the run with a backlog already
    # partially sent (a client needed a dozen manual retries). Every batch
    # commits its cursor, so resume from it: retries make real progress
    # instead of re-sending the queue or giving up.
    res = TelemetrySync.sync(force=force_sync, timeout=timeout, batch_size=batch_size, verbose=True)
    for _attempt in range(5):
        if res.get("success"):
            break
        error = str(res.get("error") or "")
        if "Cloud API error" in error or not res.get("synced_events"):
            break  # auth/quota/HTTP failures do not heal on retry
        print(f"  \033[33m⚠ {error}\033[0m")
        print("  \033[36m↻ kept the acknowledged events, resuming from the last synced one…\033[0m")
        res = TelemetrySync.sync(force=False, timeout=timeout, batch_size=batch_size, verbose=True)
    if res.get("success"):
        print(f"  \033[32m✔ {res.get('message', 'Synchronized successfully.')}\033[0m")
        if "records_saved" in res:
            print(f"  New rows accepted:     {res.get('records_saved', 0):,} (duplicates: {res.get('duplicates', 0):,})")
        status_after = TelemetrySync.get_sync_status()
        print(f"  Total synced events:   {status_after['total_synced_events']:,}\n")
    else:
        print(f"  \033[31m✖ Sync failed: {res.get('error', 'Unknown error')}\033[0m\n")


def handle_license(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.license_manager import LicenseManager
    tier, payload = LicenseManager.get_active_license()
    print("\n\033[1m\033[36m⚡ TOKENSAFE LICENSE STATUS ⚡\033[0m\n")
    print(f"  Tier:       \033[32m\033[1m{tier.upper()}\033[0m")
    if tier == "guest":
        quota = LicenseManager.check_quota()
        q_saved = int(quota.get("monthly_saved", 0))
        q_limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("guest"))
        free_limit = LicenseManager.tier_monthly_limit("free")
        q_state = "\033[31mQUOTA REACHED (Optimizers paused)\033[0m" if quota.get("is_quota_exceeded") else "\033[32mActive\033[0m"
        print(f"  Status:     Guest Mode ({q_saved:,} / {q_limit:,} tokens this month · {q_state})")
        print("  Mode:       Local Offline (No account connected)")
        print(f"  Unlock {free_limit // 1000}k: \033[36mtokensafe login\033[0m (Free Community license + Web Dashboard)")
        print("  Solo Pro:   https://tokensafe.dev/signup (Unlimited tokens)\n")
    elif tier == "free":
        quota = LicenseManager.check_quota()
        q_saved = int(quota.get("monthly_saved", 0))
        q_limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("free"))
        q_state = "\033[31mQUOTA REACHED (Pro optimizations paused)\033[0m" if quota.get("is_quota_exceeded") else "\033[32mActive\033[0m"
        print(f"  Email:      {payload.get('email', 'community@tokensafe.dev')}")
        print(f"  Status:     Community Account ({q_saved:,} / {q_limit:,} measured tokens this month · {q_state})")
        print("  Upgrade:    https://tokensafe.dev/signup ($9/mo Solo with 7-Day Free Trial)\n")
    else:
        print(f"  Email:      {payload.get('email', 'N/A')}")
        if payload.get("trial"):
            print(f"  Mode:       \033[33m7-Day Free Trial\033[0m")
        exp = payload.get("expires_at", 0)
        if exp > 0:
            import datetime
            dt = datetime.datetime.fromtimestamp(exp).strftime('%Y-%m-%d %H:%M:%S')
            print(f"  Expires:    {dt}")
        else:
            print(f"  Expires:    Never (Lifetime)")
    for notice in LicenseManager.license_notices():
        print(f"  \033[33m⚠ {notice}\033[0m")
    profile, _sextant_tier = oumv_policy.current()
    if profile == oumv_policy.PROFILE_READ_ONLY:
        print("  Sextant:    read-only (observe everywhere; change/verify on Solo+)")
    else:
        print("  Sextant:    full (change and verify the running app)")
    print()


def handle_providers(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.distiller import UniversalDistiller
    print("\n\033[1m\033[36m⚡ TOKENSAFE PROMPT COMPILER ⚡\033[0m\n")
    if not UniversalDistiller.is_self_hosted():
        print("  \033[36mMode: Local regex compactor\033[0m — zero latency, zero cost,")
        print("  and no prompt ever leaves this machine.")
        print("  \033[2mManaged cloud distillation was retired (2026-12-07). For remote BYOK")
        print("  distillation in Docker, export TOKENSAFE_SELF_HOSTED=1.\033[0m\n")
    else:
        print("  \033[36mMode: Self-Hosted Docker (Custom BYOK Keys)\033[0m\n")
        configured = UniversalDistiller.get_configured_providers()
        all_p = UniversalDistiller.PROVIDERS
        for key, p in all_p.items():
            if key in configured:
                c = configured[key]
                print(f"  \033[32m✔\033[0m \033[1m{p['name']:<18}\033[0m [Active: {c['model']}]")
            else:
                print(f"  \033[2m○ {p['name']:<18} [Set {p['env_key']} to activate]\033[0m")
        print("\nSet environment variable or add to data/config.json to activate.\n")


def handle_panel(command: str, args: List[str], cli: Any) -> None:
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

    import json as _json
    from tokensafe import panel as _panel

    port_val = 7788
    host_val = "127.0.0.1"
    open_browser = True
    project_val = ""
    verbose = False
    state_file_val = ""
    print_port = False
    want_status = False
    want_stop = False
    port_fallback = False
    want_json = False
    i = 1
    while i < len(args):
        arg = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        if arg.startswith("--port="):
            try:
                port_val = int(arg.split("=", 1)[1])
            except ValueError:
                print("invalid --port value")
                sys.exit(2)
        elif arg == "--port" and nxt is not None:
            try:
                port_val = int(nxt)
                i += 1
            except ValueError:
                print("invalid --port value")
                sys.exit(2)
        elif arg.startswith("--host="):
            host_val = arg.split("=", 1)[1]
        elif arg == "--host" and nxt is not None:
            host_val = nxt
            i += 1
        elif arg.startswith("--project="):
            project_val = arg.split("=", 1)[1]
        elif arg == "--project" and nxt is not None:
            project_val = nxt
            i += 1
        elif arg.startswith("--state-file="):
            state_file_val = arg.split("=", 1)[1]
        elif arg == "--state-file" and nxt is not None:
            state_file_val = nxt
            i += 1
        elif arg == "--print-port":
            print_port = True
        elif arg == "--status":
            want_status = True
        elif arg == "--stop":
            want_stop = True
        elif arg == "--port-fallback":
            port_fallback = True
        elif arg == "--strict-port":
            port_fallback = False
        elif arg == "--json":
            want_json = True
        elif arg in ("--no-open", "--headless"):
            open_browser = False
        elif arg in ("--verbose", "-v"):
            verbose = True
        elif arg in ("--help", "-h"):
            print(
                "\n  tokensafe panel [--port N|0] [--host H] [--no-open] [--project PATH] [--verbose]\n"
                "                   [--strict-port | --port-fallback] [--state-file PATH] [--print-port]\n"
                "                   [--status [--json] | --stop [--json]]\n"
                "\n  Starts a local GUI control panel (loopback only by default): measured savings,\n"
                "  engine/OUMV versions, per-project OUMV wiring + permissions, curated commands.\n"
                "  --port 0 picks a free port; --no-open prints the URL without a browser.\n"
                "  --strict-port (default) exits 3 when the port is busy; --port-fallback probes +1..+20.\n"
                "  --state-file advertises the port for a desktop shell (default ~/.tokensafe/data/panel.json).\n"
                "  --print-port also prints TOKENSAFE_PANEL_PORT=<n>; --status/--stop act on that file.\n"
            )
            return
        else:
            print(f"unknown panel option: {arg}")
            sys.exit(2)
        i += 1
    if want_status or want_stop:
        report = _panel.status(state_file_val)
        if want_stop:
            stopped, message = _panel.stop(state_file_val)
            report.update(stopped=stopped, message=message)
            report["running"] = _panel.status(state_file_val)["running"]
        if want_json:
            print(_json.dumps(report, indent=2))
        elif report.get("stopped"):
            print(f"\n  Panel stopped ({report['url']})\n")
        elif report["running"]:
            print(f"\n  Panel:   {report['url']}  (pid {report['pid']})")
            if report.get("assets_dir"):
                print(f"  Assets:  {report['assets_dir']}")
            print(f"  Project: {report['project']}\n")
        else:
            detail = f" {report['message']}" if report.get("message") else ""
            print(f"\n  Panel is not running.{detail}\n")
        sys.exit(0 if report["running"] or report.get("stopped") else 1)
    sys.exit(_panel.run(port=port_val, host=host_val, open_browser=open_browser,
                        project=project_val, verbose=verbose,
                        state_file=state_file_val, print_port=print_port,
                        port_fallback=port_fallback))


def handle_desktop(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe import desktop as _desktop

    app_val = ""
    i = 1
    while i < len(args):
        arg = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        if arg.startswith("--app="):
            app_val = arg.split("=", 1)[1]
        elif arg == "--app" and nxt is not None:
            app_val = nxt
            i += 1
        elif arg == "--where":
            print(_desktop.find() or "not installed")
            return
        i += 1
    started, message = _desktop.launch(app_val)
    if started:
        print(f"\n  TokenSafe desktop started: {message}\n")
        return
    print(f"\n  {message}\n")
    print("  The same control panel opens in your browser without it:",
          "\n    tokensafe panel\n")
    sys.exit(1)

