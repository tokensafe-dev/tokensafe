<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://www.tokensafe.dev/ts-logo-signal-big.png?v=20261213-3" />
    <source media="(prefers-color-scheme: light)" srcset="https://www.tokensafe.dev/ts-logo-transp-big.png?v=20261213-3" />
    <img src="https://www.tokensafe.dev/ts-logo-transp-big.png?v=20261213-3" alt="TokenSafe Logo" width="88" height="88" />
  </picture>
</p>

<h1 align="center">TokenSafe</h1>
<!-- mcp-name: dev.tokensafe/tokensafe -->

<p align="center">
  <b>Your agent stops guessing. Your main branch stops breaking.</b><br>
  TokenSafe cuts what your agent reads and keeps your keys on your machine. Sextant makes it check the running app before it says done. Review Gatekeeper sends a human only the diffs that can break production.<br>
  One local install. Works with <b>Cursor, Claude Code, Codex, Windsurf, Google Antigravity, Kimi Code, and ChatGPT</b>.
</p>

<p align="center">
  <a href="https://github.com/tokensafe-dev/tokensafe/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/tokensafe-dev/tokensafe/test.yml?branch=main&label=tests&style=flat-square&color=10B981" alt="Tests"></a>
  <a href="https://www.npmjs.com/package/tokensafe"><img src="https://img.shields.io/npm/v/tokensafe.svg?color=38BDF8&style=flat-square" alt="npm"></a>
  <a href="https://www.npmjs.com/package/tokensafe"><img src="https://img.shields.io/npm/dw/tokensafe.svg?color=10B981&label=npm%20downloads&style=flat-square" alt="npm downloads"></a>
  <a href="https://pypi.org/project/tokensafe/"><img src="https://img.shields.io/pypi/v/tokensafe.svg?color=38BDF8&style=flat-square" alt="PyPI"></a>
  <a href="https://github.com/tokensafe-dev/tokensafe/stargazers"><img src="https://img.shields.io/github/stars/tokensafe-dev/tokensafe?style=flat-square&color=334155" alt="Stars"></a>
  <a href="https://github.com/tokensafe-dev/tokensafe/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-0F766E?style=flat-square" alt="License"></a>
  <a href="https://tokensafe.dev#pricing"><img src="https://img.shields.io/badge/Team_Trial-7_Days_Free-10B981?style=flat-square" alt="Trial"></a>
  <a href="https://www.kwalitai.com"><img src="https://img.shields.io/badge/Code_Quality_Audit-KwalitAI-4F46E5?style=flat-square" alt="KwalitAI"></a>
</p>

<p align="center">
  <a href="#install--agents">Install</a> &bull;
  <a href="#cli-quickstart">Quickstart</a> &bull;
  <a href="#whats-new-in-v5x">What's New in 5.x</a> &bull;
  <a href="#why-tokensafe">Why TokenSafe</a> &bull;
  <a href="#benchmarks">Benchmarks</a> &bull;
  <a href="#pricing-and-7-day-team-trial">Pricing</a> &bull;
  <a href="#faq">FAQ</a> &bull;
  <a href="#reference">Reference</a> &bull;
  <a href="https://tokensafe.dev">Website &amp; Docs</a>
</p>

---

> **Name note.** TokenSafe here means LLM tokens: the engine cuts what an AI coding agent reads. It is unrelated to [`ampactor-labs/tokensafe`](https://github.com/ampactor-labs/tokensafe), a Solana token-safety analyzer that shares the name.
>
> **Two guides for the errors people search most:** [Cursor rate limited by model provider](https://tokensafe.dev/blog/cursor-rate-limited-by-model-provider) and [how to check the context window in Antigravity](https://tokensafe.dev/blog/antigravity-context-window-optimization).

## What's New in 5.x

TokenSafe 4.0 is a major architecture release designed for **Zero Mid-Day Lockouts, 3-Second Turn Latency, Exact Code Context (Zero Loss), and Developer Flow**:

- **⚡ SQLite FTS5 BM25 Code Indexer & Search (`scoped_search`, `tokensafe search`)**: Native SQLite full-text search with trigram tokenization and BM25 relevance ranking (<1ms) across the repository. Replaces raw terminal grep entirely with zero-token-waste search.
- **🔗 SQLite Graph Cache & Cross-Boundary Route Linking**: Persistent SQLite caching (`.tokensafe/cache/graph.db`) with bidirectional semantic linking between frontend client endpoints (`fetch`, `axios`, `apiClient`) and backend HTTP routes (`FastAPI`, `Express`, `Flask`, `Next.js`).
- **🖼️ Vision Image Downscaler (`optimize_image`, `tokensafe optimize-image`)**: Automatically scales down oversized screenshots, architecture diagrams, and mockups (>1024px) via Pillow or macOS `sips`, saving 50–75% vision tokens while keeping original files intact.
- **🧠 Anti-Stuck Dead-Ends Ledger (`get_mistakes`, `tokensafe mistakes`)**: Persistent project memory tracking failed hypotheses, loop guard trips, and git reverts to prevent agents from cycling through already-failed solutions.
- **🧹 Transcript Superseded Output Pruning (`prune_superseded`, `tokensafe prune-superseded`)**: Prunes obsolete intermediate tool reads that were superseded by subsequent edits or re-reads in long agent transcripts (-30-40% context).
- **🧼 ANSI Escape Sequence Stripper**: Cleans all ANSI/VT100 escape codes from tool outputs, test runners, and proxy streams before they enter model context.
- **👻 Ghost Tokens Auditor (`tokensafe doctor`)**: Detects and cleans redundant multi-IDE configuration files (`.cursorrules`, `CLAUDE.md`, `.windsurfrules`, `.clinerules`) and oversized rule files, saving 2,000–5,000 wasted ghost tokens on every turn.
- **🖥️ Local Control Panel (`tokensafe panel`)**: Loopback-only browser panel over the same local store — measured savings and versions, one card per discovered project with OUMV adapter readiness, live runtimes, observe/mutate permissions, reversible wiring, and a curated command runner. No extra dependencies.
- **🛡️ Exact Code Context & Reversible Stash (`expand_ref`)**: 100% byte-exact target symbol preservation with reversible 8-char hash anchors (`#a1b2c3d4`) to instantly recover any folded block.
- **🌲 C# Tree-sitter Support**: Native AST slicing and God Nodes detection for C# (`tree-sitter-c-sharp`) alongside TypeScript, JavaScript, Python, Go, Rust, Java, Kotlin, and PHP.

---

## Install & Agents

Connect TokenSafe to the AI coding agents on your workstation in one command:

```bash
# Option 1: Zero-Install via npx (recommended)
npx tokensafe

# Option 2: Python / PyPI
pip install tokensafe && tokensafe

# Option 3: Direct shell script (macOS / Linux)
curl -fsSL https://tokensafe.dev/install.sh | bash
```

The installer detects which agents live on your machine, registers the TokenSafe MCP server, injects project rules, and wires lifecycle hooks where the agent supports them.

### Runtime requirements

- **CPython 3.10+** (3.11+ recommended). If no suitable interpreter is found, the npm launcher provisions a pinned, SHA-256-verified CPython 3.12 build into `~/.tokensafe/runtime` and installs the dependencies there, so TokenSafe works on a machine without Python. One-time download: 25 MB on macOS, 47 MB on Windows, 53-68 MB on Linux. Opt out with `TOKENSAFE_NO_DOWNLOAD=1`, force a specific interpreter with `TOKENSAFE_PYTHON=/path/to/python3`, relocate the whole tree with `TOKENSAFE_HOME`.
- **`cryptography>=49.0.0`** is the only required Python dependency (Ed25519 license checks, under 1 ms per validation).
- **Optional accelerators**, installed by default but not required: `tree-sitter` plus grammar wheels for AST-accurate slicing across 13 languages (without them the slicer falls back to stdlib heuristics; disable with `TOKENSAFE_TREESITTER=off`), and `Pillow` (13+, Python 3.11+) for cross-platform image downscaling (Python 3.10 installs skip it; macOS keeps the `sips` fallback).
- The managed runtime is pinned in [`bin/python-runtime.json`](bin/python-runtime.json): CPython 3.12.16 from `astral-sh/python-build-standalone`, five platform builds, every archive verified against a hardcoded SHA-256 before extraction.

| Agent | Integration |
|---|---|
| **Google Antigravity** | Plugin symlink + hooks + skills + MCP (loaded automatically on startup) |
| **Claude Code CLI** | MCP + `SessionStart` / `UserPromptSubmit` / `PreToolUse` hooks |
| **Cursor** | MCP + `beforeShellExecution` / `beforeReadFile` hooks |
| **Claude Desktop** | MCP registration (`claude_desktop_config.json`) |
| **Windsurf** | MCP registration + global rules |
| **OpenAI Codex** | MCP in `~/.codex/config.toml` (stdio + cloud HTTP natively) |
| **Cline / Roo Code** | MCP registration (VS Code) |
| **GitHub Copilot** | MCP registration |
| **Z.ai Code** | MCP registration |
| **Kimi Code** | Native Plugin (`kimi.plugin.json`) + MCP + `PreToolUse` / `SessionStart` hooks |
| **ChatGPT** | Cloud connector, nothing to install |

Claude Desktop / Cursor MCP config:

```json
{
  "mcpServers": {
    "tokensafe": { "command": "npx", "args": ["-y", "tokensafe", "mcp"] }
  }
}
```

Cloud features (team metrics, shared team cache, billing) run on the remote endpoint `https://api.tokensafe.dev/mcp` with `Authorization: Bearer <TS2. license key>`. Four public tools work without a key, so ChatGPT connects with authentication set to **None**.

Full per-agent configuration, hook details, and the Codex/ChatGPT setup live in [docs/AGENT_SETUP.md](docs/AGENT_SETUP.md).

## CLI Quickstart

```bash
# View live savings dashboard in your terminal
tokensafe stats
```

```text
⚡ TOKENSAFE CONTEXT OPTIMIZER DASHBOARD
Total Tokens Saved:   4,524,156 tokens
Efficiency Gain:      [████████████████████████░░] 92.5%
Context Traffic:      4,889,255 raw → 370,574 optimized (2,132 events)

• Command Sanitizer (CLI)        :   727,300 tokens saved (263 events)
• Architecture Graph             :   758,256 tokens saved (13 events)
• Multi-turn History Fold        : 2,897,897 tokens saved (471 events)
• Prompt Compactor (local+cache) :    43,502 tokens saved (1,255 events)
```

```bash
# Control panel in the browser: savings, versions, OUMV per project, commands
tokensafe panel
```

The panel is served from `127.0.0.1` only, needs no extra dependencies, and shows
the measured savings figure (estimated/legacy mass is reported separately), the
engine + OUMV wire versions, and one card per discovered project with adapter
readiness, live runtimes, `observe`/`mutate` permissions, reversible wiring, and
a curated command runner. The drawer's **Repositories** block binds the project to
one GitHub or GitLab repository (`platforms` in `.tokensafe/review.json`) with a
live *Test* against the platform API, and a **Next steps** block suggests at most
three concrete moves from what the panel can actually measure. The
**What the numbers mean** legend (or `?`) defines every figure — measured vs
estimated, context tax, headroom, team-cache hit rate, Sextant adoption.
`--no-open` prints the URL; `--port 0` picks a free port. `--strict-port` (the
default) exits with code 3 and names the owning pid when the port is taken,
instead of silently moving to the next one; `--port-fallback` restores probing.
`--status [--json]` prints the running instance (URL, pid, assets dir) and
`--stop` shuts it down. Edited assets are re-read on mtime, so a panel restart is
no longer needed after a CSS/JS tweak.

```bash
# Audit your environment: MCP tool overhead, skills tax, risky settings
tokensafe doctor

# Recursive security & hygiene audit of a repository
tokensafe guard audit

# Preview prompt compaction on custom input
tokensafe test "fix the validate_token method in src/auth.py to check jwt expiration"

# Map architectural hotspots before multi-file changes
tokensafe graph

# Disable a heavy MCP server without editing JSON
tokensafe mcp disable <server>

# Compile and preview the Friday team ROI digest
tokensafe digest

# Scaffold a new token-optimized project for AI agents
tokensafe create my-app --template fullstack  # tokensafe-ui + tokensafe-python
tokensafe create my-service --template go     # tokensafe-backend (Go)

# Retrofit existing apps for AI agents (out-of-the-box stack detection)
tokensafe integrate          # Generates .tokensafe/oumv.json with safe defaults
tokensafe adapters           # Catalog of frontend & backend OUMV adapters
tokensafe oumv doctor        # Verify live dev-server & static AST capabilities

# Activate a Team or Solo license key
tokensafe activate TS2.eyJlbWFpbCI6...
```

The full command reference lives in `tokensafe help` (generated from the registry); [Reference](#reference) shows the task-level map.

## Why TokenSafe

Giving coding agents raw access to entire repositories creates three daily costs:

1. **Senior hours burned on AI PRs**: reading 2,000-line modules for a 10-line fix makes models forget imports, invent methods, and regress adjacent code.
2. **Secret leaks and unsafe shortcuts**: static prompt rules in `.cursorrules` wear off mid-session. Agents hardcode fallback credentials, disable TLS checks, or stage `.env` files with `git add .`.
3. **Mid-sprint quota stops and blind spend**: bloated diffs, lockfiles, and verbose MCP schemas burn 5-hour limits while engineering leads lack per-seat ROI visibility.

| Outcome | What changes for your team | How it is enforced |
|---|---|---|
| **Clean code on the first pass** | Agents read only target functions, design tokens, and 1-hop dependencies instead of 2,000 lines of noise. | Sub-30ms local AST skeletonizer, architecture graph, predictive signature prefetch, lockfile-stripping diff slicer, loop guard. |
| **Zero leaked secrets in git** | Hardcoded password fallbacks, TLS bypasses, raw SQL interpolation, and `.env` commits are stopped before reaching disk or staging. | Deterministic TokenSafe Guard on every tool call, output guard on large writes, local PII/key redaction. |
| **Predictable sprint velocity & ROI** | Teammates get warm cache hits, and CTOs receive a Friday ROI digest separating `measured` and `estimated` savings. | Shared team cache, live context budget HUD, per-seat dashboard. |

A $29 seat pays for itself by saving one hour of senior code review or preventing one leaked key. Typical payback: **1 to 3 days** of team usage.

## Before and After

One contrast: an agent asked to change one helper in a 1,420-line file receives 94 lines of target logic and type contracts instead of the whole module. The same principle applies to terminal output, diffs, and session history.

| What breaks coding agents | How TokenSafe fixes it | The outcome |
| :--- | :--- | :--- |
| **"Lost in the Middle" context fade**: an agent reads a 2,000-line file to change one 10-line helper, forgets imports, and invents methods. | **AST skeletonizer** folds inert bodies into typed signatures while keeping the target symbol and 1-hop callees intact. | Focused signal: the model keeps full type contracts without drowning in unrelated logic. |
| **Terminal log flooding**: `npm test` or `pytest` fails and dumps 4,000 lines of stack traces and lockfile diffs into context. | **Command sanitizer** strips lockfile noise and trims output to the failing assertion and stack frame. | Root-cause fixes instead of unrelated rewrites. |
| **Infinite wait on background tests**: `yarn test` hangs in watch mode, or jest finishes but unclosed handles keep the process alive. | **Test-runner guard** forces run-once mode (`CI=true`, `--watch=false`, `--forceExit`) and peeks at `<cwd>/package.json` to identify the runner behind opaque scripts. | The test run terminates with an exit code and the agent moves on. |
| **5-attempt retry loops**: an agent repeats the same broken edit until the context budget runs dry. | **Loop guard** detects repeated identical tool calls and halts the cycle. | Stuck loops stop before damaging working modules. |
| **Unsafe edits & secret leaks**: fallback keys, `verify=False`, SQL string interpolation, or `git add .` with `.env` present. | **TokenSafe Guard** audits writes and shell commands locally before execution. | Credentials, SQLi patterns, and destructive commands are blocked locally. |

When an operation is blocked, the agent sees an explicit, constructive message:

```text
🛡️ TokenSafe Guard: Blocked a hardcoded secret fallback in config.py.
   Leave the default empty or read from os.environ at runtime.
```

## 10 Core Engine Capabilities

Why TokenSafe agents ship working code on the first pass without burning quotas or leaking keys:

| Capability | What it solves | How it works | Impact |
|---|---|---|---|
| **1. Architecture Graph**<br>`get_architecture_graph` | Agents open an unfamiliar repo and burn 45k tokens blindly crawling files. | Analyzes dependency centrality, import hubs, and critical call paths in memory. | **< 250 tokens** to map God Nodes (vs ~45k blind crawl) |
| **2. Smart Code Slicing**<br>`smart_read_file` | Feeding 3,000 lines into context causes models to hallucinate fake methods. | Preserves target method logic while folding uncalled helpers into typed contracts. | **-95.0% tokens** (192 vs 3,840) across 11 languages |
| **3. Pre-Git Security Guard**<br>`guard_inspect` | Autonomous agents read `.env` secrets or hardcode fallback keys in edits. | Sub-millisecond pre-flight interception blocks secrets, TLS bypasses, and dangerous commands. | **0 leaked keys** in LLM logs or git history |
| **4. Lockfile & Noise Shield**<br>`schema_slicer` | Reading `package-lock.json` or `uv.lock` dumps 360k+ tokens in one turn. | Intercepts lockfiles and massive schemas, returning a queryable dependency summary. | **-99.8% tokens** (855 vs 367,410 tokens) |
| **5. Monorepo API Surface Map**<br>`get_api_surface` | Agents guess interfaces or crawl dozens of modules to find exported types. | Extracts all exported types, interfaces, and contracts across the repo in one pass. | **1 tool call** vs 50 separate file reads |
| **6. Subagent Pointer Cache**<br>`SUBAGENT_DEDUP` | Multi-turn chats and swarms pay full price to re-read the same shared utilities. | In-memory content hashes return 1-line pointer hits for unchanged files. | **0 tokens wasted** on repeat file reads |
| **7. Shared Team Cache**<br>`team_cache` | 10 to 50 engineers repeatedly parse the same core libraries from scratch. | L3 monorepo pool shares stripped signatures and package contracts across teammates. | **72% team hits** with 0ms turnaround |
| **8. KV-Cache Prefix Locking**<br>`cache_normalizer` | Shifting timestamps and reordered tools break provider prompt cache hits. | Locks prefix order, sorts schemas, and injects breakpoints for Anthropic, DeepSeek, and OpenAI. | **92% cache hit rate** at 0.10x provider rates |
| **9. Compact Test Runner**<br>`sanitize_command` | Test suites spew 1,000 lines of passing dots that crowd out instructions. | Forces run-once mode (`CI=true`) and collapses passing runs to a single line. | **1 line vs 1,200 lines** (traces kept on failure) |
| **10. Context Governor & Ledger**<br>`compact_conversation` | Models suffer needle-in-a-haystack amnesia after 70% context saturation. | Monitors context thresholds and compacts chat sprawl into an actionable State Ledger. | **50+ turns** without regression or amnesia |

Deeper mechanics (language matrix, AST syntax trees, cache tiers, governor) live in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Review Gatekeeper (Team)

`tokensafe review` turns the same graph and guard layers into a pre-PR pipeline:
a deterministic Risk Router classifies a diff into **Tier 0** (auto-merge
eligible), **Tier 1** (fast-track) or **Tier 2** (deep review); a local gate runs
the security/secret/syntax checks plus your test command; the pre-PR hook blocks
`git push` / `gh pr create` with a compact fix list in enforce mode; and the
GitHub App publishes one Check Run plus a sticky 1-screen brief per PR.

Defaults are fail-safe: `dry_run` and a `report` rollout stage. Policy is read
from the base branch, CI/infra and policy edits are never Tier 0, and deletions
or renames of hubs escalate instead of disappearing from a post-change graph.

Auto-merge is earned, not switched on: `report → approval → full` is promoted
manually after clean Tier 0 merges, approval requires a CODEOWNER, and a per-repo
freeze is always one command away. Every decision is hash-chained; outcomes
(revert/hotfix/incident) produce Tier 0 precision with a Wilson interval and a
ROI marked `measured` only when the sample supports it. Shipped since: ownership
routing (`tokensafe review owners`), rule packs + `review explain`, mechanical
`review fix`, and a self-hosted GitLab path with merge-when-pipeline-succeeds.
Setup, config and threat model: [docs/REVIEW_GATEKEEPER.md](docs/REVIEW_GATEKEEPER.md);
audit contract: [docs/REVIEW_AUDIT.md](docs/REVIEW_AUDIT.md); public numbers:
[docs/REVIEW_BENCHMARK_PROTOCOL.md](docs/REVIEW_BENCHMARK_PROTOCOL.md).

## Reads, ingress, recovery, and host coverage

Compaction is the most expensive event in a long session, and a full re-read after every edit is the most common one. TokenSafe now handles both explicitly.

| Feature | Surface | What it does |
|---|---|---|
| **Diff-on-change reads** | `smart_read_file(path, diff_since=<mtime\|sha256>)` | A changed file returns only bounded unified-diff hunks (≤5 hunks, ≤40% of the file); a rewrite falls back to a normal read. A session-scoped raw baseline makes the diff possible. |
| **Post-compaction recovery** | Claude Code `PreCompact` / `PostCompact`; fallback detector on every host with a transcript | Reinjects one restore card (≤800 chars, ≤200 tokens): goal, last state, next focus, two recent decisions and their files, the preferred test command, and up to two ranked pointers to the turns the compaction dropped. Each pointer expands with `tokensafe recall --id <session>:<index>`. |
| **Transcript recall** | CLI `tokensafe recall '<query>' [--sessions this\|project\|all]`, MCP `session_context(action='recall_transcript')` | BM25F search over prior Claude/Codex/Kimi/ZCode/Cursor/Antigravity transcripts. No index copy; snippets are secret-redacted and output is budget-capped. |
| **Cross-session handoffs** | Stop / `PreCompact` hooks; MCP `session_context(action='recall_transcript')` to expand a pointer | Writes a bounded, redacted `handoffs.json` per project under `~/.tokensafe/data` (goal, edited files with mtimes, decisions, TODOs), never inside the repo. The next session's brief carries one line, and the guard marks it stale after 7 days or when a tracked file changed. |
| **First-prompt recall** | Claude Code, ZCode, Kimi, Antigravity user-prompt hooks | One-shot per session: the project's prior transcripts are BM25-ranked against the first prompt and up to two pointers (≤450 chars) are added as context. Disabled when no prior transcript belongs to this workspace; Cursor has no injection channel and skips it. |
| **Project memory** | MCP `session_context(action='remember'\|'recall'\|'forget')`, CLI `tokensafe memory` | Machine-local decisions/notes/preferences with dedupe, `author` and an optional `why`. A user constraint ("не надо", "instead of", "because") is stored verbatim by the Stop hook and outranks agent text; an agent's own reading is queued as `pending` and only becomes a decision after `tokensafe memory confirm <id>`. Fragments, metadata and browser snapshots are rejected on write and hidden on read — `tokensafe memory prune --noise` reports or drops rows written by older versions (dry-run by default). |
| **Lossless ingress staging** | `TOKENSAFE_INGRESS_THRESHOLD` (default 8000 tokens), MCP `session_context(action='ingress_show')`, CLI `tokensafe ingress show` | A long prompt is stored redacted with a recovery handle; the model gets a TOCP summary plus a section index and reads exact sections on demand. `tokensafe ingress stats` reports the fetch rate. |
| **Blast-radius hint** | `apply_edits` result | After a successful edit on a warm graph, one advisory line names direct importers and static callers; no crawl, no mandatory follow-up call. |
| **Out-of-context compute** | `run_helper(action='compute')` | A restricted Python program runs over repository files (AST import/name allowlist, repo path jail, rlimits, 5 s budget) and returns only its JSON result. Inputs never enter the context. |
| **Image peek** | `smart_read_file(path='shot.png', include_image=true)` | Returns a downscaled (≤1024 px, ≤512 KiB base64) MCP image block plus one metadata line; hosts without vision keep the text. |
| **Zero-token statusline** | Claude Code | `tokensafe statusline` renders today's measured savings in the host status bar. The line never enters the conversation. |
| **Claude Code plugin** | `/plugin marketplace add <owner>/tokensafe` then `/plugin install tokensafe@tokensafe` | Marketplace manifest, nine lifecycle hooks (including compact events), and an MCP entry. The plugin fails open if the Python engine is absent. |
| **Host capability matrix** | `tokensafe doctor` | States exactly which host supports hooks, compact events, context injection, statusline, and transcript parsing, so partial coverage is never sold as full. |

Only hosts with a context-injection surface receive hook-injected digests (Claude Code, ZCode, Kimi Code, Antigravity). Cursor, Codex, Claude Desktop, Windsurf, Cline/Roo, and Copilot get the MCP tools, rules, transcript recall, and the fallback compaction detector; their host contracts expose no equivalent injection point today. Cursor still writes cross-session handoffs on `stop`; it only skips the push-recall line.

## What happens on the first prompt

You install TokenSafe, open a project in your agent, and the first turn does the wiring:

1. **Detect** the stack (React/Vue/Solid/Angular + Vite, FastAPI, Flask, Django, Go/Gin|Chi, Node/Express|Fastify, Next.js, Elysia on Bun, ASP.NET Core, Spring, Laravel/Symfony, or nothing supported) — every supported app in a monorepo, not just the first.
2. **Activate** the adapters:
   * frontend — `tokensafe dev` serves OUMV from an inline Vite config; **no file in the
     repository changes**;
   * FastAPI — a global `~/.tokensafe/pyhooks/sitecustomize.py` mounts `mount_tokensafe(app)`
     when the server runs through `tokensafe run-backend uvicorn ...`;
   * Go — one `AutoMount()` line between `tokensafe:oumv` markers, byte-exact backup in
     `~/.tokensafe/inject/`, `go build` validated; `--revert` restores the entrypoint and
     `go.mod`/`go.sum` when they were not edited after inject (net/http gets a printed
     manual recipe instead, and Echo is reported as planned);
   * Node (Express/Fastify) — one `mountTokensafe(app)` / `registerTokensafe(app)` line, same
     markers and byte-exact revert; ASP.NET Core — one `AddTokensafe()`/`UseTokensafe()` pair;
   * Next.js (App Router) — three generated files: `app/api/tokensafe/route.ts`
     (`createNextRouteHandlers`, bridge on), `app/api/tokensafe/bridge/route.ts` (the
     browser bridge) and `instrumentation-client.ts` (`installNextBridge`, Next ≥ 15.3);
     older Next gets the two route files plus a manual snippet. `--revert` deletes
     exactly the files it created and restores a pre-existing v1 route it upgraded;
   * Elysia (Bun) — one `app.use(oumv())` line before `app.listen()`
     (`tokensafe-backend-node/elysia`), same markers and byte-exact revert;
   * Flask / Django — certified WSGI adapters mounted explicitly: `mount_tokensafe(app)` in the
     app factory (wraps `app.wsgi_app`) or `mount_tokensafe(application)` in `wsgi.py`;
     `tokensafe inject --status` prints the recipe and writes nothing, because the WSGI
     application is yours to wrap.
3. **Brief the agent** — a short routing block (hook context and MCP `instructions`) says which
   stack is worked through OUMV and which through the TokenSafe tools. Nothing is written into
   the repository by the brief.

Without a live runtime `oumv` stays useful and says what it did: `observe`/`understand`/`index`
answer from the static graph, `verify` answers a labelled static subset (`OFFLINE_STATIC_VERIFY`:
file exists, syntax, OCC version, symbol/route presence) instead of failing, and `observe` on a
file at L1+ returns the same skeleton a read would and seeds the read cache — a later
`smart_read_file` on that file returns a pointer instead of the body again.

```bash
tokensafe inject --status     # what would be wired, and where
tokensafe inject --dry-run    # same, but explicit
tokensafe inject              # apply every detected app (config + Python autoload + adapter lines)
tokensafe inject --revert     # undo every patch: Go entrypoint/modules, .NET csproj, Next files, Python hook, config
tokensafe create shop --template react-fastapi   # greenfield with everything pre-wired
tokensafe oumv doctor         # readiness: adapter installed? runtime live? blocking reasons
```

Full matrix and details: [docs/OUMV.md](docs/OUMV.md).

## Benchmarks

### Measured agent matrix v7 (Go + React, DeepSeek — 3 tasks × 5 runs × 3 arms)

Real 12-assertion oracle re-run after every step; tokens and cost from the provider's `usage`
payload. `baseline` = file/search/command tools, `tokensafe` = this product's MCP server
(`smart_read_file(endpoint="POST /api/…")` in one call → `apply_edits` with the hunk and inline
`verify="auto"`), `oumv` = the OUMV runtime measured in November 2026 (`observe L3` returns the handler, its
version and the same-package callees; `applyEdit mode=patch` carries an inline `verify` probe and
an actionable `-32009`). The Go sandbox is the benchmark module plus **200 generated service
files**; the React sandbox is a TaskManager store + component whose declared `npm test` is the
oracle.

| Arm | Solved | Mean steps | Mean input | Mean output | Cost/run |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `baseline` — Go | 15/15 | 5.9 | 32,231 | 1,712 | $0.0051 |
| `tokensafe` — Go | 15/15 | 3.1 | 8,240 | 401 | $0.0012 |
| `oumv` — Go | 15/15 | **2.7** | **6,712** | 433 | **$0.0011** |
| `baseline` — React | 15/15 | 4.9 | 18,396 | 1,591 | $0.0033 |
| `tokensafe` — React | 15/15 | 4.3 | 11,971 | 507 | $0.0017 |
| `oumv` — React | 15/15 | **4.2** | **9,814** | 642 | $0.0016 |

**vs baseline — Go: `oumv` -79.2% input, -77.8% cost,
-55.1% steps; `tokensafe` -74.4%,
-76.4%, -48.3%.** **React: `oumv`
-46.7% input, -52.7% cost, -14.9%
steps; `tokensafe` -34.9%, -50.4%,
-12.2%.** Every session in both matrices solved — the v6 max-steps
flounder on `product-validation` is gone. On Go the protocol arm creates the fix in 2.0 calls
against the product arm's 3.2 and ties it on the other two tasks; on React a component has no
endpoint for a route slice, so the protocol arm's `getSource → patch` path wins there as well.

Full method, per-task tables, both targets, the min–max spread and the limits (one model, alias
drift between dates, cache-hit share):
[`OUMV_AGENT_MATRIX_V7.md`](https://github.com/tokensafe-dev/tokensafe-backend/blob/main/go/benchmark/OUMV_AGENT_MATRIX_V7.md)
in the backend repo, generated from the run JSON by `go/benchmark/render_agent_matrix.py`. The
previous measured run is
[`OUMV_AGENT_MATRIX_V5.md`](https://github.com/tokensafe-dev/tokensafe-backend/blob/main/go/benchmark/OUMV_AGENT_MATRIX_V5.md).

--- | :--- | :--- | :---: | :---: | :---: | :---: |
| **Frontend (UI)** | `tokensafe-ui` | React 18/19 vs. TokenSafe UI | **21.0x** | **-95%** (1.5k vs 32.5k) | **1 vs 6 turns** | Zero reactive stale closures |
| **Backend (Python)** | `tokensafe-python` | Vanilla FastAPI vs. TokenSafe UARP | **23.5x** | **-96%** (1.4k vs 33.3k) | **1 vs 6 turns** | 0 DB pollution (automatic rollback) |
| **Backend (Go)** | `tokensafe-backend` | Vanilla Gin vs. TokenSafe Backend | **24.6x** | **-96%** (1.3k vs 33.9k) | **1 vs 6 turns** | 0 DB pollution + in-memory compiler guard |

---

### Core SWE Benchmarks

Reference run across 10 production engineering scenarios (`169,761` baseline tokens down to `8,173` tokens, **`-95.2%`** net context reduction, **`-99.4%`** peak single-scenario reduction, `+30.6%` turn latency speedup with `100%` accuracy retention):

> Prompt compaction, graph topology (`SWE-06`), `dep_mode="signature"` slicing (`SWE-07`), repeat-read pointer dedup (`SWE-09`), and parametric slot cache hits (`SWE-10`) are **measured live** (`1,368` optimized tokens) while baselines (`169,761`), turn counts, and output estimates (`6,805` tokens) are modeled constants. See [METRICS.md](METRICS.md) and [BENCHMARK_REPORT.md](BENCHMARK_REPORT.md).

| Benchmark Scenario | Task Complexity | Baseline Tokens | TokenSafe Tokens | Reduction | Turn Speedup | Accuracy |
|---|---|---|---|---|---|---|
| **SWE-06: Zero-Token Architecture Discovery** | God Node indexing vs. crawl | 49,716 | **312** | **-99.4%** | **6 → 1 turns (+83%)** | 100% Pass |
| **SWE-09: Repeat-Read Pointer Dedup** | `AgentFirewall` unchanged pointer | 17,388 | **208** | **-98.8%** | **2 → 1 turns (+50%)** | 100% Pass |
| **SWE-03: Monorepo Lockfile Git Diff** | Monorepo branch diff | 18,911 | **761** | **-96.0%** | 2 turns | 100% Pass |
| **SWE-07: Graph-Guided AST Symbol Slicing** | `dep_mode="signature"` + collapsed imports | 26,023 | **1,194** | **-95.4%** | **4 → 2 turns (+50%)** | 100% Pass |
| **SWE-10: Parametric Distillation Slot Cache** | Slot template hit (`0` LLM tokens) | 2,814 | **133** | **-95.3%** | **2 → 1 turns (+50%)** | 100% Pass |
| **SWE-08: Monorepo Lockfile Grep Leak** | `git grep` across lockfiles | 10,111 | **491** | **-95.1%** | 2 turns | 100% Pass |
| **SWE-01: Race Condition / Distributed Lock** | AST query & Redis redlock | 5,046 | **414** | **-91.8%** | **4 → 3 turns (+25%)** | 100% Pass |
| **SWE-05: Multi-Turn History Compaction** | 8-turn session history fold | 31,010 | **3,130** | **-89.9%** | 8 turns | 100% Pass |
| **SWE-02: OAuth JWT Expiration Triage** | Controller bug investigation | 3,733 | **403** | **-89.2%** | **3 → 2 turns (+33%)** | 100% Pass |
| **SWE-04: CI Test Failure Extraction** | Full test log & stack trace | 5,009 | **1,127** | **-77.5%** | 3 turns | 100% Pass |

### Why "Up to 99%" (Multiplicative Math & Honest Boundaries)

TokenSafe combines two multiplicative savings layers rather than relying on AST compression alone:

1. **Context Token Reduction (-85% to -99.4%):** Graph-guided `dep_mode="signature"` keeps only the edited symbol body intact while collapsing imports and 1-hop dependency implementations into signatures (`-95.4%` in `SWE-07`), Architecture Discovery maps repos in `< 350` tokens vs. full crawls (`-99.4%` in `SWE-06`), and repeat reads resolve to ~75-token integrity pointers (`-98.8%` in `SWE-09`, or `-99.56%` on raw file re-reads).
2. **KV-Cache Prefix Locking (`90.8%` hit rate at `0.10x` cached-read rate):** The Append-Only Epoch Governor (`ContextGovernor`) freezes history prefixes monotonically up to 80% of the model context window while `PromptCacheNormalizer` strips volatile metadata, sorts tool schemas, and injects provider `cache_control` breakpoints / `prompt_cache_key`. In a live 20-turn replay over `src/*.py` (`BENCHMARK_REPORT.md`):

| Multi-Turn 20-Turn Replay Metric | Value | Comparison |
|---|---|---|
| **Byte-Identical KV-Cache Prefix Hit Rate** | **`90.8%`** | `535,491 / 589,846` input tokens |
| **20-Turn Context Input Tokens** | **`-84.6%`** | `3,837,648` ➔ `589,846` |
| **Claude Sonnet 4.5 Input Bill (vs. Uncached)** | **`-96.8%`** | Cached input reads @ `$0.30/M` (`0.10x`) |
| **Claude Sonnet 4.5 Total Bill (vs. Uncached)** | **`-96.6%`** | `$11.6779` ➔ `$0.4005` (includes uncached `$15/M` outputs) |
| **Claude Sonnet 4.5 Total Bill (vs. Naive Mid-Trim Cache)** | **`-84.6%`** | `$2.5984` ➔ `$0.4005` |
| **DeepSeek V3 Total Bill (vs. Uncached)** | **`-96.9%`** | Cached reads `$0.028/M` (`0.10x`), outputs `$1.10/M` |

**Honest bounds:** When `~85–95%` fewer context tokens combine with a `90%+` KV-cache hit rate billed at `0.10x`, cached input spend approaches **1–2% of uncached cost (up to ~99% savings)** on graph-first, repeat-read, and cache-warm workflows. Total session invoices typically fall **80–97%** because newly generated output tokens and first-turn cache writes are never discounted by KV-caching.

> **How to read these numbers:** this benchmark is a **simulated** harness. Compression ratios and 20-turn KV-prefix byte matches are computed live from real files, while baselines and turn speedups are modeled. Production events in TokenSafe are explicitly labeled `measured` or `estimated` (see [METRICS.md](METRICS.md)).

### Real-Repository Benchmark (measured on live clones)

No modeling: fifteen popular repositories across 10 languages (Python, TypeScript, JavaScript, Go, Rust, Java, Ruby, PHP, C#, Swift, C) cloned at HEAD, scenarios **pre-registered before measurement** ([`tokensafe/bench_scenarios.json`](tokensafe/bench_scenarios.json)), every token counted on real bytes, and deterministic zero-loss gates that disqualify any scenario they fail. Curated rows (all rows in [docs/BENCHMARK_REAL.md](docs/BENCHMARK_REAL.md)):

| Repo (language) | Scenario | Baseline tok | TokenSafe tok | Reduction | Gates |
|---|---|---:|---:|---:|:---|
| lodash (JS) | Symbol read (AST skeleton) | 515,843 | **849** | **-99.8%** | PASS |
| lodash (JS) | Multi-turn + repeat reads | 1,640,674 | **1,893** | **-99.9%** | PASS |
| lodash (JS) | Architecture discovery | 538,481 | **175** | **-99.97%** | PASS |
| lodash (JS) | Junk-read guard | 87,475 | **1,745** | **-98.0%** | PASS |
| lodash (JS) | KV-cache 10-turn bill | 6,799,147 | 1,498,642 | -78.0% | PASS |
| fastapi (Py) | Junk-read guard (uv.lock cap) | 375,986 | **866** | **-99.8%** | PASS |
| flask (Py) | Architecture discovery | 48,504 | **175** | **-99.6%** | PASS |
| sinatra (Ruby) | Architecture discovery | 28,101 | **199** | **-99.3%** | PASS |
| composer (PHP) | Junk-read guard (composer.lock) | 33,166 | **1,655** | **-95.0%** | PASS |
| rich (Py) | Write egress (output axis, $15/M) | 14,134 | **37** | **-99.7%** | PASS |
| rich (Py) | Multi-turn + repeat reads | 80,036 | 11,618 | -85.5% | PASS |
| requests (Py) | Multi-turn + repeat reads | 59,380 | 6,697 | -88.7% | PASS |
| flask (Py) | Multi-turn + repeat reads | 45,336 | 4,624 | -89.8% | PASS |
| flask (Py) | Symbol read (AST skeleton) | 18,864 | 3,489 | -81.5% | PASS |
| requests (Py) | Symbol read (AST skeleton) | 9,743 | 1,895 | -80.6% | PASS |
| rich (Py) | Symbol read (AST skeleton) | 28,675 | 7,708 | -73.1% | PASS |
| sinatra (Ruby) | KV-cache 10-turn bill | 304,102 | 63,584 | -79.1% | PASS |
| retrofit (Java) | KV-cache 10-turn bill | 2,624,809 | 602,447 | -77.0% | PASS |
| gin (Go) | KV-cache 10-turn bill | 48,409 | 10,899 | -77.5% | PASS |
| zod (TS) | KV-cache 10-turn bill | 1,510,712 | 351,908 | -76.7% | PASS |
| serde (Rust) | KV-cache 10-turn bill | 1,307,053 | 299,283 | -77.1% | PASS |
| curl (C) | KV-cache 10-turn bill | 410,075 | 91,398 | -77.7% | PASS |
| newtonsoft (C#) | Symbol read (AST skeleton) | 35,687 | 12,445 | -65.1% | PASS |
| alamofire (Swift) | Symbol read (AST skeleton) | 21,319 | 13,154 | -38.3% | PASS |
| serde (Rust) | Symbol read (AST skeleton) | 90,959 | 47,024 | -48.3% | PASS |
| flask (Py) | Secret guard (cat .env -> deny, 0 leak) | 153 | 82 | -46.4% | PASS |
| flask (Py) | Tree-sitter AST (13 langs) | 18,864 | 3,489 | -81.5% | PASS |
| fastapi (Py) | Reversible Hash Stashing (#hash) | 7,605 | **52** | **-99.3%** | PASS |
| rich (Py) | Context Tax & Ghost Token Audit | 4,468 | 1,106 | -75.2% | PASS |
| rich (Py) | Verbose test output (noise strip) | 746 | 385 | -48.4% | PASS |
| composer (PHP) | Prompt compaction (TOCP) | 138 | 104 | -24.6% | PASS |
| flask (Py) | Full-suite pytest output | 6,402 | 6,191 | -3.3% | PASS |
Aggregate: **~23.4M measured tokens saved** per traced pass over all 15 repositories in 10 languages (192 gated-OK rows; input at `$3/M`, output axis at `$15/M`, KV-cache hits billed at `$0.30/M`). Clean pytest suites honestly score ~0-9% — savings are never invented. **3 gate-FAILs and 30 skips are published with reasons** on the live page (e.g. fastapi's test-output: strict warning filters escalate a `pytest-asyncio` deprecation into a pytest `INTERNALERROR`; whole-repo API surfaces bigger than hub crawls for fastapi/httpie/gin; symbol reads in C/Go/Ruby are skipped when the target symbol is >=70% of the file and the product refuses to skeletonize it). Full table + raw JSON: [docs/BENCHMARK_REAL.md](docs/BENCHMARK_REAL.md) · live page: <https://tokensafe.dev/bench> · methodology post: <https://tokensafe.dev/blog/real-repo-benchmark-5-repos>. Reproduce:

```bash
tokensafe bench --real                        # all 15 pre-registered repos
tokensafe bench --real --repo=pallets/flask   # one repo
tokensafe bench --real --here                 # your current repository
```

## Head-to-Head Competitor Benchmark (Measured on Real Repositories)

We cloned 8 popular open-source repositories across Python, Go, C, and Java, and tested **JayPokale/Chisle**, **alexgreensh/token-optimizer**, and **TokenSafe (v4.1.2)** on the exact same hub files and target functions. Every token was counted with a calibrated BPE tokenizer on real bytes.

Deterministic **zero-loss gates** disqualify any output where the code fails to compile/parse, or where the targeted function is missing. Savings without code correctness are just destructive truncation.

| Repository & Target File | Baseline Tokens | JayPokale / Chisle | alexgreensh / token-optimizer | TokenSafe (v4.1.2) | Zero-Loss Gate Result |
|:---|---:|---:|---:|---:|:---|
| **flask** (`src/flask/app.py`)<br>Target: `full_dispatch_request` | 18,864 | 18,864 (0.0%) | 317 (-98.3%)<br>❌ *GATE FAIL: SyntaxError / Symbol Dropped* | **3,784** (-79.9%) | **TokenSafe PASS**<br>Valid AST, target 100% intact |
| **requests** (`src/requests/sessions.py`)<br>Target: `Session.request` | 9,743 | 9,743 (0.0%) | 651 (-93.3%)<br>✅ *Heuristic match* | **2,849** (-70.8%) | **TokenSafe PASS**<br>Valid AST, target 100% intact |
| **fastapi** (`fastapi/routing.py`)<br>Target: `APIRouter.add_api_route` | 73,721 | 73,721 (0.0%) | 139 (-99.8%)<br>❌ *GATE FAIL: SyntaxError / Symbol Dropped* | **39,529** (-46.4%) | **TokenSafe PASS**<br>Valid AST, target 100% intact |
| **rich** (`rich/console.py`)<br>Target: `Console.print` | 28,675 | 28,675 (0.0%) | 585 (-98.0%)<br>❌ *GATE FAIL: SyntaxError / Symbol Dropped* | **7,710** (-73.1%) | **TokenSafe PASS**<br>Valid AST, target 100% intact |
| **httpie** (`httpie/core.py`)<br>Target: `main` | 2,933 | 2,933 (0.0%) | 266 (-90.9%)<br>✅ *Heuristic match* | **689** (-76.5%) | **TokenSafe PASS**<br>Valid AST, target 100% intact |
| **gin** (`context.go`, Go)<br>Target: `Context.Next` | 15,032 | 15,032 (0.0%) | 115 (-99.2%)<br>❌ *GATE FAIL: Unsupported Lang / Truncated* | **9,904** (-34.1%) | **TokenSafe PASS**<br>Native Tree-sitter Go grammar |
| **curl** (`lib/url.c`, C)<br>Target: `Curl_connect` | 23,246 | 23,246 (0.0%) | 204 (-99.1%)<br>❌ *GATE FAIL: Unsupported Lang / Truncated* | **5,343** (-77.0%) | **TokenSafe PASS**<br>Native Tree-sitter C grammar |
| **retrofit** (`Retrofit.java`, Java)<br>Target: `Retrofit.create` | 8,189 | 8,189 (0.0%) | 127 (-98.4%)<br>❌ *GATE FAIL: Unsupported Lang / Truncated* | **4,617** (-43.6%) | **TokenSafe PASS**<br>Native Tree-sitter Java grammar |

> **Key empirical takeaways:**
> - **Chisle scores 0.0% reduction on code reads**: its lifecycle hook hardcodes `const NEVER_COMPRESS = ['read', 'edit', 'write']` to avoid breaking diffs without an AST parser.
> - **token-optimizer failed 6 out of 8 zero-loss gates**: on Python files, its `structure_map.py` emits invalid pseudo-YAML text outlines and caps methods at 4 (`MAX_SKELETON_METHODS_PER_CLASS = 4`), discarding up to 56 methods including the target function. On Go, C, and Java, it performs blind regex truncation.
> - **TokenSafe achieves 34.1% to 79.9% real token reduction with a 100% Gate PASS rate**: using native Tree-sitter AST polyglot grammars, TokenSafe keeps 100% of the target function's executable body intact byte-for-byte, produces valid syntax, and enables 0ms bit-exact restoration via `#hash` and `expand_ref`.

## Architectural Comparison: TokenSafe vs. Competitors

| Capability | JayPokale / Chisle | alexgreensh / token-optimizer | TokenSafe (v4.1.3) |
|---|---|---|---|
| **Parsing & AST Engine** | None (Markdown rulesets only) | Regex & heuristic bracket lexers | **Native Tree-sitter AST (13 languages)** with zero-loss fallback |
| **Context Reversibility** | Irreversible (bash pipe cut) | Disk archiving with shell expand command | **Reversible Hash Stashing (`#hash` + `expand_ref` 100% byte recovery)** |
| **Integration Surface** | System prompt instructions | Claude Code & Codex hooks wrapper | **8-tool MCP Server (31-tool full profile) + universal proxy** (Cursor, Claude, Antigravity, Windsurf, Codex, Gemini) |
| **Pre-Git Security Guard** | None | None | **Sub-30ms interception**: blocks `.env` reads, hardcoded fallbacks in `os.environ.get`, & dangerous shell commands |
| **KV-Cache Prefix Locking** | None | Session cache hints | **Monotonic Append-Only Epoch Governor** (90.8% hit rate at 0.10x cached rate) |
| **Environment Context Tax** | None | Claude Code audit command | **`tokensafe doctor`**: S–F grading + multi-IDE redundant rule pruning (Ghost Tokens) |
| **Polyglot Language Scope** | Prompt-only | Python, TS/JS heuristics | **13 polyglot languages**: Python, TS, JS, Go, Rust, Java, C#, C, C++, PHP, Kotlin, Swift, Ruby |
| **Team FinOps & Telemetry** | None | Local SQLite database | **Local SQLite + Cloud Team Dashboard** (`measured` vs `estimated` audit trail) |

### Why token-optimizer Reports Smaller Token Numbers (and Why It Fails Zero-Loss Gates)

When running benchmarks on large repositories, developers often ask: *Why does token-optimizer show 317 tokens on Flask while TokenSafe shows 3,784 tokens?*

The answer lies in what each tool actually passes to the model:

1. **Pseudo-YAML vs. Executable Code:** `token-optimizer` replaces Python source code with a plain text outline (`lines: 1687\nimports (50):\nclasses (1): ...`). This is not valid Python syntax; running `ast.parse()` on it raises an immediate `SyntaxError`.
2. **Arbitrary Method Dropping:** In `structure_map.py`, token-optimizer enforces `MAX_SKELETON_METHODS_PER_CLASS = 4`. Flask's `App` class defines over 60 methods. token-optimizer took the first 4 methods and discarded the other 56 methods, including the exact target function `full_dispatch_request` the agent was supposed to inspect and edit!
3. **The Book Analogy:** Tearing out 98% of the pages in a novel and handing someone only a 4-line table of contents reduces token count by 98%, but completely destroys the chapter. If an agent cannot see the function body, it cannot fix bugs or generate valid diffs; it is forced to hallucinate code.
4. **TokenSafe's Zero-Loss Guarantee:** TokenSafe reduces Flask from 18,864 down to 3,784 tokens (-79.9%) using native Tree-sitter AST parsing. It preserves 100% of the target function's executable body byte-for-byte, keeps 1-hop typed caller contracts, produces 100% valid Python syntax, and allows any folded block to be recovered via `#hash` and `expand_ref`.
5. **Why Chisle Shows 0% on File Reads:** JayPokale/Chisle lacks an AST parser. To prevent models from hallucinating edits against missing code, its lifecycle hook hardcodes `const NEVER_COMPRESS = ['read', 'edit', 'write']`. As a result, reading code files (the largest source of context consumption) passes 100% uncompressed into context.

### Why Alternative Approaches Fall Short

1. **Prompt Engineering Alone (Chisle) Cannot Enforce Contracts:**
   Prompt rulesets like Chisle ("be concise", "caveman prose", "YAGNI code") rely entirely on the LLM's willingness to follow negative instructions. As context grows past 10–15 messages, models suffer *Lost in the Middle* amnesia, ignore prompt rules, and revert to dumping 2,000 lines of boilerplate. Furthermore, truncating bash command outputs via shell pipes permanently destroys tracebacks and compiler errors, causing agents to enter infinite repair loops.
2. **Heuristic Regex Slicing (token-optimizer) Breaks on Real Codebases:**
   Regex-based AST slicing fails when parsing modern polyglot codebases with nested generics (`<T extends Map<K, V>>`), decorators, async generators, and multi-line macros. TokenSafe uses **native C Tree-sitter grammars across 13 languages** with exact start/end byte offsets, eliminating bracket miscounts while preserving 1-hop caller contracts.
3. **The Zero-Loss Invariant (`#hash` & `expand_ref`):**
   Unlike tools that irreversibly discard folded content, TokenSafe hashes every compressed artifact into an 8-character anchor (`[TokenSafe folded: #a1b2c3d4 ...]`). Any agent can call `tokensafe:expand_ref('a1b2c3d4')` to retrieve 100% bit-exact original bytes in 0ms without re-running commands.
4. **Pre-Git Security vs. Blind Agents:**
   Autonomous coding agents frequently run `git add .` containing `.env` files or introduce hardcoded API keys as fallback parameters in environment lookups. TokenSafe is the only tool with an inline security guard that blocks both credential fallbacks and secret file reads locally before anything reaches LLM transcripts or git commits.

## Metrics Honesty

TokenSafe labels every savings event as one of:

- **`measured`**: the model literally received fewer bytes than the tool produced (sliced file reads, filtered command output, AST skeletons).
- **`estimated`**: the model received a compact artifact and saved tokens are counted against a reasonable baseline (architecture graph vs. a full repo crawl; folded history digest injected while raw history stays in context).

Totals always display the split (`X metered · Y est.`). When a live metric is missing, the UI shows `—` rather than a placeholder number. USD figures are derived approximations (`tokens × $1.5 / 1M`), not provider invoices. Full contract: **[METRICS.md](METRICS.md)**.

### Command accuracy (`tokensafe transcripts --accuracy`)

`tokensafe transcripts --accuracy [--json] [--session ID] [--path FILE]` scores how an
agent actually used its tools in a rollout: failed tool results, invalid `apply_edits`
payloads, repeated identical calls, exit codes masked by `cmd | tail`, raw `grep`/`find`
searches, `smart_read_file` share of reads, and panel restart loops. `--accuracy` is an
**outcome** number (a call that failed on bad input); shell-shape flags are reported
separately as `hygiene` in the metrics payload, because a piped test run is noisy, not
wrong. `--path` reads one file or directory and errors (exit 2) when it does not exist.

Shell-shape repairs run in PreToolUse: GNU `timeout` on macOS, `pkill -f` patterns that do
not compile, `runner | tail` pipelines that lose the exit code, and manual
`python -m unittest`. Hosts that can rewrite a command (Antigravity) get the corrected
line in place; hosts that can only deny (Claude Code, ZCode, Kimi) receive it in the deny
reason. `TOKENSAFE_COMMAND_REPAIR=0` disables the rules. Exact-slice repeat reads of an
unchanged file are answered with an `expand_ref` pointer instead of the bytes;
`TOKENSAFE_READ_DEDUPE=0` disables that.

## Pricing and 7-Day Team Trial

TokenSafe follows an open-core model: verify local context savings and guardrails on your own repo first, then roll out team caching, org policies, and per-seat ROI.

| Plan | Price | Monthly Allowance | Included Capabilities |
|---|---|---|---|
| **Developer Sandbox** | **$0** forever | **500,000 tokens / mo** | 13-language local AST slicer CLI, local secret & `.env` guard, SQLite & terminal dashboard |
| **Engineering Team** *(Recommended)* | **$29 / seat / mo** *(~$24 / seat / mo billed $290/yr)* | **Unlimited** | **7-Day Free Trial**, **shared team cache (L3 monorepo hits)**, org-wide guard & git leak shield, Friday per-seat ROI digest, centralized seat provisioning & revoke |
| **Enterprise & VPC** | **Custom** | **Unlimited** | Org audit log (guard forensics: who / what / when, CSV & SIEM export), central guard policies, self-hosted VPC proxy (private BYOK), zero-telemetry / air-gapped mode, SAML / OIDC SSO, dedicated onboarding & SLA |

*Working solo? [Individual Solo plans](https://tokensafe.dev#pricing) start at **$9 / mo** ($89 / yr).*

`7-Day Free Trial · Offline Ed25519 Seat Keys (TS2.*) · Zero Source Code Transmitted · Cancel anytime`

**[Start a 7-Day Team Trial](https://tokensafe.dev#pricing)** &nbsp;&nbsp; **[Run Free Locally](#install--agents)**

## FAQ

**Does my source code leave my machine?**
No. Slicing, guarding, compaction, and metrics run locally. The cloud receives only counters (token totals and event types), never file contents or prompts. Set `TOKENSAFE_TELEMETRY_DISABLED=1` to disable all telemetry sync; local features keep working. The one exception is the opt-in Review Gatekeeper semantic critic: when `semantic_critic.enabled` is true it sends a token-bounded, secret-redacted diff bundle to TokenSafe Cloud.

**How does offline license verification work?**
License keys are `TS2.*` tokens signed with Ed25519. Your client verifies the signature offline against an embedded public key and caches the result for up to an hour. Enforcement never requires a network round trip.

**What do `measured` and `estimated` mean?**
`measured` means the model literally received fewer bytes than the tool produced. `estimated` means savings are counted against a reasonable modeled baseline. The dashboard always shows the split and never invents numbers for missing data.

**What exactly does the $29/seat plan include?**
Unlimited compaction, the shared L3 monorepo cache, org-wide guard policies, the Friday per-seat ROI digest, and centralized seat provisioning and revocation. Billed annually it is $290/seat/year (~$24/seat/mo).

**Can we self-host?**
The Enterprise & VPC plan covers a private VPC deployment with BYOK provider keys, zero-telemetry / air-gapped mode, and SAML/OIDC SSO, deployed together with the TokenSafe engineering team: [corp@tokensafe.dev](mailto:corp@tokensafe.dev).

For local use, `tokensafe proxy` binds to `127.0.0.1` by default, because a reachable proxy without client authentication would relay your provider keys to anyone who can reach the port. To bind it on a non-loopback network interface, set `TOKENSAFE_HOST` and `TOKENSAFE_PROXY_TOKEN` (callers must send it) — without a token the proxy refuses to bind externally next to configured provider keys.

**What happens if a hook fails?**
All hook adapters fail open: an internal error never stalls your agent. Failures are logged locally so they can be reported and fixed, not silently swallowed.

## Reference

<details>
<summary><b>Local MCP tools (23)</b></summary>

| Tool | What it does |
|---|---|
| `get_architecture_graph` | Architectural hotspots, dependency topology, and God Nodes detection before multi-file reading (persisted in SQLite cache) |
| `get_api_surface` | Compact markdown map of all exported interfaces, classes, and types |
| `smart_read_file` | AST-skeletonized file read preserving a target symbol and 1-hop dependencies; `endpoint="POST /api/x"` resolves route → handler body + path + line range + whole-file version in one call; OpenAPI/Prisma/GraphQL/SQL auto-slice; lockfiles/CSV/TSV/SQL dump auto-reduction with reversible stash; a requested line range is paged from the top and cut at the end, naming the exact continuation |
| `smart_bundle` | 3–8 related symbols across files in one call: merged skeletons, deduplicated shared imports, unified 1-hop signatures |
| `scoped_search` | Sub-millisecond keyword and symbol search powered by native SQLite FTS5 trigram index with BM25 relevance ranking (<1ms) |
| `expand_ref` | Reversible stash expansion: recovers original un-truncated content by its 8-char hex hash anchor (`#a1b2c3d4`) without re-running tools; a large block comes back as pages (`offset`/`limit`) that no host truncates |
| `read_web_page` | Web reader & HTML-to-Markdown compactor: strips scripts, styles, navbars, and cookie banners (-80% to -95% tokens) |
| `optimize_image` | Downscales oversized visual assets (>1024px) via Pillow or macOS `sips`, saving 50–75% vision tokens |
| `prune_superseded` | Prunes obsolete intermediate tool reads that were superseded by subsequent edits or re-reads in long agent transcripts (-30-40% context) |
| `get_mistakes` | Anti-stuck persistent ledger: retrieves past dead-ends, loop guard trips, and git reverts to prevent repeating failed paths |
| `list_dir` | Clean directory tree without permissions, timestamps, or lockfiles |
| `slice_diff` | Unified diff slicing omitting lockfiles and minimizing context lines |
| `sanitize_command` | Per-stage shell command rewrites (`git push` --no-progress, `git commit` hook wrapping, bun/python/jest test folding, lockfile exclusions, bounded logs) |
| `guard_inspect` | Pre-flight security and hygiene audit for commands or code snippets |
| `context_budget` | Context window usage estimate with thresholds and recommendations |
| `compress_prompt` | Compiles a verbose developer prompt into a compact S-expression |
| `compact_conversation` | Folds a long agent transcript into a compact state ledger |
| `get_token_savings_metrics` | Cumulative token and cost savings analytics |
| `oumv_status` | Status, capabilities, and connection health of frontend/backend OUMV runtimes with hybrid fallback mode |
| `oumv_observe` | Progressive runtime observation (L0 pulse, L1 surface, L2 detail) with out-of-the-box static AST fallback. `path=<file>` observes that file offline: its symbols plus `file.version` (the OCC token) |
| `oumv_understand` | Query runtime causality, state dependencies, and backend route mappings |
| `oumv_mutate` | OCC-guarded source edits (`expectedVersion` from `observe` → `file.version`, path jail, syntax pre-flight, backup). A `symbol` edit splices that declaration only, with or without a live runtime |
| `oumv_verify` | Transactional verification and state invariant assertions |

Observation is free on every plan. The write tools (`oumv_mutate`, `oumv_preview`, `oumv_verify`, `oumv_build`) need Solo or higher: guest and free run OUMV's read-only profile, where those methods are absent and answer `-32601`.
</details>

<details>
<summary><b>Editing with <code>apply_edits</code></b></summary>

A hunk is `{target, replacement}` — or, without `target`, both `start_line` and `end_line` to replace exactly those lines (the cheapest edit: no old text to emit; the report names the lines it replaced). When a target misses, the error carries the diff against the closest block and the exact lines to retry on; `match_whitespace: true` applies at the block that differs only in whitespace.

</details>

<details>
<summary><b>Cloud MCP tools (13)</b></summary>

Endpoint: `https://api.tokensafe.dev/mcp`, auth `Authorization: Bearer <TS1./TS2. key>`.

| Tool | Access | What it does |
|---|---|---|
| `get_public_stats` | Public | Aggregate product statistics |
| `check_latest_version` | Public | Latest published version and update banner |
| `get_setup_instructions` | Public | Copy-paste MCP snippets per agent |
| `search_docs` | Public | Search public documentation |
| `get_license_status` | Licensed | Active tier, seat, and trial state |
| `get_team_metrics` | Licensed | Team savings metrics with `measured` / `estimated` split |

| `team_cache_lookup` | Licensed | Shared L3 team cache lookup |
| `team_cache_store` | Licensed | Shared L3 team cache store |
| `list_invoices` | Licensed | Billing history |
| `generate_team_seat` | Licensed | Provision a signed `TS2.*` seat key |
| `revoke_team_seat` | Licensed | Revoke an active seat key |
| `preview_weekly_digest` | Licensed | Preview the Friday team ROI digest |
</details>

<details>
<summary><b>Full CLI reference</b></summary>

`tokensafe help` is generated from the command registry (`tokensafe/command_registry.py`),
so it is always the current list. `tokensafe help <command>` and
`tokensafe <command> --help` print usage, aliases and examples for one command —
this README no longer carries a second copy that can drift.

```text
tokensafe help                 every command, grouped by task
tokensafe help review          one command in detail
```

| Task | Commands |
|---|---|
| Savings & health | `stats`, `savings --json`, `status`, `budget`, `usage --session ID` |
| Context work | `wrap "<cmd>"`, `tests`, `expand-ref <hash>`, `doctor`, `skills`, `prune` |
| Code intelligence | `search`, `index`, `graph`, `map`, `skeleton`, `guard` |
| Sextant runtime | `dev`, `inject`, `integrate`, `adapters`, `oumv doctor`, `run-backend` |
| Review Gatekeeper | `review`, `review status --json`, `review waive`, `review rollout` |
| Account | `login`, `license`, `activate`, `booster`, `sync`, `update` |
</details>

### Two layers: MCP and proxy

TokenSafe ships two layers, and they cover different agents.

**Layer 1 — MCP + hooks + rules.** The tools (`scoped_search`, `smart_read_file`, `apply_edits`, `repo_map`, `session_context`, `oumv`, `run_helper`), the lifecycle hooks, the global rules and the skills. This layer needs no base-URL change, so it works in every host TokenSafe detects: Antigravity, Claude Desktop, Cursor, Grok Build, Windsurf, Cline/Roo, Claude Code, Codex, Copilot, ZCode, Kimi Code.

**Layer 2 — the local proxy** on `127.0.0.1:8765`. It does the work that only an HTTP hop can do: fold aged tool results in flight, fold catalogs and aged thinking, stage the ingress prompt, clamp effort, govern epoch rollover, prune cold tools, normalise the prompt cache, and route a model to its provider. It runs only for agents whose LLM traffic actually reaches it — an agent with no configurable base URL gets Layer 1 and nothing from Layer 2.

```bash
tokensafe proxy on      # installs a keep-alive daemon (launchd/systemd/Task Scheduler), wires every agent it safely can
tokensafe proxy status  # health, wired agents, model routes, last traffic
tokensafe proxy off     # rollback: removes every wiring it added (previous values restored)
```

`on` rewires an agent only after a verified `/health` answer, so a dead proxy never bricks one; every change is backed up for `off`. `install` and `update` assert the proxy by default (`TOKENSAFE_PROXY_DISABLED=1` opts out).

| Agent | Layer 1 (MCP/hooks/rules) | Layer 2 (proxy) |
|---|---|---|
| Claude Code | ✅ | ✅ auto — `ANTHROPIC_BASE_URL=http://127.0.0.1:8765` in `~/.claude/settings.json` |
| ZCode | ✅ | ✅ auto — a TokenSafe clone of every enabled provider and a model route per custom provider. Account plans (Start Plan, Coding Plan) are left direct: their gateway serves only the official ZCode client |
| Codex CLI | ✅ | ✅ auto — a labelled `[model_providers.tokensafe]` block in `~/.codex/config.toml` (`wire_api = "responses"`), `model_provider = "tokensafe"`, and a route for the configured model |
| Cursor / Grok Build | ✅ (one shared `.cursor/mcp.json`; Grok Build is the same app) | ✅ auto while the app is closed: the base URL is written into its state store. It only matters once you turn on **Use OpenAI API Key** and paste your key once in Settings → Models — TokenSafe sets the URL, never that switch, because a key it cannot see would break a working setup. Cursor's bundled models go through Cursor's backend and cannot be proxied |
| Cline / Roo Code, Aider | ✅ | ⚠️ manual: OpenAI-compatible base URL `http://127.0.0.1:8765/v1` |
| Windsurf, Copilot, Claude Desktop | ✅ | ❌ subscription auth, no base-URL override |
| Antigravity | ✅ (plugin, hooks, rules) | ❌ model traffic goes through your Google account |
| Kimi Code | ✅ (plugin, hooks, rules) | ❌ no base-URL wiring in the engine |

On Windows there is no daemon backend yet: `proxy on` registers the routes and says so, and the proxy runs only while `tokensafe proxy` is open in a terminal.

**Custom providers go through the proxy by model name.** A provider the host defines itself (ZCode's "custom provider", an aggregator, a self-hosted gateway) can keep its API key encrypted, so the installer cannot fingerprint it and cannot clone it. Point that provider's base URL at `http://127.0.0.1:8765` and map the model to its upstream — the request keeps your own key, TokenSafe only sees the traffic:

```bash
tokensafe proxy route add --model deepseek-chat --upstream https://api.deepseek.com/v1
tokensafe proxy route list
tokensafe proxy route remove --model deepseek-chat
```

A base URL is enough: the proxy appends the endpoint (`…/v1` → `…/v1/chat/completions`, `…/anthropic` → `…/v1/messages`). The match is on the exact model id sent by the host. A wired proxy with no route for a request **answers 502 with the command to fix it** instead of forwarding to the default upstream (`TOKENSAFE_ALLOW_UNROUTED=1` restores the old fallback), and a route that names the proxy itself is refused rather than looping. `tokensafe proxy status` prints the wired agents, the model routes and the age of the last proxied request, and warns when the daemon is up but nothing has reached it.

**ZCode account plans are not proxied.** The Start Plan and the Individual/Team Coding Plan are `account:*` providers of the ZCode app, served by its own gateway — which answers anything but the official ZCode client with `405 Unsupported client`. `install`, `update` and the Windows Setup leave every plan direct. 5.17.3 pointed the plans at the proxy; the next `install`, `update` or `proxy on` takes that overlay out — restart ZCode afterwards if `tokensafe proxy status` still names a plan on the proxy.

Full per-agent steps: [docs/PROXY.md](docs/PROXY.md).

What runs where:

- **Proxy-only (A/B/D)**: Tool Result Ledger (folds aged tool results in-flight, `TOKENSAFE_TOOL_LEDGER=0` to disable), session-stable cold-tool pruning (opt-in: `TOKENSAFE_TOOL_PRUNING=1`, `TOKENSAFE_TOOL_PRUNE_KEEP`, `TOKENSAFE_TOOL_PRUNE_ALLOWLIST`), managed-cloud history distillation (paid, opt-in: `TOKENSAFE_HISTORY_DISTILL=1`).
- **Hooks (all agents)**: PostToolUse stdout compaction, PreToolUse shell/secret guards, Output Guard metering full-file rewrites (it runs after generation, so it never blocks for token reasons; `TOKENSAFE_OUTPUT_GUARD=enforce` restores deny/ask), prompt compaction, history folding.
- Folded originals are archived under `~/.tokensafe/data/tool_ledger/` and every fold carries a deterministic re-hydration anchor — nothing is destroyed, and already-folded results are never re-processed (KV-cache stable).

### OUMV Retrofit: Universal Agent Runtime & Progressive Adoption

TokenSafe integrates with the [OUMV Protocol](https://github.com/tokensafe-dev/oumv) (**Observe, Understand, Mutate, Verify**), providing AI coding agents with a structured, machine-readable interface to existing web and backend applications without requiring framework migrations.

- **Out-of-the-Box Stack Detection**: TokenSafe automatically detects your application stack (`package.json`, `go.mod`, `pyproject.toml`, Vite, Next.js, FastAPI, Gin) and configures agent tooling dynamically.
- **Level 1 Static AST Fallback**: When live dev-servers are offline, `oumv_observe` and `oumv_understand` gracefully fall back to zero-config static AST component trees and route maps with evidence tracking.
- **Consolidated Adapters**:
  - **Frontend**: `tokensafe-ui/react`, `tokensafe-ui/vue`, and the zero-footprint Vite bridge (`tokensafe-ui/vite`) that also serves Solid (`--framework solid`) and Angular (`--framework angular`, Vite/Analog dev server), with a session token stored in the per-workspace descriptor (`~/.tokensafe/runtimes/<hash>.json`, mode 0600).
  - **Backend**: Go (`gin`, `chi`, `stdhttp`), Node (`express`, `fastify`, `next`, `elysia`), Python (`fastapi`, `starlette`, `flask`, `django`), ASP.NET Core and the JDK/PHP sidecars in [`tokensafe-backend`](https://github.com/tokensafe-dev/tokensafe-backend) — eighteen manifests in the [OUMV adapter matrix](https://github.com/tokensafe-dev/oumv/blob/main/docs/ADAPTERS.md), every claim backed by a committed certificate.
- **Guarded Mutations, Enabled by Default**: `oumv_mutate` works out of the box on Solo and above and guards every write — mandatory OCC `expectedVersion`, workspace path jail, syntax pre-flight, backup of previous bytes. Opt out with `permissions.mutate: false` in `.tokensafe/oumv.json`.
- **Automatic Wiring CLI**: `tokensafe inject` activates every detected app (Vite wrapper, Python autoload, marker-delimited Go/.NET lines), `tokensafe inject --revert` undoes every patch and restores pre-existing files, and `tokensafe oumv doctor` reports readiness with blocking reasons.
- **Greenfield Recipes**: `tokensafe create <name> --template react-fastapi|react-go|vue-gin|fastapi|gin` generates a normal project in your stack with OUMV already wired.

More documentation: [docs/OUMV.md](docs/OUMV.md) · [docs/AGENT_SETUP.md](docs/AGENT_SETUP.md) · [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) · [docs/API.md](docs/API.md) · [METRICS.md](METRICS.md)

## Development and License

The client runs on CPython 3.10+ with `cryptography>=49.0.0` as its only *required* runtime dependency for Ed25519 license checks and fail-closed RS256 session verification. `tree-sitter` grammars and `Pillow` (13+, Python 3.11+) are optional accelerators with stdlib fallbacks, so the engine still slices, guards, and records metrics when they are absent. If no Python 3.10+ exists, the npm launcher downloads a pinned, SHA-256-verified CPython into `~/.tokensafe/runtime`; all AST slicing, SQLite metrics, MCP tooling, and guardrails run on the standard library ([details](docs/AGENT_SETUP.md#6-runtime-dependencies)).

```bash
# Run the project's test suite (auto-detects package.json/go/pytest; full: --traceback / -v)
tokensafe tests
```

- Contributing: [CONTRIBUTING.md](CONTRIBUTING.md)
- Security policy and vulnerability reporting: [SECURITY.md](SECURITY.md)
- Metrics and honesty contract: [METRICS.md](METRICS.md)
- Trademark policy and certification mark rules: [TRADEMARK.md](TRADEMARK.md)

Apache-2.0 for versions 4.7.0 and newer. Versions up to and including 4.6.4 were released under MIT and remain MIT forever — that grant cannot be withdrawn, and those tags stay forkable.

Commercial licenses are available for self-hosted B2B and enterprise VPC deployments, support and indemnity. Questions: [corp@tokensafe.dev](mailto:corp@tokensafe.dev) · [tokensafe.dev](https://tokensafe.dev)

"TokenSafe" and "OUMV Certified" are trademarks of Oleg Savelev. Apache-2.0 section 6 excludes trademark rights: the code is open, the names are not.
