# Review Gatekeeper & Risk Router

Team / Enterprise feature. `tokensafe review` classifies a diff deterministically,
runs a local pre-PR gate, and publishes a 1-screen brief in the terminal, the
control panel and GitHub (Check Run + sticky PR comment).

## Quick start

```bash
tokensafe review init                 # writes .tokensafe/review.json (dry_run)
tokensafe review                      # shadow verdict for the working tree / branch
tokensafe review mode enforce         # blockers apply to hooks from now on
tokensafe review status               # license, mode, ROI, test command
tokensafe review --json               # MCP/automation payload
```

`dry_run` (default) never blocks and never merges: it records the tier and the
estimated review time saved. `enforce` lets the pre-PR hook deny a `git push` /
`gh pr create` with a compact fix list, capped by `max_pre_review_loops` per diff
hash. `auto_merge_tier0` additionally enables GitHub auto-merge for Tier 0, and
only together with `enforce`.

## Tiers

| Tier | Meaning | Typical content |
|---|---|---|
| `tier_0` | Auto-merge eligible in enforce mode | docs, tests, ignored assets, isolated leaf code, no hotspots |
| `tier_1` | Fast-track review | hotspots (route handler, contract edge), deletions/renames without public symbols |
| `tier_2` | Deep human review | God Nodes, public contract/route changes, critical paths, schema/migrations, CI/infra or policy edits, deleted/renamed hubs, any deterministic gate failure |

Hard escalators (never softened by a low score): critical paths, `.github/workflows`
and other infra, `.tokensafe/review.json`, schema/migration files, public symbols
removed by a deletion/rename, and any failing gate check. `tier_0` is refused
whenever a hotspot is present.

## Configuration (`.tokensafe/review.json`, committed)

```json
{
  "mode": "dry_run",
  "auto_merge_tier0": false,
  "base_branch": "main",
  "max_pre_review_loops": 2,
  "critical_paths": ["auth", "billing", "migrations", "schema", "security", ".github/workflows", ".tokensafe/review.json"],
  "god_node_top_n": 10,
  "tier0_max_score": 20,
  "tier1_max_score": 55,
  "test_command": "",
  "test_timeout_seconds": 120,
  "check_ci": true,
  "semantic_critic": {"enabled": false, "max_bundle_tokens": 4000, "provider": "cloud"}
}
```

- `test_command` runs inside the deterministic gate (CLI, MCP and the GitHub App)
  and its verdict lands in the brief as `Tests / Runtime (source: local)`.
- `check_ci` (GitHub App only) folds existing check-runs and commit statuses into
  the verdict: failed checks block, pending checks do not.
- Environment: `TOKENSAFE_REVIEW_MODE` may tighten `dry_run` to `enforce`; a
  downgrade of a committed `enforce` is ignored unless
  `TOKENSAFE_REVIEW_MODE_ALLOW_DOWNGRADE=1`. `TOKENSAFE_REVIEW_DISABLED=1` is the
  operator kill switch.

## Security model

- **Policy comes from the base ref** in the GitHub App. A pull request can never
  choose `mode`, `auto_merge_tier0`, thresholds or `critical_paths`; editing
  `.tokensafe/review.json` in a PR is itself a Tier 2 change.
- The gate reviews the commits being pushed, not the dirty working tree, and
  resolves the git toplevel (subdirectory pushes still see the whole repo).
- Deletions and renames are analysed against the pre-image (`git show base:path`):
  a public symbol, a hub, a critical path or remaining text references escalate
  the change instead of hiding behind a post-change graph.
- The semantic critic is opt-in, secret-redacted on both sides, token-bounded,
  and reports `*_unparsed` when the provider answers outside the review schema.

## GitHub App

```bash
GITHUB_APP_ID=12345 \
GITHUB_APP_PRIVATE_KEY_PATH=/run/secrets/app.pem \
GITHUB_APP_INSTALLATION_ID=67890 \
GITHUB_WEBHOOK_SECRET=... \
tokensafe review github-app-serve --host 0.0.0.0 --port 8080
```

- `POST /webhook/github` verifies `X-Hub-Signature-256`, deduplicates
  `X-GitHub-Delivery`, answers `202` and processes the PR in a bounded worker
  pool (clones, graph scan and gate never run in the HTTP thread).
- The installation token reaches git through `GIT_CONFIG_*` environment, never
  through argv.
- Publishes/updates one `TokenSafe Review Gate` Check Run per head SHA, a sticky
  PR comment, `tokensafe:tier-0|1|2` labels, and calls GraphQL
  `enablePullRequestAutoMerge` only for Tier 0 in enforce mode with the flag on.
- `GITHUB_TOKEN` + `tokensafe review github-app-post --repo owner/name --pr N`
  publishes from a developer machine without the webhook server.

## MCP

The `review_gatekeeper` tool (also `run_helper(action="review")`) returns the tier,
blast radius, gate findings, critic status and, on request, the token-bounded
critic bundle. It requires a Team/Enterprise license and returns an explicit
upgrade notice otherwise.
