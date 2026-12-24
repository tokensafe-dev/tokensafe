# TokenSafe eval

- generated: 2026-12-24T21:58:49
- model: deepseek-chat
- runs per task: 3
- repos: tokensafe
- tasks: 6 (0 smoke, run but kept out of this table)

| metric | plain | default | lean |
| --- | --- | --- | --- |
| runs | 18 | 18 | 18 |
| errored | 0 | 0 | 0 |
| solved | 15 | 18 | 18 |
| mean steps | 7.28 | 6.61 | 7.28 |
| mean tool calls | 9.22 | 8.67 | 9.5 |
| replay share of input | 0.9903 | 0.9209 | 0.9504 |
| schema share of input | 0.034 | 0.4241 | 0.2907 |
| verify share of wall | 0.0028 | 0.0024 | 0.0021 |
| median bytes per tool call | 14805.9 | 1827.0 | 1912.9 |
| mean USD | 0.012381 | 0.004248 | 0.004376 |
| USD per solved/verified task | 0.014857 | 0.004248 | 0.004376 |
| verified tasks per $100 | 6730.8 | 23540.5 | 22851.9 |
| USD spent on failed runs | 0.098402 | 0 | 0 |
| rework / retry rate | 0.1667 | 0.1667 | 0.1667 |
| tool errors | 3 | 7 | 3 |
| turns per solved task | 8.73 | 6.61 | 7.28 |
| model calls per solved task | 8.73 | 6.61 | 7.28 |
| output tokens per solved task | 1114.0 | 1031.9 | 1092.5 |
| cached input tokens per solved task | 131198.5 | 33152.0 | 34757.8 |
| cache hit % | 88.8 | 91.9 | 92.7 |
| mean wall s | 8.38 | 7.29 | 7.9 |
| verify verdicts reused | 0 | 0 | 0 |

> Economic reading: token savings per call do not automatically lower task cost. Compare `USD per solved/verified task`, `verified tasks per $100`, `USD spent on failed runs`, `rework / retry rate`, and `schema share of input` under the same model and acceptance criteria.

## Gates

Each is a budget: the run is under it or over it, and over names the work.

- ok: `verify_share_of_wall` = 0.0024 (threshold 0.2) — under the budget, no work needed
- OVER: `schema_share_of_input` = 0.4241 (threshold 0.15) — schema consolidation (one explore tool)
- ok: `cost_per_solved[default]` = 0.004248 (threshold 0.014857) — under the budget, no work needed (plain = 0.014857 USD per solved task)
- ok: `cost_per_solved[lean]` = 0.004376 (threshold 0.014857) — under the budget, no work needed (plain = 0.014857 USD per solved task)

## Notes

- The hook-level native-Read redirect (TOKENSAFE_MCP_ENFORCEMENT=deny, and the
- mcp_enforcement.redirect_native_read gate) is not part of any arm: this harness
- calls the MCP tools directly, so a cheaper arm shows the surface cost, not
- what the redirect saves. Measure the redirect separately before quoting it.

## Verdict

- review: schema_share_of_input = 0.4241 over 0.15: schema consolidation (one explore tool)
