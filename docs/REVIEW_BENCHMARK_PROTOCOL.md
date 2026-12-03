# Review Gatekeeper benchmark protocol

Any public claim about review time saved, Tier 0 precision or escalation rates
must name its protocol. This document is that protocol; a number without it is
not a benchmark, it is an anecdote.

## What may be claimed

| Claim | Required evidence |
|---|---|
| Tier 0 precision | clean Tier 0 merges / all merged Tier 0, with a 95 % Wilson interval and N ≥ 30 |
| Median time-to-merge saved | medians (p25/p75) for Tier 0 vs the declared baseline, from real merge events, N ≥ 30 per cohort |
| False-escalation rate | Tier 1/2 merges with no changes requested and ≤1 review comment, N ≥ 30 |
| Gate runtime | median/p25/p75 wall time of `tokensafe review` on the corpus, same machine class |

Not allowed as headline claims: a percentage without N, any aggregate that mixes
`engine-graph` and `cloud-files` evaluators, or an `estimated` ROI presented as
`measured`. The product itself follows the same rule (`roi.basis` in
`tokensafe review stats`).

## Corpora

1. **Synthetic fixtures (always run in CI).** The golden corpus in
   [`tests/fixtures/review_golden/contract.json`](../tests/fixtures/review_golden/contract.json)
   pins classification, policy migration, rule packs and stage/action mapping
   for both the engine and the hosted Go evaluator. It is deterministic and is a
   correctness gate, not a timing benchmark.
2. **Opt-in public repositories.** A public clone is evaluated locally; the report
   may name the repository and the commit range. Run:
   ```bash
   git clone --filter=blob:none https://github.com/<org>/<repo> /tmp/bench-repo
   python3 scripts/review_benchmark.py --repo /tmp/bench-repo --commits 30 --json
   ```
3. **Private repositories (aggregates only).** Run the same script inside the
   customer's checkout or in CI; publish only aggregates (tier distribution,
   medians, N). Never publish file paths, diffs or PR titles from a private repo.

## Required parameters

| Parameter | Rule |
|---|---|
| N | ≥ 30 evaluated commits/PRs per cohort; below that, label the result **pilot** |
| Window | last 90 days by default; a different window must be declared |
| Baseline | `tier_1_2` (same-period Tier 1/2) or `pre_enforce` (same repo before `enforce`); declare which |
| Revision | the commit range (from..to) or the exported decision ids |
| Evaluator | `engine-graph` (CLI/self-hosted) or `cloud-files` (hosted GitHub App) — never mixed |
| Policy | the `policy_hash` of the effective policy; a mid-window policy change splits the sample |
| Reporting | median and p25/p75, not means alone; precision always with a Wilson CI |

## Procedure

1. Choose the cohort and record `N`, window, baseline and evaluator.
2. Run the gate in the mode being measured (`report` measurements cannot be
   compared with `full` auto-merge outcomes without saying so).
3. For time-to-merge, use merge/close webhook timestamps or `review stats`
   (which computes the same medians from the outcome ledger).
4. For precision, count a Tier 0 merge as *dirty* if a revert, hotfix touching
   the same files within 14 days, or incident label is recorded.
5. Publish the aggregates with the protocol link and the revision. Keep the raw
   JSON next to the report.

## Reproduction

- Gate + tier distribution: `python3 scripts/review_benchmark.py --repo <checkout> --commits 30 --json`
- Calibration/ROI: `tokensafe review stats --json` in the same checkout
- Cloud copy: `GET /api/team/review/stats?min_sample=30` with the Team license

All three return `basis`, `N` and the interval where applicable, so a reader can
tell a measured number from an estimate.
