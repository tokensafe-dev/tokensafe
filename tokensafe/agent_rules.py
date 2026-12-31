"""Shipped global instruction block text (leaf module without installer deps)."""

UNIFIED_TOKENSAFE_RULE = """
## TOKENSAFE GRAPH-FIRST PROTOCOL
1. Search: `scoped_search` (`query`+`scope` or `queries[]`; pass `root` in multi-repo); never raw `grep`/`rg`/`find`.
2. Read: `smart_read_file` (`path`+`symbol`, `endpoint='POST /api/x'`, `targets[]`, `package_name`); `force_full=true` after pointer/compaction.
3. Map: `repo_map(view='graph'|'api'|'tree')`.
4. Edit: `apply_edits` (smallest hunk, `op='delete'|'move'|'rename'`, `verify='auto'`; use `replacement_file`+`start_line`/`end_line` for regex/backslash edits). Never `sed -i`/`perl -i`/`2>/dev/null`.
5. Tests: Run tests via 'tokensafe tests [cmd]' or 'tokensafe wrap "<cmd>"' (no watch mode); audit via 'tokensafe doctor --audit-recent'.
6. Context: `session_context` — harness warns at fold threshold (`budget` on demand); `compact` on `warning`/`critical`; `remember`/`recall`/`mistakes`/`prune`.
7. Secrets: no hardcoded fallbacks in `os.environ.get`/`os.getenv`/`process.env`.
8. Footer (English, only if a TokenSafe MCP tool ran this turn): append last `⚡ **TokenSafe**` line verbatim (never call `session_context(action='turn')` solely for the footer); print "MCP not attached" only if absent from tool list.
9. OUMV: `oumv` `status` (no target), `brief(target)`, `understand(query='impact')`; `tokensafe dev --detach` starts live Vite bridge.
10. String Catalogs: never read whole catalogs; use `tokensafe dict lint --locale <l> --base en --json` and `dict apply --dry-run`.
"""
