# Core MCP Tools Reference (`tokensafe`)

Exposed via Model Context Protocol (stdio JSON-RPC 2.0) as **12 tools** (legacy tool names still dispatch through separate branches).

| MCP Tool | Modes / Actions | Efficiency Impact |
|---|---|---|
| `tokensafe:smart_read_file` | Single `path+symbol` (`dep_mode`: `signature`\|`full`, `force_full`); `targets=[{path,symbol}]` bundle (2–8 symbols); `package_name+symbol` (`.d.ts`); `endpoint='POST /api/x'` route → handler. Auto-slices OpenAPI/Prisma/GraphQL/SQL/lockfiles. | **-90% to -98%** token reduction |
| `tokensafe:scoped_search` | Single `query+scope` (`mode`: `auto`\|`text`\|`regex`\|`glob`\|`fuzzy`\|`git`); or `queries=[...]` batch (up to 20 concurrent queries in <70ms). | **-90% to -95%** vs grep/find |
| `tokensafe:apply_edits` | `edits=[...]` (up to 50 files, `best_effort`, `dry_run`) + optional `verify` (defaults to the project-declared test command; `strict_verify` restores on failure) in 1 turn. | Replaces serial edit/test loops |
| `tokensafe:edit_file` | Single-file flat form of `apply_edits`: `path`, `hunks`, optional `verify`/`dry_run`/`strict_verify`. | Fewer round trips than a one-edit `edits=[...]` |
| `tokensafe:delete_range` / `move_range` / `rename_symbol` | Structural edits that carry **no source text**: delete/move whole 1-based lines, rename an identifier by word boundaries in one file. `verify` defaults to the project test command. | Removes JSON escaping from the three most common refactors |
| `tokensafe:repo_map` | `view="graph"` (God Nodes & deps), `"api"` (exported types/classes), `"tree"` (clean dir tree), `"importers"` (reverse dependencies). | **~200–500 tokens** vs 50k crawl |
| `tokensafe:session_context` | `action="budget"` (Grade S–F), `"compact"` (State Ledger), `"prune"` (superseded reads), `"mistakes"` (anti-stuck), `"recall"`/`"remember"`/`"forget"` (project memory; `remember` takes `why` and `author='user'|'agent'`), `"recall_transcript"` (prior sessions), `"ingress_show"`/`"ingress_stats"` (staged prompt sections), `"metrics"`, `"turn"` (per-turn footer numbers). | **-80% to -95%** history mass |
| `tokensafe:oumv` | `action="status"`\|`"brief"`\|`"observe"` (`L0–L4`)\|`"understand"`\|`"index"`\|`"graph"`\|`"mutate"` (OCC)\|`"preview"`\|`"verify"` (sandbox)\|`"build"`\|`"cancel"`. Write actions need Solo+. | Live runtime or offline static analysis |
| `tokensafe:run_helper` | `action="sanitize"`\|`"guard"`\|`"diff"`\|`"deps"`\|`"web"`\|`"expand"`\|`"image"`\|`"compress"`\|`"dict"`\|`"bundle-probe"`\|`"compute"`\|`"review"`. | Unified utility surface |
| `tokensafe:review_gatekeeper` | Risk Router (Tier 0/1/2) + pre-PR gate: guard, secrets, syntax, tests, CI; `base`, `head`, `staged`, `test_cmd`, `format`. | One-screen merge verdict |

`scoped_search(include="skeleton", skeleton_top=3)` appends the skeletons of the top hit files
and records them as delivered, so the follow-up `smart_read_file` answers with a pointer instead
of the body. Both web surfaces (`read_web_page` and `run_helper(action="web")`) accept
`section`, `lines`, `query`, and `urls` (up to 8 pages in parallel); over the response budget
a page comes back as a heading map with line ranges rather than a blind cut.

---

## Agent Workflows

### 1. Architecture, API Map & Directory Tree (`repo_map`)
```json
{"tool": "repo_map", "arguments": {"view": "graph", "project_path": "/path/to/repo"}}
```
*Use `"view": "api"` for exported interfaces/types and `"view": "tree"` (`depth=2`) instead of `ls -la`.*

### 2. Single & Batch Code Search (`scoped_search`)
```json
{"tool": "scoped_search", "arguments": {"query": "HARDCODED_VERSION", "path": "./src", "scope": "code"}}
```
```json
{"tool": "scoped_search", "arguments": {"queries": [{"pattern": "auth", "type": "text"}, {"pattern": "status --short", "type": "git"}]}}
```

### 3. Symbol, Bundle & External `.d.ts` Reads (`smart_read_file`)
```json
{"tool": "smart_read_file", "arguments": {"path": "src/views/StatsView.tsx", "symbol": "LuckyWheelTab", "dep_mode": "signature"}}
```
```json
{"tool": "smart_read_file", "arguments": {"targets": [{"path": "src/a.ts", "symbol": "fnA"}, {"path": "src/b.ts", "symbol": "fnB"}]}}
```
```json
{"tool": "smart_read_file", "arguments": {"package_name": "zod", "symbol": "ZodSchema"}}
```

### 4. Session & Context Hygiene (`session_context`)
```json
{"tool": "session_context", "arguments": {"action": "budget", "model": "claude-sonnet-4", "transcript_path": "/path/to/transcript.jsonl"}}
```
```json
{"tool": "session_context", "arguments": {"action": "compact", "transcript_path": "/path/to/transcript.jsonl", "invocation_num": 12}}
```

### 5. Rare Utilities (`run_helper`)
```json
{"tool": "run_helper", "arguments": {"action": "web", "url": "https://docs.example.com/api"}}
```
```json
{"tool": "run_helper", "arguments": {"action": "expand", "hash": "a1b2c3d4"}}
```
```json
{"tool": "run_helper", "arguments": {"action": "deps", "package_name": "zod"}}
```
```json
{"tool": "run_helper", "arguments": {"action": "guard", "command": "git add .env"}}
```
```json
{"tool": "run_helper", "arguments": {"action": "image", "image_path": "/path/to/screenshot.png", "max_edge": 1024}}
```
