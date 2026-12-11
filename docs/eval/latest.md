# TokenSafe eval

- generated: 2026-12-11T18:52:05
- model: deepseek-chat
- runs per task: 2
- repos: tokensafe
- tasks: 5 (2 smoke, run but kept out of this table)
- smoke runs: 12/12 solved (not scored)

| metric | plain | default | lean |
| --- | --- | --- | --- |
| runs | 6 | 6 | 6 |
| errored | 0 | 0 | 0 |
| solved | 6 | 6 | 6 |
| mean steps | 5.67 | 6.17 | 6.5 |
| mean tool calls | 5.67 | 7.17 | 7.33 |
| replay share of input | 0.9012 | 0.8436 | 0.8562 |
| schema share of input | 0.317 | 0.9026 | 0.8372 |
| verify share of wall | 0.0184 | 0.011 | 0.0131 |
| median bytes per tool call | 115.4 | 149.8 | 193.2 |
| mean USD | 0.001825 | 0.004106 | 0.003445 |
| USD per solved task | 0.001825 | 0.004106 | 0.003445 |
| turns per solved task | 5.67 | 6.17 | 6.5 |
| mean wall s | 6.77 | 60.67 | 8.32 |
| verify verdicts reused | 0 | 0 | 0 |

## Gates

Each is a budget: the run is under it or over it, and over names the work.

- ok: `verify_share_of_wall` = 0.0131 (threshold 0.2) — under the budget, no work needed
- OVER: `schema_share_of_input` = 0.9026 (threshold 0.15) — schema consolidation (one explore tool)
- OVER: `cost_per_solved[default]` = 0.004106 (threshold 0.001825) — costs more per solved task than plain: find out why before shipping (plain = 0.001825 USD per solved task)
- OVER: `cost_per_solved[lean]` = 0.003445 (threshold 0.001825) — costs more per solved task than plain: find out why before shipping (plain = 0.001825 USD per solved task)

## Verdict

- review: schema_share_of_input = 0.9026 over 0.15: schema consolidation (one explore tool)
- review: cost_per_solved[default] = 0.004106 over 0.001825: costs more per solved task than plain: find out why before shipping
- review: cost_per_solved[lean] = 0.003445 over 0.001825: costs more per solved task than plain: find out why before shipping
