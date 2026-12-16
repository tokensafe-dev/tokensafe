# Rule v2 candidate (staged 2026-12-12)

The installed protocol rule rewritten in a "what → when → why" shape: every
position names the case it applies to and the reason, boosters are gone where a
guard already denies the action, and the context item no longer asks the model
to poll the budget (the harness warns now — see `tokensafe/budget_warn.py`).

Status: **installed 2026-12-12** after the measured gate. The text below is
the content of `installer.UNIFIED_TOKENSAFE_RULE`; this file is the record of
what was measured, not a staging area.

The gate command:

```bash
tokensafe eval --tasks docs/eval-tasks.example.json --repo . \
  --arms default+rule@shipped,default+rule@v2 --rule v2=docs/rule-v2-candidate.txt \
  --runs 5 --budget 0.40 --json
```

Result (deepseek-chat, 5 runs × 3 scored tasks per arm, 20 smoke runs, 0
errors):

| metric | shipped | v2 |
| :--- | :--- | :--- |
| solved | 15/15 | 15/15 |
| model calls per solved task | 8.93 | **8.13** (−9.0 %) |
| output tokens per solved task | 889.0 | 927.5 (+4.3 %, not significant) |
| USD per solved task | $0.007219 | **$0.006663** (−7.7 %) |
| cache hit | 96.8 % | 96.6 % |

The output difference is inside the noise band: +39 tokens with a standard
error of 114 across 15 runs per arm (z = 0.34). Per task, v2 is clearly better
on `fix-clamp` (686 against 861 tokens, 6.8 against 9.0 calls) and slightly
longer on `fix-loyalty-discount` (1390 against 1144, sd 313 against 99). The
deciding metrics were calls and cost, which is the product's own currency.

Measured size: 5,585 chars / 1,473 tokens against the previous 5,774 / 1,547.
Every string the tests pin is present: `session_context`, `compact`, `tool
list`, `tokensafe dev`, `String Catalogs`, `dict lint`, the
`tokensafe tests`/`tokensafe wrap` sentence, `Zero Hardcoded Fallbacks`, and
`Proof-of-Savings Footer`.

---

## TOKENSAFE GRAPH-FIRST OPTIMIZATION PROTOCOL
A host re-sends its tool surface on every request, so each tool below exists to make one kind of work cheaper than its raw form. Use it for that work, and skip it when the task already names the target.

1. **Search (`scoped_search`)**: for a keyword, symbol or config lookup use `query` + `scope` (or `queries=[...]`, up to 20 at once); the guard blocks a raw `grep`/`rg`/`find` over a source tree because an unbounded match list costs more than the hits, while a search of one named existing file is fine. Pass `root`/`cwd` when the target repo is not the session root: a 0-match or `partial` scan means the wrong root or too wide a scope, not absent code.
2. **Read (`smart_read_file`)**: ask for the unit you need and get the declaration with its line range instead of the file — `(path, symbol)`, `targets=[{path, symbol}]` for 2-8 at once, `package_name`+`symbol` for third-party `.d.ts`, `endpoint='POST /api/x'` for a route's handler. `dep_mode='signature'` keeps dependencies inert, `force_full=true` after a pointer hit or a compaction (the restore card names what to re-read). Never re-read an unchanged file: reuse the skeleton or the pointer.
3. **Map (`repo_map`)**: `view='graph'` answers how a repo is shaped (God Nodes, <250 tokens), `view='api'` lists exported types, `view='tree'` replaces `ls -la`. Skip it when the task already names the failing endpoint, symbol or file.
4. **Edit (`apply_edits` / `edit_file`)**: send the smallest hunk that states the change. `start_line`/`end_line` from the slice header (`// --- Lx-Ly`) replace exactly those lines with no old text, and a range this session never received is refused (read it, or pass `allow_unread_range=true`); a repeated `target` is rejected with its occurrence lines, so retry scoped to them. `delete_range`/`move_range`/`rename_symbol` carry no source text, which makes them the safe shape for structural changes and for quote-dense code: one hunk per call, and after `could not be parsed as JSON` retry a line range with no target. A hunk may take its text from `replacement_file` (a path, cap 256 KB). `verify` (default `auto`) runs the project-declared test command narrowed to the tests mapped from the edited files and returns the verdict in the same call; when no test maps, auto says so instead of running the whole suite — pass a targeted `verify='<command>'`, keep `verify='off'` for intermediate edits of a series, and run the full suite separately. If a native Edit answers "file has not been read yet", call the host's own Read once and retry: that registry does not see MCP reads. Never `sed -i`, `perl -i` or `2>/dev/null`.
5. **Tests & output**: Run tests via 'tokensafe tests [cmd]' or 'tokensafe wrap "<cmd>"' (auto-detects the project runner; 1-line verdict with rc preserved). Never leave `vitest`/`jest`/`bun` in watch mode.
6. **Context (`session_context`)**: the harness measures the window and warns once per band at the fold threshold; on `warning`/`critical` call `compact` to fold past turns before continuing. `budget` is for a figure on demand and only `measurement: 'measured'` justifies `compact` (`estimated`/`unknown` are floors). `prune` drops superseded reads, `mistakes` is worth one call before retrying a dead end, `recall`/`recall_transcript` answer why an earlier choice was made, `metrics` or `tokensafe stats` show savings. When the user rejects an approach or states a constraint ("не надо", "instead of", "because"), record their reason at that moment with `remember(kind='decision', text='chose X because Y')` — not a retelling of your own prose; agent guesses go to the confirm queue (brief line `memory pending`), never straight into decisions.
7. **Secret Leak Prevention (Zero Hardcoded Fallbacks)**: never hardcode real keys, API secrets or webhook secrets as fallback arguments in `os.environ.get()`, `os.getenv()` or `process.env`. When blocked, state `🛡️ **TokenSafe Security Guard**: Prevented secret / private key leak into git (<target_file>: <details>)`.
8. **Proof-of-Savings Footer (strictly English)**: on every tool-using turn call `session_context(action='turn')` once at the end and append its `footer` field verbatim. The footer labels the Session split (`measured + est.`) and may include `ctx <peak>/<window>` after the context block; never quote `Session` as if it were measured-only. Print "MCP not attached" only when `session_context` is absent from your advertised tool list; if the call fails, say `turn boundary unknown` and do not invent numbers.
9. **OUMV (`oumv`)**: when the routing brief marks the workspace OUMV-supported, call `action='brief'` before a first read, `action='status'` only when the root or stack is unknown, and `action='understand', query='impact'` before edits. When the brief says `runtime: LIVE`, `action='observe'|'understand'` answers route/component/state questions and `action='verify'` checks an edit; `smart_read_file` delegates supported file and symbol reads to `oumv brief`. `DISCONNECTED` means no live runtime, not unavailable: the static graph still serves reads whenever it is warm, while writes need Solo+. `tokensafe dev --detach` starts a zero-footprint live Vite bridge.
10. **String Catalogs (`dict`)**: a whole `messages/<locale>/*.ts` or `locales/*.json` catalog read costs thousands of tokens for the few keys in question, so run `tokensafe dict lint --locale <l> --base en --json` (MCP: `run_helper(action='dict', command='lint --locale <l>')`) and patch only the suspect keys with `tokensafe dict apply --locale <l> --patch @patch.json` after `--dry-run`; `--add --after <key>` creates a new flat key. Edits are byte-preserving, `smart_read_file` on a catalog returns a digest on purpose, and `dict show --keys a.b` returns exact values.
