# Eval notes

## Native-Read redirect is config-gated and outside the arms

`TOKENSAFE_MCP_ENFORCEMENT=deny` makes the PreToolUse hook block an unbounded
native `Read` of a large code/CSS file and redirect the model to
`smart_read_file`. The redirect is gated by
`mcp_enforcement.redirect_native_read` (env `TOKENSAFE_NATIVE_READ_REDIRECT`):
with the gate off, the bypass is still recorded (`MCP_BYPASS`, action
`advise`) and the model still gets the advisory, but the native Read is not
denied.

The eval harness (`tokensafe eval`) calls the MCP tools directly and never
runs host hooks, so no arm (`plain`, `default`, `lean`, ...) measures what the
redirect saves. Treat an arm's cost as the cost of the MCP surface alone;
measure the redirect separately (for example by comparing `deny` with the gate
on and off on the same task set) before quoting its effect.
