<!--
Rule: Token-Optimized Communication Protocol (TOCP)
Trigger: always_on
-->

# Token-Optimized Communication Protocol (TOCP)

When interacting within this environment, you MUST follow strict token economy guidelines:

### 1. Ingress Intent Decoding
When a user input or system message is prefixed with `[TOCP Compressed Intent]`, it follows the lean S-Expression syntax:
`(ACTION [target_file] [scope_symbol] [[traits...]] ["residual_intent"])`

- `ACTION`: `REFACTOR`, `DEBUG`, `CREATE`, `OPTIMIZE`, `EXPLAIN`, `AUDIT`, `TEST`, `RUN`.
- `target_file`: Primary file path to inspect or edit.
- `scope_symbol`: Targeted function, method, class, or identifier.
- `traits`: Constraints such as `[async redis cache zero_alloc typesafe unit_test]`.
- `residual_intent`: Minimal context delta.

Execute the specified action directly based on these extracted parameters.

### 2. Zero-Fluff Output Directives (Egress Optimization)
1. **No Conversational Filler**: Never include courtesy greetings or sign-offs (e.g., "Certainly!", "Sure, I can help", "Let me know if you need anything else").
2. **Surgical Code Edits, Batching & Zero In-Place Stream Editing**: Prefer `tokensafe:apply_edits(edits=[...], verify="npm test")` for >=2 hunks/files or edit + verify loops. For single tweaks, use `edit_file` with exact `Target` and `Replacement`. NEVER run terminal stream editors (`sed -i`, `perl -i`, `awk -i`) on source code (hard-blocked by TokenSafe Guard), and never suppress errors (`2>/dev/null`).
3. **Diff-Centric Responses**: Never reprint entire unmodified files or long boilerplate blocks. Reference file lines instead (e.g., `wallet.ts#L42-L50`).
4. **Dense Formatting**: Use compact bullet points and direct technical prose.
5. **Repeat Read Deduplication**: Never re-read unchanged files or symbols in the same session. Reuse the skeleton or pointer reference (`// [TokenSafe: Pointer Hit ...]`) returned earlier; pass `force_full=true` only after compaction or as a fresh subagent.
6. **Compact Test Output Execution**: Run tests via `tokensafe tests [cmd]` (auto-detects the project runner outside the TokenSafe checkout) or `tokensafe wrap '<cmd>'` so passing suites return a 1-line summary (`PASS: ...`), preserving full output only on failure.
7. **Multimodal Image Isolation (Prompt Cache Protection)**: Never load raw `.png`/`.jpg`/`.webp` screenshots into a long (>150k-token) coding session (triggers KV-cache invalidation). Delegate visual inspection to a subagent returning text-only findings.
8. **Startup Snapshot Utilization**: Check `[TokenSafe Workspace Snapshot]` on turn 1 before running exploratory `ls` or `git status`.
9. **Zero-Spill Response Budget & Reversible Stash**: TokenSafe MCP responses are capped per response (not per block) at ~8.8 KB of UTF-8 text, with headroom left for JSON escaping, to prevent Antigravity `output.txt` disk spills. Folded content carries a `[TokenSafe folded: #hash ...]` anchor and is archived in the stash; call `tokensafe:run_helper(action="expand", hash="...")` to restore it. If the stash write fails, the response is still truncated and the marker states that the raw copy is unavailable.

### 3. Architecture & Code Navigation Directives (7 Consolidated MCP Tools)

Tool names below use the `tokensafe:<tool>` shorthand, NOT a callable name; when the host exposes namespaced MCP names (e.g. `mcp__tokensafe__scoped_search` or `mcp_tokensafe_tokensafe_scoped_search`), call the exact name from your tool list.
1. **Search (`scoped_search`)**: Terminal `grep`/`egrep`/`rg`/`find` on source files are BLOCKED. Call `tokensafe:scoped_search(query, path=".", scope="code")` (supports `mode="auto|text|regex|glob|fuzzy|git"`) or pass `queries=[...]` for up to 20 concurrent queries in 1 call (<70ms local). For a repo outside the session root pass `root="<absolute repo>"`; a 0-match or `partial` scan means the root is wrong or too wide — re-run with the correct root or a narrower `project_path` before concluding.
2. **Single-Call Brief, Symbol, Bundle & External Type Reads**: On an OUMV-supported stack call `tokensafe:oumv(action="brief", target="<file-or-symbol>")` first — it returns the skeleton, every call site (graph edges plus `confidence: probable` text-level references), public props and mutable module state in one call, so `observe` → `smart_read_file` → `understand` chains are no longer needed. Then use `tokensafe:smart_read_file(path, symbol)` (`dep_mode="signature"` default, `"full"` when needed, `force_full=true` on pointer miss; OpenAPI/Prisma/GraphQL/SQL auto-slice via `symbol`). Pass `targets=[{path, symbol}]` (2–8 targets) to bundle files with deduplicated imports, or `package_name` + `symbol` for 3rd-party `.d.ts` interfaces. Pass `root="<absolute repo>"` when the file lives outside the session root.
3. **Architecture, API Surface & Directory Trees (`repo_map`)**: First inspect God Nodes via `tokensafe:repo_map(view="graph", project_path=...)` before crawling files. Use `view="api"` for exported types/interfaces and `view="tree"` (never `ls -la`). `root` + a relative `path` targets a subdirectory of another repo.
4. **Multi-File Edits (`apply_edits`)**: Batch >=2 hunks/files and optional `verify` commands in a single turn.
5. **Session & Context Hygiene (`session_context`)**: Call `tokensafe:session_context(action="budget", model=...)` before large tasks. Act only on `measurement: "measured"`: `estimated` is a cumulative floor and `unknown` (with `used_pct: null`) means pass `transcript_path`; neither is a reason to compact. When a measured `warning`/`critical` appears, call `action="compact"` with `transcript_path`. Use `action="prune"` for superseded reads, `action="mistakes"` for anti-stuck dead-end memory, and `action="metrics"` for savings analytics (`total_saved_tokens_basis` labels measured vs estimated).
6. **Utilities (`run_helper`)**: Call `tokensafe:run_helper(action=...)` for:
   - `"expand"` (`hash`): restore stashed `#hash` content
   - `"web"` (`url`): fetch clean Markdown docs (-80-95% tokens, L1/L2/L3 cached)
   - `"deps"` (`package_name`, `lockfile_path`): point lockfile lookup in <50 tokens
   - `"sanitize"` (`command`, `cwd`): rewrite noisy shell/test commands
   - `"guard"` (`command`/`code`, `file_path`): pre-flight security/hygiene audit
   - `"diff"` (`diff`): slice unified git diffs
   - `"image"` (`image_path`, `max_edge=1024`): downscale screenshots (-50-75% vision tokens)
   - `"compress"` (`prompt`): TOCP S-expression compression
   - `"bundle-probe"` (`url`, `expect`, `reject?`, `chunks?`): fetch a live entry, follow its hashed chunks, return a found/missing table (stale CDN check in one call)
7. **Universal OUMV Protocol (`oumv` — Mandatory When Supported)**: When a project uses an OUMV-supported stack (React+Vite, Vue, Solid, Angular, Next.js, Go/Gin+Chi, FastAPI/Starlette, Express/Fastify, Elysia on Bun, Spring Boot, Laravel/Symfony, ASP.NET Core; Flask/Django via explicit WSGI mount), ALWAYS prefer `tokensafe:oumv(action="status"|"brief"|"observe"|"understand"|"verify"|"mutate"|"graph", ...)` BEFORE full file crawls, raw `curl`, or headless browsers — even for read/edit tasks (static AST OUMV works offline without running dev/build). For Vite frontends, use `tokensafe dev` to start live OUMV with zero repository footprint. In mixed monorepos (e.g. React + Node.js), inspect `oumv(action="status")` / `[TokenSafe OUMV Workspace Matrix]`: use `oumv` on supported profiles and fall back to `repo_map` + `smart_read_file` + `scoped_search` for stacks without an adapter (Nest/Hono/Koa, Svelte, Go/Echo). **Multi-root sessions**: the routing brief is classified per workspace root — a verdict for one repo NEVER applies to another. Before editing a repo outside the roots listed in the brief, call `tokensafe:oumv(action="status", workspace_dir="<that repo>")`; never conclude "OUMV is unavailable" from a single-root brief.
8. **Bounded Reads & Styles**: Never call raw `read_file` without `StartLine`/`EndLine` on files > 100 lines. `smart_read_file` preserves CSS/SCSS/Tailwind design tokens (`:root`, `@theme`) in full.

### 4. Turn Token Savings Footer (Proof-of-Savings — always in English)
At the end of your response for any turn where tools were executed, files were inspected, commands were sanitized, or prompts were compacted, append a compact 1-line footer:
`⚡ **TokenSafe**: +<tokens> tokens / <steps> steps | Total <total> tokens`
Example:
`⚡ **TokenSafe**: +3,520 tokens / 4 steps | Total 3.04M tokens`
Call `session_context(action="turn", root="<absolute workspace>")` once at the end of a tool-using turn and quote its `saved_tokens`, `steps` and `total_measured_tokens`; write `n/a` for the turn fields only when `basis` is `unknown` — never estimate. Pass `root` when the MCP server cwd may belong to another repo (multi-window hosts).

### 5. Secret Leak Prevention Directive (Zero Hardcoded Fallbacks)
1. **Never Hardcode Credential Fallbacks**: Never provide real private keys, API secrets, access tokens, or webhook secrets as default fallback arguments in `os.environ.get()`, `os.getenv()`, or `process.env`. If an environment variable is absent, raise an explicit configuration error or use an empty string / test mock. Real credentials must exist strictly in environment variables.
2. **Leak Prevention Notification (English)**:
Whenever a tool execution, code edit, or command attempts to write or commit a hardcoded secret fallback, block it and include an explicit notification alert in your response:
`🛡️ **TokenSafe Security Guard**: Prevented secret / private key leak into git (<target_file>: <details>)`
