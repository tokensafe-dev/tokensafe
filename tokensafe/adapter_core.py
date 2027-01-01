"""
Shared core for cross-agent lifecycle-hook adapters (Claude Code, Cursor, ZCode).

Design rules (see METRICS.md):
- Savings are only recorded for REAL reductions. Blocked reads/commands never
  reach the model, but their "would-have-been" mass is a heuristic guess, so
  PROMPT injections and GUARD_*/COMMAND_FILTER/LOOP_GUARD events are labeled
  estimated; events whose original/optimized tokens come from real bytes or
  metered I/O stay measured.
- Adapters ALWAYS fail open: an adapter crash must never block the host agent.
  (Cursor additionally blocks on invalid JSON, so adapters return valid
  allow-JSON from the exception handler.)
"""
from tokensafe.error_telemetry import record_swallowed as _ts_record_swallowed

import os
import stat
import sys
import re
import json
import time
from typing import Dict, Any, List, Optional, Tuple

from tokensafe.tokenizer import count_tokens
from tokensafe.protocol_enforcement import (
    CODE_EXTS as _CODE_EXTS,
    multi_edit_verdict,
    native_edit_verdict,
    native_write_verdict,
    normalize_mcp_tool,
    read_verdict,
    search_verdict,
    shell_read_verdict,
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# One-shot session directives, injected once per session by every agent's
# SessionStart surface (Antigravity hooks/session_start.py as a persistent
# systemMessage, Claude Code as hookSpecificOutput.additionalContext).
TOKENSAFE_DIRECTIVES = (
    "[TokenSafe Mandatory Directives]:\n"
    "• Terminal code searches (grep/rg/find on source files) are BLOCKED by TokenSafe Guard.\n"
    "• To search keywords, symbols, or configs (single or batch queries=[]): call 'tokensafe:scoped_search(query, scope)'.\n"
    "• To inspect component or function definitions (or bundle targets=[] / .d.ts package_name): call 'tokensafe:smart_read_file(path, symbol)' "
    "(1-hop deps default to compact signatures via dep_mode='signature'; pass dep_mode='full' only when "
    "dependency bodies are needed, or force_full=true if a cache pointer references content missing from context).\n"
    "• Deduplication & Cache Pointers: Never re-read unchanged files repeatedly; reuse earlier context or pointer references.\n"
    "• Zero-Fluff Egress: Omit conversational filler, courtesy preambles, and wrap-ups. Format responses in dense, technical prose.\n"
    "• Surgical Code Diffs: Never reprint full unmodified files or lengthy boilerplate; cite line ranges and provide targeted diffs (use apply_edits for multi-file edits and run_helper for sanitize/guard/diff/deps/web/expand/image/compress/dict/bundle-probe/compute/review). Multi-line apply_edits target/replacement MUST be arrays of lines — a raw newline inside a JSON string makes the call unparseable; for big blocks use start_line+end_line without target.\n"
    "• apply_edits runs the project-declared test command by DEFAULT, narrowed to the tests mapped from the edited files — omitting verify = auto, verify:true = auto, verify:'<command>' = that command, verify:'off'/false = skip — and returns the verdict in the same call; when no test maps, auto reports it instead of running the whole suite (pass a targeted verify=..., keep verify='off' for intermediate edits of a series, run the full suite separately); do not re-read the edited file or run the suite again unless strict_verify=true was used.\n"
    "• Compact Test Execution: Run tests via 'tokensafe tests [cmd]' or 'tokensafe wrap \"<cmd>\"' (auto-detects the project runner; emits a 1-line verdict with rc preserved).\n"
    "• Architecture Graph & God Nodes: for unfamiliar repos or broad refactors call 'tokensafe:repo_map(view=\"graph\", project_path=...)' first (pass the target project's absolute path in multi-repo setups); skip the map when the task already names the endpoint, symbol or file — go straight to scoped_search + smart_read_file.\n"
    "• To inspect all exported types/interfaces or directory trees: call 'tokensafe:repo_map(view=\"api\"|\"tree\", project_path=...)'.\n"
    "• The harness measures context and warns once per band at the fold threshold: on that warning call 'tokensafe:session_context(action=\"compact\", transcript_path=...)' to fold history before continuing. 'tokensafe:session_context(action=\"budget\", model=...)' is for a figure on demand (Quality Score S-F).\n"
    "• Prohibited File Edits: NEVER use 'sed -i', 'perl -i', or stream editors to modify source files, and NEVER suppress errors with '2>/dev/null'. Use apply_edits for multi-hunk/multi-file edits; 'edit_file' for single exact-string replacements.\n"
    "• OUMV (use it when the SessionStart routing brief marks this workspace OUMV-supported): when the file/symbol is known, call oumv(action='brief', target='<file|symbol>') before a first file read; call oumv(action='status') only when the root/stack is unknown. A DISCONNECTED live runtime does not mean OUMV is unavailable: brief/observe/understand/graph/index work offline. Call oumv(action='understand', query='impact', target='<file>') before edits. Read actions work offline via the static graph; verify/mutate/preview/build need Solo or higher. Stacks without an adapter (Nest/Hono/Koa, Svelte, Go/Echo; Flask/Django mount explicitly as WSGI) use repo_map/smart_read_file/scoped_search.\n"
    "• Proof-of-Savings Footer: every TokenSafe tool result ends with the ⚡ footer line — on tool-using turns append the one from the last result you received (session_context(action='turn') returns the same line as `footer` if you need it); never print \"MCP not attached\" unless session_context is absent from your advertised tool list. A host prefix such as `tokensafe.turn | hook unavailable | recommend: ...` is a reminder, not a footer: quote only the ⚡ line.\n"
    "• OUMV LIVE: a live runtime bridge is active; for routes/components/state call oumv(action='observe'|'understand') before reading files, and oumv(action='verify') after edits. A supported file/symbol read is served from the OUMV brief while the graph is warm (TOKENSAFE_OUMV_READ=static|live|off; static is the default).\n"
    "• Multi-Root Sessions: the OUMV routing brief is classified PER workspace root (hosts that report several folders get every root listed). A single-root verdict never describes another repo — before editing a repo outside the listed roots, call 'oumv' with workspace_dir='<that repo>'; never conclude 'OUMV is unavailable' from one root's line. For ANY tool call outside the session root pass root='<absolute repo>' (scoped_search/smart_read_file/repo_map/apply_edits accept it; session_context(action='turn') too); a 0-match or partial search means the root is wrong or too wide — re-run with the correct root/narrower project_path before concluding. The 'tokensafe:<tool>' spelling is shorthand, NOT a callable name; call the exact MCP tool name from your tool list.\n"
    "• Cross-Session Memory: For prior-session context or why a choice was made, query 'session_context(action=\"recall_transcript\", query=...)' (or drill down with id='<session>:<index>') and 'session_context(action=\"recall\")'. When the user rejects an approach or states a constraint (\"не надо\", \"instead of\", \"because\"), call 'session_context(action=\"remember\", kind=\"decision\", text=\"chose X because Y\", why=\"the rejected option\")' at that moment — store the user's reason, not a retelling of your own prose; agent guesses are queued by the Stop hook and confirmed via the brief's `memory pending` line. Check 'mistakes' before retrying failed approaches.\n"
    "• String Catalogs (i18n): NEVER read a whole messages/<locale>/*.ts catalog, and never spawn one subagent per locale that each re-reads the English files. Run 'tokensafe dict lint --locale <l> --base en' (MCP: run_helper(action='dict', command='lint --locale <l>')) to get only the suspect keys, then patch them with 'tokensafe dict apply --locale <l> --patch @patch.json' (add --dry-run first; --add --after <key> creates a new flat key). smart_read_file on a catalog returns a digest by design; 'dict show --keys a.b' returns exact values."
)

# Long bullets that only matter when the workspace has that surface. The
# SessionStart hook keeps the rest and builds the applicable subset, so a
# single-stack repo does not pay for OUMV, multi-root and catalog rules.
_CONDITIONAL_BULLETS = (
    ("oumv", "• OUMV ("),
    ("live", "• OUMV LIVE:"),
    ("multi_root", "• Multi-Root Sessions:"),
    ("catalogs", "• String Catalogs (i18n):"),
)


def build_directives(
    oumv: bool = True,
    multi_root: bool = True,
    catalogs: bool = True,
    live: bool = False,
) -> str:
    """Directives with the bullets that cannot apply to this workspace removed."""
    flags = {"oumv": oumv, "multi_root": multi_root, "catalogs": catalogs, "live": live}
    dropped = tuple(prefix for key, prefix in _CONDITIONAL_BULLETS if not flags[key])
    if not dropped:
        return TOKENSAFE_DIRECTIVES
    kept = [
        line for line in TOKENSAFE_DIRECTIVES.splitlines()
        if not any(line.startswith(prefix) for prefix in dropped)
    ]
    return "\n".join(kept)


def session_header(workspace: str, when: str = "") -> str:
    """First line of every SessionStart payload.

    Hosts replay a previous session's hook context (ZCode observed doing it
    across workspaces), so the block states which workspace it describes. The
    rule makes a replayed block inert instead of letting another project's
    paths steer the agent.
    """
    stamp = f" · {when}" if when else ""
    return (
        f"[TokenSafe SessionStart · workspace: {workspace}{stamp}]\n"
        "• This block is workspace-scoped: if the workspace above is not your "
        "current one, ignore the block."
    )


# High-precision deny patterns: secrets and irreversible destruction only.
_SECRET_PATTERNS = [
    r"sk_live_[0-9a-zA-Z]{10,}",
    r"AKIA[0-9A-Z]{16}",
    r"ghp_[0-9a-zA-Z]{30,}",
    r"xox[baprs]-[0-9a-zA-Z-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\bbnyscpd_[A-Za-z0-9_-]{24,}\b",
    r"\b(?:bot)?\d{8,12}:(?:AA[A-Za-z0-9_-]{32,33}|[A-Za-z0-9_-]{35})\b",
    r"(?<![A-Za-z0-9_+/-])(?=AA[E-Z][A-Za-z0-9_-]{0,31}[a-z])(?=AA[E-Z][A-Za-z0-9_-]{0,31}[A-Z0-9])AA[E-Z][A-Za-z0-9_-]{31,32}(?![A-Za-z0-9_+/=-])",
]
_DESTRUCTIVE_PATTERNS = [
    r"rm\s+(-[a-zA-Z]*\s+)*-?[rf]{2,}[a-zA-Z]*\s+(--\s+)?/(?:\s|$)",   # rm -rf /
    r"rm\s+(-[a-zA-Z]*\s+)*-?[rf]{2,}[a-zA-Z]*\s+~(?:/\s*)?(?:\s|$)",  # rm -rf ~
    r"dd\s+.*of=/dev/[sd]",
    r"mkfs\.\w+",
    r"chmod\s+-R\s+777\s+/(?:\s|$)",
    r":\(\)\{.*\};:",                                                  # fork bomb
]
_TLS_BYPASS_PATTERNS = [
    r"curl\s+(-[a-zA-Z]+\s+)*-k\b",
    r"curl\s+.*--insecure",
    r"NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*0",
    r"wget\s+.*--no-check-certificate",
    r"git\s+-c\s+[a-z.]*sslVerify\s*=\s*false",
    r"GIT_SSL_NO_VERIFY\s*=\s*(?:true|1)",
]
# Commands that never terminate on their own — an agent burning a turn on them
# stalls until timeout. Intentional runs can still proceed via the "ask" path.
_INFINITE_PATTERNS = [
    r"\btail\b[^|;&]*\s-f\b",
    r"\bwatch\s+",
    r"\bdocker\s+logs\b[^|;&]*\s(?:-f\b|--follow)",
    r"\bkubectl\s+logs\b[^|;&]*\s-f\b",
    r"\bdocker\s+attach\b",
    # vitest runs an interactive watcher unless the `run` subcommand is given
    r"\bvitest\b(?![^|;&]*\brun\b)",
    r"\b(?:jest|vitest|bun)\b[^|;&]*--watch\b",
]

# Lockfiles/junk that must never be dumped into an agent context.
_JUNK_READ_PATTERNS = [
    r"(^|/)(bun\.lock|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|Cargo\.lock|go\.sum|composer\.lock)$",
    r"\.(min\.js|min\.css|bundle\.js|map)$",
    r"(^|/)dist/",
    r"(^|/)node_modules/",
]


def _get_tracker():
    try:
        from tokensafe.metrics import MetricsTracker
        return MetricsTracker()
    except Exception:
        return None


# --- Model attribution -------------------------------------------------------
# Lifecycle hooks never receive the host model, so event details resolve it
# best-effort: 1) the session transcript (CC-family JSONL stores message.model
# on assistant entries — read the file tail only, cached by mtime so repeated
# hook invocations stay cheap), 2) the local proxy's state file (the proxy sees
# every request and stamps its last-seen model), 3) host env (MODEL /
# AGY_MODEL). Anything unknown stays "" — the landing feed renders "—" instead
# of a fabricated name (see telemetry_sync / record_telemetry).
_MODEL_TRANSCRIPT_CACHE: Dict[str, Tuple[float, str]] = {}
_PROXY_STATE_TTL_S = 600
_TRANSCRIPT_TAIL_BYTES = 262144


def _sniff_transcript_model(transcript_path: str) -> str:
    path = str(transcript_path or "")
    if not path:
        return ""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return ""
        mtime = st.st_mtime
    except OSError:
        return ""
    cached = _MODEL_TRANSCRIPT_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    model = ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - _TRANSCRIPT_TAIL_BYTES))
            tail = f.read().decode("utf-8", errors="ignore")
        for line in reversed(tail.splitlines()):
            if '"model"' not in line:
                continue
            m = re.search(r'"model"\s*:\s*"([^"]+)"', line)
            if m and m.group(1):
                model = m.group(1)[:64]
                break
    except OSError:
        model = ""
    _MODEL_TRANSCRIPT_CACHE[path] = (mtime, model)
    return model


def _read_proxy_state_model() -> str:
    try:
        from tokensafe.paths import resolve_data_dir
        state_path = os.path.join(resolve_data_dir(), "proxy_state.json")
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
        if time.time() - float(state.get("ts") or 0) > _PROXY_STATE_TTL_S:
            return ""
        return str(state.get("model") or "")[:64]
    except Exception:
        return ""


def resolve_event_model(transcript_path: str = "", session_id: str = "") -> str:
    """Best-effort model attribution for recorded events. Fails open to ''."""
    model = _sniff_transcript_model(transcript_path)
    if model:
        return model
    model = _read_proxy_state_model()
    if model:
        return model
    return os.environ.get("MODEL") or os.environ.get("AGY_MODEL") or ""


def compact_for_injection(prompt: str, agent: str, session_id: str, transcript_path: str = "") -> Tuple[str, Dict[str, Any]]:
    """Compacts a user prompt into its TOCP form for context injection.

    Returns (context_text, meta). context_text is '' when compaction is not
    worthwhile. Savings are recorded as estimated: the compressed form is
    injected alongside the original (no verified replace in host agents)."""
    meta: Dict[str, Any] = {"agent": agent, "compacted": False}
    if not prompt or len(prompt.strip()) < 5:
        return "", meta
    # Host hooks inject this text as *additional* context next to the original
    # prompt, so it is strictly additive and can never save tokens. Only a host
    # that replaces the prompt (TOKENSAFE_TOCP_MODE=replace) may inject; advisory
    # (default) and off return nothing and claim nothing.
    mode = os.environ.get("TOKENSAFE_TOCP_MODE", "advisory").strip().lower()
    if mode in ("off", "disabled", "0", "false", "no"):
        meta["skipped"] = "tocp_off"
        return "", meta
    if mode != "replace":
        meta["skipped"] = "additive_injection"
        return "", meta
    # Lossless ingress staging: a long prompt gets a compact summary plus a
    # recovery handle, so the exact text stays retrievable instead of being
    # irreversibly summarized.
    try:
        from tokensafe.ingress_staging import stage as _stage_ingress

        staged = _stage_ingress(prompt, agent=agent, session_id=session_id)
        if staged:
            meta.update({
                "compacted": True,
                "ingress_staged": True,
                "ingress_hash": staged["hash"],
                "ingress_sections": len(staged["sections"]),
                "original_tokens": staged["original_tokens"],
                "injected_tokens": staged["injected_tokens"],
                "saved_tokens": 0,
                "counterfactual_saved": staged["saved_tokens"],
                "hint_tokens": staged["injected_tokens"],
                "reduction_pct": staged["reduction_pct"],
                "tier": "INGRESS",
            })
            return staged["context_text"], meta
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)
    try:
        from tokensafe.compactor import PromptCompactor
        from tokensafe.tokenizer import count_tokens
        compaction = PromptCompactor.compact(prompt, enable_distill=False)
        hint_text = str(compaction.get("hint_text") or compaction.get("compact_text") or "")
        hint_tokens = int(compaction.get("hint_tokens") or compaction.get("compact_tokens") or 0)
        original_tokens = int(compaction.get("original_tokens") or 0)
        counterfactual = max(0, original_tokens - hint_tokens)
        if not hint_text or counterfactual < 5:
            return "", meta
        tracker = _get_tracker()
        if tracker:
            try:
                tracker.record_event(
                    session_id=session_id or f"hook_{agent}",
                    event_type="PROMPT",
                    original_tokens=original_tokens,
                    optimized_tokens=original_tokens,
                    details={"agent": agent, "mode": "hint", "tier": compaction.get("tier", "REGEX"),
                             "hint_tokens": hint_tokens, "counterfactual_saved": counterfactual,
                             "model": resolve_event_model(transcript_path, session_id)},
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('adapter_core', _ts_exc)
        meta.update({"compacted": True, "hint": True, "hint_tokens": hint_tokens,
                    "counterfactual_saved": counterfactual, "saved_tokens": 0,
                    "reduction_pct": compaction.get("reduction_pct", 0)})
        return f"[TOCP Compressed Intent]: {hint_text}", meta
    except Exception:
        return "", meta


def screen_command(command: str, cwd: str = "") -> Dict[str, Any]:
    """Pure policy screen for a shell command: {decision, kind, reason}.

    No ledger writes and no output side effects, so every dispatch path (Claude
    Code / Cursor / ACP / Antigravity) can call it for scan telemetry and get
    the SAME verdict. kind is the guard flag name, or 'ALLOW' when nothing
    matched."""
    res: Dict[str, Any] = {"decision": "allow", "kind": "ALLOW", "reason": ""}
    if not command or not command.strip():
        return res
    text = command.strip()
    for pat in _SECRET_PATTERNS:
        if re.search(pat, text):
            return {"decision": "deny", "kind": "SECRET",
                    "reason": f"Blocked: command contains a hardcoded secret ({pat[:12]}... pattern)"}
    for pat in _DESTRUCTIVE_PATTERNS:
        if re.search(pat, text):
            return {"decision": "deny", "kind": "DESTRUCTIVE",
                    "reason": "Blocked: irreversible/destructive operation"}
    # Full TokenSafeGuard delegation: the Antigravity path (pre_tool_use.py) runs
    # TokenSafeGuard.inspect_command, and the Claude Code / Cursor adapters must
    # honor the SAME policy suite (GIT_SECRET_STAGING, SQL_INJECTION,
    # INSECURE_CORS, DATA_EXFILTRATION, DESTRUCTIVE_RM flag/target variants, and
    # raw code search with the MCP-tools guidance) instead of a regex subset.
    # Fail-open on import problems, like every adapter guard path.
    try:
        from tokensafe.guard import TokenSafeGuard
        guard_res = TokenSafeGuard.inspect_command(text, cwd=cwd or None)
    except Exception:
        guard_res = None
    if guard_res is not None and getattr(guard_res, "blocked", False):
        return {"decision": "deny", "kind": guard_res.check_name or "GUARD",
                "reason": guard_res.reason}
    for pat in _TLS_BYPASS_PATTERNS:
        if re.search(pat, text):
            return {"decision": "ask", "kind": "TLS_VERIFY_BYPASS",
                    "reason": "Certificate verification disabled — confirm this is intentional"}
    for pat in _INFINITE_PATTERNS:
        if re.search(pat, text):
            return {"decision": "ask", "kind": "INFINITE",
                    "reason": "Command never terminates on its own (follow/streaming) — run it in the background or confirm intent"}
    return res


def guard_command(command: str, agent: str, session_id: str = "", cwd: str = "", transcript_path: str = "") -> Dict[str, Any]:
    """Pre-execution shell guard. Returns:
    {decision: allow|deny|ask, reason, saved_tokens} where saved_tokens is an
    ESTIMATED floor for the blocked call (0 for allowed commands): the output a
    blocked command would have produced is unknowable, so the event records
    max(50, len(cmd)/4) labelled estimated, never measured."""
    result = {"decision": "allow", "reason": "", "saved_tokens": 0}
    if not command or not command.strip():
        return result
    cmd = command.strip()

    screened = screen_command(cmd, cwd=cwd)
    try:
        from tokensafe.guard_telemetry import record_scan
        record_scan(agent, decision=screened["decision"], check=screened.get("kind") or "")
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)
    if screened["decision"] != "allow":
        est = max(50, len(cmd) // 4)  # floor: the blocked output size is unknowable
        tracker = _get_tracker()
        if tracker:
            try:
                tracker.record_event(
                    session_id=session_id or f"hook_{agent}",
                    event_type=f"GUARD_{screened['kind']}",
                    original_tokens=est,
                    optimized_tokens=0,
                    details={"agent": agent, "command": cmd[:120],
                             "estimate_basis": "command_length_floor",
                             "model": resolve_event_model(transcript_path, session_id)},
                    measurement="estimated",
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('adapter_core', _ts_exc)
        result.update({"decision": screened["decision"], "reason": screened["reason"],
                       "saved_tokens": est})
        return result
    pre_pr = guard_pre_pr_command(cmd, agent=agent, session_id=session_id, cwd=cwd)
    if pre_pr is not None:
        return pre_pr
    return result

def guard_pre_pr_command(command: str, agent: str, session_id: str = "", cwd: str = "") -> Optional[Dict[str, Any]]:
    """Pre-PR gatekeeper check on `git push` / `gh pr create` for Team/Enterprise tiers.
    - In `dry_run` mode: never blocks; emits a non-blocking shadow risk advisory.
    - In `enforce` mode: blocks with compact agent fix instructions when deterministic gate fails,
      capped at `max_pre_review_loops` per diff hash to prevent infinite loops.

    The gate reviews the commits being pushed (`for_push=True`), not the dirty
    working tree, and resolves the git toplevel so subdirectory pushes still see
    the whole repository.
    """
    if not command or not re.search(
        r"\b(?:git(?:\s+(?:-[Cc]\s+\S+|--(?:git-dir|work-tree)(?:=|\s+)\S+|--no-pager|-p|--bare))*\s+push"
        r"|gh(?:\s+(?:-R|--repo)(?:=|\s+)\S+)*\s+pr\s+create)\b",
        command,
    ):
        return None
    ws = os.path.abspath(cwd or os.getcwd())
    try:
        from tokensafe.review_policy import check_access, load_config, load_loop_state
        from tokensafe.review_gate import evaluate_review, format_agent_loopback_message
        from tokensafe.review_router import resolve_workspace

        if not check_access().get("allowed"):
            return None
        ws = resolve_workspace(ws)
        wt_cfg = load_config(ws)
        base_override: Optional[Dict[str, Any]] = None
        if not wt_cfg.get("corrupt_policy"):
            from tokensafe.review_github_app import _load_base_policy
            from tokensafe.review_router import _push_base_ref

            base_ref, has_upstream = _push_base_ref(ws, wt_cfg)
            if base_ref and (has_upstream or base_ref != "HEAD"):
                base_policy, _note = _load_base_policy(ws, base_ref)
                if isinstance(base_policy, dict):
                    # Base-ref policy wins over working-tree edits so a push
                    # cannot self-downgrade `enforce` to `dry_run`.
                    base_override = base_policy
        cfg = load_config(ws, config_override=base_override) if base_override is not None else wt_cfg
        prev_state = load_loop_state(ws)
        report = evaluate_review(
            ws,
            run_critic=False,
            source=f"hook_{agent}",
            for_push=True,
            config_override=base_override,
        )
        if cfg.get("mode") == "dry_run":
            return {
                "decision": "allow",
                "reason": (
                    f"[TokenSafe Review Dry-Run] {report.tier.upper()} (score {report.assessment.score}/100, "
                    f"gate={'PASS' if report.gate_passed else 'FAIL'}) — shadow mode, push allowed."
                ),
                "saved_tokens": 0,
            }
        if not report.gate_passed:
            msg = format_agent_loopback_message(report)
            try:
                from tokensafe.review_waivers import active_waiver, security_blocked

                pr_num = 0
                try:
                    pr_num = int(os.environ.get("TOKENSAFE_PR_NUMBER") or 0)
                except (TypeError, ValueError):
                    pr_num = 0
                waiver = None
                if not security_blocked(report.findings):
                    waiver = active_waiver(
                        ws,
                        diff_hash=report.assessment.diff_hash,
                        pr=pr_num,
                    )
            except Exception:
                waiver = None
            if waiver:
                try:
                    from tokensafe.review_store import ReviewStore

                    ReviewStore(
                        os.environ.get("TOKENSAFE_REVIEW_REPO")
                        or os.path.basename(os.path.abspath(ws))
                        or "repo"
                    ).record_pr_event(
                        0,
                        "waiver",
                        {
                            "waiver_id": waiver.get("id"),
                            "reason": waiver.get("reason"),
                            "actor": waiver.get("actor"),
                            "diff_hash": report.assessment.diff_hash,
                            "agent": agent,
                        },
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('adapter_core', _ts_exc)
                return {
                    "decision": "allow",
                    "reason": (
                        f"[TokenSafe Review Gate] waived (id={waiver.get('id')}) by "
                        f"{waiver.get('actor') or 'operator'}: {waiver.get('reason')}. "
                        f"Security blockers are never waived."
                    ),
                    "saved_tokens": 0,
                }
            same_diff = prev_state.get("diff_hash") == report.assessment.diff_hash
            prior_loops = int(prev_state.get("loop_count") or 0) if same_diff else 0
            if prior_loops >= report.max_loops:
                return {
                    "decision": "ask",
                    "reason": f"{msg}\n(Auto-loop limit {report.max_loops} reached — confirm override if intentional.)",
                    "saved_tokens": 0,
                }
            return {"decision": "deny", "reason": msg, "saved_tokens": 0}
        return {
            "decision": "allow",
            "reason": f"[TokenSafe Review Gate] {report.tier.upper()} (score {report.assessment.score}/100) — gate passed.",
            "saved_tokens": 0,
        }
    except Exception as exc:
        # An internal failure must not silently disable an enforce-mode gate.
        # Ask (not deny) so a human can confirm; the explicit escape hatch keeps
        # CI-less/broken checkouts usable.
        raw_escape = (os.environ.get("TOKENSAFE_REVIEW_FAIL_OPEN") or "").strip().lower()
        if raw_escape in ("1", "true", "yes", "on"):
            return None
        try:
            from tokensafe.review_policy import load_config

            if load_config(ws).get("mode") != "enforce":
                return None
        except Exception:
            return None
        return {
            "decision": "ask",
            "reason": (
                f"[TokenSafe Review Gate] internal error in enforce mode: {exc}. "
                "Confirm to override, or set TOKENSAFE_REVIEW_FAIL_OPEN=1 to disable fail-closed behavior."
            ),
            "saved_tokens": 0,
        }


# Counterfactual for a blocked junk read. The read never ran, so the figure is
# always labelled estimated: bytes/4 of the real file when it can be stat'ed,
# capped at what one host Read returns (Claude Code truncates a single Read at
# ~25k tokens), else the historic 4,000-token lockfile floor.
_JUNK_READ_FALLBACK_TOKENS = 4000
_JUNK_READ_CAP_TOKENS = 25_000


def _junk_read_counterfactual(file_path: str, cwd: str = "") -> Tuple[int, str]:
    """Returns (tokens, basis) for a blocked junk read: basis is
    'file_size_bytes/4' when the file exists, else 'constant_floor'."""
    try:
        path = os.path.expanduser(file_path)
        if not os.path.isabs(path) and cwd:
            path = os.path.join(cwd, path)
        if os.path.isfile(path):
            return min(_JUNK_READ_CAP_TOKENS, os.path.getsize(path) // 4), "file_size_bytes/4"
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)
    return _JUNK_READ_FALLBACK_TOKENS, "constant_floor"


_READ_DEDUPE_MAX_ENTRIES = 256
_READ_DEDUPE_TTL_S = 24 * 3600
_READ_DEDUPE_MIN_BYTES = 300
_READ_DEDUPE_MAX_BYTES = 2_000_000

def _read_dedupe_enabled() -> bool:
    return os.environ.get("TOKENSAFE_READ_DEDUPE", "1").strip().lower() not in ("0", "false", "no", "off")

def _read_dedupe_state_path() -> str:
    from tokensafe.paths import resolve_data_dir
    return os.path.join(resolve_data_dir(), "read_dedupe.json")

def _load_read_dedupe_state() -> Dict[str, Any]:
    try:
        with open(_read_dedupe_state_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _save_read_dedupe_state(state: Dict[str, Any]) -> None:
    try:
        import tempfile
        now = time.time()
        live = {
            k: v for k, v in state.items()
            if isinstance(v, dict) and (now - float(v.get("ts") or 0)) < _READ_DEDUPE_TTL_S
        }
        if len(live) > _READ_DEDUPE_MAX_ENTRIES:
            ordered = sorted(live.items(), key=lambda kv: float(kv[1].get("ts") or 0), reverse=True)[:_READ_DEDUPE_MAX_ENTRIES]
            live = dict(ordered)
        target = _read_dedupe_state_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".read_dedupe_", dir=os.path.dirname(target))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(live, fh)
            os.replace(tmp, target)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)

def _normalize_read_range(tool_input: Optional[Dict[str, Any]], offset: Any = None, limit: Any = None) -> Tuple[str, Optional[int], Optional[int], str]:
    ti = tool_input if isinstance(tool_input, dict) else {}
    raw_off = offset if offset is not None else ti.get("offset")
    raw_lim = limit if limit is not None else ti.get("limit")
    if raw_off is not None or raw_lim is not None:
        try:
            off_v = int(raw_off) if raw_off is not None else None
        except (TypeError, ValueError):
            off_v = None
        try:
            lim_v = int(raw_lim) if raw_lim is not None else None
        except (TypeError, ValueError):
            lim_v = None
        return f"O:{off_v}:{lim_v}", off_v, lim_v, f"offset={off_v}, limit={lim_v}"
    s_line = ti.get("start_line") if ti.get("start_line") is not None else ti.get("StartLine")
    e_line = ti.get("end_line") if ti.get("end_line") is not None else ti.get("EndLine")
    if s_line is not None or e_line is not None:
        try:
            s_v = int(s_line) if s_line is not None else None
        except (TypeError, ValueError):
            s_v = None
        try:
            e_v = int(e_line) if e_line is not None else None
        except (TypeError, ValueError):
            e_v = None
        return f"L:{s_v}:{e_v}", s_v, e_v, f"lines {s_v or 1}-{e_v or 'EOF'}"
    return "full", None, None, "full file"

def _slice_text_for_range(real_path: str, range_key: str, bound_a: Optional[int], bound_b: Optional[int]) -> str:
    try:
        with open(real_path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read(_READ_DEDUPE_MAX_BYTES + 1)
    except OSError:
        return ""
    if len(raw) > _READ_DEDUPE_MAX_BYTES:
        return ""
    if range_key == "full":
        return raw
    lines = raw.splitlines(keepends=True)
    if range_key.startswith("O:"):
        start_idx = max(0, (bound_a - 1) if bound_a and bound_a > 0 else 0)
        end_idx = (start_idx + bound_b) if (bound_b is not None and bound_b >= 0) else len(lines)
        return "".join(lines[start_idx:end_idx])
    start_idx = max(0, (bound_a - 1) if bound_a and bound_a > 0 else 0)
    end_idx = bound_b if (bound_b is not None and bound_b >= 0) else len(lines)
    return "".join(lines[start_idx:end_idx])

def record_read_seen(
    file_path: str,
    agent: str = "zcode",
    session_id: str = "",
    cwd: str = "",
    tool_input: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Persist an exact-range read snapshot so repeat Reads can point to expand_ref."""
    if not file_path or not _read_dedupe_enabled():
        return None
    try:
        abs_path = os.path.abspath(os.path.join(cwd, file_path) if (cwd and not os.path.isabs(file_path)) else file_path)
        if not os.path.isfile(abs_path):
            return None
        real_path = os.path.realpath(abs_path)
        st = os.stat(real_path)
        if st.st_size < _READ_DEDUPE_MIN_BYTES or st.st_size > _READ_DEDUPE_MAX_BYTES:
            return None
        range_key, bound_a, bound_b, _label = _normalize_read_range(tool_input)
        slice_text = _slice_text_for_range(real_path, range_key, bound_a, bound_b)
        if not slice_text:
            return None
        from tokensafe.stash import stash_block
        hash8, _marker = stash_block(slice_text, source="read_dedupe")
        if not hash8:
            return None
        sess = session_id or f"hook_{agent}"
        dedupe_key = f"{sess}::{real_path}::{range_key}"
        state = _load_read_dedupe_state()
        state[dedupe_key] = {
            "sig": [int(st.st_mtime_ns), int(st.st_size)],
            "hash": hash8,
            "tokens": max(1, count_tokens(slice_text)),
            "ts": time.time(),
        }
        _save_read_dedupe_state(state)
        return hash8
    except Exception:
        return None


def check_and_record_read_dedupe(
    session_id: str,
    real_path: str,
    range_key: str,
    mtime_ns: int,
    size: int,
    *,
    tokens: int = 0,
    checkpoint_epoch: int = 0,
) -> Tuple[bool, int]:
    """Check and record an unchanged slice/skeleton read for a session.

    Returns ``(is_hit, cached_tokens)``. Invalidates automatically when
    ``sig`` ([mtime_ns, size]) or ``checkpoint_epoch`` changes.
    """
    if not session_id or not real_path or not _read_dedupe_enabled():
        return False, 0
    try:
        dedupe_key = f"{session_id}::{real_path}::{range_key}"
        state = _load_read_dedupe_state()
        entry = state.get(dedupe_key)
        sig = [int(mtime_ns), int(size)]
        if (
            isinstance(entry, dict)
            and entry.get("sig") == sig
            and int(entry.get("checkpoint_epoch") or 0) == int(checkpoint_epoch)
        ):
            cached_tok = int(entry.get("tokens") or tokens or 0)
            entry["hits"] = int(entry.get("hits") or 1) + 1
            entry["ts"] = time.time()
            if tokens > 0 and not entry.get("tokens"):
                entry["tokens"] = int(tokens)
            state[dedupe_key] = entry
            _save_read_dedupe_state(state)
            return True, cached_tok
        state[dedupe_key] = {
            "sig": sig,
            "checkpoint_epoch": int(checkpoint_epoch),
            "hits": 1,
            "tokens": int(tokens or max(1, size // 4)),
            "ts": time.time(),
        }
        _save_read_dedupe_state(state)
        return False, 0
    except Exception:
        return False, 0

def record_native_read(
    file_path: str,
    agent: str,
    session_id: str = "",
    cwd: str = "",
    tool_input: Optional[Dict[str, Any]] = None,
    offset: Any = None,
    limit: Any = None,
) -> None:
    """Persist a native Read that the hook allowed, so a later repeat can point at it.

    Kept apart from guard_read so the PreToolUse caller can run the repeat
    enforcement first: recording before read_verdict made every first native
    Read of a large file look like a repeat and be denied.
    """
    if not file_path or not _read_dedupe_enabled():
        return
    try:
        abs_path = os.path.abspath(os.path.join(cwd, file_path) if (cwd and not os.path.isabs(file_path)) else file_path)
        if not os.path.isfile(abs_path):
            return
        real_path = os.path.realpath(abs_path)
        st = os.stat(real_path)
        if not (_READ_DEDUPE_MIN_BYTES <= st.st_size <= _READ_DEDUPE_MAX_BYTES):
            return
        ti_eff = dict(tool_input) if isinstance(tool_input, dict) else {}
        if offset is not None and "offset" not in ti_eff:
            ti_eff["offset"] = offset
        if limit is not None and "limit" not in ti_eff:
            ti_eff["limit"] = limit
        sess = session_id or f"hook_{agent}"
        record_read_seen(real_path, agent=agent, session_id=sess, cwd=cwd, tool_input=ti_eff)
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)

def guard_read(
    file_path: str,
    agent: str,
    session_id: str = "",
    transcript_path: str = "",
    cwd: str = "",
    offset: Any = None,
    limit: Any = None,
    tool_input: Optional[Dict[str, Any]] = None,
    record: bool = True,
) -> Dict[str, Any]:
    """Pre-read guard: denies lockfiles/bundles/dist junk and exact repeat Reads."""
    result = {"decision": "allow", "reason": "", "saved_tokens": 0}
    if not file_path:
        return result
    from tokensafe.binary_files import is_image_file
    if is_image_file(file_path):
        # An image is a vision read, not text: the dist/ junk rule stops minified
        # bundles and lockfiles from being read as prose, and its advice
        # ("scoped_search or grep a symbol") is meaningless for a PNG.
        return result
    normalized = os.path.normpath(file_path).replace("\\", "/")
    _cand_paths = [file_path.replace("\\", "/"), normalized]
    try:
        _abs_check = os.path.abspath(os.path.join(cwd, file_path) if (cwd and not os.path.isabs(file_path)) else file_path)
        if os.path.exists(_abs_check):
            _cand_paths.append(os.path.realpath(_abs_check).replace("\\", "/"))
    except OSError:
        pass
    for pat in _JUNK_READ_PATTERNS:
        if any(re.search(pat, cp) for cp in _cand_paths):
            est, basis = _junk_read_counterfactual(file_path, cwd)
            tracker = _get_tracker()
            if tracker:
                try:
                    tracker.record_event(
                        session_id=session_id or f"hook_{agent}",
                        event_type="GUARD_JUNK_READ",
                        original_tokens=est,
                        optimized_tokens=0,
                        details={"agent": agent, "file": os.path.basename(normalized),
                                 "estimate_basis": basis,
                                 "model": resolve_event_model(transcript_path, session_id)},
                        measurement="estimated",
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('adapter_core', _ts_exc)
            size_hint = f"~{est / 1000:.1f}k tokens" if est >= 1000 else f"~{est} tokens"
            result.update({
                "decision": "deny",
                "reason": f"TokenSafe: '{os.path.basename(normalized)}' is machine-generated bulk "
                          f"({size_hint}). Inspect it via 'tokensafe:scoped_search' or grep a symbol instead.",
                "saved_tokens": est,
            })
            return result
    if _read_dedupe_enabled():
        try:
            abs_path = os.path.abspath(os.path.join(cwd, file_path) if (cwd and not os.path.isabs(file_path)) else file_path)
            if os.path.isfile(abs_path):
                real_path = os.path.realpath(abs_path)
                st = os.stat(real_path)
                if _READ_DEDUPE_MIN_BYTES <= st.st_size <= _READ_DEDUPE_MAX_BYTES:
                    range_key, bound_a, bound_b, range_label = _normalize_read_range(tool_input, offset, limit)
                    sess = session_id or f"hook_{agent}"
                    dedupe_key = f"{sess}::{real_path}::{range_key}"
                    state = _load_read_dedupe_state()
                    prev = state.get(dedupe_key)
                    sig = [int(st.st_mtime_ns), int(st.st_size)]
                    if isinstance(prev, dict) and prev.get("sig") == sig and prev.get("hash"):
                        est = max(50, int(prev.get("tokens") or 200))
                        hash8 = str(prev["hash"])
                        tracker = _get_tracker()
                        if tracker:
                            try:
                                tracker.record_event(
                                    session_id=sess,
                                    event_type="READ_DEDUPE",
                                    original_tokens=est,
                                    optimized_tokens=0,
                                    details={
                                        "agent": agent,
                                        "file": os.path.basename(real_path),
                                        "range": range_key,
                                        "hash": hash8,
                                        "model": resolve_event_model(transcript_path, session_id),
                                    },
                                    measurement="estimated",
                                )
                            except Exception as _ts_exc:
                                _ts_record_swallowed('adapter_core', _ts_exc)
                        result.update({
                            "decision": "deny",
                            "reason": (
                                f"TokenSafe: exact repeat read of '{os.path.basename(real_path)}' "
                                f"({range_label}, ~{est:,} tokens) unchanged on disk — reuse prior context "
                                f"or restore via expand_ref #{hash8} "
                                f"(run_helper(action='expand', hash='{hash8}'))."
                            ),
                            "saved_tokens": est,
                            "hash": hash8,
                        })
                        return result
                    if record:
                        record_native_read(
                            file_path, agent, session_id, cwd=cwd, tool_input=tool_input,
                            offset=offset, limit=limit,
                        )
        except Exception as _ts_exc:
            _ts_record_swallowed('adapter_core', _ts_exc)
    return result


def extract_write_content(tool_name: str, tool_input: Dict[str, Any]) -> str:
    """Collects the text an Edit-family tool would put on disk: Write content
    variants, Edit new_string, MultiEdit edits[].new_string, Antigravity
    CodeContent / ReplacementContent / ReplacementChunks[]. Empty when the
    payload carries no writable text."""
    if not isinstance(tool_input, dict):
        return ""
    edits = next((tool_input[k] for k in ("edits", "Edits", "ReplacementChunks") if isinstance(tool_input.get(k), list)), None)
    if isinstance(edits, list) and (tool_name == "MultiEdit" or edits):
        parts = []
        for e in edits:
            if not isinstance(e, dict):
                continue
            for ek in ("new_string", "NewString", "new_str", "new_text", "replacement", "Replacement", "ReplacementContent", "new_content"):
                if e.get(ek):
                    parts.append(str(e[ek]))
                    break
        if parts or tool_name == "MultiEdit":
            return "\n".join(parts)
    for key in ("new_string", "NewString", "new_str", "new_text", "replacement", "Replacement", "ReplacementContent", "new_content",
                "content", "Content", "CodeContent", "file_text"):
        if tool_input.get(key):
            return str(tool_input.get(key))
    return ""


def guard_file_content(file_path: str, content: str, agent: str = "", session_id: str = "", transcript_path: str = "") -> Dict[str, Any]:
    """Pre-write SECURITY guard shared by every agent hook: runs
    TokenSafeGuard.inspect_file_write (SECRET_FALLBACK, TLS_VERIFY_BYPASS,
    SQL_INJECTION, INSECURE_CORS) on the payload about to hit disk. Previously
    only the Antigravity path enforced this; Claude Code / ZCode / Cursor /
    Kimi native Write/Edit bypassed the check entirely. Same deny/ask/allow
    result shape as guard_command/guard_write. Fail-open like every adapter
    guard path."""
    result = {"decision": "allow", "reason": "", "saved_tokens": 0}
    if not content or not isinstance(content, str):
        return result
    try:
        from tokensafe.guard import TokenSafeGuard
        guard_res = TokenSafeGuard.inspect_file_write(file_path or "", content)
    except Exception:
        return result
    if guard_res.blocked:
        est = max(1, count_tokens(content))
        tracker = _get_tracker()
        if tracker:
            try:
                tracker.record_event(
                    session_id=session_id or f"hook_{agent}",
                    event_type=f"GUARD_{guard_res.check_name}",
                    original_tokens=est,
                    optimized_tokens=0,
                    details={"agent": agent, "tool": "write",
                             "target_file": os.path.basename(file_path) if file_path else "unknown",
                             "reason": guard_res.reason,
                             "model": resolve_event_model(transcript_path, session_id)},
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('adapter_core', _ts_exc)
        result.update({
            "decision": "deny",
            "reason": f"🛡️ TokenSafe Guard: {guard_res.reason}",
            "saved_tokens": est,
        })
    return result


def guard_write(file_path: str, content: str, append: bool = False, agent: str = "", session_id: str = "", transcript_path: str = "") -> Dict[str, Any]:
    """Meters a full-file Write over an existing file (v3.0.0 guard, v5.8.0 policy).

    The content is already generated when this hook runs, so by default the
    write is allowed and recorded as OUTPUT_GUARD with zero savings;
    `details.overspend_tokens` is the output a surgical edit of the same
    change would have left out. TOKENSAFE_OUTPUT_GUARD=enforce restores the v3
    steering: small delta vs the current file (<25% of lines AND <80 lines)
    -> ask, wholesale overwrite of a >=40-line file -> deny. Saved tokens are
    0 in every mode: the write was billed before the hook ran."""
    result = {"decision": "allow", "reason": "", "saved_tokens": 0, "overspend_tokens": 0, "content_tokens": 0}
    if not file_path or append or not isinstance(content, str) or not content:
        return result
    mode = output_guard_mode()
    if mode == "off":
        return result
    path = file_path.replace("\\", "/")
    if not os.path.isfile(path):
        return result
    try:
        if os.path.getsize(path) > 500_000:
            return result
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            existing_text = f.read()
    except Exception:
        return result
    existing_lines = existing_text.splitlines()
    if len(existing_lines) < 40:
        return result

    content_tokens = max(1, count_tokens(content))
    delta_lines, surgical_edit_tokens = _changed_lines_tokens(existing_text, content)
    # Output a surgical edit of the same change would have left out. A genuine
    # rewrite (most lines change) meters ~0: an edit would have cost more.
    overspend_tokens = max(0, content_tokens - surgical_edit_tokens)
    tracker = _get_tracker()

    def _emit(decision: str, reason: str) -> Dict[str, Any]:
        if tracker:
            try:
                tracker.record_event(
                    session_id=session_id or f"hook_{agent}",
                    event_type="OUTPUT_GUARD",
                    original_tokens=content_tokens,
                    # Generated before this hook ran: saved 0, the cost is in `details`.
                    optimized_tokens=content_tokens,
                    details={
                        "agent": agent,
                        "target_file": os.path.basename(path),
                        "existing_lines": len(existing_lines),
                        "delta_lines": delta_lines,
                        "surgical_edit_tokens": surgical_edit_tokens,
                        "overspend_tokens": overspend_tokens,
                        "decision": decision,
                        "mode": mode,
                        "model": resolve_event_model(transcript_path, session_id),
                    },
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('adapter_core', _ts_exc)
        return {"decision": decision, "reason": reason, "saved_tokens": 0, "overspend_tokens": overspend_tokens, "content_tokens": content_tokens}

    if mode != "enforce":
        return _emit("allow", "")
    if delta_lines < max(1, int(len(existing_lines) * 0.25)) and delta_lines < 80:
        return _emit(
            "ask",
            f"TokenSafe Output Guard: '{os.path.basename(path)}' already exists ({len(existing_lines)} lines) "
            f"and your Write is only a ~{delta_lines}-line delta. Use 'edit_file'/Edit with the exact old block "
            f"instead — wholesale rewrite burns expensive output tokens (~{content_tokens} vs ~{surgical_edit_tokens}).",
        )
    return _emit(
        "deny",
        f"TokenSafe Output Guard: '{os.path.basename(path)}' already exists with {len(existing_lines)} lines. "
        f"Wholesale rewriting via write_file burns expensive output tokens. "
        f"Please use 'edit_file' (surgical Edit) with Target and Replacement blocks instead.",
    )


def output_guard_mode() -> str:
    """TOKENSAFE_OUTPUT_GUARD policy (v5.8.0).

    A PreToolUse hook runs after the content was generated and billed, so
    blocking a write cannot save those output tokens; it only buys a retry.
    - measure (default): every write goes through and OUTPUT_GUARD meters what
      a surgical edit of the same change would have left out.
    - enforce: the v3 policy (small delta asks, wholesale overwrite denies).
    - off: neither blocks nor meters.
    """
    mode = (os.environ.get("TOKENSAFE_OUTPUT_GUARD") or "measure").strip().lower()
    if mode in ("0", "false", "no", "off"):
        return "off"
    return mode if mode in ("measure", "enforce") else "measure"


def _changed_lines_tokens(old_text: str, new_text: str) -> Tuple[int, int]:
    """(changed line count, tokens of the changed lines) between two texts."""
    import difflib
    changed: List[str] = []
    for ln in difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), lineterm="", n=0):
        if ln[:1] in ("+", "-") and ln[:3] not in ("+++", "---"):
            changed.append(ln[1:])
    return len(changed), (count_tokens("\n".join(changed)) if changed else 0)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _edit_replacements(tool_input: Dict[str, Any]) -> List[str]:
    """Collects the replacement text of Edit-like payloads (Edit/MultiEdit/
    apply_edits/apply_patch-normalized shapes)."""
    # `Replacement` / `ReplacementContent` are Antigravity keys; without them its edits were never metered.
    keys = ("new_string", "new_text", "replacement", "new_content", "content", "Content", "Replacement", "ReplacementContent")
    reps: List[str] = []

    def _take(obj: Dict[str, Any]) -> None:
        for key in keys:
            val = obj.get(key)
            if isinstance(val, str) and val:
                reps.append(val)
                return

    _take(tool_input)
    items = tool_input.get("edits") if isinstance(tool_input.get("edits"), list) else tool_input.get("Edits")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                _take(item)
    return reps


def _edit_originals(tool_input: Dict[str, Any]) -> List[str]:
    """Collects the old text of Edit-like payloads, in `_edit_replacements` order."""
    keys = ("old_string", "old_text", "target", "Target", "TargetContent", "original", "OldString")
    olds: List[str] = []

    def _take(obj: Dict[str, Any]) -> None:
        for key in keys:
            val = obj.get(key)
            if isinstance(val, str) and val:
                olds.append(val)
                return

    _take(tool_input)
    items = tool_input.get("edits") if isinstance(tool_input.get("edits"), list) else tool_input.get("Edits")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                _take(item)
    return olds


def guard_edit_rewrite(
    file_path: str,
    tool_input: Dict[str, Any],
    agent: str = "",
    session_id: str = "",
    transcript_path: str = "",
) -> Dict[str, Any]:
    """Edit-path twin of guard_write: an Edit that re-emits most of an existing
    file cost the same output tokens as a wholesale Write — before this hook
    ran. Under the default TOKENSAFE_OUTPUT_GUARD=measure it is allowed and the
    re-emitted mass is metered as overspend; `enforce` asks instead.
    Kill switch: TOKENSAFE_EDIT_REWRITE_GUARD=0."""
    result = {"decision": "allow", "reason": "", "saved_tokens": 0}
    if os.environ.get("TOKENSAFE_EDIT_REWRITE_GUARD", "1").strip().lower() in ("0", "false", "no"):
        return result
    if not file_path or not os.path.isfile(file_path):
        return result
    replacements = _edit_replacements(tool_input)
    if not replacements:
        return result
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            existing_text = f.read()
    except Exception:
        return result
    existing_lines = existing_text.splitlines()
    if len(existing_lines) < _env_int("TOKENSAFE_EDIT_REWRITE_MIN_LINES", 40):
        return result

    replacement = "\n".join(replacements)
    replacement_tokens = max(1, count_tokens(replacement))
    originals = _edit_originals(tool_input)
    original_tokens = sum(count_tokens(o) for o in originals) if originals else 0
    file_tokens = max(1, count_tokens(existing_text))
    ratio = replacement_tokens / file_tokens
    abs_threshold = _env_int("TOKENSAFE_EDIT_REWRITE_ABS_TOKENS", 2500)
    if ratio < float(os.environ.get("TOKENSAFE_EDIT_REWRITE_RATIO", "0.6")) and (replacement_tokens + original_tokens) < abs_threshold:
        return result

    mode = output_guard_mode()
    if mode == "off":
        return result
    # What hunks carrying only the changed lines would have cost to emit. The
    # old text is not always in the payload; then the overspend is unknown.
    overspend_tokens: Optional[int] = None
    if len(originals) == len(replacements):
        surgical_edit_tokens = sum(
            _changed_lines_tokens(old, new)[1] for old, new in zip(originals, replacements)
        )
        overspend_tokens = max(0, replacement_tokens - surgical_edit_tokens)
    tracker = _get_tracker()

    def _emit(decision: str, reason: str) -> Dict[str, Any]:
        if tracker:
            try:
                tracker.record_event(
                    session_id=session_id or f"hook_{agent}",
                    event_type="OUTPUT_GUARD",
                    # Generated before this hook ran: saved 0, the cost is in `details`.
                    original_tokens=replacement_tokens,
                    optimized_tokens=replacement_tokens,
                    details={
                        "agent": agent,
                        "target_file": os.path.basename(file_path),
                        "existing_lines": len(existing_lines),
                        "ratio": round(ratio, 2),
                        "overspend_tokens": overspend_tokens,
                        "decision": "ask_edit_rewrite" if decision == "ask" else decision,
                        "mode": mode,
                        "model": resolve_event_model(transcript_path, session_id),
                    },
                )
            except Exception as _ts_exc:
                _ts_record_swallowed('adapter_core', _ts_exc)
        return {"decision": decision, "reason": reason, "saved_tokens": 0}

    if mode != "enforce":
        return _emit("allow", "")
    return _emit(
        "ask",
        f"TokenSafe Output Guard: this Edit emits ~{replacement_tokens} tokens (~{ratio:.0%} of '{os.path.basename(file_path)}'). "
        f"Prefer tokensafe:edit_file with start_line/end_line (omits target text) or narrow hunks.",
    )


def guard_batch_payload(
    tool_input: Dict[str, Any],
    agent: str = "",
    session_id: str = "",
    transcript_path: str = "",
) -> Dict[str, Any]:
    """PreToolUse cap for apply_edits/apply_patch payloads (defense in depth:
    batch_editor enforces the same limits at execution time)."""
    result = {"decision": "allow", "reason": ""}
    max_chars = _env_int("TOKENSAFE_MAX_BATCH_CHARS", 600_000)
    max_replacement = _env_int("TOKENSAFE_MAX_REPLACEMENT_CHARS", 200_000)
    max_hunks = _env_int("TOKENSAFE_MAX_HUNKS_PER_FILE", 200)

    patch = tool_input.get("patch") or tool_input.get("input")
    if isinstance(patch, str) and len(patch) > max_chars:
        return {"decision": "deny", "reason": f"TokenSafe Output Guard: patch payload is {len(patch):,} chars (cap {max_chars:,})."}

    items = tool_input.get("edits")
    if not isinstance(items, list):
        return result
    total = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "?")
        create = item.get("create")
        if isinstance(create, str):
            if len(create) > max_replacement:
                return {"decision": "deny", "reason": f"TokenSafe Output Guard: 'create' for {path} is {len(create):,} chars (cap {max_replacement:,})."}
            total += len(create)
        hunks = item.get("hunks")
        if isinstance(hunks, list):
            if len(hunks) > max_hunks:
                return {"decision": "deny", "reason": f"TokenSafe Output Guard: {len(hunks)} hunks for {path} (cap {max_hunks})."}
            for hunk in hunks:
                if isinstance(hunk, dict):
                    total += len(str(hunk.get("target") or "")) + len(str(hunk.get("replacement") or ""))
        if total > max_chars:
            return {"decision": "deny", "reason": f"TokenSafe Output Guard: batch payload exceeds {max_chars:,} chars."}
    return result


def canonical_tool_name(name: str) -> str:
    """Maps agent-specific tool names onto canonical categories."""
    t = (name or "").strip()
    if t in ("Bash", "Shell", "bash", "run_command", "ExecuteCommand", "terminal"):
        return "bash"
    if t in ("Write", "write_file", "write_to_file", "create_file"):
        return "write"
    if t in ("Edit", "MultiEdit", "edit_file", "replace_file_content"):
        return "edit"
    if t in ("Read", "read_file", "view_file", "view_file_outline"):
        return "read"
    if t.lower() in (
        "apply_edits", "tokensafe:apply_edits", "mcp__tokensafe__apply_edits",
        "apply_patch", "applypatch",
        "tokensafe:edit_file", "mcp__tokensafe__edit_file",
        "delete_range", "tokensafe:delete_range", "mcp__tokensafe__delete_range",
        "move_range", "tokensafe:move_range", "mcp__tokensafe__move_range",
        "rename_symbol", "tokensafe:rename_symbol", "mcp__tokensafe__rename_symbol",
    ):
        return "batch_edit"
    if t.lower() in ("multi_replace_file_content", "multi_file_edit"):
        return "batch_edit"
    if t.lower() in ("grep_search", "grep", "search_codebase", "codebase_search"):
        return "search"
    if t.lower() == "find_by_name":
        return "find"
    if t.lower() == "list_dir":
        return "list"
    mcp_tool = normalize_mcp_tool(t)
    if mcp_tool:
        return f"mcp:{mcp_tool}"
    return t.lower()


def _extract_path(tool_input: Dict[str, Any]) -> str:
    for key in ("file_path", "Path", "path", "FilePath", "TargetFile", "notebook_path"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


_NUDGE_GC_AGE_SEC = 7 * 86400

# Hosts whose PreToolUse schema documents additionalContext, so an edit-time nudge
# can be delivered without a permissionDecision. ZCode/Kimi keep read-only nudges.
_OUMV_EDIT_NUDGE_AGENTS = ("claude_code", "claude")


def _oumv_edit_nudge_enabled() -> bool:
    """Default-on, opt-out in the FileState style: TOKENSAFE_OUMV_EDIT_NUDGE=0."""
    return os.environ.get("TOKENSAFE_OUMV_EDIT_NUDGE", "").strip().lower() not in ("0", "false", "no", "off")


def _gc_oumv_markers(data_dir: str) -> None:
    """Drops one-shot OUMV markers older than a week: one accrues per session forever."""
    try:
        now = time.time()
        for name in os.listdir(data_dir):
            if not name.startswith((".oumv_nudge_", ".oumv_used_")):
                continue
            marker_path = os.path.join(data_dir, name)
            try:
                if now - os.path.getmtime(marker_path) > _NUDGE_GC_AGE_SEC:
                    os.unlink(marker_path)
            except OSError:
                pass
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)


def get_oumv_read_edit_advisory(workspace_dir: str, file_path: str, session_id: str = "") -> Optional[str]:
    """One-shot per-session advisory when reading/editing files inside an OUMV-supported stack
    (React+Vite, Vue, Solid, Go, FastAPI, Express/Fastify, Next.js, Elysia on Bun, ASP.NET Core) without having called `tokensafe:oumv` recently.

    Returns None immediately for unsupported stacks in mixed monorepos (e.g. backend/node),
    when OUMV was already used in this workspace, or if already nudged in this session.
    """
    if not file_path:
        return None
    try:
        from tokensafe.paths import get_active_workspace, resolve_data_dir
        from tokensafe.retrofit import is_path_in_supported_oumv_scope
        from tokensafe.oumv_gateway import OUMVGateway
        import hashlib

        ws = workspace_dir or get_active_workspace()
        if not ws or not os.path.isdir(ws):
            return None
        # Cheap marker first: resolving the owning stack walks every manifest in
        # the monorepo, and this runs on every read/write hook.
        if OUMVGateway.was_recently_used(ws):
            return None
        pkg = is_path_in_supported_oumv_scope(ws, file_path, use_cache=True)
        if not pkg:
            return None

        sess_key = hashlib.sha256(f"{session_id or 'default'}:{os.path.realpath(ws)}".encode("utf-8")).hexdigest()[:16]
        data_dir = resolve_data_dir()
        marker = os.path.join(data_dir, f".oumv_nudge_{sess_key}")
        auto = os.environ.get("TOKENSAFE_OUMV_AUTO", "").strip().lower() in ("1", "true", "yes")
        if os.path.isfile(marker) and not auto:
            return None
        os.makedirs(data_dir, exist_ok=True)
        _gc_oumv_markers(data_dir)
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(time.time()))

        live_ports = OUMVGateway.get_live_ports(ws)
        if live_ports:
            return (
                f"[TokenSafe OUMV]: Live {pkg.get('provider')}/{pkg.get('framework')} OUMV runtime is active (port {live_ports[0]}). "
                f"Use the oumv tool (action='observe'|'understand') for live DOM/state/causality instead of manual file crawling."
            )
        vite_tip = "; run 'tokensafe dev' for zero-footprint live Vite RPC" if pkg.get("vite") else ""
        return (
            f"[TokenSafe OUMV]: '{os.path.basename(file_path)}' belongs to an OUMV-supported {pkg.get('provider')}/{pkg.get('framework')} stack. "
            f"Use the oumv tool (action='brief' for the skeleton + call sites; action='understand', query='impact' "
            f"for who depends on it) before editing (works statically offline{vite_tip})."
        )
    except Exception:
        return None


def _transcript_already_smart_read(transcript_path: str, file_path: str, cwd: str = "") -> bool:
    """True when the session transcript already called smart_read_file on file_path."""
    if not transcript_path or not file_path or not os.path.isfile(transcript_path):
        return False
    try:
        from tokensafe.protocol_enforcement import normalize_mcp_tool

        abs_target = os.path.abspath(os.path.join(cwd, file_path) if (cwd and not os.path.isabs(file_path)) else file_path)
        target_real = os.path.realpath(abs_target)
        # Bound tail read so multi-MB transcripts stay fast on PreToolUse.
        max_bytes = 2 * 1024 * 1024
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard partial line
            raw = fh.read().decode("utf-8", errors="ignore")
        for line in raw.splitlines():
            if "smart_read_file" not in line:
                continue
            try:
                entry = json.loads(line)
            except Exception as _ts_exc:
                _ts_record_swallowed('adapter_core', _ts_exc)
                continue
            msg = entry.get("message") if isinstance(entry, dict) else None
            content = (msg.get("content") if isinstance(msg, dict) else None) or (
                entry.get("content") if isinstance(entry, dict) else None
            )
            if not isinstance(content, list):
                continue
            for blk in content:
                if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                    continue
                if normalize_mcp_tool(str(blk.get("name") or "")) != "smart_read_file":
                    continue
                inp = blk.get("input")
                if not isinstance(inp, dict):
                    continue
                candidates: List[str] = []
                for k in ("path", "file_path", "Path", "FilePath"):
                    val = inp.get(k)
                    if isinstance(val, str) and val.strip():
                        candidates.append(val.strip())
                targets = inp.get("targets")
                if isinstance(targets, list):
                    for t in targets:
                        if isinstance(t, dict) and isinstance(t.get("path"), str):
                            candidates.append(t["path"].strip())
                for cand in candidates:
                    cand_abs = os.path.abspath(os.path.join(cwd, cand) if (cwd and not os.path.isabs(cand)) else cand)
                    if os.path.realpath(cand_abs) == target_real:
                        return True
    except Exception:
        return False
    return False


def _smart_read_reread_advisory(file_path: str, transcript_path: str, cwd: str = "") -> Optional[str]:
    """Advisory when native Read targets a file already fetched via smart_read_file."""
    if not file_path or not transcript_path:
        return None
    if not _transcript_already_smart_read(transcript_path, file_path, cwd=cwd):
        return None
    return (
        f"[TokenSafe] '{os.path.basename(file_path)}' was already read via tokensafe:smart_read_file "
        f"in this session — reuse that slice or call tokensafe:smart_read_file(path='{file_path}', symbol=...) "
        f"instead of re-reading with native Read."
    )


def _advisory_dedupe_state_path() -> str:
    from tokensafe.paths import resolve_data_dir
    return os.path.join(resolve_data_dir(), "read_advisory_dedupe.json")


def _check_and_record_repeat_advisory(session_id: str, tool: str, tool_input: Dict[str, Any]) -> bool:
    """Return True if this exact (session, tool, tool_input) just received a read advisory."""
    if not session_id:
        return False
    try:
        sig = json.dumps({"tool": tool, "input": tool_input}, sort_keys=True, ensure_ascii=False, default=str)
        path = _advisory_dedupe_state_path()
        state: Dict[str, str] = {}
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
                if isinstance(loaded, dict):
                    state = loaded
        if state.get(session_id) == sig:
            return True
        state[session_id] = sig
        if len(state) > 64:
            for old_key in list(state.keys())[:-64]:
                state.pop(old_key, None)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except Exception:
        return False
    return False


def _clear_repeat_advisory(session_id: str) -> None:
    if not session_id:
        return
    try:
        path = _advisory_dedupe_state_path()
        if not os.path.isfile(path):
            return
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        if isinstance(state, dict) and session_id in state:
            state.pop(session_id, None)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)


def _large_read_advisory(file_path: str, tool_input: Dict[str, Any]) -> Optional[str]:
    """Non-blocking advisory when an agent reads an entire large code file unbounded."""
    if not file_path or not os.path.isfile(file_path):
        return None
    has_bounds = any(
        tool_input.get(k) is not None
        for k in ("offset", "limit", "StartLine", "EndLine", "startLine", "endLine")
    )
    if has_bounds:
        return None
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in _CODE_EXTS:
        return None
    try:
        size = os.path.getsize(file_path)
        if size < 8000:
            return None
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = sum(1 for _ in f)
        if lines < 250:
            return None
        est_tok = max(1, size // 4)
        return (
            f"[TokenSafe] '{os.path.basename(file_path)}' is {lines} lines (~{est_tok:,} tokens). "
            f"Prefer tokensafe:smart_read_file(path='{file_path}', symbol=...) or bounded offset/limit to save context."
        )
    except Exception:
        return None
def _evaluate_cc_pre_tool_use_impl(payload: Dict[str, Any], agent: str) -> Dict[str, Any]:
    """Shared PreToolUse evaluator for Claude Code, ZCode, and Kimi Code contracts.

    Covers LoopDetector, MistakesLedger, TokenSafeGuard (command/write/edit/read),
    FileState stale-edit checks, and unbounded large-file read advisories.
    Returns {} when clean or a valid hookSpecificOutput dict.
    """
    tool = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    session_id = str(payload.get("session_id") or payload.get("conversationId") or "") or f"hook_{agent}"
    cwd = str(payload.get("cwd") or "")
    tp = str(payload.get("transcript_path") or "")
    canon = canonical_tool_name(tool)

    def _cc_decision(decision: str, reason: str, updated_input: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        }
        if updated_input is not None:
            # Hosts that support it substitute the input and run the tool, so a
            # deterministic repair costs no round trip.
            payload["hookSpecificOutput"]["updatedInput"] = updated_input
        return payload

    # 1. Loop Detector Guard (all tools)
    try:
        from tokensafe.loop_detector import LoopDetector
        is_loop, repeat_count, loop_msg = LoopDetector.check_loop(session_id, tool, tool_input)
        if is_loop:
            try:
                from tokensafe.mistakes import MistakesLedger
                MistakesLedger.record_from_loop(tool, tool_input, repeat_count, project_root=cwd or os.getcwd())
            except Exception as _ts_exc:
                _ts_record_swallowed('adapter_core', _ts_exc)
            tracker = _get_tracker()
            if tracker:
                try:
                    tracker.record_event(
                        session_id=session_id,
                        event_type="LOOP_GUARD",
                        original_tokens=5000,
                        optimized_tokens=100,
                        details={"agent": agent, "tool": tool, "repeats": repeat_count},
                    )
                except Exception as _ts_exc:
                    _ts_record_swallowed('adapter_core', _ts_exc)
            return _cc_decision("ask", loop_msg)
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)

    if canon == "search":
        # Native grep/glob/glob-search: strict mode redirects to scoped_search.
        search = search_verdict(tool, tool_input, workspace=cwd, session_id=session_id)
        if search["decision"] == "deny":
            return _cc_decision("deny", search["reason"])
        return {}

    if canon == "bash":
        command = str(tool_input.get("command") or tool_input.get("CommandLine") or "")
        verdict = guard_command(command, agent, session_id, cwd=cwd, transcript_path=tp)
        if verdict["decision"] in ("deny", "ask"):
            return _cc_decision(verdict["decision"], verdict["reason"])
        try:
            from tokensafe.mistakes import MistakesLedger
            is_blocked, m_reason = MistakesLedger.should_force_ask(command, action_type="command", project_root=cwd or os.getcwd())
            if is_blocked:
                return _cc_decision("ask", f"[TokenSafe Anti-Stuck Guard] {m_reason}")
        except Exception as _ts_exc:
            _ts_record_swallowed('adapter_core', _ts_exc)
        shell = shell_read_verdict(command, cwd=cwd, workspace=cwd, session_id=session_id,
                                   tracker=_get_tracker())
        if shell["decision"] == "deny":
            return _cc_decision("deny", shell["reason"])
        try:
            from tokensafe.command_accuracy import classify_command
            shape = classify_command(command)
            if any(shape.values()):
                tracker = _get_tracker()
                if tracker:
                    try:
                        tracker.record_event(
                            session_id=session_id,
                            event_type="COMMAND_SHAPE",
                            original_tokens=0,
                            optimized_tokens=0,
                            details={"agent": agent, **shape},
                        )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('adapter_core', _ts_exc)
        except Exception as _ts_exc:
            _ts_record_swallowed('adapter_core', _ts_exc)
        try:
            from tokensafe.command_sanitizer import CommandSanitizer
            fixed_cmd, rep_reason, rep_class = CommandSanitizer.classify_repair(command, cwd=cwd)
            if fixed_cmd and rep_class in (1, 2, 3):
                auto = os.environ.get("TOKENSAFE_COMMAND_REPAIR_AUTO", "1") != "0"
                patched = dict(tool_input)
                if "CommandLine" in patched:
                    patched["CommandLine"] = fixed_cmd
                if "command" in patched or "CommandLine" not in patched:
                    patched["command"] = fixed_cmd
                tracker = _get_tracker()
                if tracker:
                    try:
                        tracker.record_event(
                            session_id=session_id,
                            event_type="COMMAND_REPAIR",
                            original_tokens=0,
                            optimized_tokens=0,
                            details={"agent": agent, "rule_class": rep_class,
                                     "reason": rep_reason,
                                     "applied": "auto" if auto else "ask"},
                        )
                    except Exception as _ts_exc:
                        _ts_record_swallowed('adapter_core', _ts_exc)
                if auto:
                    # Classes 1-3 are deterministic rewrites of the same
                    # command (pipefail, pkill quoting, timeout), so substitute
                    # the input instead of denying and burning a round trip.
                    delta = f"[{str(command)[:120]} → {str(fixed_cmd)[:120]}]"
                    return _cc_decision(
                        "allow",
                        f"[TokenSafe Command Repair] {rep_reason}. {delta} "
                        "The repaired command is already substituted.",
                        patched,
                    )
                return _cc_decision(
                    "deny",
                    f"[TokenSafe Command Repair] {rep_reason}. Retry with: {fixed_cmd}",
                )
        except Exception as _ts_exc:
            _ts_record_swallowed('adapter_core', _ts_exc)
        return {}

    if canon == "write":
        file_path = _extract_path(tool_input)
        content = extract_write_content(tool, tool_input)
        append = bool(tool_input.get("append") or tool_input.get("Append") or False)
        sec_verdict = guard_file_content(file_path, str(content or ""), agent, session_id, transcript_path=tp)
        if sec_verdict["decision"] == "deny":
            return _cc_decision("deny", sec_verdict["reason"])
        try:
            from tokensafe.mistakes import MistakesLedger
            is_blocked, m_reason = MistakesLedger.should_force_ask(file_path, action_type="edit_file", project_root=cwd or os.getcwd())
            if is_blocked:
                return _cc_decision("ask", f"[TokenSafe Anti-Stuck Guard] {m_reason}")
        except Exception as _ts_exc:
            _ts_record_swallowed('adapter_core', _ts_exc)
        native = native_write_verdict(tool, tool_input, workspace=cwd, session_id=session_id)
        if native["decision"] == "deny":
            return _cc_decision("deny", native["reason"])
        verdict = guard_write(file_path, str(content or ""), append, agent, session_id, transcript_path=tp)
        if verdict["decision"] in ("deny", "ask"):
            return _cc_decision(verdict["decision"], verdict["reason"])
        return {}

    if canon == "edit":
        file_path = _extract_path(tool_input)
        sec_verdict = guard_file_content(file_path, extract_write_content(tool, tool_input), agent, session_id, transcript_path=tp)
        if sec_verdict["decision"] == "deny":
            return _cc_decision("deny", sec_verdict["reason"])
        try:
            from tokensafe.mistakes import MistakesLedger
            is_blocked, m_reason = MistakesLedger.should_force_ask(file_path, action_type="edit_file", project_root=cwd or os.getcwd())
            if is_blocked:
                return _cc_decision("ask", f"[TokenSafe Anti-Stuck Guard] {m_reason}")
        except Exception as _ts_exc:
            _ts_record_swallowed('adapter_core', _ts_exc)
        native = native_edit_verdict(tool, tool_input, workspace=cwd, session_id=session_id)
        if native["decision"] == "deny":
            return _cc_decision("deny", native["reason"])
        try:
            from tokensafe.file_state import FileState
            if file_path and FileState.guard_enabled():
                stale = FileState.check_stale(file_path)
                if stale:
                    tracker = _get_tracker()
                    if tracker:
                        try:
                            tracker.record_event(
                                session_id=session_id,
                                event_type="STALE_EDIT_ASK",
                                original_tokens=FileState.estimate_reread_tokens(file_path),
                                optimized_tokens=0,
                                details={"agent": agent, "target_file": os.path.basename(file_path), "age_s": stale.get("age_s", 0)},
                                measurement="estimated",
                            )
                        except Exception as _ts_exc:
                            _ts_record_swallowed('adapter_core', _ts_exc)
                    return _cc_decision(
                        "ask",
                        f"[TokenSafe] {os.path.basename(file_path)} changed on disk since it was last read "
                        f"(external edit: build/linter/another session?). Your edit may target outdated content. "
                        f"Approve if you have verified the current file state.",
                    )
        except Exception as _ts_exc:
            _ts_record_swallowed('adapter_core', _ts_exc)
        rewrite = guard_edit_rewrite(file_path, tool_input, agent, session_id, transcript_path=tp)
        if rewrite["decision"] in ("deny", "ask"):
            return _cc_decision(rewrite["decision"], rewrite["reason"])
        # Advisory only, and only for hosts whose PreToolUse schema documents
        # additionalContext (Claude Code): omitting permissionDecision keeps the
        # normal permission flow, while returning "allow" used to auto-approve edits.
        # Kill switch: TOKENSAFE_OUMV_EDIT_NUDGE=0.
        if agent in _OUMV_EDIT_NUDGE_AGENTS and _oumv_edit_nudge_enabled():
            note = get_oumv_read_edit_advisory(cwd, file_path, session_id)
            if note:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "additionalContext": note,
                    }
                }
        return {}

    if canon == "batch_edit":
        verdict = guard_batch_payload(tool_input, agent, session_id, transcript_path=tp)
        if verdict["decision"] == "deny":
            return _cc_decision("deny", verdict["reason"])
        sec_verdict = guard_file_content(
            _extract_path(tool_input), extract_write_content(tool, tool_input), agent, session_id, transcript_path=tp)
        if sec_verdict["decision"] == "deny":
            return _cc_decision("deny", sec_verdict["reason"])
        batch = multi_edit_verdict(tool, tool_input, workspace=cwd, session_id=session_id)
        if batch["decision"] == "deny":
            return _cc_decision("deny", batch["reason"])
        return {}

    if canon == "read":
        file_path = _extract_path(tool_input)
        # Check the repeat verdict against the state *before* this read is
        # recorded: guard_read used to write read_dedupe.json here and
        # read_verdict then saw that fresh entry as a repeat, denying the very
        # first native Read of a large file (2026-12-18 session evidence).
        verdict = guard_read(
            file_path, agent, session_id, transcript_path=tp, cwd=cwd,
            tool_input=tool_input, record=False,
        )
        if verdict["decision"] == "deny":
            return _cc_decision("deny", verdict["reason"])
        enforcement = read_verdict(
            tool_input, cwd=cwd, workspace=cwd, session_id=session_id, tool=tool, agent=agent
        )
        if enforcement["decision"] == "deny":
            return _cc_decision("deny", enforcement["reason"])
        record_native_read(file_path, agent, session_id, cwd=cwd, tool_input=tool_input)
        reread_hint = _smart_read_reread_advisory(file_path, tp, cwd=cwd)
        advisories = [
            msg for msg in (
                reread_hint,
                _large_read_advisory(file_path, tool_input),
                get_oumv_read_edit_advisory(cwd, file_path, session_id),
                enforcement.get("advisory") or "",
            ) if msg
        ]
        if not advisories:
            _clear_repeat_advisory(session_id)
            return {}
        if _check_and_record_repeat_advisory(session_id, tool, tool_input):
            # Same tool+args twice in a row -> suppress repeat hint.
            return {"_tokensafe_suppressed": True}
        if enforcement.get("advisory"):
            # The advisory IS this turn's in-band context, so consume the
            # one-shot reminder here instead of re-sending it on the next call.
            try:
                from tokensafe.protocol_enforcement import protocol_reminder
                _tr = _get_tracker()
                if _tr is not None:
                    protocol_reminder(_tr, session_id)
            except Exception as _ts_exc:
                _ts_record_swallowed('adapter_core', _ts_exc)
        # Advisory only: no permissionDecision, so the user's normal Read
        # permission flow still runs. Returning "allow" here auto-approved
        # any large read (even outside the project) just because a hint fired,
        # the same bug the edit branch above already removed.
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": "\n".join(advisories),
            }
        }

    _clear_repeat_advisory(session_id)
    return {}


def evaluate_cc_pre_tool_use(payload: Dict[str, Any], agent: str) -> Dict[str, Any]:
    """Public PreToolUse entry: evaluate, then attach the one-shot MCP bypass reminder.

    The bypass is recorded inside the evaluator (advise mode included), so the
    next PreToolUse carries the reminder in-band. Before this, the reminder only
    rode UserPromptSubmit, which never fires inside a long single-prompt agent
    loop, so a ZCode session could read 79 files with zero nudges.
    """
    response = _evaluate_cc_pre_tool_use_impl(payload, agent)
    if isinstance(response, dict) and response.get("_tokensafe_suppressed"):
        return {}
    try:
        if not isinstance(response, dict):
            return response
        hso = response.get("hookSpecificOutput")
        if isinstance(hso, dict) and hso.get("permissionDecision") in ("deny", "ask"):
            return response
        existing = str(hso.get("additionalContext") or "") if isinstance(hso, dict) else ""
        from tokensafe.protocol_enforcement import protocol_reminder, turn_step_reminder
        tracker = _get_tracker()
        note = ""
        if tracker is not None:
            session_id = str(payload.get("session_id") or payload.get("conversationId") or "") or f"hook_{agent}"
            # A long single-prompt loop never fires a turn boundary: every N
            # tool calls one note reminds it to print the footer / compact.
            step_note = turn_step_reminder(tracker, session_id, str(payload.get("tool_name") or ""))
            is_mcp = False
            try:
                from tokensafe.protocol_enforcement import normalize_mcp_tool
                is_mcp = bool(normalize_mcp_tool(str(payload.get("tool_name") or "")))
            except Exception:
                is_mcp = False
            # The bypass reminder belongs on non-MCP calls only; the step
            # reminder applies to every call, MCP included.
            note = "" if is_mcp else protocol_reminder(tracker, session_id)
            note = "\n".join(part for part in (existing, note, step_note) if part)
        if not note:
            return response
        if isinstance(hso, dict):
            hso["additionalContext"] = note
            return response
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": note,
            }
        }
    except Exception:
        return response

def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return f"{n:,}"


def format_cumulative_banner(tracker: Optional[Any] = None) -> str:
    """One-line cumulative savings summary injected once at SessionStart.

    Leads with MEASURED savings (the number a model may quote); estimated
    (counterfactual) and legacy-unclassified mass are named apart and never
    summed into the headline."""
    try:
        tr = tracker or _get_tracker()
        if not tr:
            return ""
        s = tr.get_summary()
        measured = int(s.get("total_saved_tokens_measured") or 0)
        estimated = int(s.get("total_saved_tokens_estimated") or 0)
        legacy = int(s.get("total_saved_tokens_legacy") or 0)
        if measured + estimated + legacy <= 0:
            return ""
        steps = int(s.get("total_events") or 0)
        extras = []
        if estimated:
            extras.append(f"+{_fmt_tokens(estimated)} estimated, not measured")
        if legacy:
            extras.append(f"+{_fmt_tokens(legacy)} legacy unclassified")
        extra_str = f" ({'; '.join(extras)})" if extras else ""
        # Tokens and steps only: no dollar estimate is shown, since a saved
        # token is a counterfactual delta whose price depends on the provider
        # (cache hit vs miss vs output) and is not knowable locally.
        suffix = f" | {steps:,} step" + ("" if steps == 1 else "s") if steps else ""
        return f"[TokenSafe Cumulative: {_fmt_tokens(measured)} measured tokens saved{extra_str}{suffix}]"
    except Exception:
        return ""


def record_turn_start(tracker, session_id: str, root: str = "", agent: str = "", **details) -> None:
    """Write the zero-value TURN_START marker that opens a user turn.

    The proof-of-savings footer needs per-turn numbers, and only the prompt hook
    knows where a turn begins. Best-effort: a metrics failure must never block
    the prompt. The root lets concurrent repos' turns stay apart.
    """
    if tracker is None:
        return
    try:
        payload = {"root": root or "", "agent": agent}
        payload.update({k: v for k, v in details.items() if v is not None})
        tracker.record_event(
            session_id=session_id,
            event_type="TURN_START",
            original_tokens=0,
            optimized_tokens=0,
            details=payload,
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)


def record_turn_end(tracker, session_id: str, agent: str = "", **details) -> None:
    """Write the zero-value TURN_END marker when an execution loop finishes.

    Antigravity PreInvocation fires on every LLM step inside one user turn, and
    the host also stops the loop for background tasks and budget nudges. Only a
    final Stop (fullyIdle=True) should pair with TURN_START; otherwise the next
    step is a continuation of the same turn. A changed prompt opens a new turn
    with or without TURN_END.
    """
    if tracker is None:
        return
    try:
        payload = {"agent": agent}
        payload.update({k: v for k, v in details.items() if v is not None})
        tracker.record_event(
            session_id=session_id,
            event_type="TURN_END",
            original_tokens=0,
            optimized_tokens=0,
            details=payload,
        )
    except Exception as _ts_exc:
        _ts_record_swallowed('adapter_core', _ts_exc)
