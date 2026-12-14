#!/usr/bin/env python3
"""
TokenSafe Unified CLI Dispatcher.
Used by:
- npm CLI (`bin/tokensafe.js`)
- standalone executable (`bin/tokensafe`)
- PyPI console script entrypoint (`tokensafe` via `pyproject.toml`)
"""

import sys
import os
import re
import json
import shutil
import shlex
import subprocess
import time
from typing import Optional, List, Dict, Any, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tokensafe.metrics import MetricsTracker
from tokensafe import oumv_policy
from tokensafe import command_registry
# Warm the process-wide SSL context on the main thread before any lazily
# imported module can build one inside a worker (OpenSSL teardown race).
from tokensafe import ssl_context as _ssl_context  # noqa: F401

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
    try:
        from tokensafe.proc_run import run_cancellable

        proc = run_cancellable(
            sub_cmd, shell=True, timeout=limit, pipe_grace=_wrap_pipe_grace()
        )
        raw = (proc.stdout or "") + (proc.stderr or "")
    except Exception as e:
        if emit_json:
            print(json.dumps({"ok": False, "rc": 1, "error": str(e)}))
        else:
            print(f"Error running command: {e}")
        return 1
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
    except Exception:
        pass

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
    except Exception:
        pass

    compacted, was_test = TestOutputParser.compact(raw)
    if was_test:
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
    except Exception:
        pass

    # Structured NDJSON / JSON log reducer
    try:
        from tokensafe.format_parsers.json_log import JSONLogReducer
        if JSONLogReducer.is_ndjson_log(raw):
            compacted_logs, was_logs = JSONLogReducer.reduce(raw)
            if was_logs:
                _emit_wrapped(compacted_logs, note)
                return rc
    except Exception:
        pass

    lines = raw.splitlines()
    if len(lines) > 40:
        from tokensafe.output_fold import fold_lines, fold_runs
        _, marker = stash_block(raw, source="wrap")
        folded = "\n".join(fold_lines(fold_runs(lines)) + [marker])
        _emit_wrapped(folded, note)
    else:
        _emit_wrapped(raw, note)
    return rc


def _describe_age(timestamp: float) -> str:
    """`3h ago` for an epoch stamp; "just now" under a minute.

    A raw epoch in a status line reads as noise, and rounding 40 seconds up to
    "1m ago" makes a command that just ran look stale."""
    delta = max(0.0, time.time() - float(timestamp or 0))
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def _print_help():
    """Render the command list from the registry (single source of truth)."""
    version = ""
    try:
        from tokensafe.version_checker import CURRENT_VERSION
        version = f"v{CURRENT_VERSION}"
    except Exception:
        pass
    print(command_registry.render_help(version))


_COMMANDS_WITH_OWN_HELP = {"review"}  # renders a richer, subcommand-aware matrix


def _first_path_arg(args: List[str]) -> str:
    """First positional after the command: flags must never become a path."""
    for arg in args[1:]:
        if not arg.startswith("-"):
            return arg
    return ""


def _command_help(name: str) -> bool:
    """Print one command's help from the registry; False when it is unknown."""
    entry = command_registry.lookup(name)
    if not entry:
        return False
    print(command_registry.render_command_help(entry))
    return True


def _make_stdio_tolerant() -> None:
    """Never abort a command because a redirected Windows console is cp1252.

    PEP 528 gives a real console UTF-8, but a pipe/file (`tokensafe update >
    log`, CI, an agent shell) uses the ANSI code page. Printing the banner's
    box glyphs then raised UnicodeEncodeError before the update started."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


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
        effective = {
            "mcp_enforcement": str(raw.get("mcp_enforcement") or ""),
            "verify_default": str(raw.get("verify_default") or ""),
            "history_fold_min_pct": str(raw.get("history_fold_min_pct") or ""),
            "telemetry_disabled": raw.get("telemetry_disabled"),
        }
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


def main(argv: Optional[List[str]] = None):
    _make_stdio_tolerant()
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        # Bare `tokensafe` from a pip console script (no JS launcher): wire
        # agents on a fresh install, otherwise show stats. A non-TTY shell
        # configures detected agents instead of hanging on input().
        from tokensafe.installer import AgentInstaller
        if not AgentInstaller.any_agent_configured():
            print("TokenSafe is installed but not wired into an agent yet.")
            if sys.stdin.isatty():
                AgentInstaller.run_interactive()
            else:
                res = AgentInstaller.install_all(force=False)
                print(f"  Configured {len(res.get('agents', {}))} detected agent(s) non-interactively.")
            return
        command = "stats"
    else:
        command = args[0]

    if command in ("--help", "-h", "help"):
        if len(args) > 1 and _command_help(args[1]):
            return
        _print_help()
        return

    # `tokensafe <command> --help` is answered from the same table before any
    # command runs. Without this the flag was ignored (or worse: `mcp`, `acp`
    # and `agent` started a server / spent a model call on "--help").
    if len(args) > 1 and args[1] in ("--help", "-h") \
            and command not in _COMMANDS_WITH_OWN_HELP:
        if _command_help(command):
            return

    # Fast path: version queries must not construct MetricsTracker (which creates
    # the data dir and SQLite database). `tokensafe --version` may run in read-only
    # or foreign directories and must stay side-effect free.
    if command in ("version", "--version", "-v"):
        from tokensafe.version_checker import CURRENT_VERSION, VersionChecker
        print(f"TokenSafe v{CURRENT_VERSION}")
        if "--check" in args or "-c" in args:
            # A manual check may wait: the hot-path 1.5 s budget turned every
            # slow link into a false "up to date" (a client on a VPN was told
            # 5.9.6 was current while the API advertised 5.9.11).
            info = VersionChecker.check_version(force_fetch=True, timeout=10.0)
            banner = VersionChecker.get_banner(cache_only=True) if info.get("update_available") else None
            if banner:
                print(banner)
            elif info.get("state") == "offline":
                latest = info.get("latest_version") or "unknown"
                print(f"\033[33m⚠ Could not reach api.tokensafe.dev — update status unconfirmed (last known latest: {latest}).\033[0m")
            else:
                print("\033[32m✔ TokenSafe is up to date.\033[0m")
            if "--notify" in args or "--prompt" in args:
                VersionChecker.notify_os_update(force=True)
        return

    if command in ("status", "health"):
        from tokensafe.installer import AgentInstaller
        from tokensafe.license_manager import LicenseManager
        from tokensafe.telemetry_sync import TelemetrySync
        tracker = MetricsTracker()
        print("\n\033[1m\033[36m⚡ TOKENSAFE STATUS ⚡\033[0m\n")
        # Hooks wiring (best-effort scan of agent config files and plugin dirs)
        active_agents = []
        for key, info in AgentInstaller.detect_available_agents().items():
            hit = any(info.get(pk) and os.path.exists(info[pk]) for pk in
                      ("target_path", "plugin_path", "skills_path", "agents_md_path", "rules_path", "extension_path"))
            cfg = info.get("config_path")
            if not hit and cfg and os.path.exists(cfg):
                try:
                    with open(cfg, "r", encoding="utf-8", errors="replace") as f:
                        hit = "tokensafe" in f.read().lower()
                except Exception:
                    pass
            if hit:
                active_agents.append(key)
        if active_agents:
            print(f"  Hooks:     \033[32m✔ active\033[0m in {len(active_agents)} agent(s): {', '.join(active_agents)}")
        else:
            print("  Hooks:     \033[33m○ not detected\033[0m — run \033[1mtokensafe install\033[0m to configure your agents")
        # Context Quality Health Indicator (S/A/B/C/F)
        try:
            from tokensafe.quality_score import ContextQualityScore
            q_score = ContextQualityScore.evaluate(tracker)
            color = "\033[32m" if q_score["grade"] in ("S", "A") else ("\033[33m" if q_score["grade"] == "B" else "\033[31m")
            tax_str = f"~{q_score['static_tax_tokens']:,} tok/turn" if q_score['static_tax_tokens'] else "0 tok/turn"
            print(f"  Context:   {color}\033[1mGrade {q_score['grade']} ({q_score['label']})\033[0m — {q_score['headroom_pct']:.0f}% headroom (static tax: {tax_str})")
        except Exception:
            pass
        # The value moment: recent measured savings
        weekly = tracker.get_weekly_saved()
        print(f"  This Week: \033[32m\033[1m{weekly['saved_tokens']:,} tokens saved\033[0m across {weekly['events']:,} events (≈${weekly['usd_saved']:.2f})")
        # Tier + quota state
        tier, payload = LicenseManager.get_active_license()
        quota = LicenseManager.check_quota(tracker)
        if tier == "guest":
            q_saved = int(quota.get("monthly_saved", 0))
            q_limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("guest"))
            free_limit = LicenseManager.tier_monthly_limit("free")
            q_pct = min(100, int(q_saved / q_limit * 100)) if q_limit else 0
            q_state = "\033[31mQUOTA REACHED (Optimizers paused)\033[0m" if quota.get("is_quota_exceeded") else f"{q_pct}% of monthly guest limit"
            print(f"  Tier:      \033[33mGUEST (Offline)\033[0m — {q_saved:,} / {q_limit:,} tokens ({q_state})")
            print(f"  Unlock {free_limit // 1000}k: Run \033[36mtokensafe login\033[0m for free Community account & Web Dashboard")
        elif tier == "free":
            q_saved = int(quota.get("monthly_saved", 0))
            q_limit = int(quota.get("monthly_limit") or LicenseManager.tier_monthly_limit("free"))
            q_pct = min(100, int(q_saved / q_limit * 100)) if q_limit else 0
            q_state = "\033[31mQUOTA REACHED — Pro optimizations paused\033[0m" if quota.get("is_quota_exceeded") else f"{q_pct}% of monthly measured quota"
            print(f"  Tier:      \033[33mCOMMUNITY (Free Account)\033[0m — {q_saved:,} / {q_limit:,} tokens ({q_state})")
            print("  Upgrade:   https://tokensafe.dev/signup ($9/mo Solo · 7-Day Team Trial)")
        else:
            print(f"  Tier:      \033[32m{tier.upper()}\033[0m (Unlimited)")

        profile, _sextant_tier = oumv_policy.current()
        if profile == oumv_policy.PROFILE_READ_ONLY:
            print(f"  Sextant:   \033[33mread-only\033[0m (observe everywhere; change/verify on Solo+)")
        else:
            print(f"  Sextant:   \033[32mfull\033[0m (change and verify the running app)")
        # Verifiable egress transparency: what left this machine today
        try:
            from tokensafe.egress_counter import today_counts
            _eg = today_counts()
            print(f"  Egress:    today — {_eg['telemetry']} telemetry outbound requests")
        except Exception:
            pass
        # Cloud heartbeat (non-blocking; keeps the machine visible server-side)
        try:
            TelemetrySync.sync_background()
            sync_status = TelemetrySync.get_sync_status()
            pending = int(sync_status.get("pending_events", 0) or 0)
            state = str(sync_status.get("license_state") or "")
            failures = int(sync_status.get("consecutive_failures", 0) or 0)
            if state == "invalid" and not failures:
                print("  Cloud:     \033[33m⚠ license invalid — syncing anonymously\033[0m")
            elif state in ("invalid", "revoked", "deleted", "expired"):
                reason = sync_status.get("last_error") or f"license {state}"
                print(f"  Cloud:     \033[33m⚠ {reason}\033[0m ({pending:,} events queued)")
            elif pending:
                print(f"  Cloud:     {pending:,} events queued for telemetry sync (background)")
            elif failures:
                reason = sync_status.get("last_error") or "last sync failed"
                print(f"  Cloud:     \033[33m⚠ {reason}\033[0m")
            else:
                print("  Cloud:     \033[32m✔ telemetry up to date\033[0m")
        except Exception:
            pass
        # Distillation cache visibility (get_stats existed but was never surfaced anywhere)
        try:
            from tokensafe.distiller_cache import DistillationCache
            cstats = DistillationCache.get_stats()
            lookups = cstats["hits"] + cstats["misses"]
            if lookups:
                print(f"  Cache:     \033[32m{cstats['hit_ratio_pct']}% distillation cache hit ratio\033[0m ({cstats['hits']:,}/{lookups:,} lookups · {cstats['persistent_entries']:,} entries on disk)")
        except Exception:
            pass
        print()

    elif command in ("budget", "quality", "score"):
        from tokensafe.governor import ContextBudget
        from tokensafe.quality_score import ContextQualityScore
        from tokensafe.environment_auditor import EnvironmentAuditor
        tracker = MetricsTracker()
        model = args[1] if len(args) > 1 and not args[1].startswith("-") else ""
        transcript = ""
        for a in args[1:]:
            if a.startswith("--transcript="):
                transcript = a.split("=", 1)[1]
            elif a.endswith(".jsonl"):
                transcript = a
        budget = ContextBudget.estimate(tracker, session_id="mcp_session", model=model, transcript_path=transcript)
        audit = EnvironmentAuditor.audit()
        q_score = ContextQualityScore.calculate(budget=budget, audit=audit)

        color = "\033[32m" if q_score["grade"] in ("S", "A") else ("\033[33m" if q_score["grade"] == "B" else "\033[31m")
        print("\n\033[1m\033[36m⚡ TOKENSAFE CONTEXT QUALITY & BUDGET HUD ⚡\033[0m\n")
        print(f"  Health Grade:    {color}\033[1mGrade {q_score['grade']} ({q_score['label']})\033[0m — {q_score['score']}/100 pts")
        print(f"  Window Headroom: {color}{q_score['headroom_pct']:.1f}% free\033[0m ({budget['used_estimated']:,} / {budget['window_tokens']:,} tokens estimated)")
        print(f"  Static Tax:      ~{q_score['static_tax_tokens']:,} tokens on every API turn")
        print(f"  Breakdown:       tools: {budget['breakdown']['tools']:,} | history: {budget['breakdown']['history']:,} | prompts: {budget['breakdown']['prompts']:,}")
        composition = budget.get("request_composition") or {}
        if composition.get("measured"):
            print(
                f"  Last request:    {composition['total']:,} tokens = "
                f"schema {composition['schema']:,} + history {composition['history']:,} "
                f"+ tool results {composition['tool_results']:,}"
            )
            if composition.get("inlined_history"):
                print(
                    f"                   (history counted in the body: {composition['inlined_history']:,}; "
                    "the rest is the prefix the host keeps)"
                )
        intake = int(budget.get("session_intake_tokens") or 0)
        if intake:
            print(f"  Session intake:  {intake:,} tokens read across this session (not the prompt size)")
        if q_score["deductions"]:
            print(f"  Deductions:      {', '.join(q_score['deductions'])}")
        print(f"  Recommendation:  {budget['recommendation']}\n")

    elif command in ("compact", "fold"):
        if len(args) < 2:
            print("Usage: tokensafe compact <path_to_transcript.jsonl>")
            sys.exit(1)
        transcript_path = args[1].strip()
        from tokensafe.history_compactor import HistoryCompactor
        ledger, orig_t, fold_t, stats = HistoryCompactor.fold_transcript(transcript_path, invocation_num=3)
        if not ledger:
            print("\n\033[33m○ Transcript not compactable (requires >= 4 steps and >= 1,000 history tokens).\033[0m\n")
            sys.exit(0)
        print("\n\033[1m\033[36m⚡ TOKENSAFE COMPACT CONVERSATION ⚡\033[0m\n")
        print(f"  Original history: {orig_t:,} tokens")
        print(f"  Compacted ledger: {fold_t:,} tokens")
        print(f"  Tokens saved:     \033[32m\033[1m+{orig_t - fold_t:,} tokens\033[0m\n")
        print(ledger)
        print()

    elif command in ("savings", "saved"):
        # Canonical, machine-readable savings numbers. Agents must cite this
        # command instead of guessing (see the footer rule in AGENTS.md).
        from tokensafe.savings import build_savings_report

        report = build_savings_report()
        if "--json" in args:
            import json as _json
            print(_json.dumps(report, indent=2, ensure_ascii=False))
        else:
            last = report.get("last_event") or {}
            print("\n\033[1m\033[36m⚡ TOKENSAFE SAVINGS (canonical) ⚡\033[0m\n")
            print(f"  Data dir:            {report['data_dir']}")
            print(f"  Events / sessions:   {report['total_events']} / {report['sessions']}")
            print(f"  Measured saved:      {report['saved_tokens_measured']:,} tokens")
            print(f"  Estimated (not measured): {report['saved_tokens_estimated']:,} tokens")
            if report.get("saved_tokens_legacy_unclassified"):
                print(f"  Legacy (unclassified): {report['saved_tokens_legacy_unclassified']:,} tokens")
            print(f"  Synced to cloud:     {report['pruned_synced_saved_tokens']:,} tokens (subset of live)")
            if last:
                print(f"  Last event:          {last.get('event_type')} — {last.get('saved_tokens'):,} tokens at {last.get('timestamp')}")
            print()

    elif command == "statusline":
        from tokensafe.statusline import render_statusline
        line = render_statusline()
        if line:
            print(line)

    elif command in ("ingress", "ingress-staging"):
        sub = args[1] if len(args) > 1 else "stats"
        as_json = "--json" in args
        if sub in ("show", "get"):
            hash_ref = args[2] if len(args) > 2 else ""
            if not hash_ref:
                print("Usage: tokensafe ingress show <hash> [--section N] [--query TEXT] [--max-tokens N] [--json]")
                sys.exit(1)
            section = None
            query = ""
            max_tokens = 1500
            idx = 3
            while idx < len(args):
                arg = args[idx]
                if arg in ("--section", "--query", "--max-tokens") and idx + 1 < len(args):
                    value = args[idx + 1]
                    idx += 1
                    if arg == "--section":
                        try:
                            section = int(value)
                        except ValueError:
                            pass
                    elif arg == "--query":
                        query = value
                    else:
                        try:
                            max_tokens = int(value)
                        except ValueError:
                            pass
                idx += 1
            from tokensafe.ingress_staging import show
            result = show(hash_ref, section=section, query=query, max_tokens=max_tokens)
            if as_json:
                import json as _json
                print(json.dumps(result, indent=2, ensure_ascii=False))
            elif result.get("ok") and result.get("text"):
                print(result["text"])
            elif result.get("ok"):
                for item in result.get("sections") or []:
                    lines = item.get("lines") or ["", ""]
                    print(f"  {item['index']}. {item.get('title') or 'section'} "
                          f"(~{item.get('tokens')} tok, L{lines[0]}-L{lines[1]})")
            else:
                print(result.get("reason") or "not found")
        else:
            from tokensafe.ingress_staging import stats
            result = stats()
            if as_json:
                import json as _json
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                print(
                    f"Ingress: {result['staged']} staged · {result['fetched']} fetched · "
                    f"fetch rate {result['fetch_rate_pct']}%"
                )

    elif command in ("recall", "transcript-recall"):
        query, scope, turn_id = "", "project", ""
        since = until = transcript_path = ""
        limit = 10
        as_json = "--json" in args
        idx = 1
        while idx < len(args):
            arg = args[idx]
            value = ""
            key = arg
            if arg.startswith("--") and "=" in arg:
                key, value = arg.split("=", 1)
            if key in ("--sessions", "--scope") and not value and idx + 1 < len(args):
                value = args[idx + 1]
                idx += 1
            if key in ("--limit",) and not value and idx + 1 < len(args):
                value = args[idx + 1]
                idx += 1
            if key in ("--since", "--until", "--transcript", "--id") and not value and idx + 1 < len(args):
                value = args[idx + 1]
                idx += 1
            if key in ("--sessions", "--scope"):
                scope = value or scope
            elif key == "--limit":
                try:
                    limit = int(value)
                except ValueError:
                    pass
            elif key == "--since":
                since = value
            elif key == "--until":
                until = value
            elif key == "--transcript":
                transcript_path = value
            elif key == "--id":
                turn_id = value
            elif not arg.startswith("-") and not query:
                query = arg
            idx += 1
        from tokensafe.transcript_recall import drill_down, search
        session_id = os.environ.get("TOKENSAFE_SESSION_ID", "")
        if turn_id:
            result = drill_down(
                turn_id,
                scope="all",
                cwd=os.getcwd(),
                session_id=session_id,
                transcript_path=transcript_path,
            )
        else:
            result = search(
                query=query,
                scope=scope,
                cwd=os.getcwd(),
                session_id=session_id,
                transcript_path=transcript_path,
                since=since,
                until=until,
                limit=limit,
            )
        if as_json:
            import json as _json
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(result.get("text") or result.get("reason") or "(no results)")

    elif command == "memory":
        # Deterministic memory writes: the user's own words, no agent in the loop.
        from tokensafe.project_memory import ProjectMemory

        action = "list"
        root = os.getcwd()
        positional: list = []
        kind, why, files = "decision", "", []
        as_json = "--json" in args
        dry_run = "--dry-run" in args or not ("--yes" in args or "--force" in args)
        limit = 20
        stats_days = 30
        idx = 1
        while idx < len(args):
            arg = args[idx]
            value = ""
            key = arg
            if arg.startswith("--") and "=" in arg:
                key, value = arg.split("=", 1)
            if key in ("--root", "--kind", "--why", "--files", "--limit", "--days") and not value and idx + 1 < len(args):
                value = args[idx + 1]
                idx += 1
            if key == "--root":
                root = value or root
            elif key == "--kind":
                kind = (value or kind).strip().lower()
            elif key == "--why":
                why = value
            elif key == "--files":
                files = [part.strip() for part in value.split(",") if part.strip()]
            elif key == "--limit":
                try:
                    limit = int(value)
                except ValueError:
                    pass
            elif key == "--days":
                try:
                    stats_days = int(value)
                except ValueError:
                    pass
            elif not arg.startswith("-"):
                positional.append(arg)
            idx += 1
        if positional and positional[0] in ("add", "list", "pending", "confirm", "drop", "prune", "stats"):
            action = positional.pop(0)
        memory = ProjectMemory(root)

        def _row(entry: dict) -> str:
            age = "now"
            try:
                seconds = max(0, int(time.time() - float(entry.get("ts") or 0.0)))
                age = f"{seconds // 3600}h" if seconds >= 3600 else f"{seconds // 60}m"
            except (TypeError, ValueError):
                pass
            who = "user" if entry.get("author") == "user" else str(entry.get("source") or "manual")
            return f"  {str(entry.get('id')):<12} {who:<10} {age:<5} {' '.join(str(entry.get('text') or '').split())[:100]}"

        if action == "add":
            text = " ".join(positional).strip()
            if not text:
                print("usage: tokensafe memory add \"<text>\" [--why \"reason\"] [--files a,b] [--kind decision]")
                sys.exit(2)
            entry = memory.remember(kind, text, files=files, source="manual", author="user", why=why)
            print(f"stored {entry.get('id')} ({entry.get('kind')}, author=user): {' '.join(str(entry.get('text') or '').split())[:120]}")
            return
        if action == "confirm":
            if not positional:
                print("usage: tokensafe memory confirm <id>"); sys.exit(2)
            entry = memory.confirm(positional[0])
            if not entry:
                print(f"no pending entry {positional[0]}")
                sys.exit(1)
            print(f"confirmed {positional[0]}")
            return
        if action == "drop":
            if not positional:
                print("usage: tokensafe memory drop <id>"); sys.exit(2)
            dropped = memory.drop(positional[0])
            if not dropped:
                print(f"no pending entry {positional[0]}")
                sys.exit(1)
            print(f"dropped {positional[0]}")
            return
        if action == "prune":
            if "--all" in args:
                from tokensafe.project_memory import prune_all_projects

                report = prune_all_projects(dry_run=dry_run)
                if as_json:
                    print(json.dumps(report, indent=2, ensure_ascii=False))
                    return
                mode = "dry-run" if dry_run else "removed"
                print(f"memory prune --all ({mode}): {report['removed']} noise row(s) in {report['projects']} project(s)")
                for name, row in sorted(report["by_project"].items()):
                    print(f"  {name[:12]}: {row['removed']}")
                if dry_run and report["removed"]:
                    print("rerun with --yes to delete these rows")
                return
            result = memory.prune_noise(dry_run=dry_run)
            if as_json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
                return
            mode = "dry-run" if dry_run else "removed"
            print(f"memory prune ({mode}): {result['removed']} noise row(s) · kept {result['decisions_kept']} decision(s), {result['notes_kept']} note(s)")
            for sample in result["samples"]:
                print(f"  - {sample}")
            if dry_run and result["removed"]:
                print("rerun with --yes to delete these rows")
            return
        if action == "stats":
            from tokensafe.project_memory import all_projects_stats

            report = all_projects_stats(days=stats_days)
            current = memory.stats(days=stats_days)
            report["current"] = current
            if as_json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
                return
            totals = report["totals"]
            accept = "n/a" if totals["acceptance_pct"] is None else f"{totals['acceptance_pct']}%"
            print(f"memory stats ({report['days']}d): {totals['constraints']} user constraint(s) · "
                  f"{totals['agent_decisions']} agent decision(s) · {totals['pending']} pending")
            print(f"  confirmed {totals['confirmed']} / dropped {totals['dropped']} → acceptance {accept} · "
                  f"repeats {totals['repeats']} · noise hidden {totals['noise_hidden']}")
            print(f"  projects with memory: {report['projects']} · this project: "
                  f"{current['constraints']} constraint(s), {current['pending']} pending")
            print("  targets before sync: acceptance >= 50%, repeats < 10% of constraints")
            return
        if action == "pending":
            pending = memory.pending()
            if as_json:
                print(json.dumps({"root": root, "pending": pending}, indent=2, ensure_ascii=False))
                return
            if not pending:
                print("no pending decisions")
                return
            print(f"{len(pending)} pending decision(s):")
            for entry in pending:
                print(_row(entry))
                print(f"               tokensafe memory confirm {entry.get('id')}  |  tokensafe memory drop {entry.get('id')}")
            return
        if as_json:
            print(json.dumps(memory.recall("", limit=limit), indent=2, ensure_ascii=False))
            return
        decisions = memory.visible_entries("decisions")[:limit]
        if not decisions:
            hidden = len(memory.load()["decisions"])
            if hidden:
                print(f"no stored decisions ({hidden} hidden as noise; run tokensafe memory prune --noise)")
            else:
                print("no stored decisions")
            return
        print(f"{len(decisions)} decision(s):")
        for entry in decisions:
            print(_row(entry))

    elif command in ("prices", "pricing"):
        # One source of truth for the site and for anyone auditing a spend
        # report: the same table `tokensafe usage` prices with.
        from tokensafe import pricing as _pricing
        table = _pricing.table()
        if "--json" in args:
            print(json.dumps({"snapshot": _pricing.snapshot(), "models": table}, indent=2, ensure_ascii=False))
            return
        print("\n\033[1m\033[36m⚡ PRICE TABLE (USD per 1M tokens) ⚡\033[0m\n")
        print(f"  {'model match':<20} {'fresh':>8} {'cached':>8} {'write':>8} {'output':>8}")
        for name, rates in sorted(table.items()):
            print(
                f"  {name:<20} {rates['input_miss']:>8.2f} {rates['input_hit']:>8.2f} "
                f"{rates['input_write']:>8.2f} {rates['output']:>8.2f}"
            )
        print(f"\n  Snapshot: {_pricing.snapshot()} · file: {_pricing.config_path()}\n")

    elif command in ("usage", "output"):
        # MetricsTracker is imported at module level on purpose: a function-local
        # import would shadow it for the whole main() and break earlier branches
        # (see the check-update note above).
        tracker = MetricsTracker()
        if "--backfill" in args:
            from tokensafe.usage_ledger import backfill_from_transcripts
            bf = backfill_from_transcripts(tracker=tracker)
            if "--json" not in args:
                print(f"\n  Backfill: {bf['updated']} session(s) updated, {bf['skipped']} skipped · by agent {bf['by_agent']}")
        if "--calibrate" in args:
            from tokensafe.usage_ledger import compute_output_budgets, write_output_budgets
            cal = compute_output_budgets(tracker=tracker)
            written = write_output_budgets(cal) if "--write" in args else ""
            if "--json" in args:
                import json as _json
                print(_json.dumps({**cal, "written": written or None}, indent=2, ensure_ascii=False))
            else:
                print("\n\033[1m\033[36m⚡ OUTPUT BUDGET CALIBRATION (p90 output/call) ⚡\033[0m\n")
                for agent, stats in (cal.get("agents") or {}).items():
                    print(f"  {agent:<14} sessions={stats['sessions']:<4} p50={stats['p50']:<8} p90={stats['p90']:<8} budget={stats['budget']}")
                print(f"\n  Default: {cal['default']}" + (f" · written: {written}" if written else "") + "\n")
            return
        session_filter = ""
        for i, a in enumerate(args):
            if a.startswith("--session="):
                session_filter = a.split("=", 1)[1]
            elif a == "--session" and i + 1 < len(args):
                session_filter = str(args[i + 1])
        if session_filter:
            row = tracker.get_usage_session(session_filter)
            if "--json" in args:
                import json as _json
                print(_json.dumps({"source": "transcript-ledger", "session": row}, indent=2, ensure_ascii=False))
            elif not row:
                print(f"\n\033[33m○ No usage recorded for session {session_filter}.\033[0m\n")
                sys.exit(0)
            else:
                out = int(row.get("output_tokens") or 0)
                turns = int(row.get("llm_turns") or 0)
                tools = int(row.get("tool_calls") or 0)
                reason = int(row.get("reasoning_chars") or 0)
                vis = int(row.get("visible_chars") or 0)
                share = round(reason / (reason + vis) * 100, 1) if (reason + vis) else None
                print("\n\033[1m\033[36m⚡ TOKENSAFE OUTPUT USAGE (measured) ⚡\033[0m\n")
                print(f"  Session:             {row['session_id']}  ({row.get('source')})")
                print(f"  Model:               {row.get('model') or 'unknown'}")
                print(f"  Output tokens:       {out:,}")
                print(f"  Model calls / tools: {turns:,} / {tools:,}")
                peak = int(row.get("peak_context_tokens") or 0)
                last_ctx = int(row.get("last_context_tokens") or 0)
                comps = int(row.get("compactions") or 0)
                miss = int(row.get("miss_tokens") or 0)
                miss_events = int(row.get("miss_events") or 0)
                cache_read = int(row.get("cache_read_tokens") or 0)
                total_in = int(row.get("input_tokens") or 0)
                cache_pct = round(cache_read / total_in * 100, 1) if total_in else None
                cache_label = f"{cache_pct}%" if cache_pct is not None else "unknown"
                print(f"  Context:             last {last_ctx:,} · peak {peak:,} · compactions {comps}")
                print(f"  Cache:               read {cache_read:,} ({cache_label}) · miss {miss:,} · miss events {miss_events}")
                cache_write = int(row.get("cache_write_tokens") or 0)
                from tokensafe import pricing as _pricing
                spend = _pricing.usd(row.get("model") or "", miss, cache_read, out, cache_write)
                spend_note = "" if spend["priced"] else " · model not in the price table, tokens only"
                print(f"  Spend (API list):    ${spend['usd']:.4f}{spend_note}")
                print(f"  Output / call:       {round(out / turns, 1) if turns else 'unknown'}")
                print(f"  Output / tool call:  {round(out / tools, 1) if tools else 'unknown'}")
                print(f"  Reasoning share:     {f'{share}%' if share is not None else 'unknown'}\n")
        else:
            u = tracker.get_usage_summary()
            if "--json" in args:
                import json as _json
                print(_json.dumps({"source": "transcript-ledger", **u}, indent=2, ensure_ascii=False))
            else:
                print("\n\033[1m\033[36m⚡ TOKENSAFE OUTPUT USAGE (measured) ⚡\033[0m\n")
                print(f"  Sessions:            {u['sessions']} ({u['measured_sessions']} measured / {u['steps_only_sessions']} steps-only)")
                if u["measured_sessions"]:
                    print(f"  Output tokens:       {u['output_tokens']:,}")
                    print(f"  Model calls:         {u['llm_turns']:,}")
                    print(f"  Output / call:       {u['output_per_call']}")
                    print(f"  Tool calls:          {u['tool_calls']:,}")
                    print(f"  Output / tool call:  {u['output_per_tool_call']}")
                    print(f"  Reasoning share:     {u['reasoning_share_pct']}%")
                    cost = tracker.get_cost_summary()
                    if cost.get("prompt_tokens"):
                        print(
                            f"  Spend (API list):    ${cost['usd_api_equiv']:,.4f} · "
                            f"cache hit {cost['cache_hit_pct']}% · snapshot {cost['pricing_snapshot']}"
                        )
                        print(
                            f"    fresh {cost['fresh']:,} · cached {cost['cache_read']:,} · "
                            f"written {cost['cache_write']:,} · output {cost['output']:,}"
                        )
                        if cost.get("unpriced_tokens"):
                            print(
                                f"    {cost['unpriced_tokens']:,} tokens on models without a published price"
                            )
                    top = u.get("top") or []
                    if top:
                        print("\n  Top sessions:")
                        for r in top[:5]:
                            print(f"    • {r['session_id'][:18]:<18} {int(r.get('output_tokens') or 0):>12,} output")
                else:
                    print("  No measured output yet — the Stop-hook ledger fills on the next session turn.")
                print()

    elif command in ("stats", "dashboard"):
        if "--json" in args:
            # Same canonical numbers as `savings --json`; agents cite one shape.
            from tokensafe.savings import build_savings_report
            print(json.dumps(build_savings_report(), indent=2, ensure_ascii=False))
            return
        from tokensafe.dashboard import Dashboard
        tracker = MetricsTracker()
        dashboard = Dashboard(tracker)
        try:
            from tokensafe.telemetry_sync import TelemetrySync
            TelemetrySync.sync_background()
        except Exception:
            pass
        print(dashboard.render_terminal())
        try:
            cost = tracker.get_cost_summary()
        except Exception:
            cost = {}
        if cost.get("prompt_tokens"):
            print(
                f"\n  \033[2mSpend (API-equivalent, list prices):\033[0m "
                f"${cost['usd_api_equiv']:,.4f} · fresh {cost['fresh']:,} · "
                f"cached {cost['cache_read']:,} · written {cost['cache_write']:,} · "
                f"output {cost['output']:,} · cache hit {cost['cache_hit_pct']}%"
            )
        adoption = tracker.get_tool_adoption()
        graph = adoption.get("god_nodes") or {}
        smart = adoption.get("smart_read_file") or {}
        repo = adoption.get("repo_map") or {}
        print(
            f"\n  \033[2mGod Nodes:\033[0m {graph.get('calls', 0):,} calls / "
            f"{graph.get('sessions', 0):,} sessions  \u00b7  "
            f"smart_read_file: {smart.get('calls', 0):,} calls / {smart.get('sessions', 0):,} sessions  \u00b7  "
            f"repo_map tree/api: {repo.get('tree', 0):,}/{repo.get('api', 0):,}"
        )

    elif command in ("html", "dashboard-html"):
        # The static file dashboard was retired in favour of the live panel.
        print("\n  The HTML dashboard moved into `tokensafe panel` — starting it now.\n")
        from tokensafe import panel as _panel
        sys.exit(_panel.run(open_browser=True))

    elif command in ("benchmark", "bench"):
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

    elif command in ("setup", "install"):
        from tokensafe.installer import AgentInstaller
        if "--all" in args or "-a" in args or "-y" in args or "--auto" in args:
            print("\n\033[1m\033[36m⚡ TOKENSAFE UNIVERSAL MULTI-AGENT INSTALLER (--all) ⚡\033[0m\n")
            res = AgentInstaller.install_all(force=True)
            print("Configured AI agent environments:")
            for k, r in res["agents"].items():
                status = "\033[32m✔\033[0m" if r["success"] else "\033[31m✖\033[0m"
                print(f"  {status} \033[1m{r['name']:<28}\033[0m: {r['message']}")
            print(f"\n\033[32m✔ Universal project rules injected into: {', '.join(res['project_rules'])}\033[0m\n")
            # Proxy default-on is asserted INSIDE install_all (_ensure_proxy_default);
            # the retired interactive prompt must never be referenced here again.
        elif "--all-detected" in args:
            res = AgentInstaller.install_all(force=False)
            configured = sum(1 for item in res["agents"].values() if item["success"])
            print(f"\n\033[32m✔ Configured {configured} detected agent(s) (--all-detected).\033[0m\n")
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
        elif not sys.stdin.isatty():
            res = AgentInstaller.install_all(force=False)
            configured = sum(1 for item in res["agents"].values() if item["success"])
            print(f"\n\033[32m✔ No terminal: configured {configured} detected agent(s).\033[0m\n")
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

    elif command in ("uninstall", "remove", "unlink-all"):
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

    elif command in ("repair", "fix-wiring"):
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
                status = "\033[32m✔\033[0m" if item["success"] else "\033[31m✖\033[0m"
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
            else:
                print("\n\033[32m✔ Wiring, rules and MCP entries are current. Restart your agent host to load them.\033[0m\n")

    elif command in ("config", "settings"):
        _run_config_command(args)

    elif command in ("update", "upgrade"):
        from tokensafe.installer import AgentInstaller
        AgentInstaller.self_update(
            yes="--yes" in args or "--force" in args,
            restart_mcp="--no-restart-mcp" not in args,
        )

    elif command in ("check-update", "check_update"):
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
        except Exception:
            pass
        banner = VersionChecker.get_banner()
        if banner:
            print(banner)
        else:
            print("\n  \033[32m✔ TokenSafe is up to date.\033[0m\n")
        if avail or "--notify" in args or "--prompt" in args or "-p" in args:
            print("  \033[36mTriggering native OS update dialog...\033[0m")
            VersionChecker.notify_os_update(force=True)

    elif command in ("guard", "security"):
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
                except Exception:
                    pass
            else:
                for root, dirs, files in os.walk(target_path):
                    dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "dist", "build", ".next", ".venv", "venv", "__pycache__")]
                    for f in files:
                        if f.endswith(code_exts):
                            files_scanned += 1
                            full_p = os.path.join(root, f)
                            try:
                                with open(full_p, "r", encoding="utf-8", errors="replace") as fp:
                                    content = fp.read()
                                res = TokenSafeGuard.inspect_file_write(full_p, content)
                                if res.blocked:
                                    rel_p = os.path.relpath(full_p, target_path)
                                    violations.append((rel_p, res.check_name, res.reason))
                            except Exception:
                                pass
            if not violations:
                print(f"  \033[32m✔ All {files_scanned} files passed TokenSafe Guard audit cleanly! Zero secret fallbacks or SQLi.\033[0m\n")
            else:
                print(f"  \033[31m✖ Found {len(violations)} security violations in {files_scanned} files:\033[0m\n")
                for rel_p, check, reason in violations:
                    print(f"    \033[31m• [{check}]\033[0m {rel_p}: {reason}")
                print()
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

    elif command in ("create", "new"):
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

    elif command == "init":
        from tokensafe.scaffold import ProjectScaffolder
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

    elif command in ("integrate", "retrofit"):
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

    elif command in ("run-backend", "run_backend"):
        # Executes the user's dev-server command. Python/uvicorn gets the OUMV
        # autoload hook from ~/.tokensafe; Java/PHP/Node sidecars run as-is (they
        # mount the runtime themselves and write their own descriptor).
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

    elif command in ("inject", "wire"):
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

    elif command in ("adapters", "adapter"):
        from tokensafe.retrofit import get_adapters_catalog
        catalog = get_adapters_catalog()
        print(f"\n\033[1m\033[36m⚡ TOKENSAFE OUMV ADAPTERS CATALOG ⚡\033[0m\n")
        print(f"  {'ADAPTER ID':<20} {'PROFILE':<10} {'REPO':<26} {'STATUS':<10}")
        print("  " + "-" * 70)
        for a in catalog:
            color = "\033[32m" if a["status"] == "ready" else "\033[33m"
            print(f"  {a['id']:<20} {a['profile']:<10} {a['repo']:<26} {color}{a['status']:<10}\033[0m")
        print("\n  Run \033[1mtokensafe integrate\033[0m in any project to auto-detect and configure compatible adapters.\n")

    elif command == "oumv":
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
        if sub in ("doctor", "audit"):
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
            doc = run_doctor(workspace)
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
                live = " (live)" if item["live"] else (" (stale runtime)" if item.get("stale") else "")
                label = slot if item.get("profile", slot) == slot else f"{slot}->{item['profile']}"
                print(f"  Adapter {label:<10}             {state}{live}: {item['provider']}/{item['framework']} — {item['evidence']}")
            print(f"  Ready for agent:                  {'✔ yes' if doc.get('ready_for_agent') else '○ no'}")
            for reason in doc.get('blocking') or []:
                print(f"    - {reason}")
            print()
        else:
            from tokensafe.oumv_gateway import OUMVGateway
            status = OUMVGateway.status(workspace_dir=workspace)
            print(f"\n\033[1m\033[36m⚡ TOKENSAFE OUMV RUNTIME STATUS ⚡\033[0m\n")
            print(f"  Frontend Runtime:  {status['frontend'].get('status', 'OK')} ({status['frontend'].get('name', 'N/A')})")
            print(f"  Backend Runtime:   {status['backend'].get('status', 'OK')} ({status['backend'].get('name', 'N/A')})")
            print(f"  Workspace:         {status.get('workspace')}\n")

    elif command == "dev":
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
            except Exception:
                pass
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

    elif command in ("dict", "i18n"):
        # Deterministic string-catalog audit: lint suspects only, write back
        # without reformatting. Replaces "read 18 catalog files per locale".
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

    elif command == "eval":
        from tokensafe.eval_harness import (
            ARMS,
            is_valid_arm,
            load_tasks,
            publish,
            render_markdown,
            run_matrix,
            write_artifacts,
        )

        def _eval_usage() -> str:
            return (
                "\n  tokensafe eval --tasks FILE [--repo DIR]... [--repos a,b]"
                "\n  tokensafe eval --tasks FILE [--repo DIR]... [--repos a,b]"
                "\n              [--arms plain,default,lean,default+skel] [--runs N] [--max-steps N]"
                "\n              [--budget USD] [--model M] [--rule FILE]... [--publish [--publish-dir DIR]]"
                "\n              [--json] [--dry-run]"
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
                  f"{', '.join(ARMS)}, plus +skel / +rule[@NAME] modifiers\n")
            sys.exit(1)
        arms = list(dict.fromkeys(arms))
        runs = max(1, int(_flag("--runs", "1") or 1))
        max_steps = max(1, int(_flag("--max-steps", "12") or 12))
        budget = float(_flag("--budget", "0.5") or 0.5)
        model = _flag("--model") or os.environ.get("TOKENSAFE_EVAL_MODEL", "deepseek-chat")
        if "--dry-run" in args:
            print(json.dumps({"tasks": [task["id"] for task in tasks], "arms": arms,
                              "repos": targets, "runs": runs, "max_steps": max_steps,
                              "model": model, "rules": sorted(set(rules) | {"shipped"})},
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
                weights=weights, include_ci=include_ci,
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

    elif command in ("bench-oumv", "bench_oumv"):
        # Measured, agent-driven benchmark (DeepSeek by default): real oracle,
        # provider-side token accounting, hard budget cap.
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

        print(f"\n⚡ OUMV bench ({target}): tasks={task_ids} runs={runs} model={model} budget=${budget}"
              + (f" sandbox_files={files}" if files and target == "go" else "") + "\n")
        if target == "react":
            report = run_react_matrix(task_ids, arms, runs=runs, model=model, max_steps=max_steps, budget_usd=budget)
        else:
            report = run_matrix(task_ids, arms, runs=runs, model=model, max_steps=max_steps, budget_usd=budget,
                                files=files)
        paths = write_artifacts(report)
        if "--json" in args:
            import json as _json
            print(_json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(render_markdown(report))
        print(f"artifacts: {paths['markdown']}\n           {paths['json']}\n")

    elif command in ("burn", "burn-monitor"):
        from tokensafe.burn_monitor import collect_live_burn_snapshot, evaluate_burn_warnings, is_zai_peak_hour
        from tokensafe.transcript_analyzer import discover_transcript_paths, analyze_transcript, render_transcripts_report
        agent_filter = "auto"
        for i, a in enumerate(args):
            if a.startswith("--agent="):
                agent_filter = a.split("=", 1)[1]
            elif a in ("--agent", "-a") and i + 1 < len(args):
                agent_filter = args[i + 1]
        print("\n\033[1m\033[36m🔥 TOKENSAFE MULTI-AGENT LIVE BURN MONITOR 🔥\033[0m\n")
        print(f"  Z.ai Peak Hours (Mon-Fri 14:00-18:00 SST): {'ACTIVE (1.0x = 2x off-peak)' if is_zai_peak_hour() else 'OFF-PEAK (0.5x rate)'}")
        found = discover_transcript_paths(agent=agent_filter, limit=8)
        if not found:
            print("  No active session transcripts/rollouts found.\n")
            sys.exit(0)
        analyzed = [analyze_transcript(fp, agent_type=ag_type) for ag_type, fp, _ in found]
        print(render_transcripts_report(analyzed))
        for ag in ("zcode", "claude_code", "antigravity"):
            if agent_filter not in ("auto", ag):
                continue
            snap = collect_live_burn_snapshot(agent=ag)
            if snap:
                warns = evaluate_burn_warnings(snap)
                if warns:
                    print(f"  [{ag}] Active session alerts:")
                    for w in warns:
                        print(f"    • {w['message']}")
        sys.exit(0)

    elif command in ("transcripts", "transcript"):
        from tokensafe.transcript_analyzer import (
            discover_transcript_paths,
            analyze_transcript,
            compare_transcripts,
            render_transcripts_report,
            render_comparison_report
        )
        if "--compare" in args:
            c_idx = args.index("--compare")
            if len(args) < c_idx + 3:
                print("Usage: tokensafe transcripts --compare <before.jsonl> <after.jsonl>")
                sys.exit(1)
            before_f = args[c_idx + 1]
            after_f = args[c_idx + 2]
            res = compare_transcripts(before_f, after_f)
            print(render_comparison_report(res))
            sys.exit(0)

        agent_type = "auto"
        explicit_path = None
        limit = 10
        want_accuracy = "--accuracy" in args
        want_json = "--json" in args
        session_filter = None
        for i, a in enumerate(args):
            if a in ("--recent", "-n") and i + 1 < len(args):
                try:
                    limit = int(args[i + 1])
                except ValueError:
                    pass
            elif a.startswith("--agent="):
                agent_type = a.split("=", 1)[1]
            elif a in ("--agent", "-a") and i + 1 < len(args):
                agent_type = args[i + 1]
            elif a.startswith("--path="):
                explicit_path = a.split("=", 1)[1]
            elif a in ("--path", "-p") and i + 1 < len(args):
                explicit_path = args[i + 1]
            elif a.startswith("--session="):
                session_filter = a.split("=", 1)[1]
            elif a in ("--session", "-s") and i + 1 < len(args):
                session_filter = args[i + 1]

        if explicit_path and not os.path.exists(explicit_path):
            # Discovery silently falls back to every transcript when the path is
            # missing, so `--accuracy --path X` could report another session's numbers.
            message = f"path not found: {explicit_path}"
            if want_json:
                print(json.dumps({"results": [], "error": message}))
            else:
                print(f"Error: {message}")
            sys.exit(2)

        disc_limit = max(limit, 50) if session_filter else limit
        found = discover_transcript_paths(agent=agent_type, explicit_path=explicit_path, limit=disc_limit)
        if session_filter:
            found = [item for item in found if session_filter in item[1]]
        if not found:
            if want_json:
                print(json.dumps({"results": [], "error": "No transcripts found."}))
            else:
                print("No transcripts found. Specify path via --path <path_or_dir> or --agent <antigravity|claude|codex>.")
            sys.exit(0)

        if want_accuracy:
            from tokensafe.command_accuracy import analyze_rollout, render_accuracy_report
            acc_results = [analyze_rollout(fp) for _ag, fp, _mt in found[:limit]]
            if want_json:
                print(json.dumps({"results": acc_results}, indent=2, ensure_ascii=False))
            else:
                print(render_accuracy_report(acc_results))
            sys.exit(0)

        analyzed = []
        for ag_type, fp, _ in found[:limit]:
            analyzed.append(analyze_transcript(fp, agent_type=ag_type))

        if want_json:
            print(json.dumps({"results": analyzed}, indent=2, ensure_ascii=False))
        else:
            print(render_transcripts_report(analyzed))
        sys.exit(0)

    elif command == "proxy":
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
            if z:
                print(f"  ZCode:     {'✔ ' + z['message'] if z['ok'] else '✖ ' + z['message']}")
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
            cx = report.get("unwired_codex")
            if cx:
                print(f"  Codex:     {'✔ ' + cx['message'] if cx['ok'] else '✖ ' + cx['message']}")
            cuw = report.get("unwired_cursor")
            if cuw:
                print(f"  Cursor:    {'✔ ' + cuw['message'] if cuw['ok'] else '✖ ' + cuw['message']}")
            print(f"  Daemon:    {'✔ ' + d['message'] if d['ok'] else '✖ ' + d['message']}\n")
            return
        if sub == "status":
            from tokensafe.installer import AgentInstaller
            st = AgentInstaller.proxy_status()
            print(f"\n  Health:    {'✔ running on 127.0.0.1:8765' if st['health'] else '✖ not running'}")
            print(f"  Claude Code wired: {'✔ ' + str(st['claude_code_env_value']) if st['claude_code_wired'] else '○ not wired'}")
            zcode = st.get("zcode_providers") or []
            print(f"  ZCode wired:       {'✔ ' + ', '.join(zcode) if zcode else '○ not wired'}")
            print(f"  Codex wired:       {'✔ model_provider = tokensafe' if st.get('codex_wired') else '○ not wired'}")
            print(f"  Cursor wired:      {'✔ openAIBaseUrl = ' + str(st['cursor_base_url']) if st.get('cursor_wired') else '○ not wired'}")
            model_routes = st.get("model_routes") or {}
            print(f"  Model routes:      {'✔ ' + ', '.join(sorted(model_routes)) if model_routes else '○ none (custom providers need one)'}")
            traffic = st.get("traffic_age_seconds")
            if traffic is None:
                print("  Last traffic:      no proxy log yet")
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
            hb = st.get("heartbeat_age_seconds")
            print(f"  Heartbeat:         {f'{hb}s ago' if hb is not None else 'no heartbeat yet'}\n")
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

    elif command == "mcp":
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

    elif command in ("acp",):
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

    elif command in ("agent", "run-agent", "run_agent"):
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

    elif command in ("mcp-proxy", "mcp_proxy"):
        target_args = list(args[1:])
        if target_args and target_args[0] == "--":
            target_args.pop(0)
        from tokensafe.mcp_proxy import run_proxy
        run_proxy(target_args)

    elif command in ("doctor", "audit", "tax"):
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
            fix_res = EnvironmentAuditor.auto_fix()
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
                repair_res = AgentInstaller.repair_all(
                    include_project="--project" in args or "--all" in args,
                )
                for key, item in repair_res["agents"].items():
                    status = "\033[32m✔\033[0m" if item["success"] else "\033[31m✖\033[0m"
                    print(f"  {status} {item['name']}: {item['message']}")
                for path in repair_res["rules"].get("changed", []):
                    print(f"  \033[32m✔\033[0m rules refreshed: {path}")
                for path, err in repair_res.get("failures", {}).items():
                    print(f"  \033[31m✖\033[0m {path}: {err}")
            except Exception as exc:
                print(f"  \033[33m⚠\033[0m wiring repair failed: {exc}")
            print()

        print(EnvironmentAuditor.format_cli_report())
        if "--prod" in args:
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
            except Exception:
                pass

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
        except Exception:
            pass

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

    elif command in ("team-cloud", "teamcloud"):
        from tokensafe.team_cloud import TeamCloudPolicy
        sub = args[1].lower() if len(args) > 1 else "status"
        if sub == "opt-out":
            TeamCloudPolicy.set_opt_out(True)
            print("\033[32m✔ Team Cloud opted out on this device\033[0m")
        elif sub in ("opt-in", "enable", "on"):
            TeamCloudPolicy.set_opt_out(False)
            print("\033[32m✔ Team Cloud opted in on this device\033[0m")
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

    elif command in ("consent", "opt-in", "optin"):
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
                        except Exception:
                            pass
                    print(f"\033[32m✔ Consent revoked: {feature}\033[0m")
            except ValueError as exc:
                print(f"\033[31mError: {exc}\033[0m")
                sys.exit(1)
        else:
            print("Usage: tokensafe consent [status | grant <feature> | revoke <feature>]")
            sys.exit(1)

    elif command in ("skills", "skill"):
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

    elif command in ("web", "fetch", "url"):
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

    elif command in ("search", "find", "fts"):
        # Flags are never the query: the old parser took args[1] verbatim, so
        # `search --limit=5 needle` searched for the literal "--limit=5".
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

    elif command in ("index", "fts-index"):
        target_dir = os.path.abspath(_first_path_arg(args) or os.getcwd())
        if not os.path.isdir(target_dir):
            print(f"\033[31m✖ Directory not found: {target_dir}\033[0m")
            sys.exit(1)
        from tokensafe.fts_index import CodeFTSIndex
        idx_engine = CodeFTSIndex(target_dir)
        if "--clear" in args or "--reset" in args:
            idx_engine.clear()
            print(f"\033[32m✔ Cleared FTS index database for {target_dir}.\033[0m")
        else:
            stats = idx_engine.index_files()
            print(f"\n\033[1m\033[36m⚡ SQLite FTS5 Full-Text Indexer ⚡\033[0m")
            print(f"  Scanned files: {stats['scanned_files']}")
            print(f"  Updated files: {stats['updated_files']}")
            print(f"  Indexed lines: {stats['indexed_lines']:,}")
            print(f"  Duration:      {stats['duration_ms']:.2f} ms")
            print(f"  Index path:    {idx_engine.db_path}\n")

    elif command in ("graph", "nodes"):
        from tokensafe.graph_engine import GraphEngine
        target_dir = _first_path_arg(args) or os.getcwd()
        if not os.path.isdir(target_dir):
            print(f"\n\033[31m✖ Directory not found: {target_dir}\033[0m\n")
            sys.exit(1)
        graph = GraphEngine.get_instance(target_dir)
        print(f"\n🔍 TokenSafe Graph Engine — Knowledge Graph & Centrality Analysis")
        print(f"   Indexed: {len(graph.file_symbols)} code files, {len(graph.symbols)} symbols\n")
        god_nodes = graph.get_god_nodes(top_n=7)
        print("⚡ Architectural Hubs (God Nodes):")
        for idx, g in enumerate(god_nodes, 1):
            print(f"  {idx}. {g['file']}")
            print(f"     Degree Centrality: {g['centrality']} | Dependents: {g['dependents']} | Dependencies: {g['dependencies']} | Symbols: {g['symbols_count']}")
        print(f"\n💡 Tip: Run 'tokensafe map' to generate tokensafe-out/API_SURFACE.md\n")

    elif command in ("map", "surface"):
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

    elif command == "skeleton":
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

    elif command in ("login", "auth", "connect"):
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
        except Exception:
            pass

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
                except Exception:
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
            except Exception:
                pass

            # Sync local token metrics
            try:
                from tokensafe.telemetry_sync import TelemetrySync
                # 15 s covers a 100-event batch (3.3-4.2 s measured); the old 3 s
                # never completed one and left the dashboard empty.
                sync_res = TelemetrySync.sync(license_key=lic_key, timeout=15.0)
                if sync_res.get("success") and sync_res.get("synced_events", 0) > 0:
                    print(f"  \033[36m✔ Synced {sync_res['synced_events']:,} optimization events to your cloud dashboard.\033[0m\n")
            except Exception:
                pass
        else:
            print(f"\n\033[31m✖ Failed to save license: {msg}\033[0m\n")
            sys.exit(1)

    elif command in ("logout", "unlink", "disconnect"):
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
        except Exception:
            pass
        for p in LicenseManager._candidate_license_files():
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass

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

    elif command == "activate":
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
            except Exception:
                pass
            # Automatically sync existing local token metrics to newly activated license
            try:
                from tokensafe.telemetry_sync import TelemetrySync
                # Same 100-event batch budget as the login path above.
                sync_res = TelemetrySync.sync(license_key=key, timeout=15.0)
                if sync_res.get("success") and sync_res.get("synced_events", 0) > 0:
                    print(f"  \033[36m✔ Synced {sync_res['synced_events']:,} past optimization events to cloud dashboard.\033[0m")
            except Exception:
                pass
            print()
        else:
            print(f"\n\033[31m\033[1m✖ {msg}\033[0m\n")
            sys.exit(1)

    elif command in ("sync", "push"):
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

    elif command in ("license", "tier"):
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
        profile, _sextant_tier = oumv_policy.current()
        if profile == oumv_policy.PROFILE_READ_ONLY:
            print("  Sextant:    read-only (observe everywhere; change/verify on Solo+)")
        else:
            print("  Sextant:    full (change and verify the running app)")
        print()

    elif command in ("providers", "models", "keys"):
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

    elif command in ("markdown", "md", "export"):
        from tokensafe.dashboard import Dashboard
        print(Dashboard(MetricsTracker()).render_markdown())

    elif command == "test":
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

    elif command == "wrap":
        limit, words = _pop_timeout_flag(list(args[1:]))
        profile = ""
        if len(words) >= 2 and words[0] == "--profile":
            profile = words[1]
            words = words[2:]
        if not words:
            print("Usage: tokensafe wrap [--profile blender] [--timeout SEC] <command>")
            sys.exit(1)
        sys.exit(_run_wrapped_command(" ".join(words), profile=profile, timeout=limit))

    elif command in ("tests", "testsuite", "unittest"):
        want_json = "--json" in args
        limit, plain_args = _pop_timeout_flag([a for a in args[1:] if a != "--json"])
        tests_dir = os.path.join(PROJECT_ROOT, "tests")
        if not os.path.isdir(tests_dir):
            # Installed package: `tests` is documented as `tokensafe tests [cmd]`,
            # so run the project's own suite instead of refusing (the engine
            # checkout path below still runs THIS repo's unittest suite).
            raw_args = list(plain_args)
            explicit = " ".join(raw_args).strip() if raw_args and not raw_args[0].startswith("-") else ""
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
        parallel = os.path.join(PROJECT_ROOT, "scripts", "test_parallel.py")
        use_parallel = (
            launcher == "unittest"
            and os.path.exists(parallel)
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

    elif command == "redact":
        from tokensafe.secret_redactor import SecretRedactor
        result = SecretRedactor.redact_text(sys.stdin.read())
        sys.stdout.write(result[0] if isinstance(result, tuple) else result)

    elif command == "metrics":
        if len(args) < 2 or args[1] not in ("audit", "invalidate"):
            print("Usage: tokensafe metrics audit | invalidate --reason <r> [--apply] [--ext .png,.jpg] [--event-type TOOL_READ] [--purge]")
            sys.exit(1)
        tracker = MetricsTracker()
        if args[1] == "audit":
            summary = tracker.get_summary()
            print(json.dumps({
                "measured": summary.get("total_saved_tokens_measured"),
                "estimated": summary.get("total_saved_tokens_estimated"),
                "legacy": summary.get("total_saved_tokens_legacy"),
                "invalid_saved_tokens": summary.get("invalid_saved_tokens"),
                "invalid_events": summary.get("invalid_events"),
                "breakdown": summary.get("breakdown"),
            }, indent=2, ensure_ascii=False))
            sys.exit(0)
        reason = "image-text-slice"
        event_type = "TOOL_READ"
        exts: List[str] = []
        apply = False
        purge = False
        i = 2
        while i < len(args):
            if args[i] == "--reason" and i + 1 < len(args):
                reason = args[i + 1]; i += 2
            elif args[i] == "--ext" and i + 1 < len(args):
                exts = [e.strip() for e in args[i + 1].split(",") if e.strip()]; i += 2
            elif args[i] == "--event-type" and i + 1 < len(args):
                event_type = args[i + 1]; i += 2
            elif args[i] == "--apply":
                apply = True; i += 1
            elif args[i] == "--dry-run":
                apply = False; i += 1
            elif args[i] == "--purge":
                purge = True; i += 1
            else:
                i += 1
        if not exts:
            exts = [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".blend", ".blend1", ".glb", ".fbx", ".exr", ".hdr"]
        res = tracker.invalidate_events(
            event_type=event_type, extensions=exts, reason=reason,
            dry_run=not apply, purge=purge,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        if not apply:
            print("\nDry run. Re-run with --apply to write.")

    elif command in ("prune", "cleanup"):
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

    elif command == "vacuum":
        print("\n\033[1m\033[36m⚡ VACUUMING METRICS DATABASE ⚡\033[0m")
        t = MetricsTracker()
        b_before = (os.path.getsize(t.db_path) if os.path.exists(t.db_path) else 0) / 1024.0
        t.vacuum()
        # Repair pass: rebuild session aggregates straight from events (guards
        # against sessions/events drift after crashes or manual DB edits).
        t.recalculate_sessions()
        b_after = (os.path.getsize(t.db_path) if os.path.exists(t.db_path) else 0) / 1024.0
        print(f"\033[32m✔ Database compacted + session aggregates rebuilt. Size: {b_before:.1f} KB ➔ {b_after:.1f} KB\033[0m\n")

    elif command in ("expand-ref", "expand_ref", "expand"):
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

    elif command in ("optimize-image", "image-opt", "image"):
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

    elif command in ("prune-superseded", "prune_superseded"):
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

    elif command in ("injection-check", "injection_check", "provenance"):
        # A reported "prompt injection" is settled by the request that produced
        # it, not by anyone's reading of the model's reasoning.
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

    elif command == "telemetry":
        from tokensafe.telemetry_sync import TelemetrySync, _get_cloud_url, _telemetry_disabled
        from tokensafe import config_store
        sub = args[1] if len(args) > 1 else "status"
        if sub == "sync":
            return main(["sync"] + args[2:])
        if sub in ("off", "disable", "opt-out"):
            config_store.write_config({"telemetry_disabled": True}, reason="tokensafe telemetry off")
            print("\033[32m✔ Cloud telemetry is off.\033[0m Local metrics keep working; "
                  "nothing leaves this machine.")
            print("  Turn it back on with: tokensafe telemetry on")
            return
        if sub in ("on", "enable", "opt-in"):
            config_store.write_config({"telemetry_disabled": None}, reason="tokensafe telemetry on")
            print("\033[32m✔ Cloud telemetry is on.\033[0m Queued events sync on the next "
                  "prompt or `tokensafe telemetry sync`.")
            return
        if sub in ("preview", "dry-run") or "--preview" in args:
            import json as _json

            info = TelemetrySync.preview(sample=5)
            if "--json" in args:
                print(_json.dumps(info, ensure_ascii=False, indent=2))
                return
            print("\n\033[1m\033[36m⚡ TOKENSAFE TELEMETRY — PREVIEW ⚡\033[0m\n")
            message = str(info.get("message") or "")
            if message:
                print(f"  {message}")
                if info.get("url"):
                    print(f"  Endpoint would be: POST {info['url']}")
                print()
                return
            print(f"  Endpoint:       POST {info['url']}")
            print(f"  Authorization:  {info['headers']['Authorization']}")
            email = str(info['body'].get("email") or "(none)")
            print(f"  Attribution:    {email}  ({info.get('license_state')})")
            print(f"  Next batch:     {info['pending_events']:,} event(s) pending, showing {info['sample_size']}")
            if info.get("db_error"):
                print(f"  \033[33mLocal database unreadable: {info['db_error']}\033[0m")
            print("\n  \033[2mRequest body (license key and machine id masked):\033[0m")
            print(_json.dumps(info["body"], ensure_ascii=False, indent=2))
            print(f"\n  \033[2mNever sent: {', '.join(info['never_sent'])}\033[0m")
            print("  \033[2mThe real sync posts this body per batch, with the key in clear as Bearer auth.\033[0m\n")
            return
        if sub not in ("status", "show"):
            print("\033[31mUsage: tokensafe telemetry [status | preview | sync [--force] | off | on]\033[0m")
            return
        status = TelemetrySync.get_sync_status()
        enabled = not _telemetry_disabled()
        print("\n\033[1m\033[36m⚡ TOKENSAFE TELEMETRY ⚡\033[0m\n")
        print(f"  Sending:            {'yes' if enabled else 'no (switched off)'}")
        print(f"  Endpoint:           {_get_cloud_url() or 'not configured'}")
        print(f"  Local events:       {int(status.get('total_local_events') or 0):,}")
        print(f"  Pending sync:       {int(status.get('pending_events') or 0):,}")
        print(f"  Total synced:       {int(status.get('total_synced_events') or 0):,}")
        last_attempt = int(status.get("last_attempt_at") or 0)
        print(f"  Last attempt:       {_describe_age(last_attempt) if last_attempt else 'never'}")
        failures = int(status.get("consecutive_failures") or 0)
        if failures:
            print(f"  Consecutive fails:  \033[33m{failures}\033[0m")
        last_error = str(status.get("last_error") or "")
        if last_error:
            print(f"  Last error:         \033[33m{last_error}\033[0m")
        print(f"  License state:      {status.get('license_state') or 'unknown'}")
        print("\n  Sync now:  tokensafe telemetry sync --force")
        print("  Off:       tokensafe telemetry off\n")

    elif command in ("mistakes", "deadends"):
        from tokensafe.mistakes import MistakesLedger
        sub = args[1] if len(args) > 1 else "list"
        if sub in ("clear", "reset"):
            c = MistakesLedger.clear_mistakes(os.getcwd())
            print(f"\033[32m✔ Cleared {c} mistake record(s).\033[0m")
        elif sub in ("prune", "migrate", "cleanup"):
            # Dead ends recorded before the empty-target filter cannot guide
            # anyone, and the guard already drops them at injection time: they are
            # only clutter in the file and in `mistakes list`. Dry run unless
            # --yes, because this rewrites a ledger in place.
            dry_run = not any(a in ("--yes", "-y") for a in args[1:])
            scope_all = "--all" in args[1:]

            def _workspace_root() -> str:
                """`--all` means every ledger in the repo, not just this package's."""
                if "--root" in args:
                    idx = args.index("--root")
                    if idx + 1 < len(args):
                        return os.path.abspath(args[idx + 1])
                path = os.getcwd()
                while True:
                    if os.path.isdir(os.path.join(path, ".git")):
                        return path
                    parent = os.path.dirname(path)
                    if parent == path:
                        return os.getcwd()
                    path = parent

            targets = (
                MistakesLedger.ledger_files(_workspace_root(), max_depth=4)
                if scope_all
                else [os.path.join(os.getcwd(), ".tokensafe", "mistakes.jsonl")]
            )
            total_removed = 0
            total_kept = 0
            for ledger_path in targets:
                if not os.path.exists(ledger_path):
                    continue
                result = MistakesLedger.prune_ledger(ledger_path, dry_run=dry_run)
                total_removed += result["removed"]
                total_kept += result["kept"]
                if not result["removed"] and not result.get("error"):
                    continue
                shown = os.path.relpath(ledger_path, os.getcwd())
                state = "\033[33mwould drop\033[0m" if dry_run else "\033[32mdropped\033[0m"
                print(f"  {state} {result['removed']} of {result['removed'] + result['kept']} "
                      f"row(s) in {shown}")
                for example in result["examples"]:
                    print(f"    \033[2m·\033[0m {example}")
                if result.get("error"):
                    print(f"    \033[31m{result['error']}\033[0m")
            if total_removed == 0:
                print("\033[32m✔ Nothing to prune: every recorded dead-end is actionable.\033[0m")
            elif dry_run:
                print(f"\n\033[33m○ Dry run: {total_removed} unactionable row(s) would go, "
                      f"{total_kept} kept. Re-run with --yes to rewrite the ledger.\033[0m")
            else:
                print(f"\n\033[32m✔ Pruned {total_removed} unactionable row(s); {total_kept} kept.\033[0m")
        elif sub in ("record", "add"):
            reason = "Failed hypothesis"
            f_path = None
            if "--reason" in args:
                idx = args.index("--reason")
                if idx + 1 < len(args):
                    reason = args[idx + 1]
            if "--file" in args:
                idx = args.index("--file")
                if idx + 1 < len(args):
                    f_path = args[idx + 1]
            entry = MistakesLedger.record_revert(f_path or "project", reason, project_root=os.getcwd())
            print(f"\033[32m✔ Recorded mistake: {entry['summary']}\033[0m")
        else:
            entries = MistakesLedger.list_mistakes(project_root=os.getcwd())
            if not entries:
                print("No recorded dead-ends or reverts for this project.")
            else:
                # Group exactly as the guard groups: fifty rows that differ only
                # in a loop counter are one dead-end, and listed as fifty they
                # hide every other entry in the ledger.
                grouped = {}
                for e in entries:
                    key = MistakesLedger._guard_key(e.get("summary"))
                    bucket = grouped.setdefault(key, {"entry": e, "count": 0})
                    bucket["count"] += 1
                    if float(e.get("timestamp") or 0) > float(bucket["entry"].get("timestamp") or 0):
                        bucket["entry"] = e
                print(f"\n\033[1m\033[36m⚡ TOKENSAFE ANTI-STUCK DEAD-ENDS LEDGER "
                      f"({len(grouped)} distinct of {len(entries)}) ⚡\033[0m\n")
                for bucket in sorted(grouped.values(),
                                     key=lambda b: float(b["entry"].get("timestamp") or 0)):
                    e = bucket["entry"]
                    age = MistakesLedger._age_label(e.get("timestamp"), time.time())
                    times = f" \033[2m×{bucket['count']}\033[0m" if bucket["count"] > 1 else ""
                    summary = " ".join(str(e.get("summary") or "").split())
                    print(f"  • \033[1m{e.get('file') or 'project'}\033[0m: {summary}{times} "
                          f"[\033[2m{age}, {e.get('source')}\033[0m]")
                guard = MistakesLedger.get_guard_prompt(project_root=os.getcwd())
                if guard:
                    print(f"\n\033[33mActive prompt guard:\033[0m\n{guard}\n")

    elif command == "reset":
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

    elif command in ("panel", "gui"):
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

    elif command == "desktop":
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

    elif command in ("review", "gatekeeper"):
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
                "\n  tokensafe review [run|init|mode|status|stats|explain|owners|fix|waive|freeze|rollout|audit|outcomes]\n"
                "                    [export-bundle|verify-bundle|link|unlink|github-app-serve|github-app-post|gitlab-post|gitlab-serve]\n"
                "  Options: [--project PATH] [--base REF] [--head REF] [--staged]\n"
                "           [--json] [--markdown] [--critic] [--no-critic] [--critic-bundle] [--test-cmd CMD]\n"
                "  Bundles: tokensafe review export-bundle --test-cmd CMD --output FILE [--base REF] [--json]\n"
                "           tokensafe review verify-bundle --bundle FILE --expected-sha256 HEX --allow-execution [--json]\n"
                "  Modes:   tokensafe review mode <dry_run|enforce> [--auto-merge-tier0 on|off]\n"
                "  Rollout: tokensafe review rollout [status|promote] | freeze on|off [--reason TEXT]\n"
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
            print(f"\n\033[32m✔ Initialized Review Gatekeeper config at {cfg_path} (mode={cfg['mode']})\033[0m\n")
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
            payload = {"access": access, "config": cfg, "roi": roi}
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
                    print(f"  Loop:    diff={loop_state.get('diff_hash')} loops={loop_state.get('loop_count')} gate_passed={loop_state.get('gate_passed')}\n")
                else:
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

            raw_diff, base_ref, _head_ref = collect_git_diff(ws, staged="--staged" in args)
            report = review_gate.evaluate_review(
                ws,
                raw_diff=raw_diff,
                base=_opt_val("--base"),
                head=_opt_val("--head"),
                staged="--staged" in args,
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

        if sub == "explain":
            report = review_gate.evaluate_review(
                ws,
                base=_opt_val("--base"),
                head=_opt_val("--head"),
                staged="--staged" in args,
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
                        print(
                            "CEF:0|TokenSafe|Review Gatekeeper|1.0|review.decision|"
                            f"{record.get('tier')}|{record.get('score')}|"
                            f"repo={record.get('repo')} pr={record.get('pr')} action={record.get('action')} "
                            f"policy={record.get('policy_hash')} decision={record.get('decision_id')}"
                        )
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

    elif command == "trajectory":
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

    else:
        print(command_registry.render_unknown(command))
        sys.exit(1)

if __name__ == "__main__":
    main()
