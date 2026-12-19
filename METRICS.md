# TokenSafe Metrics Methodology

How we count "saved tokens" — and how we tell the honest numbers from the estimated ones.

## The two labels

Every optimization event carries a `measurement` label:

| Label | Meaning | Example |
|---|---|---|
| `measured` | **Literally metered I/O reduction.** The bytes the model actually received were smaller than what the tool would have returned. The delta is a fact. | Slicing a 1,000-line file read down to 200 lines; filtering a verbose command's output through the sanitizer. |
| `estimated` | **Counterfactual baseline.** The model received a compact artifact, and "saved" is measured against what a reasonable alternative behavior *would have* cost. | Receiving a 500-token architecture graph instead of crawling ~6.9M tokens of files. |

Both labels appear in every surface that aggregates savings:

- local `~/.tokensafe/data/metrics.db` (`events.measurement` column, exposed by `tokensafe stats`; shared across agents, `TOKENSAFE_DATA_DIR` overrides)
- the cloud dashboard (`metrics.saved_tokens_measured` / `metrics.saved_tokens_estimated`)
- the public landing stats (`saved_tokens_measured` / `saved_tokens_estimated` in `/api/public/stats`)

**Reports lead with the `measured` number.** Estimated (counterfactual) savings, and legacy rollup mass that predates the split (see rule 3), are shown on their own labelled lines and are never summed into the headline or its USD value. `total_saved_tokens` (all bases summed) survives only as an API field for compatibility; quote `total_saved_tokens_measured`.

### What `measured` does and does not mean

For a read, a range slice or a guarded command the counterfactual is the same
artefact at full size, so `measured` is literally metered I/O: the bytes the
model received versus the bytes the same call would have produced.

For `GRAPH_SKELETON`, `SCOPED_SEARCH`, `BATCH_EDIT`, `DIR_LIST` and the other
synthetic events the "original" is **not** bytes that were metered in the same
request — it is the size of the material the tool replaced (the whole file, the
whole tree, the raw matches). They stay in the `measured` bucket because the
delivered payload is a fact and the baseline is the same repository, not a
guess about a model's alternative behaviour, but the delta is a **counterfactual
of the replaced work**, not a byte-for-byte measurement of one request. Read
them as "this much material did not enter the prompt", not as "this request was
metered to be smaller".

The distinction matters when the two are compared across tools: a `measured`
token from `scoped_search` and a `measured` token from a range slice are not
the same unit of evidence.

## Spend vs savings (5.12.0+)

Two numbers that look alike and answer different questions:

- **Savings** (`events.saved_tokens`) is the mass a tool did not put into the
  context. It has no invoice: the `≈$` next to it multiplies saved tokens by the
  Claude Sonnet input baseline ($3.00/M) and is labelled an approximation.
- **Spend** (`usage_sessions`, `usage_turns`) is what the host actually sent and
  was billed for. `tokensafe usage` and `tokensafe stats` price it through
  `tokensafe/pricing.py`, separately for fresh input, cache reads, cache writes
  and output, because those rates differ by roughly 10x. Cached input usually
  dominates a long session, so a token-reduction percentage is not a
  dollar-reduction percentage; only the spend line is denominated in money.

A model missing from the price table contributes its tokens but no dollars, and
the report says how many tokens were left unpriced. `data/pricing.json` overrides
the built-in table without a release; `tokensafe prices` prints the merged one.


## Turn footer semantics (5.10.12+)

`session_context(action='turn')` returns one footer and the fields behind it:

- `saved_tokens` is the turn's **measured** sum; `estimated_saved_tokens` is the turn's
  estimated sum. `basis` follows the money: measured savings win, then estimated,
  then a genuinely zero measured delta (which prints `+0`).
- `Session` is the conversation total and is always **measured + estimated**, printed
  with its split: `Session 314,842 (10,112 measured + 304,730 est.)`. `Lifetime` is
  the DB-wide **measured-only** total and says so. The footer shows tokens only —
  no dollar estimate — and scales `M` to `B` once a lifetime total crosses a billion
  (`Lifetime 6.58B measured`).
- `steps` counts real tool calls (MCP + native + command filters), never the
  `session_context` query itself.
- Zero-value bookkeeping events (`FOOTER_*`, `BUDGET_WARNING`, reminders,
  `TURN_*`, `session_context` markers) never create or force a turn.
- `FOOTER_MISSING` is written once per turn at the **final Stop**, from the
  transcript's last assistant text: a served-but-unprinted footer is still
  missing; a printed footer is not.
- `FOOTER_PRINTED` is the other half of that audit: one zero-value row per
  turn when the final answer carries the footer. `get_footer_compliance(days=N)`
  counts printed against missing (each row is one turn), reports the printed
  share, and keeps `served_without_proof` apart: turns that called the footer
  tool while no transcript text was available, which prove nothing either way.
- `context` (when the host transcript is available) carries measured
  input/cache/output and `peak_context_tokens`; the footer appends
  `ctx 261k/1000k`. `Session` totals live in `conversation_totals` (schema v9)
  and survive event pruning.

## Event types

| Event type | Label | What "original" means |
|---|---|---|
| `TOOL_READ` | measured | Full file content vs. the sliced window the model received |
| `COMMAND_FILTER` | estimated | The command is *rewritten before execution*; "original" is a heuristic estimate of the verbose output the original command would have printed (lockfile dumps, unbounded logs) |
| `GRAPH_SKELETON` / `AST_SKELETON` | measured | Full source vs. the folded skeleton the model received |
| `SCOPED_SEARCH` | estimated | What a raw recursive search would have returned vs. the ranked matches (the raw search never ran) |
| `DIR_LIST` | estimated | Verbose `ls -la`-style listing vs. the pruned tree (the verbose listing never ran) |
| `CONTEXT_GOVERNOR` | measured | Unmanaged context mass vs. governor-trimmed mass actually submitted (tail-only in epoch mode; cascading in explicit-ceiling mode) |
| `EPOCH_ROLLOVER` | measured | Context mass before vs. after atomic epoch consolidation at 80% of model window |
| `OUTPUT_GUARD` | estimated | Meter of a full-file write or a wide Edit. `saved_tokens` is always 0: the content was generated before the hook ran. `details.overspend_tokens` (what a surgical edit would have left out) is summed into `output_overspend_tokens` |
| `STALE_EDIT_ASK` | estimated | Re-read mass of a file changed on disk, `bytes/4` of the file (the re-read never ran) |
| `REPO_COMPUTE` | estimated | Out-of-context sandbox compute over repo files: only its JSON result reaches the model, so the saved mass is `bytes/4` of the inputs (the model read that never ran). Never counts toward the measured quota. |
| `GUARD_*`, `SECRET_GUARD` | estimated | Blocked commands/reads never run, so their "would-have-entered-context" mass is a heuristic, not metered I/O. `GUARD_JUNK_READ` uses `bytes/4` of the blocked file capped at 25k tokens (one host Read), else a 4,000-token floor; command guards use `max(50, len(cmd)/4)`. `details.estimate_basis` names which. |
| `LOOP_GUARD` | estimated | Identical repeat call is paused; its duplicate output mass is a fixed 5,000-token estimate |
| `GRAPH_TOPOLOGY` | estimated | A hypothetical full-file crawl the graph made unnecessary |
| `HISTORY_FOLD` | estimated | The folded digest is **injected** as a system message; the raw history physically remains in the context window, so the event records the injected digest mass with **zero** savings (`history_tokens` in details is the history it summarizes). |
| `PROMPT` | estimated | TOCP-compressed form of the prompt (injected alongside the original until replace-mode is verified end-to-end) |
| `TOOL_CALL` | measured | Zero-value bookkeeping marker written once per MCP tool invocation; the proof-of-savings footer's step count. Excluded from the recent-events table. |
| `TURN_START` | measured | Zero-value bookkeeping marker written by the UserPromptSubmit hook; events after it are the current turn's savings. Excluded from the recent-events table. |
| `ROLLUP_LIFETIME` | estimated | Pruned historical events of mixed provenance, conservatively labelled |
| `PARSE_DROP` | measured | Zero-value marker: `apply_edits` arrived with empty arguments because the host could not parse the payload (nothing reached the server, no file was touched). The count is the host-parser failure rate. |
| `STRING_REPLACEMENT` | measured | Zero-value marker: a hunk carried `replacement` as a string instead of an array of lines (`details.hunks`). That is the form the host parser cannot always read; it is deprecated in 5.14.1 and rejected from 5.15. |
| `APPLY_EDITS_MULTILINE_STRING` | measured | Zero-value marker: a string field contained a raw newline (`details.fields`). Same failure class as above, narrower. |
| `VERIFY_SLOW` | measured | Zero-value marker: the project's verify command took longer than the slow threshold, so the response tells the caller the verdict will be reused while files stay unchanged. |

## Rules we hold ourselves to

1. **No synthetic fallback numbers.** If a live value (e.g. npm weekly downloads) is unavailable, the API returns `null` and the UI renders `—` — never a plausible-looking constant. Zero is a value; a fabricated number is a lie.
2. **Injection ≠ replacement.** An optimization only graduates from `estimated` to `measured` when the compact form *replaces* the original bytes in what the model actually sees.
3. **Lifetime rollups keep the split.** Since metrics schema v7, pruning rolls events into `lifetime_aggregates.measured_*` / `estimated_*` columns. Rollup mass from before v7 has no trustworthy split and is reported as **legacy (unclassified)**, never as measured. `ROLLUP_LIFETIME` (cloud) is always labelled `estimated`.
4. **USD figures are derived**, not billed: `saved_tokens × $3.00 / 1M` (Claude Sonnet baseline), shown per basis (the headline uses measured tokens only). They approximate developer cost avoided, not an invoice.
5. **Benchmarks are labelled.** See `BENCHMARK_REPORT.md`: sections are explicitly `MEASURED` (deterministic tool I/O deltas on real files) or `SIMULATED` (modeled agent behavior). We never present a simulated number as a measured one.

## Data flow

```
hooks (pre_invocation / pre_tool_use / post_tool_use)      MCP server (tools)
        │                                                       │
        └──────────────► ~/.tokensafe/data/metrics.db ◄─────────┘
                             │  events.measurement
                             ▼
                    telemetry sync (hourly, opt-out via
                    TOKENSAFE_TELEMETRY_DISABLED=1)
                             │  events[].measurement
                             ▼
                    cloud telemetry table
                             │
                ┌────────────┴────────────┐
                ▼                         ▼
        dashboard sums              /api/public/stats
   (measured + estimated)     (measured + estimated)
```
