# CLI Reference (`tokensafe`)

Run standalone in the terminal or invoke via agent. This page covers the commands
you use while working; installer, upgrade and MCP-proxy management commands are
documented in `docs/AGENT_SETUP.md`.

```bash
tokensafe --version           # Print version and exit (no metrics side effects)

# Telemetry & Economics
tokensafe stats               # View terminal report with tokens saved & USD ROI
tokensafe html                # Launch the control panel (alias of tokensafe panel)
tokensafe benchmark           # Zero-context-loss benchmark suite (--real runs the SWE-bench-style harness; see BENCHMARK_REPORT.md)
tokensafe tests [cmd]        # Run the project's test suite (auto-detect; --traceback for full stacks)
tokensafe dict lint --locale <l> --base en   # Only the suspect i18n keys (then dict apply / dict show)

# Code Intelligence & Architecture
tokensafe graph [path]        # Inspect God Nodes and centrality ranking
tokensafe map [path]          # Generate tokensafe-out/API_SURFACE.md
tokensafe skeleton <file>     # View AST skeleton for a specific file
tokensafe search "<query>"    # Sub-millisecond SQLite FTS5 BM25-ranked code search
tokensafe index [path]        # Build/update incremental FTS5 trigram full-text index

# Guards, Folding & Hygiene
tokensafe guard "<command>"   # Pre-flight check command safety (rm, secrets, grep)
tokensafe guard audit [path]  # Recursively audit project files for security violations
tokensafe doctor              # Audit MCP tool overhead and the static token tax
tokensafe expand-ref <hash>   # Restore original raw content of any folded block by its 8-char hash
tokensafe wrap "<cmd>"        # Run noisy command with compact output folding; --timeout SEC kills the process group
tokensafe web <url>           # Fetch a page as Markdown; --section T | --lines A-B | --query T read one part of it
tokensafe optimize-image <img># Downscale oversized screenshot to max 1024px (-50-75% vision tokens)
tokensafe prune-superseded <t># Prune outdated intermediate reads from conversation transcript
tokensafe mistakes [list]     # Inspect persistent dead-ends, git reverts & anti-stuck prompt guard
tokensafe prune               # Compact metrics database and prune old events
tokensafe vacuum              # Reclaim SQLite database disk space
tokensafe test "<prompt>"     # Test TOCP S-expression prompt compaction
```
