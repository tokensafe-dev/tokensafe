"""Single source of truth for the CLI surface.

Every user-visible command lives here exactly once: its canonical name, the
aliases the dispatcher still accepts, the group it belongs to, a one-line
summary and (where an argument matters) a usage line. ``tokensafe help``,
``tokensafe help <command>``, ``tokensafe <command> --help`` and the
unknown-command fallback are all rendered from this table, so the help screen
cannot drift behind ``main()`` again.

Keep this module import-light: it is loaded for every ``tokensafe help`` call
and must not pull in the engine, network clients or SQLite.
"""

from __future__ import annotations

from dataclasses import dataclass
from difflib import get_close_matches
from typing import Dict, Iterable, Optional, Tuple


@dataclass(frozen=True)
class Command:
    name: str
    summary: str
    group: str
    usage: str = ""
    aliases: Tuple[str, ...] = ()
    details: str = ""
    examples: Tuple[str, ...] = ()

    @property
    def all_names(self) -> Tuple[str, ...]:
        return (self.name, *self.aliases)

    @property
    def usage_line(self) -> str:
        return self.usage or f"tokensafe {self.name}"


# (group title, one-line description) — display order for `tokensafe help`.
GROUPS: Tuple[Tuple[str, str], ...] = (
    ("Getting started", "Wire an agent, sign in, open the panel."),
    ("Everyday", "Savings, context, prompts and transcripts."),
    ("Code intelligence", "Search, graphs and skeletons for large repositories."),
    ("Sextant (OUMV runtime)", "Run and inspect the app the agent is changing."),
    ("Review Gatekeeper", "Risk routing and merge gating for pull requests."),
    ("Account", "License, cloud features and updates."),
    ("Maintenance", "Local data, configs and retired entry points."),
)


def _c(name: str, summary: str, group: str, usage: str = "", aliases: Iterable[str] = (),
       details: str = "", examples: Iterable[str] = ()) -> Command:
    return Command(
        name=name,
        summary=summary,
        group=group,
        usage=usage,
        aliases=tuple(aliases),
        details=details,
        examples=tuple(examples),
    )


_GS = "Getting started"
_ED = "Everyday"
_CI = "Code intelligence"
_SX = "Sextant (OUMV runtime)"
_RV = "Review Gatekeeper"
_AC = "Account"
_MT = "Maintenance"

COMMANDS: Tuple[Command, ...] = (
    # ---------------------------------------------------------- getting started
    _c("install", "Configure every detected agent (hooks, rules, MCP).",
       _GS, "tokensafe install [--all | --project | --refresh | --self-heal] [--open-panel]",
       aliases=("setup",),
       details="Interactive by default. --all is non-interactive and configures all "
               "agents; --project injects rules into the current repo only; "
               "--open-panel starts the control panel when the install finishes.",
       examples=("tokensafe install --all", "tokensafe install --open-panel")),
    _c("login", "Authorize this device in the browser (free Community license).",
       _GS, "tokensafe login",
       aliases=("auth", "connect"),
       details="Runs the device-code flow against tokensafe.dev and stores the license "
               "locally. Replaces the old license keys; no password is typed into the CLI."),
    _c("status", "One-screen health check: hooks, savings, tier, cloud sync.",
       _GS, "tokensafe status", aliases=("health",)),
    _c("panel", "Open the local control panel (measurements, projects, commands).",
       _GS, "tokensafe panel [--port N|0] [--host H] [--no-open] [--status|--stop] [--strict-port|--port-fallback]",
       aliases=("gui",),
       details="Loopback-only web UI served by the engine itself. --port 0 picks a free "
               "port; --strict-port (default) exits 3 when busy; --port-fallback probes +1..+20; "
               "--no-open prints the URL without launching a browser. The panel "
               "advertises itself in ~/.tokensafe/data/panel.json, which --status/--stop "
               "and the desktop app read."),
    _c("desktop", "Open the panel in the TokenSafe desktop app (tray, login start).",
       _GS, "tokensafe desktop [--app PATH] [--where]",
       details="The desktop app is a thin window over the same loopback panel plus a "
               "menu-bar/tray icon. It is looked up in ~/.tokensafe/desktop, /Applications "
               "and the usual per-OS install paths; without it the same UI opens in the "
               "browser through `tokensafe panel`.",
       examples=("tokensafe desktop", "tokensafe desktop --where")),
    _c("doctor", "Audit MCP/skill/rules overhead, repair configs, audit prompts.",
       _GS, "tokensafe doctor [--fix|--cleanup|--prod|prompt-audit|hook-budget|--audit-recent] [--json]",
       aliases=("audit", "tax"),
       details="Reports per-host capabilities, conflicting tools and static context tax, "
               "then optionally fixes ghost tokens, orphan hooks and prod permissions."),

    # ------------------------------------------------------------------ everyday
    _c("report", "Waste report: repeat reads, loops, cache misses and the fix.",
       _ED, "tokensafe report --waste [--days N] [--json]",
       details="Read-only breakdown of repeat reads, loops/mistakes, apply_edits "
               "without path, folded large results, cache misses and guard blocks. "
               "--waste is accepted; the report is the command's only job."),
    _c("stats", "Savings report for the terminal.", _ED, "tokensafe stats [--json]",
       aliases=("dashboard",),
       details="--json prints the same canonical numbers as `tokensafe savings --json`."),
    _c("savings", "Canonical measured/estimated totals and the last event.",
       _ED, "tokensafe savings [--json]", aliases=("saved",),
       details="Cite these numbers instead of guessing. Measured and estimated are kept "
               "apart on purpose."),
    _c("usage", "Per-session output, context and cache-miss report.",
       _ED, "tokensafe usage [--session ID] [--json] [--backfill] [--calibrate [--write]]",
       aliases=("output",)),
    _c("prices", "Provider price table the spend report uses.",
       _ED, "tokensafe prices [--json]",
       aliases=("pricing",),
       details="USD per 1M tokens for fresh, cache-read, cache-write and output. "
               "Override any entry in data/pricing.json without a release."),
    _c("budget", "Context window headroom and Quality Score (S–F).",
       _ED, "tokensafe budget [MODEL] [--transcript=FILE.jsonl]",
       aliases=("quality", "score")),
    _c("statusline", "Zero-token savings line for the host status bar.",
       _ED, "tokensafe statusline"),
    _c("recall", "Search your own past session transcripts (BM25).",
       _ED, "tokensafe recall <query> [--sessions this|project|all] [--limit N] [--json]",
       aliases=("transcript-recall",),
       details="--id <session>:<index> drills into one stored turn. Needs prior transcripts."),
    _c("memory", "Project memory: what was decided, and why.",
       _ED, "tokensafe memory [add|list|pending|confirm|drop|prune|stats] [--json]",
       details="add \"<text>\" --why \"reason\" writes it verbatim as the user; "
               "pending lists agent candidates and confirm/drop resolves one by id; "
               "stats reports corpus size, acceptance and repeats (the baseline before sync); "
               "prune --noise [--yes] [--all] drops fragments and metadata written by older "
               "extractors (dry-run by default; --all covers every project)."),
    _c("compact", "Fold a long transcript into a consolidated state ledger.",
       _ED, "tokensafe compact <transcript.jsonl>", aliases=("fold",),
       details="Requires at least four steps and ~1k tokens of history."),
    _c("transcripts", "Analyze or A/B-compare agent transcripts.",
       _ED, "tokensafe transcripts [--recent N] [--accuracy] [--tools] [--json] [--compare A B]",
       aliases=("transcript",),
       details="Pass --agent NAME, --path FILE, or --session ID to filter; --accuracy "
               "computes command-layer accuracy (invalid_input, masked_exit, smart_read); "
               "--tools aggregates tool usage per session and tool name."),
    _c("trajectory", "Record a versioned session trajectory JSON and offline HTML viewer.",
       _ED, "tokensafe trajectory <record|site|show> [options]",
       details="Consolidates transcripts, SQLite metrics, and study summaries into one "
               "tokensafe.trajectory v1 JSON file or a self-contained offline HTML viewer "
               "with side-by-side run comparison.",
       examples=("tokensafe trajectory record --transcript rollout.jsonl --output run.json --site run.html",
                 "tokensafe trajectory site a.json b.json --output compare.html")),
    _c("burn", "Live multi-agent burn monitor and quota warnings.",
       _ED, "tokensafe burn [--agent auto|zcode|claude_code|antigravity]",
       aliases=("burn-monitor",)),
    _c("mistakes", "Dead-end ledger for this project (anti-stuck memory).",
       _ED, "tokensafe mistakes [list | clear | record --reason TEXT [--file PATH] | prune [--all] [--yes]]",
       aliases=("deadends",),
       details="prune drops rows the guard already refuses to inject (a summary cut at "
               "'… with target:'); it is a dry run unless --yes, and --all covers every "
               "ledger in the repository."),
    _c("injection-check", "Was a suspicious string ever delivered to the model?",
       _ED, "tokensafe injection-check \"<text>\" [--session ID] [--json]",
       aliases=("injection_check", "provenance"),
       details="Reads the rollout logs and lets the earliest occurrence decide: "
               "delivered, model-invented, model-output or absent. A string found first "
               "in response.reasoning, with a clean request in that same call, is the "
               "model's own invention — not an injection."),
    _c("screen", "Screen untrusted content for prompt injection before the model reads it.",
       _ED, "tokensafe screen \"<text>\" [--origin web] [--json] | --file PATH",
       aliases=("content-screen",),
       details="Two-stage: deterministic heuristics on every piece (instruction "
               "overrides, role spoofing, concealment, hidden text, encoded payloads, "
               "honey tokens), then stage two only on what stage one flagged. "
               "Verdicts: clean, suspect, quarantined (exit code 1)."),
    _c("canary", "Honey-token tripwires: mint, scan, rotate canaries an honest agent never touches.",
       _ED, "tokensafe canary <list|mint|scan|revoke|rotate> [args] [--json]",
       aliases=("honeytoken", "honeytokens"),
       details="A canary is a TS-CANARY-… string planted where a secret would be. "
               "Touching it in a command, a file write or tool output blocks with a "
               "refusal that echoes the token, so the block survives a subagent hand-off."),
    _c("test-integrity", "Advisory: did an edit weaken tests instead of fixing the code?",
       _ED, "tokensafe test-integrity --diff <file|-> | <test paths...> [--json]",
       aliases=("test_integrity",),
       details="Flags grading config edits, removed assertions, skips, early exits, "
               "tautological asserts and empty test bodies. Advisory only: exit 1 when "
               "a high-severity finding is present."),
    _c("dict", "String catalogs: list suspect keys, then write values back in place.",
       _ED, "tokensafe dict <lint|coverage|show|apply> --locale L [--base en] [--json]",
       aliases=("i18n",),
       details="Never read a whole catalog: lint returns only suspect keys and apply "
               "preserves formatting byte-for-byte. --patch takes @file or inline JSON; "
               "--add --after <key> inserts a new flat key. --root picks the project.",
       examples=("tokensafe dict lint --locale ru",
                 "tokensafe dict apply --locale ru --patch @patch.json --dry-run",
                 "tokensafe dict apply --locale ru --patch @patch.json --add --after reviewGate.hero")),
    _c("wrap", "Run any command and fold its output (tests, builds, logs).",
       _ED, "tokensafe wrap \"<command>\"",
       details="One green line on success, failures with root cause. The folded tail is "
               "retrievable with `tokensafe expand-ref <hash>`."),
    _c("tests", "Run the project's test suite (auto-detected) with compact output.",
       _ED, "tokensafe tests [command] [--traceback] [--json]", aliases=("testsuite", "unittest"),
       details="Inside a project, the project's runner (package.json scripts.test, go test, "
               "pytest) is detected and emits a 1-line verdict with rc preserved. Add a command to override it."),
    _c("test", "Preview prompt compaction for a single prompt.",
       _ED, "tokensafe test \"<prompt>\""),
    _c("expand-ref", "Restore a folded result by its hash (optionally paged).",
       _ED, "tokensafe expand-ref <hash8> [--offset N] [--limit M]",
       aliases=("expand_ref", "expand")),
    _c("ingress", "Inspect staged long prompts: counters or one exact section.",
       _ED, "tokensafe ingress [stats | show <hash> [--section N | --query TEXT]] [--json]",
       aliases=("ingress-staging",)),
    _c("prune-superseded", "Drop superseded tool reads from a transcript.",
       _ED, "tokensafe prune-superseded <transcript.jsonl>", aliases=("prune_superseded",)),
    _c("optimize-image", "Downscale a screenshot before it burns vision tokens.",
       _ED, "tokensafe optimize-image <image> [--max-edge 1024]",
       aliases=("image-opt", "image")),
    _c("markdown", "Export the savings report as Markdown.",
       _ED, "tokensafe markdown", aliases=("md", "export")),

    # --------------------------------------------------------- code intelligence
    _c("search", "BM25 full-text search over the repository.",
       _CI, "tokensafe search <query> [--limit N] [--path DIR] [--no-index]",
       aliases=("find", "fts"),
       details="Builds/refreshes a local SQLite FTS5 index, then ranks matches. Pass "
               "--no-index when the index is already warm."),
    _c("census", "Classify corpus files (code/test/fixture/generated) and recommend excludes.",
       _CI, "tokensafe census [PATH] [--write] [--json]",
       details="Keeps real tests in the graph while excluding fixture trees that poison symbol resolution. --write saves .tokensafe/graph.json (never secrets)."),
    _c("index", "Build or clear the full-text/graph index (optional SCIP overlay).",
       _CI, "tokensafe index [DIR] [--scip FILE_OR_DIR]... [--graph] [--force] [--clear] [--json]", aliases=("fts-index",),
       details="Pass --scip one or more times to overlay compiler-verified cross-file edges onto the CodeGraph."),
    _c("graph", "Architectural hubs (god nodes) or Team Graph Registry commands.",
       _CI, "tokensafe graph [DIR | publish [--scip F] [--repo-id ID] | repos | status] [--json]", aliases=("nodes",)),
    _c("map", "Write the exported API surface map (tokensafe-out/API_SURFACE.md).",
       _CI, "tokensafe map [DIR]", aliases=("surface",)),
    _c("skeleton", "AST skeleton of one file, optionally around a symbol.",
       _CI, "tokensafe skeleton <file> [symbol]"),
    _c("guard", "Audit a shell command or a tree for secrets and unsafe patterns.",
       _CI, "tokensafe guard \"<command>\" | guard check|explain \"<command>\" | guard audit [PATH]",
       aliases=("security",),
       details="`explain` exits 2 when the command would be blocked and prints the "
               "sanitized form to run instead, plus the named rewrite rules that "
               "would fire (`git-status-compact`, `pytest-short-traceback`, …) and "
               "the command line that actually runs."),
    _c("web", "Fetch a URL and print clean Markdown.",
       _CI, "tokensafe web <url>", aliases=("fetch", "url")),

    # --------------------------------------------------------------- sextant
    _c("dev", "Start the app's own Vite dev server with the Sextant bridge.",
       _SX, "tokensafe dev [path] [--port N] [--host H] [--open] [--framework NAME]",
       details="Zero repo footprint. Needs a Vite frontend (React, Vue, Solid, or "
               "Angular through @analogjs/vite-plugin-angular)."),
    _c("integrate", "Retrofit Sextant into an existing project (.tokensafe/oumv.json).",
       _SX, "tokensafe integrate [--dry-run] [--force]", aliases=("retrofit",)),
    _c("inject", "Wire adapters with no repo footprint; inspect or revert later.",
       _SX, "tokensafe inject [status | apply | revert] [--dry-run]", aliases=("wire",)),
    _c("adapters", "List the runtime adapters and their readiness.",
       _SX, "tokensafe adapters [list]", aliases=("adapter",)),
    _c("oumv", "Sextant runtime: doctor, status and adoption numbers.",
       _SX, "tokensafe oumv [status|doctor [--prune]|adoption [--days N] [--json]] "
            "[--workspace_dir DIR]",
       details="Pass --workspace_dir to ask about another repo instead of the current "
               "directory."),
    _c("run-backend", "Launch a backend with the Sextant runtime attached.",
       _SX, "tokensafe run-backend <command...>", aliases=("run_backend",),
       examples=("tokensafe run-backend uvicorn app:app --reload",
                 "tokensafe run-backend php -S 127.0.0.1:7332 oumv-php --root .")),
    _c("create", "Scaffold a new project wired for Sextant out of the box.",
       _SX, "tokensafe create <name> [--template RECIPE] [--force] [--list]",
       aliases=("new",),
       details="Recipes: react-fastapi (recommended), react-go, vue-gin, react, vue, "
               "fastapi, gin, backend, ui, fullstack."),
    _c("init", "Initialize the current directory from a recipe.",
       _SX, "tokensafe init [--template RECIPE] [--force]"),
    _c("agent", "One agent turn in this workspace (streaming tool use).",
       _SX, "tokensafe agent [--model M] [--provider P] [-C dir] [--max-steps N] "
            "[--budget USD] <prompt>",
       aliases=("run-agent", "run_agent")),
    _c("acp", "ACP agent server over stdio (Zed, JetBrains, Neovim, Emacs).",
       _SX, "tokensafe acp [--print-command]"),
    _c("benchmark", "Zero-loss benchmark suite over simulated scenarios.",
       _SX, "tokensafe benchmark [--real [--repo=KEY | --here]]", aliases=("bench",),
       details="--repo DIR --tasks FILE --arms A,B runs the eval harness against one repo "
               "and prints each arm's delta to plain; add --dry-run to print the plan "
               "without a provider call."),
    _c("eval", "Measured agent eval: turns, bytes, schema tax, verify time.",
       _SX, "tokensafe eval --tasks FILE [--repo DIR ...] [--arms A,B] [--rule FILE] [--publish]",
       details="Flags: --repos A,B, --max-steps N, --budget USD, --model M, --rule FILE (repeatable), "
               "--json, --dry-run, --publish-dir DIR. Arms: plain (read/grep baseline), default, lean "
               "(the real MCP profiles), default+skel, and any of them with +rule or +rule@NAME to add "
               "protocol text to the system prompt (@shipped is the installer text, a --rule file is "
               "named by its stem). Tasks are JSON with a prompt and oracle regexes checked against "
               "ANSWER.md; the report carries turns, model calls and priced tokens per solved task, "
               "schema share, verify time and cost per solved task, and exits 1 when no run completed."),

    _c("bench-oumv", "Measured agent benchmark for the Sextant runtime.",
       _SX, "tokensafe bench-oumv [--target go|react] [--tasks all] [--runs N] [--dry-run] [--mechanics]",
       aliases=("bench_oumv",)),
    # ----------------------------------------------------------------- review
    _c("review", "Gate pull requests by risk: Tier 0/1/2 routing and a brief.",
       _RV, "tokensafe review <subcommand> [--project PATH] [--base REF] [--head REF] [--json]",
       aliases=("gatekeeper",),
       details="Also hosts the GitHub App and GitLab webhook handlers "
               "(github-app-serve, github-app-post, gitlab-serve, gitlab-post, link, unlink). "
               "Run `tokensafe review --help` for the full matrix."),

    # ---------------------------------------------------------------- account
    _c("license", "Show the current tier, quota and Sextant profile.",
       _AC, "tokensafe license", aliases=("tier",)),
    _c("activate", "Activate a license key.", _AC, "tokensafe activate <LICENSE_KEY>"),
    _c("logout", "Unlink this device and remove the local license.",
       _AC, "tokensafe logout", aliases=("unlink", "disconnect")),
    _c("providers", "Local prompt compiler (or self-hosted BYOK providers).",
       _AC, "tokensafe providers", aliases=("models", "keys")),
    _c("consent", "Explicit opt-in for cross-machine features.",
       _AC, "tokensafe consent [status | grant FEATURE | revoke FEATURE]",
       aliases=("opt-in", "optin")),
    _c("team-cloud", "Show the owner's Team Cloud policy and opt this device out.",
       _AC, "tokensafe team-cloud [status | opt-out | opt-in | refresh]",
       aliases=("teamcloud",)),
    _c("sync", "Push queued telemetry to the cloud backend.",
       _AC, "tokensafe sync [--force]", aliases=("push",)),
    _c("telemetry", "What this machine sends, and whether it is switched on.",
       _AC, "tokensafe telemetry [status | preview | sync [--force] | off | on]",
       details="status reads local state only (no network): consent, pending events, "
               "last attempt and last error. preview composes the next request body "
               "from the same rows and the same field mapping as the sender, with the "
               "license key and machine id masked, and sends nothing. off/on write "
               "telemetry_disabled to data/config.json, which every sync path checks "
               "before dialling out."),
    _c("config", "Show or change the engine settings data/config.json holds.",
       _AC, "tokensafe config [show | path | set KEY VALUE | unset KEY | restore [ID] [--list]] [--json]",
       aliases=("settings",),
       details="One registry of keys, shared with the panel's PUT /api/config, so the "
               "CLI and the UI cannot accept different values. An env var wins over the "
               "file and is shown as the effective source. Every write is snapshotted in "
               "data/config-history/ (last 20), so `restore` undoes a bad set."),
    _c("update", "Self-update the package, re-sync agents and restart stale MCP servers.",
       _AC, "tokensafe update", aliases=("upgrade",)),
    _c("repair", "Force-refresh global rules, MCP wiring and plugins; optionally stop running MCP servers.",
       _AC, "tokensafe repair [--restart-mcp] [--project|--all] [--json]",
       aliases=("fix-wiring",)),
    _c("check-update", "Ask whether a newer published version exists.",
       _AC, "tokensafe check-update [--notify]", aliases=("check_update",)),
    _c("version", "Print the engine version.", _AC, "tokensafe version [--check [--notify]]",
       details="`tokensafe --version` and `tokensafe -v` are the same command; "
               "--check also asks the registry for a newer release."),

    # ------------------------------------------------------------- maintenance
    _c("skills", "Inspect and toggle skills to cut turn context tax.",
       _MT, "tokensafe skills [list | disable NAME | enable NAME]", aliases=("skill",)),
    _c("mcp", "Inspect, disable, wrap or serve MCP servers.",
       _MT, "tokensafe mcp [list | disable NAME | enable NAME | wrap|unwrap [NAME|--all]]"),
    _c("mcp-proxy", "Run the MCP stdio proxy in front of a server command.",
       _MT, "tokensafe mcp-proxy -- <command...>", aliases=("mcp_proxy",)),
    _c("gateway", "Multi-server MCP gateway (mcp_discover/mcp_call) with lazy spawn & compaction.",
       _MT, "tokensafe gateway [serve | wrap <config> | absorb | restore | list | discover]"),
    _c("quota", "Zero-Touch 5h/7d Quota Autopilot status, plan presets & budgets.",
       _MT, "tokensafe quota [status [--json] | set-plan <plan> | set-budget --5h N --7d N | reset]"),
    _c("proxy", "Local LLM proxy: on/off/status or foreground port.",
       _MT, "tokensafe proxy [on | off | status | --port N | PORT]"),
    _c("redact", "Redact secrets from stdin (used by command rewrites and wrap).",
       _MT, "tokensafe redact < input"),
    _c("metrics", "Audit or invalidate metric events (binary/image reads).",
       _MT, "tokensafe metrics [audit | invalidate --reason R [--apply] [--ext .png,...]]"),
    _c("prune", "Roll old metric events into lifetime aggregates.",
       _MT, "tokensafe prune [--days N] [--max N]", aliases=("cleanup",)),
    _c("vacuum", "Compact the SQLite database and rebuild session totals.",
       _MT, "tokensafe vacuum"),
    _c("reset", "Delete all local token metrics.", _MT, "tokensafe reset [--yes]",
       details="Destructive and irreversible. In a non-interactive shell it requires "
               "--yes instead of prompting."),
    _c("uninstall", "Remove TokenSafe from agent environments and unwire the proxy.",
       _MT, "tokensafe uninstall [--all | --project | --purge]",
       aliases=("remove", "unlink-all")),
    _c("html", "Retired: previously exported a static HTML dashboard.",
       _MT, "tokensafe html", aliases=("dashboard-html",),
       details="Starts `tokensafe panel` instead."),
    _c("help", "Show the command list or one command's help.",
       _MT, "tokensafe help [command]"),
)

_BY_NAME: Dict[str, Command] = {}
for _cmd in COMMANDS:
    for _alias in _cmd.all_names:
        _BY_NAME.setdefault(_alias.lstrip("-"), _cmd)


def lookup(name: str) -> Optional[Command]:
    """Resolve a canonical name or alias, case-insensitively."""
    if not name:
        return None
    return _BY_NAME.get(name.strip().lstrip("-").lower())


def group_commands() -> Tuple[Tuple[str, str, Tuple[Command, ...]], ...]:
    """Commands grouped in display order; unknown groups are appended last."""
    known = {title: description for title, description in GROUPS}
    buckets: Dict[str, list] = {title: [] for title in known}
    for command in COMMANDS:
        buckets.setdefault(command.group, []).append(command)
    ordered = []
    for title, description in GROUPS:
        if buckets.get(title):
            ordered.append((title, description, tuple(buckets[title])))
    for title, items in buckets.items():
        if title not in known and items:
            ordered.append((title, "", tuple(items)))
    return tuple(ordered)


def suggest(name: str, limit: int = 3) -> Tuple[str, ...]:
    """Close matches for a mistyped command, canonical names only."""
    if not name:
        return ()
    names = [cmd.name for cmd in COMMANDS]
    return tuple(get_close_matches(name.strip().lower(), names, n=limit, cutoff=0.6))


def render_help(version: str = "") -> str:
    """The full command list, grouped and aligned."""
    lines = []
    header = "TokenSafe CLI — usage: tokensafe <command> [args]"
    if version:
        header += f"\nVersion {version}"
    lines.append(header)
    lines.append("")
    # One command per line when it fits a 100-column terminal; otherwise the
    # summary wraps underneath. No global alignment: a single 100-char usage
    # line used to push every summary into a two-space gutter.
    for title, description, items in group_commands():
        lines.append(f"{title}" + (f" — {description}" if description else ""))
        for command in items:
            usage = command.usage_line
            inline = f"  {usage}  {command.summary}"
            if len(inline) <= 100:
                lines.append(inline)
            else:
                lines.append(f"  {usage}")
                lines.extend(_wrap(command.summary, width=74, indent="      "))
        lines.append("")
    lines.append("Run `tokensafe help <command>` or `tokensafe <command> --help` for")
    lines.append("details, aliases and examples. Bare `tokensafe` prints stats.")
    return "\n".join(lines)


def render_command_help(command: Command) -> str:
    lines = [f"tokensafe {command.name} — {command.summary}", ""]
    lines.append(f"Usage: {command.usage_line}")
    if command.aliases:
        lines.append("Aliases: " + ", ".join(command.aliases))
    lines.append(f"Group: {command.group}")
    if command.details:
        lines.append("")
        lines.extend(_wrap(command.details))
    if command.examples:
        lines.append("")
        lines.append("Examples:")
        for example in command.examples:
            lines.append(f"  {example}")
    return "\n".join(lines)


def render_unknown(command: str) -> str:
    """Message for a command that is not in the table."""
    lines = [f"Unknown command: {command}"]
    matches = suggest(command)
    if matches:
        lines.append("Did you mean: " + ", ".join(f"tokensafe {name}" for name in matches))
    else:
        lines.append("Run `tokensafe help` to list every command.")
    return "\n".join(lines)


def _wrap(text: str, width: int = 78, indent: str = "") -> list:
    import textwrap

    return textwrap.wrap(text, width=width, initial_indent=indent,
                         subsequent_indent=indent) or [indent]
