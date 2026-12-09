# Review Gatekeeper audit log

The decision log is the product's evidence trail: what the gate decided, under
which policy, for which revision, and what happened afterwards. It is
append-only by construction — there is no update or delete path in either
runtime.

## Record shape

One decision is a JSON object (schema:
[`schemas/review-decision.schema.json`](../schemas/review-decision.schema.json)):

| Field | Meaning |
|---|---|
| `decision_id` | unique id (idempotency key in the cloud) |
| `ts`, `repo`, `pr` | when/where |
| `base_sha`, `head_sha`, `diff_hash` | the exact revision that was judged |
| `tier`, `score` | router verdict |
| `stage`, `action`, `mode`, `gate_passed` | rollout state and what was allowed |
| `policy_hash`, `policy_source` | canonical hash of the effective policy and where it came from (`base`, `installation`) |
| `evaluator` (`engine-graph` / `cloud-files`), `signals` | which runtime produced the verdict and what it could see |
| `rules_fired`, `rules[]` | rule/evidence list (id, tier, file, line) |
| `findings[]` | blockers/warnings |
| `critic_status`, `tests_check`, `ci_checks` | evidence |
| `actor` | who/what triggered it |
| `prev_hash`, `entry_hash` | chain link |

Outcomes are separate records (`review-outcome.schema.json`): `state`, `merged_at`,
`time_to_merge_seconds`, `reverted`, `hotfix`, `incident`, `returned`,
`changes_requested`, `review_comments`.

Approval events (`github.pr.approved` / `gitlab.mr.approved`) carry the approver
login plus `decision_id`, `head_sha`, `diff_hash` and `tier`, and the matching
`review` PR event carries the same binding. An approval record therefore names
both the person and the exact diff they passed, without joining the decision log.

## Hash chain

```
entry_hash = sha256(prev_hash + "\n" + canonical_json(record without
                       prev_hash, entry_hash, schema_version))
```

`canonical_json` is sorted-key, separator-free UTF-8 JSON. The first record chains
from an empty string. `tokensafe review audit verify` recomputes every link and
fails on the first mismatch; the cloud append re-chains per team and returns the
stored record for a repeated `decision_id`, so retries are safe.

## Storage

| Runtime | Source of truth | Mirror |
|---|---|---|
| self-hosted / CLI | `<data_dir>/review/<repo-slug>/decisions.ndjson` (fsync append) + rebuildable `review.db` index | cloud outbox, SIEM sink outbox |
| Team cloud | `review_decisions` table (team-scoped, idempotent on `decision_id`) | compact line in `org_audit_log` (`review.decision`) |
| self-hosted GitLab | same local store, `repo = group/project` | same |

Outcomes live in `review_outcomes` (`review.db` / cloud table). PR events
(`review_pr_events`) keep review/pipeline/approval timestamps used by ROI.

## Cloud API

All endpoints accept the Team license as `Authorization: Bearer <license>`;
reads require an organization owner (or an admin session).

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/team/review/decisions` | append one `{decision}` or a `{decisions:[...]}` batch (≤500), idempotent |
| `GET` | `/api/team/review/decisions?since=&limit=&order=asc&format=jsonl` | paginate or export the chain |
| `POST` | `/api/team/review/outcomes` | upsert outcomes (≤500) |
| `GET` | `/api/team/review/outcomes` | recent outcomes |
| `GET` | `/api/team/review/stats?min_sample=30` | precision (Wilson CI), false escalation, per-tier medians, ROI with `basis` |
| `POST` | `/api/team/github/settings` | `rollout_stage`, `freeze`, `freeze_reason` (manual promotion only) |

## SIEM sink

`audit.sink` supports JSONL batches and CEF:

```
CEF:0|TokenSafe|Review Gatekeeper|1.0|review.decision|<tier>|<score>|
  repo=... pr=... action=... stage=... policy=... decision=...
```

`token_env` names the header token (default `TOKENSAFE_AUDIT_TOKEN`); the token is
never written to the log or to argv. Sink and cloud delivery are spooled:
`outbox.ndjson` and `sink-outbox.ndjson` buffer while the endpoint is down and
`tokensafe review audit sync` flushes them. A failed delivery never fails a
review.

## Retention and privacy

- Default retention is 400 days (`audit.retention_days`); the cloud table is the
  canonical copy for Team.
- Records contain file paths, rule ids and finding metadata, not source code.
  Secret literals are never included: findings carry the redacted category and
  location only.
- `audit.enabled: false` stops new writes but does not alter existing records.

## Operating it

```bash
tokensafe review audit verify                 # chain integrity + head
tokensafe review audit export --format cef    # SIEM pull
tokensafe review audit sync                   # flush cloud + sink outboxes
tokensafe review stats --json                 # precision/ROI for a dashboard
```
