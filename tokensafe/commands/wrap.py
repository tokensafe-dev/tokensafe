"""Auto-modularized CLI command handlers for ``tokensafe.cli``."""

from __future__ import annotations
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

from typing import Any, List

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Dict, Optional, Tuple

def summarize_unittest_output(raw: str, full_traceback: bool = False) -> str:
    """Compacts `python3 -m unittest discover` output to what a developer
    actually needs: one green line, or per-failure test name + root cause.
    Keeps the suite run out of the context window (the raw output of a
    300+ test run with tracebacks is thousands of tokens)."""
    lines = raw.splitlines()
    ran = status = ""
    for ln in lines:
        s = ln.strip()
        if s.startswith("Ran ") and " test" in s:
            ran = s
        elif s.startswith("OK") or s.startswith("FAILED"):
            # "OK (skipped=N)" must count as success too, not just bare "OK".
            status = s
    # Failure blocks: one '=' * 70 line PER failure, then the title line,
    # a '-' * 70 rule and the traceback — each block is self-contained.
    blocks, cur = [], None
    for ln in lines:
        if len(ln) >= 10 and set(ln) == {"="}:
            if cur is not None:
                blocks.append(cur)
            cur = []
            continue
        if cur is not None:
            cur.append(ln)
    if cur is not None:
        blocks.append(cur)

    failures = []
    for block in blocks:
        title_idx = next((j for j, l in enumerate(block) if l.startswith(("FAIL: ", "ERROR: "))), None)
        if title_idx is None:
            continue
        title = block[title_idx]
        body = [l for l in block[title_idx + 1:]
                if not (len(l) >= 10 and set(l) == {"-"})
                and not l.strip().startswith(("Ran ", "FAILED", "OK"))]
        kind, name = title.split(" ", 1)
        if full_traceback:
            detail = [l.rstrip() for l in body if l.strip()]
        else:
            loc = next((l.strip() for l in reversed(body) if l.strip().startswith('File "')), "")
            cause_lines = [l.strip() for l in reversed(body)
                           if l.strip() and not l.strip().startswith('File "')
                           and not l.strip().startswith(("self.", "assert", "raise"))]
            # assertEqual-style failures end with a diff block ('- a' / '+ b');
            # the actual AssertionError line sits above it.
            cause = next((l for l in cause_lines if not l.startswith(("+", "-", "?", "!"))),
                         cause_lines[0] if cause_lines else "")
            if len(cause) > 200:
                cause = cause[:200] + " …"
            detail = [l for l in (loc, cause) if l]
        failures.append((kind.rstrip(": "), name, detail))

    if not ran and not failures:
        # Crash before unittest could report (import error, bad path):
        # fall back to the tail, which carries the exception.
        tail = [l for l in lines if l.strip()][-15:]
        return "\n".join(tail) if tail else "(no unittest output captured)"

    if status.startswith("OK"):
        return f"\033[32m✓ {ran} — all tests passed\033[0m"

    out = [f"\033[31m✗ {ran} — {status}\033[0m"]
    for kind, name, detail in failures:
        out.append(f"  \033[31m{kind}\033[0m {name}")
        for d in detail:
            out.append(f"      {d}")
    out.append("Full output: python3 -m unittest discover tests  (or: tokensafe tests --traceback)")
    return "\n".join(out)


def _parse_test_verdict(raw: str, returncode: int, duration_s: float) -> Tuple[Optional[int], float, str]:
    ran_n: Optional[int] = None
    dur_s = duration_s
    m = re.search(r"\b[Rr]an\s+(\d+)\s+tests?\s+in\s+([\d.]+)s\b", raw or "")
    if m:
        ran_n = int(m.group(1))
        try:
            dur_s = float(m.group(2))
        except ValueError:
            pass
    else:
        pm = re.search(r"\b(\d+)\s+passed\b", raw or "")
        if pm:
            ran_n = int(pm.group(1))
        dm = re.search(r"\bin\s+([\d.]+)s\b", raw or "")
        if dm:
            try:
                dur_s = float(dm.group(1))
            except ValueError:
                pass
    status_word = "OK" if returncode == 0 else "FAIL"
    count_str = str(ran_n) if ran_n is not None else "?"
    verdict = f"Ran {count_str} · {status_word} · {dur_s:.1f}s · rc={returncode}"
    return ran_n, dur_s, verdict

def _wrap_timeout() -> float:
    raw = os.environ.get("TOKENSAFE_WRAP_TIMEOUT", "").strip()
    try:
        return max(0.0, float(raw)) if raw else 0.0
    except ValueError:
        return 0.0


def _wrap_pipe_grace() -> float:
    from tokensafe.proc_run import DEFAULT_PIPE_GRACE_SEC

    raw = os.environ.get("TOKENSAFE_PIPE_GRACE", "").strip()
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_PIPE_GRACE_SEC
    except ValueError:
        return DEFAULT_PIPE_GRACE_SEC


def _pop_timeout_flag(arg_words: List[str]) -> Tuple[Optional[float], List[str]]:
    """Removes ``--timeout N`` / ``--timeout=N`` and returns the limit, if given."""
    rest: List[str] = []
    limit: Optional[float] = None
    index = 0
    while index < len(arg_words):
        word = arg_words[index]
        if word == "--timeout" and index + 1 < len(arg_words):
            try:
                limit = max(0.0, float(arg_words[index + 1]))
            except ValueError:
                pass
            index += 2
            continue
        if word.startswith("--timeout="):
            try:
                limit = max(0.0, float(word.split("=", 1)[1]))
            except ValueError:
                pass
            index += 1
            continue
        rest.append(word)
        index += 1
    return limit, rest


def _wrap_note(proc, limit: float) -> str:
    """One line that explains a run the process ended, not the command."""
    if proc.status == "timeout":
        when = f" after {limit:g}s" if limit else ""
        return f"[TokenSafe: timed out{when}; killed the process group]"
    if proc.status == "cancelled":
        return "[TokenSafe: cancelled by the host; killed the process group]"
    if proc.orphaned:
        where = f" (process group {proc.pgid})" if proc.pgid else ""
        return (
            "[TokenSafe: the command exited, but a background child it started is "
            f"still running and may keep writing{where}]"
        )
    return ""


def _emit_wrapped(text: str, note: str) -> None:
    if note:
        print(text.rstrip("\n"))
        print(note)
    else:
        print(text)


_LEADING_ENV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s]+)\s+(?=\S)")


def _split_leading_env_assignments(cmd: str) -> Tuple[Dict[str, str], str]:
    """Extracts leading POSIX `KEY=VAL ...` assignments for cmd.exe on Windows."""
    env_vars: Dict[str, str] = {}
    rest = (cmd or "").lstrip()
    while True:
        match = _LEADING_ENV_RE.match(rest)
        if not match:
            break
        val = match.group(2)
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        env_vars[match.group(1)] = val
        rest = rest[match.end():]
    return env_vars, rest


def _run_wrapped_command(
    sub_cmd: str, emit_json: bool = False, profile: str = "", timeout: Optional[float] = None
) -> int:
    """Runs a shell command and prints its compacted output.

    Shared by `tokensafe wrap` and the installed-package path of `tokensafe
    tests`; returns the child's exit code instead of exiting so the caller can
    choose how to surface it.

    The command runs in its own process group and is read through files, not
    pipes: when the command exits but something it started keeps the output
    open (a dev server, a watcher), the caller still gets everything written so
    far plus one note, instead of blocking until the agent host times the call
    out.
    """
    started = time.monotonic()
    limit = _wrap_timeout() if timeout is None else max(0.0, float(timeout))
    import threading as _threading
    _hb_stop = _threading.Event()

    def _heartbeat() -> None:
        interval = 60.0
        while not _hb_stop.wait(interval):
            try:
                elapsed_s = int(time.monotonic() - started)
                short_cmd = " ".join(str(sub_cmd).split())
                if len(short_cmd) > 80:
                    short_cmd = short_cmd[:77] + "..."
                sys.stderr.write(f"[tokensafe wrap] still running ({elapsed_s}s elapsed): {short_cmd}\n")
                sys.stderr.flush()
            except Exception:
                return

    _hb_thread = None
    if not emit_json:
        _hb_thread = _threading.Thread(target=_heartbeat, daemon=True)
        _hb_thread.start()
    try:
        from tokensafe.proc_run import run_cancellable

        run_cmd = sub_cmd
        run_env = None
        if os.name == "nt":
            extra_env, stripped_cmd = _split_leading_env_assignments(sub_cmd)
            if extra_env and stripped_cmd:
                run_env = dict(os.environ)
                run_env.update(extra_env)
                run_cmd = stripped_cmd
        proc = run_cancellable(
            run_cmd, shell=True, timeout=limit, env=run_env, pipe_grace=_wrap_pipe_grace()
        )
        raw = (proc.stdout or "") + (proc.stderr or "")
    except Exception as e:
        if emit_json:
            print(json.dumps({"ok": False, "rc": 1, "error": str(e)}))
        else:
            print(f"Error running command: {e}")
        return 1
    finally:
        _hb_stop.set()
    elapsed = time.monotonic() - started
    rc = proc.returncode
    if rc is None:
        rc = 124 if proc.status == "timeout" else 130
    ran_n, dur_s, verdict = _parse_test_verdict(raw, rc, elapsed)
    note = _wrap_note(proc, limit)
    if emit_json:
        print(json.dumps({
            "ok": rc == 0,
            "ran": ran_n,
            "duration_seconds": round(dur_s, 3),
            "rc": rc,
            "verdict": verdict,
            "status": proc.status,
            "orphaned": bool(proc.orphaned),
            "note": note,
        }))
        return rc

    from tokensafe.format_parsers.ansi import strip_ansi
    from tokensafe.test_parsers import TestOutputParser
    from tokensafe.build_parsers import BuildOutputParser
    from tokensafe.stash import stash_block

    raw = strip_ansi(raw)
    try:
        from tokensafe.secret_redactor import SecretRedactor
        _redacted = SecretRedactor.redact_text(raw)
        raw = _redacted[0] if isinstance(_redacted, tuple) else _redacted
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.wrap', _ts_exc)

    # Blender profile: fold Fra:/Time: progress, keep Traceback, and flag a
    # Python exception even when Blender exits 0 (its CLI does that often).
    try:
        from tokensafe.format_parsers.blender import BlenderLogReducer
        if profile == "blender" or BlenderLogReducer.detect(sub_cmd, raw):
            compacted_blender, was_blender = BlenderLogReducer.reduce(raw, rc)
            if was_blender:
                _emit_wrapped(compacted_blender, note)
                if (
                    profile == "blender"
                    and rc == 0
                    and "Traceback (most recent call last)" in raw
                    and os.environ.get("TOKENSAFE_BLENDER_STRICT_RC", "1") != "0"
                ):
                    rc = 1
                return rc
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.wrap', _ts_exc)

    compacted, was_test = TestOutputParser.compact(raw)
    # "✓ PASS" over a command that failed (a coverage gate, a later step) hides why.
    if was_test and not (rc != 0 and compacted.startswith("✓")):
        _emit_wrapped(compacted, note)
        return rc

    compacted_build, was_build = BuildOutputParser.compact(raw, exit_code=rc, cmd=sub_cmd)
    if was_build:
        _emit_wrapped(compacted_build, note)
        return rc

    # Container build reducer (docker build, docker compose build)
    try:
        from tokensafe.format_parsers.docker_k8s import ContainerAndK8sReducer
        compacted_docker, was_docker = ContainerAndK8sReducer.reduce_docker_build(raw)
        if was_docker:
            _emit_wrapped(compacted_docker, note)
            return rc
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.wrap', _ts_exc)

    # Structured NDJSON / JSON log reducer
    try:
        from tokensafe.format_parsers.json_log import JSONLogReducer
        if JSONLogReducer.is_ndjson_log(raw):
            compacted_logs, was_logs = JSONLogReducer.reduce(raw)
            if was_logs:
                _emit_wrapped(compacted_logs, note)
                return rc
    except Exception as _ts_exc:
        _ts_record_swallowed('commands.wrap', _ts_exc)

    lines = raw.splitlines()
    if len(lines) > 40 and (len(raw) > 4096 or len(lines) > 120):
        from tokensafe.output_fold import fold_lines, fold_runs
        _, marker = stash_block(raw, source="wrap")
        folded = "\n".join(fold_lines(fold_runs(lines)) + [marker])
        _emit_wrapped(folded, note)
    else:
        _emit_wrapped(raw, note)
    return rc


def handle_benchmark(command: str, args: List[str], cli: Any) -> None:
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

    def _flag(name: str, default: str = "") -> str:
        for i, arg in enumerate(args):
            if arg == name and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
        return default

    _repo_flag = _flag("--repo")
    _tasks_flag = _flag("--tasks")
    _arms_flag = _flag("--arms")
    # Eval-backed mode: `bench --repo DIR --tasks FILE --arms A,B` runs the same
    # harness as `tokensafe eval` against one repository and prints the delta
    # against the plain baseline. `--real --repo=KEY` keeps its clone semantics.
    if (_tasks_flag or _arms_flag or (_repo_flag and "--real" not in args and "--here" not in args)):
        from tokensafe.eval_harness import (
            ARMS, is_valid_arm, load_tasks, render_delta_table,
            render_markdown as _render_eval_markdown, run_matrix, write_artifacts,
        )
        _repo = os.path.abspath(_repo_flag or os.getcwd())
        if not os.path.isdir(_repo):
            print(f"\n  bench: --repo is not a directory: {_repo}\n")
            sys.exit(1)
        if not _tasks_flag or not os.path.exists(_tasks_flag):
            print("\n  bench: --tasks FILE is required (same JSON shape as `tokensafe eval --tasks`)\n")
            sys.exit(1)
        try:
            _tasks = load_tasks(_tasks_flag)
        except (ValueError, json.JSONDecodeError) as exc:
            print(f"\n  bench: --tasks: {exc}\n")
            sys.exit(1)
        _arms = [part.strip() for part in (_arms_flag or "plain,default").split(",") if part.strip()]
        _unknown = [part for part in dict.fromkeys(_arms) if not is_valid_arm(part)]
        if _unknown or not _arms:
            print(f"\n  bench: unknown arm(s) {', '.join(_unknown or _arms)}; arms are "
                  f"{', '.join(ARMS)}, plus +skel / +rule[@NAME] modifiers\n")
            sys.exit(1)
        _arms = list(dict.fromkeys(_arms))
        _runs = max(1, int(_flag("--runs", "1") or 1))
        _max_steps = max(1, int(_flag("--max-steps", "12") or 12))
        _budget = float(_flag("--budget", "0.5") or 0.5)
        _model = _flag("--model") or os.environ.get("TOKENSAFE_EVAL_MODEL", "deepseek-chat")
        if "--dry-run" in args:
            print(json.dumps({
                "repo": _repo,
                "tasks": [task["id"] for task in _tasks],
                "arms": _arms,
                "runs": _runs,
                "max_steps": _max_steps,
                "model": _model,
                "budget_usd": _budget,
                "dry_run": True,
                "note": "no provider call was made",
            }, indent=2))
            return
        from tokensafe.bench.driver import DeepSeekClient
        _report = run_matrix(_tasks, _arms, _repo, DeepSeekClient(model=_model), runs=_runs,
                             max_steps=_max_steps, budget_usd=_budget, repos=[_repo])
        print(_render_eval_markdown(_report))
        _delta = render_delta_table(_report)
        if _delta:
            print(_delta)
        _paths = write_artifacts(_report)
        print(f"\n  artifacts: {_paths['json']}\n             {_paths['markdown']}")
        return

    if "--real" in args:
        # Measured real-repo mode: pre-registered scenarios (tokensafe/bench_scenarios.json),
        # zero-loss gates, real clones — see tokensafe/benchmark_real.py methodology header.
        # --here: measure the CURRENT repository instead (god-node hot symbols,
        # suite as-is without mutation — self-measurement, not the published set).
        from tokensafe.benchmark_real import RealRepoBenchmark
        bench = RealRepoBenchmark()
        if "--here" in args:
            print("\n⚡ Running REAL-REPO benchmark on the CURRENT repository (measured, zero-loss gates)...")
            data = bench.run_local(os.getcwd())
        else:
            repo_keys = [a.split("=", 1)[1] for a in args if a.startswith("--repo=")]
            print("\n⚡ Running REAL-REPO benchmark (measured on live clones, pre-registered scenarios)...")
            data = bench.run_all(repo_keys or None)
        print()
        print(bench.render_markdown(data))
        out = bench.export(data)
        print(f"📊 JSON: {out['json']}")
        print(f"📊 MD:   {out['md']}\n")
        sys.exit(0 if all(
            (s.get("status") in ("ok", "skipped"))
            for r in data["results"] for s in (r.get("symbol_read"), r.get("test_output"), r.get("multiturn"))
            if s
        ) else 1)
    from tokensafe.benchmark import BenchmarkSuite
    from tokensafe.paths import resolve_data_dir
    print("\n⚡ Running Zero-Loss SWE-bench Benchmark Suite across real-world scenarios...")
    data = BenchmarkSuite.run_all()
    print(BenchmarkSuite.render_report(data))
    out_md = os.path.join(resolve_data_dir(), "BENCHMARK_REPORT.md")
    BenchmarkSuite.export_markdown_report(data, out_md)
    print(f"📊 Publication-ready markdown report saved to: {out_md}\n")


def handle_test(command: str, args: List[str], cli: Any) -> None:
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
        print("Usage: tokensafe test \"<prompt text>\"")
        sys.exit(1)
    raw_prompt = " ".join(args[1:])
    from tokensafe.compactor import PromptCompactor
    from tokensafe.dashboard import render_bar
    res = PromptCompactor.compact(raw_prompt)

    print("\n\033[1m\033[36m⚡ TOKEN COMPRESSION TEST ⚡\033[0m\n")
    print(f"\033[1mOriginal Input:\033[0m  {res['original_text']}")
    print(f"\033[1mCompacted DSL:\033[0m   \033[32m\033[1m{res['compact_text']}\033[0m\n")
    print(f"\033[1mRouting Tier:\033[0m   \033[33m{res.get('tier', 'REGEX')}\033[0m")
    print(f"\033[1mExtracted Action:\033[0m {res['action']}")
    print(f"\033[1mTarget File:\033[0m      {res['target_file'] or 'None'}")
    print(f"\033[1mScope Symbol:\033[0m     {res['symbol'] or 'None'}")
    print(f"\033[1mTraits / Tags:\033[0m    {res['traits']}\n")
    print(f"\033[1mOriginal Tokens:\033[0m  {res['original_tokens']}")
    print(f"\033[1mCompacted Tokens:\033[0m {res['compact_tokens']}")
    print(f"\033[1mTokens Saved:\033[0m     \033[32m\033[1m+{res['saved_tokens']} tokens\033[0m ({render_bar(res['reduction_pct'])})\n")


def handle_wrap(command: str, args: List[str], cli: Any) -> None:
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

    limit, words = _pop_timeout_flag(list(args[1:]))
    profile = ""
    if len(words) >= 2 and words[0] == "--profile":
        profile = words[1]
        words = words[2:]
    if not words:
        print("Usage: tokensafe wrap [--profile blender] [--timeout SEC] <command>")
        sys.exit(1)
    sys.exit(_run_wrapped_command(" ".join(words), profile=profile, timeout=limit))


def handle_tests(command: str, args: List[str], cli: Any) -> None:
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

    want_json = "--json" in args
    limit, plain_args = _pop_timeout_flag([a for a in args[1:] if a != "--json"])
    tests_dir = os.path.join(PROJECT_ROOT, "tests")
    raw_args = list(plain_args)
    first_arg = raw_args[0].strip() if raw_args else ""
    cwd = os.getcwd()
    cwd_is_engine_repo = (
        os.path.isfile(os.path.join(cwd, "pyproject.toml"))
        and os.path.isfile(os.path.join(cwd, "tokensafe", "__init__.py"))
    )
    is_engine_checkout = (
        os.path.isdir(tests_dir)
        and (
            os.path.realpath(cwd) == os.path.realpath(PROJECT_ROOT)
            or cwd_is_engine_repo
        )
    )
    explicit_foreign_cmd = bool(
        first_arg
        and not first_arg.startswith("-")
        and first_arg not in ("unittest", "pytest")
    )
    if not is_engine_checkout or explicit_foreign_cmd:
        # Installed package (even when shipped with PROJECT_ROOT/tests/) or
        # explicit command like `tokensafe tests "bun test ..."`: delegate to
        # the current project's runner instead of TokenSafe's own unittest suite.
        explicit = " ".join(raw_args).strip() if raw_args and not raw_args[0].startswith("-") else ""
        if first_arg == "pytest":
            extra = raw_args[1:]
            pytest_bin = shutil.which("pytest")
            resolved_cmd = [pytest_bin, *extra] if pytest_bin else [sys.executable, "-m", "pytest", *extra]
            explicit = shlex.join(resolved_cmd)
        elif first_arg == "unittest":
            extra = raw_args[1:] or ["discover", "tests"]
            explicit = shlex.join([sys.executable, "-m", "unittest", *extra])
        if not explicit:
            from tokensafe.batch_editor import detect_verify_command
            detected = detect_verify_command(os.getcwd())
            if not detected:
                msg = "No project test runner detected — pass a command, e.g. tokensafe tests \"bun test\" (or tokensafe wrap \"<cmd>\")."
                if want_json:
                    print(json.dumps({"ok": False, "rc": 1, "error": msg}))
                else:
                    print(msg)
                sys.exit(1)
            explicit = shlex.join(detected)
            if not want_json:
                print(f"⚡ Detected project test command: {explicit}")
        sys.exit(
            _run_wrapped_command(explicit, emit_json=True, timeout=limit)
            if want_json
            else _run_wrapped_command(explicit, timeout=limit)
        )
    verbose = "--verbose" in args or "-v" in args
    full_tb = "--traceback" in args or "-tb" in args
    launcher = next((a for a in args[1:] if not a.startswith("-")), "unittest")
    # The suite is ~2.6k tests whose time is spent inside subprocess and HTTP
    # fixtures, so it parallelizes by module almost linearly (190 s -> 44 s on
    # 8 cores). Set TOKENSAFE_TESTS_SERIAL=1 to force the serial order, e.g.
    # when hunting an order-dependent failure.
    #
    # An installed build ships `tests/` but not the isolation module the
    # parallel runner imports first, so the runner died with
    # ModuleNotFoundError on every `tokensafe tests` call (Windows 2026-12-15).
    # Gate on the module itself, not on the directory.
    isolation = os.path.join(tests_dir, "_isolation.py")
    parallel = os.path.join(PROJECT_ROOT, "scripts", "test_parallel.py")
    use_parallel = (
        launcher == "unittest"
        and os.path.exists(parallel)
        and os.path.exists(isolation)
        and os.environ.get("TOKENSAFE_TESTS_SERIAL", "") not in ("1", "true", "yes")
    )
    if launcher == "unittest":
        cmd = (
            [sys.executable, parallel, "--workers", str(min(8, os.cpu_count() or 4))]
            if use_parallel else [sys.executable, "-m", "unittest", "discover", "tests"]
        )
    elif launcher == "pytest":
        # pytest is natively compact with quiet flags; the wrapper
        # guarantees them instead of trusting the caller.
        cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short"]
    else:
        msg = f"Unknown test launcher '{launcher}' — supported: unittest (default), pytest."
        if want_json:
            print(json.dumps({"ok": False, "rc": 1, "error": msg}))
        else:
            print(msg)
        sys.exit(1)
    if not want_json:
        print(f"\n⚡ Running the unit test suite ({launcher})...")
    started = time.monotonic()
    try:
        from tokensafe.proc_run import run_cancellable

        proc = run_cancellable(
            cmd, cwd=PROJECT_ROOT, timeout=limit, pipe_grace=_wrap_pipe_grace()
        )
    except FileNotFoundError:
        msg = f"Launcher '{launcher}' is not available — install it (e.g. pip install pytest) and retry."
        if want_json:
            print(json.dumps({"ok": False, "rc": 1, "error": msg}))
        else:
            print(msg)
        sys.exit(1)
    elapsed = time.monotonic() - started
    raw = (proc.stdout or "") + (proc.stderr or "")
    rc = proc.returncode
    if rc is None:
        rc = 124 if proc.status == "timeout" else 130
    ran_n, dur_s, verdict_line = _parse_test_verdict(raw, rc, elapsed)
    note = _wrap_note(proc, limit)
    if want_json:
        payload: Dict[str, Any] = {
            "ok": rc == 0,
            "ran": ran_n,
            "duration_seconds": round(dur_s, 3),
            "rc": rc,
            "verdict": verdict_line,
            "status": proc.status,
            "orphaned": bool(proc.orphaned),
            "note": note,
        }
        if rc != 0:
            payload["output"] = raw[-4000:]
        print(json.dumps(payload))
    elif verbose or (launcher == "unittest" and use_parallel):
        # The parallel runner prints its own compact summary (one line, then
        # the failing ids and tracebacks); the unittest summarizer expects the
        # single-process layout.
        print(raw)
        print(verdict_line)
    elif launcher == "pytest":
        print(raw.rstrip() or "(no output)")
        print(verdict_line)
    else:
        print(summarize_unittest_output(raw, full_traceback=full_tb))
        print(verdict_line)
    if note:
        print(note)
    sys.exit(rc)

