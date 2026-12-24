"""Shipped global instruction block text (leaf module without installer deps)."""

UNIFIED_TOKENSAFE_RULE = """
## TOKENSAFE GRAPH-FIRST OPTIMIZATION PROTOCOL
1. **Search (`scoped_search`)**: use `query`+`scope` or `queries=[...]` (max 20); never raw `grep`/`rg`/`find` on a source tree. Pass `root`/`cwd` when outside session root.
2. **Read (`smart_read_file`)**: read `(path, symbol)`, `targets=[{path, symbol}]` (2-8), `package_name`+`symbol`, or `endpoint='POST /api/x'`. Reuse delivered slices; `force_full=true` after a pointer/compaction.
3. **Map (`repo_map`)**: `view='graph'|'api'|'tree'`; skip when target is already named.
4. **Edit (`apply_edits`)**: smallest hunk (`start_line`/`end_line` or `target`), `op: 'delete' | 'move' | 'rename'` (no source text). Dense code: one hunk/call. `verify='auto'` runs mapped tests; use `verify='off'` only mid-series. Never `sed -i`, `perl -i` or `2>/dev/null`.
5. **Tests**: Run tests via 'tokensafe tests [cmd]' or 'tokensafe wrap "<cmd>"'; never leave watch mode running.
6. **Context (`session_context`)**: the harness warns at fold threshold (`budget` on demand); `compact` on measured `warning`/`critical`; `prune`, `mistakes`, `recall`/`recall_transcript`, `metrics`. Record user rejections/constraints with `remember(kind='decision', text='chose X because Y')`.
7. **Secrets**: never hardcode secret fallbacks in `os.environ.get()`/`os.getenv()`/`process.env`. On block, state `🛡️ **TokenSafe Security Guard**: Prevented secret / private key leak into git (<target_file>: <details>)`.
8. **Proof-of-Savings Footer (strictly English)**: append the last `⚡ **TokenSafe**` footer line verbatim (or `session_context(action='turn')` `footer` field). Keep `measured + est.` labels intact. Print "MCP not attached" only when `session_context` is absent from your tool list.
9. **OUMV (`oumv`)**: `action='status'` (no target) for stack/live state; `action='brief', target='<file>'` for file overview; `action='understand', query='impact'` before edits. Writes need Solo+. `tokensafe dev --detach` starts live Vite bridge.
10. **String Catalogs (`dict`)**: never read whole locale catalogs; use `tokensafe dict lint --locale <l> --base en --json` (or `run_helper(action='dict', command='lint --locale <l>')`) and `dict apply --dry-run`.
"""
