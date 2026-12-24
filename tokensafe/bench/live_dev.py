"""Reusable live `tokensafe dev` OUMV benchmark (mechanics + agent A/B eval).

Measures real `status`, `observe` (L0/L1), `understand` (`causality`/`impact`),
and `verify` against a live Vite/OUMV bridge managed by `dev_supervisor`, then
optionally runs `eval_harness.run_matrix` across arms while the bridge stays up.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def _find_browser() -> Optional[str]:
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    for path in _CHROME_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def _response_text(result: Dict[str, Any]) -> str:
    content = result.get("content") or []
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return str(content[0].get("text") or "")
    return str(result.get("text") or "")


def _detect_live(text: str) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    try:
        data = json.loads(text)
    except Exception:
        return ("\"live\": true" in low) or ("live bridge" in low and "offline" not in low)
    if not isinstance(data, dict):
        return False
    live = data.get("live")
    if isinstance(live, dict):
        return bool(live.get("frontend") or live.get("backend"))
    if isinstance(live, bool):
        return live
    mode = str(data.get("mode") or "").upper()
    status = str(data.get("status") or "").upper()
    if mode.startswith(("STATIC", "OFFLINE")) or status.startswith(("STATIC", "OFFLINE")):
        return False
    ev = data.get("evidence")
    if isinstance(ev, dict) and str(ev.get("provenance") or "").lower() == "live":
        return True
    if str(data.get("provenance") or "").lower() == "live":
        return True
    if data.get("frontendCausality") or data.get("backendCausality"):
        return True
    if isinstance(data.get("data"), dict) and data["data"].get("browserConnected") is True:
        return True
    has_live_section = False
    for sec in ("frontend", "backend"):
        part = data.get(sec)
        if isinstance(part, dict):
            st = str(part.get("status") or "").upper()
            if st and not st.startswith(("STATIC", "OFFLINE")):
                has_live_section = True
            elif isinstance(part.get("data"), dict) and part["data"].get("browserConnected") is True:
                has_live_section = True
            elif any(part.get(k) for k in ("url", "components", "routes", "stores", "data")):
                has_live_section = True
    if has_live_section:
        return True
    if data.get("staticAnalysis"):
        return False
    if mode in ("LIVE_IMPACT", "LIVE_CAUSALITY", "LIVE_VERIFY"):
        return True
    return False


class LiveDevSession:
    """Context manager ensuring a live `tokensafe dev` runtime for ``repo``.

    Never stops a server that was already listening before entering the context.
    """

    def __init__(
        self,
        repo: str,
        *,
        open_browser: bool = True,
        startup_timeout: float = 30.0,
        browser_settle_s: float = 2.5,
    ):
        self.repo = os.path.realpath(os.path.abspath(repo))
        self.open_browser = bool(open_browser)
        self.startup_timeout = float(startup_timeout)
        self.browser_settle_s = float(browser_settle_s)
        self.owned = False
        self.browser_proc: Optional[subprocess.Popen] = None
        self.info: Dict[str, Any] = {}

    def _discover_url(self) -> str:
        from tokensafe import dev_supervisor
        from tokensafe.oumv_gateway import OUMVGateway

        try:
            fe, _be = OUMVGateway.get_endpoints(workspace_dir=self.repo)
            if isinstance(fe, dict) and fe.get("url"):
                return str(fe["url"])
        except Exception:
            pass
        try:
            st = dev_supervisor.status(self.repo)
            if st.get("url"):
                return str(st["url"])
            ports = st.get("live_ports") or []
            if ports:
                return f"http://127.0.0.1:{ports[0]}"
        except Exception:
            pass
        return ""

    def __enter__(self) -> "LiveDevSession":
        from tokensafe import dev_supervisor
        from tokensafe.oumv_gateway import OUMVGateway

        existing_ports = list(OUMVGateway.get_live_ports(self.repo) or [])
        if existing_ports:
            self.owned = False
            self.info = {
                "origin": "existing",
                "live": True,
                "live_ports": existing_ports,
                "url": self._discover_url(),
            }
        else:
            started = dev_supervisor.start(self.repo, origin="auto")
            self.owned = True
            waited = dev_supervisor.wait_live(self.repo, timeout=self.startup_timeout)
            self.info = {
                "origin": "spawned",
                "live": bool(waited.get("live")),
                "live_ports": list(waited.get("live_ports") or []),
                "url": str(waited.get("url") or started.get("url") or self._discover_url() or ""),
                "pid": int(started.get("pid") or 0),
                "log": str(started.get("log") or ""),
            }
            if not self.info["live"]:
                # Check endpoints once more in case the descriptor registered on nested root.
                ports = list(OUMVGateway.get_live_ports(self.repo) or [])
                if ports:
                    self.info["live"] = True
                    self.info["live_ports"] = ports
                    self.info["url"] = self._discover_url() or self.info["url"]

        if self.open_browser and self.info.get("live") and self.info.get("url"):
            browser = _find_browser()
            if browser:
                try:
                    self.browser_proc = subprocess.Popen(
                        [
                            browser,
                            "--headless=new",
                            "--disable-gpu",
                            "--no-first-run",
                            "--disable-extensions",
                            "--remote-debugging-port=0",
                            str(self.info["url"]),
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self.info["browser"] = browser
                    time.sleep(self.browser_settle_s)
                except OSError:
                    self.browser_proc = None
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.browser_proc is not None:
            try:
                self.browser_proc.terminate()
                self.browser_proc.wait(timeout=5)
            except Exception:
                try:
                    self.browser_proc.kill()
                except Exception:
                    pass
            self.browser_proc = None
        if self.owned:
            try:
                from tokensafe import dev_supervisor
                dev_supervisor.stop(self.repo)
            except Exception:
                pass


def run_mechanics(
    repo: str,
    *,
    target_file: str = "",
    target_symbol: str = "",
    verify_target: str = "",
) -> List[Dict[str, Any]]:
    """Probe core OUMV primitives directly through `protocol.handle_tool_call`."""
    from tokensafe.mcp import protocol
    from tokensafe.tokenizer import count_tokens

    abs_repo = os.path.realpath(os.path.abspath(repo))
    causality_target = target_symbol or target_file or "frontend"
    impact_target = target_file or target_symbol or abs_repo
    v_target = verify_target or target_file or "frontend"

    probes: List[Tuple[str, Dict[str, Any]]] = [
        ("status", {"action": "status", "workspace_dir": abs_repo}),
        ("observe_L0", {"action": "observe", "query": "L0", "workspace_dir": abs_repo}),
        (
            "observe_L1",
            {
                "action": "observe",
                "query": "L1",
                **({"target": target_file} if target_file else {}),
                "workspace_dir": abs_repo,
            },
        ),
        (
            "understand_causality",
            {
                "action": "understand",
                "query": "causality",
                "target": causality_target,
                "workspace_dir": abs_repo,
            },
        ),
        (
            "understand_impact",
            {
                "action": "understand",
                "query": "impact",
                "target": impact_target,
                "workspace_dir": abs_repo,
            },
        ),
        ("verify", {"action": "verify", "target": v_target, "workspace_dir": abs_repo}),
    ]

    rows: List[Dict[str, Any]] = []
    for label, args in probes:
        t0 = time.perf_counter()
        try:
            res = protocol.handle_tool_call("oumv", args)
            text = _response_text(res)
            ok = not bool(res.get("isError"))
        except Exception as exc:
            text = f"ERROR: {exc}"
            ok = False
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        rows.append({
            "probe": label,
            "ok": ok,
            "ms": elapsed_ms,
            "bytes": len(text.encode("utf-8", errors="replace")),
            "tokens": int(count_tokens(text)),
            "live_detected": _detect_live(text),
            "preview": text[:240].replace("\n", " "),
        })
    return rows


def _summarize_eval_arms(eval_report: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = eval_report.get("rows") or []
    arms_order = list(dict.fromkeys(str(r.get("arm") or "") for r in rows if r.get("arm")))
    summary: List[Dict[str, Any]] = []
    for arm in arms_order:
        arm_rows = [r for r in rows if r.get("arm") == arm]
        solved = [r for r in arm_rows if r.get("solved")]
        tool_tasks: Dict[str, int] = {}
        for r in arm_rows:
            for name in (r.get("tool_ms_by_name") or {}).keys():
                tool_tasks[name] = tool_tasks.get(name, 0) + 1
        bpc = sorted(float(r.get("bytes_per_call") or 0.0) for r in arm_rows)
        med_bpc = bpc[len(bpc) // 2] if bpc else 0.0
        usd_solved = (
            sum(float(r.get("cost_usd") or 0.0) for r in arm_rows) / len(solved)
            if solved else None
        )
        turns_solved = (
            sum(float(r.get("steps") or 0.0) for r in arm_rows) / len(solved)
            if solved else None
        )
        summary.append({
            "arm": arm,
            "runs": len(arm_rows),
            "solved": len(solved),
            "turns_per_solved": round(turns_solved, 2) if turns_solved is not None else None,
            "median_bytes_per_call": round(med_bpc, 1),
            "usd_per_solved": round(usd_solved, 6) if usd_solved is not None else None,
            "oumv_tasks": tool_tasks.get("oumv", 0),
            "tool_tasks": tool_tasks,
        })
    return summary


def render_markdown(report: Dict[str, Any]) -> str:
    dev = report.get("dev_session") or {}
    lines = [
        f"# Live OUMV dev benchmark — {report.get('repo_name', '')}",
        "",
        f"- generated: {report.get('generated_at', '')}",
        f"- repo: `{report.get('repo', '')}`",
        f"- dev live: `{dev.get('live')}` · origin: `{dev.get('origin')}` · url: `{dev.get('url') or 'none'}` · ports: `{dev.get('live_ports') or []}`",
        f"- browser: `{dev.get('browser') or 'none'}`",
        "",
        "## Live mechanics (`protocol.handle_tool_call('oumv', ...)`)",
        "",
        "| probe | ok | live | ms | bytes | tokens | preview |",
        "| --- | --- | --- | ---: | ---: | ---: | --- |",
    ]
    for m in report.get("mechanics") or []:
        prev = str(m.get("preview") or "").replace("|", "\\|")
        lines.append(
            f"| `{m['probe']}` | {m['ok']} | {m['live_detected']} | {m['ms']} | {m['bytes']} | {m['tokens']} | {prev[:120]} |"
        )
    arm_summary = report.get("arm_summary") or []
    if arm_summary:
        lines += [
            "",
            "## Live agent A/B eval",
            "",
            f"- model: `{report.get('model')}` · runs/task: {report.get('runs')} · budget: ${report.get('budget_usd')}",
            "",
            "| arm | solved | turns/solved | median B/call | USD/solved | oumv tasks | tools |",
            "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
        for s in arm_summary:
            usd_s = f"${s['usd_per_solved']:.5f}" if s["usd_per_solved"] is not None else "—"
            tps = f"{s['turns_per_solved']:.2f}" if s["turns_per_solved"] is not None else "—"
            tools_s = ", ".join(f"{k}:{v}" for k, v in sorted((s.get("tool_tasks") or {}).items()))
            lines.append(
                f"| `{s['arm']}` | {s['solved']}/{s['runs']} | {tps} | {s['median_bytes_per_call']} | {usd_s} | {s['oumv_tasks']}/{s['runs']} | {tools_s} |"
            )
    return "\n".join(lines) + "\n"


def run_live_eval(
    repo: str,
    *,
    tasks_path: Optional[str] = None,
    arms: Optional[List[str]] = None,
    runs: int = 1,
    budget_usd: float = 0.60,
    model: str = "deepseek-chat",
    target_file: str = "",
    target_symbol: str = "",
    verify_target: str = "",
    open_browser: bool = True,
    startup_timeout: float = 30.0,
) -> Dict[str, Any]:
    abs_repo = os.path.realpath(os.path.abspath(repo))
    repo_name = os.path.basename(abs_repo.rstrip(os.sep)) or abs_repo
    use_arms = list(arms or ["plain", "default", "lean"])

    with LiveDevSession(
        abs_repo, open_browser=open_browser, startup_timeout=startup_timeout
    ) as session:
        mechanics = run_mechanics(
            abs_repo,
            target_file=target_file,
            target_symbol=target_symbol,
            verify_target=verify_target,
        )
        eval_report: Optional[Dict[str, Any]] = None
        arm_summary: List[Dict[str, Any]] = []
        if tasks_path:
            from tokensafe import eval_harness
            from tokensafe.bench.driver import DeepSeekClient

            tasks = eval_harness.load_tasks(tasks_path)
            client = DeepSeekClient(
                model=model,
                temperature=0.0,
                timeout=float(os.environ.get("TOKENSAFE_BENCH_TIMEOUT") or 300.0),
            )
            eval_report = eval_harness.run_matrix(
                tasks=tasks,
                arms=use_arms,
                root=abs_repo,
                client=client,
                runs=runs,
                budget_usd=budget_usd,
            )
            arm_summary = _summarize_eval_arms(eval_report)
        dev_info = dict(session.info)

    report: Dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repo": abs_repo,
        "repo_name": repo_name,
        "model": model,
        "runs": runs,
        "budget_usd": budget_usd,
        "arms": use_arms,
        "dev_session": dev_info,
        "mechanics": mechanics,
        "arm_summary": arm_summary,
        "eval_report": eval_report,
    }
    return report


def _save_report(report: Dict[str, Any]) -> Tuple[Path, Path]:
    from tokensafe.paths import resolve_data_dir

    out_dir = Path(resolve_data_dir()) / "bench"
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    stem = f"live-dev-{ts}-{report.get('repo_name', 'repo')}"
    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Live tokensafe dev OUMV benchmark")
    parser.add_argument("--repo", required=True, help="Target repository root")
    parser.add_argument("--tasks", default="", help="Optional eval tasks JSON path")
    parser.add_argument("--arms", default="plain,default,lean", help="Comma-separated arms")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--budget", type=float, default=0.60)
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--target-file", default="")
    parser.add_argument("--target-symbol", default="")
    parser.add_argument("--verify-target", default="")
    parser.add_argument("--startup-timeout", type=float, default=30.0)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--mechanics-only", action="store_true")
    args = parser.parse_args(argv)

    tasks_path = None if (args.mechanics_only or not args.tasks) else args.tasks
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    report = run_live_eval(
        args.repo,
        tasks_path=tasks_path,
        arms=arms,
        runs=args.runs,
        budget_usd=args.budget,
        model=args.model,
        target_file=args.target_file,
        target_symbol=args.target_symbol,
        verify_target=args.verify_target,
        open_browser=not args.no_browser,
        startup_timeout=args.startup_timeout,
    )
    json_path, md_path = _save_report(report)
    print(render_markdown(report))
    print(f"artifacts: {json_path}\n           {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
