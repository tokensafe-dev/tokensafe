# TokenSafe Project Instructions

Welcome to the **TokenSafe** project repository.

## Project Overview
This repository implements the TokenSafe local engine for AI coding agents.
It intercepts user prompts via lifecycle hooks, compiles natural language into compact intent expressions,
slices bulky tool calls (such as full-file reads), guards secrets and unsafe commands, and provides real-time SQLite metrics tracking.

## STRICT REPOSITORY PRIVACY BOUNDARY (CONFIDENTIALITY DIRECTIVE)
- This repository (`tokensafe`) is **STRICTLY PUBLIC OPEN-SOURCE**.
- **NEVER** save, commit, or create internal architectural plans, marketing strategies, repositioning docs, roadmaps, design documents (`docs/plans/`), or internal notes in this repository!
- All internal documents, plans, strategy files, roadmaps, and business design docs MUST live exclusively in the private repository (`tokensafe-api`, specifically `tokensafe-api/docs/plans/` or `tokensafe-site/docs/`).
- If you find any internal planning or strategy document here, delete it immediately and move it to the private repository.

## Architecture Guidelines
- `tokensafe/tokenizer.py`: Zero-dependency, calibrated BPE token counter.
- `tokensafe/compactor.py`: Semantic intent extractor and S-expression serializer.
- `tokensafe/slicer.py`: Tool arguments optimizer (AST & line windowing).
- `tokensafe/type_slicer.py`: 3rd-party TypeScript definition slicer (`@types`, `.d.ts`) with L1/L2/L3 caching.
- `tokensafe/schema_slicer.py`: OpenAPI & multi-file Prisma schema contract optimizer with composite fingerprints.
- `tokensafe/web_reader.py`: Sanitized documentation fetcher with 3-tier L1/L2/L3 caching.
- `tokensafe/format_parsers/lockfiles.py`: Lockfile point queries (`query_dependency`) and index summarizer.
- `tokensafe/mistakes.py`: Anti-stuck dead-end ledger with 2-tier hybrid escalation and team broadcast.
- `tokensafe/metrics.py`: SQLite metrics persistence engine (`data/metrics.db`).
- `tokensafe/proxy_pkg/`: Modular local HTTP proxy (`server.py`, `streaming.py`, `governor.py`, `ingress_compactor.py`, `loop_breaker.py`, `prompt_replay.py`, `tool_compressor.py`).
- `tokensafe/mcp_gateway.py`: Multi-server MCP gateway with compact discovery and crash/timeout recovery.
- `tokensafe/cache_normalizer.py`: Provider-aware KV-cache prefix normalization and monotonic TTL enforcement.
- `tokensafe/secret_redactor.py`: Outbound secret scanning/redaction across messages, system strings, and tool outputs.
- `tokensafe/host_session.py`: Conversation binding across host hooks and MCP tool calls (`tool_marker_pid`).
- `tokensafe/session_audit.py`: Read-only self-audit of recent local metrics, swallowed errors, and proxy logs (`tokensafe doctor --audit-recent`).
- `tokensafe/metrics.py`: SQLite metrics persistence engine (`data/metrics.db`).
- `hooks/`: Lifecycle hook implementations (`PreInvocation`, `PreToolUse`, `PostToolUse`).
- `bin/tokensafe`: Standalone executable CLI for developers.

## Release Checklist
## Release Checklist
Prefer `python3 scripts/release.py release <patch|minor|major>` (or pushing a `v*` tag with CI secrets configured). `--resume` skips redundant tests/builds when `HEAD` is already tagged and shipped on a channel, and Phase 8 skips redundant `tokensafe-api` deploys when already synced and live. A release is complete only when all channels match the tag:
1. GitHub Actions `Release` & `Windows` workflows green (npm `latest`, PyPI, GitHub Release asset).
2. Official MCP Registry (`dev.tokensafe/tokensafe`) reports `status: "active"` for the new version.
3. Site MCP server card (`https://tokensafe.dev/.well-known/mcp/server-card.json`) serves the new version (synced and deployed from `tokensafe-site`).

## Testing & Quality
Run unit tests in parallel (matches CI) or focused gates:
```bash
python3 scripts/test_parallel.py --workers 4
python3 scripts/test_hygiene.py --runs 1 --shuffle --seed 20261204 --exclude tests.test_mcp_robustness
python3 scripts/bench_edge_live.py --scenarios gateway,replay
python3 scripts/mcp_symbol_fidelity.py
python3 -m tokensafe.cli doctor --audit-recent --days 1 --json
```
CI (`.github/workflows/test.yml`) also runs `mypy` over hardened core modules, `test_swallowed_errors_gate`, `--branch` coverage ratchets, `ruff`/`vulture`/`zizmor`/`import-linter`/`semgrep`/`gitleaks`, and Windows 3.10-3.13; `.github/workflows/nightly-live-edge.yml` runs live DeepSeek `long,loop` checks nightly using `DEEPSEEK_API_KEY`.
Before submitting changes, keep new dependencies minimal: the AST, proxy, MCP, and telemetry engines run strictly on the Python standard library, with `cryptography>=49.0.0` (see `requirements.txt` / `pyproject.toml`) as the single *required* runtime dependency for Ed25519 offline license verification and fail-closed RS256 Clerk session verification. `tree-sitter` grammars and `Pillow` are optional accelerators and must keep their stdlib fallbacks (`tokensafe/treesitter_backend.py`, `tokensafe/image_downscale.py`) working when absent. Installed interpreters come from `bin/tokensafe.js`: system CPython, then `~/.tokensafe/venv`, then the pinned managed runtime in `bin/python-runtime.json` (SHA-256 verified, downloaded only when no CPython 3.10+ exists).

<!-- tokensafe -->
<!-- tokensafe:rules v5.26.6 -->
## TOKENSAFE GRAPH-FIRST PROTOCOL
1. Search: `scoped_search` (`query`+`scope` or `queries[]`; pass `root` in multi-repo); never raw `grep`/`rg`/`find`.
2. Read: `smart_read_file` (`path`+`symbol`, `endpoint='POST /api/x'`, `targets[]`, `package_name`); `force_full=true` after pointer/compaction.
3. Map: `repo_map(view='graph'|'api'|'tree')`.
4. Edit: `apply_edits` (smallest hunk, `op='delete'|'move'|'rename'`, `verify='auto'`; use `replacement_file`+`start_line`/`end_line` for regex/backslash edits). Never `sed -i`/`perl -i`/`2>/dev/null`.
5. Tests: Run tests via 'tokensafe tests [cmd]' or 'tokensafe wrap "<cmd>"' (no watch mode); audit via 'tokensafe doctor --audit-recent'.
6. Context: `session_context` — harness warns at fold threshold (`budget` on demand); `compact` on `warning`/`critical`; `remember`/`recall`/`mistakes`/`prune`.
7. Secrets: no hardcoded fallbacks in `os.environ.get`/`os.getenv`/`process.env`.
8. Footer (English): append last `⚡ **TokenSafe**` line verbatim (or `session_context(action='turn')`); print "MCP not attached" only if absent from tool list.
9. OUMV: `oumv` `status` (no target), `brief(target)`, `understand(query='impact')`; `tokensafe dev --detach` starts live Vite bridge.
10. String Catalogs: never read whole catalogs; use `tokensafe dict lint --locale <l> --base en --json` and `dict apply --dry-run`.
<!-- /tokensafe -->
