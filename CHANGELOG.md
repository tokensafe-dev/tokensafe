# Changelog

## 5.8.3

### Fixed

- **Windows Kimi Code & Z.ai Code plugin manifests.** On Windows (`os.name == "nt"`),
  `kimi_plugin` (`~/.kimi-code/plugins/managed/tokensafe`) and `zcode_json`
  (`~/.zcode/cli/plugins/tokensafe`) now copy plugin files instead of creating symlinks
  and run `_rewrite_plugin_manifests()`. `_rewrite_plugin_manifests()` also rewrites
  `kimi.plugin.json` `mcpServers.tokensafe` entries (`python3` + relative
  `tokensafe/mcp_server.py`) to `PYTHON_BIN` + `cls._mcp_server_path()`, and
  `_remove_path_safely()` cleanly unlinks directory junctions.

## 5.8.2

### Fixed

- **Windows Antigravity plugin install & manifest rewrite.** On Windows (`os.name == "nt"`),
  `tokensafe install` now copies the Antigravity plugin instead of creating a symlink whose
  POSIX `sh` / `python3` manifests could not execute under `cmd.exe`, resolves relative
  `hooks/*.py` commands to absolute plugin paths, refreshes stale manifest paths, and writes
  a user-level `~/.gemini/antigravity/mcp_config.json` fallback whenever the plugin copy
  cannot be rewritten.
- **Antigravity plugin diagnostics in `tokensafe doctor`.** `EnvironmentAuditor` detects
  symlinked or unrunnable Windows plugin manifests (`WINDOWS_PLUGIN_SYMLINK`,
  `WINDOWS_UNRUNNABLE_PLUGIN_MCP`, `WINDOWS_UNRUNNABLE_PLUGIN_HOOKS`) and disabled plugin
  mismatch, stops reporting broken Windows manifests as active, and repairs them via
  `tokensafe doctor --fix`.
- **Unattached-MCP footer rule.** `UNIFIED_TOKENSAFE_RULE` now forbids carrying over or
  estimating past `Total` / dollar figures when `session_context` is not attached.

## 5.8.1

### Fixed

- **A range hunk reports the lines it replaced.** `apply_edits` with
  `{start_line, end_line, replacement}` carries no target to echo back, so the success
  report now names the replaced line range (`range_hunks` in the JSON result) instead of
  leaving a blind replacement silent.

## 5.8.0

### Changed

- **Output Guard measures instead of blocking.** The PreToolUse hook runs after the content
  was generated, so a deny never saved those output tokens — in one session it started a
  104K-token retry cascade. Writes, wide Edits and `create`+`overwrite` now go through;
  `OUTPUT_GUARD` records 0 savings and `details.overspend_tokens` (summed into
  `output_overspend_tokens`). `TOKENSAFE_OUTPUT_GUARD=enforce` restores the old policy.
- **A requested line range is paged from the top.** `smart_read_file(start_line, end_line)`
  fills the response with the leading lines and cuts at the end, naming the exact
  continuation; the old head+tail fold left a hole in the middle of 51 reads. The read
  window counts delivered lines only.
- **`expand` is paged.** A block larger than one response comes back in pages
  (`TOKENSAFE_EXPAND_MAX_BYTES`, default 8600) instead of being cut in the middle by the
  host; a block that fits is still restored byte-exact.
- **String catalogs: a ranged read returns the lines.** The digest applies to an unranged
  read only, its advice carries the real `dict show --locale <l> --keys a.b` syntax, and
  `run_helper` accepts `root` (the dict root fell back to the installed package dir).

### Added

- **Target-less range hunks in `apply_edits`.** `{start_line, end_line, replacement}`
  replaces exactly those lines — the cheapest edit, no old text to emit.
- **Mismatch diagnosis.** A missed target gets a diff against the closest block and the
  exits that finish the edit in one retry; `match_whitespace: true` applies at a block
  that differs only in whitespace.
- **Anti-stuck on a repeated identical failure.** The second identical failing call gets a
  first line saying the repeat cannot succeed, and a row in the mistakes ledger.

### Fixed

- **`git add -A` in a sibling repository.** The guard follows `cd <repo> &&` and asks git
  for the repository; a folder of repositories no longer reports a neighbour's
  gitignored `.env`.
- `smart_read_file` with `start_line > end_line` suggests the caller's own bounds in order
  instead of a fixed `1–80`.
- Re-delivered cache hits are no longer headed `TokenSafe Subagent Firewall` on the main
  thread; the `consider symbol=… or targets=[…]` hint (39 showings, no conversions) is gone.

## 5.7.2 (unreleased)

### Fixed

- **Command accuracy reads real rollouts.** `tokensafe transcripts --accuracy` used a plain
  `bool()` on `isError`, and ZCode serializes it as the string `"False"` — every result counted
  as a failure (accuracy 0% on a real session). String booleans and string exit codes are now
  normalized in every supported schema (ZCode, Claude Code, Kimi, Antigravity).
- **Shell repair no longer changes semantics.** Removing GNU `timeout` on macOS re-quoted the
  whole command through `shlex`, so `2>&1`, `*.py` and `$VAR` were turned into literals. The
  repair now splices the original text and keeps the caller's quoting.
- **`pkill -f` is repaired only when it needs it.** A pattern that compiles (`foo(bar)`,
  `tokensafe.cli`) is left untouched; the port-to-`lsof` rewrite only fires for a pattern that
  does not compile, instead of denying working commands once per restart.
- **`--accuracy --path` fails loudly.** A missing path is an error (exit 2) instead of silently
  scanning every discovered transcript and reporting another session's numbers.
- **`apply_edits` missing-file hint** also searches the base directory subtree, so the common
  "path omitted a repo prefix" case gets a `did you mean` suggestion (not just known roots).
- **Metrics:** outcome `accuracy` (failed calls) and shell `hygiene` (masked exits, raw searches)
  are separate numbers; mixing them reported 0% for a session of green piped test runs.
- **Parallel test runner:** workers drop `PYTHONPATH`/`PYTHONHOME`/`PYTHONSTARTUP` before each
  module. The npm launcher exports `PYTHONPATH=<engine root>`, and verify subprocesses in a temp
  project imported the engine's `tests` package (`No module named 'tests.test_mod'`), which is
  why `tokensafe tests` flaked while `unittest discover tests` was green.

### Docs

- README: panel lifecycle flags (`--status`, `--stop`, `--strict-port`, `--port-fallback`),
  the accuracy report, and the `TOKENSAFE_COMMAND_REPAIR` / `TOKENSAFE_READ_DEDUPE` switches.

## 5.7.1

### Added

- `apply_edits` / tool input errors are actionable: `✖ <tool>: <reason>`, `Fix: …` and a retry
  payload, instead of "try an alternative approach". The top-level batch error is printed too.
- Missing-file diagnostics carry `base_dir`/`real_base` plus a unique-match hint; a single edit
  may name its file through `file`/`filename`/`target_file` with `cwd`.
- Panel lifecycle: strict port by default (exit 3, names the owning pid), mtime asset reload,
  `--status` / `--stop` / `--print-port` / `--port-fallback`.
- PreToolUse command repair for four shell classes, with `COMMAND_REPAIR` / `COMMAND_SHAPE`
  telemetry and `TOKENSAFE_COMMAND_REPAIR=0`.
- `tokensafe transcripts --accuracy` scorecard, panel card, and exact-slice read dedupe
  (`TOKENSAFE_READ_DEDUPE=0`).
