"""MCP tool schema definitions, profiles, and tightening helpers."""

from __future__ import annotations

from typing import Any, Dict

from tokensafe.mcp._shared import fget

FULL_TOOLS = [   {   'annotations': {'readOnlyHint': True},
        'description': 'AST-skeleton file reader: keeps the target function/class body + 1-line 1-hop dependency '
                       'signatures, folds inert code (-90-99% tokens). Relative or absolute paths. Schema files '
                       "(OpenAPI/Prisma/GraphQL/SQL) auto-slice via 'symbol'. For 3+ related symbols use smart_bundle "
                       'instead.',
        'inputSchema': {   'properties': {   'dep_mode': {   'description': "'signature' (default) = 1-line dep "
                                                                            "signatures; 'full' = inline dependency "
                                                                            'bodies',
                                                             'enum': ['signature', 'full'],
                                                             'type': 'string'},
                                             'end_line': {   'description': 'Optional: ending line number',
                                                             'type': 'integer'},
                                             'force_full': {   'description': 'Bypass pointer dedup — use only after '
                                                                              'context compaction or as a fresh '
                                                                              'subagent',
                                                               'type': 'boolean'},
                                             'keys': {'items': {'type': 'string'},
                                                      'description': 'String catalogs (i18n) only: exact '
                                                                     'values for these keys or key prefixes '
                                                                     '("v2.contextPage") instead of the digest',
                                                      'type': 'array'},
                                             'include_deps': {   'description': 'Include 1-hop dependency signatures '
                                                                                '(default true)',
                                                                 'type': 'boolean'},
                                             'path': {   'description': 'File path (relative to workspace or absolute)',
                                                         'type': 'string'},
                                             'start_line': {   'description': 'Optional: starting line number',
                                                               'type': 'integer'},
                                             'symbol': {   'description': 'Optional: function/method/class/component '
                                                                          'or schema model/type/table to extract (omit '
                                                                          'for whole-file skeleton)',
                                                           'type': 'string'}},
                           'required': ['path'],
                           'type': 'object'},
        'name': 'smart_read_file'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Reads 2-8 related symbols across files as ONE merged bundle: per-file skeletons, deduplicated '
                       'shared imports, merged 1-hop dep signatures. Replaces 3+ separate smart_read_file calls in a '
                       'single roundtrip.',
        'inputSchema': {   'properties': {   'dep_mode': {   'description': 'Parity only; bundles always merge '
                                                                            'signatures',
                                                             'enum': ['signature', 'full'],
                                                             'type': 'string'},
                                             'force_full': {   'description': 'Bypass session pointer dedup',
                                                               'type': 'boolean'},
                                             'include_deps': {   'description': 'Include merged 1-hop dep signatures '
                                                                                '(default true)',
                                                                 'type': 'boolean'},
                                             'targets': {   'description': 'Up to 8 {path, symbol} targets; several '
                                                                           'symbols of one file = separate entries',
                                                            'items': {   'properties': {   'path': {   'description': 'File '
                                                                                                                      'path '
                                                                                                                      '(relative '
                                                                                                                      'or '
                                                                                                                      'absolute)',
                                                                                                       'type': 'string'},
                                                                                           'symbol': {   'description': 'Optional '
                                                                                                                        'symbol '
                                                                                                                        'to '
                                                                                                                        'keep '
                                                                                                                        'unfolded',
                                                                                                         'type': 'string'}},
                                                                         'required': ['path'],
                                                                         'type': 'object'},
                                                            'maxItems': 8,
                                                            'type': 'array'}},
                           'required': ['targets'],
                           'type': 'object'},
        'name': 'smart_bundle'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Returns top architectural God Nodes and dependency topology for the target project in < 250 '
                       'tokens without file crawling. Call this BEFORE reading files or searching.',
        'inputSchema': {   'properties': {   'project_path': {   'description': 'Target project root directory. '
                                                                                'IMPORTANT: Always pass the absolute '
                                                                                "directory path (e.g. '/path/to/repo') "
                                                                                'when working in multi-workspace '
                                                                                'setups or repositories outside CWD.',
                                                                 'type': 'string'}},
                           'type': 'object'},
        'name': 'get_architecture_graph'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Generates and returns a compact markdown map of all exported interfaces, classes, and types in '
                       'the project without crawling files.',
        'inputSchema': {   'properties': {   'project_path': {   'description': 'Target project root directory. '
                                                                                'IMPORTANT: Always pass the absolute '
                                                                                "directory path (e.g. '/path/to/repo') "
                                                                                'when working in multi-workspace '
                                                                                'setups or repositories outside CWD.',
                                                                 'type': 'string'}},
                           'type': 'object'},
        'name': 'get_api_surface'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Compresses a verbose developer prompt into an ultra-dense TOCP S-Expression. Runs '
                       'locally with the regex compiler after secret redaction; only in a self-hosted '
                       'deployment (TOKENSAFE_SELF_HOSTED=1, paid tier, BYOK key configured) may a '
                       'long prompt also be distilled by that provider.',
        'inputSchema': {   'properties': {   'prompt': {   'description': 'Natural language request from developer',
                                                           'type': 'string'}},
                           'required': ['prompt'],
                           'type': 'object'},
        'name': 'compress_prompt'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Context Budget HUD & Context Quality Score (Grade S/A/B/C/F): estimates context window usage, '
                       'headroom %, static tool/skill tax, and outputs a unified health grade. Call before large '
                       'multi-step tasks. When warning/critical or Grade C/F, call tokensafe:compact_conversation.',
        'inputSchema': {   'properties': {   'model': {   'description': 'Optional: model name to resolve window size '
                                                                         '(default: env TOKENSAFE_CONTEXT_WINDOW or '
                                                                         '200k)',
                                                          'type': 'string'},
                                             'session_id': {   'description': 'Optional: session identifier (default: '
                                                                              'mcp_session)',
                                                               'type': 'string'},
                                             'transcript_path': {   'description': 'Optional: path to the session '
                                                                                   'JSONL transcript; when provided, '
                                                                                   'REAL history mass is measured '
                                                                                   'instead of the instrumented floor '
                                                                                   '(recommended)',
                                                                    'type': 'string'},
                                             'window_tokens': {   'description': 'Optional: explicit context window '
                                                                                 'size in tokens',
                                                                  'type': 'integer'}},
                           'type': 'object'},
        'name': 'context_budget'},
    {   'annotations': {'destructiveHint': False, 'readOnlyHint': False},
        'description': 'On-demand context compaction: folds a long agent conversation transcript into a Consolidated '
                       'State Ledger with a 3-line Post-Compaction Orientation Digest (Active Goal, Last State, Next '
                       'Focus) so the agent immediately resumes without losing flow. Use when context_budget reports '
                       'warning/critical or Grade C/F.',
        'inputSchema': {   'properties': {   'invocation_num': {   'description': 'Optional: current turn number '
                                                                                  '(default 3; folding requires >= 3 '
                                                                                  'turns)',
                                                                   'type': 'integer'},
                                             'transcript_path': {   'description': 'Path to the JSONL transcript of '
                                                                                   'the current session',
                                                                    'type': 'string'}},
                           'required': ['transcript_path'],
                           'type': 'object'},
        'name': 'compact_conversation'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Per-stage shell command rewrites: prunes lockfiles, caps unbounded git log/show/blame/rg and '
                       'docker/kubectl logs, strips git push progress animations (--no-progress), wraps git commit '
                       'with tokensafe wrap when pre-commit/husky hooks exist, and quiets npm/pip installs, bounds '
                       'cat/curl output. Compound commands (a && b ; c) are optimized per stage without breaking '
                       'operators. Test commands (bun test, pytest, python -m unittest, vitest, jest) are '
                       'automatically wrapped or forced into run-once mode (CI=true, --watch=false, --forceExit) so '
                       'passing suites emit a clean 1-line summary and agents never hang on watch mode. Pass optional '
                       'cwd for test commands to unlock package.json runner detection for opaque yarn/npm test '
                       'scripts.',
        'inputSchema': {   'properties': {   'cmd': {'description': 'Alias for command', 'type': 'string'},
                                             'command': {'description': 'Raw bash command line', 'type': 'string'},
                                             'cwd': {   'description': 'Optional working directory the command will '
                                                                       'run in; enables the package.json peek that '
                                                                       'identifies the runner behind opaque yarn/npm '
                                                                       'test scripts',
                                                        'type': 'string'}},
                           'type': 'object'},
        'name': 'sanitize_command'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Slices unified diffs, omitting lockfiles and minimizing context lines to reduce tokens by up '
                       'to 80%.',
        'inputSchema': {   'properties': {   'diff': {'description': 'Raw git diff text', 'type': 'string'},
                                             'max_context': {   'description': 'Maximum surrounding context lines '
                                                                               '(default: 2)',
                                                                'type': 'integer'}},
                           'required': ['diff'],
                           'type': 'object'},
        'name': 'slice_diff'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Returns cumulative token and cost savings analytics.',
        'inputSchema': {'properties': {}, 'type': 'object'},
        'name': 'get_token_savings_metrics'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Pre-flight security & hygiene audit for commands or code snippets. Detects secret leaks, SQL '
                       'injection, TLS bypass (incl. git-level), CORS wildcard, destructive commands, raw grep, '
                       'in-place stream editing (sed -i, perl -i), and never-terminating streams (tail -f, watch, '
                       'docker attach).',
        'inputSchema': {   'properties': {   'cmd': {'description': 'Alias for command', 'type': 'string'},
                                             'code': {   'description': 'Optional: Code snippet, replacement diff, or '
                                                                        'file content to audit',
                                                         'type': 'string'},
                                             'command': {   'description': 'Optional: Terminal command line to audit',
                                                            'type': 'string'},
                                             'file_path': {   'description': 'Optional: File path being written or '
                                                                             'modified',
                                                              'type': 'string'}},
                           'type': 'object'},
        'name': 'guard_inspect'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Returns a clean, token-efficient directory tree up to depth N without permissions, timestamps, '
                       "or ignored folders (node_modules, .git, dist, .env). Replaces verbose ls -la. Pass '.' for "
                       "project root or a subfolder like 'src'.",
        'inputSchema': {   'properties': {   'depth': {   'description': 'Maximum traversal depth (default: 2, max: 4)',
                                                          'type': 'integer'},
                                             'max_entries': {   'description': 'Maximum entries to display before '
                                                                               'pruning (default: 80)',
                                                                'type': 'integer'},
                                             'path': {   'description': 'Path to the directory (relative to workspace '
                                                                        "or absolute, e.g. '.', './src')",
                                                         'type': 'string'},
                                             'root': {   'description': 'Workspace root for a relative path '
                                                                        '(default: session root)',
                                                         'type': 'string'},
                                             'project_path': {   'description': 'Alias of root',
                                                                  'type': 'string'}},
                           'required': ['path'],
                           'type': 'object'},
        'name': 'list_dir'},
    {   'annotations': {'readOnlyHint': True},
        'description': "Safe, token-bounded symbol/text search replacing raw grep/find (-90% tokens). '|' or \\d in "
                       'query auto-enables regex when use_regex is omitted; false forces literal.',
        'inputSchema': {   'properties': {   'case_sensitive': {   'description': 'Case-sensitive search',
                                                                   'type': 'boolean'},
                                             'cwd': {   'description': 'Base directory',
                                                        'type': 'string'},
                                             'max_results': {   'description': 'default 25, max 100',
                                                                'type': 'integer'},
                                             'path': {   'description': 'Directory to search',
                                                         'type': 'string'},
                                             'project_path': {   'description': 'Root directory',
                                                                 'type': 'string'},
                                             'query': {   'description': 'Text or identifier',
                                                          'type': 'string'},
                                             'mode': {   'description': 'symbol: AST symbols table',
                                                         'enum': ['auto', 'text', 'regex', 'glob', 'fuzzy', 'git', 'symbol'],
                                                         'type': 'string'},
                                             'kind': {   'description': 'symbol mode kind filter',
                                                         'type': 'string'},
                                             'graph_boost': {   'description': 're-rank hits by graph hub score (default true)',
                                                                'type': 'boolean'},
                                             'pattern': {   'description': 'Alias for query',
                                                            'type': 'string'},
                                             'file_path': {   'description': 'Alias for path',
                                                              'type': 'string'},
                                             'regex': {   'description': 'Alias for query',
                                                          'type': 'string'},
                                             'queries': {   'description': 'Batch: up to 20 query items',
                                                           'items': {   'properties': {   'case_sensitive': {'type': 'boolean'},
                                                                                          'glob': {'type': 'string'},
                                                                                          'kind': {'type': 'string'},
                                                                                          'graph_boost': {'type': 'boolean'},
                                                                                          'max_results': {'type': 'integer'},
                                                                                          'path': {'type': 'string'},
                                                                                          'pattern': {'type': 'string'},
                                                                                          'query': {'type': 'string'},
                                                                                          'type': {'enum': ['text', 'regex', 'glob', 'fuzzy', 'git', 'symbol'],
                                                                                                   'type': 'string'},
                                                                                          'use_regex': {'type': 'boolean'}},
                                                                        'type': 'object'},
                                                           'maxItems': 20,
                                                           'type': 'array'},
                                             'scope': {   'description': 'code|config|all; subdir in path',
                                                          'enum': ['code', 'config', 'all'],
                                                          'type': 'string'},
                                             'file_type': {   'description': 'extension (py) or language (python)',
                                                              'type': 'string'},
                                             'glob': {   'description': 'files matching glob (*.tsx)',
                                                          'type': 'string'},
                                             'use_regex': {   'description': 'auto-detect regex when omitted',
                                                              'type': 'boolean'}},
                           'type': 'object'},
        'name': 'scoped_search'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Expands a previously folded or stashed tool, command, file, or MCP result by its 8-character '
                       "hex hash anchor (e.g. 'a1b2c3d4' or '#a1b2c3d4'). Returns the full original text that "
                       'TokenSafe folded.',
        'inputSchema': {   'properties': {   'hash': {   'description': '8-character hex hash from the fold marker '
                                                                        "(e.g. 'a1b2c3d4' or '#a1b2c3d4')",
                                                         'type': 'string'},
                                         'offset': {'type': 'integer',
                                                    'minimum': 0,
                                                    'description': '0-based line offset for paging a large restore'},
                                         'limit': {'type': 'integer',
                                                   'minimum': 1,
                                                   'description': 'maximum lines to return (omit for the rest of the block)'},
                                         'query': {'type': 'string',
                                                   'description': 'Only lines containing every word of this filter (case-insensitive); offset/limit then walk the matches'}},
                           'required': ['hash'],
                           'type': 'object'},
        'name': 'expand_ref'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Fetches a web page URL and converts it to clean, readable Markdown with L1 memory, L2 SQLite '
                       '(web_cache.db), and L3 Team Sync caching (-80-95% tokens compared to raw HTML, 0ms on cache '
                       'hits). Over the response budget it returns a structural map (L<start>-<end> per heading) '
                       'instead of a blind cut: re-call with section=, lines= or query= to read the one part you need.',
        'inputSchema': {   'properties': {   'force_refresh': {   'description': 'If true, bypasses L1/L2/L3 cache and '
                                                                                 'fetches fresh page content from '
                                                                                 'network',
                                                                  'type': 'boolean'},
                                             'lines': {   'description': 'Line range to read from the cached page, '
                                                                         'e.g. "100-140"',
                                                          'type': 'string'},
                                             'query': {   'description': 'Rank the page sections against these terms and '
                                                                         'return the best 1-3 (BM25)',
                                                         'type': 'string'},
                                             'section': {   'description': 'Section title (or its index) to return in '
                                                                           'full, e.g. "Methods"',
                                                            'type': 'string'},
                                             'url': {   'description': 'Web URL to fetch and convert to Markdown',
                                                        'type': 'string'}},
                           'required': ['url'],
                           'type': 'object'},
        'name': 'read_web_page'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Fast targeted lookup of a package in project lockfiles (package-lock.json, bun.lock, '
                       'Cargo.lock, pnpm-lock.yaml) returning exact version and direct dependencies in <20 tokens '
                       'without dumping massive lockfiles.',
        'inputSchema': {   'properties': {   'lockfile_path': {   'description': 'Optional explicit path to lockfile; '
                                                                                 'defaults to nearest lockfile in '
                                                                                 'project',
                                                                  'type': 'string'},
                                             'package_name': {   'description': 'Name of the dependency package to '
                                                                                "inspect (e.g. 'zod', 'react', "
                                                                                "'tokio')",
                                                                 'type': 'string'}},
                           'required': ['package_name'],
                           'type': 'object'},
        'name': 'query_dependency'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Extracts targeted type signatures, interfaces, or class declarations from 3rd-party library '
                       'declaration files (.d.ts) in node_modules without directory crawling or reading multi-megabyte '
                       'bundles.',
        'inputSchema': {   'properties': {   'package_name': {   'description': 'Name of the npm package (e.g. '
                                                                                "'@stripe/stripe-js', 'fastify', "
                                                                                "'zod')",
                                                                 'type': 'string'},
                                             'project_root': {   'description': 'Optional project root directory',
                                                                 'type': 'string'},
                                             'symbol': {   'description': 'Name of the interface, type, or function to '
                                                                          "extract (e.g. 'Stripe', 'FastifyReply')",
                                                           'type': 'string'}},
                           'required': ['package_name', 'symbol'],
                           'type': 'object'},
        'name': 'slice_external_type'},
    {   'annotations': {'destructiveHint': False, 'readOnlyHint': False},
        'description': 'Downscales oversized screenshots/diagrams before passing them to LLM vision endpoints. Resizes '
                       'images exceeding max_edge (default: 1024px) while preserving aspect ratio and crispness, '
                       'keeping the original image intact on disk (-50-75% vision tokens).',
        'inputSchema': {   'properties': {   'image_path': {   'description': 'Absolute or relative path to the image '
                                                                              'file',
                                                               'type': 'string'},
                                             'max_edge': {   'description': 'Maximum width/height in pixels (default: '
                                                                            '1024)',
                                                             'type': 'integer'}},
                           'required': ['image_path'],
                           'type': 'object'},
        'name': 'optimize_image'},
    {   'annotations': {'destructiveHint': False, 'readOnlyHint': False},
        'description': 'Prunes obsolete intermediate tool read outputs in long conversation transcripts that have '
                       'since been modified by subsequent edits or re-read in later steps (-30-40% context mass).',
        'inputSchema': {   'properties': {   'transcript_path': {   'description': 'Path to the JSONL conversation '
                                                                                   'transcript to prune',
                                                                    'type': 'string'}},
                           'required': ['transcript_path'],
                           'type': 'object'},
        'name': 'prune_superseded'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Returns known dead-ends, failed hypotheses, and reverted code changes for this project to '
                       'prevent repeating unsuccessful approaches.',
        'inputSchema': {   'properties': {   'clear': {   'description': 'If true, clears the mistakes ledger',
                                                          'type': 'boolean'},
                                             'project_root': {   'description': 'Optional project root directory '
                                                                                '(defaults to current project)',
                                                                 'type': 'string'}},
                           'type': 'object'},
        'name': 'get_mistakes'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Reports live health and capability status of connected Frontend (tokensafe-ui/React) and '
                       'Backend (FastAPI/Go/Node) OUMV runtimes.',
        'inputSchema': {   'properties': {   'workspace_dir': {   'description': 'Optional workspace root directory',
                                                                  'type': 'string'}},
                           'type': 'object'},
        'name': 'oumv_status'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Progressive semantic context observation across tokensafe-ui, React 18/19 '
                       '(Zustand/Redux/Context/useReducer), Vue 3, and Backend (L0 Pulse ~30t, L1 Surface ~150t, L2 '
                       'Contract ~80t, L3 Source, L4 Traces) without wasting tokens on raw dumps.',
        'inputSchema': {   'properties': {   'level': {   'default': 'L0',
                                                          'description': 'Observation level (L0: Pulse, L1: Surface, '
                                                                         'L2: Contract, L3: Source, L4: Traces)',
                                                          'enum': ['L0', 'L1', 'L2', 'L3', 'L4'],
                                                          'type': 'string'},
                                             'runtime': {   'default': 'auto',
                                                            'description': 'Target runtime (frontend, backend, or '
                                                                           'auto-detect)',
                                                            'enum': ['frontend', 'backend', 'auto'],
                                                            'type': 'string'},
                                             'target': {   'description': "Target component ID, route (e.g. 'POST "
                                                                          "/api/products'), or DOM element "
                                                                          "('#submit-btn')",
                                                           'type': 'string'},
                                             'requestId': {'type': 'string', 'description': 'Optional OUMV requestId (cancellable; echoed by live results)'},
                                             'workspace_dir': {'type': 'string'}},
                           'type': 'object'},
        'name': 'oumv_observe'},
    {   'annotations': {'readOnlyHint': True},
        'description': "Answers 'Why is state X / why is button disabled?' (causality/why_state), performs impact "
                       'analysis: causality merges both runtimes and adds static cross-stack edges (frontend action '
                       '-> backend endpoint) with evidence; impact walks reverse dependencies plus cross-stack '
                       'frontend callers of matching backend endpoints; flow resolves the L2 path from a handler '
                       'through its callees to the client routes it calls.',
        'inputSchema': {   'properties': {   'query': {   'default': 'causality',
                                                          'description': 'Query type (causality, impact, why_state, '
                                                                         'flow)',
                                                          'enum': ['causality', 'impact', 'why_state', 'flow'],
                                                          'type': 'string'},
                                             'runtime': {   'default': 'auto',
                                                            'description': 'Target runtime',
                                                            'enum': ['frontend', 'backend', 'auto'],
                                                            'type': 'string'},
                                             'target': {   'description': 'Target component ID, state key, endpoint, '
                                                                          'or UI element',
                                                           'type': 'string'},
                                             'requestId': {'type': 'string', 'description': 'Optional OUMV requestId (cancellable; echoed by live results)'},
                                             'workspace_dir': {'type': 'string'}},
                           'type': 'object'},
        'name': 'oumv_understand'},
    {   'annotations': {'destructiveHint': False, 'readOnlyHint': False},
        'description': 'Applies Optimistic Concurrency Control (OCC) source edit with Babel AST JSX/TSX syntax guards, '
                       'TypeScript verification, and secret leak prevention. Offline fallback performs an OCC-verified '
                       'direct workspace edit with syntax pre-flight (.py via ast, .js via node --check) and an '
                       'automatic backup of the previous content.',
        'inputSchema': {   'properties': {   'expectedVersion': {   'description': 'Expected version token for '
                                                                                   'optimistic concurrency',
                                                                    'type': 'string'},
                                             'path': {'description': 'File path to modify', 'type': 'string'},
                                             'replacement': {   'description': 'Replacement source code',
                                                                'type': 'string'},
                                             'runtime': {   'default': 'auto',
                                                            'description': "Target runtime environment ('frontend', "
                                                                           "'backend', or 'auto')",
                                                            'enum': ['frontend', 'backend', 'auto'],
                                                            'type': 'string'},
                                             'symbol': {'description': 'Target symbol to edit', 'type': 'string'},
                                             'requestId': {'type': 'string', 'description': 'Optional OUMV requestId (cancellable; echoed by live results)'},
                                             'workspace_dir': {'type': 'string'}},
                           'required': ['path'],
                           'type': 'object'},
        'name': 'oumv_mutate'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Instantly verifies actions in memory (UI synthetic actions, React reducers/Zustand/Redux '
                       'actions, Context updaters, or Backend transactional sandbox) with structured state and surface '
                       'diffs. Without a live runtime it answers a labelled static subset instead of failing: file '
                       'existence, syntax, OCC version, and symbol/route presence (mode OFFLINE_STATIC_VERIFY).',
        'inputSchema': {   'properties': {   'action': {   'default': 'invoke',
                                                           'description': 'Action name (invoke, click, submit, or '
                                                                          'store action)',
                                                           'type': 'string'},
                                             'payload': {   'description': 'Request body or action payload',
                                                            'type': 'object'},
                                             'runtime': {   'default': 'auto',
                                                            'description': "Target runtime environment ('frontend', "
                                                                           "'backend', or 'auto')",
                                                            'enum': ['frontend', 'backend', 'auto'],
                                                            'type': 'string'},
                                             'sandbox': {   'description': 'Transactional sandbox (backend only): '
                                                                           '{"mode": "rollback"} runs the whole '
                                                                           'verify in one transaction and rolls it '
                                                                           'back; the result reports rolledBack, '
                                                                           'rollbackStatus and dbDiff',
                                                            'properties': {   'mode': {'enum': ['rollback'],
                                                                                       'type': 'string'}},
                                                            'required': ['mode'],
                                                            'type': 'object'},
                                             'target': {   'description': "Action target (component ID, e.g. 'cart', "
                                                                          "or 'POST /api/v1/orders' or '#submit-btn')",
                                                           'type': 'string'},
                                             'requestId': {'type': 'string', 'description': 'Optional OUMV requestId (cancellable; echoed by live results)'},
                                             'workspace_dir': {'type': 'string'}},
                           'required': ['target'],
                           'type': 'object'},
        'name': 'oumv_verify'},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Unified cross-stack intelligence graph (spec §11): nodes and edges across frontend actions '
                       'and backend endpoints with evidence metadata. Queries: overview (graph summary, optionally '
                       'filtered by target), who_depends_on (which frontend code calls an endpoint), impact (affected '
                       'callers + suggested verification steps).',
        'inputSchema': {   'properties': {   'query': {   'default': 'overview',
                                                          'description': 'Graph query (overview, who_depends_on, impact)',
                                                          'enum': ['overview', 'who_depends_on', 'impact'],
                                                          'type': 'string'},
                                             'target': {   'description': "Target resource (e.g. '/api/orders' or "
                                                                          "'POST /api/orders')",
                                                          'type': 'string'},
                                             'workspace_dir': {'type': 'string'}},
                           'type': 'object'},
        'name': 'oumv_graph'},
    {
        'name': 'apply_edits',
        'annotations': {'readOnlyHint': False, 'destructiveHint': True},
        'description': 'Multi-hunk, multi-file editor (up to 50 files) with optional inline '
                       'verification. target/replacement are ARRAYS OF LINES: a raw newline inside a '
                       'string is unparseable. Dense code (quotes/tabs/backslashes) -> ONE hunk per '
                       'call, or start_line+end_line with no target. Hunks are validated in memory '
                       'first; CRLF line endings and file permissions are preserved.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'edits': {
                    'type': 'array',
                    'maxItems': 50,
                    'items': {
                        'type': 'object',
                        'properties': {
                            'path': {'type': 'string'},
                            'create': {'type': 'string'},
                            'overwrite': {'type': 'boolean'},
                            'hunks': {
                                'type': 'array',
                                'items': {
                                    'type': 'object',
                                    'properties': {
                                        'target': {'type': ['string', 'array'],
                                                   'items': {'type': 'string'},
                                                   'description': 'Exact block as lines; omit it with start_line+end_line'},
                                        'replacement': {'type': ['string', 'array'],
                                                        'items': {'type': 'string'},
                                                        'description': 'Replacement lines, never a raw-newline string'},
                                        'start_line': {'type': 'integer'},
                                        'end_line': {'type': 'integer'},
                                        'replace_all': {'type': 'boolean'},
                                        'match_whitespace': {'type': 'boolean'},
                                        'replacement_file': {'type': 'string'},
                                        'allow_unread_range': {'type': 'boolean'},
                                    },
                                    # A hunk may carry its replacement in replacement_file:
                                    # require one of the two, not 'replacement' alone
                                    # (host rejected replacement_file-only hunks with the
                                    # opaque 'Tool input failed inputSchema validation').
                                    'anyOf': [{'required': ['replacement']},
                                              {'required': ['replacement_file']}],
                                },
                            },
                        },
                        'required': ['path'],
                    },
                },
                'best_effort': {'type': 'boolean'},
                'cwd': {'type': 'string'},
                'dry_run': {'type': 'boolean', 'description': 'Validate every hunk, touch nothing'},
                'verify': {'type': ['string', 'boolean'],
                           'description': 'auto (project test command) | a command | false; bounded by TOKENSAFE_TOOL_TIMEOUT'},
                'strict_verify': {'type': 'boolean', 'description': 'Restore the files when verify fails'},
                'verify_timeout_sec': {'type': 'integer'},
            },
            'examples': [
                {'edits': [{'path': 'a.py',
                            'hunks': [{'target': ['return 1'], 'replacement': ['return 2']}]}]},
                {'edits': [{'path': 'a.py',
                            'hunks': [{'start_line': 10, 'end_line': 12,
                                       'replacement': ['return 3']}]}]},
            ],
            'required': ['edits'],
        },
    },
 {'name': 'edit_file',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Edit one file with hunks (target/replacement or start_line/end_line).',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'hunks': {'type': 'array', 'items': {'type': 'object', 'properties': {'target': {'type': ['string', 'array'], 'items': {'type': 'string'}}, 'replacement': {'type': ['string', 'array'], 'items': {'type': 'string'}}, 'start_line': {'type': 'integer'}, 'end_line': {'type': 'integer'}, 'replace_all': {'type': 'boolean'}, 'match_whitespace': {'type': 'boolean'}}}},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'},
                                 'strict_verify': {'type': 'boolean'},
                                 'verify_timeout_sec': {'type': 'integer'}},
                  'required': ['path', 'hunks']}},
 {'name': 'delete_range',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Delete whole lines start..end (1-based, inclusive) without sending source text.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'start': {'type': 'integer'},
                                 'end': {'type': 'integer'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'start', 'end']}},
 {'name': 'move_range',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Move whole lines from..to to sit before line dest in the same file.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'from': {'type': 'integer'},
                                 'to': {'type': 'integer'},
                                 'dest': {'type': 'integer'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'from', 'to', 'dest']}},
 {'name': 'rename_symbol',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Rename a NAME in ONE file (an identifier matching [A-Za-z_$][A-Za-z0-9_$]*); no source '
                 'text in the payload. Version strings and prose are refused — use apply_edits replace_all.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'old': {'type': 'string',
                                          'description': 'Identifier to replace: [A-Za-z_$][A-Za-z0-9_$]*'},
                                 'new': {'type': 'string',
                                          'description': 'New identifier, same shape ([A-Za-z_$][A-Za-z0-9_$]*)'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'old', 'new']}},
    {   'annotations': {'readOnlyHint': True},
        'description': 'Concurrent multi-query search engine: executes up to 20 text, regex, glob, fuzzy, or '
                       'read-only git queries in ONE call (<70ms local) without paying per-command remote check latency.',
        'inputSchema': {   'properties': {   'cwd': {'description': 'Optional working directory', 'type': 'string'},
                                             'queries': {   'description': 'Array of up to 20 search query objects',
                                                            'items': {   'properties': {   'case_sensitive': {   'description': 'Case-sensitive '
                                                                                                                                'search '
                                                                                                                                '(default '
                                                                                                                                'false)',
                                                                                                                 'type': 'boolean'},
                                                                                           'file_type': {   'description': 'Optional '
                                                                                                                           'file '
                                                                                                                           'type '
                                                                                                                           'filter '
                                                                                                                           "(e.g. "
                                                                                                                           "'typescript', "
                                                                                                                           "'python')",
                                                                                                            'type': 'string'},
                                                                                           'glob': {   'description': 'Optional '
                                                                                                                      'glob '
                                                                                                                      'filter '
                                                                                                                      "(e.g. "
                                                                                                                      "'*.ts')",
                                                                                                       'type': 'string'},
                                                                                           'max_results': {   'description': 'Max '
                                                                                                                             'matches '
                                                                                                                             'per '
                                                                                                                             'query '
                                                                                                                             '(default '
                                                                                                                             '25)',
                                                                                                              'type': 'integer'},
                                                                                           'output_mode': {   'description': 'Output '
                                                                                                                             'mode: '
                                                                                                                             'content, '
                                                                                                                             'files_with_matches, '
                                                                                                                             'or '
                                                                                                                             'count',
                                                                                                              'enum': [   'content',
                                                                                                                          'files_with_matches',
                                                                                                                          'count'],
                                                                                                              'type': 'string'},
                                                                                           'path': {   'description': 'Optional '
                                                                                                                      'subpath '
                                                                                                                      'to '
                                                                                                                      'scope '
                                                                                                                      'query',
                                                                                                       'type': 'string'},
                                                                                           'pattern': {   'description': 'Search '
                                                                                                                         'pattern, '
                                                                                                                         'text, '
                                                                                                                         'regex, '
                                                                                                                         'glob, '
                                                                                                                         'or '
                                                                                                                         'read-only '
                                                                                                                         'git '
                                                                                                                         'command '
                                                                                                                         '(alias: '
                                                                                                                         'query)',
                                                                                                          'type': 'string'},
                                                                                           'query': {   'description': 'Alias '
                                                                                                                       'for '
                                                                                                                       'pattern',
                                                                                                        'type': 'string'},
                                                                                           'type': {   'description': 'Query '
                                                                                                                      'type: '
                                                                                                                      'text, '
                                                                                                                      'regex, '
                                                                                                                      'glob, '
                                                                                                                      'fuzzy, '
                                                                                                                      'or '
                                                                                                                      'git',
                                                                                                       'enum': [   'text',
                                                                                                                   'regex',
                                                                                                                   'glob',
                                                                                                                   'fuzzy',
                                                                                                                   'git'],
                                                                                                       'type': 'string'}},
                                                                         'required': [],
                                                                         'type': 'object'},
                                                            'maxItems': 20,
                                                            'type': 'array'}},
                           'required': ['queries'],
                           'type': 'object'},
        'name': 'batch_search'},
 {'name': 'review_gatekeeper',
  'annotations': {'readOnlyHint': False},
  'description': 'Team Review Gatekeeper: Risk Router (Tier 0/1/2), pre-PR gate '
                 '(guard/secrets/syntax/tests/CI) and a 1-screen brief.',
  'inputSchema': {'type': 'object',
                  'properties': {'workspace_dir': {'type': 'string'},
                                 'base': {'type': 'string'},
                                 'head': {'type': 'string'},
                                 'staged': {'type': 'boolean'},
                                 'critic': {'type': 'boolean'},
                                 'critic_bundle': {'type': 'boolean'},
                                 'test_cmd': {'type': 'string'},
                                 'format': {'type': 'string', 'enum': ['json', 'markdown']}}}}]


_LEAN_TOOL_NAMES = frozenset({"smart_read_file", "scoped_search", "apply_edits", "repo_map", "oumv", "session_context"})


def _compress_schema(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _compress_schema(v) for k, v in node.items() if k != "description"}
    if isinstance(node, list):
        return [_compress_schema(v) for v in node]
    return node


def _lean_tool(tool: Dict[str, Any]) -> Dict[str, Any]:
    # Lean pays for parameter names/types only: property prose is dropped from the
    # re-sent schema while the tool description keeps the usage rule. The server
    # accepts the same parameters.
    clone = dict(tool)
    schema = tool.get("inputSchema")
    if isinstance(schema, dict):
        clone["inputSchema"] = _compress_schema(schema)
    return clone


TOOLS = [{'name': 'smart_read_file',
  'annotations': {'readOnlyHint': True},
  'description': 'AST reader (auto-routes code via OUMV brief; skip tiny files). '
                 'endpoint="METHOD /path"; path+symbol; targets (2-8); package_name.',
  'inputSchema': {'type': 'object',
                  'properties': {'endpoint': {'type': 'string',
                                              'description': "'METHOD /path'"},
                                 'path': {'type': 'string'},
                                 'symbol': {'type': 'string',
                                            'description': "id, 'Type.Method', or model"},
                                 'start_line': {'type': 'integer'},
                                 'end_line': {'type': 'integer'},
                                 'dep_mode': {'type': 'string', 'enum': ['signature', 'full', 'none']},
                                 'include_deps': {'type': 'boolean'},
                                 'force_full': {'type': 'boolean'},
                                 'keys': {'type': 'array',
                                          'items': {'type': 'string'},
                                          'description': 'i18n keys'},
                                 'if_modified_since': {'type': 'string',
                                                       'description': 'unchanged→stub'},
                                 'diff_since': {'type': 'string',
                                                'description': 'version/mtime→hunks'},
                                 'include_image': {'type': 'boolean',
                                                   'description': 'attach preview'},
                                 'page': {'type': 'integer',
                                          'description': 'PDF page'},
                                 'pages': {'type': 'string',
                                           'description': "e.g. '1-3'"},
                                 'region': {'type': 'string',
                                            'description': 'x,y,w,h'},
                                 'max_edge': {'type': 'integer',
                                              'description': '256-1024'},
                                 'targets': {'type': 'array',
                                             'maxItems': 8,
                                             'items': {'type': 'object',
                                                       'properties': {'path': {'type': 'string'},
                                                                      'symbol': {'type': 'string'}},
                                                       'required': ['path']}},
                                 'package_name': {'type': 'string'},
                                 'root': {'type': 'string'}},
                  'anyOf': [{'required': ['path']}, {'required': ['endpoint']}, {'required': ['package_name']},
                            {'required': ['targets']}]}},
 {'name': 'scoped_search',
  'annotations': {'readOnlyHint': True},
  'description': 'Scoped repo search (skip when path is already known): query+scope, or queries=[...] batch (max 20). '
                 'Use include="skeleton" only if you will not re-read the file.',
  'inputSchema': {'type': 'object',
                  'properties': {'query': {'type': 'string'},
                                 'pattern': {'type': 'string'},
                                 'file_path': {'type': 'string'},
                                 'regex': {'type': 'string'},
                                 'mode': {'type': 'string',
                                          'enum': ['auto', 'text', 'regex', 'glob', 'fuzzy', 'git', 'symbol']},
                                 'kind': {'type': 'string'},
                                 'graph_boost': {'type': 'boolean'},
                                 'scope': {'type': 'string',
                                           'enum': ['code', 'config', 'all']},
                                 'file_type': {'type': 'string'},
                                 'glob': {'type': 'string'},
                                 'path': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'root': {'type': 'string'},
                                 'max_results': {'type': 'integer'},
                                 'per_file': {'type': 'integer'},
                                 'include': {'type': 'string',
                                             'enum': ['skeleton']},
                                 'skeleton_top': {'type': 'integer',
                                                  'minimum': 1,
                                                  'maximum': 5},
                                 'queries': {'type': 'array',
                                             'maxItems': 20,
                                             'items': {'type': 'object',
                                                       'properties': {
                                                           'pattern': {'type': 'string'},
                                                           'query': {'type': 'string'},
                                                           'type': {'type': 'string',
                                                                    'enum': ['text', 'regex', 'glob', 'fuzzy', 'git', 'symbol']},
                                                           'kind': {'type': 'string'},
                                                           'path': {'type': 'string'},
                                                           'glob': {'type': 'string'},
                                                           'file_type': {'type': 'string'},
                                                           'scope': {'type': 'string'},
                                                           'case_sensitive': {'type': 'boolean'},
                                                           'graph_boost': {'type': 'boolean'},
                                                           'max_results': {'type': 'integer'},
                                                           'output_mode': {'type': 'string'}
                                                       }}}}}},
 {'name': 'apply_edits',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Atomic edits + live OUMV verify. '
                 'edits=[{path, hunks:[{target, replacement}]}] (arrays of lines, never a string, or {start_line,end_line}).',
  'inputSchema': {'type': 'object',
                  'properties': {'edits': {'type': 'array',
                                           'maxItems': 50,
                                           'items': {'type': 'object',
                                                     'properties': {'path': {'type': 'string'},
                                                                    'create': {'type': 'string'},
                                                                    'overwrite': {'type': 'boolean'},
                                                                    'hunks': {'type': 'array',
                                                                              'items': {'type': 'object',
                                                                                        'properties': {'target': {'type': ['string', 'array'],
                                                                                                       'items': {'type': 'string'}},
                                                                                                       'replacement': {'type': ['string', 'array'],
                                                                                                       'items': {'type': 'string'}},
                                                                                                       'start_line': {'type': 'integer'},
                                                                                                       'end_line': {'type': 'integer'},
                                                                                                       'replace_all': {'type': 'boolean'},
                                                                                                       'match_whitespace': {'type': 'boolean'},
                                                                                                       'replacement_file': {'type': 'string'},
                                                                                                       'allow_unread_range': {'type': 'boolean'}},
                                                                                        'anyOf': [{'required': ['replacement']},
                                                                                                  {'required': ['replacement_file']}]}}},
                                                     }},
                                 'path': {'type': 'string',
                                          'description': 'Single-file shorthand: fills the path of every edit '
                                                         'that omits one'},
                                 'dry_run': {'type': 'boolean'},
                                 'best_effort': {'type': 'boolean'},
                                 'cwd': {'type': 'string'},
                                 'root': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'strict_verify': {'type': 'boolean'},
                                 'verify_timeout_sec': {'type': 'integer'}},
                  'examples': [{'edits': [{'path': 'a.py',
                                           'hunks': [{'target': ['return 1'],
                                                      'replacement': ['return 2']}]}]},
                               {'edits': [{'path': 'a.py',
                                           'hunks': [{'start_line': 10, 'end_line': 12,
                                                      'replacement': ['return 3']}]}]}],
                  'required': ['edits']}},
 {'name': 'edit_file',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Edit one file with hunks (target/replacement or start_line/end_line). '
                 'One hunk for dense code; verify defaults to auto.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'hunks': {'type': 'array', 'items': {'type': 'object', 'properties': {'target': {'type': ['string', 'array'], 'items': {'type': 'string'}}, 'replacement': {'type': ['string', 'array'], 'items': {'type': 'string'}}, 'start_line': {'type': 'integer'}, 'end_line': {'type': 'integer'}, 'replace_all': {'type': 'boolean'}, 'match_whitespace': {'type': 'boolean'}}}},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'},
                                 'strict_verify': {'type': 'boolean'},
                                 'verify_timeout_sec': {'type': 'integer'}},
                  'required': ['path', 'hunks']}},
 {'name': 'delete_range',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Delete lines start..end (1-based, inclusive). verify defaults to auto.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'start': {'type': 'integer'},
                                 'end': {'type': 'integer'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'start', 'end']}},
 {'name': 'move_range',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Move lines from..to (1-based, inclusive) before original line dest (line_count+1 appends). verify defaults to auto.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'from': {'type': 'integer'},
                                 'to': {'type': 'integer'},
                                 'dest': {'type': 'integer'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'from', 'to', 'dest']}},
 {'name': 'rename_symbol',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': 'Boundary-aware textual rename of one identifier ([A-Za-z_$][\\w$]*) in ONE file (also edits strings/comments; not version strings — use apply_edits replace_all for paths/versions). verify defaults to auto.',
  'inputSchema': {'type': 'object',
                  'properties': {'path': {'type': 'string'},
                                 'old': {'type': 'string', 'description': 'Identifier matching [A-Za-z_$][A-Za-z0-9_$]*'},
                                 'new': {'type': 'string', 'description': 'New identifier matching [A-Za-z_$][A-Za-z0-9_$]*'},
                                 'root': {'type': 'string'},
                                 'cwd': {'type': 'string'},
                                 'verify': {'type': ['string', 'boolean']},
                                 'dry_run': {'type': 'boolean'}},
                  'required': ['path', 'old', 'new']}},
 {'name': 'repo_map',
  'annotations': {'readOnlyHint': True},
  'description': "Structure without crawling: view='graph' (God Nodes), 'api' (exports) or 'tree' "
                 '(directories).',
  'inputSchema': {'type': 'object',
                  'properties': {'view': {'type': 'string', 'enum': ['graph', 'api', 'tree', 'importers']},
                                 'project_path': {'type': 'string',
                                                  'description': 'Absolute path in multi-repo setups'},
                                 'path': {'type': 'string'},
                                 'root': {'type': 'string',
                                          'description': 'Workspace root for relative paths (default: session root)'},
                                 'depth': {'type': 'integer',
                                           'minimum': 1,
                                           'description': 'tree: levels to list (1 = directories only, 2 = include files)'}}}},
 {'name': 'session_context',
  'annotations': {'readOnlyHint': False},
  'description': "Context hygiene: budget, compact, prune, mistakes, metrics, turn, remember, "
                 "recall, forget, recall_transcript, ingress_show, ingress_stats.",
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string',
                                            'enum': ['budget', 'compact', 'prune', 'mistakes', 'metrics',
                                                     'turn', 'remember', 'recall', 'forget',
                                                     'recall_transcript', 'ingress_show', 'ingress_stats']},
                                 'model': {'type': 'string',
                                           'description': 'budget: model name'},
                                 'transcript_path': {'type': 'string',
                                                     'description': 'budget/compact/prune: host transcript '
                                                                    'file (prune requires it)'},
                                 'root': {'type': 'string',
                                          'description': 'turn: workspace root for the footer'},
                                 'kind': {'type': 'string',
                                          'enum': ['decision', 'note', 'preference'],
                                          'description': 'remember: kind'},
                                 'text': {'type': 'string',
                                          'description': 'remember: the memory text'},
                                 'files': {'type': 'array',
                                           'items': {'type': 'string'},
                                           'description': 'remember: files touched'},
                                 'why': {'type': 'string',
                                          'description': 'remember: rejected alternative, and why'},
                                 'author': {'type': 'string',
                                            'enum': ['user', 'agent'],
                                            'description': 'remember: who stated it'},
                                 'id': {'type': 'string',
                                        'description': 'forget: entry id; recall_transcript: '
                                                       '<session>:<index> drill-down'},
                                 'hash': {'type': 'string',
                                          'description': 'ingress_show: staged prompt handle'},
                                 'section': {'type': 'integer',
                                             'description': 'ingress_show: section index'},
                                 'max_tokens': {'type': 'integer',
                                                'description': 'ingress_show: section budget '
                                                               '(default 1500)'},
                                 'query': {'type': 'string',
                                           'description': 'recall/recall_transcript: terms'},
                                 'scope': {'type': 'string',
                                           'enum': ['this', 'project', 'all'],
                                           'description': 'recall_transcript: scope'},
                                 'since': {'type': 'string',
                                           'description': 'recall_transcript: ISO lower bound'},
                                 'until': {'type': 'string',
                                           'description': 'recall_transcript: ISO upper bound'},
                                 'limit': {'type': 'integer'},
                                 'workspace_dir': {'type': 'string'}}}},
 {'name': 'oumv',
  'annotations': {'readOnlyHint': False},
  'description': "Live runtime protocol (React/Vue/Solid/Angular, Gin/Chi, FastAPI/Starlette/Flask/Django, "
                 "Express/Fastify/Next/Elysia, ASP.NET, Spring, Laravel/Symfony). observe (DOM/routes/traces), "
                 "understand (why_state/causality/impact), verify (dbDiff/surfaceDiff), OCC mutate (expectedVersion=). "
                 "Reads offline; writes Solo+.",
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string',
                                            'enum': ['status',
                                                     'observe',
                                                     'brief',
                                                     'understand',
                                                     'verify',
                                                     'mutate',
                                                     'graph',
                                                     'index',
                                                     'preview',
                                                     'build',
                                                     'cancel']},
                                 'level': {'type': 'string'},
                                 'query': {'type': 'string'},
                                 'target': {'type': 'string'},
                                 'path': {'type': 'string',
                                          'description': 'File to observe (becomes the target, L1 answers for '
                                                         'that file) or the target repo root for status'},
                                 'symbol': {'type': 'string'},
                                 'replacement': {'type': 'string'},
                                 'expectedVersion': {'type': 'string',
                                                     'description': 'OCC token from observe file.version; '
                                                                    'offline mutate enforces it'},
                                 'kinds': {'type': 'array',
                                           'items': {'type': 'string'},
                                           'description': 'index: symbol-kind filter (function, class, ...)'},
                                 'limit': {'type': 'integer'},
                                 'verbose': {'type': 'boolean',
                                             'description': 'status/brief: return the full adapter contract / '
                                                            'full skeleton instead of the compact default'},
                                 'batch': {'type': 'array',
                                           'items': {'type': 'object'},
                                           'description': 'preview: batch edits envelope (wire 1.5.0+)'},
                                 'timeout_ms': {'type': 'integer',
                                                'description': 'preview/build: per-call budget (§3/§14.3)'},
                                 'verify_action': {'type': 'string',
                                                   'enum': ['invoke', 'click', 'submit'],
                                                   'description': 'verify: action kind to verify (default invoke)'},
                                 'payload': {'type': 'object',
                                             'description': 'verify: request body/action payload; may carry '
                                                            "expectedVersion and symbol for the offline static "
                                                            'checks'},
                                 'requestId': {'type': 'string',
                                               'description': 'caller-chosen id for observe/understand/mutate/'
                                                              'verify/preview/build; cancel: id to cancel or '
                                                              "target='last'"},
                                 'workspace_dir': {'type': 'string',
                                                   'description': 'Target repo root; for '
                                                                  'status/observe/understand/verify/graph/index/preview/build/cancel '
                                                                  'also accepted as path'}}}},
 {'name': 'review_gatekeeper',
  'annotations': {'readOnlyHint': False},
  'description': 'Team Review Gatekeeper: deterministic Risk Router (Tier 0/1/2), pre-PR gate '
                 '(guard/secrets/syntax/tests/CI), blast radius, routes and a 1-screen brief. '
                 'run_helper(action="review") stays as an alias.',
  'inputSchema': {'type': 'object',
                  'properties': {'workspace_dir': {'type': 'string',
                                                   'description': 'Target repo root (defaults to the session workspace)'},
                                 'root': {'type': 'string', 'description': 'Alias for workspace_dir'},
                                 'base': {'type': 'string', 'description': 'Base ref (defaults to repo policy base_branch)'},
                                 'head': {'type': 'string', 'description': 'Head ref (default HEAD)'},
                                 'staged': {'type': 'boolean', 'description': 'Review the staged index instead of a range'},
                                 'critic': {'type': 'boolean', 'description': 'Force the optional Gemini critic on/off'},
                                 'critic_bundle': {'type': 'boolean', 'description': 'Include the token-bounded critic bundle'},
                                 'test_cmd': {'type': 'string', 'description': 'Override the repo test_command'},
                                 'format': {'type': 'string',
                                            'enum': ['json', 'markdown'],
                                            'description': 'Output format (default json)'}}}},
 {'name': 'run_helper',
  'annotations': {'readOnlyHint': False},
  'description': "Utilities: guard, review, web, compute, sanitize, diff, expand, deps, compress, "
                 "dict, image, bundle-probe. guard checks a command for destructive patterns; it is "
                 "not a sandbox.",
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string',
                                            'enum': ['guard',
                                                     'review',
                                                     'web',
                                                     'compute',
                                                     'sanitize',
                                                     'diff',
                                                     'expand',
                                                     'deps',
                                                     'compress',
                                                     'dict',
                                                     'image',
                                                     'bundle-probe']},
                                 'command': {'type': 'string'},
                                 'code': {'type': 'string'},
                                 'program': {'type': 'string',
                                             'description': 'compute: Python; INPUT={root, files:[{path,text}]}; stdlib only (no os); set RESULT'},
                                 'paths': {'type': 'array',
                                           'items': {'type': 'string'}},
                                 'max_result_bytes': {'type': 'integer'},
                                 'file_path': {'type': 'string'},
                                 'diff': {'type': 'string'},

                                 'package_name': {'type': 'string'},

                                 'lockfile_path': {'type': 'string'},

                                 'url': {'type': 'string'},
                                 'urls': {'type': 'array',
                                          'items': {'type': 'string'}},
                                 'section': {'type': 'string'},
                                 'lines': {'type': 'string'},
                                 'query': {'type': 'string'},
                                 'hash': {'type': 'string'},

                                 'offset': {'type': 'integer',
                                            'minimum': 0},
                                 'limit': {'type': 'integer',
                                           'minimum': 1},
                                 'image_path': {'type': 'string'},
                                 'max_edge': {'type': 'integer'},
                                 'prompt': {'type': 'string'},

                                 'expect': {'type': 'array',
                                            'items': {'type': 'string'}},
                                 'reject': {'type': 'array',
                                            'items': {'type': 'string'}},
                                 'chunks': {'type': 'array',
                                            'items': {'type': 'string'}},
                                 'timeout_ms': {'type': 'integer'}}}}]


def _tighten_apply_edits_schema() -> None:
    """Put the scoping rule where the model reads it on every request.

    The 2026-11-27 matrix left one outlier: the model dropped start_line/end_line,
    got -32011 target_not_unique, and paid a re-read before retrying. The runtime
    now answers with occurrence lines and suggested hunks, and the tool text says
    where the range comes from, so the retry is a one-parameter fix.
    """
    for tool in fget("TOOLS", TOOLS):
        if tool.get("name") != "apply_edits":
            continue
        hunks = tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]
        hunks["description"] = (
            "Replacement hunks: each item = `replacement` plus `target` or "
            "`start_line/end_line`; the string form is rejected from 5.15; auto-scopes "
            "to the last read window."
        )
        _density_rule = (
            " Dense code: ONE hunk per call; on 'could not be parsed as JSON' retry "
            "with start_line/end_line and no target."
        )
        if "Dense code" not in str(tool.get("description") or ""):
            tool["description"] = str(tool.get("description") or "") + _density_rule
        hunks["items"]["properties"]["start_line"]["description"] = (
            "1-based first line; from the slice header (// --- Lx-Ly)"
        )
        tool["inputSchema"]["properties"]["allow_unread_range"] = {
            "type": "boolean",
            "description": "Target-less hunks on lines this session never read",
        }
        hunks["items"]["properties"]["allow_unread_range"] = {
            "type": "boolean",
            "description": "Same, per hunk",
        }
        hunks["items"]["properties"]["replacement_file"] = {
            "type": "string",
            "description": "UTF-8 file holding the replacement text (cap 256 KB)",
        }


    for tool in fget("FULL_TOOLS", FULL_TOOLS):
        if tool.get("name") != "apply_edits":
            continue
        rule = (
            " Dense code (quotes/tabs/backslashes): send ONE hunk per call; on a JSON "
            "parse failure retry a line range with no target. Prefer delete_range/"
            "move_range/rename_symbol — they carry no source text."
        )
        if "Dense code" not in str(tool.get("description") or ""):
            tool["description"] = str(tool.get("description") or "") + rule
        full_hunks = tool["inputSchema"]["properties"]["edits"]["items"]["properties"]["hunks"]
        full_hunks["items"]["properties"]["replacement_file"] = {
            "type": "string",
            "description": (
                "UTF-8 file whose content is used as `replacement` (cap 256 KB): "
                "no source text in the payload, no JSON escaping."
            ),
        }
        tool["inputSchema"]["properties"].setdefault("allow_unread_range", {
            "type": "boolean",
            "description": "Target-less hunks only: allow unreceived line ranges.",
        })


_tighten_apply_edits_schema()

def _tighten_run_helper_schema() -> None:
    """`root` names the project for the helpers that resolve one (dict above all).

    The dict root fell back to the server cwd — the installed package dir — and
    the schema offered no way to name the project, so two dict calls in the
    2026-12-04 transcripts dead-ended there and the catalogs were read raw.
    """
    for tool in [*fget("TOOLS", TOOLS), *fget("FULL_TOOLS", FULL_TOOLS)]:
        if tool.get("name") != "run_helper":
            continue
        props = tool["inputSchema"]["properties"]
        props["root"] = {
            "type": "string",
            "description": "Project root for dict/deps/diff/compute when the server cwd is not the project",
        }
        props["cwd"] = {"type": "string", "description": "Alias of root"}
        # The rest of the tool surface calls the same thing project_path or
        # workspace_dir; an agent that reuses that spelling here had it dropped
        # and the helper resolved against the server cwd instead (2026-12-16).
        props["project_path"] = {"type": "string", "description": "Alias of root"}
_tighten_run_helper_schema()


def _slim_default_tool_schemas() -> None:
    """Drop redundant nested property prose from default TOOLS to cut per-turn schema tax.

    Keeps `apply_edits` verbatim (preserves scoping/density rules) and leaves every
    top-level tool description, parameter name, type, and enum intact.
    """
    for tool in fget("TOOLS", TOOLS):
        if tool.get("name") in ("apply_edits", "rename_symbol"):
            continue
        schema = tool.get("inputSchema")
        if isinstance(schema, dict):
            tool["inputSchema"] = _compress_schema(schema)


_slim_default_tool_schemas()
_TOOL_TITLES = {
    "smart_read_file": "Read file skeleton",
    "smart_bundle": "Read several symbols",
    "get_architecture_graph": "Architecture graph",
    "get_api_surface": "API surface",
    "compress_prompt": "Compress prompt",
    "context_budget": "Context budget",
    "compact_conversation": "Compact conversation",
    "sanitize_command": "Sanitize command",
    "slice_diff": "Slice diff",
    "get_token_savings_metrics": "Savings metrics",
    "get_turn_savings": "Turn savings",
    "get_import_neighborhood": "Import neighborhood",
    "guard_inspect": "Guard inspect",
    "list_dir": "List directory",
    "scoped_search": "Search code",
    "expand_ref": "Expand reference",
    "read_web_page": "Read web page",
    "query_dependency": "Query dependency",
    "slice_external_type": "Slice external type",
    "optimize_image": "Optimize image",
    "prune_superseded": "Prune superseded reads",
    "get_mistakes": "Mistakes ledger",
    "apply_edits": "Apply edits",
    "edit_file": "Edit one file",
    "delete_range": "Delete lines",
    "move_range": "Move lines",
    "rename_symbol": "Rename symbol",
    "batch_search": "Batch search",
    "review_gatekeeper": "Review gatekeeper",
    "repo_map": "Repository map",
    "session_context": "Session context",
    "oumv": "OUMV runtime graph",
    "oumv_status": "OUMV status",
    "oumv_observe": "OUMV observe",
    "oumv_understand": "OUMV understand",
    "oumv_mutate": "OUMV mutate",
    "oumv_verify": "OUMV verify",
    "oumv_graph": "OUMV graph",
    "run_helper": "Run helper",
}


_DESTRUCTIVE_TOOLS = frozenset({
    "apply_edits", "edit_file", "delete_range", "move_range", "rename_symbol",
})

