# Cloud API & Security Reference

TokenSafe Cloud enforces strict zero-trust boundaries between the local client and the backend. This page documents the client-facing API surface and the cryptographic model behind it. Operational/admin endpoints are not part of the public surface and are intentionally undocumented here.

## Security Architecture

- **Asymmetric RFC 8032 Ed25519 signatures (`TS2.*`)**: client instances verify license signatures offline using an embedded 32-byte public key. The private signing key never leaves the cloud environment.
- **JWT session tokens**: cloud endpoints verify sessions via HS256 JWT bearer tokens or Clerk session tokens.
- **Dual bearer support**: client endpoints accept either a signed license key (`TS2.*` / `TS1.*`) or a JWT in `Authorization: Bearer <token>`.
- **Zero hardcoded secrets**: all server credentials load strictly from runtime environment variables. Nothing is hardcoded in the codebase.

## Cloud API Endpoints

| Method | Endpoint | Auth Required | Headers / Parameters | Description |
|---|---|---|---|---|
| `GET` | `/api/health` | Public | None | Healthcheck and service version status. |
| `GET` | `/api/events` | Public | SSE `text/event-stream` | Real-time Server-Sent Events stream for live dashboard telemetry. |
| `GET` | `/api/dashboard` | **Bearer Auth** | `Authorization: Bearer <jwt\|key>` or `?license=<key>` | Authenticated user metrics, token savings, and license status. |
| `GET` | `/api/digest/preview` | **Bearer Auth** | `Authorization: Bearer <jwt\|key>` or `?team_id=<id>` | Previews current weekly team ROI digest (HTML / JSON). |
| `POST` | `/api/team/seat/create` | **Bearer Auth** | `Authorization: Bearer <jwt\|key>`, JSON `{ owner_email, member_email }` | Generates a cryptographically signed seat license for a team member. |
| `POST` | `/api/team/seat/revoke` | **Bearer Auth** | `Authorization: Bearer <jwt\|key>`, JSON `{ owner_email, license_key }` | Revokes an active team seat license key. |
| `POST` | `/api/telemetry/sync` | **License Auth** | JSON `{ license_key, email, events: [...] }` | Syncs batch telemetry events (enforces max 50 events/batch). |
| `POST` | `/api/review/critic` | **Team License** | `Authorization: Bearer <key>` (or JSON `license_key`), JSON `{ prompt }` | Review Gatekeeper semantic critic (Team/Enterprise only). Returns a JSON `{"findings":[...]}` string in `result`; powered by DeepSeek (`DEEPSEEK_API_KEY`). |
| `POST` | `/api/distill` | **Team License** | `Authorization: Bearer <key>` (or JSON `license_key`), JSON `{ prompt, mode }` | Deprecated alias for `/api/review/critic` (`mode: "review"`); prompt/history modes are retired and answer 410. |

### `POST /api/review/critic` — Review Gatekeeper semantic critic

The hosted critic is a TokenSafe Cloud Team/Enterprise feature; Solo and free keys are refused. The engine sends only the secret-redacted Critic Bundle, the API wraps it in the review prompt and calls DeepSeek (`deepseek-chat` by default; `TOKENSAFE_CRITIC_MODEL` overrides the model, `TOKENSAFE_CRITIC_API_URL` overrides the endpoint) with `DEEPSEEK_API_KEY`.

```http
POST /api/review/critic
Authorization: Bearer TS2....
Content-Type: application/json

{ "prompt": "<critic bundle>" }
```

```json
{ "success": true, "result": "{\"findings\":[{\"file\":\"a.py\",\"symbol\":\"run\",\"line\":2,\"severity\":\"warning\",\"category\":\"edge_case\",\"quote\":\"    return 2\",\"fix_hint\":\"...\"}]}", "cached": false, "provider": "deepseek" }
```

Every finding must carry `quote` — the exact added or removed diff line it refers to. Engine and hosted app drop findings without a matching quoted line and report the count as `critic_dropped` in the decision record.

Review mode is deliberately **not** cached in the shared team cache (each PR diff is unique); a short-lived in-memory cache handles identical requests and returns `cached: true`. The API answers `success: false` with a 5xx when `DEEPSEEK_API_KEY` is absent. Client-side callers treat a 200 whose `result` is not parseable review JSON (`{"findings":[...]}` or a bare array) as `cloud_unparsed`, never as "no findings"; the hosted GitHub/GitLab app reports `skipped_no_license` (no Team/Enterprise master license) and `unavailable` (provider key missing/timeout) in its brief instead of failing the review.

`POST /api/distill` remains as a deprecated compatibility alias for older engines: it accepts the same payload plus `mode: "review"`, returns a `Deprecation: true` header, and answers 410 for any other mode.

## Review Gatekeeper endpoints

Team decision log, outcomes and calibration. Appends accept the Team license as
`Authorization: Bearer <license>`; reads/exports require an organization owner
(or an admin session). All writes are idempotent; reads never mutate.

| Method | Endpoint | Auth Required | Headers / Parameters | Description |
|---|---|---|---|---|
| `POST` | `/api/team/review/decisions` | **License/Owner** | JSON `{decision}` or `{decisions:[...]}` (≤500) | Append decisions to the team hash chain; a repeated `decision_id` returns the stored record. |
| `GET` | `/api/team/review/decisions` | **Owner** | `?since=<unix>&limit=&order=asc&format=jsonl` | Paginate or export the chain (`jsonl` = newline-delimited). |
| `POST` | `/api/team/review/outcomes` | **License/Owner** | JSON `{outcome}` or `{outcomes:[...]}` | Upsert merge/close/revert/hotfix/incident outcomes. |
| `GET` | `/api/team/review/outcomes` | **Owner** | `?limit=` | Recent outcomes. |
| `GET` | `/api/team/review/stats` | **Owner** | `?min_sample=30` | Tier 0 precision with Wilson CI, false-escalation rate, per-tier medians, ROI with `basis` (`measured` only with enough samples). |
| `POST` | `/api/team/github/settings` | **Owner** | JSON `{installation_id, rollout_stage?, freeze?, freeze_reason?, mode?, auto_merge_tier0?, semantic_critic_enabled?, semantic_critic_blocking?}` | Manual rollout promotion and per-repo freeze; `semantic_critic_blocking` (default false) makes a parsed critic blocker fail the gate. Never auto-promotes. |

A compact line per decision is also written to `org_audit_log` as
`review.decision`, so existing audit pagination applies. Decision/outcome record
shapes and the hash-chain rules are documented in
[REVIEW_AUDIT.md](REVIEW_AUDIT.md).

## Remote MCP Endpoint

The same capabilities are also exposed as MCP tools over streamable HTTP at `https://api.tokensafe.dev/mcp` (see [Agent Setup](AGENT_SETUP.md#7-cloud-mcp-endpoint)). Thirteen tools total: four public (`get_public_stats`, `check_latest_version`, `get_setup_instructions`, `search_docs`) and nine license-gated (`get_license_status`, `get_team_metrics`, `distill_prompt`, `team_cache_lookup`, `team_cache_store`, `list_invoices`, `generate_team_seat`, `revoke_team_seat`, `preview_weekly_digest`).

## Seat & License Management

Seat and license management is available through the [dashboard](https://dashboard.tokensafe.dev): create or revoke per-seat `TS2.*` keys, review per-seat ROI, and inspect team metrics.

## Privacy Controls

- **Telemetry opt-out**: set `TOKENSAFE_TELEMETRY_DISABLED=1` to disable all cloud telemetry sync. Local metrics keep working and no usage data leaves the machine.
- **License renewal**: after `tokensafe login`, TokenSafe renews the license in the week before it expires, also with telemetry disabled. The request goes to `https://api.tokensafe.dev/api/auth/device/refresh` and carries only the device token from your login and a machine fingerprint. Without it a paid license would simply expire. To stop it, run `tokensafe logout`.
- **Offline grace period**: a paid license that expires while the machine is offline keeps working for 3 days. `tokensafe license` shows until when. Trials have no grace period, and it ends as soon as the server reports that the subscription is over.
- **Data location**: local metrics live in `~/.tokensafe/data/` (override with `TOKENSAFE_DATA_DIR`). Source code is never transmitted: slicing, guarding, and compaction run locally on file contents that never leave the disk.
- **Zero source code transmitted**: the cloud sees only counters (token totals, event types), never file contents or prompts. The opt-in Review Gatekeeper critic is the exception: it sends a token-bounded, secret-redacted diff bundle when `semantic_critic.enabled` is true. Full accounting contract: [METRICS.md](../METRICS.md).
