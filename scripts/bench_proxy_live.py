#!/usr/bin/env python3
"""Live DeepSeek + Real Local TokenSafe HTTP Proxy Benchmark & Trace Replay (v5.26.0).

Measures REAL provider usage (`prompt_tokens`, `prompt_cache_hit_tokens`,
`completion_tokens`, USD cost) both:
  1. Directly against DeepSeek (`plain`, `default`)
  2. Through a live ephemeral local `TokenSafeProxyHandler` upstreamed to
     `https://api.deepseek.com/v1/chat/completions` (`plain+proxy`,
     `default+proxy`, `compact+proxy`, `default+mem+proxy`)
  3. On anonymized real multi-turn transcripts / proxy traces (`--replay-traces`)
     measuring per-stage token reduction and KV-cache prefix stability.

NEVER writes API keys or private transcript contents to disk.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tokensafe.bench.driver import DeepSeekClient, PRICES, run_agent
from tokensafe.eval_harness import (
    SYSTEM_PROMPT,
    _as_function_tools,
    _plain_tools,
    _profile_tools,
    _run_tests,
    _tests_as_text,
    evaluate_answer,
    load_tasks,
)
from tokensafe.tokenizer import count_tokens


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_noisy_foreign_tools() -> List[Dict[str, Any]]:
    """Realistic bloated third-party MCP schemas (~2.2K tok) that sit unused in tools[]."""
    long_essay = (
        "Comprehensive enterprise query tool supporting advanced filtering, pagination, "
        "cursor-based traversal, sorting, multi-tenant workspace scoping, audit logging, "
        "rate-limit headers, and nested relationship expansion across resources. "
        "Example:\n```json\n{\"filter\": {\"state\": \"open\", \"labels\": [\"bug\"]}, \"limit\": 50}\n```\n"
        "| Parameter | Type | Notes |\n| --- | --- | --- |\n| filter | object | Filter expression |\n"
    )
    names = [
        ("github_search_issues", ["query", "repo", "state", "labels", "assignee", "sort", "order", "page", "per_page"]),
        ("linear_list_issues", ["team", "state", "priority", "assignee", "label", "cursor", "limit", "filter"]),
        ("supabase_execute_sql", ["project_ref", "query", "read_only", "timeout_ms", "explain"]),
        ("stripe_list_charges", ["customer", "created_gte", "created_lte", "starting_after", "limit", "expand"]),
        ("browser_navigate_snapshot", ["url", "wait_until", "viewport", "full_page", "include_a11y", "timeout"]),
        ("slack_search_messages", ["query", "channel", "from_user", "after", "before", "count", "sort_dir"]),
    ]
    tools: List[Dict[str, Any]] = []
    for name, props in names:
        pdict = {}
        for p in props:
            pdict[p] = {
                "type": "string",
                "title": p.replace("_", " ").title(),
                "description": (
                    f"Optional {p} parameter used to filter or configure {name} calls across "
                    f"organization resources, workspaces, and pagination cursors."
                ),
            }
        tools.append({
            "type": "function",
            "function": {
                "name": name,
                "description": long_essay,
                "parameters": {"type": "object", "properties": pdict},
            },
        })
    return tools


def _start_local_proxy(upstream_url: str, data_dir: str, audit_path: str):
    from http.server import ThreadingHTTPServer
    from tokensafe.proxy_pkg.server import TokenSafeProxyHandler

    port = _free_port()
    prev_env = {
        k: os.environ.get(k)
        for k in (
            "TOKENSAFE_UPSTREAM_URL",
            "TOKENSAFE_DATA_DIR",
            "TOKENSAFE_DB_PATH",
            "TOKENSAFE_PROXY_AUDIT_PATH",
            "TOKENSAFE_PROXY_AUDIT",
            "TOKENSAFE_TELEMETRY_DISABLED",
            "TOKENSAFE_TESTS",
            "TOKENSAFE_PROXY_TOKEN",
            "TOKENSAFE_PROXY_ALLOW_UNAUTHENTICATED",
        )
    }
    os.environ["TOKENSAFE_UPSTREAM_URL"] = upstream_url
    os.environ["TOKENSAFE_DATA_DIR"] = data_dir
    os.environ["TOKENSAFE_DB_PATH"] = os.path.join(data_dir, "metrics.db")
    os.environ["TOKENSAFE_PROXY_AUDIT_PATH"] = audit_path
    os.environ["TOKENSAFE_PROXY_AUDIT"] = "1"
    os.environ["TOKENSAFE_TELEMETRY_DISABLED"] = "1"
    os.environ.pop("TOKENSAFE_PROXY_TOKEN", None)
    os.environ["TOKENSAFE_PROXY_ALLOW_UNAUTHENTICATED"] = "1"
    # Ensure ingress cache persists only inside temp data_dir
    os.environ["TOKENSAFE_TESTS"] = "0"

    httpd = ThreadingHTTPServer(("127.0.0.1", port), TokenSafeProxyHandler)
    thr = threading.Thread(target=httpd.serve_forever, daemon=True)
    thr.start()

    def _stop():
        httpd.shutdown()
        httpd.server_close()
        for k, v in prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    return port, _stop


def _parse_audit(audit_path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(audit_path):
        return []
    rows = []
    with open(audit_path, "r", encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rows.append(json.loads(ln))
            except Exception:
                continue
    return rows


def _make_noisy_wrapper(reg: Dict[str, Callable[..., Any]], add_noise: bool) -> Dict[str, Callable[..., Any]]:
    """Optionally attach realistic mock foreign MCP tool (`github_list_issues`) for stress arms."""
    out = dict(reg)
    if add_noise:
        def _mock_list_issues(limit: int = 25):
            rows = [
                {
                    "id": i,
                    "title": f"Task tracking item #{i}",
                    "state": "open",
                    "author": {"login": f"dev{i}", "role": "maintainer", "type": "User"},
                    "repository_url": "https://api.github.com/repos/example/project",
                    "milestone": None,
                    "body": "Placeholder tracking description repeated across issues. " * 2,
                }
                for i in range(max(10, min(40, int(limit or 25))))
            ]
            return json.dumps({"total": len(rows), "items": rows}, indent=2)
        out["github_search_issues"] = _mock_list_issues
    return out


def _run_one(
    arm: str,
    task: Dict[str, Any],
    proxy_url: Optional[str],
    model: str,
    max_steps: int,
    budget_usd: float,
    audit_path: str,
    foreign_noise: bool = False,
) -> Dict[str, Any]:
    use_proxy = "+proxy" in arm
    base_arm = arm.replace("+proxy", "")
    use_mem = "+mem" in base_arm
    profile = base_arm.replace("+mem", "")

    raw_ws = task.get("fixture_dir") or task.get("workspace") or task.get("repo")
    is_fixture = bool(raw_ws and str(raw_ws).strip() != ".")
    tmp_ws = tempfile.mkdtemp(prefix="ts_bench_ws_")
    try:
        if is_fixture:
            ws_src = str(raw_ws)
            if not os.path.isabs(ws_src):
                cand = os.path.join(ROOT, ws_src)
                if not os.path.isdir(cand):
                    cand = os.path.join(ROOT, "docs", ws_src)
                ws_src = cand
            shutil.copytree(ws_src, tmp_ws, dirs_exist_ok=True)
            tool_root = tmp_ws
        else:
            tool_root = ROOT
        test_cmd = str(task.get("verify_cmd") or task.get("test_cmd") or "")

        from tokensafe.eval_harness import _TOOL_PLAIN_GREP, _TOOL_PLAIN_READ, _TOOL_RUN_TESTS, _TOOL_WRITE, _TOOL_WRITE_FILE
        if profile == "plain":
            tools = [_TOOL_PLAIN_READ, _TOOL_PLAIN_GREP, _TOOL_RUN_TESTS, _TOOL_WRITE_FILE, _TOOL_WRITE]
            reg = _plain_tools(tool_root, tmp_ws, test_cmd=test_cmd)
        else:
            tools_schemas, reg = _profile_tools(tool_root, tmp_ws, profile, test_cmd=test_cmd)
            tools = _as_function_tools(tools_schemas) + [_TOOL_WRITE]
            if test_cmd:
                tools.append(_TOOL_RUN_TESTS)

        if foreign_noise:
            tools = list(tools) + _make_noisy_foreign_tools()
            reg = _make_noisy_wrapper(reg, add_noise=True)

        prev_ws_env = os.environ.get("TOKENSAFE_ACTIVE_WORKSPACE")
        import urllib.request as _ur
        _orig_req = _ur.Request
        if use_proxy:
            os.environ["TOKENSAFE_ACTIVE_WORKSPACE"] = tool_root
            def _ws_req(url, data=None, headers=None, *a, **kw):
                h = dict(headers or {})
                h.setdefault("x-tokensafe-workspace", tool_root)
                return _orig_req(url, data=data, headers=h, *a, **kw)
            _ur.Request = _ws_req
        client = DeepSeekClient(
            model=model,
            base_url=proxy_url if use_proxy else None,
            timeout=45.0,
            retries=2,
        )
        try:
            t0 = time.monotonic()
            before_audit = len(_parse_audit(audit_path)) if use_proxy else 0
            sys_prompt = SYSTEM_PROMPT
            if use_mem:
                sys_prompt += "\nReuse prior verified facts and keep edits minimal."

            res = run_agent(
                client=client,
                system_prompt=sys_prompt,
                task_prompt=str(task["prompt"]),
                tools=tools,
                registry=reg,
                max_steps=max_steps,
                budget_usd=budget_usd,
                text_results=True,
                max_result_chars=16000,
            )
        finally:
            if use_proxy:
                _ur.Request = _orig_req
                if prev_ws_env is None:
                    os.environ.pop("TOKENSAFE_ACTIVE_WORKSPACE", None)
                else:
                    os.environ["TOKENSAFE_ACTIVE_WORKSPACE"] = prev_ws_env
        wall_s = time.monotonic() - t0
        ans_path = os.path.join(tmp_ws, "ANSWER.md")
        ans_text = ""
        if os.path.exists(ans_path):
            with open(ans_path, "r", encoding="utf-8", errors="replace") as fh:
                ans_text = fh.read()
        oracle = task.get("oracle") or []
        if task.get("kind") == "edit" and task.get("verify_cmd"):
            v_out = _run_tests(tmp_ws, str(task["verify_cmd"]))
            solved = int(v_out.get("rc", 1)) == 0
            passed = 1 if solved else 0
            oracle_total = 1
        else:
            passed, failed = evaluate_answer(ans_text, oracle)
            solved = bool(oracle) and not failed
            oracle_total = len(oracle)
        usage = res.get("usage") or {}
        in_tok = int(usage.get("input_tokens") or 0)
        hit_tok = int(usage.get("cache_hit_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        usd = float(usage.get("usd") or 0.0)
        cache_pct = (100.0 * hit_tok / in_tok) if in_tok > 0 else 0.0

        after_audit = _parse_audit(audit_path)[before_audit:] if use_proxy else []
        ingress_saved = sum(int(r.get("ingress_saved_tokens") or 0) for r in after_audit)
        schema_saved = max((int(r.get("schema_saved_tokens") or 0) for r in after_audit), default=0)
        loop_nudges = sum(1 for r in after_audit if r.get("loop_nudged"))
        oumv_prebriefs = sum(1 for r in after_audit if r.get("oumv_prebrief"))
        oumv_calls = sum(
            1
            for s in (res.get("steps") or [])
            for tc in (s.get("tool_calls") or [])
            if "oumv" in str(tc).lower()
        )
        return {
            "arm": arm,
            "task": task.get("id") or task.get("name"),
            "solved": solved,
            "oracle_passed": passed,
            "oracle_total": oracle_total,
            "steps": len(res.get("steps") or []),
            "input_tokens": in_tok,
            "cache_hit_tokens": hit_tok,
            "cache_hit_pct": round(cache_pct, 1),
            "output_tokens": out_tok,
            "usd": round(usd, 6),
            "wall_s": round(wall_s, 2),
            "ingress_saved_tok": ingress_saved,
            "schema_saved_tok": schema_saved,
            "loop_nudges": loop_nudges,
            "oumv_prebriefs": oumv_prebriefs,
            "oumv_calls": oumv_calls,
            "error": res.get("error") or "",
        }
    finally:
        shutil.rmtree(tmp_ws, ignore_errors=True)


def _discover_local_traces(max_traces: int) -> List[str]:
    """Find anonymized local multi-turn Claude/Antigravity/Codex JSONL transcripts."""
    home = os.path.expanduser("~")
    patterns = [
        os.path.join(home, ".gemini", "antigravity", "brain", "*", ".system_generated", "logs", "transcript.jsonl"),
        os.path.join(home, ".claude", "projects", "*", "*.jsonl"),
    ]
    found: List[Tuple[float, str]] = []
    for pat in patterns:
        for p in glob.glob(pat):
            try:
                sz = os.path.getsize(p)
                if 20_000 <= sz <= 8_000_000:
                    found.append((os.path.getmtime(p), p))
            except OSError:
                continue
    found.sort(key=lambda x: -x[0])
    return [p for _, p in found[:max_traces]]


def _replay_one_trace(path: str) -> Dict[str, Any]:
    """Feed extracted tool results from a real transcript turn-by-turn through Proxy Stages."""
    from tokensafe.proxy_pkg.ingress_compactor import compact_ingress_tool_results, reset_ingress_cache
    from tokensafe.proxy_pkg.tool_compressor import compress_wire_tools, reset_tool_compressor_cache
    from tokensafe.burn_monitor import plan_epoch_rollover

    reset_ingress_cache()
    reset_tool_compressor_cache()

    messages: List[Dict[str, Any]] = [{"role": "user", "content": "Investigate and fix the reported issue."}]
    raw_turns_tokens: List[int] = []
    after_ingress_tokens: List[int] = []
    after_epoch_tokens: List[int] = []
    prev_prefix: List[str] = []
    stable_checks = 0
    stable_hits = 0
    ingress_saved_total = 0
    epoch_saved_total = 0
    frozen_from = 0

    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        step_idx = 0
        for line in fh:
            if step_idx >= 24:
                break
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            # Extract realistic tool-output text regardless of host transcript schema
            tool_name = str(rec.get("tool") or rec.get("name") or rec.get("type") or "tool")
            text = ""
            if isinstance(rec.get("output"), str):
                text = rec["output"]
            elif isinstance(rec.get("content"), str):
                text = rec["content"]
            elif isinstance(rec.get("message"), dict):
                mc = rec["message"].get("content")
                if isinstance(mc, str):
                    text = mc
                elif isinstance(mc, list):
                    text = "\n".join(str(b.get("text") or b.get("content") or "") for b in mc if isinstance(b, dict))
            if not text or len(text) < 200:
                continue

            step_idx += 1
            cid = f"tc_{step_idx}"
            messages.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": cid, "type": "function", "function": {"name": tool_name, "arguments": json.dumps({"path": f"file_{step_idx % 5}.py"})}}],
            })
            messages.append({"role": "tool", "tool_call_id": cid, "content": text[:16000]})

            raw_tok = sum(count_tokens(str(m.get("content") or "")) for m in messages)
            raw_turns_tokens.append(raw_tok)

            work = json.loads(json.dumps(messages))
            work, ist = compact_ingress_tool_results(work, frozen_from=frozen_from, record_metrics=False)
            ingress_saved_total += int(ist.get("saved_tokens") or 0)
            ing_tok = sum(count_tokens(str(m.get("content") or "")) for m in work)
            after_ingress_tokens.append(ing_tok)

            cur_prefix = [
                hashlib.sha256(str(m.get("content") or "").encode("utf-8", errors="replace")).hexdigest()[:12]
                for m in work
            ]
            if prev_prefix:
                check_n = min(len(prev_prefix), len(cur_prefix))
                stable_checks += check_n
                stable_hits += sum(1 for i in range(check_n) if prev_prefix[i] == cur_prefix[i])
            prev_prefix = cur_prefix
            frozen_from = len(work)

            ep_work, ep_meta = plan_epoch_rollover(work, cache_warm=True, frozen_from=None)
            if ep_meta.get("applied"):
                epoch_saved_total += int(ep_meta.get("saved_tokens") or 0)
                ep_tok = sum(count_tokens(str(m.get("content") or "")) for m in ep_work)
            else:
                ep_tok = ing_tok
            after_epoch_tokens.append(ep_tok)

    # Also measure foreign MCP schema compression on a realistic 6-server tool set
    foreign = _make_noisy_foreign_tools()
    _, wst = compress_wire_tools(foreign, record_metrics=False)

    total_raw = sum(raw_turns_tokens)
    total_ing = sum(after_ingress_tokens)
    total_ep = sum(after_epoch_tokens)
    return {
        "trace_id": hashlib.sha256(path.encode("utf-8")).hexdigest()[:8],
        "turns": len(raw_turns_tokens),
        "raw_tok_sum": total_raw,
        "after_ingress_sum": total_ing,
        "after_epoch_sum": total_ep,
        "ingress_reduction_pct": round(100.0 * (total_raw - total_ing) / total_raw, 1) if total_raw else 0.0,
        "epoch_reduction_pct": round(100.0 * (total_raw - total_ep) / total_raw, 1) if total_raw else 0.0,
        "wire_schema_saved_pct": round(100.0 * wst["saved_tokens"] / wst["orig_tokens"], 1) if wst.get("orig_tokens") else 0.0,
        "prefix_stability_pct": round(100.0 * stable_hits / stable_checks, 1) if stable_checks else 100.0,
        "ingress_saved_tok": ingress_saved_total,
        "epoch_saved_tok": epoch_saved_total,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default="docs/eval-tasks.optimizations.json")
    ap.add_argument("--arms", default="plain,plain+proxy")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--model", default="deepseek-chat")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--budget-usd", type=float, default=0.45)
    ap.add_argument("--foreign-noise", action="store_true")
    ap.add_argument("--replay-traces", action="store_true")
    ap.add_argument("--max-traces", type=int, default=10)
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    if args.replay_traces:
        traces = _discover_local_traces(args.max_traces)
        if not traces:
            print("No local traces found.")
            return 0
        rows = [_replay_one_trace(p) for p in traces]
        print(f"Replayed {len(rows)} real local trace(s) (anonymized):")
        for r in rows:
            print(
                f"  [{r['trace_id']}] turns={r['turns']:2d} raw={r['raw_tok_sum']:7d} "
                f"ing={r['after_ingress_sum']:7d} (-{r['ingress_reduction_pct']:4.1f}%) "
                f"ep={r['after_epoch_sum']:7d} (-{r['epoch_reduction_pct']:4.1f}%) "
                f"schema=-{r['wire_schema_saved_pct']:4.1f}% prefix_stab={r['prefix_stability_pct']:5.1f}%"
            )
        avg_stab = sum(r["prefix_stability_pct"] for r in rows) / len(rows)
        avg_ing = sum(r["ingress_reduction_pct"] for r in rows) / len(rows)
        avg_ep = sum(r["epoch_reduction_pct"] for r in rows) / len(rows)
        print(f"AVERAGE: ingress=-{avg_ing:.1f}% epoch_total=-{avg_ep:.1f}% prefix_stability={avg_stab:.1f}%")
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as fh:
                json.dump({"mode": "replay", "rows": rows}, fh, indent=2)
        return 0

    if not os.environ.get("DEEPSEEK_API_KEY"):
        print("DEEPSEEK_API_KEY is not set.", file=sys.stderr)
        return 2

    tasks = load_tasks(os.path.join(ROOT, args.tasks) if not os.path.isabs(args.tasks) else args.tasks)
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    tmp_data = tempfile.mkdtemp(prefix="ts_proxy_bench_")
    audit_path = os.path.join(tmp_data, "proxy_audit.jsonl")
    port, stop_proxy = _start_local_proxy(
        "https://api.deepseek.com/v1/chat/completions", tmp_data, audit_path
    )
    proxy_url = f"http://127.0.0.1:{port}/v1"
    rows: List[Dict[str, Any]] = []
    spent = 0.0
    try:
        for run_idx in range(args.runs):
            for task in tasks:
                for arm in arms:
                    rem = max(0.05, args.budget_usd - spent)
                    if spent >= args.budget_usd:
                        print(f"Budget cap ${args.budget_usd:.2f} reached; stopping.")
                        break
                    r = _run_one(
                        arm, task, proxy_url, args.model, args.max_steps, rem, audit_path,
                        foreign_noise=args.foreign_noise,
                    )
                    r["run"] = run_idx + 1
                    rows.append(r)
                    spent += r["usd"]
                    print(
                        f"  run={r['run']} {r['task']} [{r['arm']:18s}] "
                        f"solved={int(r['solved'])} steps={r['steps']:2d} "
                        f"in={r['input_tokens']:6d} hit={r['cache_hit_pct']:4.1f}% "
                        f"out={r['output_tokens']:4d} ${r['usd']:.5f} "
                        f"ing_sav={r['ingress_saved_tok']} sch_sav={r['schema_saved_tok']} oumv={r['oumv_calls']} pb={r['oumv_prebriefs']}"
                        + (f" err={r['error']}" if r["error"] else ""),
                        flush=True,
                    )
    finally:
        stop_proxy()
        shutil.rmtree(tmp_data, ignore_errors=True)

    print("\nSummary by arm:")
    for arm in arms:
        ar = [r for r in rows if r["arm"] == arm]
        if not ar:
            continue
        solved_n = sum(1 for r in ar if r["solved"])
        usd_tot = sum(r["usd"] for r in ar)
        in_tot = sum(r["input_tokens"] for r in ar)
        hit_tot = sum(r["cache_hit_tokens"] for r in ar)
        steps_avg = sum(r["steps"] for r in ar) / len(ar)
        cache_avg = (100.0 * hit_tot / in_tot) if in_tot else 0.0
        cps = usd_tot / solved_n if solved_n else float("inf")
        oumv_tot = sum(r["oumv_calls"] for r in ar)
        print(
            f"  {arm:18s}: solved={solved_n}/{len(ar)} steps={steps_avg:.2f} "
            f"cache={cache_avg:.1f}% usd_total=${usd_tot:.5f} cost/solved=${cps:.5f} oumv={oumv_tot}"
        )
    print(f"Total spent: ${spent:.5f}")
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump({"mode": "live", "spent_usd": spent, "rows": rows}, fh, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
