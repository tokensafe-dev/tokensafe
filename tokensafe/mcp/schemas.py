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
                                                              'type': 'boolean'},
                                             'force_full': {'type': 'boolean'}},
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


_LEAN_TOOL_NAMES = frozenset({"smart_read_file", "scoped_search", "apply_edits", "oumv"})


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


TOOLS = [
 {'name': 'explore',
  'annotations': {'readOnlyHint': True},
  'description': 'Read-only hybrid discovery for unfamiliar code, constants, and configs. Use when you do not know which file to open (for exact/regex/batch hits use scoped_search; for structure use repo_map; for known files/symbols use smart_read_file). Two modes: query runs AST+FTS5 search across up to max_files (default 3, cap 12, may truncate); path reads a specific file range. Returns ranked code/config slices.',
  'inputSchema': {'type': 'object',
                  'properties': {'query': {'type': 'string', 'description': 'Symbols, constants, or keywords to locate'},
                                 'path': {'type': 'string', 'description': 'Direct file path to read instead of searching'},
                                 'start_line': {'type': 'integer', 'description': 'Start line (1-based) when reading path'},
                                 'end_line': {'type': 'integer', 'description': 'End line (inclusive) when reading path'},
                                 'max_files': {'type': 'integer', 'description': 'Max matched files returned (default 3, range 1-12)'},
                                 'root': {'type': 'string', 'description': 'Local repository root directory'},
                                 'repo': {'type': 'string', 'description': 'Remote team-graph repo_id (metadata-only)'}},
                  'anyOf': [{'required': ['query']}, {'required': ['path']}]}},
 {'name': 'smart_read_file',
  'annotations': {'readOnlyHint': True},
  'description': 'Read-only AST-skeleton reader for a known target (not broad search: use scoped_search/explore). Pass path (+ optional symbol or line range), endpoint="VERB /path", package_name (installed dep/type docs), or targets (2-8 {path,symbol} entries merged in one bundle). Also reads PDFs and images. Returns line-numbered source/skeletons; repeated unchanged reads may fold to pointers unless force_full=true.',
  'inputSchema': {'type': 'object',
                  'properties': {'endpoint': {'type': 'string', 'description': 'HTTP route to trace, e.g. "POST /api/login"'},
                                 'path': {'type': 'string', 'description': 'File path (repo-relative or absolute); supports PDF/image'},
                                 'symbol': {'type': 'string', 'description': 'Function, class, component, or schema symbol to keep unfolded'},
                                 'start_line': {'type': 'integer', 'description': 'Start line (1-based) for a raw slice'},
                                 'end_line': {'type': 'integer', 'description': 'End line (inclusive) for a raw slice'},
                                 'dep_mode': {'type': 'string', 'enum': ['signature', 'full', 'none'], 'description': "1-hop deps: 'signature' (default), 'full', or 'none'"},
                                 'force_full': {'type': 'boolean', 'description': 'Bypass pointer dedup and return full content'},
                                 'keys': {'type': 'array', 'items': {'type': 'string'}, 'description': 'i18n catalogs only: exact keys or key prefixes'},
                                 'targets': {'type': 'array', 'maxItems': 8, 'items': {'type': 'object', 'properties': {'path': {'type': 'string', 'description': 'Target file path'}, 'symbol': {'type': 'string', 'description': 'Optional symbol in that file'}}, 'required': ['path']}, 'description': 'Bundle 2-8 {path,symbol} reads in one call'},
                                 'package_name': {'type': 'string', 'description': 'Installed package/type name to inspect'},
                                 'root': {'type': 'string', 'description': 'Repository root for relative paths'}},
                  'anyOf': [{'required': ['path']}, {'required': ['endpoint']}, {'required': ['package_name']}, {'required': ['targets']}]}},
 {'name': 'scoped_search',
  'annotations': {'readOnlyHint': True},
  'description': 'Read-only repository search returning file:line matches (use explore for ranked slices, repo_map for topology). Single mode takes query (+ mode/scope/glob/path); batch mode takes queries[] (up to 20). Output is capped by max_results with a truncation notice when hit; unchanged repeats hit delta cache unless force_full=true.',
  'inputSchema': {'type': 'object',
                  'properties': {'query': {'type': 'string', 'description': 'Search pattern for single-query mode'},
                                 'mode': {'type': 'string', 'enum': ['auto', 'text', 'regex', 'glob', 'fuzzy', 'git', 'symbol'], 'description': "Match mode (default 'auto')"},
                                 'scope': {'type': 'string', 'enum': ['code', 'config', 'all'], 'description': "File scope filter (default 'all')"},
                                 'glob': {'type': 'string', 'description': 'Glob pattern to restrict searched files'},
                                 'path': {'type': 'string', 'description': 'Subdirectory or file path inside root'},
                                 'root': {'type': 'string', 'description': 'Repository root directory'},
                                 'max_results': {'type': 'integer', 'description': 'Max matches returned per query before capping'},
                                 'include': {'type': 'string', 'enum': ['skeleton'], 'description': "Set 'skeleton' to attach enclosing AST headers"},
                                 'force_full': {'type': 'boolean', 'description': 'Bypass unchanged-result cache'},
                                 'queries': {'type': 'array', 'maxItems': 20, 'description': 'Batch up to 20 independent searches in one call', 'items': {'type': 'object', 'properties': {'query': {'type': 'string', 'description': 'Search query'}, 'type': {'type': 'string', 'description': 'Optional mode override'}, 'path': {'type': 'string', 'description': 'Optional path filter'}, 'glob': {'type': 'string', 'description': 'Optional glob filter'}, 'scope': {'type': 'string', 'description': 'Optional scope filter'}, 'max_results': {'type': 'integer', 'description': 'Optional per-query cap'}}}}}}},
 {'name': 'apply_edits',
  'annotations': {'readOnlyHint': False, 'destructiveHint': True},
  'description': "Atomic multi-file editor (rolls back on validation/write failure unless best_effort=true). edits=[{path, hunks:[{target, replacement}]}] (arrays of lines, never a string) or create, or op=delete|move|rename|rename_workspace; op=delete removes lines irreversibly (unless in git). verify runs auto tests (reports failures; rollback only if strict_verify=true). Dense code: 1 hunk/call; on 'could not be parsed as JSON' retry start_line/end_line.",
  'inputSchema': {'type': 'object',
                  'properties': {'edits': {'type': 'array', 'maxItems': 50, 'description': 'Per-file edits using create, hunks, or structural op', 'items': {'type': 'object', 'properties': {'path': {'type': 'string', 'description': 'Target file path inside root'},
                                                                                                                    'create': {'type': 'string', 'description': 'Full text to create a new file'},
                                                                                                                    'hunks': {'type': 'array', 'description': 'Auto-scopes; start_line/end_line from slice header; string form rejected from 5.15', 'items': {'type': 'object', 'properties': {'target': {'type': ['string', 'array'], 'items': {'type': 'string'}, 'description': 'Lines to match (array preferred)'},
                                                                                                                                                                        'replacement': {'type': ['string', 'array'], 'items': {'type': 'string'}, 'description': 'Replacement lines (array preferred)'},
                                                                                                                                                                        'start_line': {'type': 'integer', 'description': 'Range start (1-based)'},
                                                                                                                                                                        'end_line': {'type': 'integer', 'description': 'Range end (inclusive)'},
                                                                                                                                                                        'replace_all': {'type': 'boolean', 'description': 'Replace every match'},
                                                                                                                                                                        'match_whitespace': {'type': 'boolean', 'description': 'Strict whitespace match'},
                                                                                                                                                                        'replacement_file': {'type': 'string', 'description': 'UTF-8 file used as replacement'}},
                                                                                                                                         'anyOf': [{'required': ['replacement']}, {'required': ['replacement_file']}]}},
                                                                                                                    'op': {'type': 'string', 'enum': ['delete', 'move', 'rename', 'rename_workspace'], 'description': 'Structural op (mutually exclusive with hunks/create)'},
                                                                                                                    'start': {'type': 'integer', 'description': 'delete: first line'},
                                                                                                                                                                        'end': {'type': 'integer', 'description': 'delete: last line'},
                                                                                                                                                                        'from': {'type': 'integer', 'description': 'move: source start'},
                                                                                                                                                                        'to': {'type': 'integer', 'description': 'move: source end'},
                                                                                                                                                                        'dest': {'type': 'integer', 'description': 'move: destination line'},
                                                                                                                                                                        'old': {'type': 'string', 'description': 'Identifier matching [A-Za-z_$][\\w$]*'},
                                                                                                                                                                        'new': {'type': 'string', 'description': 'Identifier matching [A-Za-z_$][\\w$]*'}}}},
                                 'path': {'type': 'string', 'description': 'Legacy single-file path'},
                                 'root': {'type': 'string', 'description': 'Repository root directory'},
                                 'verify': {'type': ['string', 'boolean'], 'description': "true/'auto' runs tests, false/'off' skips, or command"},
                                 'allow_unread_range': {'type': 'boolean', 'description': 'Allow target-less line-range edits'}},
                  'required': ['edits']}},
 {'name': 'repo_map',
  'annotations': {'readOnlyHint': True},
  'description': "Read-only structural map (not content search: use scoped_search/explore). view='graph' returns God Nodes/dependency topology; 'api' lists exported routes/types; 'tree' prints directory layout; 'importers' lists files importing path; 'repos' lists connected team repos. Deep trees or uncached graphs scan more files; unchanged repeats hit cache unless force_full=true.",
  'inputSchema': {'type': 'object',
                  'properties': {'view': {'type': 'string', 'enum': ['graph', 'api', 'tree', 'importers', 'repos'], 'description': 'Map view to return'},
                                 'path': {'type': 'string', 'description': 'Subdirectory for tree or target file for importers'},
                                 'root': {'type': 'string', 'description': 'Repository root directory'},
                                 'repo': {'type': 'string', 'description': 'Remote team-graph repo_id'},
                                 'depth': {'type': 'integer', 'minimum': 1, 'description': 'Tree depth limit (higher increases output size)'},
                                 'force_full': {'type': 'boolean', 'description': 'Bypass cached map result and rescan'}}}},
 {'name': 'session_context',
  'annotations': {'readOnlyHint': False},
  'description': 'Session budget, compaction, and machine-local project memory (~/.tokensafe/data/projects/<hash>/memory.json). Read-only: budget, metrics, turn, mistakes, recall, recall_transcript, ingress_show, ingress_stats. State-changing: compact (folds transcript summary; keeps source file), prune (drops superseded reads), remember (saves decision/note/preference), forget (irreversibly removes entry by id).',
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string', 'enum': ['budget', 'compact', 'prune', 'mistakes', 'metrics', 'turn', 'remember', 'recall', 'forget', 'recall_transcript', 'ingress_show', 'ingress_stats'], 'description': 'Operation to run (default budget)'},
                                 'kind': {'type': 'string', 'enum': ['decision', 'note', 'preference'], 'description': 'Memory entry kind for remember'},
                                 'text': {'type': 'string', 'description': 'Content to save for remember'},
                                 'id': {'type': 'string', 'description': 'Entry id required for forget'},
                                 'supersedes': {'type': 'string', 'description': 'Prior memory id replaced by remember'},
                                 'query': {'type': 'string', 'description': 'Filter text for recall or recall_transcript'},
                                 'limit': {'type': 'integer', 'description': 'Max results returned'},
                                 'root': {'type': 'string', 'description': 'Repository root for project memory scope'}}}},
 {'name': 'oumv',
  'annotations': {'readOnlyHint': False},
  'description': 'Observe-Understand-Mutate-Verify bridge for supported web/API stacks (use explore/scoped_search on unsupported stacks). Read-only: status, brief(target), observe(level), understand, graph, index, preview, diagnose. Mutating: mutate writes code guarded by expectedVersion (OCC conflict aborts stale writes); build runs build command; cancel stops an active request. force_full bypasses delta observe cache (read-only scope).',
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string', 'enum': ['status', 'observe', 'brief', 'understand', 'verify', 'mutate', 'graph', 'index', 'preview', 'build', 'cancel', 'diagnose'], 'description': 'OUMV action (default status)'},
                                 'query': {'type': 'string', 'description': 'Query for understand, graph, or index'},
                                 'target': {'type': 'string', 'description': 'Component, route, symbol, or file target'},
                                 'path': {'type': 'string', 'description': 'File path or project root (for read actions)'},
                                 'symbol': {'type': 'string', 'description': 'Symbol name for brief or mutate'},
                                 'replacement': {'type': 'string', 'description': 'New source text for mutate or preview'},
                                 'expectedVersion': {'type': 'string', 'description': 'OCC version guard required for safe mutate'},
                                 'level': {'type': 'string', 'description': 'Observe detail level (default L0)'},
                                 'limit': {'type': 'integer', 'description': 'Max items for graph or index'},
                                 'cursor': {'type': 'integer', 'description': 'Pagination offset for graph'},
                                 'verbose': {'type': 'boolean', 'description': 'Include extended fields for status/brief'},
                                 'runtime': {'type': 'string', 'description': "Runtime selector (default 'auto')"},
                                 'payload': {'type': 'object', 'description': 'Action-specific options or verify payload'},
                                 'workspace_dir': {'type': 'string', 'description': 'Explicit target repository root'},
                                 'force_full': {'type': 'boolean', 'description': 'Bypass delta observe cache and return full state'}}}},
 {'name': 'run_helper',
  'annotations': {'readOnlyHint': False},
  'description': 'Utility dispatcher grouped by side effect. Read-only local: guard (static check, not a sandbox), sanitize, diff, expand, deps, compress, compute, help. Network: web (fetches url). Inspection/writes: review (gatekeeper report), bundle-probe, image (may write optimized output), dict (i18n catalog checks/edits). Returns JSON or formatted text for the selected action.',
  'inputSchema': {'type': 'object',
                  'properties': {'action': {'type': 'string', 'enum': ['guard', 'review', 'web', 'compute', 'sanitize', 'diff', 'expand', 'deps', 'compress', 'dict', 'image', 'bundle-probe', 'help'], 'description': 'Helper action to invoke'},
                                 'command': {'type': 'string', 'description': 'Shell command for guard, sanitize, or dict'},
                                 'code': {'type': 'string', 'description': 'Snippet for guard or compute'},
                                 'paths': {'type': 'array', 'items': {'type': 'string'}, 'description': 'File paths for review or bundle-probe'},
                                 'file_path': {'type': 'string', 'description': 'Target file path for guard'},
                                 'diff': {'type': 'string', 'description': 'Unified diff text for diff or review'},
                                 'package_name': {'type': 'string', 'description': 'Package name for deps lookup'},
                                 'url': {'type': 'string', 'description': 'URL to fetch for web (network access)'},
                                 'query': {'type': 'string', 'description': 'Query for deps or help'},
                                 'hash': {'type': 'string', 'description': 'Folded-output hash for expand'},
                                 'image_path': {'type': 'string', 'description': 'Image file path for image optimization'},
                                 'prompt': {'type': 'string', 'description': 'Prompt text for compress'},
                                 'root': {'type': 'string', 'description': 'Project root for dict, deps, diff, or compute'}}}},
]


def _tighten_apply_edits_schema() -> None:
    """Put the scoping rule where the model reads it on every request.

    The 2026-11-27 matrix left one outlier: the model dropped start_line/end_line,
    got -32011 target_not_unique, and paid a re-read before retrying. The runtime
    now answers with occurrence lines and suggested hunks, and the tool text says
    where the range comes from, so the retry is a one-parameter fix.
    """
    # Default TOOLS already defines the slim Scenario C `apply_edits` schema
    # (including op=delete|move|rename and the [A-Za-z_$] constraint on old/new).
    # Keep FULL_TOOLS enriched with full prose below.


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
    for tool in fget("FULL_TOOLS", FULL_TOOLS):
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
    """Retain concise parameter descriptions on default TOOLS for tool-selection clarity.

    The `lean` profile still calls `_lean_tool()` (`_compress_schema`) to drop all
    property prose when callers explicitly want the smallest schema tax.
    """
    return None


_slim_default_tool_schemas()
_TOOL_TITLES = {
    "smart_read_file": "Read file skeleton",
    "explore": "Explore codebase",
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

# Ultra-compact v5.25 MCP surface (~340-420 tokens total vs ~1,800+ in default).
# Designed to bring schema_share_of_input <= 0.15 across realistic and short tasks.
# `oumv` is adaptively omitted when the workspace has no supported OUMV stack or live bridge.
_COMPACT_TOOL_NAMES = frozenset({"explore", "apply_edits", "oumv", "ops"})
COMPACT_TOOLS = [
    {
        "name": "explore",
        "description": "Search/read/map. q|queries[], path+sym|targets[], lines=[a,b], mode=pack|search|graph|api|tree, endpoint.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "queries": {"type": "array"},
                "path": {"type": "string"},
                "sym": {"type": "string"},
                "targets": {"type": "array"},
                "lines": {"type": "array"},
                "mode": {"type": "string"},
                "endpoint": {"type": "string"},
                "root": {"type": "string"},
            },
        },
    },
    {
        "name": "apply_edits",
        "description": "Edit/create/del (auto-verifies tests). edits=[{path, expected_version?, hunks:[{target?, replacement, start_line?, end_line?}]|create, op?}].",
        "inputSchema": {
            "type": "object",
            "properties": {
                "edits": {"type": "array"},
                "verify": {"type": ["string", "boolean"]},
                "root": {"type": "string"},
            },
            "required": ["edits"],
        },
    },
    {
        "name": "oumv",
        "description": "status|observe|brief|understand|verify|mutate|graph|diagnose",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "target": {"type": "string"},
                "query": {"type": "string"},
                "payload": {"type": "object"},
                "root": {"type": "string"},
            },
        },
    },
    {
        "name": "ops",
        "description": "budget|compact|handoff|remember|recall|guard|review|diff|expand|dict|help",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "query": {"type": "string"},
                "text": {"type": "string"},
                "command": {"type": "string"},
                "hash": {"type": "string"},
                "root": {"type": "string"},
            },
            "required": ["action"],
        },
    },
]

