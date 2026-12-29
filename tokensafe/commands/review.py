"""Auto-modularized CLI command handlers for ``tokensafe.cli``."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

from typing import Any, List

def handle_review(command: str, args: List[str], cli: Any) -> None:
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
    from tokensafe import review_brief, review_gate, review_github_app, review_policy

    def _opt_val(flag: str, default: Optional[str] = None) -> Optional[str]:
        for idx, a in enumerate(args):
            if a == flag and idx + 1 < len(args):
                return args[idx + 1]
            if a.startswith(flag + "="):
                return a.split("=", 1)[1]
        return default

    ws = os.path.abspath(_opt_val("--project") or os.getcwd())
    sub = args[1] if len(args) > 1 and not args[1].startswith("-") else "run"

    if sub in ("help", "--help") or "--help" in args or "-h" in args:
        print(
            "\n  tokensafe review [run|init|mode|status|stats|calibrate|explain|policy|owners|fix|waive|freeze|rollout|audit|outcomes]\n"
            "                    [export-bundle|verify-bundle|link|unlink|github-app-serve|github-app-post|gitlab-post|gitlab-serve]\n"
            "  Options: [--project PATH] [--base REF] [--head REF] [--staged]\n"
            "           [--json] [--markdown] [--critic] [--no-critic] [--critic-bundle] [--test-cmd CMD]\n"
            "  Policy:  tokensafe review policy validate [--path FILE] [--json]\n"
            "           tokensafe review policy test <paths...> [--diff FILE] [--json]\n"
            "  Bundles: tokensafe review export-bundle --test-cmd CMD --output FILE [--base REF] [--json]\n"
            "           tokensafe review verify-bundle --bundle FILE --expected-sha256 HEX --allow-execution [--json]\n"
            "  Modes:   tokensafe review mode <dry_run|enforce> [--auto-merge-tier0 on|off]\n"
            "  Rollout: tokensafe review rollout [status|promote] | freeze on|off [--reason TEXT]\n"
            "  Stats:   tokensafe review stats [--json]\n"
            "  What-If: tokensafe review calibrate [--threshold N | --sweep STEP] [--min-sample N] [--json]\n"
            "  Owners:  tokensafe review owners [--author LOGIN] [--json]\n"
            "  Fix:     tokensafe review fix [--apply] [--allow-tier2] [--no-formatter] [--json]\n"
            "  Waivers: tokensafe review waive --reason TEXT [--ttl-hours 24] [--list|--revoke ID]\n"
            "  Audit:   tokensafe review audit [verify|export --format jsonl|cef]\n"
            "  GitHub:  tokensafe review link --installation-id ID [--mode dry_run|enforce] [--auto-merge-tier0] [--critic]\n"
            "           tokensafe review unlink --installation-id ID\n"
            "           tokensafe review github-app-serve [--host 127.0.0.1] [--port 8080]\n"
            "           tokensafe review github-app-post --repo owner/name --pr N\n"
            "  GitLab:  tokensafe review gitlab-post --project-id N --mr IID --repo group/project\n"
            "           tokensafe review gitlab-serve [--host 127.0.0.1] [--port 8081]\n"
        )
        return

    if sub == "init":
        access = review_policy.check_access()
        if not access.get("allowed"):
            print(f"\n\033[33m⚠ {access.get('reason')}\033[0m\n")
            sys.exit(2)
        mode_arg = _opt_val("--mode", "dry_run")
        cfg_path, cfg = review_policy.ensure_repo_config(ws, mode=mode_arg)
        print(f"\n\033[32m✔ Initialized Review Gatekeeper config at {cfg_path} (mode={cfg['mode']})\033[0m")
        try:
            from tokensafe.paths import check_tokensafe_gitignore, format_tokensafe_gitignore_warning
            gi = check_tokensafe_gitignore(ws)
            blocked = [item for item in gi.get("blocked_committable") or [] if item.get("path") == ".tokensafe/review.json"]
            if blocked:
                print(format_tokensafe_gitignore_warning({**gi, "blocked_committable": blocked, "exposed_local": []}))
        except Exception as _ts_exc:
            _ts_record_swallowed('commands.review', _ts_exc)
        print()
        return

    if sub == "mode":
        access = review_policy.check_access()
        if not access.get("allowed"):
            print(f"\n\033[33m⚠ {access.get('reason')}\033[0m\n")
            sys.exit(2)
        target_mode = args[2] if len(args) > 2 else ""
        auto_m_raw = _opt_val("--auto-merge-tier0")
        auto_m = None if auto_m_raw is None else (auto_m_raw.lower() in ("1", "true", "yes", "on"))
        try:
            cfg = review_policy.set_mode(ws, target_mode, auto_merge_tier0=auto_m)
            print(f"\n\033[32m✔ Review mode set to '{cfg['mode']}' (auto_merge_tier0={cfg['auto_merge_tier0']})\033[0m\n")
        except ValueError as exc:
            print(f"\n\033[31m✖ {exc}\033[0m\n")
            sys.exit(1)
        return

    if sub == "export-bundle":
        from tokensafe.review_bundle import BundleError, export_bundle

        cfg = review_policy.load_config(ws)
        cmd = _opt_val("--test-cmd") or str(cfg.get("test_command") or "").strip()
        out_file = _opt_val("--output") or ""
        if not cmd:
            print("\n  export-bundle: --test-cmd CMD (or configured test_command) is required\n", file=sys.stderr)
            sys.exit(2)
        try:
            res = export_bundle(
                ws,
                test_cmd=cmd,
                base_sha=_opt_val("--base") or "",
                output_path=out_file,
                compare_output_digest="--no-output-digest" not in args,
                allow_execution=True,
            )
        except (BundleError, OSError) as exc:
            print(f"\n  export-bundle failed: {exc}\n", file=sys.stderr)
            sys.exit(1)
        if "--json" in args:
            print(_json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"\n✔ Exported verification bundle (sha256={res['bundle_sha256']})")
            if out_file:
                print(f"  saved: {out_file}")
            print(f"  cases: {len(res['bundle']['cases'])} | exit={res['bundle']['exit_code']}\n")
        return

    if sub == "verify-bundle":
        from tokensafe.review_bundle import BundleError, verify_bundle

        bundle_file = _opt_val("--bundle") or ""
        expected_sha = _opt_val("--expected-sha256") or ""
        if not bundle_file or not expected_sha:
            print("\n  verify-bundle: --bundle FILE and --expected-sha256 HEX are required\n", file=sys.stderr)
            sys.exit(2)
        try:
            res = verify_bundle(
                ws,
                bundle_file,
                expected_sha256=expected_sha,
                python_bin=_opt_val("--python") or "",
                allow_execution="--allow-execution" in args,
            )
        except (BundleError, OSError) as exc:
            print(f"\n  verify-bundle error: {exc}\n", file=sys.stderr)
            sys.exit(2)
        if "--json" in args:
            print(_json.dumps(res, indent=2, ensure_ascii=False))
        else:
            verdict_txt = "PASSED" if res["passed"] else "FAILED"
            print(f"\nVerification bundle {verdict_txt} (cases={res['verified_cases_count']}, exit={res['exit_code']})")
            if res["missing_cases"]:
                print(f"  missing cases: {', '.join(res['missing_cases'])}")
            if res["regressed_cases"]:
                print(f"  regressed cases: {', '.join(res['regressed_cases'])}")
            print()
        sys.exit(0 if res["passed"] else 1)

    if sub == "status":
        access = review_policy.check_access()
        cfg = review_policy.load_config(ws)
        roi = review_policy.summarize_roi(ws)
        try:
            from tokensafe.paths import check_tokensafe_gitignore, format_tokensafe_gitignore_warning
            gi = check_tokensafe_gitignore(ws)
        except Exception:
            gi = {"checked": False, "ok": True, "blocked_committable": [], "exposed_local": []}
        payload = {"access": access, "config": cfg, "roi": roi, "gitignore": gi}
        if "--json" in args:
            print(_json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"\nTokenSafe Review Gatekeeper Status ({ws})")
            print(f"  License: {'allowed' if access.get('allowed') else 'locked'} (tier={access.get('tier')})")
            print(f"  Mode:    {cfg['mode']} | auto_merge_tier0={cfg['auto_merge_tier0']} | critic={cfg['semantic_critic']['enabled']}")
            print(f"  Tests:   {cfg.get('test_command') or '(not configured)'} | ci_checks={cfg.get('check_ci')}")
            print(f"  Runs:    {roi['total_runs']} | Tier0={roi['tiers']['tier_0']} ({roi['tier0_pct']}%) | Est. saved={roi['estimated_hours_saved']}h")
            loop_state = review_policy.load_loop_state(ws)
            if loop_state:
                print(f"  Loop:    diff={loop_state.get('diff_hash')} loops={loop_state.get('loop_count')} gate_passed={loop_state.get('gate_passed')}")
            blocked = [item for item in gi.get("blocked_committable") or [] if item.get("path") == ".tokensafe/review.json"]
            if blocked:
                print(format_tokensafe_gitignore_warning({**gi, "blocked_committable": blocked, "exposed_local": []}))
            print()
        return

    if sub == "github-app-serve":
        host = _opt_val("--host", "127.0.0.1") or "127.0.0.1"
        port = int(_opt_val("--port", "8080") or "8080")
        review_github_app.serve_github_app(host=host, port=port)
        return

    if sub == "link":
        inst_raw = _opt_val("--installation-id") or (args[2] if len(args) > 2 and not args[2].startswith("-") else "0")
        try:
            inst_id = int(inst_raw or 0)
        except ValueError:
            inst_id = 0
        if inst_id <= 0:
            print("Usage: tokensafe review link --installation-id <ID> [--mode dry_run|enforce] [--auto-merge-tier0] [--critic] [--org-id ID]")
            sys.exit(1)
        try:
            res = review_github_app.link_cloud_installation(
                inst_id,
                mode=_opt_val("--mode", "dry_run") or "dry_run",
                auto_merge_tier0="--auto-merge-tier0" in args,
                semantic_critic="--critic" in args,
                account_login=_opt_val("--login", "") or "",
                org_id=_opt_val("--org-id", "") or "",
            )
            if "--json" in args:
                print(_json.dumps(res, indent=2, ensure_ascii=False))
            else:
                inst = res.get("installation") or {}
                print(f"\n\033[32m✔ Linked GitHub App installation #{inst_id} (mode={inst.get('mode')}, subscribed={inst.get('subscribed')})\033[0m\n")
        except Exception as exc:
            print(f"\n\033[31m✖ {exc}\033[0m\n")
            sys.exit(1)
        return

    if sub == "unlink":
        inst_raw = _opt_val("--installation-id") or (args[2] if len(args) > 2 and not args[2].startswith("-") else "0")
        try:
            inst_id = int(inst_raw or 0)
        except ValueError:
            inst_id = 0
        if inst_id <= 0:
            print("Usage: tokensafe review unlink --installation-id <ID> [--org-id ID]")
            sys.exit(1)
        try:
            res = review_github_app.unlink_cloud_installation(inst_id, org_id=_opt_val("--org-id", "") or "")
            if "--json" in args:
                print(_json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"\n\033[32m✔ Unlinked GitHub App installation #{inst_id}\033[0m\n")
        except Exception as exc:
            print(f"\n\033[31m✖ {exc}\033[0m\n")
            sys.exit(1)
        return

    if sub == "github-app-post":
        repo_name = _opt_val("--repo", "") or ""
        pr_num = int(_opt_val("--pr", "0") or "0")
        if not repo_name or pr_num <= 0:
            print("Usage: tokensafe review github-app-post --repo owner/name --pr N [--base main] [--head HEAD] [--critic]")
            sys.exit(1)
        run_critic = True if "--critic" in args else (False if "--no-critic" in args else None)
        res = review_github_app.post_current_repo_pr(
            ws, repo_full_name=repo_name, pr_number=pr_num,
            base=_opt_val("--base"), head=_opt_val("--head"), run_critic=run_critic,
        )
        print(_json.dumps(res, indent=2, ensure_ascii=False))
        return

    if sub == "gitlab-post":
        from tokensafe import review_gitlab

        project_id = int(_opt_val("--project-id", "0") or "0")
        mr_iid = int(_opt_val("--mr", "0") or "0")
        repo_name = _opt_val("--repo", "") or ""
        if project_id <= 0 or mr_iid <= 0 or not repo_name:
            print(
                "Usage: tokensafe review gitlab-post --project-id N --mr IID --repo group/project "
                "[--base main] [--author LOGIN]"
            )
            sys.exit(1)
        try:
            res = review_gitlab.post_current_repo_mr(
                ws,
                project_id=project_id,
                mr_iid=mr_iid,
                repo_full_name=repo_name,
                target_branch=_opt_val("--base"),
                author=_opt_val("--author", "") or "",
            )
        except Exception as exc:
            print(f"\n\033[31m✖ {exc}\033[0m\n")
            sys.exit(1)
        print(_json.dumps(res, indent=2, ensure_ascii=False))
        return

    if sub == "gitlab-serve":
        from tokensafe import review_gitlab

        host = _opt_val("--host", "127.0.0.1") or "127.0.0.1"
        port = int(_opt_val("--port", "8081") or "8081")
        try:
            print(f"TokenSafe GitLab webhook listening on http://{host}:{port}/webhook/gitlab")
            review_gitlab.serve_gitlab_webhook(host, port)
        except KeyboardInterrupt:
            return
        except Exception as exc:
            print(f"\n\033[31m✖ {exc}\033[0m\n")
            sys.exit(1)
        return

    if sub == "stats":
        from tokensafe import review_outcomes, review_store

        cfg = review_policy.load_config(ws)
        store = review_store.ReviewStore(
            os.environ.get("TOKENSAFE_REVIEW_REPO") or os.path.basename(os.path.abspath(ws))
        )
        stats = review_outcomes.compute_stats(
            store.decisions(2000),
            store.outcomes(2000),
            min_sample=int((cfg.get("roi") or {}).get("min_sample") or 30),
        )
        payload = {"repo": store.repo, "chain": store.summary(), **stats}
        if "--json" in args:
            print(_json.dumps(payload, indent=2, ensure_ascii=False))
            return
        roi = stats["roi"]
        print(f"\nTokenSafe Review calibration ({store.repo})")
        print(
            f"  Tier 0 precision: {stats['tier_0_precision']:.1%} "
            f"(95% CI {stats['tier_0_precision_ci'][0]:.1%}–{stats['tier_0_precision_ci'][1]:.1%}, "
            f"N={stats['tier_0_merged']})"
        )
        print(
            f"  False escalation: {stats['false_escalation_rate']:.1%} "
            f"of {stats['tier_1_2_merged']} merged tier_1/2 PRs"
        )
        print(
            f"  ROI: {roi['basis']} · {roi['minutes_saved_per_pr']} min/PR · "
            f"{roi['estimated_total_hours']}h total (sample_sufficient={stats['sample_sufficient']})"
        )
        for tier, values in stats["per_tier"].items():
            print(
                f"  {tier}: n={values['n']} median={values['median_minutes']}m "
                f"p25={values['p25_minutes']}m p75={values['p75_minutes']}m"
            )
        print(f"  Audit chain: {'ok' if payload['chain']['chain_ok'] else 'BROKEN'} "
              f"(head {payload['chain']['chain_head'] or '-'})\n")
        return

    if sub == "calibrate":
        from tokensafe import review_calibrate, review_store

        cfg = review_policy.load_config(ws)
        store = review_store.ReviewStore(
            os.environ.get("TOKENSAFE_REVIEW_REPO") or os.path.basename(os.path.abspath(ws))
        )
        def _parse_int_flag(flag: str, raw: Optional[str], default: int, minimum: int = 0) -> int:
            if raw is None or raw == "":
                return default
            try:
                return max(minimum, int(raw))
            except ValueError:
                print(f"\n  review calibrate: invalid integer for {flag}: {raw!r}\n", file=sys.stderr)
                sys.exit(2)

        limit = _parse_int_flag("--limit", _opt_val("--limit", "2000"), 2000, 1)
        default_min_sample = int((cfg.get("roi") or {}).get("min_sample") or 30)
        min_sample = _parse_int_flag("--min-sample", _opt_val("--min-sample", ""), default_min_sample, 1)
        decisions = store.decisions(limit)
        outcomes = store.outcomes(limit)
        payload = {
            "repo": store.repo,
            "source": "local",
            "read_only": True,
            "min_sample": min_sample,
        }
        sweep_raw = _opt_val("--sweep")
        if sweep_raw is not None:
            step = _parse_int_flag("--sweep", sweep_raw, 5, 1)
            rows = review_calibrate.simulate_sweep(
                decisions, outcomes, step=step, min_sample=min_sample
            )
            payload.update({"mode": "sweep", "step": step, "rows": rows})
        else:
            t0_raw = cfg.get("tier0_max_score")
            current = int(t0_raw) if t0_raw is not None else 20
            thresh_raw = _opt_val("--threshold")
            threshold = _parse_int_flag("--threshold", thresh_raw, current, 0) if thresh_raw is not None else current
            payload.update({
                "mode": "single",
                "current_threshold": current,
                **review_calibrate.simulate_threshold(
                    decisions, outcomes, threshold, min_sample=min_sample
                ),
            })
        if "--json" in args:
            print(_json.dumps(payload, indent=2, ensure_ascii=False))
            return
        print(f"\nTokenSafe Review What-If calibration ({store.repo}) — read-only")
        rows = payload["rows"] if payload["mode"] == "sweep" else [payload]
        print(f"  {'score<=':<8} {'Tier0 share':>11} {'merged':>6} {'dirty':>6} {'dirty share (95% CI)':>24}  enough")
        for row in rows:
            ci = row["dirty_share_ci"]
            print(
                f"  {row['threshold']:<8} {row['pr_to_tier0_share']:>10.1%} {row['n_merged']:>6} "
                f"{row['dirty']:>6} {row['dirty_share']:>8.1%} ({ci[0]:.1%}–{ci[1]:.1%})"
                f"  {'yes' if row['sample_sufficient'] else 'no'}"
            )
        if payload["mode"] == "single":
            print(f"  baseline: tier_0 share {payload['baseline_tier0_share']:.1%}, "
                  f"dirty share {payload['baseline_dirty_share']:.1%}")
        print()
        return

    if sub == "owners":
        from tokensafe import review_owners
        from tokensafe.review_router import collect_git_diff, parse_unified_diff

        raw_diff, base_ref, head_ref = collect_git_diff(
            ws, _opt_val("--base"), _opt_val("--head"), staged="--staged" in args
        )
        changed = [cf.path for cf in parse_unified_diff(raw_diff)]
        cfg = review_policy.load_config(ws)
        routing_cfg = cfg.get("routing") or {}
        routing = review_owners.route_reviewers(
            ws,
            changed,
            changes=review_owners.changed_ranges_from_diff(raw_diff),
            author=_opt_val("--author", "") or "",
            max_reviewers=int(routing_cfg.get("max_reviewers") or 2),
            exclude_bots=bool(routing_cfg.get("exclude_bots", True)),
        )
        payload = {
            "repo": os.path.basename(os.path.abspath(ws)),
            "base": base_ref,
            "head": head_ref,
            "files": changed,
            "enabled": bool(routing_cfg.get("enabled")),
            **routing,
        }
        if "--json" in args:
            print(_json.dumps(payload, indent=2, ensure_ascii=False))
            return
        print(f"\nTokenSafe Review owners ({payload['repo']}, {len(changed)} files)")
        print(f"  Source: {routing.get('source')} · routing enabled={payload['enabled']}")
        if routing.get("reviewers"):
            print(f"  Request: {', '.join('@' + r for r in routing['reviewers'])}")
        if routing.get("candidates"):
            print(f"  Candidates: {', '.join(routing['candidates'][:10])}")
        if routing.get("teams"):
            print(f"  Teams (separate API): {', '.join(routing['teams'][:10])}")
        if not routing.get("candidates"):
            print("  No CODEOWNERS match and no blame owners for this diff.")
        print()
        return

    if sub == "fix":
        from tokensafe import review_fix
        from tokensafe.review_router import collect_git_diff

        raw_diff, base_ref, _head_ref = collect_git_diff(
            ws,
            base=_opt_val("--base"),
            head=_opt_val("--head"),
            staged="--staged" in args,
        )
        report = review_gate.evaluate_review(
            ws,
            raw_diff=raw_diff,
            base=_opt_val("--base"),
            head=_opt_val("--head"),
            staged="--staged" in args,
            test_cmd="",
            run_critic=False,
            record_telemetry=False,
        )
        plan = review_fix.plan_fixes(
            ws,
            raw_diff=raw_diff,
            report=report,
            apply="--apply" in args,
            allow_tier2="--allow-tier2" in args,
            run_formatter="--no-formatter" not in args,
        )
        if "--json" in args:
            print(_json.dumps(plan, indent=2, ensure_ascii=False))
            return
        if plan.get("refused"):
            print(f"\nTokenSafe Review fix refused: {plan.get('reason')}\n")
            sys.exit(1)
        mode = "applied" if plan["apply"] else "dry-run"
        print(f"\nTokenSafe Review fix ({mode}, base {base_ref}, tier {report.tier})")
        for fix in plan.get("fixes") or []:
            print(f"  secret → env: {fix['file']} → ${fix['env_var']}")
        for item in plan.get("formatter") or []:
            command = item.get("command") or "formatter"
            if item.get("skipped") or item.get("dry_run"):
                print(f"  formatter: {command} ({item.get('skipped') or 'dry-run'})")
            else:
                print(f"  formatter: {command} (exit {item.get('status')})")
        for note in plan.get("skipped") or []:
            print(f"  skipped: {note}")
        if not plan.get("fixes"):
            print("  Nothing mechanical to fix.")
        if not plan["apply"]:
            print("\n  Re-run with --apply to write these changes.\n")
        else:
            print()
        return

    if sub == "policy":
        policy_action = args[2].lower() if len(args) > 2 else "validate"
        if policy_action == "validate":
            target_path = _opt_val("--path") or review_policy.config_path(ws)
            if not os.path.isfile(target_path):
                res = review_policy.validate_policy_config(review_policy.load_config(ws), ws)
                res["source"] = "defaults (no .tokensafe/review.json)"
            else:
                try:
                    with open(target_path, "r", encoding="utf-8") as fh:
                        raw_cfg = _json.load(fh)
                except (OSError, ValueError) as exc:
                    err_out = {"valid": False, "errors": [f"cannot parse {target_path}: {exc}"], "warnings": []}
                    print(_json.dumps(err_out, indent=2) if "--json" in args else f"\n  ✗ {err_out['errors'][0]}\n")
                    sys.exit(1)
                    return
                res = review_policy.validate_policy_config(raw_cfg, ws)
                res["source"] = target_path
            if "--json" in args:
                print(_json.dumps(res, indent=2, ensure_ascii=False))
            else:
                mark = "\033[32m✔ Valid\033[0m" if res["valid"] else "\033[31m✗ Invalid\033[0m"
                print(f"\n  TokenSafe Review policy validate: {mark} ({res['source']})")
                print(f"  canonical_policy_hash: {res.get('policy_hash', '')}")
                for err in res.get("errors") or []:
                    print(f"    error: {err}")
                for warn in res.get("warnings") or []:
                    print(f"    warning: {warn}")
                print()
            if not res["valid"]:
                sys.exit(1)
            return

        if policy_action == "test":
            from tokensafe.review_router import _is_critical_path
            from tokensafe.review_rules import DEFAULT_PACKS, escalate_tier, evaluate_rules
            from tokensafe.file_kinds import (
                is_doc_like,
                is_infra_like,
                is_policy_file,
                is_test_config,
                is_test_like,
            )

            cfg = review_policy.load_config(ws)
            diff_file = _opt_val("--diff")
            raw_diff = ""
            if diff_file and os.path.isfile(diff_file):
                with open(diff_file, "r", encoding="utf-8", errors="replace") as fh:
                    raw_diff = fh.read()
            pos_paths: List[str] = []
            skip_next = False
            for a in args[3:]:
                if skip_next:
                    skip_next = False
                    continue
                if a in ("--project", "--diff", "--path", "--base", "--head"):
                    skip_next = True
                    continue
                if not a.startswith("-"):
                    pos_paths.append(a)
            if raw_diff and not pos_paths:
                from tokensafe.review_router import parse_unified_diff
                pos_paths = [cf.path for cf in parse_unified_diff(raw_diff)]
            if not raw_diff and pos_paths:
                synth = []
                for p in pos_paths:
                    synth.append(f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1,0 +1,1 @@\n+// synthetic check\n")
                raw_diff = "".join(synth)

            crit_patterns = cfg.get("critical_paths") or []
            file_results = []
            tier = "tier_0"
            for p in pos_paths:
                kinds = {
                    "is_doc": is_doc_like(p),
                    "is_test": is_test_like(p),
                    "is_test_config": is_test_config(p),
                    "is_infra": is_infra_like(p),
                    "is_policy": is_policy_file(p),
                }
                crits = _is_critical_path(p, crit_patterns)
                file_results.append({
                    "path": p,
                    "kinds": [k for k, v in kinds.items() if v],
                    "critical_hits": crits,
                })
                if crits:
                    tier = "tier_2"
                elif kinds.get("is_test") and tier == "tier_0":
                    tier = "tier_1"

            rules_cfg = cfg.get("rules") or {}
            hits = evaluate_rules(
                pos_paths,
                raw_diff,
                packs=rules_cfg.get("packs") or DEFAULT_PACKS,
                overrides=rules_cfg.get("overrides"),
                critical_patterns=crit_patterns,
            )
            tier = escalate_tier(tier, hits)
            out = {
                "tier": tier,
                "files": file_results,
                "rules_fired": [h["id"] for h in hits],
                "rules": hits,
            }
            if "--json" in args:
                print(_json.dumps(out, indent=2, ensure_ascii=False))
            else:
                print(f"\n  TokenSafe Review policy test → {tier}")
                for item in file_results:
                    flags = ",".join(item["kinds"]) or "code"
                    crit = f" CRITICAL={item['critical_hits']}" if item["critical_hits"] else ""
                    print(f"    {item['path']} [{flags}]{crit}")
                for h in hits:
                    print(f"    rule {h['id']} [{h['tier']}]: {h['reason']}")
                print()
            return

        print("Usage: tokensafe review policy [validate [--path FILE]|test <paths...> [--diff FILE]] [--json]")
        sys.exit(1)
        return

    if sub == "explain":
        report = review_gate.evaluate_review(
            ws,
            base=_opt_val("--base"),
            head=_opt_val("--head"),
            staged="--staged" in args,
            test_cmd="",
            run_critic=False,
            record_telemetry=False,
        )
        if "--json" in args:
            print(_json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
            return
        a = report.assessment
        print(f"\nTokenSafe Review explain — {report.tier} (score {a.score}/100)")
        print(f"  Stage/action: {report.stage}/{report.action} · policy {report.policy_hash[:12]}")
        print(f"  Signals: files, graph · diff {a.diff_hash}")
        breakdown = getattr(a, "score_breakdown", None) or {}
        if breakdown:
            print("  Score breakdown:")
            for factor, pts in breakdown.items():
                print(f"    {factor:<22} +{int(pts):>3}")
            print(f"    {'TOTAL (capped 100)':<22}  {int(a.score):>3}/100 -> {report.tier}")
        if report.rules_fired:
            print(f"  Rules fired: {', '.join(report.rules_fired)}")
        for rule in report.rules[:10]:
            evidence = (rule.get("evidence") or [{}])[0]
            print(
                f"  rule {rule.get('id')} [{rule.get('tier')}] {rule.get('reason')} — "
                f"{evidence.get('file', '-')}:{evidence.get('line', 0)}"
            )
        if a.critical_paths_hit:
            print(f"  Critical paths: {', '.join(a.critical_paths_hit[:6])}")
        for cf in a.files[:20]:
            flags = [k for k in ("is_doc", "is_test", "is_infra", "is_policy", "is_schema", "is_god_node") if getattr(cf, k, False)]
            print(f"  {cf.status:8} {cf.path} ({', '.join(flags) or 'code'})")
        for h in a.hotspots[:10]:
            print(f"  hotspot {h.file}:L{h.new_start} — {'; '.join(h.hotspot_reasons[:3])}")
        for f in report.findings[:10]:
            print(f"  finding [{f.severity}] {f.file}:{f.line} ({f.category}) {f.message}")
        print()
        return

    if sub == "waive":
        from tokensafe import review_waivers

        if "--list" in args:
            waivers = review_waivers.load_waivers(ws)
            if "--json" in args:
                print(_json.dumps(waivers, indent=2, ensure_ascii=False))
            else:
                for w in waivers:
                    print(f"  {w.get('id')} diff={w.get('diff_hash') or '-'} pr={w.get('pr') or '-'} "
                          f"expires={w.get('expires_at')} — {w.get('reason')}")
                if not waivers:
                    print("  No waivers.")
            return
        revoke_id = _opt_val("--revoke", "")
        if revoke_id:
            ok = review_waivers.revoke_waiver(ws, revoke_id)
            print(f"  {'Revoked' if ok else 'Not found'}: {revoke_id}")
            sys.exit(0 if ok else 1)
        reason = _opt_val("--reason", "") or ""
        diff_hash = _opt_val("--diff-hash", "") or ""
        pr_num = int(_opt_val("--pr", "0") or "0")
        if not diff_hash and not pr_num:
            import hashlib
            from tokensafe.review_router import collect_git_diff

            raw, _, _ = collect_git_diff(
                ws,
                base=_opt_val("--base"),
                head=_opt_val("--head"),
                staged="--staged" in args,
                for_push="--push" in args,
            )
            diff_hash = hashlib.sha256((raw or "").encode("utf-8", "ignore")).hexdigest()[:16]
        try:
            waiver = review_waivers.add_waiver(
                ws,
                reason=reason,
                diff_hash=diff_hash,
                pr=pr_num,
                ttl_hours=int(_opt_val("--ttl-hours", "24") or 24),
                actor=os.environ.get("USER") or os.environ.get("USERNAME") or "",
            )
        except ValueError as exc:
            print(f"\n\033[31m✖ {exc}\033[0m\n")
            sys.exit(1)
        print(
            _json.dumps(waiver, indent=2)
            if "--json" in args
            else f"\n\033[32m✔ Waiver {waiver['id']} until {waiver['expires_at']} "
            f"(loop cap only; security blockers still apply)\033[0m\n"
        )
        return

    if sub == "freeze":
        target = args[2].lower() if len(args) > 2 else ""
        if target not in ("on", "off"):
            print("Usage: tokensafe review freeze on|off [--reason TEXT]")
            sys.exit(1)
        cfg = review_policy.set_freeze(ws, target == "on", _opt_val("--reason", "") or "")
        state = "frozen" if cfg["rollout"]["freeze"] else "active"
        print(f"\n\033[32m✔ Review auto-merge {state}\033[0m\n")
        return

    if sub == "rollout":
        import tokensafe.review_contracts as _contracts

        action = args[2].lower() if len(args) > 2 else "status"
        cfg = review_policy.load_config(ws)
        stage = cfg["rollout"]["stage"]
        if action == "status":
            payload = {"stage": stage, "freeze": cfg["rollout"]["freeze"], "policy_hash": cfg["policy_hash"]}
            print(
                _json.dumps(payload, indent=2)
                if "--json" in args
                else f"\n  Rollout stage: {stage} | freeze={cfg['rollout']['freeze']} | policy={cfg['policy_hash'][:12]}\n"
            )
            return
        if action == "promote":
            order = list(_contracts.STAGES)
            idx = order.index(stage) if stage in order else 0
            next_stage = order[min(idx + 1, len(order) - 1)]
            cfg = review_policy.set_stage(ws, next_stage)
            print(f"\n\033[32m✔ Rollout promoted: {stage} → {cfg['rollout']['stage']}\033[0m\n")
            return
        print("Usage: tokensafe review rollout [status|promote]")
        sys.exit(1)
        return

    if sub == "audit":
        from tokensafe import review_store

        action = args[2].lower() if len(args) > 2 else "verify"
        store = review_store.ReviewStore(
            os.environ.get("TOKENSAFE_REVIEW_REPO") or os.path.basename(os.path.abspath(ws))
        )
        if action == "verify":
            problems = store.verify()
            if problems:
                print("\n".join(problems))
                sys.exit(1)
            print(f"\n\033[32m✔ Audit chain ok ({store.chain_head() or 'empty'})\033[0m\n")
            return
        if action == "sync":
            from tokensafe import review_audit

            cfg = review_policy.load_config(ws)
            cloud = review_audit.flush_cloud(store, cfg)
            sink = review_audit.flush_sink(store, cfg)
            print(_json.dumps({"cloud": cloud, "sink": sink}, indent=2) if "--json" in args else
                  f"  Cloud: sent={cloud.get('sent')} pending={cloud.get('pending')} · "
                  f"Sink: sent={sink.get('sent')} pending={sink.get('pending')}")
            return
        if action == "export":
            fmt = (_opt_val("--format", "jsonl") or "jsonl").lower()
            for record in reversed(store.decisions(int(_opt_val("--limit", "1000") or 1000))):
                if fmt == "cef":
                    from tokensafe.review_audit import _to_cef

                    print(_to_cef(record))
                else:
                    print(_json.dumps(record, ensure_ascii=False, sort_keys=True))
            return
        print("Usage: tokensafe review audit [verify|export --format jsonl|cef]")
        sys.exit(1)
        return

    if sub == "outcomes":
        action = args[2].lower() if len(args) > 2 else "sync"
        if action != "sync":
            print("Usage: tokensafe review outcomes sync [--repo owner/name] [--limit N]")
            sys.exit(1)
        from tokensafe import review_store

        store = review_store.ReviewStore(
            os.environ.get("TOKENSAFE_REVIEW_REPO") or os.path.basename(os.path.abspath(ws))
        )
        repo_full = _opt_val("--repo", "") or (store.repo if "/" in store.repo else "")
        token = (os.environ.get("GITHUB_TOKEN") or "").strip()
        if "/" not in repo_full or not token:
            print("  outcomes sync needs --repo owner/name (or TOKENSAFE_REVIEW_REPO) and GITHUB_TOKEN.")
            sys.exit(1)
        owner, repo_name = repo_full.split("/", 1)
        synced = 0
        for decision in store.decisions(int(_opt_val("--limit", "50") or 50)):
            pr_num = int(decision.get("pr") or 0)
            if pr_num <= 0 or store.get_outcome(str(decision.get("decision_id") or "")):
                continue
            status, pr_data = review_github_app._gh_request(
                "GET",
                f"{review_github_app._github_api_base()}/repos/{owner}/{repo_name}/pulls/{pr_num}",
                token,
            )
            if status != 200 or not isinstance(pr_data, dict):
                continue
            payload = {
                "action": "closed",
                "repository": {"full_name": repo_full},
                "pull_request": pr_data,
            }
            review_github_app.handle_pr_closed_event(payload, token=token)
            synced += 1
        print(f"  Synced outcomes: {synced}")
        return

    run_critic = True if "--critic" in args else (False if "--no-critic" in args else None)
    include_bundle = "--critic-bundle" in args
    report = review_gate.evaluate_review(
        ws,
        base=_opt_val("--base"),
        head=_opt_val("--head"),
        staged="--staged" in args,
        run_critic=run_critic,
        include_bundle=include_bundle,
        test_cmd=_opt_val("--test-cmd"),
        source="cli",
    )
    if not report.allowed:
        if "--json" in args:
            print(_json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        else:
            print(review_brief.render_terminal(report))
        sys.exit(2)
    if "--json" in args:
        print(_json.dumps(report.to_dict(include_bundle=include_bundle), indent=2, ensure_ascii=False))
    elif "--markdown" in args:
        print(review_brief.render_markdown(report))
    else:
        print(review_brief.render_terminal(report))
    if report.mode == "enforce" and not report.gate_passed:
        sys.exit(1)
    return


def handle_trajectory(command: str, args: List[str], cli: Any) -> None:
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

    from tokensafe.atomic_io import write_text_atomic
    from tokensafe.trajectory import (
        TrajectoryError,
        follow_trajectory,
        load_trajectory,
        record_trajectory,
        render_trajectory_html,
    )

    sub = args[1] if len(args) > 1 and not args[1].startswith("-") else "help"

    def _tflag(name: str, default: str = "") -> str:
        for idx, a in enumerate(args):
            if a == name and idx + 1 < len(args):
                return args[idx + 1]
            if a.startswith(name + "="):
                return a.split("=", 1)[1]
        return default

    if sub in ("help", "--help", "-h"):
        print(
            "\n  tokensafe trajectory record [--transcript FILE] [--session ID] [--study DIR]\n"
            "                              [--label TEXT] [--project NAME] --output FILE\n"
            "                              [--site HTML] [--follow] [--interval S] [--max-seconds S]\n"
            "  tokensafe trajectory site [FILE ...] --output VIEWER.html [--title TEXT]\n"
            "  tokensafe trajectory show FILE [--json]\n"
        )
        return

    if sub == "record":
        out_file = _tflag("--output")
        if not out_file:
            print("\n  trajectory record: --output FILE is required\n", file=sys.stderr)
            sys.exit(2)
        kwargs = {
            "transcript_path": _tflag("--transcript") or None,
            "metrics_db_path": _tflag("--metrics-db") or None,
            "session_id": _tflag("--session") or None,
            "study_dir": _tflag("--study") or None,
            "project": _tflag("--project") or "",
            "label": _tflag("--label") or "",
            "output_path": out_file,
            "site_path": _tflag("--site") or None,
        }
        try:
            if "--follow" in args:
                doc = follow_trajectory(
                    interval=float(_tflag("--interval", "5") or 5),
                    max_seconds=float(_tflag("--max-seconds", "30") or 30),
                    **kwargs,
                )
            else:
                doc = record_trajectory(**kwargs)
        except (TrajectoryError, OSError) as exc:
            print(f"\n  trajectory record error: {exc}\n", file=sys.stderr)
            sys.exit(1)
        if "--json" in args:
            print(json.dumps(doc, indent=2, ensure_ascii=False))
        else:
            t = doc["totals"]
            print(f"\n✔ Recorded trajectory ({doc['project']} · {doc['label']}) -> {out_file}")
            print(f"  steps={len(doc['steps'])} turns={t['turns']} saved={t['saved_measured_tokens']}+{t['saved_estimated_tokens']} snapshots={doc['recorder']['snapshots']}\n")
        return

    if sub == "site":
        out_html = _tflag("--output")
        if not out_html:
            print("\n  trajectory site: --output VIEWER.html is required\n", file=sys.stderr)
            sys.exit(2)
        skip = set()
        for idx, a in enumerate(args):
            if idx == 0 or idx == 1:
                skip.add(idx)
            elif a in ("--output", "--title"):
                skip.add(idx)
                skip.add(idx + 1)
            elif a.startswith(("--output=", "--title=")):
                skip.add(idx)
        input_files = [a for idx, a in enumerate(args) if idx not in skip and not a.startswith("-")]
        try:
            loaded = [load_trajectory(p) for p in input_files]
        except (TrajectoryError, OSError, json.JSONDecodeError) as exc:
            print(f"\n  trajectory site error: {exc}\n", file=sys.stderr)
            sys.exit(1)
        html_out = render_trajectory_html(loaded, title=_tflag("--title", "TokenSafe Trajectory"))
        write_text_atomic(out_html, html_out)
        print(f"\n✔ Wrote offline trajectory viewer ({len(loaded)} run(s)) -> {out_html}\n")
        return

    if sub == "show":
        file_arg = args[2] if len(args) > 2 else ""
        if not file_arg:
            print("\n  trajectory show: FILE is required\n", file=sys.stderr)
            sys.exit(2)
        try:
            doc = load_trajectory(file_arg)
        except (TrajectoryError, OSError, json.JSONDecodeError) as exc:
            print(f"\n  trajectory show error: {exc}\n", file=sys.stderr)
            sys.exit(1)
        if "--json" in args:
            print(json.dumps(doc, indent=2, ensure_ascii=False))
        else:
            t = doc["totals"]
            print(f"\nTrajectory: {doc['project']} ({doc['label']}) [v{doc['schema_version']}]")
            print(f"  Steps:   {len(doc['steps'])} | Turns: {t['turns']} | Tool calls: {t['tool_calls']} | Wall: {t['wall_seconds']}s")
            print(f"  Tokens:  in={t['input_tokens']} cache={t['cache_read_tokens']} out={t['output_tokens']} saved={t['saved_measured_tokens']}+{t['saved_estimated_tokens']}")
            print(f"  Sources: {doc['sources']}\n")
        return

    print("\n  trajectory: unknown subcommand (use record|site|show)\n", file=sys.stderr)
    sys.exit(2)

