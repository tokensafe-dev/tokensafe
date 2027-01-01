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
  <b>Stop wasting context. Start verifying changes. Review only what matters.</b>
</p>

<p align="center">
  TokenSafe is an integrated infrastructure platform for AI coding agents. <b>Context</b> cuts what your agent reads. <b>Sextant</b> lets it observe, change and verify the running application. <b>Review Gatekeeper</b> sends human attention only to the changes that carry meaningful risk.<br>
  One local install. Works with the agent you already use.
</p>

<p align="center">
  <a href="https://github.com/tokensafe-dev/tokensafe/actions/workflows/test.yml"><img src="https://img.shields.io/github/actions/workflow/status/tokensafe-dev/tokensafe/test.yml?branch=main&label=tests&style=flat-square&color=10B981" alt="Tests"></a>
  <a href="https://www.npmjs.com/package/tokensafe"><img src="https://img.shields.io/npm/v/tokensafe.svg?color=38BDF8&style=flat-square" alt="npm"></a>
  <a href="https://www.npmjs.com/package/tokensafe"><img src="https://img.shields.io/npm/dw/tokensafe.svg?color=10B981&label=npm%20downloads&style=flat-square" alt="npm downloads"></a>
  <a href="https://pypi.org/project/tokensafe/"><img src="https://img.shields.io/pypi/v/tokensafe.svg?color=38BDF8&style=flat-square" alt="PyPI"></a>
  <a href="https://github.com/tokensafe-dev/tokensafe/stargazers"><img src="https://img.shields.io/github/stars/tokensafe-dev/tokensafe?style=flat-square&color=334155" alt="Stars"></a>
  <a href="https://github.com/tokensafe-dev/tokensafe/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-0F766E?style=flat-square" alt="License"></a>
  <a href="https://tokensafe.dev/pricing"><img src="https://img.shields.io/badge/Team_Trial-7_Days_Free-10B981?style=flat-square" alt="Trial"></a>
  <a href="https://glama.ai/mcp/servers/tokensafe-dev/tokensafe"><img src="https://glama.ai/mcp/servers/tokensafe-dev/tokensafe/badges/score.svg" alt="Glama MCP score"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> &bull;
  <a href="#how-tokensafe-works">How it works</a> &bull;
  <a href="#key-capabilities">Capabilities</a> &bull;
  <a href="#architecture">Architecture</a> &bull;
  <a href="https://tokensafe.dev/bench">Benchmarks</a> &bull;
  <a href="https://tokensafe.dev/blog">Guides</a> &bull;
  <a href="#pricing">Pricing</a> &bull;
  <a href="https://tokensafe.dev/docs">Docs</a> &bull;
  <a href="https://glama.ai/mcp/servers/tokensafe-dev/tokensafe">Glama MCP</a> &bull;
  <a href="https://tokensafe.dev">Website</a>
</p>

---

> **Name note.** TokenSafe here means LLM tokens: the engine cuts what an AI coding agent reads. It is unrelated to [`ampactor-labs/tokensafe`](https://github.com/ampactor-labs/tokensafe), a Solana token-safety analyzer that shares the name.

## The problem

AI coding agents are becoming capable enough to edit real production code, but three connected engineering problems still limit their usefulness:

1. **Wasted context.** Agents read whole files and oversized logs to find a few relevant lines, repeatedly re-read unchanged material, and drag lockfiles, generated schemas and verbose tool output into the prompt. The signal gets diluted and the bill goes up.
2. **No runtime awareness.** Reading source code is not the same as knowing how the application behaves. An agent can edit a route and report "done" without ever seeing the live request fail, the UI state break, or a caller change shape.
3. **Review overhead.** AI-generated changes arrive faster than a team can inspect them. When every diff gets the same manual attention, the one migration, auth or billing change that needs a senior engineer is buried in routine churn.

These problems reinforce each other. Better context does not prove an edit works; runtime verification does not remove the need to review risky changes; and a review gate is only useful if it can see the same dependency graph and runtime contract the agent used.

## How TokenSafe works

TokenSafe addresses those problems with three capabilities that share one local engine, one installation and one data store:

| Capability | Responsibility | Primary surface |
|---|---|---|
| **Context** | Give the agent the relevant slice of the repository, search results, logs and history — not the whole thing. | MCP tools, lifecycle hooks, CLI, local proxy |
| **Sextant** | Connect the agent to the running application to observe state, understand impact, mutate safely and verify the result. | `oumv` MCP tool, `tokensafe dev`, `tokensafe run-backend`, `tokensafe inject` |
| **Review Gatekeeper** | Classify a diff by real engineering risk and route only the risky parts to a human. | `tokensafe review`, pre-PR hooks, GitHub App, GitLab |

### One workflow

1. **Give the agent the right context.** `smart_read_file`, `scoped_search`, `repo_map` and the command sanitizers narrow every read and command to the material that matters. The same AST graph and repository index built here is reused by the other two capabilities.
2. **Let the agent understand and verify the running app.** Sextant attaches to the stack you already use, exposes its routes, components and state through OUMV (Observe, Understand, Mutate, Verify), and gives the agent a way to check the real result instead of trusting its own diff.
3. **Focus human attention on risk.** Review Gatekeeper uses the graph and callers to score each change, runs the local gate (secrets, syntax, project tests, optional runtime verification), clears routine changes through guardrails, and puts Tier 1/Tier 2 changes in front of a reviewer with a compact brief.

```text
                         ┌──────────────── TokenSafe local engine ────────────────┐
                         │                                                       │
  AI coding agent ──────►│  Context  ── AST slicing, search, graph, sanitize,    │
  (MCP + hooks + rules)  │             guard, memory, context governance          │
        │                │                                                       │
        │                │  Sextant  ── OUMV adapters ◄──► your running app      │
        │                │             Observe · Understand · Mutate · Verify    │
        ▼                │                                                       │
  git push / PR ────────►│  Review Gatekeeper ── risk tiering, local pre-PR gate │
                         │                        GitHub App / GitLab brief      │
                         └───────────────────────────────────────────────────────┘
                                              │
                                              ▼
                               human review only on Tier 1 / Tier 2
```

Together the three are more useful than as isolated tools: they share the repository graph, the guard rules, the local SQLite store and the same install. Sextant's runtime contract gives Review Gatekeeper a live verification signal; Context's graph tells both where a change actually lands.

## Key capabilities

### Context — less wasted context

| Capability | What it does | Surface |
|---|---|---|
| **AST-aware code slicing** | Returns a target symbol or line range plus 1-hop callees/callers; folds unrelated bodies into typed signatures. Tree-sitter grammars cover 13 languages with a deterministic stdlib fallback. | `smart_read_file`, `smart_bundle`, `tokensafe skeleton` |
| **Repository search** | Scope-bounded keyword/symbol search over a SQLite FTS5 trigram index with BM25 ranking; batch up to 20 heterogeneous queries. | `scoped_search`, `batch_search`, `tokensafe search` / `index` |
| **Architecture context** | Maps dependency hubs (God Nodes) and exported interfaces; answers dependency queries without crawling files. | `repo_map`, `get_architecture_graph`, `get_api_surface`, `query_dependency` |
| **Structured edits with verification** | Array hunks (exact target or line range), whole-line moves/deletes, boundary-aware renames; after an edit, runs the command the project itself declares and returns the verdict in the same call. | `apply_edits`, `edit_file`, `delete_range`, `move_range`, `rename_symbol`, `verify="auto"` |
| **Output and command compaction** | Strips lockfile/generated noise, forces run-once test mode (`CI=true` and runner flags), preserves exit codes, returns failing assertions instead of thousands of passing lines. | `sanitize_command`, `slice_diff`, `tokensafe wrap`, `tokensafe tests` |
| **Context governance** | Tracks window usage, compacts long transcripts, prunes superseded reads, stages long prompts with a recoverable TOCP summary, remembers decisions and recalls prior transcripts. | `session_context`, `tokensafe recall`, `tokensafe memory`, `tokensafe ingress` |
| **Secret and unsafe-edit guard** | Deterministic checks that block `.env` reads, credential fallbacks, TLS-verification bypasses, SQL string interpolation and destructive commands before they reach the model or disk. | `guard_inspect`, PreToolUse hooks, `tokensafe guard` |
| **Reversible folding** | Every prose/block fold carries an 8-character hash anchor; exact original bytes are recovered without re-running the tool. | `expand_ref`, `tokensafe expand-ref` |
| **Web, image and out-of-context compute** | Converts HTML to Markdown, downsizes oversized images before vision, and runs bounded Python over repository files without putting inputs into context. | `read_web_page`, `optimize_image`, `run_helper` |
| **Code-aware Mistakes Ledger** | Records dead-ends with file/symbol hashes and commit anchors; auto-resolves on code edits, batched `git diff` changes, sibling command success, and signed `TEAM_MISTAKE` tombstones, with anti-noise TTL decay for unanchored CLI errors. | `session_context(action='mistakes')`, hooks |
| **Local proxy layer** | For agents whose model traffic reaches a local base URL: folds aged tool results in flight, normalizes prompt-cache prefixes, governs epoch rollover, prunes cold tools, routes models. | `tokensafe proxy` |

Deep mechanics (language matrix, cache tiers, governor, edit pipeline) are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/PROXY.md](docs/PROXY.md).

### Sextant — runtime awareness and verification

Sextant is the OUMV runtime shipped with TokenSafe. **OUMV** is the protocol — **Observe, Understand, Mutate, Verify** — and Sextant is its implementation and adapter set. It attaches to the stack you already use; there is no TokenSafe framework to adopt.

| OUMV step | What the agent can do |
|---|---|
| **Observe** | Read the running app progressively: L0 pulse, L1 surface, L2 detail, L3 handler/source, L4 traces, plus a static offline fallback when no dev server is running. |
| **Understand** | Trace runtime causality, state dependencies, callers, backend route mappings and cross-service/federated links (`TOKENSAFE_SERVICES`, `.tokensafe/federation.json`, OpenAPI/Protobuf/GraphQL and async brokers) before editing. |
| **Mutate** | Apply guarded source edits with mandatory OCC `expectedVersion`, workspace path jail, syntax pre-flight and a backup of previous bytes — or edit files without a runtime. |
| **Verify** | Run `rollback` or disposable `ephemeral` DB sandbox checks, auto-contract / `autoExpect` / `autoGolden` drift checks, outbound HTTP/broker side-effect guards (`fail_closed` / `record_stub`), auto A/B escalation (`verify_control_ab` with `faultOrigin`), distributed `verify_chain`, and `tokensafe oumv audit`. |

**Supported stacks** — 18 certified adapters, with per-framework readiness statuses:

| Layer | Stacks | Activation |
|---|---|---|
| Frontend | React 18/19, Vue 3, Solid, Angular 20+ (Vite / Analog) | `tokensafe dev` — zero repository footprint |
| Full-stack / Node | Next.js (App Router) | `tokensafe inject` — generated route files + browser bridge |
| Python backend | FastAPI, Starlette | `tokensafe run-backend uvicorn ...` — global import hook, no repo change |
| Python backend | Flask, Django | explicit `mount_tokensafe(...)` in the app factory / `wsgi.py` (`manual`) |
| Go backend | Gin, Chi | `tokensafe inject` — one marker-delimited `AutoMount` line + module dependency, revertible |
| Go backend | net/http | `manual` — the adapter owns the mux; `inject --status` prints the recipe |
| Node backend | Express, Fastify, Elysia (Bun) | `tokensafe inject` — one line, revertible |
| .NET / JVM / PHP | ASP.NET Core, Spring Boot, Laravel / Symfony (shared PHP sidecar) | `tokensafe inject` / `run-backend` — cached, pinned package, or sidecar |

Without a live runtime, `oumv` degrades deliberately: `status` reports `DISCONNECTED`, `observe`/`understand` answer from the static graph, and `verify` returns a labelled static subset (`OFFLINE_STATIC_VERIFY`) instead of failing. Observation is free on every plan; the write path (`oumv_mutate`, `oumv_preview`, `oumv_verify`, `oumv_build`) requires Solo or higher.

Full stack matrix and mount recipes: [docs/OUMV.md](docs/OUMV.md).

### Review Gatekeeper — risk-based human oversight

Review Gatekeeper is not an AI code-review comment generator. It is a deterministic risk router that decides where human attention is needed.

| Piece | Behaviour |
|---|---|
| **Risk Router** | Classifies a diff into **Tier 0** (auto-merge eligible), **Tier 1** (fast-track review) or **Tier 2** (deep human review). Hard escalators are never softened by a low score: critical paths, CI/infra and policy edits, schema/migrations, removed public symbols and any failing gate. |
| **Local pre-PR gate** | Runs guard/secret scan, syntax check, the project-declared test command and optional OUMV verification; GitHub path also folds existing CI status. Decisions are pinned to `head_sha` and `diff_hash`. |
| **Pre-PR hook and hosts** | In enforce mode, blocks `git push` / `gh pr create` with a compact fix list. GitHub App publishes one Check Run and a sticky 1-screen brief per PR; a self-hosted GitLab path handles MRs. |
| **Staged rollout** | Auto-merge is earned: default `report` (label only) → `approval` (CODEOWNER approval required) → `full`. A per-repo freeze is one command away. |
| **Audit and evidence** | Hash-chained decision records (`review audit verify` detects tampering), SIEM export, bounded audited waivers, and a Tier 0 precision / measured-ROI report that only becomes `measured` past the configured sample size. |

Configuration is committed in `.tokensafe/review.json`; defaults are fail-safe (`dry_run`, `report`). Setup and threat model: [docs/REVIEW_GATEKEEPER.md](docs/REVIEW_GATEKEEPER.md); audit contract: [docs/REVIEW_AUDIT.md](docs/REVIEW_AUDIT.md).

### Available today vs. planned or limited

**Available now:** the Context tool set, hooks and proxy layer; Sextant adapters listed above; Review Gatekeeper on Team and Enterprise plans.

**Planned or explicitly limited** (reported honestly rather than patched over):
- OUMV adapters for Svelte, NestJS, Hono, Koa, Go/Echo and Rails are `planned` — the routing brief routes those repos to Context's search/read tools instead.
- Go `net/http`, Flask and Django are certified but `manual` (the host must be wrapped explicitly); Angular requires a Vite/Analog dev server, not `ng serve`.
- The Windows proxy has no keep-alive daemon backend yet — `tokensafe proxy` runs in the foreground.
- Hosts with no context-injection surface (Cursor, Codex, Claude Desktop, Windsurf, Cline/Roo, Copilot) get MCP tools, rules, transcript recall and the fallback compaction detector, but not hook-injected digests.
- The Review Gatekeeper semantic critic is opt-in and off by default; when enabled it sends a token-bounded, secret-redacted diff bundle to TokenSafe Cloud.

## Architecture

### Local-first engine

The engine runs on your machine as a local process, invoked by the agent's MCP configuration or by the CLI:

- **Runtime:** CPython 3.10+ (3.11+ recommended). `cryptography>=49.0.0` is the only required dependency (Ed25519 license verification, RS256 session verification). `tree-sitter` grammars (13 languages) and `Pillow` are optional accelerators; without them the slicer and guard fall back to stdlib parsers.
- **No Python?** The npm launcher provisions a pinned, SHA-256-verified CPython 3.12 build into `~/.tokensafe/runtime` from `bin/python-runtime.json`. Opt out with `TOKENSAFE_NO_DOWNLOAD=1`; override with `TOKENSAFE_PYTHON=/path/to/python3`; relocate with `TOKENSAFE_HOME`.
- **State:** SQLite metrics, caches, memory and backups live under `~/.tokensafe/data` (override with `TOKENSAFE_DATA_DIR`). Runtime descriptors live in `~/.tokensafe/runtimes/`, injection backups in `~/.tokensafe/inject/`.
- **Hooks fail open:** an internal error in a hook adapter never stalls your agent; failures are logged locally.

### Two layers

| Layer | What it covers | How it reaches the agent |
|---|---|---|
| **MCP + hooks + rules** | `tokensafe:` MCP tools, lifecycle hooks, global rules, skills | MCP server entry in the host's config — no network path involved |
| **Local proxy** (`127.0.0.1:8765`) | tool-result ledger, catalog/aged-thinking folds, opt-in ingress staging, effort clamp, epoch governor, cold-tool pruning, prompt-cache normalization, model routing, OUMV brief, Team Cache/Memory | the agent's model base URL or provider entry points at the proxy |

An agent can have every TokenSafe MCP tool and still send LLM traffic somewhere TokenSafe never sees — Layer 2 applies only when its traffic reaches the proxy. See [docs/PROXY.md](docs/PROXY.md) for per-agent wiring, model routes and safe rollback (`tokensafe proxy off` restores previous values).

### MCP tool surface

The server advertises **12 consolidated tools by default** (`smart_read_file`, `scoped_search`, `apply_edits`, `edit_file`, `delete_range`, `move_range`, `rename_symbol`, `repo_map`, `session_context`, `oumv`, `review_gatekeeper`, `run_helper`). Two opt-in profiles trade surface for schema tax: `TOKENSAFE_MCP_PROFILE=lean` (6 tools) and `full` (every legacy tool name). Legacy names remain callable regardless of the advertised profile.

### What runs locally and what uses external services

| Runs locally | Uses TokenSafe Cloud (optional) |
|---|---|
| Slicing, AST/code graph, FTS index, search, sanitizers, guard, MCP server | Team dashboard, per-seat ROI digest, Team Cache and Team Memory sharing |
| Metrics SQLite, context budget, memory, transcript recall, proxy | Billing, seat provisioning/revocation, license portal |
| Sextant adapters and OUMV runtime (`/__oumv/rpc`) | Cloud MCP endpoint (`https://api.tokensafe.dev/mcp`, Bearer license key; 4 public tools + 8 license-gated) |
| Review Router, local gate, audit chain, GitHub/GitLab posting | GitHub App / GitLab API calls from your configured repository; opt-in semantic critic |
| Offline Ed25519 license verification (cached up to 1 h) | — |

### OUMV's role

OUMV is the **protocol**; Sextant is its runtime implementation inside TokenSafe; Review Gatekeeper and the Context graph consume OUMV output. The protocol specification and adapter certificates live in the separate [tokensafe-dev/oumv](https://github.com/tokensafe-dev/oumv) repository and [tokensafe-backend](https://github.com/tokensafe-dev/tokensafe-backend). OUMV does not replace TokenSafe's Context tools — when a repository's stack is not supported, the routing brief tells the agent to use search/read tools instead of probing a runtime that does not exist.

## Quick start

**Prerequisites:** macOS, Linux or Windows; a supported coding agent; CPython 3.10+ *or* Node.js (the npm launcher provisions its own Python runtime when needed). Git is needed for repository-aware features.

```bash
# macOS / Linux / Git Bash — no Python or Node required
curl -fsSL https://tokensafe.dev/install.sh | bash

# Node (any OS)
npx -y tokensafe

# Python / PyPI
pip install tokensafe && tokensafe
```

On Windows, download and run the installer (currently unsigned — SmartScreen may ask; choose **More info → Run anyway**):
`https://github.com/tokensafe-dev/tokensafe/releases/latest/download/TokenSafe-Setup.exe`

The installer detects which agents live on your machine, registers the MCP server, adds rules, and wires lifecycle hooks where the host supports them. Bare `npx -y tokensafe` starts this installer; `tokensafe install` does the same explicitly.

```bash
tokensafe login     # device-code browser login; stores the free license locally (500k tokens/mo with an account; 50k anonymous)
tokensafe status    # one-screen health check: hooks, savings, tier, cloud sync
tokensafe doctor    # audit MCP/skill/rules overhead, hook capabilities, config issues
tokensafe panel     # optional loopback-only browser panel: measured savings, projects, OUMV readiness, commands
```

Restart your agent host so the new MCP server and hooks load. For per-agent configuration and manual snippets, see [docs/AGENT_SETUP.md](docs/AGENT_SETUP.md).

### Optional: attach Sextant to your app

```bash
tokensafe inject --status    # plan: what is detected, what is wired, exact commands
tokensafe inject             # apply every detected app (config, adapter lines, Python hook)
tokensafe dev                # frontend: start the app's Vite dev server with the bridge (zero repo footprint)
tokensafe run-backend uvicorn app:app --reload   # FastAPI with the autoload hook
tokensafe oumv doctor        # readiness: adapter installed? runtime live? blocking reasons?
tokensafe inject --revert    # undo every patch and restore pre-existing files
```

### Optional: enable Review Gatekeeper

```bash
tokensafe review init        # writes .tokensafe/review.json in dry_run / report mode
tokensafe review             # shadow verdict for the working tree or branch
tokensafe review status      # license, mode, rollout stage, ROI
tokensafe review mode enforce   # let pre-PR hooks block push / PR create from now on
```

## Integrations

Only verified integrations are listed. See [docs/AGENT_SETUP.md](docs/AGENT_SETUP.md) for exact paths and per-agent steps.

| Agent | MCP + rules | Lifecycle hooks | Proxy layer |
|---|---|---|---|
| **Claude Code CLI** | ✅ | ✅ SessionStart, UserPromptSubmit, PreToolUse, PreCompact, PostCompact, statusline | ✅ auto (`ANTHROPIC_BASE_URL`) |
| **Cursor** / **Grok Build** | ✅ shared `.cursor/mcp.json` | ✅ beforeShellExecution, beforeReadFile | ✅ auto when app is closed (OpenAI API-key mode only) |
| **OpenAI Codex** | ✅ `~/.codex/config.toml` | — | ✅ auto (`model_providers.tokensafe`) |
| **Google Antigravity** | ✅ plugin + skills | ✅ | — |
| **ZCode (Z.ai Code)** | ✅ | ✅ | ✅ auto for non-account providers; account plans stay direct |
| **Kimi Code** | ✅ native plugin | ✅ | — |
| **Claude Desktop** | ✅ | — | — |
| **Windsurf** | ✅ + global rules | — | — |
| **Cline / Roo Code** | ✅ | — | manual (OpenAI-compatible base URL) |
| **GitHub Copilot** | ✅ | — | — |
| **Gemini CLI** | ✅ | — | — |
| **ChatGPT** | ✅ cloud connector (4 public tools; no auth for public tools) | — | — |
| **Aider** | — | — | manual (OpenAI-compatible base URL) |

Sextant adapter stacks are listed under [Key capabilities](#key-capabilities); Review Gatekeeper hosts are GitHub App and self-hosted GitLab.

## Benchmarks and evidence

Every TokenSafe savings event is labelled **`measured`** (the model received fewer bytes than the tool produced) or **`estimated`** (savings against a modelled baseline such as a full repo crawl). The split is always shown; missing data renders as `—`, never as an invented number. Full contract: [METRICS.md](METRICS.md).

### Real-repository benchmark

Fifteen popular repositories across 10+ languages, cloned at HEAD. Scenarios are pre-registered before measurement; every token is counted with a calibrated BPE tokenizer on real bytes; deterministic **zero-loss gates** disqualify any scenario whose output would drop the target symbol or fail to parse. Selected rows from a 225-scenario pass (197 passed their gates, 0 gate failures, and 28 skipped cases are published with reasons in the full table):

| Repo | Scenario | Baseline tokens | TokenSafe tokens | Reduction | Gate |
|---|---|---:|---:|---:|:---|
| lodash (JS) | Symbol read (AST skeleton) | 460,083 | **1,225** | **-99.7%** | PASS |
| lodash (JS) | Architecture discovery | 480,739 | **162** | **-100.0%** | PASS |
| fastapi (Py) | Architecture discovery | 110,033 | **166** | **-99.8%** | PASS |
| fastapi (Py) | Junk-read guard (`uv.lock`) | 375,986 | **866** | **-99.8%** | PASS |
| flask (Py) | Symbol read (AST skeleton) | 18,864 | **3,489** | **-81.5%** | PASS |
| rich (Py) | Multi-turn + repeat reads | 80,036 | **11,618** | **-85.5%** | PASS |
| flask (Py) | Secret guard (`cat .env` denied) | 153 | **82** | **-46.4%** | PASS |
| flask (Py) | KV-cache 10-turn bill | 518,238 | 120,484 | -76.8% | PASS |

Aggregate: **~18.2M measured tokens saved** (22.8M → 4.58M, -79.9%) across the 197 gate-passing scenarios (0 gate failures, 28 skipped). Already dense inputs honestly score low (median 2.3% for git diff churn and 1.2% for test output), and those rows are published as-is. Reproduce with:

```bash
tokensafe bench --real                        # all 15 pre-registered repositories
tokensafe bench --real --repo=pallets/flask   # one repository
tokensafe bench --real --here                 # your current repository
```

Full table and raw data: [docs/BENCHMARK_REAL.md](docs/BENCHMARK_REAL.md) · [tokensafe.dev/bench](https://tokensafe.dev/bench).

### Agent matrix (measured, Go + React, DeepSeek)

Five Go tasks and three React tasks, five runs per task per arm, with a 12-assertion oracle re-run after every step; tokens and cost come from the provider's `usage` payload (matrix v8). `baseline` is file/command tools; `tokensafe` is this MCP server; `oumv` is the Sextant runtime.

| Arm | Solved | Mean steps | Mean input tokens | Cost/run |
|---|---:|---:|---:|---:|
| baseline — Go (25 runs) | 18/25 | 8.2 | 82,647 | $0.0093 |
| tokensafe — Go (25 runs) | 25/25 | 4.2 | 22,032 | $0.0026 |
| oumv — Go (25 runs) | 25/25 | 3.2 | 9,007 | $0.0015 |
| baseline — React (15 runs) | 15/15 | 5.1 | 21,259 | $0.0038 |
| tokensafe — React (15 runs) | 15/15 | 4.9 | 15,558 | $0.0023 |
| oumv — React (15 runs) | 15/15 | 3.9 | 9,240 | $0.0015 |

**vs baseline:** Go `tokensafe` -73.3% input, -71.9% cost, -48.3% steps; `oumv` -89.1% input, -84.4% cost, -60.5% steps. React `tokensafe` -26.8% input, -39.4% cost; `oumv` -56.5% input, -60.8% cost. The per-task spread and limits are in the report.

Method, per-task spread and limits: [`OUMV_AGENT_MATRIX_V8.md`](https://github.com/tokensafe-dev/tokensafe-backend/blob/main/go/benchmark/OUMV_AGENT_MATRIX_V8.md). A previous simulated SWE harness (`SWE-01..10`, baselines modelled) and the 20-turn KV-cache replay are kept in [BENCHMARK_REPORT.md](BENCHMARK_REPORT.md) with their simulation disclosure intact.

### What the numbers do and do not mean

- **Token reduction is not a dollar guarantee.** Provider pricing, cache-hit rates, output tokens and reasoning tokens all affect the invoice. A token-reduction percentage is not a cost-reduction percentage. TokenSafe reports token savings separately from measured spend (`tokensafe usage`, `tokensafe prices`).
- **Benchmarks are point-in-time evidence.** They depend on the repository, the model, the task set and the measured cache-hit share. The agent matrix uses one model and a small task set; the real-repo benchmark publishes gate failures and skipped rows rather than hiding them.
- **The `≈$` figures next to saved tokens are approximations** at a single input rate. Only the spend ledger is denominated in actual provider usage.
- **Credit where due:** the zero-loss gates exist precisely because token savings without code correctness are destructive truncation — every published row must pass its gate to count.

## Security and privacy

- **Local-first by design.** Source slicing, indexing, search, guard checks, metrics, proxy processing, Sextant adapters and the Review Router all run on your machine. Your source code is not uploaded for these functions.
- **Telemetry is counters only.** Cloud sync sends token totals and event types, never file contents or prompts. Inspect what a machine sends with `tokensafe telemetry`; disable sync with `tokensafe telemetry off` or `TOKENSAFE_TELEMETRY_DISABLED=1`; local features keep working.
- **Cloud features are explicit.** Team dashboard/ROI, Team Cache/Memory, billing and the cloud MCP endpoint are opt-in account features; the cloud MCP endpoint requires an `Authorization: Bearer <TS2. key>` header for licensed tools (four public tools work without a key for ChatGPT). The Review Gatekeeper semantic critic is off by default; when enabled it sends a token-bounded, secret-redacted diff bundle to TokenSafe Cloud.
- **Offline license verification.** License keys are `TS2.*` tokens signed with Ed25519; the client verifies them offline against an embedded public key and caches the result for up to an hour.
- **Guard is a guard, not a sandbox.** `guard_inspect` and the PreToolUse hooks are deterministic pattern checks that block known credential, TLS-bypass, SQL-interpolation and destructive-command patterns. They do not replace OS-level isolation or a human security review.
- **Process boundaries.** The proxy binds `127.0.0.1` by default; binding externally requires `TOKENSAFE_HOST` and `TOKENSAFE_PROXY_TOKEN`, and refuses without a token when provider keys are configured. Sextant mutations require OCC `expectedVersion`, stay inside a workspace path jail, run a syntax pre-flight and keep a backup of previous bytes. `tokensafe inject --revert` and `tokensafe proxy off` restore pre-existing files and settings.
- **Vulnerability reporting:** do not open a public issue. Use [GitHub Security Advisories](https://github.com/tokensafe-dev/tokensafe/security/advisories/new) or `support@tokensafe.dev` — see [SECURITY.md](SECURITY.md).

## Pricing

TokenSafe is open-core: the local engine is Apache-2.0. Paid plans cover the unlimited quota, Sextant's write path and team features. Prices and allowances can change; [tokensafe.dev/pricing](https://tokensafe.dev/pricing) is the source of truth.

| Plan | Price | What is included |
|---|---|---|
| **Developer Sandbox** | Free forever: 500,000 tokens/month with an account (50,000/month anonymous) | Local Context tooling, guard, SQLite/terminal dashboard; Sextant read-only (observe everywhere) |
| **Individual Unlimited** | $9/mo, or $7/mo billed annually ($89/yr) | Unlimited Context, full Sextant (change and verify the running app), 1 roaming seat, 7-day trial |
| **Engineering Team** | $29/seat/mo, or $24/seat/mo billed annually ($290/seat/yr); starts at 2 seats | Everything in Individual plus Shared Team Cache, Team Cloud, Review Gatekeeper, Friday per-seat ROI digest; 7-day trial |
| **Enterprise & VPC** | Custom | Self-hosted/VPC proxy (BYOK), zero-telemetry/air-gapped mode, SSO, org audit log with SIEM delivery, SLA |

**[Create free 500K/mo account →](https://tokensafe.dev/signup)** · [Compare plans & pricing](https://tokensafe.dev/pricing) · Sales: [corp@tokensafe.dev](mailto:corp@tokensafe.dev)

## Roadmap and OUMV scope

This repository ships the local engine. Current scope and known limits are stated in [Key capabilities](#available-today-vs-planned-or-limited) above; the release history is in [CHANGELOG.md](CHANGELOG.md).

The OUMV protocol is developed separately and is versioned independently of TokenSafe:
[tokensafe-dev/oumv](https://github.com/tokensafe-dev/oumv) (protocol and adapter matrix) · [tokensafe-dev/tokensafe-backend](https://github.com/tokensafe-dev/tokensafe-backend) (runtime adapters and certificates). Planned adapters are tracked there; TokenSafe reports their status through `tokensafe adapters` and `tokensafe oumv doctor` rather than promising a patch it cannot make.

## Contributing and community

- **Bugs and feature requests:** [GitHub Issues](https://github.com/tokensafe-dev/tokensafe/issues)
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md) — DCO sign-off on every commit, tests for every change, minimal runtime dependencies (`cryptography` only; AST grammars and Pillow stay optional).
- **Tests:** `python3 -m unittest discover tests` (or `tokensafe tests` against a project)
- **Security:** [SECURITY.md](SECURITY.md)
- **Trademark policy:** [TRADEMARK.md](TRADEMARK.md)

Apache-2.0 for versions 4.7.0 and newer. Versions up to and including 4.6.4 remain MIT. Commercial licenses are available for self-hosted B2B and enterprise VPC deployments: [corp@tokensafe.dev](mailto:corp@tokensafe.dev).

## Benchmarks & engineering guides

Reproducible measurements and deep-dive guides for cutting token burn, rate limits, and MCP overhead across Claude Code, Cursor, Codex CLI, and Antigravity:

| Resource | What it covers |
|---|---|
| [15-Repo Real Benchmark (-79.9% measured input tokens)](https://tokensafe.dev/bench) | Full per-repo and per-scenario table across 197 gate-passing scenarios (`tokensafe bench --real`) |
| [Cursor "Rate Limited by Model Provider, Retrying": 5 Fixes](https://tokensafe.dev/blog/cursor-rate-limited-by-model-provider) | Why Cursor hits model-provider rate limits and how to cut prompt bloat, MCP overhead, and retry loops |
| [MCP Context Bloat: Measure & Cut Tool Token Overhead](https://tokensafe.dev/blog/mcp-context-bloat-token-overhead) | Measuring hidden MCP schema and tool-output cost and shrinking per-turn context payload |
| [Claude Code Context Window vs Usage Limit Explained](https://tokensafe.dev/blog/claude-code-context-window-vs-usage-limit) | How Claude Code's 5-hour rolling quota differs from context window size and how to stretch both |
| [Google Antigravity Context Window: Check & Cut Usage](https://tokensafe.dev/blog/antigravity-context-window-optimization) | Tracking Antigravity token burn and keeping multi-file agent sessions inside budget |

More guides and docs: [tokensafe.dev/blog](https://tokensafe.dev/blog) · [tokensafe.dev/docs](https://tokensafe.dev/docs)

## Documentation

| Document | Covers |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | MCP surface, read/search/edit pipeline, polyglot AST engine, context governance, review gate |
| [docs/AGENT_SETUP.md](docs/AGENT_SETUP.md) | Per-agent MCP/hook installation, tool profiles, cloud MCP endpoint |
| [docs/OUMV.md](docs/OUMV.md) | Sextant stacks, adapter statuses, mount recipes, injection footprint, offline behaviour |
| [docs/PROXY.md](docs/PROXY.md) | Proxy wiring per agent, model routes, Team Cache/Memory |
| [docs/REVIEW_GATEKEEPER.md](docs/REVIEW_GATEKEEPER.md) | Tiers, config, rollout stages, waivers, GitHub App / GitLab, MCP |
| [docs/REVIEW_AUDIT.md](docs/REVIEW_AUDIT.md) | Append-only audit and decision record |
| [docs/BENCHMARK_REAL.md](docs/BENCHMARK_REAL.md) | Reproducible real-repo benchmark table |
| [METRICS.md](METRICS.md) | How `measured` and `estimated` savings are defined |
| [docs/API.md](docs/API.md) | Client/API surface |
| [CHANGELOG.md](CHANGELOG.md) | Release history |

`tokensafe help` is generated from the command registry, so it is always the current CLI reference (`tokensafe help <command>` for detail).
