# Agent Setup Reference

## Tool-surface profiles (`TOKENSAFE_MCP_PROFILE`)

Every advertised tool is re-sent in **every** request, so an unused tool is a per-call tax.
Measured with TokenSafe's own `count_tokens` on 2026-12-11, in the function-calling shape a
host sends: the twelve-tool surface costs ~6,000 tokens per request, the six-tool `lean` one
~4,100, a plain read/grep/write agent ~360 (`tokensafe eval` prints `schema_tokens` per arm).

| Profile | Tools | Use |
| :--- | :--- | :--- |
| *(default)* | 12 consolidated | mixed work: also `session_context` (budget/compact/prune/remember/recall/recall_transcript) and `run_helper` (sanitize/guard/web/…) |
| `lean` | `smart_read_file`, `scoped_search`, `apply_edits`, `repo_map`, `oumv`, `session_context` | a coding session that only reads, searches and edits — recommended default for bug-fix work |
| `full` | 37 names (12 consolidated + 25 legacy) | debugging an older integration; not for everyday use |

Every legacy tool name stays callable at runtime regardless of the profile; the profile only
changes what the model is shown. Set it in the MCP server's environment
(`TOKENSAFE_MCP_PROFILE=lean`; `TOKENSAFE_TOOL_PROFILE` is accepted as an alias).

A schema has a hard limit as well as a cost: Antigravity 2.40.0 caches one JSON per advertised
tool and silently skips the ones over ~2.3 KB, so a dropped tool is invisible rather than merely
expensive (2026-12-13: `apply_edits`, `run_helper` and `session_context` were uncallable while
the server stayed healthy). Both profiles keep every schema under 2,100 B —
`tests/test_mcp_schema_budget.py` enforces it — and `tokensafe doctor` reports
`TOOL_SCHEMA_OVER_HOST_CAP` with the offending tool names whenever a cached schema is over the
line. Prose that does not change the call belongs in the tool's help text, not on the wire.

To re-measure a profile:

```
python3 -c "import json, tokensafe.mcp_server as m; from tokensafe.tokenizer import count_tokens; \
print(count_tokens(json.dumps([{'type': 'function', 'function': {'name': t['name'], \
'description': t['description'], 'parameters': t['inputSchema']}} for t in m.TOOLS])))"
```


Quick start lives in the [README](../README.md). This page is the full integration reference: what `tokensafe setup` configures per agent, how lifecycle hooks work, and how to connect the cloud MCP endpoint.

## String catalogs (`tokensafe dict`)

A localization catalog (`messages/<locale>/*.ts`, `locales/*.json`) is the one file type where
slicing cannot help: every line is payload. Reviewing 12 locales by reading 19 files each is
~20,000 string keys of raw context, and it is the most expensive shape we know.

`tokensafe dict` replaces it with a deterministic punch list:

```
tokensafe dict lint     --locale ru --base en [--severity high|all] [--limit N] [--json]
tokensafe dict coverage [--base en]
tokensafe dict show     --locale ru --keys landing.hero.title1,landing.nav.home
tokensafe dict apply    --locale ru --patch @patch.json [--dry-run]
tokensafe dict apply    --locale ru --patch @patch.json --add --after reviewGate.hero
```

`lint` reports only suspect keys — `identical` (untranslated), `missing` (silently falls back to
English), `orphan`, `placeholder_mismatch`, `contains_english`, `glossary:<term>` (TokenSafe /
OUMV / Sextant dropped), `length_ratio`, `duplicate`, `calque`. `apply` writes values back by
splicing the original text at the parser's character spans, so Prettier wrapping, comments and
key order stay byte-identical; it refuses a value whose placeholders do not match the base.

Host delivery is automatic and host-independent:

| Channel | Reaches |
| :--- | :--- |
| `smart_read_file` digest + reversible `#hash` | every MCP host that calls our server |
| `run_helper(action='dict')` | every MCP host (no eighth tool, no extra schema tax) |
| Rule 13 in `UNIFIED_TOKENSAFE_RULE` / `POINTER_RULE` | all installed global + project rule files (10 hosts) |
| `TOKENSAFE_DIRECTIVES` session injection | Antigravity, Claude Code, ZCode, Kimi |
| `skills/tokensafe-context/SKILL.md` | skill-based installs |
| MCP `initialize.instructions` (workspace brief) | all 9 MCP-connected hosts |
| HTTP proxy `fold_catalog_results` | any host routed through `tokensafe proxy` (catches native `read_file`) |
| `tokensafe mcp wrap` | any MCP host whose config is wrapped |

Default test-runner directive: `Run tests via 'tokensafe tests [cmd]' or 'tokensafe wrap "<cmd>"' (auto-detects the project runner; emits a 1-line verdict with rc preserved).`

## 1. One-Command Install

```bash
# Option 1: Zero-Install via npx (recommended)
npx tokensafe

# Option 2: Python / PyPI
pip install tokensafe && tokensafe

# Option 3: Direct shell script (macOS / Linux, Windows via Git Bash)
curl -fsSL https://tokensafe.dev/install.sh | bash

# Option 4: Windows installer (.exe — no Python, Node or Git Bash required)
# https://github.com/tokensafe-dev/tokensafe/releases/latest/download/TokenSafe-Setup.exe
```

Every option now works on a machine with **neither Python nor Node**: `install.sh` honours an existing CPython, otherwise downloads and SHA-256-verifies the pinned `bin/python-runtime.json` build itself (curl + tar only), and finally hands over to the npm launcher. The `.exe` does the same provisioning in PowerShell.

The Windows installer is **unsigned for now** (Azure Artifact Signing is deferred), so a browser download shows SmartScreen's "Windows protected your PC": choose **More info → Run anyway**. A scripted download skips that prompt entirely, because the file never gets the Mark-of-the-Web:

```powershell
iwr https://github.com/tokensafe-dev/tokensafe/releases/latest/download/TokenSafe-Setup.exe -OutFile "$env:TEMP\TokenSafe-Setup.exe"
& "$env:TEMP\TokenSafe-Setup.exe"
```

The installer detects which AI coding agents live on your machine, registers the TokenSafe MCP server, injects project rules, and (where the agent supports it) wires lifecycle hooks. Run `tokensafe setup --all` to configure every detected agent non-interactively.

## 2. Supported Agents

| Agent | Integration | Notes |
|---|---|---|
| **Google Antigravity** | Plugin symlink + hooks + skills + MCP | Loaded automatically on startup; see migration notes below |
| **Claude Code CLI** | MCP + `SessionStart` / `UserPromptSubmit` / `PreToolUse` hooks + rules | Deepest hook integration |
| **Cursor** | MCP + `beforeShellExecution` / `beforeReadFile` hooks + rules | Strict valid-JSON hook contract preserved on every error path |
| **Claude Desktop** | MCP registration (`claude_desktop_config.json`) | Stdio server |
| **Windsurf** | MCP registration + global rules | `~/.codeium/windsurf/mcp_config.json` |
| **OpenAI Codex** | MCP in `~/.codex/config.toml` + `AGENTS.md` rules | Supports both stdio and the cloud streamable-HTTP endpoint natively |
| **Cline / Roo Code (VS Code)** | MCP registration | Stdio server |
| **GitHub Copilot** | MCP registration | Stdio server |
| **Z.ai Code** | MCP registration | Stdio server |
| **Kimi Code** | Native Plugin (`kimi.plugin.json`) + MCP + Lifecycle Hooks + rules | Auto-installed via `tokensafe setup` or Kimi Code UI (Settings → Plugins) |
| **ChatGPT** | Cloud connector, nothing to install | Uses `https://api.tokensafe.dev/mcp` |
| **Gemini CLI** | MCP registration | Stdio server |

Run `get_setup_instructions` through any connected agent for copy-paste snippets per target: `cursor`, `claude_desktop`, `claude_code`, `codex`, `windsurf`, `antigravity`, `gemini_cli`, `chatgpt`.

## 3. Lifecycle Hooks

Beyond MCP, `tokensafe setup` installs native hook adapters inside the agent loop:

| Agent | Hook | What it does |
|---|---|---|
| **Claude Code** | `SessionStart` | Injects TokenSafe protocol directives once per session as `additionalContext` |
| **Claude Code** | `UserPromptSubmit` | Compacts the prompt into a compact intent expression and injects it as `additionalContext` (labeled *estimated* per [METRICS.md](../METRICS.md)) |
| **Claude Code** | `PreToolUse` (Bash) | Blocks secret-bearing and destructive commands; prompts for confirmation on TLS-verification bypasses |
| **Cursor** | `beforeShellExecution` | Same shell guard: blocks secret leaks and destructive actions, asks on `-k` / `--insecure` |
| **Cursor** | `beforeReadFile` | Blocks raw lockfile, bundle, and `dist/` reads that would burn ~50k context tokens |
| **Kimi Code** | `SessionStart` / `UserPromptSubmit` / `PreToolUse` | Injects protocol directives, compacts prompts (TOCP), blocks secret leaks, destructive operations and oversized file reads |

All adapters **fail open**: an internal error never stalls the host agent. Hook failures are logged locally, never surfaced as agent-blocking errors.

### Protocol enforcement (`TOKENSAFE_MCP_ENFORCEMENT`)

The MCP protocol directives are advisory unless enforcement is enabled. Two modes, resolved as **env var → `~/.tokensafe/data/config.json` → `advise`**:

- `advise` (default): raw reads, native searches and shell dumps are allowed, but each large-code bypass is recorded as an `MCP_BYPASS` event and the next turn receives one compact reminder.
- `deny`: the PreToolUse hook blocks five high-cost bypasses and redirects to the MCP tools:
  1. unbounded `read_file`/`view_file` of a code file ≥250 lines and ≥8 KB inside the workspace → `smart_read_file(path, symbol)` (bounded reads and `force_full=true` remain available);
  2. native `grep_search`/`Grep` → `scoped_search(query, path='.', scope='code')`;
  3. a lone `cat`/`bat`/`less`/`more` of such a file through `run_command` → `smart_read_file` (piped/bounded commands stay allowed);
  4. `multi_replace_file_content` (multi-file raw edit) → `apply_edits(edits=[...])`;
  5. native `Edit`/`MultiEdit`/`edit_file` of a workspace file → `apply_edits(edits=[...])` or `edit_file` (set `deny_native_edit: false` in `mcp_enforcement` to keep native edits allowed).

Small files, non-code files, bounded line ranges and paths outside the opened workspace always pass. If the MCP server never answers (no fresh `~/.tokensafe/data/.mcp_alive*` marker), the third denial degrades the session to `advise` and records `MCP_ENFORCEMENT_DEGRADED`, so a dead MCP server cannot brick the agent. On Stop, a session with bypasses and zero MCP calls records `MCP_PROTOCOL_AUDIT` and surfaces a one-shot note at the next SessionStart.

```json
// ~/.tokensafe/data/config.json
{
  "mcp_enforcement": {
    "mode": "deny",
    "min_lines": 250,
    "min_bytes": 8000,
    "max_denials_before_degrade": 3,
    "deny_native_search": true,
    "deny_shell_read": true,
    "deny_multi_file_edit": true,
    "deny_native_edit": true
  }
}
```

Set `TOKENSAFE_MCP_ENFORCEMENT=off` for a per-process kill switch (it overrides the config file). Enforcement is wired into the Antigravity, Claude Code, ZCode and Kimi adapters.

## 4. Team Workspaces (Antigravity)

For team workspaces, `tokensafe install --project --agents-plugin <path-to-tokensafe>` declares the plugin in the project's `.agents/plugins.json`, so teammates load hooks, skills, and the MCP server straight from the shared repository without running the installer.

## 5. Antigravity Migration Notes

- The installer symlinks the plugin into `~/.gemini/config/plugins/tokensafe`. Antigravity loads it automatically on startup.
- Stale `agy-token-optimizer` symlinks from older versions are removed automatically: Antigravity keys plugin enable-state by folder name, and a leftover copy would run every hook twice.
- Once the plugin ships its own `mcp_config.json`, any leftover user-level `tokensafe` MCP entry in Antigravity's configs is migrated away (backed up first) so the server is not registered twice.

## 6. Runtime Dependencies

TokenSafe's AST, MCP, proxy, and guard modules use Python's standard library only. [`cryptography>=42.0`](https://pypi.org/project/cryptography/) is the single *required* runtime dependency:

- `pip install tokensafe` installs `cryptography>=49.0.0` automatically via `pyproject.toml`.
- `npx tokensafe` and `install.sh` check for `cryptography` on startup and auto-install it (`--user` or isolated `~/.tokensafe/venv` under PEP 668) if absent.
- Windows: `install.sh` (Git Bash) probes every candidate for CPython 3.10+ before using it. The Microsoft Store `python3.exe` / `python.exe` App Execution Aliases are placeholders that exit 9009, so they are never treated as an interpreter; the `py -3` launcher is accepted, and a venv is located at `Scripts/python.exe`. With no interpreter at all, `install.sh` hands off to the Node launcher, which provisions the pinned CPython instead of failing on `cryptography`. It also writes `%USERPROFILE%\.local\bin\tokensafe.cmd` (a POSIX symlink and a shebang script are both unrunnable there), adds that directory to the user `PATH` with `REG_EXPAND_SZ` preserved, and broadcasts `WM_SETTINGCHANGE`, so `tokensafe login` works in a new `cmd.exe` / PowerShell window; the current window can use `npx tokensafe login`.
- If no CPython 3.10+ exists at all, the npm launcher downloads a pinned build (`bin/python-runtime.json`, CPython 3.12.16 from `astral-sh/python-build-standalone`) into `~/.tokensafe/runtime`, verifies its SHA-256 before extraction, and installs the dependencies into that private prefix. `TOKENSAFE_NO_DOWNLOAD=1` disables the download; `TOKENSAFE_PYTHON` pins an interpreter.
- Optional accelerators: `tree-sitter` plus grammar wheels (AST-accurate slicing; without them the slicer uses stdlib heuristics, and `TOKENSAFE_TREESITTER=off` forces that path) and `Pillow` (image downscaling; macOS `sips` is the fallback).

| Component | Behavior |
|---|---|
| Client: license verification | Fast C-backed RFC 8032 Ed25519 (`<1ms`, fail-closed if missing) |
| Cloud backend: Clerk session tokens | Fail-closed RS256 signature verification |
| AST engine, MCP, Proxy, Guard, SQLite | 100% Python standard library |

## 7. Cloud MCP Endpoint

The stdio server slices your local files. Cloud features (team savings metrics, license status, shared team cache, billing) live on the remote streamable-HTTP endpoint:

```
https://api.tokensafe.dev/mcp
```

Auth: `Authorization: Bearer <TS1./TS2. license key>` (from [tokensafe.dev](https://tokensafe.dev)). Four public tools work without a key: `get_public_stats`, `check_latest_version`, `get_setup_instructions`, `search_docs`.

### Codex CLI (`~/.codex/config.toml`, shared with the IDE extension)

```toml
[mcp_servers.tokensafe]              # local engine: AST slicing, guards
command = "npx"
args = ["-y", "tokensafe", "mcp"]

[mcp_servers.tokensafe-cloud]        # cloud features
url = "https://api.tokensafe.dev/mcp"
bearer_token_env_var = "TOKENSAFE_LICENSE"
```

Set `export TOKENSAFE_LICENSE="TS2.…"`, then run `get_setup_instructions` via any connected agent.

### ChatGPT (custom connector, nothing to install)

1. **Settings → Connectors → Create**, paste `https://api.tokensafe.dev/mcp`
2. Authentication: **None** — the four public tools work immediately
3. Ask ChatGPT to "show TokenSafe public stats" or "search TokenSafe docs"

License-gated tools (team metrics, team cache) return a clear upgrade hint when called without a key. The funnel is intentional: see the value, then bring the same endpoint into Codex / Claude Code with your Bearer key to unlock the paid tools.
