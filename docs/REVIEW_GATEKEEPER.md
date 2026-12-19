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
| `tier_0` | Auto-merge eligible in enforce mode | docs, ignored assets, isolated leaf code, no hotspots. Test files start at `tier_1`; test-runner config is `tier_2` |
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
  "critical_paths": ["auth", "billing", "payment", "stripe", "checkout", "purchase", "subscription", "storekit", "revenuecat", "entitlement", "iap", "migration", "migrations", "schema", "security", "permission", "rbac", "acl", ".github/workflows", ".tokensafe/review.json", "secret"],
  "god_node_top_n": 10,
  "tier0_max_score": 20,
  "tier1_max_score": 55,
  "test_command": "",
  "test_timeout_seconds": 120,
  "check_ci": true,
  "semantic_critic": {"enabled": false, "blocking": true, "max_bundle_tokens": 4000},
  "rollout": {
    "stage": "report",
    "probation_clean_tier0": 10,
    "approval_requires_codeowner": true,
    "freeze": false,
    "freeze_reason": ""
  },
  "outcomes": {
    "window_days": 7,
    "hotfix_window_days": 14,
    "incident_labels": ["incident", "sev1", "sev2", "security"],
    "revert_patterns": ["^revert\\b", "this reverts commit"]
  },
  "roi": {"min_sample": 30, "baseline": "tier_1_2"},
  "audit": {
    "enabled": true,
    "cloud": true,
    "retention_days": 400,
    "sink": {"url": "", "token_env": "TOKENSAFE_AUDIT_TOKEN", "format": "jsonl", "batch": 50}
  },
  "routing": {"enabled": false, "max_reviewers": 2, "load_balance": true, "exclude_bots": true},
  "rules": {"packs": ["migrations", "dependencies", "openapi", "network", "license"], "overrides": {}},
  "fix": {"enabled": false, "allow_tier2": false},
  "platforms": {
    "github": {"enabled": true},
    "gitlab": {"enabled": false, "base_url": "", "token_env": "GITLAB_TOKEN"}
  }
}
```

- `critical_paths` is a case-insensitive substring match. A value in this file
  **replaces** the built-in list instead of extending it — include every default
  you want to keep. Defaults cover payment/billing plus mobile IAP terms
  (`storekit`, `iap`, `purchase`, `subscription`, `revenuecat`, `entitlement`).
- `test_command` runs inside the deterministic gate (CLI, MCP and the GitHub App)
  and its verdict lands in the brief as `Tests / Runtime (source: local)`.
- `check_ci` (GitHub App only) folds existing check-runs and commit statuses into
  the verdict: failed checks block, pending checks do not.
- Environment: `TOKENSAFE_REVIEW_MODE` may tighten `dry_run` to `enforce`; a
  downgrade of a committed `enforce` is ignored unless
  `TOKENSAFE_REVIEW_MODE_ALLOW_DOWNGRADE=1`. `TOKENSAFE_REVIEW_DISABLED=1` and
  `TOKENSAFE_REVIEW_FREEZE=1` are the operator kill switches.
- `auto_merge_tier0: true` from 5.0/5.1 is migrated to `rollout.stage: "full"`
  with `rollout.legacy_full_migrated: true`, so an existing setup keeps merging
  while the UI can ask for a re-confirmation.

## Rollout stages (why auto-merge is no longer a boolean)

| Stage | Action for a clean Tier 0 |
|---|---|
| `report` (default) | label only — nothing merges |
| `approval` | `request_approval`: auto-merge arms after an `APPROVED` review from a CODEOWNER (never the author, never a bot) |
| `full` | `enable_auto_merge` (the 5.1 behaviour) |

Promotion is manual by contract: `tokensafe review rollout promote approval|full`
(or the panel button) after `probation_clean_tier0` clean merges. Rollback is the
same command in reverse, plus `tokensafe review freeze on --reason "..."` for an
incident; freeze keeps evaluating and commenting but never arms a merge. When a
repository has no CODEOWNERS entry for the changed files, `approval` accepts any
non-author approval and records `approval_source: "any_approver"` in the decision.

### The repository must allow auto-merge

Arming a merge is GitHub's own feature, and GitHub refuses it outright when the
repository does not allow it: `enablePullRequestAutoMerge` answers *"Auto merge is
not allowed for this repository"* until **Settings → General → Pull requests →
Allow auto-merge** is on. TokenSafe cannot bypass that, and it is not a symptom of
a missed approval.

Two GitHub conditions switch that checkbox off for everyone, and both are outside
our control:

- **A private repository needs a paid GitHub plan.** Auto-merge is available for
  public repositories on every plan; for private ones it requires Pro, Team or
  Enterprise. An organization on the Free plan with a private repository gets a
  greyed checkbox and no API value at all — `PATCH allow_auto_merge=true` is
  accepted with `admin: true` and silently ignored.
- **An organization policy can disable it** for every repository it owns.

So the honest product line is: auto-merge needs a public repository or a paid
GitHub plan. Everything else (tiers, comments, commit status, the approval gate)
works on the Free plan.

The review audit row carries the reason instead of a raw GraphQL sentence:

```
github.pr.approved  auto_merge=false
  auto_merge_blocked: repository_auto_merge_disabled
  auto_merge_error:   Auto merge is not allowed for this repository
```

Other codes: `pull_request_not_mergeable` (conflicts), `branch_protected`
(protection rules refuse the merge). An empty code with an error means an
upstream/transport failure rather than a policy refusal.

`already_mergeable` is not a blocker: GitHub only arms auto-merge while a pull
request is still blocked, so a repository that requires no checks gets *"Pull
request is in clean status"* back. TokenSafe merges that pull request immediately
(squash) instead of arming, which is what the operator asked for anyway.

## Calibration and measured ROI

`tokensafe review stats` answers the only question that matters before trusting
Tier 0: *how often is a Tier 0 merge followed by a revert, hotfix or incident?*

- Outcomes come from `pull_request.closed`, `pull_request_review` and `push`
  webhooks (revert message/commit reference, hotfix overlap on the same files,
  incident labels) and from `tokensafe review outcomes sync` for missed
  deliveries.
- `tier_0_precision` is clean merges / all merged Tier 0, always with a 95 %
  Wilson interval and `N`; `false_escalation_rate` measures Tier 1/2 PRs that
  merged without changes requested and with ≤1 review comment.
- ROI is `measured` only with at least `roi.min_sample` merges in both cohorts
  (median time-to-merge for Tier 0 vs Tier 1/2); otherwise it is labelled
  `estimated`. `tokensafe review explain` shows the policy hash, rules and
  evidence behind one verdict.

## Append-only audit

Every decision is written to a hash-chained log (`prev_hash`/`entry_hash`) and
pushed to the cloud decision log for Team; self-hosted keeps the NDJSON source
and an optional SIEM sink (`jsonl` or CEF). `tokensafe review audit verify`
detects tampering, `audit export --format jsonl|cef` feeds a collector, and no
code path updates or deletes a decision. See
[REVIEW_AUDIT.md](REVIEW_AUDIT.md).

## Waivers (never a kill switch)

`tokensafe review waive --reason "..." --pr N` mints a bounded waiver (default
24 h) for the pre-PR loop cap only. Waivers are recorded in the audit log and
never bypass security blockers: secrets, guard hits, failing CI and policy changes
stay blocking. This exists so a team does not disable `enforce` to get unstuck.

## Ownership routing, rule packs and mechanical fixes

- `tokensafe review owners` maps changed files to CODEOWNERS (last match wins),
  falling back to `git blame` over the changed ranges with a 30-day login cache;
  the least-loaded reviewer (by open review requests) is requested first. GitHub
  requests `reviewers`; GitLab resolves usernames to reviewer ids.
- Rule packs (`tokensafe/rules/*.json`) cover migrations, dependency manifests
  without lockfiles, OpenAPI contract removals, new outbound network calls and
  license changes. Each hit carries `{id, tier, reason, evidence}`; the maximum
  tier wins and `rules.overrides` can disable or re-tier one rule by id.
- `tokensafe review fix` is mechanical only: a configured formatter (ruff/black/
  prettier), unambiguous imports, and moving a detected secret literal to
  `os.environ[...]`/`process.env` plus an empty `.env.example` entry. Tier 2 is
  refused unless `--allow-tier2`, and every applied fix is audited.

## GitLab (self-hosted)

```bash
GITLAB_TOKEN=glpat-... GITLAB_WEBHOOK_SECRET=... \
tokensafe review gitlab-serve --host 0.0.0.0 --port 8081
tokensafe review gitlab-post --project-id 42 --mr 7 --repo group/project
```

- `POST /webhook/gitlab` compares `X-Gitlab-Token` in constant time, deduplicates
  deliveries on `webhook-id`/`Idempotency-Key` (GitLab 19.0+/17.4+; the payload
  hash on older releases) so a timed-out delivery runs once, and keeps
  `X-Gitlab-Event-UUID` as a second, recursion-only layer. It handles
  `merge_request` (open/reopen/update with a new commit/approved/merge/close),
  `push` and `pipeline` events.
- The policy is read from the merge request's target branch; CI evidence folds
  commit statuses; the verdict is a `tokensafe/review-gate` commit status, a
  sticky note and a tier label.
- A clean Tier 0 arms GitLab's own *merge when pipeline succeeds*. There is no
  TokenSafe merge queue on either forge: the required check plus the label are
  the contract, and teams that want a queue can put GitHub's or Mergify's in
  front of the same check.

### Cloud API (`tokensafe-api`)

The hosted reviewer covers GitLab projects that cannot install a GitHub App. It
reuses the same tier router, policy loader and decision store.

### Connecting a team (self-service, recommended)

GitLab has no App model, so the dashboard does the install work:

1. Create a bot account (or service account) with the `api` scope and
   **Maintainer** on the projects to review — the token has to create webhooks,
   post commit statuses and notes, and arm merge-when-pipeline-succeeds.
2. Dashboard → Review Gatekeeper → GitLab → paste the instance URL and the token.
   It is validated against `/api/v4/user` and stored sealed (AES-256-GCM, key
   derived from `JWT_SECRET`). No endpoint returns it, not even the sealed form.
3. Tick the projects. We create each webhook ourselves (`POST
   /projects/:id/hooks`, merge-request events only, SSL verification on) with a
   fresh 32-hex secret per project, so a leaked secret is scoped to one project.
   If the database row cannot be written after GitLab accepted the hook, the hook
   is deleted again — a retry can never stack duplicates.
4. Choose the mode and stage per project in the same card: `report` labels only,
   `approval` waits for a CODEOWNER approval, `full` arms *merge when pipeline
   succeeds* for a clean Tier 0. Freeze and the semantic critic apply per project
   too. Removing a project deletes the hook and the row.

### Legacy single-tenant configuration (self-hosted installs)

A deployment that serves exactly one team can skip the dashboard:

```bash
GITLAB_TOKEN=glpat-...             # service-account token (no fallback)
GITLAB_WEBHOOK_SECRET=...          # X-Gitlab-Token for unregistered projects
GITLAB_API_URL=https://gitlab.com  # self-hosted: https://gitlab.example.com
GITLAB_TEAM_ID=owner@example.com   # Team/Enterprise owner; required
```

Deliveries for a project registered through the dashboard always use that
project's row (instance, token, secret, policy); the env pair only covers
projects that were never registered.

What every delivery does:

- `POST /webhook/gitlab` requires `X-Gitlab-Token` and refuses a tokenless
  delivery before the 2 MiB body is read (the route is rate-limit exempt).
  A registered project's token is compared in constant time against its own row;
  an unregistered project falls back to `GITLAB_WEBHOOK_SECRET`.
- `Merge Request Hook` actions `open`, `reopen` and `update` with a new commit
  (`oldrev` present) are evaluated. `approved` runs the approval stage; other
  events are acknowledged and ignored.
- The verdict is one `tokensafe/review-gate` commit status per head SHA
  (`pending`/`success`/`failed`, carrying the tier) plus one sticky MR note that
  is updated in place instead of appended.
- A clean Tier 0 in enforce mode arms GitLab's own *merge when pipeline
  succeeds*, passing the evaluated `sha` so a branch that moved is rejected.
- Policy: the target branch's `.tokensafe/review.json` wins when present;
  otherwise the project row's mode/stage/auto-merge/freeze settings apply.
- Dedupe is keyed on the revision identity — project id, MR iid, head sha and
  action. `X-Gitlab-Event-UUID` is never used: GitLab re-mints it on every
  delivery attempt, so it can neither suppress a crashed retry nor dedupe a
  redelivery. The claim is written before side effects and released when a
  delivery fails; a duplicate claim re-runs the idempotent side effects while
  the decision store keeps exactly one row per revision.
- The approval stage repeats the GitHub head-SHA guard: only a decision covering
  the approval's exact head sha can arm the merge. A stale or racing approval is
  audited as `stale_revision` and never merges a revision the evaluator did not
  see.

Not supported / not claimed:

- GitLab *external status checks* are an Ultimate-only feature, so TokenSafe does
  not publish them. The commit status is advisory unless the project marks
  `tokensafe/review-gate` as required in its own pipeline rules. This is not
  GitHub check-run parity.
- `approved` accepts a human approver GitLab already authorises, or a CODEOWNERS
  handle when the target branch has one. GitHub-App CODEOWNER semantics are
  best-effort, not re-implemented.
- Push, pipeline, merge and close events are ignored by the API, so outcome
  calibration (`review_outcomes`) remains GitHub-only.
- A bot token sees every project it was granted; TokenSafe scopes its own actions
  per project, but it cannot narrow the token itself.

## Public benchmark

Claims about saved review time must be reproducible. The protocol (fixed N,
window, baseline, percentile reporting, synthetic + opt-in repositories) is in
[REVIEW_BENCHMARK_PROTOCOL.md](REVIEW_BENCHMARK_PROTOCOL.md).

## Security model

- **Policy comes from the base ref** in the GitHub App. A pull request can never
  choose `mode`, `auto_merge_tier0`, thresholds or `critical_paths`; editing
  `.tokensafe/review.json` in a PR is itself a Tier 2 change.
- The gate reviews the commits being pushed, not the dirty working tree, and
  resolves the git toplevel (subdirectory pushes still see the whole repo).
- Deletions and renames are analysed against the pre-image (`git show base:path`):
  a public symbol, a hub, a critical path or remaining text references escalate
  the change instead of hiding behind a post-change graph.
- The semantic critic is opt-in, secret-redacted on both sides and token-bounded.
  A parsed `blocker` escalates to `tier_2` only when blocking is enabled: the
  CLI policy key `blocking` defaults to **true**, the hosted GitHub/GitLab
  setting `semantic_critic_blocking` defaults to **false** (advisory).
  `*_unparsed`, `unavailable`, `skipped_no_license` and `skipped_empty` are
  reported as status, never as a clean review. The critic is a hosted-only
  TokenSafe Cloud Team/Enterprise feature (`/api/review/critic`, DeepSeek
  `deepseek-chat` by default); client engines never call an LLM provider
  directly. The CLI waits 25 s for the critic (server 20 s).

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
- Required App permissions: **Checks: write** (check runs), **Contents: read**
  (base policy, CODEOWNERS, repository tree), **Pull requests: write** (labels,
  reviewer requests, GraphQL auto-merge), **Metadata: read**. Add
  **Members: read** only if you want the team-membership fallback for approvals.
- Required event subscriptions: `pull_request`, `pull_request_review`, `push`
  and `installation`. Without `push` the calibration ledger cannot see reverts or
  hotfixes; without `pull_request_review` the `approval` stage never arms;
  without `installation` suspended/deleted installs keep being evaluated.

## MCP

The `review_gatekeeper` tool (also `run_helper(action="review")`) returns the tier,
blast radius, gate findings, critic status and, on request, the token-bounded
critic bundle. It requires a Team/Enterprise license and returns an explicit
upgrade notice otherwise.
