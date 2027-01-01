# Architecture Reference

How TokenSafe works under the hood: the two layers it installs, the MCP tool surface, the
read/search/edit pipeline, the polyglot AST engine, the context-governance stack, the
review gate, and where each subsystem is documented in depth.

Everything here runs locally unless explicitly marked as cloud.

## 1. Two layers

TokenSafe is not one component, and confusing the two is the most common debugging mistake:
an agent can have every TokenSafe tool and still send its LLM traffic somewhere TokenSafe
never sees.

| Layer | What it covers | How it reaches the agent |
|---|---|---|
| **MCP + hooks + rules** | the `tokensafe:` tools, lifecycle hooks, global rules, skills | MCP server entry in the host's config; no network path involved |
| **Proxy** (`127.0.0.1:8765`) | tool-result ledger, catalog and aged-thinking folds, OUMV read advisory, opt-in ingress staging, effort clamp, epoch governor, cold-tool pruning, cache normalisation, model routing, architecture banner, OUMV brief, anti-stuck guard (Team Memory) | the agent's model base URL (or provider entry) points at the proxy |

The MCP layer is described in this document; the proxy layer has its own page:
[PROXY.md](PROXY.md), which also documents model routes, Team Cache, Team Memory and the
per-agent wiring (Claude Code, ZCode, Codex, Cursor, Cline/Roo, Aider).

## 2. MCP tool surface

37 tools are advertised by the MCP server, in six groups:

| Group | Tools |
|---|---|
| **Read** | `smart_read_file` (symbol or line range), `smart_bundle` (2–8 targets), `slice_external_type` (third-party `.d.ts`), `slice_diff`, `list_dir` |
| **Search** | `scoped_search` (single query or batch), `batch_search`, `expand_ref` |
| **Map** | `repo_map` (`graph` God Nodes / `api` exports / `tree`), `get_architecture_graph`, `get_api_surface`, `query_dependency` |
| **Edit** | `apply_edits`, `edit_file`, `delete_range`, `move_range`, `rename_symbol` |
| **Context & memory** | `session_context` (`budget`, `compact`, `prune`, `mistakes`, `remember`, `recall`, `recall_transcript`), `compact_conversation`, `context_budget`, `prune_superseded`, `get_mistakes`, `get_token_savings_metrics` |
| **Specialised** | `oumv` + `oumv_*`, `review_gatekeeper`, `run_helper` (`guard`, `sanitize`, `diff`, `deps`, `web`, `compute`, `expand`, `image`, `compress`, `dict`, `bundle-probe`), `guard_inspect`, `sanitize_command`, `read_web_page`, `optimize_image` |

`context_budget`, `compact_conversation` and `compress_prompt` remain as thin aliases;
`session_context` is the current surface and adds memory and transcript recall.

## 3. Read & search pipeline

A read is not a file dump. The pipeline decides what the model actually receives:

1. **Guard** (`tokensafe/guard.py`, `guard_inspect`): shell commands are inspected for
   destructive patterns before execution. This is a pattern check, not a sandbox.
2. **Slicer** (`tokensafe/slicer.py`, `tokensafe/skeletonizer.py`, `tokensafe/graph_engine.py`):
   a symbol read returns the target body plus its 1-hop callees/callers; unrelated bodies
   are folded. A line-range read returns exactly those lines.
3. **Diff-aware read cache** (`SUBAGENT_DEDUP`): entries are keyed by **SHA-256 of raw file
   bytes**, so they survive MCP server restarts and `git checkout` while invalidating on
   any real edit (bounded at 256k chars per artifact, 500 recent entries). Prevents subagent
   swarms from re-reading identical files.
4. **Superseded pruning** (`prune_superseded`): drops ranges of files this session already
   reads that a later edit replaced, so the context window does not keep both versions.
5. **Metrics** (`tokensafe/metrics.py`): every savings event is recorded locally to SQLite
   as `measured` or `estimated` — see [METRICS.md](../METRICS.md) for the methodology.

Search follows the same rule: `scoped_search` is bounded by scope and result count, and can
return a skeleton of the top hit instead of a match dump.

## 4. Polyglot AST engine

The deterministic AST state machine folds non-target function bodies in **< 30ms** using the
Python standard library. Tree-sitter grammars ship as **required runtime dependencies**
(Python, JavaScript, TypeScript, Go, Rust, Java, PHP, Kotlin, C#, C, C++, Ruby, Swift) and
are used when importable; the stdlib AST / `BraceLexer` heuristics remain the fallback
(`TOKENSAFE_TREESITTER=0` forces it).

Runtime dependencies (`pyproject.toml`): `cryptography>=49.0.0` (Ed25519/RS256
verification), the `tree-sitter` package set, and `Pillow` on Python ≥ 3.11 (image
downscaling for `optimize_image`). When no CPython 3.10+ exists, the npm launcher
provisions a pinned build from `bin/python-runtime.json` into `~/.tokensafe/runtime`,
SHA-256 verified before extraction.

| Language / Framework | File Extensions | Preserved Structures | Folding Mechanism |
|---|---|---|---|
| **TypeScript / React** | `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs` | React components (`React.FC`, `memo`, `forwardRef`, multi-line destructuring), arrow functions, hooks, classes, interfaces | Target & 1-hop bodies kept full; non-target bodies folded into `{ /* ... */ };` |
| **Python** | `.py` | Classes, typed signatures, docstrings, decorators, `async def` | Native `ast.parse` tree pruning with `...` body replacement |
| **Go** | `.go` | Struct declarations, interfaces, methods `func (r *Recv) Method(...)`, generics `func Map[T any]` | Non-target functions folded; struct layouts and `select` blocks preserved |
| **Rust** | `.rs` | `struct`, `enum`, `impl` blocks, `trait` blocks, `pub(crate) async fn`, `const fn` | `impl` containers stay open; method bodies folded into `{ /* ... */ }` |
| **Java & C#** | `.java`, `.cs` | Classes, records, methods with access modifiers, generic return types (`Task<T>`, `List<E>`), `throws` | Method bodies folded; classes and interfaces remain structural |
| **C & C++** | `.c`, `.cpp`, `.cc`, `.cxx`, `.h`, `.hpp` | Classes, structs, namespaces, scoped methods `ClassName::method`, `const`, `noexcept`, `override`, destructors | Functions folded; namespace and class hierarchies preserved |
| **PHP, Kotlin, Swift** | `.php`, `.kt`, `.kts`, `.swift` | Classes, `function`, `fun`, `func` declarations with visibility modifiers | Function bodies folded into `{ /* ... */ }` |
| **Ruby** | `.rb` | Classes, modules, `def`/`def self.` methods | Graph indexing (classes, modules, methods, `require` edges); keyword-`end` stdlib parser with optional `tree-sitter-ruby` CST |
| **CSS, SCSS, LESS, Tailwind** | `.css`, `.scss`, `.less`; `.sass` (braced syntax) | **Design tokens (`:root`, `@theme`, CSS variables, `$var`) preserved in full**, container queries (`@media`, `@supports`, `@container`, `@layer`) kept open | Component selectors, `@keyframes`, and mixins folded unless matching `target_symbol`; indented (brace-less) `.sass` passes through untouched |

The **Graph Engine** (`tokensafe/graph_engine.py`) indexes all code extensions above for
architecture-wide queries (God Nodes, API surface maps, 1-hop/2-hop neighborhood slicing).

### Engine guarantees

- **Design token preservation**: skeletonizing stylesheets keeps `:root { ... }`, Tailwind v4
  `@theme { ... }`, CSS variables `--*`, and SCSS `$vars` intact, so agents never invent
  colors, radii, or font rules.
- **Strict arrow function parser**: arrow functions require `=>` before any `{` counts as a
  function body. Destructuring parameters and parenthesized ternaries are left intact.
- **Directory tree optimization** (`list_dir`): replaces verbose `ls -la` output with a
  compact, depth-bounded tree without permissions, timestamps, or lockfiles.
- **Graph-guided neighborhood slicing**: `smart_read_file(path, symbol="Target")` preserves
  the target body **and its 1-hop callees/callers** while folding unrelated code.
- **Comment & string bracket immunity**: multi-line block comments, JSX `{/* ... */}`,
  template strings, and escaped quotes are tracked by `BraceLexer` so brackets never
  desynchronize.
- **Control-flow immunity**: `if (...)`, `catch (err) {`, `for (...)`, and `while (...)`
  are protected from folding.

## 5. Edit tools

Edits are structural, not free-form text substitution:

- **`apply_edits` / `edit_file`** — array hunks; a hunk is either `target` + `replacement`
  (exact text) or `start_line` / `end_line` + `replacement` (a range this session already
  received). The string form of `replacement` is rejected by current clients; dense code is
  one hunk per call.
- **`delete_range` / `move_range` / `rename_symbol`** — whole-line operations and
  boundary-aware renames that carry no source text in the request.
- **`syntax_guard`** — pre-flight syntax check (`python -ast` / `node --check`) used by the
  batch editor, the review gate and OUMV mutations before a write is committed.
- **`verify`** — after an edit, runs the command the project declares (never a substitute
  runner) and returns the verdict in the same call.

Live-stack mutations go through OUMV's `mutate` with OCC versioning, path jail and backups
(see below); file-level edits remain available when no runtime is attached.

## 6. Context budget, memory & governor

Teams usually notice context exhaustion only when code quality drops mid-task. TokenSafe
exposes live window usage as a native MCP tool:

```json
{ "tool": "tokensafe:session_context", "args": { "action": "budget", "model": "claude-x" } }
```

```json
{
  "window_tokens": 200000,
  "used_estimated": 168000,
  "used_pct": 84.0,
  "breakdown": { "tools": 165000, "history": 2300, "prompts": 700, "other": 0 },
  "threshold": "warning",
  "recommendation": "Context is heavy. Prefer tokensafe:smart_read_file ... and consider tokensafe:compact_conversation."
}
```

- **Window resolution**: explicit argument, then `TOKENSAFE_CONTEXT_WINDOW`, then
  model default (Gemini and current Claude models 1M, Haiku 4.5 and older Claude 200k,
  GPT-5 258k, other GPT 128k). A larger prompt the provider accepted corrects the figure,
  and a window guessed from a bare family name never raises a warning.
- **80% session warning**: injected once per session by the hook layer when context usage
  approaches the threshold.
- **Append-Only Epoch Governor & multi-breakpoint prefix normalizer**: in proxy mode,
  `ContextGovernor` never mutates historical turns (`messages[0..N-2]`) inside an epoch,
  preserving provider KV-cache hits until context reaches **70% of the model's window, at
  most 200k tokens** (`TOKENSAFE_FOLD_BAND`, `TOKENSAFE_CONTEXT_CEILING`), when an atomic `EPOCH_ROLLOVER` consolidates middle turns into an Epoch Ledger.
  `PromptCacheNormalizer` runs *after* governance, sorts `tools` deterministically, strips
  volatile IDs/hit counters, and injects multi-breakpoint Anthropic `cache_control` (tools,
  static system, newest message, end of the previous request) or OpenAI `prompt_cache_key`.
- **Session memory**: `remember` / `recall` / `recall_transcript` persist decisions and
  dead-ends; `get_mistakes` answers "what already failed" before a retry; the anti-stuck
  guard re-surfaces recent failures in the session brief.
- **Honest accounting**: counts only TokenSafe-instrumented flows and labels them
  `estimated` (a floor, never a fabricated total; see [METRICS.md](../METRICS.md)).

## 7. Schema tax and bloat detection

Every MCP server enabled in an editor injects the full JSON schema for every tool into the
system prompt on every turn, even when unused. One server with 50 tools costs roughly
1,500–2,500 tokens of static tax per turn; 200+ tools cost 5,000–10,000.

How TokenSafe cuts it:

1. **`tokensafe doctor`** (environment auditor) — scans configured MCP servers and skills,
   measures per-turn overhead, flags servers with 40+ tools as `CRITICAL BLOAT`.
2. **MCP toggle** — `tokensafe mcp disable <server>` / `mcp enable <server>`; the panel shows
   the measured cost of each server before disabling, with a backup of the config.
3. **Burn Guard** — reports the declared schema rent of the current session and the duplicate
   tool names declared by more than one server.
4. **Telemetry retention** (`tokensafe prune` / `vacuum`) — compacts SQLite metrics with
   rolling-window rollups.

## 8. OUMV — Observe · Understand · Mutate · Verify

OUMV serves live-stack questions (`observe` / `understand`), OCC edits (`mutate`) and
executable checks (`verify`) through adapters for the stack already in use — React, Vue,
Solid, Angular, FastAPI/Starlette, Flask, Django, Gin, Chi, net/http, Express, Fastify,
Next.js, Elysia, Spring Boot, Laravel, Symfony. Statuses are per framework: `ready` (mounts
with one line or a sidecar), `manual` (certified, but the host must be wrapped explicitly),
`planned` (no adapter; the brief routes the agent to `repo_map` / `scoped_search` instead).
Without a live runtime, reads still work from the static graph and `verify` returns
`OFFLINE_STATIC_VERIFY` with an explicit `scope.notExecuted` list.

Full reference, including mount recipes and the files each injection writes:
[OUMV.md](OUMV.md).

## 9. Review Gatekeeper & Risk Router

The third module: a deterministic risk router for pull requests and merge requests.

- **Tiers** — `tier_0` (auto-merge eligible), `tier_1` (fast-track review), `tier_2` (deep
  human review) by risk score, so a docs typo and a payment-path edit do not get the same
  gate. Hard escalators are never softened by a low score: critical paths, CI/infra and
  `.tokensafe/review.json` edits, schema/migrations, removed public symbols, any failing
  gate check.
- **Pre-PR checks** — guard hits, secret scan, syntax (via `syntax_guard`), the
  project-declared test command, CI status; decisions are pinned to `head_sha` and
  `diff_hash`.
- **Rollout stages** — auto-merge is a staged decision, not a boolean: `report` (default,
  label only) → `approval` (arms only after a CODEOWNER approval) → `full`. Promotion is
  manual after a probation count of clean Tier 0 merges; `review freeze` keeps evaluating
  and commenting without arming. Defaults: `mode: dry_run`, `auto_merge_tier0: false`.
- **Configuration** — committed `.tokensafe/review.json`: score thresholds, `critical_paths`,
  rule packs (`tokensafe/rules/*.json`), ownership routing via CODEOWNERS with a `git blame`
  fallback, mechanical fixes. The semantic critic is opt-in (`enabled: false` by default).
- **Waivers** — bounded (24 h default) and audited, for the pre-PR loop cap only; they never
  bypass security blockers.
- **Append-only audit** — hash-chained decisions (`prev_hash`/`entry_hash`) with
  `decision_id`, `head_sha`, `diff_hash` and tier; `tokensafe review audit verify` detects
  tampering, and self-hosted installs can stream NDJSON/CEF to a SIEM sink.
- **Hosts** — GitHub App (checks, auto-merge) and GitLab (MRs, self-service connection
  through `tokensafe-api`); the same logic is exposed as the `review_gatekeeper` MCP tool,
  and `tokensafe review stats` reports Tier 0 precision with a Wilson interval and measured
  ROI only past the configured sample size.

Reference: [REVIEW_GATEKEEPER.md](REVIEW_GATEKEEPER.md); audit and benchmark method:
[REVIEW_AUDIT.md](REVIEW_AUDIT.md), [REVIEW_BENCHMARK_PROTOCOL.md](REVIEW_BENCHMARK_PROTOCOL.md).

## 10. Proxy layer

The transparent proxy sits between the agent and its model provider at
`127.0.0.1:8765/v1`, so work the MCP layer cannot see — full conversation history, tool
results already admitted, team-wide context — is folded there: catalog and aged-thinking
folds, opt-in ingress staging, effort clamp, epoch governor, cold-tool pruning, cache
normalisation, model routing, Architecture banner and OUMV brief, Team Cache, Team Memory.

Commands and per-agent wiring: `tokensafe proxy on|off|status`, `tokensafe proxy route
add|list|remove`. Full page: [PROXY.md](PROXY.md).

## 11. Prompt compaction and the three-tier cache

Prompts are compacted into short intent expressions by a **deterministic multilingual regex
compactor** (9 languages, 0 LLM tokens, <1ms). Managed cloud distillation was retired on
2026-12-07; only a self-hosted deployment with BYOK keys calls a remote provider (Gemini,
DeepSeek, OpenAI, Claude — `GEMINI_API_KEY`, `DEEPSEEK_API_KEY`, …).

Guard rails that keep compaction from costing more than it saves:

1. **Smart gating (`llm_distill_min_tokens: 100`)**: prompts under 100 tokens stay local.
2. **Output ceiling (`distill_max_tokens: 60`)**: caps compiled output.
3. **Three-tier cache**:
   - **L1 (in-memory LRU)**: sub-millisecond hits inside active sessions.
   - **L2 (persistent SQLite)**: normalized SHA-256 prompt hashes in
     `~/.tokensafe/data/metrics.db` so repeated workflows cost 0 tokens across restarts.
     The directory is shared by all agents on the machine (`TOKENSAFE_DATA_DIR` overrides).
   - **L3 (Team Cache)**: syncs distilled intents, AST skeletons and tool results across
     teammates and CI runners through `/api/team/cache`.

Inspect tier, compaction mode and cache stats: `tokensafe providers`. String catalogs use
the `dict` helper instead of whole-file reads (`run_helper(action='dict', …)`).

## 12. Spend accounting

Token spend is derived from the cache-aware usage ledger (`tokensafe/usage_ledger.py`)
with prices that ship with the CLI and can be overridden in the data directory's
`pricing.json` — no release needed to correct a price. Money is reported outside the
savings footer: the footer quotes saved tokens and steps, spend has its own surfaces
(`tokensafe stats`, the panel dashboard). Savings keep the `measured` / `estimated` split
from [METRICS.md](../METRICS.md); the two are never summed into one headline.

## 13. Local transparent proxy & enterprise self-hosting

The local proxy is available directly via `tokensafe proxy` (default `127.0.0.1:8765/v1`;
set `TOKENSAFE_HOST` and `TOKENSAFE_PROXY_TOKEN` before binding externally — the loopback
bind is enforced otherwise).

Supported, production-grade self-hosting (private VPC, BYOK provider keys, zero-telemetry /
air-gapped mode, SAML/OIDC SSO) is part of the **Enterprise & VPC** plan and is deployed
with the TokenSafe engineering team: [corp@tokensafe.dev](mailto:corp@tokensafe.dev).

## 14. Documentation map

| Document | Covers |
|---|---|
| [AGENT_SETUP.md](AGENT_SETUP.md) | per-host MCP/hook installation (Claude Code, ZCode, Codex, Cursor, Antigravity, Kimi) |
| [OUMV.md](OUMV.md) | supported stacks, mount recipes, injection footprint, offline behaviour |
| [PROXY.md](PROXY.md) | proxy wiring per agent, model routes, Team Cache, Team Memory |
| [REVIEW_GATEKEEPER.md](REVIEW_GATEKEEPER.md) | tiers, config, rollout stages, waivers, GitLab/GitHub App, MCP |
| [REVIEW_AUDIT.md](REVIEW_AUDIT.md) | append-only audit and the review decision record |
| [API.md](API.md) | client/API surface (`tokensafe-api`) |
| [METRICS.md](../METRICS.md) | how savings are measured and labelled |
| [BENCHMARK_REAL.md](BENCHMARK_REAL.md) | reproducible benchmark runs |
