# Changelog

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
