# Changelog

## 5.23.2 — 2026-12-24

### Fixed & Added

- **Multi-repo / container live OUMV runtime discovery (`tokensafe/oumv_gateway.py`)**:
  - `_child_runtime_files` now discovers direct child `project_root` descriptors inside multi-repo container workspaces (without scanning `$HOME`, filesystem roots, or deeper nesting).
  - `get_live_ports` now checks trusted child descriptors alongside the root descriptor, fixing `wait_live` and `_oumv_live` when `tokensafe dev` serves a nested frontend package.
- **Reusable live `tokensafe dev` OUMV benchmark (`tokensafe/bench/live_dev.py`, `tests/test_live_dev_bench.py`)**:
  - Adds `LiveDevSession` (with safe ownership handling and optional headless Chrome attach), deterministic mechanics probes (`status`, `observe L0/L1`, `understand causality/impact`, `verify`), and live agent A/B eval reporting.
- **Lint fix (`vulture_whitelist.py`)**:
  - Added `outcome_problems` to `_KEEP` so `Security & Architecture Checks` passes cleanly.

## 5.23.1 — 2026-12-24

### Fixed & Improved

- **Hybrid `explore` tool (`tokensafe/graph/explore.py`, `tokensafe/mcp/schemas.py`, `tokensafe/mcp/search_tools.py`)**:
  - Added FTS5/text windows for module-level constants, dicts, configs, and non-code files plus direct `path`/`start_line`/`end_line` reading with sensitive-file blocking (`.env`).
  - Tightened default budget to `3_600` bytes (`_SYMBOL_LINE_CAP = 30`, `_FTS_WINDOW_PAD = 4`, `max_files = 3`) and deduplicated FTS windows already covered by AST symbol bodies.
- **OUMV discovery hints (`tokensafe/mcp/search_tools.py`, `tokensafe/mcp/schemas.py`)**:
  - Added shared once-per-session `_oumv_paths_hint` to `explore` and `scoped_search` (single + batch) for OUMV-supported stacks with zero output on unsupported repos.
  - Clarified `oumv` schema description to highlight both static and live modes (`OUMV (static + live): brief, impact, observe, understand, verify, ...`).
- **Consolidated MCP profiles (`tokensafe/mcp/schemas.py`, `tokensafe/mcp/protocol.py`, `tokensafe/mcp_proxy.py`, `tokensafe/eval_harness.py`)**:
  - Merged `ultra-lean` into `lean` after live A/B evals across `tokensafe` and `paidz`; `TOKENSAFE_MCP_PROFILE=ultra-lean` remains a backwards-compatible alias to `lean`.
- **Monorepo Vite auto-live fix (`tokensafe/dev_supervisor.py`)**:
  - `_vite_auto_launchable` now checks `<frontend_root>/node_modules` in addition to `<project>/node_modules`, enabling safe auto-start in monorepos such as nested `frontend/` packages.
- **Eval harness isolation (`tokensafe/eval_harness.py`)**:
  - Snapshot/clear/restore in-memory MCP session caches (`_OUMV_READ_HINT_SHOWN`, `_OUMV_USED_SESSIONS`, `_IN_PROCESS_DELIVERED`, `_LAST_READ_WINDOWS`) per `(arm, task, run)` for clean A/B comparisons.

## 5.23.0 — 2026-12-24

### Added

- **One-shot `explore` MCP tool & `ultra-lean` profile (`tokensafe/graph/explore.py`, `tokensafe/mcp/schemas.py`, `tokensafe/mcp/search_tools.py`, `tokensafe/mcp_proxy.py`, `hooks.json`)**:
  - Returns verbatim line-numbered source (registering delivered windows for immediate `apply_edits`), call paths, dynamic-dispatch boundaries, and blast radius in a single budget-capped call.
  - Added experimental `TOKENSAFE_MCP_PROFILE=ultra-lean` (`explore`, `apply_edits`, `oumv`, `session_context`), keeping `default` (8 tools) and `lean` (4 tools) backwards-compatible.
- **Anti-abandonment MCP guidance contract (`tokensafe/mcp/_shared.py`, `tokensafe/mcp/oumv_tools.py`, `tokensafe/mcp/protocol.py`)**:
  - Added `_guidance_response` (`isError: false`) for recoverable/environmental states (unavailable OUMV, empty/unmatched `explore`, remote repo resolution), while keeping `isError: true` for security blocks, OCC conflicts, and missing file paths on `smart_read_file`.
- **Git worktree borrowed-index guard (`tokensafe/worktree.py`, `tokensafe/graph/indexer.py`, `tokensafe/session_brief.py`, `tokensafe/team_cache.py`)**:
  - Stops project root resolution at linked-worktree `.git` files, flags borrowed-index mismatches in session briefs, and scopes `TeamCache` branch keys to the active worktree.
- **Corpus census & fixture exclusion (`tokensafe/census.py`, `tokensafe/repo_layout.py`, `tokensafe/commands/misc.py`)**:
  - Added `tokensafe census [--write] [--json]` classifying `code`, `test` (kept), `fixture` (excluded by default), and `generated` files with per-language SCIP advice and optional `.tokensafe/graph.json`.
- **`SourceProvider` freshness gate & `ContextIndex` v3 (`tokensafe/source_provider.py`, `tokensafe/context_index.py`, `tokensafe/graph/cache.py`, `tokensafe/graph/slicer.py`)**:
  - Tracks SHA-256 `content_hash`, `scip_doc_hash`, and `edges.provenance` (`INDEX_SCHEMA_VERSION = 3`, `CACHE_SCHEMA_VERSION = 10`); falls back to read-only live AST parsing when a file drifted on disk without mutating shared graph snapshots.
- **Query-time dynamic-dispatch boundary detection (`tokensafe/graph/dynamic_boundaries.py`, `tokensafe/graph/slicer.py`)**:
  - Detects computed member calls, dynamic imports, `getattr`, reflection, and event-bus dispatch on comment/string-blanked text with exact line offsets and points to live OUMV causality.
- **Zero-dependency proto3 SCIP overlay & Review Gatekeeper provenance (`tokensafe/graph/scip_overlay.py`, `tokensafe/review_router.py`, `tokensafe/commands/misc.py`)**:
  - Added `tokensafe index --scip <file_or_dir>` with stdlib `WireReader` and innermost-symbol attribution (`provenance='scip'`).
  - Exposed `verified_callers_count`, `heuristic_callers_count`, `RiskAssessment.graph_provenance`, and hard escalator `removed_public_symbol_with_verified_callers`.
- **Team Shared Graph Registry client & plugin packaging (`tokensafe/team_graph.py`, `.agents/plugins/marketplace.json`, `scripts/release.py`, `tokensafe/commands/install.py`)**:
  - Added `tokensafe graph publish|repos|status`, metadata-only snapshot publishing, ETag-cached `RepoRouter`, `repo=` routing in `explore` and `repo_map`, `repo_map(view='repos')`, Codex marketplace manifest, and `tokensafe init --team-plugin`.

## 5.22.2 — 2026-12-23

### Added

- **Auto-quality `oumv/verify` & distributed chains (`tokensafe/oumv_expect.py`, `tokensafe/oumv_contract.py`, `tokensafe/oumv_gateway.py`)**:
  - Auto-synthesizes baseline `expect` predicates from OpenAPI or standalone JSON Schema (`schemas/*.json`, `contracts/*.json`) when the caller omits `expect`.
  - Default `golden="auto"` captures the initial passing baseline and surfaces structural drift on subsequent runs (`goldenDrift`, failing when `golden="compare"` or `strictGolden=true`).
  - Auto-escalates ambiguous/sandbox failures to `verify_control_ab` (read-only direct HTTP for `GET`/`HEAD`, `rollback` -> `ephemeral` control for mutating routes) with `faultOrigin` and `agentGuardrail`.
  - Added `OUMVGateway.verify_chain(...)` (and `payload["chain"]`) propagating `X-OUMV-Sandbox-Session` and W3C `traceparent` across services.
- **Mistakes Ledger v2 (`tokensafe/mistakes.py`)**:
  - Shorter anti-noise TTLs for unanchored `command_failure` (2h) and inline scripts (30m) while preserving explicit `TOKENSAFE_MISTAKE_TTL_HOURS` overrides and 72h retention for file-anchored entries.
  - Sibling command-family auto-resolution (`command_family_succeeded`) and batched `git diff --name-only <old_head> <cur_head>` invalidation (`superseded_by_commit`).
- **OUMV safety & readiness audit (`tokensafe/oumv_audit.py`, `tokensafe/commands/oumv.py`)**:
  - Added `tokensafe oumv audit [--workspace-dir <dir>] [--json] [--no-live] [--fail-on-high]` covering nested transactions, async escape hatches, outbound HTTP/broker risk detection, route classification, and a synthetic PII redaction self-test.

### Security & Changed

- **Pillow `CVE-2026-137940` boundary hardening (`tokensafe/image_downscale.py`, `tests/test_security_pillow.py`, `.github/workflows/test.yml`)**:
  - Added safe mode normalization for `I`/`I;16`/`I;16L`/`I;16B`/`F` images without `PIL.ImageMath`, AST guard test ensuring `PIL.ImageMath` stays unreachable, and documented scoped `pip-audit --ignore-vuln CVE-2026-137940` until Pillow `>13.0.0` ships.
- **Cross-repo backend release pin**: bumped to `v0.24.3` (`tokensafe-backend-node@0.18.2`, `TokenSafe.Oumv.AspNetCore@0.9.10`, Go `go@v0.24.3`, `tokensafe-oumv@^1.21.1`).

## 5.22.1 — 2026-12-23

### Changed

- **Cross-repo dependency & pin sync**:
  - Updated backend release pin to `v0.24.1` (`tokensafe-backend-node@0.18.1`, Go `go@v0.24.1`), which in turn aligns on `tokensafe-oumv@^1.21.0`.
  - Updated `docs/OUMV.md` references to `tokensafe-backend-node@0.18.1`.

## 5.22.0 — 2026-12-23

### Added

- **Cross-service & multi-repo OUMV federation**:
  - Multi-service registry in `OUMVGateway` (`register_service`, `list_services`, `get_service`, `runtime="service:<name>"`, `TOKENSAFE_SERVICES`, descriptor `services` block).
  - Cross-repo workspace federation (`discover_federated_repos`, `build_federated_graph`, `query="federated"`) supporting `.tokensafe/federation.json` and multi-repo parent directories.
  - Static backend-to-backend HTTP call extraction (Python/Go/Spring/Feign/C#/Node) with `.env` / `docker-compose` / k8s YAML base URL resolution (`tokensafe/graph/service_links.py`).
  - Contract discovery for OpenAPI, Protobuf/gRPC, and GraphQL schemas plus async broker links (Kafka, RabbitMQ, NATS, SQS, Redis Pub/Sub, webhooks).
  - Live L4 `fetch`/`xhr` edge confirmation and distributed `traceparent` correlation in `tokensafe/cross_stack.py`.
- **Code-aware Mistakes Ledger invalidation**:
  - Records code anchors (`rel_path`, `content_sha256`, `symbol`, `symbol_sha256`, `git_head`) and auto-revalidates stale mistakes on session start and guard generation.
  - Resolves file-bound mistakes across all sources by normalized `rel_path` (including native edits via `PostToolUse` hook and `apply_edits`).
  - Auto-resolves matching `command_failure` entries when the command exits with code `0`.
  - Broadcasts signed `TEAM_MISTAKE` resolution tombstones and filters stale/resolved team entries locally.
- **OUMV verification quality & control checks**:
  - Declarative `expect` assertion evaluator (`tokensafe/oumv_expect.py`) separating `transportStatus` from `assertionStatus`.
  - OpenAPI / JSON Schema response contract validator (`tokensafe/oumv_contract.py`).
  - Golden snapshot capture and structural before/after diff (`tokensafe/oumv_golden.py`).
  - Offline Prisma / SQL DDL schema constraint validator (`tokensafe/schema_constraints.py`) wired into `_static_verify`.
  - A/B control verification (`OUMVGateway.verify_control_ab`) with explicit `faultOrigin` and `agentGuardrail`.

## 5.21.2 — 2026-12-21

### Fixed

- **Host conversation `ContextVar` leak in `handle_tool_call()` (`tokensafe/mcp/protocol.py`, `tests/test_delivered_pointer.py`)**: `_HOST_CONVERSATION` and `_HOST_BINDING_REASON` are now reset via their contextvar tokens in a `finally:` block so a prior tool call cannot leak conversation binding into subsequent calls or tests on the same thread; isolated `_HOST_CONVERSATION`, `_DELIVERED_SESSION_CACHE`, and `_delivered_dirty` in `test_delivered_pointer.py` (CI hygiene shuffle `seed=20261204` green: 4448/4448).

## 5.21.1 — 2026-12-21

### Fixed

- **Healthy MCP servers no longer flagged as unregistered (`tokensafe/mcp_status.py`)**: `stale_servers()` skipped `seen.add(pid)` for current-version servers, causing `_scan_processes()` to re-report every healthy running server as `reason="unregistered"` in `tokensafe doctor`.
- **Environment auditor `CONFIG_CANDIDATES` import & allowlist false positives (`tokensafe/environment_auditor.py`)**: imported module-level `CONFIG_CANDIDATES` instead of nonexistent `MCPConfigManager.CONFIG_CANDIDATES` (clearing swallowed `AttributeError`s on every `doctor` run) and skipped `userSettings.globalPermissionGrants` command allowlists in the config secret scanner while continuing to flag real credential entries.
- **Flat string-catalog discovery (`tokensafe/i18n_catalog.py`)**: `resolve_messages_dir()`, `list_locales()`, and `load_locale()` now recognize flat `<locale>.json` / `<locale>.ts` files directly under `locales/` (e.g. `src/i18n/locales/en.json`), with strict locale-stem matching and realpath containment.
- **Inline script and heredoc guard false positives (`tokensafe/guard.py`)**: `_check_raw_code_search()` now strips heredocs and skips inline-script/print stages (`python -c`, `node -e`, `echo`, etc.) for its hidden-search check while keeping `xargs grep`, `bash -c "... grep ..."`, and `find -exec grep` blocked.
- **Windows POSIX env prefixes in `tokensafe wrap` (`tokensafe/commands/wrap.py`)**: extracts leading `KEY=VAL ...` assignments (e.g. `CI=true bun test ...`) into the child `env` dict on Windows so `cmd.exe` executes the command instead of failing.
- **Symlinked/junctioned agent homes in `session_context(action='compact')` (`tokensafe/mcp/context_tools.py`)**: allows realpaths of known agent config directories (`~/.zcode`, `~/.gemini`, `~/.claude`, `~/.codex`, `~/.cursor`, `~/.kimi-code`, `~/.codeium`) when validating `transcript_path`.

## 5.17.7 — 2026-12-19

### Fixed

- **`proxy status` reads the real last-traffic time (`tokensafe/install/mcp_wiring.py`, `tokensafe/commands/proxy.py`)**: the age came from `proxy.log`'s mtime, but the proxy writes a log line only when it CHANGES something (a fold, a quarantine, an image shrink) — a quiet healthy session never touched the file, so `Last traffic` stayed at the daemon's startup time and after 6 h it warned "The daemon is up but nothing reaches it" while requests were flowing. The age now comes from the request marker the daemon rewrites on every model request (`.proxy_active`), with the log mtime kept as the fallback for a daemon that predates it; the duplicate `Heartbeat` line is gone and "no proxy log yet" now reads "no request yet".

## 5.17.6 — 2026-12-19

### Changed

- **One serial test run per release (`scripts/release.py`)**: Phase 1 now bumps the version first and runs the serial suite once on the bumped tree instead of running it before and after the bump. A red suite, a version-inconsistency check or a foreign dirty file reverts the bump (`revert_bump`, the inverse of `bump_version`) so a failed run leaves no trace. Halves the test time Phase 1 adds to every release.

### Fixed

- **Test runs stop leaving temp directories behind (`tokensafe/startup_warm.py`, `tokensafe/hook_budget.py`, `tokensafe/telemetry_sync.py`, `tests/_isolation.py`)**: the detached SessionStart warm child crawled the real checkout into the per-run temp home during the suite and re-created that home after coverage cleanup — each hook-budget measurement left a ~100 MB index behind. The warm child is now off under `TOKENSAFE_TESTS=1`, hook-budget measurement passes `TOKENSAFE_STARTUP_WARM=0` and `TOKENSAFE_TELEMETRY_DISABLED=1`, the telemetry background worker exits at once under tests unless a local `TOKENSAFE_CLOUD_URL` is set, and the test sandbox records its pid (`.tsr.pid`) so the next run sweeps directories of dead runs immediately instead of waiting six hours.
- **Install & update E2E npm race (`.github/workflows/install-e2e.yml`)**: the `npm-update` job waited only for `dist-tags.latest == <version>` and could run the updater while the versioned tarball still answered 404 (the failure seen on the 5.17.4 tag). It now waits for the tarball to download as well.

## 5.17.5 — 2026-12-19

### Fixed

- **Wire guard no longer interrupts hookful sessions (`tokensafe/wire_guard.py`)**: proxy requests carry the bare session id in `x-session-id`, while hooks record metrics under the host's `sess_`-prefixed id. `session_has_hook_events()` compared the raw id only, so in `auto` mode every ordinary ZCode session looked hookless and the wire guard screened its responses — a blocked raw `grep`/`find` became a text refusal with `stop_reason: end_turn`, which the client read as a finished turn and the agent stopped mid-task. The lookup now checks both id spellings, keeping the wire guard for genuinely hookless sessions (subagents).
- **Hookless sessions keep working after a blocked command (`tokensafe/wire_guard.py`, `tokensafe/proxy_pkg/wire_stream.py`)**: for a denied shell command the wire guard now rewrites the call's arguments to a harmless `printf` of the refusal instead of replacing the tool call with text. The client executes the harmless command, receives the refusal as the tool result, and the agent loop continues — in both JSON dialects and streamed SSE. Blocked writes/edits (non-rewritable) keep the text refusal and end the turn.

## 5.17.4 — 2026-12-19

### Fixed

- **ZCode account plans are not proxied — the 5.17.3 wiring is withdrawn (`tokensafe/install/mcp_wiring.py`, `tokensafe/commands/proxy.py`)**: the plan gateway `zcode.z.ai` only serves the official ZCode client. A plan request sent through the proxy is refused — `401` with the bare `x-api-key` that 5.17.3 forwarded, and `405 {"code":3012,"msg":"Unsupported client. Please use the official ZCode client."}` even with the complete client header set forwarded verbatim — so on a machine where 5.17.3 had wired the plans, every plan turn failed after a ZCode restart. `tokensafe install`, `tokensafe update`, the Windows Setup and `tokensafe proxy on` now leave every account plan (Start Plan, Individual/Team Coding Plan) direct and take the 5.17.3 overlay — the proxy base URL and the `x-tokensafe-upstream` header — out of the plan rules in `~/.zcode/v2/provider_config.json`; restart ZCode once after updating. `proxy status` no longer advises `proxy on` for a plan and names a leftover overlay together with the command that removes it. Custom providers you pointed at the proxy yourself are not affected. The proxy still honours `x-tokensafe-upstream` in a rule written by hand; the installer no longer writes it.

## 5.17.3 — 2026-12-18

### Fixed

- **ZCode account plans through the proxy (`tokensafe/install/mcp_wiring.py`, `tokensafe/proxy_pkg/`, `tokensafe/commands/proxy.py`)**: the Start Plan, the Individual/Team Coding Plan, the off-peak idle plan and the highspeed card are `account:*` providers ZCode declares in its own registry — no config.json entry to clone, no clear-text key to fingerprint, and two plans share a model id — so every plan session bypassed the proxy while `proxy status` reported a legacy clone as wired. `tokensafe install`, `tokensafe update` and the Windows Setup now point each plan at the proxy by overlaying its rule in `~/.zcode/v2/provider_config.json` with the proxy base URL and the request header `x-tokensafe-upstream: <the plan's real base URL>`; the proxy routes on that header ahead of the key and model routes, ignores it when it names the proxy itself or is not an http(s) URL, and never forwards it upstream. `proxy off` restores each rule. `proxy status` lists the wired plans and names the ZCode profiles whose requests reached a provider directly today. Restart ZCode after wiring.

## 5.17.2 — 2026-12-18

### Fixed

- **Turn footer (`tokensafe/mcp/_shared.py`, `tokensafe/metrics.py`)**: the footer is recorded once per host conversation even when the conversation slot was not bound yet; the missing-row reminder dedupes without a turn id and a printed footer is not re-audited without its text.
- **`smart_read_file` reducers honor `force_full` (`tokensafe/mcp/read_tools.py`)**: lockfile, tabular, string-catalog, YAML, ndjson/log, game and schema reducers no longer force the skeleton when the caller asked for the full file.
- **Lossless page tail and range stash (`tokensafe/mcp/read_tools.py`)**: a mid-file page stashes exactly the omitted tail (not the whole slice), and a repeated read of the same file reports the stored read-dedupe hash instead of re-reading.
- **`expand` paging footer (`tokensafe/mcp/read_tools.py`)**: names the hash, tool and line offset needed to continue instead of a generic hint.
- **Directory reads (`tokensafe/workspace_roots.py`)**: keep the multi-repo child hint with a valid retry example; a missing path suggests the nearest existing sibling or a corrected directory component, and a sticky last root resolves a follow-up relative path.
- **Native `Edit` denial (`tokensafe/protocol_enforcement.py`, `tokensafe/mcp/edit_tools.py`)**: returns a ready-to-send `apply_edits` payload; edit and read bypasses get their own reminder and a degraded edit still carries the redirect hint; `test` runner commands leave no bypass event.
- **Guard classification (`tokensafe/guard.py`, `tokensafe/adapter_core.py`)**: `_command_kind` unwraps `ps`/`grep`/`head` wrappers, bounded searches over explicitly named files and placeholder-list SQL interpolation (`IN (%s)` built from `join`) are no longer blocked, and follow-through stats count followed and ignored reminders.
- **MCP error payloads (`tokensafe/mcp/read_tools.py`, `tokensafe/batch_editor.py`, `tokensafe/mcp/protocol.py`)**: an empty read path reports the keys actually received (`got keys: ...`), a malformed `edits` argument names its type and keys with a fix example, verify failures list the failure names (+ how many more), and `replacement_file` is back in the edit schema.
- **String catalogs (`tokensafe/format_parsers/i18n_strings.py`, `smart_read_file`, `expand`)**: the new `keys` filter returns exact values for requested keys or key prefixes instead of the digest.
- **Stale-engine notice (`tokensafe/install_drift.py`, `session_context`)**: `turn` and `budget` gain an `install_notice` line when the workspace holds a TokenSafe checkout newer than the MCP server process actually serving the session.
- **Burn Guard dedupe (`tokensafe/burn_monitor.py`)**: an unchanged banner waits `repeat_cooldown_seconds` (30 min) before re-injection, `max_tokens` caps it, and a warning re-emitted with an unchanged message doubles its own cooldown per emission up to `max_cooldown_seconds` (6 h), reset when the numbers change.
- **Project memory (`tokensafe/project_memory.py`, `session_handoff`)**: context gate writes are isolated to a temp data dir, and promoted handoff constraints are remembered once per handoff instead of on every Stop.

## 5.17.1 — 2026-12-18

### Fixed

- **Image anchors without Pillow (`tokensafe/result_ledger.py`)**: `_user_image_dims` reads PNG/GIF/JPEG/WebP dimensions from the file header in stdlib, so a folded user image keeps its `<w>x<h>` anchor on installs without Pillow (CI Python 3.10) instead of degrading to a bare sha; `is_vision_mime` / `image_mime_for` are whitelisted as public exports, and the anchor test builds a valid PNG fixture with `zlib`/`struct` so the 64x64 assertion holds with or without Pillow.

## 5.17.0 — 2026-12-18

### Added — reading and vision

- **PDF as a normal file (`tokensafe/pdf_reader.py`, `smart_read_file`)**: `.pdf` (and a `%PDF-` magic header) is read before the binary check — text layer via pymupdf → pypdf → `pdftotext`, `pages='1-3'|'1,4-6'|'all'`, bounded to 20 pages / 20k chars, `no_text_layer` reported honestly; `include_image=true&page=N` renders the page into the existing downscale + per-session dedupe path; no backend installed yields a `pip install pymupdf` hint, never a traceback. Metrics: `PDF_TEXT` (measured), `IMAGE_PDF_PAGE` (estimated).
- **Delta screenshots and region crop (`tokensafe/image_delta.py`, `smart_read_file`)**: `region='x,y,w,h'` crops before downscale (PDF pages too); a re-read of an edited image whose tiles are ≥80% unchanged (`TOKENSAFE_DELTA_MIN_UNCHANGED`) returns only the changed-tile bottom line with a `[TS image delta]` header and an `IMAGE_DELTA` event; visually identical recompression sends no image; `force_full=true` sends the frame.
- **TIFF/HEIC/AVIF and omission honesty (`tokensafe/binary_files.py`, `tokensafe/image_downscale.py`, proxy)**: `VISION_MIME`/`is_vision_mime` name the formats providers accept inline; TIFF/HEIC/AVIF/BMP are re-encoded to PNG on delivery (pillow-heif registered when present), a container that cannot be converted is reported as NOT shown, and the proxy rewrites such user images in place or replaces an undecodable one with an explicit `You did not see this content` marker. SVG stays a text asset.
- **Proxy image care (`proxy_pkg/`)**: user-attached images are auto-downscaled before dispatch (`TOKENSAFE_PROXY_IMAGE_MAX_EDGE`, `PROXY_IMAGE_DOWNSCALE`), and an attachment aged out of the recent window (past the frozen cache boundary) becomes a deterministic `[TokenSafe Ledger: image <sha12> ... folded]` anchor instead of being re-sent verbatim (`TOKENSAFE_FOLD_USER_IMAGES=0` disables).

### Added — proxy budgets and the wire guard

- **Session/subagent budgets (`tokensafe/session_budgets.py`)**: per-session and subagent call/token ledgers (6h TTL); budgets default to 0 (accounting only) and are set via `TOKENSAFE_SESSION_TOKEN_BUDGET` / `_CALL_BUDGET` / `TOKENSAFE_SUBAGENT_TOKEN_BUDGET` or the `session_token_budget` / `session_call_budget` / `subagent_token_budget` config keys. Soft limit: one-time tail nudge + `SUBAGENT_BUDGET_WARN`. Hard limit: harder fold first, then `429` + `SUBAGENT_BUDGET_STOP` when folding saves <20%.
- **Wire guard for hookless sessions (`TOKENSAFE_WIRE_GUARD=auto|all|off`)**: subagents and hosts that skip hooks get the same policy at the proxy boundary — injected instructions in tool results are quarantined, canaries block, generated commands go through `screen_command()` and generated writes through `TokenSafeGuard.inspect_file_write()`; a blocked call is replaced by a refusal in both JSON dialects and in streamed SSE (tool-call events buffered to 64 KiB). `WIRE_GUARD_BLOCK` / `WIRE_GUARD_QUARANTINE` recorded as estimated.

### Added — hooks and eval honesty

- **Native-Read redirect gate (`mcp_enforcement.redirect_native_read`, `TOKENSAFE_NATIVE_READ_REDIRECT`)**: `false` records/advises the bypass but never denies the host's own Read. `eval_harness.stats_protocol().notes` and a `## Notes` report section state that no eval arm runs host hooks, so the redirect is not measured there (`docs/eval/NOTES.md`).

### Added — Antigravity wiring and diagnostics

- **Shell-guard telemetry (`tokensafe/guard_telemetry.py`)**: per-agent counters in `data/guard_scans.json` (scanned, blocked, warned, by_check), recorded on every live scan in `adapter_core.guard_command` and the Antigravity `pre_tool_use` shell branch; `tokensafe doctor` prints `GUARD SCANS` with the block rate, so “nothing to block” is distinguishable from “the guard never ran”.
- **Single user-level Antigravity registration**: the plugin ships hooks/skills only; the MCP server is registered once in `~/.gemini/antigravity/mcp_config.json` under the plain name `tokensafe` (no more `mcp_tokensafe_tokensafe_*`), with `TOKENSAFE_ANTIGRAVITY_PLUGIN_MCP=1` as the legacy escape hatch and `disabledMcpServers` honored as opt-out. `doctor` prints the actual tool prefix and the 7-day `UNKNOWN_TOOL` count.
- **Duplicate MCP registrations (`tokensafe/mcp_duplicates.py`, `doctor`, `doctor --fix`)**: finds servers launched twice for one host (user config + plugin manifest, two configs, same command under two names), names the owner of each copy, and `doctor --fix` disables the redundant entry (with a `.backup`) or renames the redundant plugin manifest; `--dry-run` prints without writing.

### Added — waste report, self-benchmark and verification evidence

- **`tokensafe report --waste` (`tokensafe/waste_report.py`)**: read-only report over the metrics DB ranking what still costs tokens — repeated reads, loops/mistakes, `apply_edits` without `path` (`APPLY_EDITS_NO_PATH` event), large folded results, fold-then-expand, cache misses, guard blocks — each with count, tokens at stake and the concrete action.
- **`tokensafe bench --repo DIR --tasks FILE --arms A,B` (`eval_harness.render_delta_table`)**: the eval harness pointed at one repository, with a `## Delta vs plain` table (model calls / solved, cache hit %, USD / solved, turns / solved, schema share of input; direction-aware “better”); `--dry-run` prints the plan as JSON and makes no provider call.
- **OUMV static-verify evidence (`review_gate.py`, `review_policy.py`)**: `VerificationEvidence` gains `oumv_verdict` / `oumv_stack` / `oumv_details`; the opt-in `oumv_verify` policy key (absent from defaults, so existing policy hashes do not move) runs offline static verify for changed files inside an OUMV-supported stack. Evidence only: `UNKNOWN` stays `skipped`, failures never add blocking findings.
- **Browser telemetry in live `oumv verify` results (`oumv_gateway.py`)**: `browserTelemetry` from OUMV 1.20+ is bounded to the schema caps (errors ≤10, network errors ≤20) and gets a one-line `summary` (console/network error counts, layout shift, aria).
- **Shared Context Bus, step 1 (`tokensafe/context_bus.py`)**: a per-project, machine-local append-only fact stream (`data/projects/<hash>/context_bus.jsonl`, redacted, 400-char text, 12h default TTL, 200-entry cap) with `publish` / `recent` / `digest`. `session_context(action='remember')` also publishes to the bus (unless the memory guard quarantined the entry) and `recall` returns other sessions' fresh bus hits under `shared`.

## 5.16.19 — 2026-12-18

### Added — P4 safety suite: untrusted content, canaries, memory poisoning, test integrity

- **Content screening (`tokensafe/content_screen.py`)**: a two-stage screen judges untrusted text (a fetched web page, a tool's output) and `quarantine()` wraps a flagged page in the untrusted-content frame instead of dropping it; `read_web_page` routes every fetched page through it and clean pages come back byte-identical. `tokensafe screen "<text>" [--file PATH]` from the CLI.
- **Honey-token canaries (`tokensafe/canary.py`)**: a canary is a `TS-CANARY-…` string planted where a secret would be; touching it in a command, a file write or tool output blocks with a refusal that echoes the token, so the block survives a subagent hand-off. `tokensafe canary <list|mint|scan|revoke|rotate>`.
- **Memory-poisoning guard (`tokensafe/memory_guard.py`, `tokensafe/project_memory.py`)**: an entry the user did not write and a human did not add by hand is screened against absolute thresholds before it becomes durable; a suspect entry is queued for confirmation (`quarantined: true`) and never auto-promoted.
- **Test-integrity advisory (`tokensafe/test_integrity.py`)**: `tokensafe test-integrity --diff <file|->` flags grading-config edits, removed assertions, skips, tautological asserts and empty test bodies; advice, not a block.
- Tests: `tests/test_p4_safety.py`.

### Added — subagent parity: a delegated agent starts oriented

- **`SubagentStart` (`hooks/claude_code_hook.py`, `hooks/kimi_hook.py`, `tokensafe/install/hooks.py`, `.claude-plugin/hooks.json`)**: a subagent is a fresh context window, so it gets the short orientation a `SessionStart` gets — resume card, dead-end guard, provenance — without the full project banner that would eat its budget; the one-shot marker is keyed per `agent_id`, so the parent's own marker cannot starve it. The installer registers the event and the plugin manifest declares it. Tests: `tests/test_subagent_parity.py`.

### Added — context continuity (P0–P3)

- Epoch ledger persistence, eval provenance and gates, the one-shot resume card (`[TokenSafe Resume Card]`) folded into `SessionStart`, and `apply_edits` payload robustness (dense-code retry, array hunks, mismatch reporting).

### Added — hook budget, review calibration and team reviewers

- Hook-budget report plus a CI gate against the baseline, `review calibrate`, a Tier-0 coach, inline review annotations and team reviewers.

### Fixed — a finishing write's reply is no longer lost at EOF

- **EOF drain (`tokensafe/mcp/protocol.py`, `tokensafe/call_context.py`)**: `_drain_calls` swept a started write the instant `write_phase_done` flipped, so a busy scheduler could mark the call finished before its response was written — `apply_edits` returned nothing for work already on disk (the flaky `test_eof_awaits_a_slow_write_and_drops_a_slow_read`). A write past its write phase now keeps a grace window (`write_phase_done_at + grace`) to hand its reply back. A fresh server also clears the live-runner registry, so a zombie thread from a previous in-process server is not counted as this one's stuck call.

### Fixed — the orientation digest path no longer diverges

- **`build_orientation_digest` (`tokensafe/history_compactor.py`)**: the step-based builder now mirrors the incremental fold — the same `model_io` turn-boundary normalization and the verbatim active request — so both paths return the same digest (was a pre-existing `tests/test_perf_regressions.py` mismatch).

### Fixed — Antigravity session-log findings

- Installer removes stale legacy skills on upgrade and doctor-checks them; host-session binding uses the `call_mcp_tool` marker with a prompt fallback; host app directories are no longer taken as a workspace root; the mistakes guard skips test-runner failures; `smart_read_file` chunks to the response budget and swaps a reversed range; OUMV-capable workspaces without OUMV use get the nudge; command-rewrite details are surfaced.

### Changed — dead-code sweep and the proxy opt-out

- Removed verified-dead helpers (`archive_guard`, `review_platform`, duplicated benchmark gate and others) and wired the proxy opt-out end to end: `proxy off` persists the choice, `proxy on` clears it, install/update/repair defaults honour it, `status` shows it.

### Fixed — a pasted host reminder is not the footer

- **Footer audit (`tokensafe/protocol_enforcement.py`)**: ZCode prepends its own turn reminder to the prompt (`[TokenSafe Turn Footer — append verbatim] tokensafe.turn | … hook unavailable … recommend: session_context(action='turn')`), and on 2026-12-17 the model pasted that line as the footer. `audit_footer()` now records `placeholder: true` on `FOOTER_MISSING` when the final text carries the host's reminder markers (`tokensafe.turn`, `[TokenSafe Turn Footer`, `recommend: session_context(`) and no `⚡ **TokenSafe**` line, and `footer_reminder()` answers with the new `FOOTER_PLACEHOLDER_TEXT` that names the mistake instead of saying "printed no footer". The step reminder (`TURN_STEP_REMINDER_TEXT`) and the installed rule/directive (`tokensafe/agent_rules.py` rule 8, `tokensafe/adapter_core.py`) now say the host prefix is an instruction to quote the `⚡ **TokenSafe**` line, never a footer itself. Tests: `tests/test_footer_audit.py`, `tests/test_turn_footer_scope.py`.

### Changed — the footer shows tokens only and scales to billions

- **Footer (`tokensafe/metrics.py`)**: the `⚡ **TokenSafe**` line no longer prints an approximate dollar figure (`(~$19,729.05)`): a saved token is a counterfactual delta whose price depends on the provider, and the footer is quoted verbatim by the model. `_short_tokens` now scales a lifetime total past a billion to `B` (`Lifetime 6.58B measured`). `tests/test_turn_footer_scope.py` asserts both.

### Fixed — proxy.log is durable, timestamped and resilient to upstream drops

- **`proxy_pkg/logs.py` + `server.py` + daemon units**: `print()`ed pipeline events were block-buffered when launchd/systemd redirected stdout to `proxy.log`, so the file's mtime went stale, events vanished on restart and `tokensafe proxy status` warned "the daemon is up but nothing reaches it" for a serving proxy. Every `[TokenSafe]` line now goes through `proxy_log()` — UTC timestamp, flushed to stderr, request context (`session`/`model`/`provider`/`upstream`) on failures — and the daemon launch commands pass `python -u` with `stdout` line-buffered.
- **Upstream connection retry (`proxy_pkg/providers.py`)**: `_open_upstream_with_retry` retries once on connection-level failures (`RemoteDisconnected`, broken pipe, reset, timeouts under 20 s) before any header is sent; HTTP statuses and certificate errors are never retried. `TOKENSAFE_PROXY_RETRIES` / `TOKENSAFE_PROXY_RETRY_BACKOFF` / `TOKENSAFE_PROXY_RETRY_MAX_ELAPSED` tune it, and each retry is logged with the request context.
- **Status/log parity**: a timed-out upstream call is logged with the same `504` the client receives (`502` before), and `_upstream_error_preview` masks provider key hints like `****robe` in addition to redacting full secrets.
- **Noise**: the `Scrubbed … secret(s)` line is emitted once per session and secret-type set with `(types: …)` naming the matched patterns; the opt-in per-request access summary (`TOKENSAFE_PROXY_ACCESS_LOG=1`) prints status and latency.
- **MCP clean exit (`mcp/protocol.py`)**: `KeyboardInterrupt` during the stdin read now exits quietly instead of dumping a traceback into `mcp.log` on every host teardown. Tests: `tests/test_proxy_log_resilience.py`.

### Fixed — timestamps are stored, compared and shown in the right timezone

- **`tokensafe/timeutil.py` + `tokensafe/metrics.py`**: the metrics DB stored naive local wall-clock timestamps and readers interpreted them as UTC (and vice versa on telemetry sync / protocol-enforcement epoch conversion), shifting events by the machine's UTC offset. Instants are now written as naive UTC (`utc_now_iso` / `utc_cutoff_iso`), legacy local rows are migrated once (`_migrate_timestamps_to_utc`), and `stored_ts_epoch` / `parse_stored_ts` read them back consistently. The dashboard renders stored UTC in local wall-clock time; the statusline day boundary is local midnight converted to UTC; `smart_read_file` unchanged stubs carry an offset-bearing `mtime` (`...Z`/`+00:00`) that round-trips through `if_modified_since`. Covered by `tests/test_timezone_utc.py` and `tests/test_read_verify_regressions.py`.

### Fixed — the MCP handshake reports the real version

- **`_package_version` / `SERVER_INFO` (`tokensafe/mcp/_shared.py`)**: the MCP `initialize` result announced `5.16.10` while the release was 5.16.13. The monolith split left a version literal in `_shared.py` (the copy `protocol.py` actually sends) while `mcp_server.py` kept the bumped one, and `release.py` only verified the facade. The version is now derived from `tokensafe.__version__`, the facade literal is gone, and the preflight reports a hardcoded `"version": "X.Y.Z"` in either file (`tests/test_release_guards.py`).

### Changed — the turn footer arrives with the tool result (no extra round-trip)

- **`_attach_turn_footer` (`tokensafe/mcp/protocol.py`)**: the `⚡ **TokenSafe**` footer now ends the result of every TokenSafe MCP tool call bound to a host conversation, so the model quotes the footer from the last result it already has instead of spending a dedicated `session_context(action='turn')` call after its work (398 such calls in the 84-session ZCode sample). `session_context(action='turn')` still returns the same `footer` field (and the full JSON); `TOKENSAFE_FOOTER_PIGGYBACK=0` restores the old behaviour. The footer and step reminders (`tokensafe/protocol_enforcement.py`) and the installed rules (`tokensafe/agent_rules.py`, `tokensafe/adapter_core.py`, `tokensafe/install/_shared.py`) now say the footer already arrives with every result.

### Fixed — a nested runner's "✗ FAIL" is not a command failure

- **`_command_failed` / `_exit_code_from_output` (`hooks/post_tool_use.py`)**: the PostToolUse hook treated `FAIL:` / `FAILED (` text as a failure whenever the payload carried no `exitCode`, so a `tokensafe wrap` run that printed a nested `bun test`'s `✗ FAIL` and exited 0 was recorded as "Command failed (exit err) … code 0" (five rows in the 2026-12-16 logs). The return code is now the source of truth: the wrapper's own `Command exited with code N` line (last match) is read when the host reports none, and the text heuristic only runs when no code exists at all. `tests/test_mistakes_guard_quality.py` covers both directions.

### Fixed — the local proxy starts again on Windows (cp1252)

- **`run_proxy` / `main` (`tokensafe/proxy_pkg/server.py`)**: the startup banner prints `⚡` (U+26A1) before `serve_forever()`, and a cp1252 stdout (redirected pipe, which is how the installer starts the daemon) raised `UnicodeEncodeError`, so the process died and the proxy served nothing. Both entry points now call `ensure_utf8_stdio()` first (`tests/test_stdio_utf8.py` covers the case).

### Fixed — `scoped_search` answers instead of timing out empty

- **Transport vs. search deadline (`tokensafe/mcp/_shared.py`, `tokensafe/mcp/search_tools.py`)**: the search budget (6.5 s) equalled the transport cut (6.5 s), so the worker was still serialising its partial answer when `_execute_with_timeout` fired — the caller got "execution exceeded 6.5s timeout" with no data (14 such answers in the 2026-12-15/16 Antigravity logs). The transport now waits at least 8.0 s, the search keeps its 6.5 s internal deadline minus a 1.2 s serialisation reserve, and the result arrives marked as partial.

### Fixed — `_fallback_error` names the real failure

- **Timeout, unknown-tool and empty-result branches (`tokensafe/mcp/_shared.py`)**: the generic "narrow the target … fall back to standard read_file / run_command" text was printed for timeouts, `unknown tool` and empty results too, pushing the model to native tools. Each now gets the advice that actually applies — a timeout on a search says the call was cut and names `path`/`scope`/`TOKENSAFE_MCP_TIMEOUT`; a timeout on an edit warns the edits may already be on disk; `unknown tool` points at `tools/list` instead of a fallback.

### Fixed — `batch_search` accepts bare string queries and `glob=`

- **Query normalisation (`tokensafe/batch_search.py`)**: `queries: ["foo", "bar"]` crashed every query with `'str' object has no attribute 'get'`; strings are now normalised to `{"query": q}`, `glob` is accepted as the pattern for glob queries, and a query that crashed reports what was asked instead of an empty `[search]` header.

### Fixed — `tokensafe tests` finds the user's suite

- **Parallel-runner gate (`tokensafe/commands/wrap.py`)**: `tokensafe tests` ran the engine's own `scripts/test_parallel.py` from the install directory, so an installed build died on `No module named 'tests._isolation'` and the user's repo was never touched. The gate now requires `tests/_isolation.py` to exist before delegating.

### Fixed — MCP stderr goes to a log instead of vanishing

- **`_log_stderr` (`tokensafe/mcp/protocol.py`)**: MCP server stderr (startup tracebacks, `server name tokensafe failed to load: exit status 1`) was discarded, so crashes in the host logs were unreproducible. Tool and server failures are now written to `~/.tokensafe/logs/mcp.log`, which `tokensafe diagnostics` exports. Test: `tests/test_mcp_stderr_log.py`.

### Fixed — error hints no longer promise a fake path

- **`apply_edits` (`tokensafe/mcp/edit_tools.py`)**: the "Retry with:" example always showed `"path": "src/app.py"`, which models copied verbatim (23 `edits[0].path is required` failures). The example now uses the caller's own path when one was passed, and the placeholder otherwise.
- **`delete_range` on MEMORY.md (`tokensafe/mcp/edit_tools.py`)**: the "read the range first" hint names the exact `smart_read_file(path=…, start_line=…, end_line=…)` call instead of leaving the range implicit.

### Fixed — ZCode usage accounting and the three context layers

- **`usage_ledger._parse_zcode_session_record` (`tokensafe/usage_ledger.py`)**: ZCode transcripts were read only in their `model-io-*.jsonl` shape, so every ZCode session ended with `offset > 0` and `llm_turns = 0 / input_tokens = 0`. Assistant `message` records with `step-finish` parts are now parsed (tokens, cache read/write, tool calls, reasoning/visible chars, epoch-ms timestamps), `prompt_tokens` uses the billed `context` where the parser knows it, and Antigravity records finally carry `created_at`, `thinking` and `tool_calls` — so `turn_inputs.jsonl` stops being all-zero estimates. Test: `tests/test_usage_ledger.py`.

### Changed — the turn footer shows money and folds

- **Footer (`tokensafe/metrics.py`)**: the `⚡ **TokenSafe**` line now carries the lifetime dollar figure next to the measured tokens (`Lifetime 1.2M measured (~$3.60)`) and, when a turn folded output, `N folded, M expanded` — in the sample the model called `expand` 13 times against 330 folds, and the footer stayed silent about it. `get_turn_summary` also returns `folded_blocks` / `expanded_blocks`. Test: `tests/test_turn_footer_scope.py`.

### Fixed — dashboard savings tables drop zero-value rows

- **`saving_breakdown` (`tokensafe/dashboard.py`)**: events that saved nothing (`RAW_SLICE` misses, hint-mode `PROMPT` records, bookkeeping markers) kept appearing in the terminal, markdown and HTML breakdowns as "+0 tokens saved". The three render paths now share one filter that keeps only rows with `saved > 0`; `summary["breakdown"]` still carries the raw counts.

### Fixed — shell guard covers Windows delete verbs and download-and-execute

- **`Guard.check` (`tokensafe/guard.py`)**: `Remove-Item -Recurse -Force C:\`, `del /s /q %USERPROFILE%\*`, `rd /s /q D:\` passed because only POSIX `rm` was recognised, and backslash paths were mangled by a POSIX `shlex.split`. Non-POSIX stages are now split non-POSIX, PowerShell/cmd delete verbs are checked case-insensitively against drive roots/profiles/wildcards, and `curl|sh`, `iwr|iex`, `iex(irm …)` and `powershell -enc` payloads are blocked as `REMOTE_CODE_EXEC`.

### Fixed — `run_helper(compute)` cleans up on Windows

- **Sandbox temp dir (`tokensafe/repo_compute.py`)**: `os.killpg` does not exist on Windows and `TemporaryDirectory.__exit__` raised `PermissionError: [WinError 32]` while a killed child still held its cwd, turning a finished result into a tool crash. The kill is POSIX-only, and the directory is removed with retries.

### Fixed — unit-test fixtures stay out of the user's mistakes ledger

- **`MistakesLedger` (`tokensafe/mistakes.py`)**: a test bench now uses a temp data directory, so fixture failures (`/same.py`, `/app/wallet.ts`) no longer land in `~/.tokensafe/data/mistakes.jsonl` and get injected into the next real session.

### Fixed — release preflight checks that every module ships

- **`verify_package_completeness` (`scripts/release.py`)**: `packages.find include = ["tokensafe*"]` silently drops any subpackage directory without `__init__.py` — which is how 5.16.x shipped without `tokensafe.format_parsers.compiler_errors` and every installed user hit `No module named …compiler_errors`. Phase 0 now fails the release on such a directory (`tests/test_release_guards.py`).

 Unreleased

### Fixed — generated bytecode caches never block a release

- **`_is_bytecode_cache` (`scripts/release.py`)**: Phase 0 preflight (engine tree and the `tokensafe-api` sibling) and `_unexpected_dirty` ignore `__pycache__/` and `*.pyc`/`*.pyo` lines — Python regenerates them on every import/test run, so a stray cache no longer aborts a release.

### Fixed — auto-verify scopes to the edited file's project, not the session folder

- **`resolve_for_files` (`tokensafe/project_commands.py`, `tokensafe/batch_editor.py`)**: auto-verify resolved its test command at the workspace root even when the edit belonged to a nested project, and ran it from that root. In a folder of repos (a Python root with `tests/`, a JS site beside it) a `.mjs` edit ran the root's `python3 -m pytest -q`, which collected every repo's tests and failed on unrelated imports. Resolution now scopes to the edited files' own project (nearest ancestor with a manifest, walking up for a monorepo root declaration), workspace policy / `.tokensafe/verify.json` still win, edits spanning several projects run no single project's suite, and the command runs with `cwd` at the project it was resolved in.
- **`_python_declared` (`tokensafe/project_commands.py`)**: an existing `tests/` directory is a Python declaration only when it actually holds Python test files — a stray `tests/__pycache__` no longer declares pytest for the whole folder.

### Fixed — strict MCP enforcement redirects native Edit to `apply_edits`

- **Native edit redirect (`tokensafe/protocol_enforcement.py`, `tokensafe/adapter_core.py`, `hooks/pre_tool_use.py`, `hooks/cursor_hook.py`)**: in `mcp_enforcement: deny` the native `Edit`/`MultiEdit`/`edit_file`/`replace_file_content` of a workspace file is denied and redirected to `tokensafe:apply_edits` / `tokensafe:edit_file` (which applies the hunk and runs the project's tests in the same call). `apply_patch`/`applypatch` now go through the same multi-edit verdict. Opt out with `mcp_enforcement.deny_native_edit: false`; files outside the workspace and `advise` mode are unchanged.

### Fixed — auto-verify no longer runs the whole suite for unmapped Python edits

- **`apply_edits` unittest auto-verify (`tokensafe/batch_editor.py`)**: `resolve_auto_verify` fell back to whole-suite `unittest discover` when no test file mapped to the edited Python source (the pytest branch already skipped). It now skips with the resolver's `no test file maps ...` note, so a one-file edit no longer runs thousands of tests; an explicitly declared command (`.tokensafe/oumv.json` policy or `.tokensafe/verify.json`) still wins, and `conftest.py` / non-Python edits keep the full-suite contract.
- **Rule text (`tokensafe/agent_rules.py`, `tokensafe/adapter_core.py`, `skills/tokensafe-context/SKILL.md`)**: replaced the “use `verify='off'` for a slow suite” wording with the narrowed-auto contract — auto maps tests to the edited files, a targeted `verify='<command>'` when nothing maps, `verify='off'` only for intermediate edits of a series, full suite separately.

## 5.16.11 — 2026-12-16

### Performance — hook, MCP and core hot paths

- **Hooks & MCP (`tokensafe/skeletonizer.py`, `tokensafe/workspace_roots.py`, …)**: eliminated hook noise, guarded wide reads, fixed MCP edit/compute handling and verbose command wrapping.
- **Core, OUMV & Review (Waves 1–3)**: optimized hot paths across the core, OUMV gateway and Review Gatekeeper, and split five monolithic modules into focused ones for faster imports and smaller edits.

### Fixed — Python 3.10 / 3.11 compatibility

- **PEP 701 nested f-string quotes (`tokensafe/mcp/read_tools.py`, `tokensafe/mcp/search_tools.py`, `tokensafe/install/mcp_wiring.py`)**: removed single-quoted f-string nesting so the MCP tool layer imports cleanly on Python 3.10 and 3.11.

## 5.16.10 — 2026-12-15

### Fixed — audit hardening across TokenSafe core, OUMV gateway, and Review Gatekeeper

- **OUMV brief compaction (`tokensafe/oumv_brief.py`)**: replaced unbounded `while` truncation in `_compact_brief` with a monotonic 16-step bound so oversized non-skeleton fields cannot spin CPU at 100%.
- **Cross-process review store lock (`tokensafe/review_store.py`)**: made `_cross_process_lock` re-entrant via per-thread depth tracking so `append_decision` calling `last_decision_hash` cannot self-deadlock `flock`.
- **SQLite connection & autoprune lifecycle (`tokensafe/metrics.py`)**: made `_maybe_autoprune` synchronous to avoid tempdir teardown races and closed stale handles before reopening in `_acquire_connection`.
- **Review Gatekeeper & GitLab hardening (`tokensafe/review_gitlab.py`, `tokensafe/review_router.py`, `tokensafe/review_gate.py`, `tokensafe/review_waivers.py`, `tokensafe/review_policy.py`)**: disabled HTTP redirects with SSRF validation on outbound GitLab requests, hardened `clone_merge_request` against `ext::` and flag injection, enforced `head_sha`, rollout freeze checks, and changed-file `CODEOWNERS` scoping on approvals, normalized non-ASCII git paths with `-c core.quotepath=false`, fixed error handling indentation in `review_gate.py`, handled both `dict` and `ReviewFinding` in waivers, and allowed GitHub/GitLab token env names in `is_safe_token_env`.
- **MCP path validation & cross-stack graph (`tokensafe/mcp_server.py`, `tokensafe/cross_stack.py`, `tokensafe/treesitter_backend.py`)**: constrained `compact_conversation` transcript paths to permitted roots (blocking sensitive dotfiles), fixed cross-stack regex imports and `oumv` verify hints, and isolated tree-sitter parser state per thread.

### Fixed — the footer reminder no longer blames a call that happened

A model that called `session_context(action='turn')` and then ended its message
without the footer line got "did not call session_context", so it called the tool
a second time and still shipped no footer — the tool returns the line, only the
message prints it. `audit_footer` now stores `footer_served` with the missing-footer
row, and `footer_reminder` picks its instruction from it: call the tool, or print
the footer it already returned.

### Added — `tokensafe config`, and a way back from a bad edit

`data/config.json` was editable from two places that did not agree: the panel's
`PUT /api/config` accepted two keys with its own validation, and the CLI
accepted nothing. Both now go through one registry in `tokensafe/config_store.py`
(`mcp_enforcement`, `verify_default`, `history_fold_min_pct`,
`telemetry_disabled`), so the UI and `tokensafe config set` cannot accept
different values or spell the same value differently.

Every write is snapshotted first — full documents in `data/config-history/`,
last 20, because the file is a few hundred bytes and a document cannot
half-apply. `tokensafe config [show | path | set KEY VALUE | unset KEY |
restore [ID] [--list]] [--json]` shows the file, names the env var that would
*silently win* over the value just written (`TOKENSAFE_MCP_ENFORCEMENT` and
friends), and undoes a bad set. The pre-restore state is snapshotted too, so
`restore` is itself reversible.

### Added — `tokensafe telemetry` says what leaves the machine, and switches it off without a shell profile

`TOKENSAFE_TELEMETRY_DISABLED=1` was the only switch, which asks a user to edit a
shell profile — and an agent started from a desktop app inherits no profile at
all. `tokensafe telemetry off` now writes `telemetry_disabled` to
`data/config.json`, and `_telemetry_disabled()` (the gate every sync path checks
before dialling out) reads either one. `status` answers from local state with no
network: consent, endpoint, pending and synced counts, last attempt as `3h ago`,
consecutive failures and the last error, licence state.

`preview` is the part that mattered: it composes the *next request body* through
the same row reader and the same field mapping the sender uses
(`_format_event_row`), so a preview cannot flatter the payload it describes.
Nothing is sent, and the licence key and machine id are reduced by
`mask_secret()` to a head plus a length — enough to confirm "my key, not someone
else's", not enough to authorise anything from a terminal screenshot. The
preview also prints the list of things that are never sent (prompt text, code,
file paths, repository names, session ids).

### Fixed — a version answer cannot start an install unless the server signed it

The updater took `update_command` from an HTTP response and ran it, filtered by
an allowlist — which decides what *may* run, never whether the server asked. A
DNS or proxy answer that named an allowed command still ran. The version
response now carries an Ed25519 `signature` over
`tokensafe-version-v1\n<latest_version>\n<min_supported_version>\n<update_available>\n<force_update>\n<update_command>\n<signed_at>`,
verified against the embedded public key (plus retired keys, for rotation); an
environment variable cannot substitute the key, which is the point of pinning it
in the client.

Fail-closed on execution, not on information: an unsigned or malformed payload
keeps its banner — a newer version exists — but `update_command` is blanked and
`update_blocked` is set, so no dialog, notification or auto-update can run on
its word, and the banner says so. The same check runs on a cache hit, on the
`cache_only` panel seed and on the offline fallback, because any of those can be
the payload that reaches the notifier. The API signs with a key of its own
(`pkg/crypto/license.go`, `pkg/services/version_message.go`), not the licence
key.

### Added — `verify` picks the tests the import graph reaches, and says when it cannot

`_select_python_test_targets` mapped `pkg/a.py` to `tests/test_a.py` and gave up
on anything else, so editing a helper that `pkg/b.py` imports ran either the
whole suite or nothing. `project_commands.select_impact_tests()` walks the
cached import graph *backwards* from the edited files — `pkg/a.py` ← `pkg/b.py`
← `tests/test_b.py` counts — and keeps the nodes that are tests by name
(`test_*`, `*.test.ts`) or by directory (`tests/`, `__tests__/`), with an edited
test file kept as-is. The walk is bounded at 500 nodes.

An empty answer is never a licence to run fewer tests: `graph-cold` and
`no-impact-tests` fall back to the name mapping, and the note travels in
`ResolvedCommand` so `--verbose` can say which one answered. The same selection
now feeds the JS runner — appended after `--` for `npm`/`pnpm`, directly for
yarn, bun and a local binary.

### Fixed — an edit stores the diff baseline it will be compared against

`diff_since` compared a file against a baseline recorded when it was *read*, so
the first read after an `apply_edits` was diffed against pre-edit text and never
reported `hash_matches`. The edit now stores the post-edit bytes (files up to
128 KiB) with their `mtime_ns` and version, and the edit response carries
`ver=<hex>` per file so the client can ask for `diff_since=ver=…` without a
round-trip. Baselines are keyed by `realpath`, not `abspath`: macOS reports the
same file as `/var/...` and `/private/var/...` on consecutive calls, and two
keys for one file made an edit look like a missed read.

### Fixed — a compacted tool output no longer replaces the output it summarizes

Both hooks answered `PostToolUse` with `{"decision": "block", "reason": …}`,
which *replaces* the tool result: the model was handed a summary and told it was
the output, with no way to know what it had not seen. They now return
`hookSpecificOutput.additionalContext` instead — the summary sits beside the real
output, framed as TokenSafe's words.

The compaction gate was the other half. `compact_tool_output` reduced any shell
output over 400 chars, so `cat run.log` that happened to contain
`Tests: 5 passed` became a verdict; it now takes the command that produced the
output and refuses anything that is not a test runner
(`pytest`, `python -m unittest`, `go test`, `cargo test`, `bun test`,
`tox`/`nox`, `npm|yarn|pnpm|bun test`, `vitest`, `jest`, `tokensafe tests`),
matched per stage so `cd api && pytest -q` answers. `_extract_tool_stdout` no
longer invents an exit code from a `success`/`error` flag — only an explicit
exit code counts, which stops "PASS" being printed for a command whose status
was unknown — and the Blender reducer requires a resolved code as well. The
`TOOL_OUTPUT_COMPACT` metric records the original token count as `optimized`
with `mode: "advisory"`, because nothing was actually removed.

### Added — `guard explain` names the rewrite rules, and one switch turns them all off

`tokensafe guard explain "…"` printed a status and, when blocked, the sanitized
form to run instead — with no rule name, and nothing at all for the commands
that are *allowed* but still rewritten (`git status` → `git status -sb`, pytest
traceback shortening). It now prints each rule that would fire with its detail,
the command line that actually runs, and the tokens it saves. The rules come
from `CommandSanitizer.explain()`, so the CLI cannot describe a rewrite the
sanitizer would not perform.

`TOKENSAFE_SANITIZE_DISABLE=1` (also `true`/`yes`/`on`) turns every rule off and
returns the command byte-identical — for a wrapper that needs its exact argv, or
a CI action that diffs its command line. `rewrite_policy()` reports
`{enabled, source, env, value}`, so `explain` says "off, and why" rather than
leaving the user to wonder why nothing was rewritten.

### Fixed — a proxied session's warm prefix is no longer rewritten by its own folds

The history fold rewrites tool results and thinking blocks to save tokens; on a
warm cache those rewrites sit *before* the cached prefix and buy a full cache
rebuild — the cost the fold exists to avoid. The proxy now remembers where the
warm prefix ended (the message count of the last request that reported
`sse_cached > 0`, per key fingerprint and model, cleared on a cold restart) and
passes it as `frozen_from` to `fold_tool_results` and `fold_aged_thinking`:
nothing before the boundary is touched, and a fold that starts at or after it is
reported as `cache_free_fold` with a zero break cost in `evaluate_fold_roi`
instead of being deferred by the ROI gate.

### Fixed — media an OpenAI-dialect upstream cannot carry is a stated omission, not a silent drop

`_strip_anthropic_side_channels` popped `_tokensafe_media` unconditionally, so a
Read of a screenshot routed to an OpenAI-dialect upstream reached the model with
no image and no trace of one: the model answered as if it had seen the file.
The media becomes an explicit marker instead — `[2 image blocks omitted: the
routed upstream speaks the OpenAI dialect, whose tool messages carry text only.
You did not see this content.]` — counted by block type, prepended to a block
list without collapsing its shape, and folded in with the existing `[tool error]`
marker rather than stringifying it.

### Fixed — a config backup rotation steps over a directory instead of aborting

Some setups keep `<config>.backup.2/` as a directory of their own snapshots.
`os.replace` onto a directory raises `IsADirectoryError`, which aborted the whole
rotation inside one `try`, so the config being rewritten was left with no backup
at all. Rotation now skips directories, both for a source and a destination, and
the new copy lands in the first free `.backup[.N]` slot.

### Fixed — tsconfig aliases inherited from a package, and patterns with two stars

Two alias shapes resolved to nothing, and an alias that resolves to nothing is
indistinguishable from a repository that does not use it: imports stay unlinked
and the graph quietly answers "no dependents".

`extends` naming an npm package (`@tsconfig/node20/tsconfig.json`,
`astro/tsconfigs/strict`) was dropped on purpose — the old comment said package
configs "carry no repo aliases" — so the whole chain behind them was lost. A
bare specifier is now resolved the way TypeScript resolves it: `<pkg>/<path>`
inside a `node_modules`, `<pkg>/tsconfig.json` when no path is given, walking up
from the config so a monorepo package inherits the root's toolchain. Aliases
declared *in* a package config anchor at the repository root, the only frame in
which they can point at real sources.

`compilerOptions.paths` patterns with more than one `*` (`@app/*/ui/*`) matched
nothing, because the matcher split on the first star and compared the remainder
as one suffix. Patterns are now matched segment by segment, left to right, so the
single-star case answers exactly what it did before and the two-star case
resolves. `extends` also honours a `baseUrl` that a parent declared, instead of
resolving `paths` against the child.

### Fixed — a batch search reports the same coverage a single search does

Batch queries printed `_capped` or `_partial` but never how much of the tree they
actually read, so "37 matches" from a batch looked as complete as a full scan —
the single-query tool had said `scanned 37/1,920 files` all along. Each batch
query now ends with the same `_coverage:` line and the same vocabulary:
`scanned X/Y files, complete`, `stopped at the result cap; scanned X files, total
unknown`, or `partial: <budget>`. `total unknown` is used where a streaming
search stopped before enumerating the tree; a ripgrep answer, which reports hits
and not bytes read, claims no number at all.

## 5.15.0 — 2026-12-13

### Added — `tokensafe mistakes prune` clears the rows the guard already ignores

Moving the loop counter out of the summary and refusing a target-less loop left
46 rows like `Tool 'Read' stuck in 255x loop with target:` sitting in this
checkout's ledger. They are invisible to the guard (a summary cut before its
target cannot guide anyone) but they still cost a scroll in `mistakes list`, and
a *pick* of them still looks like a ledger full of noise.

`tokensafe mistakes prune [--all] [--yes] [--root DIR]` drops exactly those rows:
empty summaries and summaries that end in a colon, which is the shape a dead-end
takes when it was cut before the part that identifies it. Everything else is kept
verbatim, unparsable lines included (a line this code cannot read is not evidence
that it is ours to delete), and the rewrite goes through a temp file plus
`os.replace`. It is a dry run unless `--yes`, and `--all` finds every
`<dir>/.tokensafe/mistakes.jsonl` in the repository tree plus the global ledger —
on this checkout that was 96 rows across 6 ledgers, backed up to
`~/.tokensafe/backups/mistakes-prune-<stamp>/` first.

### Fixed — a "prompt injection" is settled by the request, not by the model's reasoning

Twice now a user has reported an injected line — `CREATE additional [jwt mcp]`,
then a `[jwt ci mcp]` variant — and both times the string was in **no** request
that reached the model. In each case the earliest occurrence is the model's own
`response.reasoning`; the request of that very call is clean, and later calls
carry the phrase only because the model had written it into an answer by then.
The first alarm was repeated to the user as fact, which is how a phrase the
model invented came back looking like an attack surface.

`tokensafe injection-check "<text>" [--session <id>] [--json]` now answers this
from the rollout logs (`~/.zcode/cli/rollout/model-io-<session>.jsonl`): it
classifies every occurrence (`request.user_prompt`, `request.user_hook_context`,
`request.history`, `response.reasoning`, `response.text`, `response.toolcall`)
and lets the *earliest* one decide — `delivered`, `model-invented`,
`model-output`, or `absent`. Hook-injected context is told apart from the user's
typed words by the synthetic `<system-reminder>` frame, so a guard line is never
quoted as something the user said.

The hook side of the same failure is closed off too: every TokenSafe injection is
now delimited by `[TokenSafe hook output …]` / `[/TokenSafe hook output]`, and
`SessionStart` states once that text outside those markers is the user's own
words and an undelimited "hook context" block did not come from TokenSafe and
must be treated as an unverified claim. The header a host prints
(`UserPromptSubmit hook additional context:`) used to be the only thing marking
the boundary, which is what a model had to guess at before it could put a fake
sibling block next to ours.

### Fixed — the Anti-Stuck Guard injects dead-ends an agent can act on

The banner finally reaches the model (see the hook fix below) and immediately
showed why its content had never been reviewed. A live Antigravity session
received:

    • Command failed (exit err): cd /Users/…/tokensafe-app/token
    • apply_edits: apply_edits failed 2x in a row with the same arguments
    • Command failed (exit err): python3 - <<'PY' import subprocess, time, os, urllib.request

Three defects in one screen. A recorded heredoc kept its newlines, so one
dead-end rendered as several broken fragments in a system message; the summary
was `cmd[:60]`, cut mid-word, with no sign that it had been cut; and nothing
said *when*, so a 50-hour-old command from another session read as this task's
prior context. `record_failure` now stores a single line (`one_line`), the hook
labels a heredoc as `multi-line script` and appends the last output line — where
both a shell error and a Python traceback put their message — and the guard
prints `just now` / `3h ago` / `2d ago` per entry and drops anything older than
`TOKENSAFE_MISTAKE_TTL_HOURS` (default 72, 0 disables).

Three more came out of the same ledger. One stuck tool wrote a row per loop
iteration (`stuck in 255x`, `256x` … 46 rows), so the guard — which shows three
lines — showed only that; the counter moved to `details`, the summary is
counter-free, and the guard and `tokensafe mistakes` group by a digit-insensitive
key (`mistakes` now prints "3 distinct of 50"). A loop with no target was
recorded as `… stuck in 300x loop with target:` and is now skipped, as is any
stored summary that ends in a colon. And `tests/test_burn_and_hooks.py` tripped
the loop detector without a `cwd`, so a pytest run wrote
`Tool 'Bash' stuck in 3x loop … echo hello` into this checkout's own ledger —
the payload now carries one.

`get_guard_prompt` also has a byte budget (420 chars, 96 per line) for the same
reason the tool schemas do.

### Fixed — the suite is green under `pytest tests/`, not only `unittest`

pytest is installed in `~/.tokensafe/venv` now, and `pytest tests/` found what
unittest could not. `tests/test_benchmark_real.py` re-exports
`tokensafe.benchmark_real`, whose `test_output_gates(compacted)` is a production
helper; pytest collected it as a test and errored on a missing `compacted`
fixture (it now carries `__test__ = False`). And two verify tests guarded
themselves with `import pytest` in the *test* process, then asserted exit 5
against `python3 -m pytest` — the venv has pytest, the system `python3` does not,
so they read "No module named pytest" (exit 1) as a wrong exit code; the guard
now probes the interpreter the verifier actually spawns.

### Fixed — the three largest tool schemas no longer exceed the host's cap

Antigravity caches one JSON per advertised tool under
`~/.gemini/antigravity/mcp/<dir>_<server>/` and silently skips the ones over its
own byte cap. On 2026-12-13 the host registered 9 of the 12 tools: `apply_edits`
(4,191 B), `run_helper` (3,176 B) and `session_context` (2,493 B) were dropped
while `oumv` (2,328 B) stayed, so the cap sits in `(2328, 2493]` (the cache
directory keeps a file for every tool, so the file count does not show the drop —
the tool list does). The server was
healthy and `/tokensafe` answered; the model simply never saw the tools, and
each attempt to use one cost a turn. The prose moved out of the wire schema:
`apply_edits` is now 2,018 B, `session_context` 1,811 B, `run_helper` 1,483 B,
and the whole 12-tool surface fell from 20,316 B to 15,262 B per request.
`TOKENSAFE_MCP_PROFILE=full` gets the same binding cap: its verbose `apply_edits`
was still 3,480 B after the first pass, so a user who opted into every tool lost
exactly the tool that does multi-file edits. The verbose schema is 2,052 B now
and the 37-tool surface is 31,607 B. `tests/test_mcp_schema_budget.py` pins a
2,100 B per-tool ceiling (10 % margin under the observed cap) in both profiles,
plus a 16,000 B surface budget for the default surface and 32,000 B for the full
one, so a schema cannot grow back over the line unnoticed — and the two
`apply_edits` examples (arrays-of-lines, target-less range) that
`test_apply_edits_payload` requires are now present in both profiles, since the
byte-cap pass had dropped them from one and never added them to the other.
`environment_auditor` now reports `TOOL_SCHEMA_OVER_HOST_CAP` with the tool
names and sizes instead of only a byte total, and `tokensafe doctor` prints it.

### Fixed — `scoped_search` and `session_context(action='turn')` answer inside the budget

Both tools returned "execution exceeded 8.0s timeout" and no data. `scoped_search`
paid additive budgets: a 4 s `git ls-files` probe, a 4 s walk, a 1.5 s coverage
count, and — on zero hits with an implicit root — a second identical round, while
the per-line match loop had no cancellation check, so a slow pattern could not be
interrupted at all. There is now one deadline for the whole call (6.5 s, under the
8 s transport), the git probe and the coverage walk draw from it and are skipped
when it is spent, the line loop checks every 512 lines, a single-file `path` is
capped at 1 MiB, an escaped `\|` stays literal instead of switching the query to
regex, and the wrong-root rescue only starts with 2 s left.

The turn footer parsed the entire `transcript_full.jsonl` on every call and then
called `get_summary()`, which aggregates every event row and re-parses every
`OUTPUT_GUARD` payload for a dashboard the footer never shows. It now reads the
last 8 MiB (labelled `tail_truncated` when it applies), memoizes by
`(path, mtime, size)`, and memoizes the serving-file hash. Lifetime savings come
from `get_lifetime_measured_tokens()`, which adds the rollup row to the live
measured events in two aggregates: the rollup only accrues *pruned* events, so a
footer that read it alone printed `Lifetime 0` on any database that had never
been pruned — the same number the dashboard shows, at a fraction of the cost.

### Fixed — Antigravity hooks actually run again

Two independent faults made every TokenSafe hook a no-op. Antigravity 2.40.0
panics in `utils.scrubMessage` when a hook returns a non-empty
`map<string,string>` — `HookSystemMessage.metadata` — and `PreInvocation` fails
open, so the guard banner, quota warning, memory digest and footer nudge were
built, serialized and thrown away on every call (`hookcaller.go:105: type
mismatch: cannot convert string to message`). The user-facing banner moved to
`render_info.markdown`, a plain string field; `hooks.json` is unchanged and was
already valid. Separately, an invalid foreign `~/.gemini/config/hooks.json`
(`iai-pme` nested `hooks` under a flat event) makes the host drop the *whole
file*, and with it every hook it declares; `environment_auditor.audit_hook_manifests()`
now names the offending hook, event and entry, and `tests/test_hooks_manifest.py`
asserts the flat/grouped shapes, the matcher covering all 12 tools, the absence
of a non-empty `metadata` map, and the foreign-manifest verdicts against a fake
`HOME`. The one such file on the reporting machine was rewritten to the flat
shape after a `hooks.json.bak-<timestamp>` backup, so the `iai-pme` recall and
capture hooks run again.


### Added — `proxy on` keeps the daemon alive on Windows

Windows had no keep-alive backend, so `proxy on` registered the model routes,
printed "no daemon support on this OS" and wired nobody: every agent kept
talking to its real provider while the proxy idled. It now installs a per-user
Task Scheduler logon task (`/RL LIMITED`, no admin prompt) that starts
`wscript.exe` with a hidden window; that script runs
`%USERPROFILE%\.tokensafe\bin\proxy-daemon.cmd`, which appends to the same
`proxy.log` launchd and systemd write. `schtasks /Run` starts the task inside the
same command, so `proxy on` waits for `/health` and wires the agents exactly as
it does on macOS and Linux; if `schtasks` refuses the task, the proxy is still
started now and the message says it will not survive a logoff. `proxy off` ends
and deletes the task and removes both launcher files.

## 5.14.5 — 2026-12-12

### Fixed — the OUMV adoption share no longer counts workspaces OUMV cannot serve

`oumv_call_share` divided oumv calls by *every* tool call, so a Python-only
repository — where the routing brief explicitly says not to call oumv — diluted
the number towards zero and read as a product failure. Every `TOOL_CALL` event
now carries `oumv_stack`, the workspace's own adapter verdict (an explicit
`workspace_dir`/`root`/`project_path` outranks the bound root), and the share
divides only by calls made where an adapter exists. Calls in a no-adapter
workspace are reported as `tool_calls_no_adapter` and rows written before the
verdict existed as `tool_calls_scope_unknown`; when nothing is in scope the
share is `n/a` instead of `0%`. `oumv_call_share_all_calls` keeps the old,
unpartitioned division for continuity. `tokensafe oumv adoption`, the dashboard
line and the markdown report print the split.

### Added — the proxy tells an agent when a read result was already OUMV's job

No host hook sees the body of a read result, so the proxy is the only stage that
can say, right after the tokens were paid, that the file it just read belongs to
a stack OUMV can summarize statically (or observe live). One `[TokenSafe OUMV]`
line is appended to the trailing tool result when three things hold: the stack
has an adapter, OUMV has not already been used in that workspace, and this
session has not been advised yet. Appending to the tail leaves the cached prefix
byte-identical; the stage informs and never executes OUMV, so it cannot fail a
request. `TOKENSAFE_PROXY_OUMV_NUDGE=0` opts out, and each nudge is recorded as
`OUMV_NUDGE` with `source: proxy`.

### Fixed — the proxy daemon is no longer a local out-of-memory path

The proxy listens on loopback, any local process can reach it, and the
launchd/systemd unit keeps it alive for the life of the install. Requests had
no body cap (a `Content-Length` of 2 GB was read into memory, a chunked stream
ran until the socket closed), the threaded server put no ceiling on handler
threads, an idle client parked a thread forever, and an error after a stream
had started answered on top of it. Bodies and chunked totals are now capped
(`TOKENSAFE_PROXY_MAX_BODY_MB`, 64 MiB) and answered 413 before they are read,
live handler threads are bounded by `TOKENSAFE_PROXY_MAX_CONCURRENCY` (64)
with the listen backlog raised to 64, the client socket times out after
`TOKENSAFE_PROXY_CLIENT_TIMEOUT` (60 s), and an error once headers are out
closes the connection instead of raising. `/v1/messages/count_tokens` is
forwarded untouched: it used to run the whole optimization pipeline and return
a billed completion where the caller expected `{"input_tokens": n}`.

Also bounded: the cache-observation dicts (512 keys), `live_spool.jsonl`
(1 MiB, newest half kept) and `proxy.log` (10 MiB × 3, only when fd 2 really
is that file). A `TOKENSAFE_UPSTREAM_URL` naming the proxy itself is refused
the way a model route already was. Secret redaction now walks tool-call
arguments, the Anthropic `system` field, tool descriptions and plain string
content parts — a secret in a shell command used to reach the provider in
clear. An `x-api-key` client is no longer stripped of its key on the
OpenAI-dialect branch. `stream_options.include_usage` is still asked of an
unknown OpenAI-compatible server — without the usage chunk the cold-cache
detector is blind exactly where it matters — with
`TOKENSAFE_STREAM_USAGE_GENERIC=0` as the escape hatch for a server that
rejects the field.

### Added — the proxy shares one artifact with the team: the architecture banner

A proxied session never touched the Team Cache. It now reads and publishes
`ARCH_INDEX` — the God-Nodes banner — keyed by repository identity and current
commit; prompts, folded tool results and briefs stay local. A cold graph asks
the team before crawling on the request thread, lookups are bounded at 0.45 s,
and every failure falls back to the local banner. The gates are the existing
ones (consent, Team tier, the repo allow-list) plus
`TOKENSAFE_PROXY_TEAM_CACHE=0` for the proxy alone; `GET /api/status` reports
which gate closed, alongside the body and concurrency limits.

### Changed — one OUMV brief for hooks, MCP and the proxy

The proxy injected its own capability matrix, so the same repository could
show an agent two different OUMV verdicts depending on the path it arrived
by. It now uses `session_brief.build_workspace_brief`, the builder the
SessionStart hooks and MCP `initialize` call, memoized for a minute and
created even when a request carries no system prompt at all. Proxy events are
attributed to a client session id (host header or Anthropic
`metadata.user_id`, else a stable hash of key + model + first user turn)
instead of the single literal `proxy_session`, and the streaming usage tail is
parsed for every dialect rather than only when a translator is in play — a
passthrough stream was invisible to the cache telemetry.

### Added — Team Memory reaches a proxied session

`TEAM_MISTAKE` was readable only through MCP and the hooks, so a session
behind the proxy never heard which dead-ends this repository had already cost
somebody — one repo, two different sets of lessons. The proxy now injects the
same anti-stuck guard the SessionStart hook and MCP `initialize` send: local
dead-ends always, team-shared ones behind the Team Cache gates plus the repo
binding, 30-day age and signing policy that already govern them.
`TOKENSAFE_PROXY_TEAM_MEMORY=0` keeps the proxy out of the team half without
touching MCP. Read-only on purpose — a dead-end is a judgement the agent
makes, and the proxy only sees a request stream. The block is capped at ~220
tokens, memoized for a minute, and skipped when the system prompt already
carries its marker, so it does not double up with the hook.

## 5.14.3 — 2026-12-12

### Fixed — `replacement_file` no longer deletes what it should replace

A hunk that names `replacement_file` and also sends the schema-required
`replacement: ""` was read as "delete these lines": the file was opened only
when `replacement` was *absent*, so the content never arrived and the target
line lost its text. Found on 2026-12-12 while editing the rule: one rule item, a
CHANGELOG section and two appended test blocks disappeared while every call
reported success. The normalizer now treats an empty `replacement` beside a
file as the schema's placeholder, a non-empty one loses to the file and
records `REPLACEMENT_FILE_WINS`, and an empty `replacement` **without** a file
still deletes. The metric that counts string-form edits skips the placeholder
too, so `STRING_REPLACEMENT` keeps its meaning.

### Added — the harness measured in model calls

- `tokensafe eval` can put a host's protocol text in front of the model: an arm
  takes a `+rule[@NAME]` modifier (`default+rule`, `lean+rule@v2`), `--rule FILE`
  supplies a variant named by its file stem, and `@shipped` is the installer's
  current text. The rule is the harness's own instruction surface, so its cost
  is an arm rather than a guess.
- The eval report counts model calls and priced tokens per solved task
  (`calls_per_solved`, `output_tokens_per_solved`, `cached_tokens_per_solved`,
  `cache_hit_pct`). At a high cache hit rate the schema is billed at the cache
  price, so a token sum for instruction text says little while one extra call
  re-reads the whole context at that same rate. Rule arms are paired in the
  verdict: `rule cost [arm]` against no rule, `rule variant [arm]` against the
  unnamed rule.
- `FOOTER_PRINTED` (once per turn, at the final Stop) separates "the footer tool
  ran" from "the line reached the user". The Stop hook of the Claude Code family
  now reads the final answer from the transcript, and
  `session_context(action='metrics')` prints a 30-day printed share plus the
  served-without-proof bucket for turns where no transcript text was available.
- `tokensafe doctor prompt-audit [DIR] [--json]` audits always-on instruction
  files for harness anti-patterns — verification rituals, per-step review,
  reasoning scaffolds, fixed process, amplifiers, limits stated in advance,
  stale tool and command names, text duplicated across files — and prices each
  finding in model calls or a stale reference, not in bytes. Read-only: no rule
  file is rewritten, and nothing leaves the machine.
- The Claude Code family hook (ZCode, Claude, Kimi) gets the same measured
  (`tokensafe/budget_warn.py`): measured figures only, one warning per
  (turn, band). The helper passes the agent name to the transcript parser:
  `auto` answered a 190k-token turn with a 69-token text estimate and never
  crossed a band, so the host's hook now names the agent it runs under.
  (turn, band).
- The Live Burn Guard prices the schema rent and warns on the money: the
  `tool_schema_bloat` trigger is cost per 1,000 model calls at the cache-priced
  read (`TOKENSAFE_TOOL_SCHEMA_MIN_USD`, default $0.50), not a 15,000-token sum —
  the same schema is ~$0.28 per 1,000 calls on a cheap model and ~$1.20 on an
  expensive one. A model without a published price keeps a token floor
  (15,000) as the only signal still available. It also names one tool declared
  by two servers (`duplicate_tool_names`): that schema is paid twice and the
  model has to guess which description applies.

### Changed — the budget poll moved from the rule to the harness

Rule 6, the SessionStart directive and the bundled skill no longer tell the
model to call `session_context(action='budget')` before a large task: they say
the harness warns at the fold threshold, and `budget` is for a figure on demand.
`MANDATORY` is gone from the pointer rule.

The rule text itself is now the measured v2: a "what → when → why" rewrite,
5,585 chars / 1,473 tokens against 5,774 / 1,547, installed after the eval
gate ran on `deepseek-chat` (5 runs × 3 scored tasks per arm): both texts
solved 15/15; v2 used **8.13 model calls per solved task against 8.93
(−9.0 %)** and **$0.006663 against $0.007219 per solved task (−7.7 %)**.
Output tokens per solved task came out +4.3 % (927.5 against 889.0), which is
inside the noise band — the difference is 39 tokens with a standard error of
114 over 15 runs per arm (z = 0.34). The per-task split and the command are in
`docs/rule-v2-candidate.md`; every string the tests pin survived.

## 5.14.2 — 2026-12-12

### Added — where a heavy request's tokens actually go

- `turn_inputs` (schema v11) records the composition of one request: tool
  schemas, conversation history and tool results, counted from the request body
  rather than summed from events. `usage_turns` could only say how much was
  billed, never why. The measured answer on a live 515,838-token request: 93 %
  conversation history, 6 % tool schemas, 1 % tool results.
- `session_context(action='budget')` no longer presents the session's cumulative
  intake as the size of the current prompt (231k/200k = 116 % was two different
  numbers in one field): `used_tokens` is the last request, `session_intake_tokens`
  is the cumulative read, and `request_composition` carries the split.
  `tokensafe budget` prints both.
- The Live Burn Guard gains `heavy_input`: at 100k+ prompt tokens
  (`TOKENSAFE_HEAVY_INPUT_TOKENS`) it names the dominant part and one action —
  history → a fresh session, schemas → `TOKENSAFE_MCP_PROFILE=lean`, tool
  results → `run_helper(action='expand')`. It stays silent when the host sent no
  request body, because naming a part it never read is a guess.
- `tokensafe proxy on` wires **every** enabled ZCode provider, not the first one:
  one clone left a session on a second profile outside the proxy while the
  wiring looked healthy. `proxy off` restores all of them, `proxy status` lists
  them, and a model added to a clone by hand is dropped on the next pass (it is
  not served by that upstream — `deepseek-flash` under a z.ai key answered
  `400 code 1211`).

### Changed — the 5.15 string-replacement flip is provable before it lands

`STRING_REPLACEMENT_POLICY` now reads `TOKENSAFE_STRING_REPLACEMENT_POLICY`
(default `warn`, the 5.14.1 behaviour). The whole suite can therefore be run
against the future policy — `TOKENSAFE_STRING_REPLACEMENT_POLICY=reject
python -m unittest discover tests` — which is how the flip was validated: 3 295
tests pass under `reject` and under `warn`. Getting there converted 91 hunk
payloads in 23 test files to arrays of lines, made the four tests that assert
the deprecation warning ask for `warn` explicitly, and fixed two tests that
reused one `edits` object across calls (`_normalize_hunks` joins arrays in
place, so the second call had been sending a string). The flip itself stays a
5.15 change.

### Changed — `run_helper` advertises every action it accepts

The enum had drifted to 7 against 11 callable actions, leaving `dict`, `image`,
`compress`, `bundle-probe` and `deps` callable but invisible and eight of their
parameters unreachable. All 12 are advertised again, and the unknown-action
error text is now built from `_HELPER_ACTIONS` so the two lists cannot drift.
A guard test pins the equality in both profiles.

### Changed — `scoped_search.scope` is typed; open forms get their own parameters

`scope` is an enum of `code|config|all`, and `file_type` (an extension) and
`glob` (`*.tsx`) carry the open-ended forms the description used to advertise
under `scope`. `subfolder` was never a matcher keyword — a subdirectory goes in
`path`. The legacy spellings still work for programmatic callers.

### Fixed — the 2026-12-11 MCP tool audit

Eleven defects found by driving every tool on an isolated stand and measuring
1 630 symbols in the 40 largest engine modules. Version and tag are not bumped
by this entry.

**`smart_read_file(path, symbol)` no longer drops the body it was asked for.**
The response carried "Full body" while the declaration was missing or cut for
55 % of the measured symbols. `_focus_source_block` matched the raw source's
first/last line against `ast.unparse` output, where quotes, comments and wraps
differ, so it returned None and the generic head/tail fold removed exactly the
requested function. Resolution now goes through the graph and anchors the
declaration by its shape in the rendered text; a fold that cannot anchor it
returns the declaration's own source lines verbatim, and a header says
"declaration folded by this renderer; read lines X-Y" when the body really is
absent. `::` and `.` qualified names are compared as one form, so
`Class.method` resolves to its own class instead of the first textual hit.
Measured: mis-slice 55 % → 0.4 % on the same sample.
`tests/test_read_symbol_fidelity.py` and `test_read_fold_budget.py` pin it.

**Pointers follow the conversation, and every editor enforces read coverage.**
The delivered snapshot keyed on `mcp:<client>`, shared by every window, so a new
conversation inherited pointers for files it never read; it now keys on the
bound conversation. A symbol read records the declaration's line window.
`edit_file`/`delete_range`/`move_range`/`rename_symbol` injected
`allow_unread_range: True` into their synthetic payload, which made the guard
unenforceable through four of five editors. The guard's threshold is now "a read
could have been paged" (80 lines or 8 KB) instead of 80 lines only, so a large
file is guarded and a 4-line file needs no prior read.

**Edits cannot touch version-control state, and `create` + `overwrite` writes.**
A hunk rewrote `.git/HEAD`; `.git`/`.hg`/`.svn`/`.tokensafe` paths are now
refused on the realpath, so a symlink cannot launder them. `create` with
`overwrite: true` on an existing file answered "Applied 1 file(s)" and wrote
nothing, because the write loop treats any zero-hunk entry as a no-op.

**`scoped_search` modes match their names.** `mode='git'` passed the search term
as the git command line, so the first token failed the read-only allowlist and
the mode could never run; the command is validated up front and a search term is
refused with the contract. `scope='ext'` and `'subfolder'` became the literal
extensions `.ext`/`.subfolder` and scanned nothing; they mean source extensions
and the requested directory. The Python walkers now honour `.gitignore` like the
ripgrep path already did.

**`repo_map` names its targets.** A folder of repositories was accepted as one
project root and crawled every child until the tool timeout (9 repos, 59 s); it
now names the repositories and shows a working call. `depth=0`/`-1` were
clamped to 1 in silence; a non-integer was swallowed. Both are errors now.

**`run_helper` reads what it documents.** `compress` took `code`/`command` in
the schema but only read `prompt`, so compacting source returned the empty
PASS_THROUGH payload. `deps` never consulted `root`/`cwd`, so a lockfile
relative to the named project resolved against the session workspace. The
`guard` description promised "shell/code safety"; it is a protocol and
destructive-command check, not a sandbox, and now says so.

**`session_context` explains itself.** `budget` passed `transcript_path` straight
through, so a directory, a missing file and no argument gave the identical
payload with no hint that the number was an estimate. `turn` reported the
version the importing module saw on disk rather than the engine the serving
process loaded. `prune` without a transcript failed with a bare "missing
required" the schema never mentioned.

**`oumv` answers a cold graph.** `brief`/`index` built the graph inside the call
and ran past the 30 s tool timeout on a cold repo while the warm `graph` action
answered in 77 ms; they answer `{status: warming, retry: …}` and warm in the
background. `mutate` on a directory reached the writer and failed as
`[Errno 21] Is a directory: .tokensafe_atomic_xxx`; it is refused before
anything is written.

**A paused tool is an error, not empty data.** `smart_bundle` and the API
surface map returned `isError: false` with only a quota banner when the monthly
limit was reached, which reads as "no data" and invites a retry. They return
`isError: true` plus `structuredContent.error = "quota_exceeded"`. Tools that can
still degrade (a capped search, the raw diff, the first 250 lines of a read)
keep answering normally.

Schemas now document the parameters that were bare (`run_helper.code`,
`command`, `package_name`, `lockfile_path`, `diff`, `hash`, `image_path`,
`max_edge`, `prompt`; `session_context.transcript_path`, `model`;
`repo_map.depth` with `minimum: 1`). `METRICS.md` states what `measured` means
for synthetic events.

### Changed — a verify verdict is reused while nothing changed (5.14.1)

- `apply_edits(verify=...)` caches a PASS under the command, the edited files'
  content hashes and a digest of the tree's (mtime, size) manifest, with a
  10-minute TTL. The response says so — `Inline Verify … ✔ PASS (reused)` plus
  `verdict reused: nothing it covers changed since just now (saved 7.84s)` — so
  "passed" can never be read as "just ran". A failure is never cached, because
  it is the thing the agent is about to fix. `TOKENSAFE_VERIFY_CACHE=0` disables
  it.
- When the project's verify command measured above 3 s, the response adds
  `this verify takes ~7.8 s; the verdict is reused while files stay unchanged`
  and records `VERIFY_SLOW`. That is the signal that decides the resident
  worker, which stays deferred until the eval measures it on a slow repo.

### Changed — `replacement` as a string is deprecated (5.14.1)

- A hunk may still send `replacement` as one string, but the response now
  carries `replacement as a string is deprecated: send an array of lines (the
  string form is rejected from 5.15)` and the use is counted as
  `STRING_REPLACEMENT`. The string form is the one the host parser rejects
  before TokenSafe sees the call (12-14 % of `apply_edits` calls), so 5.15
  rejects it in our validation. `replacement_file` stays supported: it reads a
  file and never travels through JSON.

### Changed — `tokensafe eval` measures the real tool surface (5.14.1)

- Arms are `plain`, `default`, `lean` and the opt-in `default+skel`. The
  TokenSafe arms declare the product's own schemas, in the function-calling
  shape a host sends, and run through `handle_tool_call`. Tool answers reach
  the model as the tool's text, not a JSON-quoted copy, and a whole-file read is
  no longer cut to 6,000 characters, which made it look as small as a slice.
- What that shows: the twelve-tool surface is ~6,000 tokens of schema on every
  model call, the six-tool `lean` one ~4,100, against ~360 for the plain
  read/grep agent. The 5.14.0 stub arms did not carry that rent, so their
  "TokenSafe is cheaper" was flattered. `docs/AGENT_SETUP.md` said ~2,200 and
  ~1,268; it now carries the measured figures.
- The report leads with `cost_per_solved` and `turns_per_solved`; `replay_share`
  stays a diagnostic column (any multi-turn loop approaches 1.0) and is no
  longer a gate. Read-only tasks carry `"smoke": true` and stay out of the
  summary and gates: decisions come from the edit tasks, whose oracle is the
  test suite.
- Two budgets remain — verify share of wall (20 %) and schema share of input
  (15 %) — and one question is asked of each TokenSafe arm against plain: does
  it cost less per solved task. Bytes per tool call is a column, not a gate:
  the old absolute budget of 8,800 equalled TokenSafe's own per-response wire
  cap and could not trip, and a comparison with plain says nothing on edit-only
  tasks, where an `apply_edits` answer carries the verify verdict and a plain
  write answers in a few bytes. Each gate prints one way:
  `ok: … under the budget` or `OVER: … <the work it names>`; it used to print
  "clears" for a value over the threshold. A run that ends in an error is
  counted under `errored` and left out of the means, because its zeros made an
  arm look cheap. When nothing completes, the report says "nothing was
  measured", evaluates no gate, exits 1 and refuses `--publish`.
- A misspelled arm is refused before the provider is called; it used to run as
  `default` and spend the budget.
- The TokenSafe arms run the product's own inline verify: the edit and its
  verdict come back in one call, as in a session. The harness used to force
  `verify="off"` and count only its own `run_tests`, which charged the arm a
  separate turn and hid both the inline verdict and the cache.
  `verify_share_of_wall` now includes those runs, and the report counts reused
  verdicts. The suite itself scores an edit, whichever tool the agent used to
  see a verdict.
- Eval traffic no longer lands in the user's metrics: each run works under a
  throwaway data directory, so its tool calls, verify cache and config are not
  savings and are not synced.
- A task can load its fixture from real files next to the tasks file
  (`fixture_dir`). `fix-loyalty-discount` uses it: the failing test does not
  say which file is wrong, so the agent has to search and read. The other two
  edit tasks are one-line fixes and measure the floor.
- `tokensafe stats --json` prints an `events` section with the count per event
  type, so `STRING_REPLACEMENT` is readable there.
- `TOKENSAFE_TOOL_PROFILE` is accepted as an alias of `TOKENSAFE_MCP_PROFILE`.
- Several repos: `--repo` repeats, `--repos a,b` splits one budget across the
  targets, the table has one column per (repo, arm), and a repo is named by its
  folder rather than by an absolute path. `--publish` writes
  `docs/eval/latest.json|md` for review and never writes into the site repo.
  The site does not read this report yet: `public/bench/bench.json` has a
  different shape, and wiring it is a separate task.
- `TOKENSAFE_EVAL_GATE=1 python3 scripts/release.py release` runs the eval
  before the bump and stops the release on the harness verdict: a measurement
  that cannot be trusted, or a shipped arm that solves none of its tasks. A
  budget that is over, an arm costlier than plain or a few unsolved runs are
  printed as `review` lines — on the small example tasks the twelve-tool
  surface is a pure cost, so "costlier than plain" is a finding to read, not a
  stop. A report without a verdict stops the release too; an empty parse used
  to read as a pass. Without `DEEPSEEK_API_KEY` the step says "skipped".
- Measured run (`docs/eval/latest.md`, `deepseek-chat`, 2 runs per task, $0.20
  for 30 runs): every arm solved all six scored runs, and TokenSafe costs more
  — $0.0041 (`default`) and $0.0034 (`lean`) per solved task against $0.0018
  for plain, at 6.2 / 6.5 turns against 5.7. On the one task that needs reading
  (`fix-loyalty-discount`) TokenSafe returns about half per tool call (752 and
  684 bytes against 1,586) and still spends 1.5–2 turns more: the fixture is
  too small for reading to pay for the surface. On the two real lookups
  (smoke, 2 runs each — a signal, not a measurement) it returns 1.7–2.2 KB per
  call against plain's 9–18 KB, and cost 45–50 % less on one and −13 % / +2 %
  on the other. `lean` cost less than `default` on four of the five tasks.
  At this sample size a difference under about 2× is run-to-run noise: plain's
  cost on the same lookup moved from $0.0137 to $0.0215 between two runs of
  this release. The inline verify ran on every TokenSafe edit and no verdict
  was reused (one edit per run); verify is 1–2 % of wall here.
- The `scoped_search` description now says `include="skeleton"` is only worth it
  when the next step reads that hit file: the measured run showed it regressing
  (4/6 vs 6/6 solved, +1.8x bytes) when it prefetched content the agent re-read
  anyway.

### Fixed — the `full` profile is a superset of the default one (5.14.1)

- `TOKENSAFE_MCP_PROFILE=full` advertised 35 names and did not include two
  consolidated tools the default profile has, `repo_map` and `run_helper`, so a
  host that reconnected with `full` could not call them by name. The list is
  now built to contain every default tool (37 names).


### Fixed — memory: the "why" was never captured (5.14.0)

- `session_context(action='remember')` had never been called: the rule only said
  "`remember` for lasting decisions", which is not observable at call time. The rule
  and the session directive now name the trigger — when the user rejects an approach
  or states a constraint — and `tokensafe memory add|pending|confirm|drop` makes the
  write deterministic.
- Auto-extraction read only assistant prose, so the store held the model's
  explanation instead of the user's reason: marketing copy, browser snapshots
  (`[ref=e16]`), step metadata, and the agent's own sentences about the tool.
  User turns with constraint patterns are now the memory source, verbatim and once
  per session; assistant guesses go to a `pending` queue that the brief surfaces
  one line at a time.
- One noise predicate (`project_memory.is_noise_text`) replaces the two weaker
  filters, and `visible_entries()` hides legacy rows from the brief, recall and the
  restore card without deleting them. `tokensafe memory prune --noise` reports them
  (dry-run) and `--yes` deletes.
- Memory rows gain `author` (user outranks agent in recall) and an optional `why`;
  referenced files are stored relative to the workspace so staleness and a future
  machine-to-machine sync do not inherit another machine's absolute paths.
- The brief now renders notes and preferences (previously a file holding only
  preferences produced an empty line) and shows a pending candidate with the exact
  confirm command.
- `tokensafe memory stats` reports the numbers a machine-to-machine sync must move:
  corpus size by author, pending candidates, confirm/drop acceptance and repeated
  constraints, plus noise still hidden. The counters live in `memory.json`, so they
  travel with the store and can be summed after a merge.

### Added — `tokensafe eval`: turns, bytes, schema tax, verify time (5.14.0)

- `tokensafe eval --tasks FILE --repo DIR --arms plain,tokensafe,tokensafe+exp`
  runs each task through the `bench-oumv` agent loop and reports what a decision
  needs: model round-trips, replayed prompt tokens (the share of the bill caused
  by extra turns), bytes per tool call, declared-schema share of input, and
  tool/verify milliseconds. Tasks are JSON (`prompt` plus oracle regexes checked
  against an `ANSWER.md` the agent writes — an answer given in chat still counts,
  so an arm is judged on its tools, not on the model calling `write_answer`).
  `docs/eval-tasks.example.json` is a working example. Artifacts land in
  `<data>/eval/`; from 5.14.1 `--publish` copies a report into `docs/eval/`.
  The report ends with the plan's budgets:
  verify share > 20 % means build the resident `testd`, replay share > 50 % means
  build the DAG pipeline, schema share > 15 % means consolidate tools, median
  bytes per tool call > 8 800 means compress output instead of adding tools.

### Fixed — generic folding keeps every error (5.14.0)

- `fold_lines` capped the kept error lines at half the budget, so a log with 200
  errors dropped 180 of them: the agent fixed one and found the next only on the
  following turn. Errors now claim the budget first and are capped only at 400,
  with the overflow stated (`... [N more error lines, see expand_ref] ...`).
- `fold_runs` collapses runs before the budget is applied: consecutive
  build/compile progress lines (> 4), passing-test lines (> 5) and exact
  duplicates (> 2) become one counted line. Error and warning lines are never
  folded, and short runs stay verbatim.

### Added — one-call web reads and search skeletons (5.13.0)

- **`read_web_page` answers with a structural map instead of a blind cut.** A page
  over the response budget returns `L120-L168 Title` lines for every heading plus a
  jump hint; `section=`, `lines="120-168"` and `query=` read the one part you need
  from the same cache entry (BM25 over the page's own sections). Measured on
  `doc.rust-lang.org/std/string/struct.String.html`: 210,361 B → 8,713 B map,
  `--query`/`--lines` warm in ~20 ms. `tokensafe web` takes the same three flags;
  `run_helper(action="web", urls=[...])` fetches up to 8 URLs in parallel and
  splits the budget between them.
- **`scoped_search(include="skeleton")` appends the skeleton of the top hit files**
  (3 by default, `skeleton_top` 1-5) and records exactly that text as delivered, so
  the follow-up `smart_read_file` answers with a pointer instead of the body: one
  call instead of search-then-read. Hits stay byte-identical; skeletons are dropped
  first when the response budget is tight.

### Fixed — a background child can no longer hang `wrap`/`tests` (5.13.0)

- `_run_wrapped_command` used `subprocess.run(capture_output=True)` with no timeout,
  so a test that left a server holding stdout blocked until the agent host timed the
  tool call out (25-60 s). The command now runs in its own process group with its
  output captured in files, not pipes: the call returns as soon as the command
  exits, keeps every byte already written, and says so — `[TokenSafe: the command
  exited, but a background child it started is still running ...]`. `--timeout SEC`
  (or `TOKENSAFE_WRAP_TIMEOUT`) adds a hard limit that kills the group and returns
  124. The engine-checkout `tests` path uses the same runner instead of its own
  un-timed `subprocess.run`.

### Changed — cold start (5.13.0)

- **Importing `tokensafe` no longer imports the version checker** (urllib, ssl,
  flock): `__version__` resolves on demand (PEP 562). `tokensafe --version` drops
  from 120-150 ms to 80-90 ms on the development machine.
- **SessionStart warms the graph and the FTS index in a detached child.** The FTS
  index used to be built by the first `scoped_search` (2.7 s on a 1.9k-file repo);
  it is now built after the hook returns, and that first search answers in ~0.1 s.
  Opt out with `TOKENSAFE_STARTUP_WARM=0`; a root is warmed at most once per 15
  minutes.

### Security — dependency floors close five cryptography and five Pillow advisories (5.12.1)

- `cryptography>=49.0.0` and `Pillow>=13.0.0` replace the previous `>=42.0`
  and `>=10.0.0` floors in `pyproject.toml`, `requirements.txt`, the npm
  launcher, the pinned runtime manifest and both installers. The lowest
  version satisfying the old floors carried five cryptography advisories
  (CVE-2026-69249, GHSA-537c-gmf6-5ccf, CVE-2026-34073, CVE-2026-26007,
  CVE-2024-12797) and five Pillow ones (CVE-2026-128066, CVE-2026-128067,
  CVE-2026-96778, CVE-2026-96644, CVE-2026-96642).
- Pillow 13 needs Python 3.11+, so a 3.10 install skips it (the marker keeps
  that install resolvable); macOS keeps the `sips` fallback.
- `~/.tokensafe/data` is created and retuned to 0700, so caches, metrics and
  delivery snapshots stay unreadable to other local users.
- `compress_prompt` now discloses its two paths: the regex compiler runs
  locally after secret redaction, and only an explicitly configured
  self-hosted BYOK provider (paid tier, `TOKENSAFE_SELF_HOSTED=1`) receives a
  long prompt.

### Fixed — the stale-MCP warning offers the plain host restart (5.12.1)

- `STALE_MCP_SERVER` used to end with "run `tokensafe repair --restart-mcp` and
  restart the host", so the only offered action was the CLI command even for an
  *unregistered* server, which `--restart-mcp` cannot stop (its stale-only pass
  skips unregistered PIDs; the host restart is what kills that child). All three
  branches now read "restart the host, or run `tokensafe repair --restart-mcp`
  and then restart the host".

### Added — cache-aware spend report (5.12.0)

- **Spend is priced per bucket, not by one flat rate.** `tokensafe/pricing.py`
  holds the published fresh / cache-read / cache-write / output rates, with
  `data/pricing.json` as an override and `priced: false` (no invented dollars)
  for models it cannot price. `tokensafe usage`, `tokensafe stats` and
  `session_context(action='metrics')` print an API-equivalent spend line.
  The turn footer stays token-only on purpose: most users pay a subscription,
  not an API invoice.
- **Schema v10 stores cache writes and per-call rows.**
  `usage_sessions.cache_write_tokens` plus `usage_turns` (one row per model
  call) let a report price the session instead of applying a token ratio to a
  flat rate. The migration is additive; older rows are priced from the session
  totals through `miss_tokens` and the host's prompt convention.
- **Codex and Antigravity report usage.** `usage_ledger` gained parsers for
  Codex `token_count` events and Antigravity `PLANNER_RESPONSE`; both hosts were
  skipped silently before, so their spend read as zero.
- **Bench marks its dollar column as an upper bound.** `usd_saved` prices
  replayed tokens at the input rate; tokens that would have been served from
  the prompt cache bill at ~0.1x. Every scenario now carries
  `usd_model: saved_tokens_x_input_rate_upper_bound` and the export repeats it
  in the `pricing` block.

### Fixed — the discovery test stopped assuming macOS (5.12.0)

- `test_claude_desktop_gemini_and_project_configs_are_discovered` wrote the
  macOS Claude Desktop config path on every OS, so the Ubuntu release job failed
  after PyPI had already published and the npm job never ran. The fixture now
  writes the path the implementation reads for this OS and skips on Windows,
  where `APPDATA` points outside the temp HOME. npm 5.12.0 was backfilled from
  the fixed `main` with a `workflow_dispatch` run of `release.yml`; the tag was
  not moved.

### Added — the schema tax names who charges it (5.12.0)

- **The Live Burn Guard warning lists the spenders.** `request.body.tools` used
  to be stringified into one total and thrown away; it is now grouped by
  `mcp__<server>__` (plugin servers kept whole), with the host-native tools in
  their own bucket. The bullet says host-native plus the top three MCP servers,
  because "host" is the one owner the user cannot disable.
- **The scan survives a huge transcript line.** One long answer can fill the
  20-line tail window by itself and hide every earlier request, which is why the
  warning could silently read zero. The schema pass now looks back up to 2 MB,
  pre-filtering on `"tools"` before parsing.
- **Discovery covers the configs people actually use.** The auditor reads ZCode
  `mcp.servers`, Codex TOML, Claude Desktop, Gemini CLI and the project
  `.mcp.json`; schema tokens come from the cached `tools/list` bytes when they
  exist and are labelled `estimated` when they fall back to the 25-token rule.
- **Panel: per-server table with a scoped disable.** `GET /api/mcp` gives
  tokens per turn, `$` per 100 turns at cached and cold rates, and last use.
  Disable asks for confirmation, edits exactly one host's config atomically
  with a `.backup` copy, and a second click is a no-op.
  `tokensafe mcp disable|enable <name> [--host claude|codex|zcode|...]` uses the
  same scope rules; display labels resolve from short aliases.

### Added — a restore card after compaction (5.12.0)

- **The post-compaction digest is now a card.** One ≤800-char block: goal, last
  state, next focus, two recent decisions with their files, the preferred test
  command, and at most two pointers into the dropped turns. Decisions come from
  `session_context(action='remember')`; stale entries and `auto_stop` guesses
  are skipped. The `COMPACTION_RECOVERY` event records the card size and how
  many decisions it carried.
- **Antigravity arms the fallback detector.** Its Stop hook never fed the usage
  ledger, so the "context dropped by half" signal could not fire there; it does
  now. Claude Code, ZCode and Kimi already delivered the digest through
  `additionalContext`.
- **The rule text points at the card** instead of "re-read everything after a
  compaction": the next prompt carries the card, and anything it names is still
  re-read with `force_full=true`.

### Fixed — footer truth, executing repair, scoped guards, no-escape edits (5.11.5)

- **`steps` counts host tools on ZCode/Claude.** Only the Antigravity
  PostToolUse hook wrote a zero-value `HOST_TOOL_CALL`, so a turn that ran
  `Bash` and MCP tools printed `no TokenSafe calls this turn | 0 steps`.
  The Claude/ZCode hook records one per non-MCP host tool now.
- **The footer window starts at the previous footer.** A `TURN_START` can land
  after the first calls of its own turn (PreInvocation fallback, superseded
  prompt, mid-turn Stop); anchoring on it dropped those calls. Calls recorded
  without a conversation marker are reported as `N unbound calls`
  (`basis=partial`) instead of zero.
- **MCP tools get a PreToolUse matcher.** Without `mcp__tokensafe__.*` their
  `TOOL_CALL` rows carried no `conversation_id`, so a bound window looked
  empty.
- **Command Repair executes classes 1-3.** `set -o pipefail`, `pkill` quoting
  and `timeout` rewrites are returned as `updatedInput` and run, instead of a
  deny plus a retry. `TOKENSAFE_COMMAND_REPAIR_AUTO=0` restores the deny;
  class 4 (pytest to `tokensafe tests`) still denies because it changes the
  tool.
- **Raw-search guard scoped to real source.** Relative targets resolve against
  the command's cwd (not the hook's), and `dist/`, `build/`, `out/`,
  `node_modules/`, caches and temp roots are allowed: `rg foo dist/` and
  `find /tmp -name '*.js'` are artifact inspection. Source trees stay blocked
  and the block now names the exact `scoped_search` call.
- **`apply_edits` without escaped source text.** A hunk may take its text from
  `replacement_file` (UTF-8, 256 KB cap): five calls on 2026-12-10 died as
  "could not be parsed as JSON" before the server saw them. `allow_unread_range`
  is accepted per hunk as well as at the top level.
- **`smart_read_file` records `FileState`.** A read satisfies the stale-edit
  check even where PostToolUse does not deliver MCP calls.

### Added — dict --add, static OUMV reads, dead-code hint (5.11.5)

- **`dict apply --add --after <key>`** inserts a new flat key after the
  anchor's line, byte-preserving, with the same round-trip check. Adding keys
  across 15 locales no longer needs hand edits. `--patch` is documented as
  `@file`, the only form that ever worked.
- **OUMV reads without a live bridge.** `TOKENSAFE_OUMV_READ` (`static` by
  default, `live`/`off` available) serves a supported file/symbol from the
  graph brief when the graph is warm; the old gate required a live dev server
  and produced 46 plain reads against 1 `oumv` call. The brief carries
  `runtime: LIVE|STATIC` (excluded from the TeamCache body).
- **Dead-code hint after an edit.** The impact annotation always prints now
  (`0 importer(s), 0 static caller(s)` means "no impact", not "no graph") and
  names symbols that the edit removed and that keep no references:
  `removed X: 0 references left (dead code candidate)`.

### Added — client bundle leaks, IAP paths, quoted critic findings (2026-12-09)

- **Client-bundled env names are blocked.** `NEXT_PUBLIC_`, `VITE_`,
  `REACT_APP_`, `NUXT_PUBLIC_`, `EXPO_PUBLIC_`, `PUBLIC_` and `GATSBY_` names
  containing SECRET/PRIVATE/PASSWORD/CREDENTIAL/SERVICE_ROLE, an
  AUTH/ACCESS/REFRESH token, or a `*_KEY` are rejected in write/edit hooks and
  `apply_edits`: the value is compiled into public JavaScript.
  Publishable/anon/public/Firebase/Sentry/Mapbox names stay allowed.
- **Mobile IAP is a critical path.** `storekit`, `iap`, `purchase`,
  `subscription`, `revenuecat` and `entitlement` join the built-in
  `critical_paths` in the engine and the hosted API, so StoreKit/RevenueCat
  diffs escalate to `tier_2`. A repo `.tokensafe/review.json` still replaces
  the built-in list.
- **Critic findings must quote the diff.** Every semantic finding now carries
  `quote` — the exact added or removed line. The engine and the hosted
  GitHub/GitLab app drop findings with an empty quote, an unknown file, or a
  line that is not in the patch, and report `critic_findings_dropped` /
  `critic_dropped`. The quote is rendered in the brief and agent loopback but
  is never persisted in the audit record.
- **`verify` names deferred work.** A live `202 Accepted` answer, or a target
  that is a job/worker/cron handler (or enqueues via Celery/RQ/BullMQ/SQS/
  `BackgroundTasks`), adds the deferred work to `scope.notExecuted`. The HTTP
  status stays spec-defined (`passed` for < 400); the agent can no longer read
  it as proof the job ran.
- **`doctor --prod` scans build output for secrets.** Text artifacts in
  `dist/`, `build/`, `.next/`, `out/` and similar directories are checked for
  provider key patterns (100 files, 512 KB each, 10 MB total) and reported by
  path and type only — values are never printed.

### Fixed — honest footer, turn binding, read coverage (5.10.12)

- **The footer shows measured and estimated, on one line.** It reads
  `⚡ TokenSafe: +6,731 measured +107,492 est | 43 steps | Session 114,223
  (6% measured) | Lifetime 16.35M measured`. A measured=0 turn no longer
  prints a bare `+0`; the estimate is named next to it. In the 2026-12-08
  Antigravity replay 96.8% of the old `Session` number was estimated while
  `basis: measured` sat next to it.
- **`basis` follows the money, not the event count.** A zero-value measured
  `TOOL_CALL` used to force `+0 tokens` while real estimated savings were
  hidden; a scoped-search-only turn now renders `+0 measured +5,000 est`.
- **`FOOTER_MISSING` is a final-Stop audit.** It no longer fires on every
  `PreInvocation` (102 duplicate rows in one replay), dedups per turn id, and
  uses the transcript's final assistant text: a served-but-not-printed footer
  is still missing, and a printed footer is not.
- **Turns start at the prompt.** A new `UserPromptSubmit` hook records
  `TURN_START` before the first tool call; the 4,318 estimated tokens that used
  to fall outside the turn (the first three `scoped_search` calls) are included.
  A new prompt over an open turn writes `TURN_SUPERSEDED`.
- **Per-call binding actually fires for MCP tools.** `hooks.json` now lists
  `session_context`, `scoped_search`, `smart_read_file`, `apply_edits`,
  `repo_map`, `run_helper`, `oumv` and `review_gatekeeper` in PreToolUse; the
  marker also carries the parent-PID chain, so two windows on one workspace
  bind to their own conversation when their chains differ (and stay `unknown`
  when they do not). The payload exposes `binding_reason`/`unknown_reason`.
- **Read windows are delivery-accurate.** A gap response records the lines it
  returned; a Zero-Spill fold invalidates the file's read windows; endpoint
  bodies are no longer recorded as delivered. `apply_edits` refuses a
  target-less range that this session never received (80+ line files) and
  offers `allow_unread_range=true`; small files stay editable.
- **Glob sees `.github`.** A shared `ALLOWED_DOT_DIRS` covers glob/fuzzy/batch
  walking and ripgrep uses `--hidden` with `.env`/key/`.git` exclusions;
  `*deploy*` now finds `.github/workflows/deploy.yml`.
- **Budget and context are visible.** The 80%`BUDGET_WARNING` now reaches the
  model's `systemMessage`, re-arms per turn/band, and the budget breakdown
  filters by conversation. The turn payload adds a measured `context` block
  (input/cache/output/peak) from the Antigravity transcript and a `ctx 261k/1M`
  footer suffix. `transcript_full.jsonl` is discovered.
- **`verify` always says something.** Omitting `verify` with the default off
  now renders `⚠ UNVERIFIED … verify_default is off`; `verify='off'` names the
  skipped command for a single hunk too.
- **`wiring_notice` is one-shot per conversation**, and install/refresh clears a
  stale notice instead of replaying it for seven days.
- **Session totals survive pruning.** A `conversation_totals` table (schema v9)
  keeps measured/estimated sums per conversation; `Session` no longer shrinks
  when old events are pruned.

- **`steps` counts every host tool.** A zero-value `HOST_TOOL_CALL` is
  recorded by the PostToolUse hook for non-MCP tools and added to
  `MCP_TOOL_USED`; a deploy turn with 16 native calls no longer reports
  "2 steps".
- **History digests are gated by measured context.** No `HISTORY_FOLD` digest
  below `history_fold_min_pct` (default 50%); the paidz replay injected 25
  digests at 16% context.

### Changed

- **SessionStart stops repeating the rules the host already has.** When the
  agent's global rule file carries this engine's block (marker
  `<!-- tokensafe:rules v<version> -->` plus the full-rule fingerprint), the
  hook sends only the dynamic state — anti-stuck guard, routing brief, burn
  warning, cumulative banner. A ZCode session dropped from 7,015 to 1,903
  characters (~1.3k tokens saved); Antigravity and Kimi dedupe the same way,
  and a host without the installed block still gets the directives.
- **The block now names its workspace.** Every SessionStart payload opens with
  `[TokenSafe SessionStart · workspace: <path>]` and a rule that a block naming
  another workspace must be ignored — hosts that replay a previous session's
  hook context (ZCode was observed replaying another project's) can no longer
  steer the agent with stale paths, briefs or dead ends.
- **Conditional bullets.** The OUMV, multi-root and i18n-catalog bullets are
  injected only when the routing brief (or a directory probe) says they apply;
  a container of repos keeps all three. Single-stack repos stop paying for
  ~460 tokens of rules they cannot use.
- **The global rule block is 8.5 KB → ~3 KB.** The twelve sections keep their
  hard invariants and tool names; the long mechanics live in the
  `tokensafe-context` skill and the MCP tool descriptions. The secret-leak
  section keeps the "Zero Hardcoded Fallbacks" fingerprint the hook checks.
- **Skill renamed `token-optimizer` → `tokensafe-context`.** The name collided
  with an unrelated third-party project; the npm package, `kimi.plugin.json`,
  installer links, docs and tests follow. Links left by the old name are swept
  only when they are ours (a link into a tokensafe package or a marked copy),
  so a user's own `token-optimizer` skill is never touched.
- **Skill and references refreshed.** The skill body is now a workflow
  reference (~14.5 KB → ~6 KB), not a second copy of the protocol; the MCP
  reference lists all 8 tools (including `review_gatekeeper`) and the current
  action sets, and the CLI reference matches the installed commands.

### Fixed — tool safety (5.11.0)

- **Syntax gate before write.** `apply_edits` parses TS/TSX/JSX/Go/Rust/Java/
  C#/PHP with tree-sitter (Python/JS as before) before any byte is written;
  a broken replacement is rejected with its line even when `verify='off'`;
  the report prints `syntax: passed|failed|skipped`.
- **Paged ranges are expandable.** The continuation marker carries the stash
  hash of the requested range; the omitted tail can be restored with
  `run_helper(action="expand", hash=…)` instead of re-reading the file.
- **Zero-Spill does not fold TokenSafe's own response.** The proxy skips body
  folding for the TokenSafe server (its 8.6KB cap already applies), and a
  requested symbol that cannot fit is named with its exact line range instead
  of being dropped by a head/tail fold. `MCP_FOLD` records the estimated drop.

### Fixed — telemetry drains its queue again

**The background worker's budget now fits a batch.** Hooks spawn
`python -m tokensafe.telemetry_sync --background`, which granted 2.5 s per
request; a 100-event batch against the hosted API takes 3.3–4.2 s, so every
tick ended in "Network error during sync: The read operation timed out". One
machine carried 426 consecutive failures (last success 2026-12-10) and 7 560
pending events: local metrics looked healthy while the dashboard stayed flat.
The worker now allows 15 s — it is a detached process, so nothing user-facing
waits — the module entry point 30 s, and `tokensafe login` /
`tokensafe activate` share the same 15 s budget instead of 3 s.

**Where the seconds actually go (measured).** A 100-event sync POST takes
3.3–4.2 s, but a batch whose events carry no savings takes ~0.5 s: the cost
is one `live_events` round trip per published event in the API's live bus,
not the SQL pipeline (2.7–5.8 ms for 100 events against a local SQLite copy).
Licensed and anonymous batches time the same, so this was a client budget
problem either way. `tests/test_telemetry_sync.py::TestSyncTimeoutBudget`
parses the engine and CLI files and fails if any sync budget drops below one
full batch.

## 5.10.11

### Fixed

- **The footer binds only to an exact or single-live conversation.** A 5s
  PreToolUse marker expired behind a cold MCP start and silently fell back to
  another window's prompt marker; the marker now lives 30s, two conversations
  with the same tool+args resolve to `unknown` instead of "newest wins", and
  the payload exposes `binding: exact|prompt|unknown`. The legacy root path
  says `turn boundary unknown` when no `TURN_START` matched, and no longer
  counts the footer call as a step.
- **A missing footer is now observable and reminded once.** The directive says
  `MCP not attached` only when `session_context` is absent from the advertised
  tool list (never because it was not called); a turn with TokenSafe calls and
  no `session_context(action='turn')` records `FOOTER_MISSING`, and the next
  prompt gets one compact reminder. `session_context(action='metrics')` shows
  `footer audits: N missing / M reminded`. The lean profile keeps
  `session_context` so the footer tool is never hidden.
- **`scoped_search` accepts the `regex` key.** Both schemas declare it, a
  `regex` pattern enables regex mode unless `mode`/`use_regex` says otherwise,
  and batch items normalize it. `apply_edits(verify='off')` on a multi-file or
  multi-hunk batch now names the project test command it skipped (recorded in
  `BATCH_EDIT.details`).
- **Adoption and install hygiene.** A first `repo_map(view='tree')` adds one
  God Nodes hint until a graph call happens; OUMV read advisories emit
  `OUMV_NUDGE` and `get_oumv_adoption()` reports `oumv_advisory_shown`/
  `_sessions`. Doctor compares each MCP server's `package_root` (and reports
  unregistered processes and split installs); `repair --restart-mcp` stops
  only stale servers, with `--restart-all-mcp` for the full stop; `install`
  repoints `~/.tokensafe/current` even when no agent is detected.

## 5.10.10

### Fixed

- **An explicit line range is a read, even for schema/SQL files.** A ranged
  `smart_read_file` on `schema.prisma`, a SQL dump, OpenAPI, lockfiles or a
  log used to return the digest/reduced form and ignore the range; the model
  then raw-read the lines. Those reducers now run only when no range is given,
  and the range path does its own paging and `RAW_SLICE` accounting.
- **`run_helper(compute)` explains its contract and stops billing failures.**
  The schema now documents `INPUT = {"root", "files": [{"path", "text"}]}` and
  the allowed imports; `program_error`/`import_not_allowed` return a hint that
  names `INPUT['files']` and `paths` globs. A failed program no longer records
  its input bytes as measured savings (a NameError claimed 33,976 tokens).
- **`scoped_search` accepts `pattern` and does not scan obvious regex twice.**
  The host rejected `pattern` before dispatch; it and `file_path` are declared
  aliases now. Batch queries with `|`/class escapes run as regex up front
  instead of a literal pass plus retry, and a result cap says how many files
  were not scanned instead of calling the scan complete.
- **OUMV status is a verdict, not a live-endpoint probe.** `status` now has a
  top-level `STATIC_READY`/`LIVE`/`NO_STACK`, `live`, `static.actions` and a
  `next` brief hint; a backend-only repo no longer reports a phantom
  `frontend/unknown` (and vice versa), and the compact form keeps the static
  fallback detail. `status` no longer marks OUMV as used, so the read/edit
  advisory still says "call brief" and `apply_edits` no longer records
  `oumv_informed` from a status-only session. `brief` labels exact sections
  `confirmed` and call sites `probable`, and the tool/installer/routing text
  is brief-first. Adoption metrics count substantive actions separately.
- **The turn footer counts the whole user turn again.** Antigravity stops the
  loop while it waits for a background task and on the budget nudge; those
  Stops wrote `TURN_END`, and the next step opened a new `TURN_START` even
  with the same prompt. The footer then said "no TokenSafe calls this turn"
  for a turn with dozens of calls. `TURN_END` is now written only for a final
  Stop (`fullyIdle`), and a repeated prompt after an intermediate Stop keeps
  the same turn. A history fold no longer resets the turn on its own.
- **The footer is bound to the host conversation, not the repo root.** The
  MCP server never receives `conversationId`; PreToolUse now leaves a
  short-lived tool+args marker that the server reads for each call. `Session`
  sums that conversation's hook and MCP events, so `+30,506 | Session 0` and
  the second-window `+0 / 2 steps` disappear. When no marker exists, the
  footer says `turn boundary unknown` instead of borrowing another window's
  numbers. `events` gains a nullable `conversation_id` (schema v8); the
  `mcp:<client>` session key is unchanged for pointer caches and telemetry.
- **`session_context(action='budget')` cannot measure another session.** A
  non-ZCode host used to fall back to the newest `~/.zcode` rollout and
  reported 398,139 tokens (199%) for a 138,660-token prompt. The ZCode scan
  now runs only for a ZCode host (or an explicit transcript), refuses a named
  session that owns no rollout, and the Antigravity budget reads its own
  transcript from `session_paths.json`.
- **The .exe install ships the Tree-sitter grammars.** `bootstrap.ps1` only
  installed `cryptography`, so a fresh .exe install reported `AST: 0/13` and
  silently fell back to stdlib slicing; the npm launcher already installed the
  optional accelerators. The list now lives in `bin/python-runtime.json`, the
  bootstrapper installs it best-effort into the same managed runtime (skipped
  in the CI smoke test), and an offline run still leaves the fallbacks active.
- **Repair is idempotent.** Identical config files are not rewritten (hosts
  watch them and reloaded MCP servers on every mtime bump) and a plugin payload
  already at the current version is not recopied (that deletion window could
  race an MCP reload). `TOKENSAFE_FORCE_PLUGIN_REFRESH=1` forces the copy.
- **A stuck handler no longer kills the MCP server.** Past
  `timeout + TOKENSAFE_MCP_HARD_KILL_SEC` it is cancelled and logged instead of
  `os._exit`, so a host that does not respawn a plugin-declared server keeps
  every tool; `TOKENSAFE_MCP_SELF_RESTART=1` restores the old exit.
- **`session_context(action='budget')` fits the host's 8 s cap.** The full
  environment audit now warms in the background; the first call reports
  `quality_score: {status: "warming"}` and later calls reuse a 60 s cache.
- **WinError 448 is a skip, not a repair failure.** A junction such as
  `~/.zcode` -> `D:\...` is usable by the host but not traversable by Python;
  `repair` printed "Repair finished with failures" and told the user to fix it.
  It now reports `skipped (untrusted mount point)` and leaves the host config
  untouched, so the Finish page and `doctor --fix` no longer end red.
- **The turn footer says when nothing happened.** With no TokenSafe event since
  `TURN_START` it prints `no TokenSafe calls this turn` instead of
  `+n/a tokens / n/a steps`, and the cryptic `| T<id>` suffix is gone (the id
  stays in the JSON). The extensionless `bin\tokensafe` next to
  `tokensafe.cmd` is no longer counted as a second launcher.
- **The update prompt survives the hook.** On Windows the MessageBox ran in a
  daemon thread of the short-lived hook process, so it never appeared; it now
  runs in a detached helper and opens a visible console for the allowlisted
  update command. A cached "no update" is trusted for one hour instead of the
  full 24 h TTL, and the detached check re-fetches with a 10 s budget, so a
  release is not hidden by an API that still advertises the previous version.
- **Tool adoption is measurable.** `TOOL_CALL` events now carry `repo_map.view`,
  `scoped_search.mode` and `run_helper.action`; `session_context(metrics)` ends
  with a Tool adoption block (repo_map by view and session, oumv actions,
  scoped_search modes, God Nodes vs smart_read_file) and `tokensafe stats`
  prints the God Nodes line. Rows written before this change count as
  `unknown`, so graph adoption is not inflated retroactively.
- **`tokensafe` works in Windows Git Bash again.** The .exe tree's
  extensionless `bin\tokensafe` was the shipped Python launcher
  (`#!/usr/bin/env python3`); `repair --windows-path` puts `{app}\bin` first
  on PATH, so Git Bash executed it ahead of `tokensafe.cmd` and `python3`
  resolved the Microsoft Store stub ("Python was not found"). The bootstrapper
  now keeps the Python entry as `tokensafe.py` and writes `bin\tokensafe` as a
  POSIX `#!/bin/sh` shim that execs the provisioned interpreter; the `.cmd`
  shims and the Provision/Setup calls target `tokensafe.py`. A tree where the
  shim exists but `tokensafe.py` is gone fails the bootstrap instead of
  installing a `.cmd` that feeds a shell script to python.
- **Antigravity's user-level MCP entry survives every update.** On Windows the
  installer migrated `tokensafe` out of `~/.gemini/antigravity/mcp_config.json`
  whenever the plugin manifest was runnable, leaving the plugin-declared
  server as the only registration; clients lost every TokenSafe tool after an
  update and had to restore the `.backup` by hand. The Windows path now keeps
  and refreshes the user-level entry, and recreates it when an older installer
  already deleted it; `disabledMcpServers` remains the explicit opt-out.
  macOS/Linux still migrate to the plugin-declared server. The uninstaller
  also removes the bootstrap-generated `tokensafe.py` / `agy-tokens.py`.
- **The update prompt shows once, not twice.** The 24 h "already asked" marker
  lived only in `version_cache.json`, which is rewritten with `os.replace`;
  on Windows a concurrent hook holding the file open makes that replace fail
  and `_mutate_cache` swallowed it, so the marker was lost and the next host
  showed the same dialog again. The dialog claim now also creates a
  per-version sentinel with `O_CREAT | O_EXCL` (immune to cache rewrites and
  to a marker write that races another host), the cache write retries a
  Windows `PermissionError` on the replace, and a prompt that never appeared
  removes its sentinel so the 24 h snooze is not burned.
- **Paid activation no longer offers the retired Cloud Prompt Booster.** The
  post-login consent prompt (`Enable Cloud Prompt Booster? [y/N]`) is gone:
  cloud prompt distillation is disabled, so asking a fresh Team/Solo user for
  consent to it only promised egress that no longer exists. The
  `tokensafe booster` toggle and `TOKENSAFE_CLOUD_DISTILL` stay for anyone
  running the distiller deliberately.
- **Cloud prompt distillation is retired.** The managed Gemini distiller cost more
  than the ~75 tokens/prompt it saved, so it is gone from the product: the
  client keeps only the local regex compiler (and BYOK providers behind
  `TOKENSAFE_SELF_HOSTED=1`), `tokensafe booster`, the `prompt_booster` consent
  and the panel toggle are removed, and `distill_history` falls back to the
  mechanical fold. The API keeps `/api/distill` only for the review critic
  (`mode=review`); prompt-mode calls get a 410, and the remote MCP server no
  longer advertises `distill_prompt`. The L3 team cache now has its own
  explicit `team_cache` consent instead of riding on the removed booster flag.
- **The Review Gatekeeper critic got its missing guardrails.** The CLI now
  waits 25 s for the critic (the server allows 12 s for Gemini plus license
  and team lookups), so a slow provider no longer reports `unavailable` while
  the server is still answering. A parsed critic `blocker` fails the gate only
  when blocking is enabled: the CLI policy key `blocking` defaults to true
  (unchanged behavior), the hosted GitHub/GitLab setting
  `semantic_critic_blocking` defaults to false; hosted findings and
  `critic_blocked` are now persisted in the review decision. The review prompt
  no longer claims AST slicing the app does not send, and release rollout warns
  when `GEMINI_API_KEY` is missing (read from `/api/admin/overview` with
  `TOKENSAFE_ADMIN_KEY`).

## 5.10.1

### Fixed

- **A second Setup no longer installs over the first.** The Windows installer
  sets `SetupMutex`, so a second launch reports "Setup is already running".
  The Finish page runs agent wiring, `repair --dedupe` and login in one
  console with a "keep this window open" banner: the two windows it used to
  open looked like a repeated installation, and closing the one that ran
  `--dedupe` left the duplicate launchers behind. `repair --dedupe` now also
  removes a same-version duplicate `.exe` tree (keeping the tree it runs from
  or `%LOCALAPPDATA%\Programs\TokenSafe`), not only a strictly older one.
- **Doctor warns about stale Setup downloads.** `%USERPROFILE%\Downloads` is
  scanned for `TokenSafe-Setup*.exe`: a versioned file older than the engine,
  or a browser duplicate (`TokenSafe-Setup (1).exe`) whose version is hidden,
  becomes a `STALE_SETUP_DOWNLOADS` issue. Nothing is deleted - a stale Setup
  reuses the AppId and overwrites the installed tree.
- **`doctor --fix` no longer writes project rule files by default.** It called
  `repair_all(include_project=True)` unconditionally, so running it from a
  repository re-created the five legacy rule files (`CLAUDE.md`,
  `.cursorrules`, `.windsurfrules`, `.clinerules`,
  `.github/copilot-instructions.md`) and their tokens. Project rules now follow
  `repair` semantics: only with `--project` or `--all`.
- **A disabled plugin manifest stays disabled.** `repair`/`doctor --fix` used
  to delete `mcp_config.json.disabled*`, copy `mcp_config.json` back into the
  Antigravity plugin tree and re-register the duplicate server in hosts that
  load that manifest. The marker is preserved now, and Antigravity falls back
  to the user-level MCP entry.

### Changed

- **Cloud prompt distillation is opt-in (off by default).** Measured on 132
  cached prompts, the managed distiller added a median ~75 tokens per prompt
  over the free local compiler (~$0.0002), while hook paths injected the
  S-expression additively: the original prompt stayed in context, so no input
  tokens were actually saved. Paid tiers now require an explicit
  `tokensafe booster on` (or `TOKENSAFE_CLOUD_DISTILL=1`), and a non-TTY
  activation no longer opts in silently. The local regex compiler stays offline.
- **Intent hints are accounted honestly.** Hook injections (Antigravity
  `injectSteps`, Claude Code `additionalContext`) record `PROMPT` events with
  zero savings plus a `counterfactual_saved` field; only the proxy path, which
  really replaces prompt text, keeps measured savings.
- **Local hint compiler.** Tier 1 now emits a capped S-expression hint
  (`hint_text`, at most 12 words) that turns fenced code into a
  `[lang: N lines]` marker and is never longer than the safe compaction.
  Locally learned templates (provider `local`) are promoted after a structure
  is seen twice, so the cache keeps working without any LLM.
- **Review Gatekeeper: tests are not Tier 0 anymore.** Test files start at
  tier_1, and test-runner configuration (`pytest.ini`, `tox.ini`,
  `conftest.py`, jest/vitest config) escalates to tier_2. A diff that removes
  assertions or test definitions, or adds `.only/.skip/xfail`, is flagged and
  cannot auto-merge: the gate must not be weakened by the diff it is checking.
- **Always-on rule files have a per-file budget.** `tokensafe doctor` now
  budgets every always-on file (`AGENTS.md`, `CLAUDE.md`, `.cursorrules`,
  `.windsurfrules`, `.clinerules`, copilot instructions, `.agents/rules/*.md`)
  at 4,000 tokens, separately from cross-IDE overlap, so one heavy file is
  visible without waiting for a duplicate.
- **Context-trap benchmark tasks.** The Go agent matrix adds
  `product-price-validator` and `order-stock-validator`, where the break sits
  in a shared validator outside the route slice; the task prompt no longer
  points at the handler.

## 5.10.0

### Fixed

- **Binary and image reads are never text-sliced.** A PNG <=1024px used to
  fall through to the text slicer and record a fake measured `TOOL_READ`
  (25 images = 4.24M in one Blender session; 60% of lifetime measured).
  The hook now returns for every image and binary asset (`.blend`, `.glb`,
  `.fbx`, `.exr`, ...), and `smart_read_file` gates images/binaries before
  any text path.
- **Metrics repair.** `tokensafe metrics invalidate --reason image-text-slice
  --apply` marks bad `TOOL_READ` rows `invalid` (non-destructive) and excludes
  them from summary/turn/sessions/prune; `tokensafe metrics audit` prints the
  split.
- **Read dedupe after edits.** A window whose file changed is no longer
  reported as "already delivered"; `apply_edits` invalidates the ranges it
  touches.
- **Footer honesty.** `Total` is now `Lifetime`; the footer adds `Session` and
  `T<anchor-id>`, counts shell steps (`COMMAND_FILTER`/`COMMAND_REPAIR`),
  excludes `invalid`, and never sums a fallback anchor from another session.
- **`ls -l*` is not rewritten.** The old `-lh` -> `-1 -p` rewrite dropped
  `-h/-l/-F` and changed size/mtime answers.
- **Error-aware folding.** Head/tail folds keep error blocks;
  `tokensafe wrap --profile blender` folds `Fra:` progress, keeps
  `Traceback`, and flags Blender's exit-0 Python exceptions.

### Added

- `tokensafe redact` (stdin->stdout); wrapped output and the MCP proxy redact
  secrets, and sensitive config reads (`cat mcp_config.json`, `.env`, ...) are
  piped through it.
- `tokensafe wrap --profile blender`; `skills/blender` ships in the npm
  tarball and the Kimi manifest.
- MCP image peek dedupe: a repeated image returns a pointer unless
  `force_full=true`; second reads are downscaled to 512px.
- The OUMV advisory is the first line of a read/edit response.

### Changed

- `scoped_search` says `Index-only` (not `Partial`) when the index covered
  N/N files.

## 5.9.15

### Fixed

- **Duplicate installs are cleaned up, not just reported.** The .exe Finish
  step now runs `repair --restart-mcp --dedupe` (a single visible prompt) and
  `doctor --fix` collapses duplicates. `dedupe` also removes a second, *older*
  .exe tree through its own `unins000.exe`; before it never touched .exe
  copies, so an old `%ProgramFiles%\TokenSafe` kept winning PATH in new shells
  and brought v5.0.10 back after an upgrade.

## 5.9.14

### Fixed

- **`tokensafe sync` reports inserted rows, not just acknowledgements.** The
  server's positional `processed` counted re-sent (already stored) events as
  "sent", so a client could drain its queue while the dashboard stayed flat.
  Sync now sums `records_saved`/`duplicates` and prints
  `New rows accepted: N (duplicates: M)`.
- **Backlog sync no longer trips the edge.** Draining ~500 events at 20/batch
  sent ~4 requests per second; Bunny's edge closed the next one without a
  response ("remote end closed connection without response"). Batches are now
  spaced (3 req/s), which is invisible for a normal 1–2 batch sync.

## 5.9.13

### Fixed

- **"Up to date" no longer means "the check failed".** `tokensafe version
  --check` used the 1.5 s hot-path budget; on a slow link the request failed,
  the engine fell back to its cache and printed `✔ TokenSafe is up to date`
  while the API advertised a newer release. A manual check now waits 10 s and
  says so when api.tokensafe.dev is unreachable. The .exe updater likewise
  reports `Could not check for updates` (with the direct Setup link) instead of
  "already current" when the version service cannot be reached.
- **E2E tests the updater, not the pip cache.** The pip job no longer purges
  pip's cache before `tokensafe update`: the previous release's updater now
  passes `--no-cache-dir`, so the hop proves the product path.

## 5.9.12

### Fixed

- **A seat's version badge no longer lags its upgrade.** Events now carry
  `client_version`/`platform`, which the API writes onto the license row during
  a plain sync. The admin/team seat used to wait for a separate
  `tokensafe version --check` from the new binary, so a client that had updated
  still showed `v5.9.6 · Update`.
- **`tokensafe sync` resumes itself after a stalled batch.** One read timeout
  used to end the run even though every acknowledged batch had already
  committed its cursor. The CLI now retries from the last synced event (up to 5
  times; never on HTTP/auth errors), so a 1,300-event backlog drains without
  manual reruns.
- **E2E waits for the PyPI wheel on the simple index**, not the JSON API, which
  lists a version while its first upload is still in flight (the 5.9.11 pip job
  tested against a wheel that appeared 15 s later).

## 5.9.11

### Fixed

- **pip self-update could silently no-op right after a release.** pip caches
  PyPI's simple index for ~10 minutes, so `pip install --upgrade tokensafe`
  answered "already satisfied" from the stale page and the engine stayed on
  the previous version (caught by Windows E2E: `tokensafe update --yes` left
  v5.9.9 right after 5.9.10 was published). The updater now passes
  `--no-cache-dir`, reads the version that actually landed, and warns instead
  of claiming success when the index has not caught up yet.
- **`tokensafe sync` looked hung on a large backlog.** It printed nothing
  until every batch had been sent, so `--force` with a 1,300-event queue sat
  silent for minutes (a client "opened the .bat and nothing happened"). The
  CLI now prints the batch size and a progress line per acknowledged batch.

## 5.9.10

### Fixed

- **Telemetry backlog no longer stalls on a 10 s read timeout.** A client
  with 1,304 pending events failed `tokensafe sync --force` with "The read
  operation timed out" and the dashboard stayed at its old total. Explicit
  sync now defaults to a 30 s timeout and 100-event batches, and accepts
  `--timeout` / `--batch-size` for slow links (`--batch-size 50 --timeout 60`).

## 5.9.9

### Fixed

- **ZCode no longer registers the MCP server twice.** The ZCode plugin copy
  included `mcp_config.json` (Antigravity's manifest), so ZCode loaded the
  user-level `tokensafe` entry **and** a plugin-provided `tokensafe_tokensafe`
  entry: 16 duplicate tool schemas and two competing MCP processes (observed
  as MCP disconnecting/flapping). The ZCode and Kimi plugin payloads now
  exclude `mcp_config.json`; the user-level entry is the single source.
  `tokensafe doctor` reports `DUPLICATE_ZCODE_MCP` and `doctor --fix` disables
  a stale plugin manifest (`mcp_config.json.disabled`).

## 5.9.8

### Fixed

- **No false "TokenSafe proxy did not answer" after install/update.** The
  daemon was probed once after ~4.8 s; on slower machines launchd was still
  importing the engine and the command warned even though the proxy came up
  seconds later. `proxy_on` now waits up to 15 s and the install/update
  health assertion up to 10 s.

## 5.9.7

### Fixed

- **ZCode is recognizable in the installer.** The target was labelled only
  "Z.ai Code", so a ZCode user did not identify it as their host. It is now
  "ZCode (Z.ai Code)" (matching the host-capabilities matrix), and Windows
  installs are detected through `~/.zcode/cli/config.json`, the `cli`
  directory, or `%APPDATA%\ZCode`.
- **Install/update E2E no longer races the release.** The tag-triggered run
  waits for what the *previous* updater reads: npm `dist-tags.latest`, the
  API `/health` version together with the versioned Setup asset, and the PyPI
  release.

## 5.9.6

### Fixed

- **Windows redirected stdout no longer aborts `tokensafe update`.** A pipe,
  log redirect or CI shell uses the ANSI code page (cp1252); printing the
  update banner's box glyphs raised `UnicodeEncodeError` before the upgrade
  started, leaving the old version installed. The CLI now reconfigures stdout/
  stderr with `errors="replace"`; the npm/pip update paths work with
  redirected output. Found by the new Windows install/update E2E job.

## 5.9.5

### Added

- **Release guard before packaging.** `release.py` now aborts if the working
  tree contains changes the release does not own. `build_packages()` packages
  the working tree, so an edit made while Phase 1 ran could ship in the
  artifacts but not in the tag (5.9.2 built with uncommitted updater code).
- **Release verification covers the Windows installer and the site card.**
  Phase 9 reports a missing `TokenSafe-Setup-<ver>.exe` or a stale
  `tokensafe.dev/.well-known/mcp/server-card.json` as pending instead of
  declaring the release done.
- **Windows CI regression check**: the installer workflow records HKCU PATH
  before and after running the bootstrapper from a checkout and fails if it
  changed (the bug that made 5.9.2 ship without an .exe).
- **`test_hygiene.py --exclude`** and the CI shuffle excludes
  `tests.test_mcp_robustness`: its real-thread timing tests are flaky under
  runner load; the module still runs in the serial and Windows suites.
- **Device login completes without a manual click.** The CLI now prints a third
  step ("Sign in and click Confirm"); the site auto-confirms the code from
  `/activate?code=…` once Clerk resolves and the terminal poll succeeds.

## 5.9.4

### Changed

- **Bare `tokensafe` now installs on a fresh machine.** A pip console script
  with no arguments used to print stats; when no agent is wired it now runs the
  installer (interactive on a TTY, `install --all-detected` otherwise).
- **`tokensafe install` without flags in a non-TTY** configures detected agents
  instead of calling `input()`; `--all-detected` is the explicit form.
- **`.exe` Provision runs `install --all-detected`**: silent installs now wire
  every detected agent, not only the ones already configured.
- **`tokensafe update` restarts TokenSafe MCP servers by default**
  (`--no-restart-mcp` opts out). For `.exe` installs it runs
  `repair --restart-mcp` through the freshly installed binary after the silent
  Setup, so no old server keeps serving the previous engine.
- **`install --all` no longer injects project rules into the engine root**
  (the `.exe` `{app}` tree).

## 5.9.3

### Fixed

- **Windows install hygiene no longer treats a checkout as an .exe install.**
  `repair --windows-path` now requires the tree to live under
  `%LOCALAPPDATA%\Programs\TokenSafe` (or carry `unins000.exe`). The 5.9.2
  CI smoke test ran the bootstrapper from `D:\a\tokensafe\tokensafe`, so it
  prepended that build directory to the runner PATH and the post-uninstall
  assertion failed; the release consequently shipped without a
  `TokenSafe-Setup.exe`. Checkouts and npm/pip trees never touch PATH now.

## 5.9.2

### Fixed

- **Windows: one active `tokensafe`.** `repair` now enumerates every
  launcher on PATH and in the known .exe/npm/pip/Git-Bash directories, reports
  each version/channel, and moves the running .exe `bin` to the **front** of
  `HKCU\Environment\Path` (exact duplicates removed, old value backed up to
  `~/.tokensafe/data/windows_path_backup.json`). New terminals then resolve
  the upgraded engine instead of an older npm/pip copy.
- `tokensafe repair --dedupe [--yes]` uninstalls redundant npm/pip copies and
  removes a stale Git-Bash shim; the .exe installation is never removed
  automatically. `doctor` reports `DUPLICATE_TOKENSAFE_INSTALLS`.
- `.exe` Provision runs `repair --windows-path`; the Finish page runs
  `setup --all` followed by `repair --restart-mcp`, so an upgrade leaves one
  current install and no stale MCP process.
- **`tokensafe update` works for .exe installs.** It resolves the latest
  release, downloads the versioned `TokenSafe-Setup-<ver>.exe` from GitHub,
  validates the PE header/size, runs it with `/VERYSILENT /SUPPRESSMSGBOXES
  /NORESTART /CLOSEAPPLICATIONS`, and exits so the replaced engine loads on
  the next start. Interactive shells get a Y/n prompt; `--yes` is required
  from a non-interactive shell. A failed download/install prints the manual
  installer URL.

## 5.9.1

### Fixed

- **macOS / CPython 3.13 SIGSEGV on exit.** `urllib.request.HTTPSHandler`
  built its default `SSLContext` in whichever thread created the handler;
  a short-lived hook/CLI exiting while a background thread was still in
  `set_default_verify_paths` raced `OPENSSL_cleanup` and crashed (crash
  report 2026-12-05, `libcrypto.3.dylib`). `tokensafe.ssl_context` now
  installs the pre-created main-thread context as the default https factory,
  and `cli`/`mcp_server` import it before any lazy module can build one.
- **Test isolation.** `test_hook_contracts` restores `TOKENSAFE_DATA_DIR` /
  `TOKENSAFE_DB_PATH` after the module (several tests set them inside a
  `TemporaryDirectory` without a per-test restore); the shuffled suite then
  pointed savings tests at a deleted ledger. The POSIX mode-bit assertion is
  skipped on Windows, where ACLs do not expose `0o600`.

## 5.9.0

### Upgrade repair (the fix for a client still seeing the old money footer)

- Injected rule blocks carry `<!-- tokensafe:rules v<version> -->`; an upgrade
  rewrites every existing global rules file — including legacy unmarked
  `TokenSafe Turn Savings ... Cumulative Total ... ($)` blocks, duplicate
  blocks and start-tag-only truncations — not only the detected hosts.
- `~/.tokensafe/data/wiring_state.json` records per-host results; failures are
  retried with backoff and the `agents_synced_version` marker advances only
  when every configured host and every rule file succeeded.
- `tokensafe repair [--restart-mcp] [--project|--all] [--json]`: forced
  reconcile of rules, MCP entries, plugins and the stable root.
  `tokensafe doctor --fix` runs it and reports per-host results.
- Running MCP servers register `{pid, version, package_root}`; doctor reports
  `STALE_MCP_SERVER`, and `repair --restart-mcp` stops TokenSafe's own MCP
  processes (opt-in; normal upgrades never kill a live session).
- Direct MCP entries now point at `~/.tokensafe/current` instead of the
  version-keyed package path, so npx/nvm/pip upgrades stop leaving stale
  commands behind. `session_context(action='turn')` gained `server_version`
  and `wiring_notice`.
- doctor detects legacy money-footer directives, unversioned blocks and stale
  installed skill copies (`STALE_TOKENSafe_RULES`, `UNVERSIONED_TOKENSafe_RULES`,
  `STALE_SKILL_COPY`).

### Windows

- Plugin installs copy only the payload a host loads (engine, hooks, skills,
  bin, manifests); copy failures are reported instead of claiming success;
  long paths get the `\\?\` prefix.
- Antigravity falls back to a user-level MCP entry in both user-level config
  locations when the plugin copy cannot be rewritten; hook wiring no longer
  writes `~/.cursor/hooks.json`; junction detection works on Python 3.10/3.11.
- Kimi: the managed plugin is the single MCP declaration; the duplicate
  `~/.kimi-code/mcp.json` entry is migrated away once the plugin is runnable.
- `.exe` Provision runs `install --self-heal` (silent upgrades repair wiring),
  `setup --all` runs from `{app}`, and a win-arm64 runtime is pinned.
- The npm launcher no longer prunes runtimes a live host may still execute
  (`TOKENSAFE_PRUNE_RUNTIMES=1` opts back in).

### pip

- The wheel ships `tokensafe/_bundle/{hooks,skills,bin,manifests}`; a pip
  install now wires agents like npm/.exe instead of failing on missing paths.

### Tests

- Windows matrix covers Python 3.10–3.13; the .exe workflow runs the
  Provision/self-heal path; new `tests/test_upgrade_repair.py` covers legacy
  rule migration, wiring-state retries, payload copies and stale-MCP doctor.

## 5.8.3

### Fixed

- **Windows Kimi Code & Z.ai Code plugin manifests.** On Windows (`os.name == "nt"`),
  `kimi_plugin` (`~/.kimi-code/plugins/managed/tokensafe`) and `zcode_json`
  (`~/.zcode/cli/plugins/tokensafe`) now copy plugin files instead of creating symlinks
  and run `_rewrite_plugin_manifests()`. `_rewrite_plugin_manifests()` also rewrites
  `kimi.plugin.json` `mcpServers.tokensafe` entries (`python3` + relative
  `tokensafe/mcp_server.py`) to `PYTHON_BIN` + `cls._mcp_server_path()`, and
  `_remove_path_safely()` cleanly unlinks directory junctions.

## 5.8.2

### Fixed

- **Windows Antigravity plugin install & manifest rewrite.** On Windows (`os.name == "nt"`),
  `tokensafe install` now copies the Antigravity plugin instead of creating a symlink whose
  POSIX `sh` / `python3` manifests could not execute under `cmd.exe`, resolves relative
  `hooks/*.py` commands to absolute plugin paths, refreshes stale manifest paths, and writes
  a user-level `~/.gemini/antigravity/mcp_config.json` fallback whenever the plugin copy
  cannot be rewritten.
- **Antigravity plugin diagnostics in `tokensafe doctor`.** `EnvironmentAuditor` detects
  symlinked or unrunnable Windows plugin manifests (`WINDOWS_PLUGIN_SYMLINK`,
  `WINDOWS_UNRUNNABLE_PLUGIN_MCP`, `WINDOWS_UNRUNNABLE_PLUGIN_HOOKS`) and disabled plugin
  mismatch, stops reporting broken Windows manifests as active, and repairs them via
  `tokensafe doctor --fix`.
- **Unattached-MCP footer rule.** `UNIFIED_TOKENSAFE_RULE` now forbids carrying over or
  estimating past `Total` / dollar figures when `session_context` is not attached.

## 5.8.1

### Fixed

- **A range hunk reports the lines it replaced.** `apply_edits` with
  `{start_line, end_line, replacement}` carries no target to echo back, so the success
  report now names the replaced line range (`range_hunks` in the JSON result) instead of
  leaving a blind replacement silent.

## 5.8.0

### Changed

- **Output Guard measures instead of blocking.** The PreToolUse hook runs after the content
  was generated, so a deny never saved those output tokens — in one session it started a
  104K-token retry cascade. Writes, wide Edits and `create`+`overwrite` now go through;
  `OUTPUT_GUARD` records 0 savings and `details.overspend_tokens` (summed into
  `output_overspend_tokens`). `TOKENSAFE_OUTPUT_GUARD=enforce` restores the old policy.
- **A requested line range is paged from the top.** `smart_read_file(start_line, end_line)`
  fills the response with the leading lines and cuts at the end, naming the exact
  continuation; the old head+tail fold left a hole in the middle of 51 reads. The read
  window counts delivered lines only.
- **`expand` is paged.** A block larger than one response comes back in pages
  (`TOKENSAFE_EXPAND_MAX_BYTES`, default 8600) instead of being cut in the middle by the
  host; a block that fits is still restored byte-exact.
- **String catalogs: a ranged read returns the lines.** The digest applies to an unranged
  read only, its advice carries the real `dict show --locale <l> --keys a.b` syntax, and
  `run_helper` accepts `root` (the dict root fell back to the installed package dir).

### Added

- **Target-less range hunks in `apply_edits`.** `{start_line, end_line, replacement}`
  replaces exactly those lines — the cheapest edit, no old text to emit.
- **Mismatch diagnosis.** A missed target gets a diff against the closest block and the
  exits that finish the edit in one retry; `match_whitespace: true` applies at a block
  that differs only in whitespace.
- **Anti-stuck on a repeated identical failure.** The second identical failing call gets a
  first line saying the repeat cannot succeed, and a row in the mistakes ledger.

### Fixed

- **`git add -A` in a sibling repository.** The guard follows `cd <repo> &&` and asks git
  for the repository; a folder of repositories no longer reports a neighbour's
  gitignored `.env`.
- `smart_read_file` with `start_line > end_line` suggests the caller's own bounds in order
  instead of a fixed `1–80`.
- Re-delivered cache hits are no longer headed `TokenSafe Subagent Firewall` on the main
  thread; the `consider symbol=… or targets=[…]` hint (39 showings, no conversions) is gone.

## 5.7.2 (unreleased)

### Fixed

- **Command accuracy reads real rollouts.** `tokensafe transcripts --accuracy` used a plain
  `bool()` on `isError`, and ZCode serializes it as the string `"False"` — every result counted
  as a failure (accuracy 0% on a real session). String booleans and string exit codes are now
  normalized in every supported schema (ZCode, Claude Code, Kimi, Antigravity).
- **Shell repair no longer changes semantics.** Removing GNU `timeout` on macOS re-quoted the
  whole command through `shlex`, so `2>&1`, `*.py` and `$VAR` were turned into literals. The
  repair now splices the original text and keeps the caller's quoting.
- **`pkill -f` is repaired only when it needs it.** A pattern that compiles (`foo(bar)`,
  `tokensafe.cli`) is left untouched; the port-to-`lsof` rewrite only fires for a pattern that
  does not compile, instead of denying working commands once per restart.
- **`--accuracy --path` fails loudly.** A missing path is an error (exit 2) instead of silently
  scanning every discovered transcript and reporting another session's numbers.
- **`apply_edits` missing-file hint** also searches the base directory subtree, so the common
  "path omitted a repo prefix" case gets a `did you mean` suggestion (not just known roots).
- **Metrics:** outcome `accuracy` (failed calls) and shell `hygiene` (masked exits, raw searches)
  are separate numbers; mixing them reported 0% for a session of green piped test runs.
- **Parallel test runner:** workers drop `PYTHONPATH`/`PYTHONHOME`/`PYTHONSTARTUP` before each
  module. The npm launcher exports `PYTHONPATH=<engine root>`, and verify subprocesses in a temp
  project imported the engine's `tests` package (`No module named 'tests.test_mod'`), which is
  why `tokensafe tests` flaked while `unittest discover tests` was green.

### Docs

- README: panel lifecycle flags (`--status`, `--stop`, `--strict-port`, `--port-fallback`),
  the accuracy report, and the `TOKENSAFE_COMMAND_REPAIR` / `TOKENSAFE_READ_DEDUPE` switches.

## 5.7.1

### Added

- `apply_edits` / tool input errors are actionable: `✖ <tool>: <reason>`, `Fix: …` and a retry
  payload, instead of "try an alternative approach". The top-level batch error is printed too.
- Missing-file diagnostics carry `base_dir`/`real_base` plus a unique-match hint; a single edit
  may name its file through `file`/`filename`/`target_file` with `cwd`.
- Panel lifecycle: strict port by default (exit 3, names the owning pid), mtime asset reload,
  `--status` / `--stop` / `--print-port` / `--port-fallback`.
- PreToolUse command repair for four shell classes, with `COMMAND_REPAIR` / `COMMAND_SHAPE`
  telemetry and `TOKENSAFE_COMMAND_REPAIR=0`.
- `tokensafe transcripts --accuracy` scorecard, panel card, and exact-slice read dedupe
  (`TOKENSAFE_READ_DEDUPE=0`).
