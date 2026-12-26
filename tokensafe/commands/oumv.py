"""Auto-modularized CLI command handlers for ``tokensafe.cli``."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

from typing import Any, List

def handle_run_backend(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.auto_inject import backend_env, ensure_python_autoload

    argv_rest = [a for a in args[1:]]
    if not argv_rest:
        print(
            "usage: tokensafe run-backend <command...>\n"
            "  tokensafe run-backend uvicorn app:app --reload\n"
            "  tokensafe run-backend java OumvSpring.java --root . --port 7331\n"
            "  tokensafe run-backend php -S 127.0.0.1:7332 oumv-php --root ."
        )
        sys.exit(2)
    tool = argv_rest[0]
    resolved = shutil.which(tool)
    if not resolved:
        print(f"tokensafe run-backend: `{tool}` not found on PATH")
        sys.exit(127)
    # Every runtime TokenSafe launches is token-protected: a fresh token (or
    # the user's own) goes to the adapter and to the gateway's token file.
    token_roots = [os.getcwd()]
    root_flag = oumv_policy._flag_value(argv_rest, "--root")
    if root_flag:
        token_roots.append(os.path.abspath(root_flag))
    if os.path.basename(tool) in ("java", "php", "node", "npm", "npx"):
        print(f"⚡ Launching {os.path.basename(tool)} with the Sextant runtime")
        # Every adapter (Java and PHP sidecars included) reads the token from
        # the env, so it never lands on argv where `ps` would show it.
        env, argv_rest = oumv_policy.with_session_token(
            oumv_policy.spawn_env(), token_roots, "backend", argv=argv_rest, tool=tool
        )
        os.execvpe(resolved, argv_rest, env)
    ensure_python_autoload()
    env, argv_rest = oumv_policy.with_session_token(
        backend_env(), token_roots, "backend", argv=argv_rest, tool=tool
    )
    os.execvpe(resolved, argv_rest, env)


def handle_adapters(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.retrofit import get_adapters_catalog
    catalog = get_adapters_catalog()
    print(f"\n\033[1m\033[36m⚡ TOKENSAFE OUMV ADAPTERS CATALOG ⚡\033[0m\n")
    print(f"  {'ADAPTER ID':<20} {'PROFILE':<10} {'REPO':<26} {'STATUS':<10}")
    print("  " + "-" * 70)
    for a in catalog:
        color = "\033[32m" if a["status"] == "ready" else "\033[33m"
        print(f"  {a['id']:<20} {a['profile']:<10} {a['repo']:<26} {color}{a['status']:<10}\033[0m")
    print("\n  Run \033[1mtokensafe integrate\033[0m in any project to auto-detect and configure compatible adapters.\n")


def handle_oumv(command: str, args: List[str], cli: Any) -> None:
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

    sub = args[1] if len(args) > 1 else "status"
    if sub == "adoption":
        days = 30
        for i, arg in enumerate(args):
            if arg == "--days" and i + 1 < len(args):
                try:
                    days = int(args[i + 1])
                except ValueError:
                    days = 30
            elif arg.startswith("--days="):
                try:
                    days = int(arg.split("=", 1)[1])
                except ValueError:
                    days = 30
        adoption = MetricsTracker().get_oumv_adoption(days=days)
        if "--json" in args:
            import json as _adoption_json
            print(_adoption_json.dumps(adoption, indent=2, ensure_ascii=False))
            return

        def _pct(value):
            return f"{value * 100:.1f}%" if value is not None else "n/a"

        print(f"\nTokenSafe OUMV adoption (last {adoption['window_days']}d)")
        print(
            f"  oumv calls:    {adoption['oumv_calls_in_oumv_scope']:,} / "
            f"{adoption['tool_calls_in_oumv_scope']:,} tool calls in OUMV-capable "
            f"workspaces ({_pct(adoption.get('oumv_call_share'))})"
        )
        if adoption.get("tool_calls_no_adapter"):
            print(
                f"  no adapter:    {adoption['tool_calls_no_adapter']:,} tool calls in "
                f"workspaces without an OUMV adapter (excluded from the share)"
            )
        if adoption.get("tool_calls_scope_unknown"):
            print(
                f"  older events:  {adoption['tool_calls_scope_unknown']:,} tool calls "
                f"recorded before the workspace verdict was stored (excluded)"
            )
        actions = adoption.get("oumv_by_action") or {}
        if actions:
            print("  by action:     " + ", ".join(f"{k}={v}" for k, v in actions.items()))
        print(
            f"  followthrough: {adoption['oumv_informed_edit_sessions']} / "
            f"{adoption.get('supported_edit_sessions', adoption['edit_sessions'])} "
            f"supported edit sessions ({_pct(adoption.get('oumv_followthrough'))})"
        )
        print(
            f"  backed edits:  {adoption['oumv_backed_edits']} / {adoption['supported_edits']} "
            f"({_pct(adoption.get('oumv_backed_share'))})"
        )
        if adoption.get("oumv_delegated"):
            print(
                f"  delegated:     {adoption['oumv_delegated']:,} "
                f"(live={adoption.get('oumv_delegated_live', 0):,}, "
                f"static={adoption.get('oumv_delegated_static', 0):,}, "
                f"saved={adoption.get('oumv_delegated_saved_tokens', 0):,} tok)"
            )
        if adoption.get("oumv_verified_live"):
            print(
                f"  live verify:   {adoption.get('oumv_verified_live_passed', 0):,} / "
                f"{adoption['oumv_verified_live']:,} passed "
                f"({adoption.get('oumv_verified_live_sessions', 0):,} sessions)"
            )
        if adoption.get("oumv_skipped_non_code_edits"):
            print(
                f"  non-code skip: {adoption['oumv_skipped_non_code_edits']:,} edits "
                f"(CSS/docs/config/i18n excluded from OUMV)"
            )
        print(f"  basis:         {adoption['basis']} · details kept {adoption['window_days']}d\n")
        return

    # A session may hold several repos: `oumv status --workspace_dir <repo>`
    # must answer for that repo, not for the process cwd. The routing brief
    # and the apply_edits nudge both point at this form.
    workspace_dir = ""
    for i, arg in enumerate(args):
        if arg in ("--workspace_dir", "--workspace-dir") and i + 1 < len(args):
            workspace_dir = str(args[i + 1])
        elif arg.startswith(("--workspace_dir=", "--workspace-dir=")):
            workspace_dir = arg.split("=", 1)[1]
    workspace = os.path.abspath(os.path.expanduser(workspace_dir)) if workspace_dir else os.getcwd()
    if sub == "audit":
        from tokensafe.oumv_audit import format_oumv_audit, run_oumv_audit
        as_json = "--json" in args[2:]
        live_probe = "--no-live" not in args[2:]
        fail_on_high = "--fail-on-high" in args[2:]
        report = run_oumv_audit(workspace, live_probe=live_probe, pii_check=True)
        if as_json:
            print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        else:
            print(format_oumv_audit(report))
        if fail_on_high and (report.get("high_risk_count", 0) > 0 or not report.get("pii_redaction", {}).get("passed", True)):
            sys.exit(1)
        return
    if sub == "doctor":
        from tokensafe.retrofit import run_doctor
        if "--prune" in args[2:]:
            from tokensafe.oumv_gateway import OUMVGateway
            from tokensafe.context_index import ContextIndex
            from tokensafe.skeletonizer import Skeletonizer
            from tokensafe.result_ledger import prune_archives
            removed = OUMVGateway.prune_stale_descriptors(os.getcwd())
            if removed:
                print("removed stale OUMV descriptors:")
                for path in removed:
                    print(f"  - {path}")
            else:
                print("no stale OUMV descriptors to remove")
            index_stats = ContextIndex.prune()
            print(
                f"pruned context indexes: {index_stats['removed']} "
                f"({index_stats['freed_bytes'] // 1024} KB freed); "
                f"skeletons: {Skeletonizer.prune()}; "
                f"ledger archives: {prune_archives()}"
            )
            return
        deep = "--check" in args[2:]
        as_json = "--json" in args[2:]
        doc = run_doctor(workspace, deep_check=deep)
        if as_json:
            print(json.dumps(doc, indent=2, default=str))
            if deep and not doc.get("checks_passed", True):
                sys.exit(1)
            return
        print(f"\n\033[1m\033[36m⚡ TOKENSAFE OUMV DOCTOR ⚡\033[0m\n")
        print(f"  Config (.tokensafe/oumv.json):     {'✔ Present' if doc['config_present'] else '○ Not found (optional: zero-footprint mode needs none)'}")
        runtimes = doc.get('runtimes') or {}
        if not runtimes:
            print("  Runtime:                          ○ Offline (no runtime descriptor)")
        for kind, rt in sorted(runtimes.items()):
            if rt.get('state') == 'live':
                print(f"  Runtime {kind:<10}               ✔ live (handshake OK): {rt.get('url')}")
            else:
                print(f"  Runtime {kind:<10}               ⚠ stale: {rt.get('reason')} (clean up: tokensafe oumv doctor --prune)")
        fe = doc['detected_stack'].get('frontend')
        be = doc['detected_stack'].get('backend')
        print(f"  Detected Frontend:                 {fe['framework'] if fe else 'None'}")
        print(f"  Detected Backend:                  {be['framework'] if be else 'None'}")
        obs = doc['permissions'].get('observe', True)
        mut = doc['permissions'].get('mutate', True)
        print(f"  Observe Permission:               {'✔ Enabled' if obs else '○ Denied (policy: observe=false)'}")
        print(f"  Mutation Permission:              {'✔ Enabled (out-of-the-box, guarded)' if mut else '○ Read-only (mutate: false)'}")
        for slot, item in (doc.get('adapter_readiness') or {}).items():
            state = "✔ ready" if item["ready"] else "○ not ready"
            live = (
                " (live)" if item["live"]
                else (" (stale runtime)" if item.get("stale")
                else (" (auto-live)" if item.get("auto_live") else ""))
            )
            label = slot if item.get("profile", slot) == slot else f"{slot}->{item['profile']}"
            evidence = "zero-footprint dev bridge active" if (item["ready"] and item["live"] and "missing" in str(item.get("evidence") or "")) else item["evidence"]
            print(f"  Adapter {label:<10}             {state}{live}: {item['provider']}/{item['framework']} — {evidence}")
        print(f"  Ready for agent:                  {'✔ yes' if doc.get('ready_for_agent') else '○ no'}")
        for reason in doc.get('blocking') or []:
            print(f"    - {reason}")
        if deep:
            deep_info = doc.get("deep_check") or {}
            lic = deep_info.get("license") or {}
            print(f"  License / Tier:                   {lic.get('tier', 'free')} (write_allowed={lic.get('write_allowed', False)})")
            if deep_info.get("origin_guard"):
                print(f"  Origin Guard Probe:               {deep_info['origin_guard']}")
            print(f"  Deep Checks Passed:               {'✔ yes' if doc.get('checks_passed') else '✗ no'}")
            for iss in doc.get("issues") or []:
                print(f"    ! {iss}")
        try:
            from tokensafe.error_telemetry import get_summary
            err_sum = get_summary(include_disk=True, limit=5)
            if err_sum.get("total"):
                top_err = ", ".join(f"{k}={v}" for k, v in list(err_sum["counts"].items())[:4])
                print(f"  Swallowed Errors:                  ⚠ {err_sum['total']} ({top_err})")
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.oumv', _ts_exc)
        print()
        if deep and not doc.get("checks_passed", True):
            sys.exit(1)
    else:
        from tokensafe.oumv_gateway import OUMVGateway
        status = OUMVGateway.status(workspace_dir=workspace)
        print(f"\n\033[1m\033[36m⚡ TOKENSAFE OUMV RUNTIME STATUS ⚡\033[0m\n")
        print(f"  Frontend Runtime:  {status['frontend'].get('status', 'OK')} ({status['frontend'].get('name', 'N/A')})")
        print(f"  Backend Runtime:   {status['backend'].get('status', 'OK')} ({status['backend'].get('name', 'N/A')})")
        print(f"  Workspace:         {status.get('workspace')}\n")


def handle_dev(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.retrofit import detect_project_stack, resolve_zero_footprint_vite_command

    if "--help" in args or "-h" in args:
        print(
            "\n  tokensafe dev [path] [--port N] [--host H] [--open]\n"
            "                 [--framework react|vue|solid|angular] [--detach|--status|--stop|--log]\n"
            "\n  Starts the app's own Vite dev server with the tokensafe-ui OUMV bridge and\n"
            "  leaves the repository untouched. Needs a Vite frontend: React, Vue, Solid,\n"
            "  or Angular through @analogjs/vite-plugin-angular. Run it in the app directory.\n"
            "\n  --detach starts it in the background and waits for the OUMV handshake;"
            "\n  --status/--stop/--log manage that background server."
        )
        return
    target_dir = os.getcwd()
    port_val: Optional[int] = None
    host_val: Optional[str] = None
    framework_val: Optional[str] = None
    open_browser = False
    detach = False
    lifecycle: Optional[str] = None
    unknown_flags: List[str] = []
    i = 1
    while i < len(args):
        a = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        if a.startswith("--port="):
            try:
                port_val = int(a.split("=", 1)[1])
            except ValueError:
                pass
        elif a == "--port":
            if nxt is not None:
                try:
                    port_val = int(nxt)
                    i += 1
                except ValueError:
                    unknown_flags.append(a)
            else:
                unknown_flags.append(a)
        elif a.startswith("--host="):
            host_val = a.split("=", 1)[1]
        elif a == "--host":
            if nxt is not None and not nxt.startswith("-"):
                host_val = nxt
                i += 1
            else:
                host_val = "true"
        elif a == "--open":
            open_browser = True
        elif a == "--detach":
            detach = True
        elif a in ("--status", "--stop", "--log"):
            lifecycle = a[2:]
        elif a.startswith("--framework="):
            framework_val = a.split("=", 1)[1].strip().lower()
        elif a == "--framework":
            if nxt is not None and not nxt.startswith("-"):
                framework_val = nxt.strip().lower()
                i += 1
            else:
                unknown_flags.append(a)
        elif a.startswith("-"):
            unknown_flags.append(a)
        else:
            target_dir = os.path.abspath(a)
        i += 1
    if unknown_flags:
        print(f"⚠ Ignoring unsupported 'tokensafe dev' flag(s): {' '.join(unknown_flags)}")
    if lifecycle:
        from tokensafe import dev_supervisor
        result = (dev_supervisor.stop(target_dir) if lifecycle == "stop"
                  else dev_supervisor.log(target_dir) if lifecycle == "log"
                  else dev_supervisor.status(target_dir))
        if lifecycle == "log":
            print(result.get("text") or "(no dev log yet)")
        else:
            state = "LIVE" if result.get("live") else ("RUNNING" if result.get("running") else "STOPPED")
            extra = f" url={result.get('url')}" if result.get("url") else ""
            print(f"{state}{extra} pid={result.get('pid') or 0} log={result.get('log')}")
        return
    supported_frameworks = ("react", "vue", "solid", "angular")
    if framework_val is not None and framework_val not in supported_frameworks:
        print(
            f"✗ --framework {framework_val} is not served by `tokensafe dev`: "
            f"choose one of {', '.join(supported_frameworks)}."
        )
        sys.exit(2)
    # `tokensafe dev` cannot invent a frontend: without a Vite app the server
    # would serve an empty directory. Refuse with the reason and the nearest
    # frontend path instead of failing inside Vite.
    stack = detect_project_stack(target_dir)
    frontend = stack.get("frontend") or {}
    if not frontend:
        nested = [
            pkg.get("path")
            for pkg in (stack.get("packages") or [])
            if pkg.get("vite") and pkg.get("path") not in (None, ".")
        ]
        hint = f"\n  A Vite frontend lives in {nested[0]} — run `tokensafe dev` there." if nested else ""
        print(
            f"✗ No Vite frontend in {target_dir}. `tokensafe dev` starts the app's own Vite\n"
            f"  dev server (React, Vue, Solid, or Angular with @analogjs/vite-plugin-angular).{hint}"
        )
        sys.exit(1)
    if frontend.get("vite") and not frontend.get("oumv_supported", True):
        note = frontend.get("note") or f"status: {frontend.get('status')}"
        print(f"✗ {frontend.get('framework')} detected, but the OUMV dev bridge is not available: {note}")
        sys.exit(1)
    if framework_val is not None:
        detected_framework = str(frontend.get("framework") or "")
        if detected_framework and detected_framework != framework_val:
            print(
                f"✗ --framework {framework_val} does not match the detected frontend "
                f"({detected_framework}). `tokensafe dev` serves the app's own Vite frontend;\n"
                "  run it without --framework."
            )
            sys.exit(2)
    # In a monorepo the frontend is a nested package: run the server there,
    # not at the root that has no index.html.
    dev_root_arg = target_dir
    frontend_root = frontend.get("root")
    if frontend_root and frontend_root != ".":
        nested_dir = os.path.abspath(os.path.join(target_dir, frontend_root))
        if os.path.isdir(nested_dir):
            print(f"⚡ Using the {frontend.get('framework')} Vite frontend at {frontend_root}")
            target_dir = nested_dir
    if detach:
        from tokensafe import dev_supervisor
        extra: List[str] = []
        if port_val:
            extra += ["--port", str(port_val)]
        if host_val:
            extra += ["--host", host_val]
        if open_browser:
            extra.append("--open")
        if framework_val:
            extra += ["--framework", framework_val]
        dev_supervisor.start(dev_root_arg, extra_args=extra, interpreter=sys.executable)
        result = dev_supervisor.wait_live(dev_root_arg, timeout=20.0)
        if result.get("live"):
            print(f"✔ LIVE frontend={result.get('url') or result.get('live_ports')}")
        elif result.get("running"):
            print(f"⚠ Running, OUMV handshake not seen yet; log: {result.get('log')}")
        else:
            print(f"✗ Dev server exited; log: {result.get('log')}")
            sys.exit(1)
        try:
            from tokensafe.metrics import MetricsTracker as _MetricsTracker
            _MetricsTracker().record_event(
                session_id="tokensafe-dev", event_type="DEV_RUNTIME",
                original_tokens=0, optimized_tokens=0, measurement="estimated",
                details={"workspace": dev_root_arg, "live": bool(result.get("live")),
                         "frontend": result.get("url") or "", "pid": result.get("pid")},
            )
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.oumv', _ts_exc)
        return
    cmd, source = resolve_zero_footprint_vite_command(
        target_dir, port=port_val, host=host_val, open_browser=open_browser
    )
    print(f"⚡ Launching Zero-Footprint Vite OUMV server ({source})...")
    # The Vite bridge is a process-start profile: a free license must never
    # advertise write methods the engine would refuse anyway. The session
    # token is recorded for both the repo root and the nested frontend root.
    dev_env, _ = oumv_policy.with_session_token(
        oumv_policy.spawn_env(), [dev_root_arg, target_dir], "frontend"
    )
    proc = subprocess.run(cmd, cwd=target_dir, env=dev_env)
    sys.exit(proc.returncode)


def handle_eval(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.eval_harness import (
        ARMS,
        is_valid_arm,
        parse_arm,
        load_tasks,
        publish,
        render_markdown,
        run_matrix,
        write_artifacts,
    )

    def _eval_usage() -> str:
        return (
            "\n  tokensafe eval --tasks FILE [--repo DIR]... [--repos a,b]"
            "\n              [--arms plain,default,lean,default+skel] [--runs N] [--max-steps N] [--sequential]"
            "\n              [--budget USD] [--model M] [--rule FILE]... [--publish [--publish-dir DIR]]"
            "\n              [--json] [--dry-run]"
            "\n"
            "\n  Memory arms: default+nomem,default+mem_naive,default+mem,default+full_ctx --sequential"
            "\n"
            "\n  FILE is JSON: {\"tasks\": [{\"id\", \"prompt\", \"oracle\": [{\"name\", \"regex\"}]}]}."
            "\n  The agent writes one fact per line to ANSWER.md; the oracle checks those lines."
            "\n  Arms are the real tool profiles: plain (read/grep baseline), default (12 tools),"
            "\n  lean (6), default+skel (search also delivers skeletons). A +rule modifier adds"
            "\n  protocol text to the system prompt: `default+rule` the shipped text, `lean+rule@v2`"
            "\n  the file whose stem is v2 (pass --rule v2.md); @shipped stays the installer text."
            "\n  The report carries turns, replayed tokens, model calls and priced tokens per"
            "\n  solved task, and says which of the plan's budgets the run is under.\n"
        )

    def _flag(name: str, default: str = "") -> str:
        for i, arg in enumerate(args):
            if arg == name and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
        return default

    def _multi_flag(name: str) -> List[str]:
        vals: List[str] = []
        for i, arg in enumerate(args):
            if arg == name and i + 1 < len(args):
                vals.append(args[i + 1])
            elif arg.startswith(name + "="):
                vals.append(arg.split("=", 1)[1])
        return vals

    from tokensafe.eval_study import StudyConfigError, StudyStore, parse_weights

    weight_specs: List[str] = []
    for raw_w in _multi_flag("--weights"):
        weight_specs.extend(part.strip() for part in raw_w.split(",") if part.strip())
    try:
        weights = parse_weights(weight_specs) if weight_specs else None
    except StudyConfigError as exc:
        print(f"\n  eval: {exc}\n")
        sys.exit(1)

    study_dir = _flag("--study")
    if args and args[0] == "report":
        if not study_dir:
            print("\n  eval report: --study DIR is required\n")
            sys.exit(1)
        report = StudyStore(study_dir).build_report(weights_override=weights)
        if "--json" in args:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(render_markdown(report))
        return

    tasks_path = _flag("--tasks")
    if not tasks_path or not os.path.exists(tasks_path):
        print(_eval_usage())
        sys.exit(1)
    try:
        tasks = load_tasks(tasks_path)
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"\n  eval: {exc}\n")
        sys.exit(1)
    repos: List[str] = []
    for _i, _arg in enumerate(args):
        if _arg == '--repo' and _i + 1 < len(args):
            repos.append(args[_i + 1])
        elif _arg.startswith('--repo='):
            repos.append(_arg.split('=', 1)[1])
    _listed = _flag('--repos')
    if _listed:
        repos.extend(part.strip() for part in _listed.split(',') if part.strip())
    targets = [os.path.abspath(item) for item in dict.fromkeys(repos)] or [os.getcwd()]
    missing = [item for item in targets if not os.path.isdir(item)]
    if missing:
        print(f"\n  eval: --repo is not a directory: {', '.join(missing)}\n")
        sys.exit(1)
    repo = targets[0]
    rule_paths: List[str] = []
    for _i, _arg in enumerate(args):
        if _arg == '--rule' and _i + 1 < len(args):
            rule_paths.append(args[_i + 1])
    rules: Dict[str, str] = {}
    for _spec in rule_paths:
        # `--rule NAME=PATH` names a variant; a bare path is named by its stem.
        _name = ""
        _path = _spec
        if "=" in _spec:
            _candidate_name, _candidate_path = _spec.split("=", 1)
            if _candidate_name.strip() and _candidate_path.strip():
                _name, _path = _candidate_name.strip(), _candidate_path.strip()
        try:
            with open(_path, "r", encoding="utf-8") as _handle:
                _text = _handle.read()
        except OSError as _exc:
            print(f"\n  eval: --rule is not readable: {_exc}\n")
            sys.exit(1)
        if not _name:
            _name = os.path.splitext(os.path.basename(_path))[0]
        rules.setdefault(_name, _text)
    if rules:
        # `+rule` without a name means the first --rule file; `@shipped`
        # stays available so a variant can be compared with what ships.
        rules[""] = next(iter(rules.values()))
    arms = [part.strip() for part in (_flag('--arms') or 'plain,default').split(',') if part.strip()]
    # A misspelled arm must not silently become `default` and spend the budget.
    unknown = [part for part in dict.fromkeys(arms) if not is_valid_arm(part)]
    if unknown or not arms:
        print(f"\n  eval: unknown arm(s) {', '.join(unknown)}; arms are "
              f"{', '.join(ARMS)}, plus +skel / +rule[@NAME] / +nomem|mem|mem_naive|full_ctx modifiers\n")
        sys.exit(1)
    arms = list(dict.fromkeys(arms))
    runs = max(1, int(_flag("--runs", "1") or 1))
    max_steps = max(1, int(_flag("--max-steps", "12") or 12))
    budget = float(_flag("--budget", "0.5") or 0.5)
    model = _flag("--model") or os.environ.get("TOKENSAFE_EVAL_MODEL", "deepseek-chat")
    sequential = "--sequential" in args
    if not sequential and any(parse_arm(arm)[1].get("mem") for arm in arms):
        sequential = True
    if "--dry-run" in args:
        print(json.dumps({"tasks": [task["id"] for task in tasks], "arms": arms,
                          "repos": targets, "runs": runs, "max_steps": max_steps,
                          "model": model, "sequential": sequential,
                          "rules": sorted(set(rules) | {"shipped"})},
                          indent=2))
        return
    from tokensafe.bench.driver import DeepSeekClient

    private_paths = [os.path.abspath(p) for p in _multi_flag("--private")]
    if tasks_path:
        private_paths.append(os.path.abspath(tasks_path))
    include_ci = "--ci" in args or bool(study_dir)

    try:
        report = run_matrix(
            tasks, arms, repo, DeepSeekClient(model=model), runs=runs,
            max_steps=max_steps, budget_usd=budget, repos=targets,
            rules=rules or None, study_dir=study_dir,
            private_paths=private_paths or None,
            weights=weights, include_ci=include_ci, sequential=sequential,
        )
    except StudyConfigError as exc:
        print(f"\n  eval: {exc}\n")
        sys.exit(1)
    paths = write_artifacts(report)
    verdict = report["verdict"]
    published = None
    if '--publish' in args:
        if verdict["blocking"]:
            # A report that cannot be trusted must not become the published baseline.
            print("  not published: the run has a blocking finding (see the verdict)",
                  file=sys.stderr)
        else:
            published = publish(report, _flag('--publish-dir'))
    if '--json' in args:
        # stdout carries the report alone: scripts/release.py parses it whole.
        print(json.dumps(report, indent=2, ensure_ascii=False))
        for line in verdict["blocking"]:
            print(f"  ✘ eval: {line}", file=sys.stderr)
        for line in verdict["warnings"]:
            print(f"  ⚠ eval: {line}", file=sys.stderr)
    else:
        print(render_markdown(report))
        print(f"\n  artifacts: {paths['json']}\n             {paths['markdown']}")
        if published:
            print(f"  published: {published['json']}\n             {published['markdown']}")
    if verdict["blocking"]:
        sys.exit(1)


def handle_bench_oumv(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.bench import go_target, react_target
    from tokensafe.bench.runner import render_markdown, run_matrix, run_react_matrix, write_artifacts

    def _flag(name: str, default: str) -> str:
        for i, arg in enumerate(args):
            if arg == name and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
        return default

    if "--help" in args or "-h" in args:
        print(
            "\n  tokensafe bench-oumv [--target go|react] [--tasks all|id,id] [--arms baseline,oumv] "
            "[--runs N] [--budget USD] [--model NAME] [--max-steps N] [--dry-run] [--mechanics] [--json]\n"
            "\n  Measured agent run against DeepSeek with a hard USD cap. --dry-run prints the\n"
            "  matrix and the pricing without calling the provider. --mechanics measures the\n"
            "  runtime itself (payload sizes, verification latency, guard rejections), no model.\n"
        )
        return

    if "--mechanics" in args:
        # Deterministic runtime measurements: no provider call, no API key.
        from tokensafe.bench import mechanics

        results = mechanics.run()
        if "--json" in args:
            import json as _json
            print(_json.dumps(results, indent=2, ensure_ascii=False))
        else:
            print(mechanics.render_markdown(results))
        return

    target = _flag("--target", "go")
    catalogue = react_target.TASKS if target == "react" else go_target.TASKS
    tasks_arg = _flag("--tasks", "all")
    task_ids = list(catalogue) if tasks_arg == "all" else [t.strip() for t in tasks_arg.split(",") if t.strip()]
    arms = [a.strip() for a in _flag("--arms", "baseline,oumv").split(",") if a.strip()]
    runs = int(_flag("--runs", "1"))
    budget = float(_flag("--budget", "1.0"))
    model = _flag("--model", "deepseek-chat")
    max_steps = int(_flag("--max-steps", "14"))
    files = int(_flag("--files", "0"))

    if "--dry-run" in args:
        from tokensafe.bench.driver import PRICES

        sessions = len(task_ids) * len(arms) * runs
        print(f"\n  dry run: {target} · tasks={task_ids} · arms={arms} · runs={runs} → {sessions} sessions"
              + (f" · sandbox_files={files} (generated)" if files and target == "go" else ""))
        print(f"  model={model} prices={PRICES.get(model)} budget=${budget}")
        print("  no provider call was made\n")
        return

    as_json = "--json" in args
    print(f"\n⚡ OUMV bench ({target}): tasks={task_ids} runs={runs} model={model} budget=${budget}"
          + (f" sandbox_files={files}" if files and target == "go" else "") + "\n",
          file=(sys.stderr if as_json else sys.stdout))
    if target == "react":
        report = run_react_matrix(task_ids, arms, runs=runs, model=model, max_steps=max_steps, budget_usd=budget)
    else:
        report = run_matrix(task_ids, arms, runs=runs, model=model, max_steps=max_steps, budget_usd=budget,
                            files=files)
    paths = write_artifacts(report)
    if as_json:
        import json as _json
        print(_json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(render_markdown(report))
    print(f"artifacts: {paths['markdown']}\n           {paths['json']}\n",
          file=(sys.stderr if as_json else sys.stdout))

