# OUMV in TokenSafe — supported stacks and how wiring works

OUMV (Observe · Understand · Mutate · Verify) is served by **adapters for the stack you
already use**. There is no TokenSafe framework to adopt: the native SolidJS runtime and
the `tokensafe.New()` Go framework still exist in the trees for tests, but they are not
the recommended path and are not documented as a product surface.

## Supported stacks

| Profile | Stack | What gets mounted | Activation | Repo footprint |
| :--- | :--- | :--- | :--- | :--- |
| Frontend | React 18/19 + Vite | JSON-RPC at `/__oumv/rpc` on the dev server (L0–L4, contracts, OCC edits) | `tokensafe dev` | **none** |
| Frontend | Vue 3 + Vite | Same endpoint; DOM-level L0–L2 | `tokensafe dev` | **none** |
| Frontend | Solid + Vite | Same endpoint; component discovery from the Solid dev-build owner tree | `tokensafe dev --framework solid` | **none** |
| Frontend | Angular 20/21/22 + Vite (Analog) | Same endpoint; discovery from the dev build's `window.ng`, file/class ranges from a static `@Component` scanner (Angular CLI `ng serve` is out of scope) | `tokensafe dev --framework angular` | **none** |
| Backend | Python / FastAPI | `mount_tokensafe(app)` via `uvicorn` import hook (detects FastAPI) | `tokensafe run-backend uvicorn ...` | **none** |
| Backend | Python / Starlette | the same `mount_tokensafe(app)` detects a plain-ASGI host (duck-typed routes, `app.state` DB); `mount_tokensafe_starlette` stays as an explicit alias | `tokensafe run-backend uvicorn ...` | none in the project |
| Backend | Python / Flask | `mount_tokensafe(app)` wraps `app.wsgi_app` (WSGI): `app.url_map` routes, verify through the Flask test client, Flask-SQLAlchemy engine adopted from `app.extensions` | explicit `mount_tokensafe(app)` in the app factory (status `manual`: `tokensafe inject --status` prints the recipe and writes nothing) | none in the project |
| Backend | Python / Django | `mount_tokensafe(application)` wraps the WSGI application: `get_resolver()` routes, verify through `django.test.Client`, SQLAlchemy engine passed explicitly | explicit `mount_tokensafe(...)` in `wsgi.py` (status `manual`: `tokensafe inject --status` prints the recipe and writes nothing) | none in the project |
| Backend | Go / Gin | `oumvgin.AutoMount(r)` | `tokensafe inject` | one line + one import (marker-delimited, revertible) **and** `go.mod`/`go.sum` dependency entries |
| Backend | Go / Chi | `oumvchi.AutoMount(r)` | `tokensafe inject` | same |
| Backend | Go / net/http | `stdhttp.NewServeMux(rt)` | `tokensafe inject --status` prints the manual recipe (the mux is constructed by the adapter, so nothing is auto-patched) | adapter-owned mux |
| Backend | Node.js / Express, Fastify | `mountTokensafe(app)` / `registerTokensafe(app)` | `tokensafe inject` | one line (marker-delimited, revertible) **and** `tokensafe inject` installs `tokensafe-backend-node@0.18.2` through the app's own package manager (npm/pnpm/yarn/bun) |
| Backend | Next.js (App Router) | `createNextRouteHandlers()` Route Handler + browser bridge | `tokensafe inject` | three generated files (`route.ts`, `bridge/route.ts`, `instrumentation-client.ts` on Next ≥ 15.3) |
| Backend | Elysia (Bun) | `app.use(oumv())` from `tokensafe-backend-node/elysia` | `tokensafe inject` | one line (marker-delimited, revertible) **and** `tokensafe inject` installs `tokensafe-backend-node@0.18.2` with `bun add` |
| Backend | Spring Boot | single-file sidecar (`OumvSpring.java`), cached and SHA-256 pinned; `--app-url <running app>` makes `verify` dispatch and records L4 traces, `--db <jdbc-url>` adds read-only `oumv/query` (driver from the classpath) | `tokensafe inject` / `tokensafe run-backend` | **none** in the project |
| Backend | Laravel / Symfony | single-file PHP sidecar (`oumv-php`), content-addressed; `--app-url` (or `OUMV_APP_URL`) enables the same dispatch and L4 traces, `--db <dsn>` adds read-only `oumv/query` over PDO | `tokensafe inject` / `tokensafe run-backend` | **none** in the project |

Anything else is explicitly unsupported, and `tokensafe inject --status` says so with
`status: planned` instead of promising a patch: Svelte, NestJS, Hono, Koa, Go/Echo, Rails,
… The routing brief tells the agent to use `repo_map` / `scoped_search` / `smart_read_file`
there instead of probing OUMV.

Statuses are per framework: `ready` (the adapter mounts with one line or a sidecar),
`manual` (certified adapter, but the host must be wrapped explicitly — Flask, Django,
Go net/http), and `planned` (no adapter yet). The routing brief prints the exact mount
recipe for `manual` stacks; `tokensafe inject --status` never claims a patch it cannot make.

## Commands

```bash
tokensafe inject --status     # plan: what is wired, what is missing, exact commands
tokensafe inject --dry-run    # same plan, explicit
tokensafe inject              # apply: every detected app (config + autoload + adapter lines)
tokensafe inject --revert     # undo every patch and restore pre-existing files/config
tokensafe dev                 # zero-footprint Vite bridge for the frontend
tokensafe run-backend uvicorn app:app --reload   # FastAPI with the autoload hook
tokensafe oumv doctor         # readiness + blocking reasons
tokensafe oumv audit          # safety & readiness report: escape hatches, outbound risks, PII redaction self-test
tokensafe create shop --template react-fastapi   # greenfield, already wired
```

## Files that are written, and where

| Path | Purpose | In git? |
| :--- | :--- | :--- |
| `~/.tokensafe/runtimes/<hash>.json` | discovery descriptor (url, auth token, levels) | outside the repo |
| `~/.tokensafe/pyhooks/sitecustomize.py` | uvicorn import hook for FastAPI | outside the repo |
| `~/.tokensafe/inject/<hash>/` | per-app backups + `manifests/<kind>--<app>.json`; `config.json` records whether the project config was ours to remove | outside the repo |
| `<repo>/.tokensafe/oumv.json` | project config (permissions, adapters); written only when a profile was detected | excluded via `.git/info/exclude` |
| `<repo>/main.go` (Go only) | one `AutoMount()` line + import | **visible**, revertible |
| `<repo>/go.mod`, `go.sum` (Go only) | `go get` + `go mod tidy` for the adapter module | **visible** (normal dependency commit) |

The Go edits are the only tracked changes, and they are unavoidable: an adapter must live
inside the process, and its module must be in the dependency graph. It is inserted between `// tokensafe:oumv:begin` / `// tokensafe:oumv:end`,
validated with `go build ./...`, and `tokensafe inject --revert` restores the original
bytes from the backup. `go.mod`/`go.sum` are restored too when they were not edited after
inject; a .NET `PackageReference` and its csproj are restored the same way. In a monorepo
every supported app gets its own patch and its own manifest, and one `--revert` undoes all
of them.

## What the agent is told

On the first prompt in a workspace, hooks (Antigravity, Claude Code, ZCode, Kimi) and the
MCP server's `initialize.instructions` receive a short routing brief:

```
[TokenSafe OUMV routing brief]
- scope: per-root verdicts below; for any unlisted repo call the oumv tool (action='status', workspace_dir='<repo>').
- frontend react/react: OUMV live via `tokensafe dev` ... Call the oumv tool (action='brief', target='<file|symbol>') before reading a file.
- backend fastapi/fastapi: OUMV auto-mounts via `tokensafe run-backend uvicorn ...`
- other workspace roots:
- /abs/tokensafe-site: frontend react/react — OUMV ready; call the oumv tool (action='brief', target='<file|symbol>', workspace_dir='/abs/tokensafe-site').
- mutations: enabled with guardrails (OCC version, path jail, syntax pre-flight, backups)
```

Every open folder is classified separately: hosts that report several roots (ZCode
`workspacePaths`) and `TOKENSAFE_WORKSPACES` are routed one by one, and a single-root
brief states its scope explicitly. A verdict for one repository never describes another —
an agent that edits a repo outside the listed roots must call
`the oumv tool (action='status', workspace_dir='<repo>')` first.

Cursor and Codex have no injectable hook — they receive the same text through MCP
instructions. Nothing is committed to the repository for the brief.

## Verifying

Without a live runtime `oumv` does not fail: `status` reports `DISCONNECTED`, `observe`
answers a static AST slice (a file target at L1+ also hands the same skeleton a read would
to the read cache, so a later `smart_read_file` returns a pointer), `understand` answers a
static report, `mutate` performs the OCC edit, and `verify` returns
`mode: OFFLINE_STATIC_VERIFY` with only the checks a static index can prove — file exists,
syntax, OCC version, named symbol, route path/method — listing everything that needs
execution in `scope.notExecuted`. A `202 Accepted` live result, or a target that is a
job/worker/cron handler (or enqueues via Celery/RQ/BullMQ/SQS/BackgroundTasks), adds
the deferred work to `scope.notExecuted`: the dispatch passing is not proof the job ran.

```bash
tokensafe oumv doctor                 # config + adapter presence + blocking reasons
curl -s localhost:5173/__oumv/rpc -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"oumv/handshake","params":{}}'
```

Conformance reports per adapter: `tokensafe-backend/certification/*.json` (backend,
including `transports/` and `browser/`) and `agent-dom/certification/*.json` (the four
frontend browser runs). Every manifest claim is cross-checked against a PASSED case in
the adapter's own report by `agent-oumv/scripts/check_adapter_capabilities.mjs`.

## Live verification quality, side-effect guards, and audit

During live `oumv/verify`, TokenSafe adds quality and isolation checks automatically:

- **DB sandboxes**: `sandbox: { mode: "rollback" }` for single-transaction checks (`DEFERRABLE` checks, `PRAGMA foreign_keys`, PII-free `constraintViolation`, redacted `tableDiffs`) and `sandbox: { mode: "ephemeral" }` for multi-transaction flows that need real commits inside a disposable database or schema clone.
- **Auto-contract, `autoExpect`, and `autoGolden`**: when OpenAPI or standalone JSON Schema contracts (`schemas/*.json`, `contracts/*.json`) exist, baseline assertions run automatically. Passing runs capture a redacted golden baseline and subsequent runs report structural drift (`goldenDrift`; failing on explicit `golden="compare"` or `strictGolden=true`).
- **Auto A/B control escalation (`verify_control_ab`)**: on ambiguous or sandbox-only failures, `GET`/`HEAD` routes can be checked against `directUrl` and mutating routes on `rollback` can be re-checked under `ephemeral`, surfacing `faultOrigin` and `agentGuardrail`.
- **Outbound side-effect guards & distributed chains**: pass `sideEffects: { mode: "fail_closed" | "record_stub" | "allow", allowHosts }` to block or stub external HTTP/broker calls while propagating `X-OUMV-Sandbox-Session` and W3C `traceparent`. `OUMVGateway.verify_chain(...)` (or `payload["chain"]`) aggregates results across services.
- **Safety & readiness audit**: `tokensafe oumv audit [--workspace-dir <dir>] [--json] [--no-live] [--fail-on-high]` scans for nested transactions (`REQUIRES_NEW`, `createQueryRunner`), async escape hatches (`@Async`, `BackgroundTasks`, `go func`), and unguarded HTTP/broker clients, classifies routes, and runs a synthetic PII redaction self-test.
