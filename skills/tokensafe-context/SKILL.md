---
name: tokensafe-context
description: >-
  TokenSafe code inspection, architecture navigation, and live runtime verification.
  Use whenever inspecting files, searching code, locating components/functions/classes,
  reading implementations, analyzing dependencies, navigating architecture, or interacting with live systems.
  Replaces wasteful terminal grep/find with zero-loss AST smart slicing (-90% tokens) and enables
  OUMV (Observe, Understand, Mutate, Verify) runtime verification across frontend and backend dev-servers.
---

# TokenSafe context economy & code navigation

TokenSafe is the local token-economy, context-governor and runtime-verification layer for
coding agents. The mandatory protocol is installed into the host's global instructions
(`~/.zcode/AGENTS.md`, `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.kimi-code/AGENTS.md`
by the TokenSafe installer); this skill is the working reference for the tools themselves.
`tokensafe:` is shorthand for the MCP server name, not a callable tool name.

## Pick the tool

| Need | Call |
| :--- | :--- |
| Find a symbol, string or config key | `scoped_search(query, path, scope)`, or `queries=[...]` for up to 20 at once |
| Read one declaration without the file | `smart_read_file(path, symbol)`; `dep_mode='signature'` (default) folds inert code |
| Read 2–8 declarations across files | `smart_read_file(targets=[{path, symbol}])` |
| Third-party types | `smart_read_file(package_name, symbol)` for `.d.ts` |
| Route → handler | `smart_read_file(endpoint='POST /api/orders')` |
| Architecture / API surface / tree | `repo_map(view='graph'\|'api'\|'tree'\|'importers', project_path)` |
| Edit one or many files | `apply_edits(edits=[...], verify=...)` |
| Context, memory, anti-stuck | `session_context(action=...)` |
| Live or static runtime | `oumv(action=...)` — full protocol in the `oumv-protocol` skill |
| Rare utilities | `run_helper(action='sanitize'\|'guard'\|'diff'\|'deps'\|'web'\|'expand'\|'image'\|'compress'\|'dict'\|'bundle-probe'\|'compute'\|'review')` |
| Review gate | `review_gatekeeper(base, head, staged, test_cmd, format)` — risk tier, guard/secret/syntax/test verdicts |

## Rules that save the most

1. **Never** run `grep`/`rg`/`find` over a source tree; a single named existing file is fine.
   A 0-match or `partial` search means the root is wrong or too wide — fix the root, don't retry blindly.
2. **Never re-read** an unchanged file or symbol in the same session. Reuse the earlier
   skeleton or `// [TokenSafe: Pointer Hit ...]`; `force_full=true` only after a compaction.
3. **Never reprint** a whole file to change a few lines. `apply_edits` takes hunks from the
   slice header (`// --- Lx-Ly`), and a hunk may omit `target` and replace exactly those lines.
   A repeated `target` is rejected with its occurrence lines — retry scoped to them.
4. **`verify` is not optional by accident**: it defaults to the project-declared test command
   and returns the verdict in the same call, so do not run the suite again. Use
   `verify='off'` only for a suite you know is slow; `strict_verify=true` restores files on failure.
5. **Tests**: `tokensafe tests [cmd]` or `tokensafe wrap '<cmd>'` gives a one-line verdict with
   rc preserved and the traceback on failure. Never leave `vitest`/`jest`/`bun` in watch mode.
6. **Secrets**: never hardcode keys, tokens or webhook secrets as `os.environ.get()` /
   `os.getenv()` / `process.env` fallbacks. When Guard blocks, state
   `🛡️ **TokenSafe Security Guard**: Prevented secret / private key leak into git (<file>: <details>)`.

## Context governance

- `session_context(action='budget', model=...)` before a large task. Act only on
  `measurement: 'measured'` — `estimated` is a cumulative floor and `unknown` means pass
  `transcript_path`; neither justifies compaction.
- On a measured `warning`/`critical`: `action='compact'` (with `transcript_path`) folds the
  history into a ledger plus a 3-line orientation digest. `action='prune'` drops superseded reads.
- `action='mistakes'` before retrying a dead end, `action='recall'` /
  `action='recall_transcript'` (`id='<session>:<index>'` to drill down) for prior-session context,
  `action='remember'` for lasting decisions/preferences, `action='metrics'` for savings.

## OUMV (runtime introspection and verification)

On an OUMV-supported stack, prefer `oumv` over reading blind or curling endpoints:
`action='brief'` before a first read, `action='status'` when the root/stack is unknown,
`action='understand', query='impact'` before edits, `action='observe'` L0→L2 progressively,
`action='verify'` when the runtime advertises a sandbox (a rollback counts
only when the reply says `rollbackStatus: 'verified'`). `DISCONNECTED` means no live DevServer, not
unavailable: brief/observe/understand/graph/index work offline via the static graph; writes
need Solo+. Supported stacks, wire methods and error codes: see the `oumv-protocol` skill.

## String catalogs (i18n)

Never read a whole `messages/<locale>/*.ts` or `locales/*.json` catalog, and never fan out one
subagent per locale. `run_helper(action='dict', command='lint --locale <l> --base en')` returns
only the suspect keys (untranslated, missing, orphan, placeholder drift, English leakage);
write back with `dict apply --locale <l> --patch patch.json` after `--dry-run` — it is
byte-preserving. `dict show --keys a.b` returns exact values.

## Proof-of-savings footer

On every tool-using turn call `session_context(action='turn')` once at the end and append its
`footer` field verbatim. Print `MCP not attached` only when `session_context` is absent from
your advertised tool list; if the call fails, say `turn boundary unknown` — never invent numbers.

## References

- [`references/mcp-tools.md`](references/mcp-tools.md) — MCP tool table and JSON examples
- [`references/guard-checks.md`](references/guard-checks.md) — Guard check matrix
- [`references/cli-reference.md`](references/cli-reference.md) — `tokensafe` CLI commands
