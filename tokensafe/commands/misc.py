"""Auto-modularized CLI command handlers for ``tokensafe.cli``."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

from typing import Any, List

def handle_guard(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.guard import TokenSafeGuard
    sub = args[1] if len(args) > 1 else "help"
    if sub in ("audit", "scan"):
        target_path = args[2] if len(args) > 2 else os.getcwd()
        if not os.path.exists(target_path):
            print(f"\n\033[31m✖ Target path not found: {target_path}\033[0m\n")
            sys.exit(1)
        print(f"\n\033[1m\033[36m🛡️ TOKENSAFE SECURITY & HYGIENE AUDIT 🛡️\033[0m")
        print(f"  Target: {target_path}\n")
        violations = []
        files_scanned = 0
        code_exts = (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java")
        if os.path.isfile(target_path):
            files_scanned = 1
            try:
                with open(target_path, "r", encoding="utf-8", errors="replace") as fp:
                    content = fp.read()
                res = TokenSafeGuard.inspect_file_write(target_path, content)
                if res.blocked:
                    violations.append((os.path.basename(target_path), res.check_name, res.reason))
            except Exception as _ts_exc:
                _ts_record_swallowed('commands.misc', _ts_exc)
        else:
            _skip_dirs = {
                ".git", "node_modules", "dist", "build", ".next", ".venv", "venv",
                "__pycache__", ".bun-cache", ".worktrees", "backups", "live-backup",
                "latest-backup", "database-backup", "graphify-out", ".tokensafe",
                ".vite", ".zcode", "coverage", "vendor", ".cache", "out", "target",
            }
            for root, dirs, files in os.walk(target_path):
                in_claude = os.path.basename(root) == ".claude"
                dirs[:] = [
                    d for d in dirs
                    if d not in _skip_dirs and not (in_claude and d == "worktrees")
                ]
                for f in files:
                    if f.endswith(code_exts):
                        full_p = os.path.join(root, f)
                        try:
                            if os.path.getsize(full_p) > 512 * 1024:
                                continue
                            files_scanned += 1
                            with open(full_p, "r", encoding="utf-8", errors="replace") as fp:
                                content = fp.read()
                            res = TokenSafeGuard.inspect_file_write(full_p, content)
                            if res.blocked:
                                rel_p = os.path.relpath(full_p, target_path)
                                violations.append((rel_p, res.check_name, res.reason))
                        except Exception as _ts_exc:
                            _ts_record_swallowed('commands.misc', _ts_exc)
        if not violations:
            print(f"  \033[32m✔ All {files_scanned} files passed TokenSafe Guard audit cleanly! Zero secret fallbacks or SQLi.\033[0m\n")
        else:
            print(f"  \033[31m✖ Found {len(violations)} security violations in {files_scanned} files:\033[0m\n")
            for rel_p, check, reason in violations:
                print(f"    \033[31m• [{check}]\033[0m {rel_p}: {reason}")
            print()
            sys.exit(2)
    elif sub == "explain" and len(args) > 2:
        # Machine-checkable dry run: exit 2 when the command would be
        # blocked, and suggest the sanitised form to run instead.
        json_out = "--json" in args
        cmd_to_test = " ".join(a for a in args[2:] if a != "--json")
        res = TokenSafeGuard.inspect_command(cmd_to_test)
        status = "blocked" if res.blocked else ("warning" if getattr(res, "warning_only", False) else "allowed")
        suggestion = None
        # Named rewrite rules: an allowed command may still be rewritten for
        # token economy, and "why did it change my command?" deserves a rule
        # id, not a sentence to grep for.
        rewrite: dict = {"changed": False, "rules": []}
        try:
            from tokensafe.command_sanitizer import CommandSanitizer

            rewrite = CommandSanitizer.explain(cmd_to_test)
        except Exception:
            rewrite = {"changed": False, "rules": []}
        if res.blocked:
            sanitized = str(rewrite.get("rewritten") or "").strip()
            if sanitized and sanitized != cmd_to_test.strip():
                suggestion = sanitized
        if json_out:
            import json as _json
            print(_json.dumps({
                "command": cmd_to_test,
                "status": status,
                "check": res.check_name,
                "reason": res.reason,
                "suggestion": suggestion,
                "rewrite": rewrite,
            }, ensure_ascii=False))
        else:
            print(f"\n\033[1m\033[36m🛡️ TOKENSAFE GUARD EXPLAIN 🛡️\033[0m\n")
            print(f"  Command: \033[1m{cmd_to_test}\033[0m")
            if status == "blocked":
                print(f"  Status:  \033[31m\033[1mBLOCKED\033[0m [{res.check_name}]")
                print(f"  Reason:  {res.reason}")
                if suggestion:
                    print(f"  Instead: {suggestion}")
            elif status == "warning":
                print(f"  Status:  \033[33m\033[1mWARNING\033[0m [{res.check_name}]")
                print(f"  Notice:  {res.reason}")
            else:
                print("  Status:  \033[32m\033[1mALLOWED\033[0m (Command is safe and policy-compliant)")
            if not rewrite.get("policy", {}).get("enabled", True):
                print("  Rewrite: \033[33moff\033[0m (TOKENSAFE_SANITIZE_DISABLE is set: the command goes out as typed)")
            elif rewrite.get("rules"):
                saved = int(rewrite.get("tokens_saved") or 0)
                print(f"  Rewrite: \033[36m{len(rewrite['rules'])} rule(s)\033[0m, ~{saved} token(s) saved")
                for rule in rewrite["rules"]:
                    print(f"    \033[2m• {rule['name']}\033[0m — {rule['detail']}")
                if rewrite.get("rewritten"):
                    print(f"  Runs as: \033[1m{rewrite['rewritten']}\033[0m")
            else:
                print("  Rewrite: none (the command is already economical)")
            print()
        sys.exit(0 if status == "allowed" else 2)
    elif sub in ("check", "test") and len(args) > 2:
        cmd_to_test = " ".join(args[2:])
        print(f"\n\033[1m\033[36m🛡️ TOKENSAFE COMMAND GUARD CHECK 🛡️\033[0m\n")
        print(f"  Command: \033[1m{cmd_to_test}\033[0m")
        res = TokenSafeGuard.inspect_command(cmd_to_test)
        if res.blocked:
            print(f"  Status:  \033[31m\033[1mBLOCKED\033[0m [{res.check_name}]")
            print(f"  Reason:  {res.reason}\n")
        elif res.warning_only:
            print(f"  Status:  \033[33m\033[1mWARNING\033[0m [{res.check_name}]")
            print(f"  Notice:  {res.reason}\n")
        else:
            print(f"  Status:  \033[32m\033[1mALLOWED\033[0m (Command is safe and policy-compliant)\n")
    elif sub not in ("help", "--help", "-h", "check", "test") and len(args) > 1:
        cmd_to_test = " ".join(args[1:])
        print(f"\n\033[1m\033[36m🛡️ TOKENSAFE COMMAND GUARD CHECK 🛡️\033[0m\n")
        print(f"  Command: \033[1m{cmd_to_test}\033[0m")
        res = TokenSafeGuard.inspect_command(cmd_to_test)
        if res.blocked:
            print(f"  Status:  \033[31m\033[1mBLOCKED\033[0m [{res.check_name}]")
            print(f"  Reason:  {res.reason}\n")
        elif res.warning_only:
            print(f"  Status:  \033[33m\033[1mWARNING\033[0m [{res.check_name}]")
            print(f"  Notice:  {res.reason}\n")
        else:
            print(f"  Status:  \033[32m\033[1mALLOWED\033[0m (Command is safe and policy-compliant)\n")
    else:
        print("\nUsage:")
        print("  tokensafe guard \"<command>\"       Audit a terminal command line")
        print("  tokensafe guard check \"<command>\" Audit a terminal command line")
        print("  tokensafe guard explain \"<cmd>\" [--json]  Dry run: why it would be blocked (exit 2) + a safer form")
        print("  tokensafe guard audit [path]      Recursively audit source files for secrets & vulnerabilities\n")


def handle_dict(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe import i18n_catalog as _dict

    def _dflag(name: str, default: str = "") -> str:
        for i, arg in enumerate(args):
            if arg == name and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
        return default

    sub = args[1] if len(args) > 1 and not args[1].startswith("-") else ""
    if not sub or sub in ("help", "--help", "-h"):
        print(
            "\n  tokensafe dict lint --locale ru [--base en] [--severity high|all] [--limit N] [--json]"
            "\n  tokensafe dict coverage [--base en] [--json]"
            "\n  tokensafe dict show --locale ru --keys a.b,c.d [--json]"
            "\n  tokensafe dict apply --locale ru --patch @patch.json [--dry-run]"
            "\n  tokensafe dict apply --locale ru --patch @patch.json --add --after reviewGate.hero"
            "\n"
            "\n  Lint lists only suspect keys — untranslated, missing, orphan, placeholder"
            "\n  drift, English leakage, brand loss, length outliers, calque smells."
            "\n  apply writes values back in place: formatting, comments and key order"
            "\n  are preserved byte-for-byte. --patch takes @file (a path) or inline JSON."
            "\n  --add --after <key> inserts a NEW flat key after that key's line."
            "\n  --root picks the project (default: cwd).\n"
        )
        return

    root = _dflag("--root") or os.getcwd()
    messages_dir = _dict.resolve_messages_dir(root)
    if not messages_dir:
        print(f"\n  no message catalog found under {root}\n  pass --root <project>\n")
        sys.exit(1)
    flags = {
        "locale": _dflag("--locale") or _dflag("--l"),
        "base": _dflag("--base", "en"),
        "keys": _dflag("--keys"),
        "patch": _dflag("--patch"),
        "severity": _dflag("--severity", "all"),
        "limit": _dflag("--limit", "0"),
        "dry_run": "1" if "--dry-run" in args else _dflag("--dry-run"),
        "add": "1" if "--add" in args else "",
        "after": _dflag("--after"),
    }
    try:
        text, payload = _dict.run_command(messages_dir, sub, flags)
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"\n  dict {sub}: {exc}\n")
        sys.exit(1)
    if "--json" in args:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(text)


def handle_doctor(command: str, args: List[str], cli: Any) -> None:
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
    from tokensafe.competitors import CompetitorAuditor

    # `doctor prompt-audit` reads the always-on instruction files and reports
    # harness anti-patterns in model calls. Read-only: no rule file is edited.
    if "prompt-audit" in args:
        from tokensafe import prompt_audit as _prompt_audit
        _node = args.index("prompt-audit")
        _workspace = ""
        for _i, _arg in enumerate(args):
            if _arg in ("--workspace", "-C") and _i + 1 < len(args):
                _workspace = args[_i + 1]
        if (not _workspace and _node + 1 < len(args)
                and not args[_node + 1].startswith("-")):
            _workspace = args[_node + 1]
        _report = _prompt_audit.audit_paths(workspace=_workspace)
        if "--json" in args:
            print(json.dumps(_report, indent=2, ensure_ascii=False))
        else:
            print("\n" + _prompt_audit.render(_report))
        return

    # `doctor --audit-recent` inspects local metrics.db, swallowed_errors.json,
    # and proxy.log tail for unknown tools, unbound MCP calls, parse drops, and HTTP 4xx/5xx.
    if "--audit-recent" in args or "audit-recent" in args:
        from tokensafe import session_audit as _session_audit
        _days = 7
        for _i, _arg in enumerate(args):
            if _arg == "--days" and _i + 1 < len(args):
                try:
                    _days = max(1, int(args[_i + 1]))
                except ValueError:
                    _days = 7
            elif _arg.startswith("--days="):
                try:
                    _days = max(1, int(_arg.split("=", 1)[1]))
                except ValueError:
                    _days = 7
        _report = _session_audit.audit_recent_sessions(days=_days)
        if "--json" in args:
            print(json.dumps(_report, indent=2, ensure_ascii=False))
        else:
            print(_session_audit.render_session_audit(_report))
        if "--strict" in args and any(f.get("severity") == "high" for f in _report.get("findings") or []):
            sys.exit(1)
        return

    # `doctor --hook-budget` measures model-visible hook injections against
    # token budgets. Read-only: report first, exit 1 only with --strict.
    if "--hook-budget" in args or "hook-budget" in args:
        from tokensafe import hook_budget as _hook_budget
        _baseline = None
        for _i, _arg in enumerate(args):
            if _arg == "--baseline" and _i + 1 < len(args):
                _baseline = args[_i + 1]
            elif _arg.startswith("--baseline="):
                _baseline = _arg.split("=", 1)[1]
            elif _arg == "--budgets" and _i + 1 < len(args):
                _hook_budget.DEFAULT_BUDGETS.update(_hook_budget.load_budgets(args[_i + 1]))
            elif _arg.startswith("--budgets="):
                _hook_budget.DEFAULT_BUDGETS.update(_hook_budget.load_budgets(_arg.split("=", 1)[1]))
        _payload = _hook_budget.report_payload(
            _hook_budget.measure_hook_payloads(),
            baseline=_hook_budget.load_baseline(_baseline),
        )
        if "--json" in args:
            print(json.dumps(_payload, indent=2, ensure_ascii=False))
        else:
            print(_hook_budget.render_report(_payload))
        if "--strict" in args and not _payload.get("gate_ok"):
            sys.exit(1)
        return

    if "--json" in args:
        _out: Dict[str, Any] = {}
        if "--fix" in args:
            _out["fix"] = EnvironmentAuditor.auto_fix(dry_run="--dry-run" in args)
        _audit = EnvironmentAuditor.audit()
        _out["audit"] = _audit
        try:
            from tokensafe.quality_score import ContextQualityScore
            from tokensafe.governor import ContextBudget
            _window = ContextBudget.resolve_window()
            _overhead = (
                int(_audit.get("total_static_tokens_per_turn", 0) or 0)
                + int((_audit.get("ghost_tokens") or {}).get("ghost_tokens_per_turn", 0) or 0)
                + int((_audit.get("rules") or {}).get("total_tokens", 0) or 0)
            )
            _used_pct = round(min(100.0, (_overhead / _window) * 100.0), 1) if _window > 0 else 0.0
            _out["quality_score"] = ContextQualityScore.calculate(
                budget={"used_estimated": _overhead, "window_tokens": _window, "used_pct": _used_pct},
                audit=_audit,
            )
        except Exception:
            _out["quality_score"] = None
        try:
            from tokensafe.guard_telemetry import snapshot as _gs_snap
            _out["guard_scans"] = _gs_snap()
        except Exception:
            _out["guard_scans"] = {}
        try:
            _out["mcp_registration"] = EnvironmentAuditor.antigravity_registration()
        except Exception:
            _out["mcp_registration"] = {}
        try:
            _out["duplicate_mcp_servers"] = EnvironmentAuditor.duplicate_mcp_servers()
        except Exception:
            _out["duplicate_mcp_servers"] = []
        try:
            from tokensafe.host_capabilities import matrix_rows
            _out["host_capabilities"] = matrix_rows()
        except Exception:
            _out["host_capabilities"] = []
        try:
            _out["conflicts"] = CompetitorAuditor.audit()
        except Exception:
            _out["conflicts"] = []
        try:
            from tokensafe.environment_auditor import EST_TOKENS_PER_SKILL as _ETPS
            _skills_all = EnvironmentAuditor.list_skills(os.getcwd())
            _active_skills = [s for s in _skills_all if not s.get("disabled")]
            _out["skill_bloat"] = {
                "active_count": len(_active_skills),
                "total_count": len(_skills_all),
                "est_tokens_per_turn": len(_active_skills) * _ETPS,
                "threshold": 30,
                "bloated": len(_active_skills) > 30,
                "fix": "Disable unused skills via `tokensafe skills disable <name>` or archive unused SKILL.md directories." if len(_active_skills) > 30 else "",
            }
        except Exception:
            _out["skill_bloat"] = {}
        print(json.dumps(_out, indent=2, ensure_ascii=False, default=str))
        return

    if "--fix" in args:
        print("\n\033[1m\033[36m🔧 TOKENSAFE ENVIRONMENT AUTO-FIX 🔧\033[0m\n")
        if os.name == "nt":
            # `doctor --fix` is explicit: collapse duplicate installs (an old
            # npm/pip shim or a second, older .exe tree) onto the canonical
            # .exe copy. Without this the old one kept winning new shells.
            try:
                from tokensafe import install_hygiene
                dedupe_res = install_hygiene.dedupe("exe", yes=True)
                for item in dedupe_res.get("removed", []):
                    where = item.get("root") or item.get("path")
                    print(f"  \033[32m✔\033[0m removed duplicate {item['channel']} copy: {where}")
            except Exception as exc:
                print(f"  \033[33m⚠\033[0m duplicate cleanup failed: {exc}")
        fix_res = EnvironmentAuditor.auto_fix(dry_run="--dry-run" in args)
        for item in fix_res.get("fixed", []):
            print(f"  \033[32m✔\033[0m {item}")
        for item in fix_res.get("skipped", []):
            print(f"  \033[33m⚠\033[0m {item}")
        if not fix_res.get("fixed") and not fix_res.get("skipped"):
            print("  \033[32m✔\033[0m No auto-fixable config or ghost-token issues found.")
        # --fix also reconciles global wiring and rules: the old auto_fix
        # only cleaned configs and never rewrote a stale instruction block.
        # Project rules stay opt-in, exactly like `repair`: writing them
        # into whatever directory the host started in re-created the five
        # ghost rule files on every `doctor --fix`.
        try:
            from tokensafe.installer import AgentInstaller
            if "--dry-run" in args:
                print("  \033[2mDry run: agent wiring and rules were not touched; `tokensafe repair` rewrites them.\033[0m")
                repair_res: Dict[str, Any] = {"agents": {}, "rules": {}}
            else:
                repair_res = AgentInstaller.repair_all(
                    include_project="--project" in args or "--all" in args,
                )
            for key, item in repair_res["agents"].items():
                status = AgentInstaller.result_mark(item)
                print(f"  {status} {item['name']}: {item['message']}")
            for path in repair_res["rules"].get("changed", []):
                print(f"  \033[32m✔\033[0m rules refreshed: {path}")
            for path, err in repair_res.get("failures", {}).items():
                print(f"  \033[31m✖\033[0m {path}: {err}")
        except Exception as exc:
            print(f"  \033[33m⚠\033[0m wiring repair failed: {exc}")
        try:
            from tokensafe.paths import upgrade_tokensafe_gitignore
            gi_fix = upgrade_tokensafe_gitignore(os.getcwd(), dry_run="--dry-run" in args)
            prefix = "would upgrade" if "--dry-run" in args else "upgraded"
            for path in gi_fix.get("upgraded", []):
                print(f"  \033[32m✔\033[0m {prefix} .tokensafe/ ignore rules in {path}")
            for msg in gi_fix.get("skipped", []):
                print(f"  \033[33m⚠\033[0m {msg}")
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.misc', _ts_exc)
        print()
    print(EnvironmentAuditor.format_cli_report())
    # Guard coverage: scanned vs blocked, so "nothing to block" is distinguishable
    # from "the guard never ran".
    try:
        from tokensafe.guard_telemetry import format_line as _guard_scan_line
        print("\n\033[1m\033[36m\U0001f6e1\ufe0f GUARD SCANS \U0001f6e1\ufe0f\033[0m")
        print("  " + _guard_scan_line())
        print()
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.misc', _ts_exc)
    try:
        from tokensafe.license_manager import LicenseManager as _LM
        for _notice in _LM.license_notices():
            print(f"  \033[33m⚠\033[0m License: {_notice}")
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.misc', _ts_exc)
    # MCP registration: which tool prefix the host actually exposes, and how
    # many calls the server answered with `unknown tool` in the last 7 days.
    try:
        _reg = EnvironmentAuditor.antigravity_registration()
        _prefixes = ", ".join(p + "*" for p in _reg.get("prefixes") or []) or "not registered"
        _unknown = 0
        try:
            from tokensafe.metrics import MetricsTracker as _MT
            from tokensafe.timeutil import utc_cutoff_iso as _cutoff
            _unknown = _MT().count_all_events("UNKNOWN_TOOL", _cutoff(days=7))
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.misc', _ts_exc)
        print("\n\033[1m\033[36m\U0001f50c MCP REGISTRATION \U0001f50c\033[0m")
        print(f"  Antigravity tool prefix: {_prefixes}")
        print(f"  unknown tool calls (7d): {_unknown}")
        if _reg.get("double"):
            print("  \033[33m\u26a0\033[0m TokenSafe MCP is registered twice (plugin + user-level): run `tokensafe doctor --fix`")
        elif not _reg.get("prefixes") and not _reg.get("plugin_disabled"):
            print("  \033[33m\u26a0\033[0m TokenSafe MCP server is not registered for Antigravity: run `tokensafe repair`")
        if _unknown:
            print("  \033[33m\u26a0\033[0m The host advertised a tool name the server does not know \u2014 check the prefix above")
        print()
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.misc', _ts_exc)
    # Duplicate MCP registrations for one host: hygiene, not token savings.
    try:
        from tokensafe import mcp_duplicates as _mcp_dups
        _dups = EnvironmentAuditor.duplicate_mcp_servers()
        print("\n\033[1m\033[36m\U0001f9f9 DUPLICATE MCP SERVERS \U0001f9f9\033[0m")
        print(_mcp_dups.format_duplicates(_dups))
        print()
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.misc', _ts_exc)
    # Skill bloat check: >30 active SKILL.md files inflate every single turn.
    try:
        from tokensafe.environment_auditor import EST_TOKENS_PER_SKILL as _ETPS
        _active_skills = [s for s in EnvironmentAuditor.list_skills(os.getcwd()) if not s.get("disabled")]
        if len(_active_skills) > 30:
            _sk_tok = len(_active_skills) * _ETPS
            print("\n\033[1m\033[33m⚡ SKILL BLOAT ⚡\033[0m")
            print(f"  \033[33m⚠\033[0m {len(_active_skills)} active skills (~{_sk_tok:,} tokens/turn system-prompt overhead; target <= 30)")
            print("    Fix: disable unused skills with `tokensafe skills disable <name>` or archive unused SKILL.md directories.")
            print()
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.misc', _ts_exc)
    # Project .gitignore audit: warn when review.json/team.json are masked
    # by a blanket .tokensafe/ rule or when local artifacts are exposed.
    try:
        from tokensafe.paths import check_tokensafe_gitignore, format_tokensafe_gitignore_warning
        _gi = check_tokensafe_gitignore(os.getcwd())
        if _gi.get("checked") and (_gi.get("has_tokensafe_dir") or not _gi.get("ok")):
            print("\n\033[1m\033[36m\U0001f4e6 PROJECT .GITIGNORE \U0001f4e6\033[0m")
            if _gi.get("ok"):
                print("  \033[32m✔\033[0m .tokensafe/ local artifacts ignored; review.json & team.json visible")
            else:
                print(format_tokensafe_gitignore_warning(_gi))
            print()
    except Exception:
        pass
    if "--fix" in args:
        fixed_perms = EnvironmentAuditor.fix_prod_permissions()
        for path in fixed_perms:
            print(f"  \033[32m✔\033[0m chmod 600 {path}")
    print(EnvironmentAuditor.format_prod_report())
    # OUMV exposure check (audit §7.3): is /__oumv reachable in the
    # production build or deploy? --url probes a live instance.
    try:
        from tokensafe.prod_doctor import format_report, run_prod_doctor
        probe_url = None
        for i, a in enumerate(args):
            if a == "--url" and i + 1 < len(args):
                probe_url = args[i + 1]
            elif a.startswith("--url="):
                probe_url = a.split("=", 1)[1]
        print(format_report(run_prod_doctor(os.getcwd(), url=probe_url)))
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.misc', _ts_exc)
    # Honest per-host feature matrix: what is enforced vs merely available.
    try:
        from tokensafe.host_capabilities import matrix_rows
        print("\n\033[1m\033[36m⚡ HOST CAPABILITIES ⚡\033[0m")
        for row in matrix_rows():
            flags = []
            for key, label in (
                ("hooks", "hooks"),
                ("precompact", "pre-compact"),
                ("postcompact", "post-compact"),
                ("session_injection", "session-inject"),
                ("prompt_injection", "prompt-inject"),
                ("statusline", "statusline"),
                ("transcript", "transcript"),
            ):
                if row.get(key):
                    flags.append(label)
            print(f"  {row['host']:<15} {' · '.join(flags) if flags else 'MCP/rules only'}")
        print()
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.misc', _ts_exc)

    conflicts = CompetitorAuditor.audit()
    if conflicts:
        print("\n\033[1m\033[33m⚡ DETECTED CONFLICTING OR STALE TOOLS ⚡\033[0m")
        for c in conflicts:
            print(f"  • \033[1m{c['name']}\033[0m [{c['class']}]: {c['description']}")
            for tr in c['traces']:
                loc = tr.get('path') or tr.get('file') or tr.get('config')
                print(f"    - {tr['kind']}: {loc}")
        print("\n  💡 Tip: Run 'tokensafe doctor --cleanup' (or '--fix') to remove conflicting orphan hooks/rules.\n")

        if "--cleanup" in args:
            for c in conflicts:
                res = CompetitorAuditor.cleanup(c["id"])
                print(f"  \033[32m✔ Cleaned {c['name']}: {', '.join(res.get('removed', []))}\033[0m")

    try:
        from tokensafe.error_telemetry import get_summary
        err_sum = get_summary(include_disk=True, limit=5)
        if err_sum.get("total"):
            print(f"\n\033[1m\033[33m⚡ SWALLOWED SUBSYSTEM ERRORS ({err_sum['total']}) ⚡\033[0m")
            for sub, count in list(err_sum["counts"].items())[:6]:
                print(f"  • {sub}: {count}")
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.misc', _ts_exc)
def handle_web(command: str, args: List[str], cli: Any) -> None:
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

    if len(args) < 2:
        print("Usage: tokensafe web <url> [--section TITLE | --lines A-B | --query TERMS]")
        sys.exit(1)
    url = args[1].strip()
    section = query = lines = None
    ri = 2
    while ri < len(args):
        rarg = args[ri]
        rnext = args[ri + 1] if ri + 1 < len(args) else None
        if rarg == "--section" and rnext is not None:
            section = rnext
            ri += 2
            continue
        if rarg == "--query" and rnext is not None:
            query = rnext
            ri += 2
            continue
        if rarg == "--lines" and rnext is not None:
            lines = rnext
            ri += 2
            continue
        if rarg.startswith("--query="):
            query = rarg.split("=", 1)[1]
        elif rarg.startswith("--section="):
            section = rarg.split("=", 1)[1]
        elif rarg.startswith("--lines="):
            lines = rarg.split("=", 1)[1]
        ri += 1
    from tokensafe.web_reader import WebReader
    md, ok, err = WebReader.read_view(
        url, section=section, lines=lines, query=query, budget_bytes=8_800
    )
    if not ok:
        print(f"\033[31mError: {err}\033[0m")
        sys.exit(1)
    print(md)


def handle_search(command: str, args: List[str], cli: Any) -> None:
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

    query_parts: List[str] = []
    limit = 25
    target_dir = os.getcwd()
    refresh = True
    si = 1
    while si < len(args):
        sarg = args[si]
        snxt = args[si + 1] if si + 1 < len(args) else None
        if sarg == "--no-index":
            refresh = False
        elif sarg.startswith("--limit="):
            try:
                limit = int(sarg.split("=", 1)[1])
            except ValueError:
                pass
        elif sarg == "--limit" and snxt is not None:
            try:
                limit = int(snxt)
            except ValueError:
                pass
            si += 1
        elif sarg.startswith("--path="):
            target_dir = os.path.abspath(sarg.split("=", 1)[1])
        elif sarg == "--path" and snxt is not None:
            target_dir = os.path.abspath(snxt)
            si += 1
        elif not sarg.startswith("-"):
            query_parts.append(sarg)
        si += 1
    query = " ".join(query_parts).strip()
    if not query:
        print("Usage: tokensafe search <query> [--limit 25] [--path DIR] [--no-index]")
        sys.exit(2)
    if not os.path.isdir(target_dir):
        print(f"\033[31m✖ Directory not found: {target_dir}\033[0m")
        sys.exit(1)

    from tokensafe.fts_index import CodeFTSIndex
    idx_engine = CodeFTSIndex(target_dir)
    if refresh:
        idx_engine.index_files()
    results = idx_engine.search(query, limit=limit)
    if not results:
        print(f"No matches found for '{query}'.")
    else:
        print(f"\n\033[1m\033[36m⚡ SQLite FTS5 BM25 Search ({len(results)} matches for '{query}'):\033[0m\n")
        for r in results:
            print(f"  \033[32m{r['file']}:{r['line']}\033[0m: {r['content']}")
        print()


def handle_census(command: str, args: List[str], cli: Any) -> None:
    """Read-only corpus census (code / test / fixture / generated) and SCIP advice."""
    os, json, sys = cli.os, cli.json, cli.sys
    target_dir = os.path.abspath(cli._first_path_arg(args) or os.getcwd())
    if not os.path.isdir(target_dir):
        print(f"✖ Directory not found: {target_dir}")
        sys.exit(1)
    from tokensafe.census import run_census, write_repo_graph_config
    report = run_census(target_dir)
    written = None
    if "--write" in args:
        written = write_repo_graph_config(target_dir, report)
    if "--json" in args:
        payload = report.to_dict()
        if written:
            payload["written"] = written
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    print(report.format_text())
    if written:
        print(f"\n✔ Wrote {written}")


def handle_index(command: str, args: List[str], cli: Any) -> None:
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

    target_dir = ""
    scip_paths: List[str] = []
    i = 1
    while i < len(args):
        tok = args[i]
        if tok == "--scip" and i + 1 < len(args):
            scip_paths.append(args[i + 1])
            i += 2
            continue
        if tok.startswith("--scip="):
            scip_paths.append(tok.split("=", 1)[1])
            i += 1
            continue
        if not tok.startswith("-") and not target_dir:
            target_dir = tok
        i += 1
    target_dir = os.path.abspath(target_dir or os.getcwd())
    if not os.path.isdir(target_dir):
        print(f"\033[31m✖ Directory not found: {target_dir}\033[0m")
        sys.exit(1)
    as_json = "--json" in args
    force = "--force" in args
    from tokensafe.fts_index import CodeFTSIndex
    idx_engine = CodeFTSIndex(target_dir)
    if "--clear" in args or "--reset" in args:
        idx_engine.clear()
        if as_json:
            print(json.dumps({"cleared": True, "root": target_dir}))
        else:
            print(f"\033[32m✔ Cleared FTS index database for {target_dir}.\033[0m")
        return
    stats = idx_engine.index_files()
    scip_summary = None
    if scip_paths or "--graph" in args:
        from tokensafe.graph_engine import CodeGraph
        from tokensafe.graph.scip_overlay import apply_scip_overlay
        g = CodeGraph(target_dir, use_disk_cache=True)
        g.scan(force=force)
        if scip_paths:
            scip_summary = apply_scip_overlay(g, scip_paths)
        else:
            scip_summary = {
                "scip_artifacts": 0,
                "scip_files_covered": len(g.scip_doc_hashes),
                "scip_defs": 0,
                "scip_edges_added": 0,
            }
    if as_json:
        out = dict(stats)
        out["db_path"] = idx_engine.db_path
        if scip_summary is not None:
            out["scip"] = scip_summary
        print(json.dumps(out, indent=2))
        return
    print(f"\n\033[1m\033[36m⚡ SQLite FTS5 Full-Text Indexer ⚡\033[0m")
    print(f"  Scanned files: {stats['scanned_files']}")
    print(f"  Updated files: {stats['updated_files']}")
    print(f"  Indexed lines: {stats['indexed_lines']:,}")
    print(f"  Duration:      {stats['duration_ms']:.2f} ms")
    print(f"  Index path:    {idx_engine.db_path}")
    if scip_summary is not None:
        print(f"  SCIP files:    {scip_summary['scip_files_covered']} covered ({scip_summary['scip_edges_added']} verified edges)")
    print("")


def handle_graph(command: str, args: List[str], cli: Any) -> None:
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

    subcmd = args[1] if len(args) > 1 and not args[1].startswith("-") else ""
    if subcmd in ("publish", "repos", "status"):
        from tokensafe.team_graph import TeamGraphClient
        as_json = "--json" in args
        if subcmd == "repos":
            try:
                rows = TeamGraphClient.list_repos(force=True)
            except Exception as exc:
                print(f"✖ Team graph repos failed: {exc}")
                sys.exit(1)
            if as_json:
                print(json.dumps({"repos": rows}, indent=2))
                return
            print(f"Team Graph repositories ({len(rows)}):")
            for r in rows:
                scip = " · scip" if r.get("scip_enabled") else ""
                print(f"  - {r.get('repo_id')} · {str(r.get('head_sha') or '')[:8]}{scip}")
            return
        if subcmd == "publish":
            repo_id = None
            scip_paths: List[str] = []
            target_dir = ""
            idx = 2
            while idx < len(args):
                tok = args[idx]
                if tok == "--repo-id" and idx + 1 < len(args):
                    repo_id = args[idx + 1]
                    idx += 2
                    continue
                if tok == "--scip" and idx + 1 < len(args):
                    scip_paths.append(args[idx + 1])
                    idx += 2
                    continue
                if not tok.startswith("-") and not target_dir:
                    target_dir = tok
                idx += 1
            target_dir = os.path.abspath(target_dir or os.getcwd())
            try:
                res = TeamGraphClient.publish_repo(target_dir, repo_id=repo_id, scip_paths=scip_paths or None)
            except Exception as exc:
                print(f"✖ Team graph publish failed: {exc}")
                sys.exit(1)
            if as_json:
                print(json.dumps(res, indent=2))
            else:
                info = res.get("repo") or {}
                print(f"✔ Published {info.get('repo_id')} ({info.get('node_count')} symbols, {info.get('edge_count')} edges, backend={info.get('blob_backend')})")
            return
        try:
            rows = TeamGraphClient.list_repos(force=True)
        except Exception as exc:
            payload = {"connected": False, "error": str(exc)}
            print(json.dumps(payload, indent=2) if as_json else f"ℹ Team graph not connected: {exc}")
            return
        payload = {"connected": True, "repo_count": len(rows)}
        print(json.dumps(payload, indent=2) if as_json else f"✔ Team graph connected ({len(rows)} repo(s))")
        return

    from tokensafe.graph_engine import GraphEngine
    target_dir = _first_path_arg(args) or os.getcwd()
    if not os.path.isdir(target_dir):
        print(f"\n\033[31m✖ Directory not found: {target_dir}\033[0m\n")
        sys.exit(1)
    graph = GraphEngine.get_instance(target_dir)
    god_nodes = graph.get_god_nodes(top_n=7)
    if "--json" in args:
        print(json.dumps({
            "root": os.path.abspath(target_dir),
            "total_files": len(graph.file_symbols),
            "total_symbols": len(graph.symbols),
            "god_nodes": god_nodes,
        }, indent=2, ensure_ascii=False))
        return
    print(f"\n🔍 TokenSafe Graph Engine — Knowledge Graph & Centrality Analysis")
    print(f"   Indexed: {len(graph.file_symbols)} code files, {len(graph.symbols)} symbols\n")
    print("⚡ Architectural Hubs (God Nodes):")
    for idx, g in enumerate(god_nodes, 1):
        print(f"  {idx}. {g['file']}")
        print(f"     Degree Centrality: {g['centrality']} | Dependents: {g['dependents']} | Dependencies: {g['dependencies']} | Symbols: {g['symbols_count']}")
    print(f"\n💡 Tip: Run 'tokensafe map' to generate tokensafe-out/API_SURFACE.md\n")


def handle_map(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.graph_engine import GraphEngine
    target_dir = _first_path_arg(args) or os.getcwd()
    if not os.path.isdir(target_dir):
        print(f"\n\033[31m✖ Directory not found: {target_dir}\033[0m\n")
        sys.exit(1)
    graph = GraphEngine.get_instance(target_dir)
    out_file = os.path.join(os.path.abspath(target_dir), "tokensafe-out", "API_SURFACE.md")
    graph.generate_api_surface(out_file)
    if not os.path.exists(out_file):
        print(f"\n\033[31m✖ Could not write API Surface Map to: {out_file}\033[0m\n")
        sys.exit(1)
    print(f"\n✓ Generated API Surface Map: {out_file} ({os.path.getsize(out_file):,} bytes)")
    print(f"  AI agents can read this file in ~1.5k tokens instead of reading the entire repo.\n")


def handle_skeleton(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.graph_engine import GraphEngine
    positional = [a for a in args[1:] if not a.startswith("-")]
    if not positional:
        print("Usage: tokensafe skeleton <file_path> [target_symbol]")
        sys.exit(2)
    file_path = os.path.abspath(positional[0])
    target_symbol = positional[1] if len(positional) > 1 else None
    graph, _ = GraphEngine.for_file(file_path)
    res = graph.graph_guided_skeletonize(file_path, target_symbol)
    print(res)


def handle_markdown(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.dashboard import Dashboard
    print(Dashboard(MetricsTracker()).render_markdown())


def handle_redact(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.secret_redactor import SecretRedactor
    result = SecretRedactor.redact_text(sys.stdin.read())
    sys.stdout.write(result[0] if isinstance(result, tuple) else result)


def handle_prune(command: str, args: List[str], cli: Any) -> None:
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

    days = None
    max_events = None
    pr = 1
    while pr < len(args):
        if args[pr] == "--days" and pr + 1 < len(args):
            try:
                days = int(args[pr + 1])
            except ValueError:
                pass
            pr += 2
        elif args[pr] in ("--max", "--max-events") and pr + 1 < len(args):
            try:
                max_events = int(args[pr + 1])
            except ValueError:
                pass
            pr += 2
        else:
            pr += 1

    if days is None and max_events is None:
        days = 30
        max_events = 5000

    print(f"\n\033[1m\033[36m⚡ DATA RETENTION PRUNE ⚡\033[0m")
    kept = f"events newer than {days} days" if days is not None else "every event"
    print(f"Policy: keep {kept}, at most {max_events or 'unlimited'} granular rows.")
    res = MetricsTracker().prune(days=days, max_events=max_events, vacuum=True)
    b_before = res.get("db_size_before", 0) / 1024.0
    b_after = res.get("db_size_after", 0) / 1024.0
    print(f"\033[32m✔ Pruned {res['pruned_events']} granular events into lifetime rollup table.\033[0m")
    print(f"  DB Size: {b_before:.1f} KB ➔ {b_after:.1f} KB\n")


def handle_vacuum(command: str, args: List[str], cli: Any) -> None:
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

    print("\n\033[1m\033[36m⚡ VACUUMING METRICS DATABASE ⚡\033[0m")
    t = MetricsTracker()
    b_before = (os.path.getsize(t.db_path) if os.path.exists(t.db_path) else 0) / 1024.0
    t.vacuum()
    # Repair pass: rebuild session aggregates straight from events (guards
    # against sessions/events drift after crashes or manual DB edits).
    t.recalculate_sessions()
    b_after = (os.path.getsize(t.db_path) if os.path.exists(t.db_path) else 0) / 1024.0
    print(f"\033[32m✔ Database compacted + session aggregates rebuilt. Size: {b_before:.1f} KB ➔ {b_after:.1f} KB\033[0m\n")


def handle_expand_ref(command: str, args: List[str], cli: Any) -> None:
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

    if len(args) < 2:
        print("Usage: tokensafe expand-ref <hash8> [--offset N] [--limit M]")
        sys.exit(1)
    ref_hash = args[1].strip()
    offset, limit = 0, None
    rest = args[2:]
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in ("--offset", "--limit") and i + 1 < len(rest):
            try:
                value = int(rest[i + 1])
            except ValueError:
                print(f"\033[31mError: {arg} expects an integer.\033[0m")
                sys.exit(1)
            if arg == "--offset":
                offset = max(0, value)
            else:
                limit = max(1, value)
            i += 2
            continue
        if arg.startswith("--offset="):
            offset = max(0, int(arg.split("=", 1)[1]))
        elif arg.startswith("--limit="):
            limit = max(1, int(arg.split("=", 1)[1]))
        i += 1
    from tokensafe.stash import retrieve_block_page
    content, total_lines, _total_chars = retrieve_block_page(ref_hash, offset=offset, limit=limit)
    if content is None:
        print(f"\033[31mError: Stashed reference '{ref_hash}' not found or expired.\033[0m")
        sys.exit(1)
    print(content, end="" if content.endswith("\n") else "\n")
    if offset or limit is not None:
        start_line = offset + 1 if total_lines else 0
        end_line = min(total_lines, offset + (total_lines - offset if limit is None else limit))
        print(f"[TokenSafe: lines {start_line}-{end_line} of {total_lines}]", file=sys.stderr)


def handle_optimize_image(command: str, args: List[str], cli: Any) -> None:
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

    if len(args) < 2:
        print("Usage: tokensafe optimize-image <image_path> [--max-edge 1024]")
        sys.exit(1)
    img_path = args[1]
    max_edge = 1024
    if "--max-edge" in args:
        idx = args.index("--max-edge")
        if idx + 1 < len(args):
            try:
                max_edge = int(args[idx + 1])
            except ValueError:
                pass
    from tokensafe.image_downscale import ImageDownscaler
    res = ImageDownscaler.optimize(img_path, max_edge=max_edge)
    if not res.get("success"):
        print(f"\033[31mError: {res.get('error')}\033[0m")
        sys.exit(1)
    if res.get("was_downscaled"):
        print(f"\033[32m✔ Downscaled image using {res.get('engine')}:\033[0m {res['orig_dimensions']} ➔ {res['new_dimensions']}")
        print(f"  Saved vision tokens: ~{res['saved_tokens']} tokens")
        print(f"  Optimized image: {res['optimized_path']}")
    else:
        print(f"Image within bounds ({res.get('dimensions', 'N/A')} <= {max_edge}px). Using original file.")


def handle_prune_superseded(command: str, args: List[str], cli: Any) -> None:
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

    if len(args) < 2:
        print("Usage: tokensafe prune-superseded <transcript_path>")
        sys.exit(1)
    t_path = args[1]
    from tokensafe.superseded import SupersededPruner
    res = SupersededPruner.prune_transcript(t_path)
    if not res.get("success"):
        print(f"\033[31mError: {res.get('error')}\033[0m")
        sys.exit(1)
    print(f"\033[32m✔ Pruned {res['pruned_count']} superseded tool read(s) from transcript.\033[0m")
    print(f"  Saved context: ~{res['saved_tokens']} tokens")


def handle_injection_check(command: str, args: List[str], cli: Any) -> None:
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
    from tokensafe import provenance as _prov
    argv = args[1:]
    session = None
    words = []
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg in ("--session", "-s"):
            session = argv[idx + 1] if idx + 1 < len(argv) else None
            idx += 2
            continue
        if arg == "--json":
            idx += 1
            continue
        words.append(arg)
        idx += 1
    needle = " ".join(words).strip()
    if not needle:
        print("\033[31mUsage: tokensafe injection-check \"<text>\" [--session <id-prefix>] [--json]\033[0m")
        sys.exit(1)
    report = _prov.inspect(needle, session=session)
    if "--json" in argv:
        print(_json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print()
        print(_prov.render(report))
        color = {"delivered": "31", "model-invented": "32",
                 "model-output": "32", "absent": "33"}.get(report["verdict"], "0")
        print(f"\n\033[1m\033[{color}m▸ {report['verdict']}\033[0m")

