# TokenSafe eval

- generated: 2026-12-21T10:57:23
- model: deepseek-chat
- runs per task: 1
- repos: tokensafe
- tasks: 6 (0 smoke, run but kept out of this table)

| metric | plain | default | lean |
| --- | --- | --- | --- |
| runs | 6 | 6 | 6 |
| errored | 0 | 0 | 0 |
| solved | 5 | 6 | 6 |
| mean steps | 6.83 | 6.33 | 7.33 |
| mean tool calls | 8.33 | 7.67 | 9.67 |
| replay share of input | 0.991 | 0.9259 | 0.9503 |
| schema share of input | 0.0267 | 0.3919 | 0.2864 |
| verify share of wall | 0.0028 | 0.0018 | 0.0019 |
| median bytes per tool call | 16958.3 | 2745.8 | 2195.6 |
| mean USD | 0.014732 | 0.004792 | 0.005344 |
| USD per solved/verified task | 0.017679 | 0.004792 | 0.005344 |
| verified tasks per $100 | 5656.4 | 20868.1 | 18712.6 |
| USD spent on failed runs | 0.037353 | 0 | 0 |
| rework / retry rate | 0.1667 | 0.1667 | 0.1667 |
| tool errors | 1 | 1 | 1 |
| turns per solved task | 8.2 | 6.33 | 7.33 |
| model calls per solved task | 8.2 | 6.33 | 7.33 |
| output tokens per solved task | 1047.6 | 991.0 | 1135.5 |
| cached input tokens per solved task | 118092.8 | 30080.0 | 35712.0 |
| cache hit % | 79.4 | 83.6 | 85.8 |
| mean wall s | 10.81 | 8.45 | 9.86 |
| verify verdicts reused | 0 | 0 | 0 |

> Economic reading: token savings per call do not automatically lower task cost. Compare `USD per solved/verified task`, `verified tasks per $100`, `USD spent on failed runs`, `rework / retry rate`, and `schema share of input` under the same model and acceptance criteria.

## Gates

Each is a budget: the run is under it or over it, and over names the work.

- ok: `verify_share_of_wall` = 0.0019 (threshold 0.2) — under the budget, no work needed
- OVER: `schema_share_of_input` = 0.3919 (threshold 0.15) — schema consolidation (one explore tool)
- ok: `cost_per_solved[default]` = 0.004792 (threshold 0.017679) — under the budget, no work needed (plain = 0.017679 USD per solved task)
- ok: `cost_per_solved[lean]` = 0.005344 (threshold 0.017679) — under the budget, no work needed (plain = 0.017679 USD per solved task)

## Notes

- The hook-level native-Read redirect (TOKENSAFE_MCP_ENFORCEMENT=deny, and the
- mcp_enforcement.redirect_native_read gate) is not part of any arm: this harness
- calls the MCP tools directly, so a cheaper arm shows the surface cost, not
- what the redirect saves. Measure the redirect separately before quoting it.

## Verdict

- review: schema_share_of_input = 0.3919 over 0.15: schema consolidation (one explore tool)
