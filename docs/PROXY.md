# Proxy layer: what it does, and which agents it can reach

TokenSafe has two layers. Knowing which one you are reading about saves a lot of
debugging: an agent can have every TokenSafe tool and still send its LLM traffic
somewhere TokenSafe never sees.

| Layer | What it covers | How it reaches the agent |
|---|---|---|
| **MCP + hooks + rules** | the `tokensafe:` tools, lifecycle hooks, global rules, skills | MCP server entry in the host's config; no network path involved |
| **Proxy** (`127.0.0.1:8765`) | tool-result ledger, catalog and aged-thinking folds, OUMV read advisory, opt-in ingress staging, effort clamp, epoch governor, cold-tool pruning, cache normalisation, model routing, architecture banner, OUMV brief, anti-stuck guard (Team Memory) | the agent's model base URL (or provider entry) points at the proxy |

Everything below is about the second layer.

The proxy sends your prompts to the model as you wrote them. With
`TOKENSAFE_PROXY_PROMPT_STAGING=1` a prompt over `TOKENSAFE_INGRESS_THRESHOLD`
tokens is replaced by a section index and a handle, and the agent fetches the
exact text when it needs it.

## Commands

```bash
tokensafe proxy on          # install the keep-alive daemon and wire every agent it safely can
tokensafe proxy status      # health, wired agents, model routes, last proxied request,
                            # and the ZCode profiles seen going straight to the provider
tokensafe proxy off         # remove every wiring it added and restore the previous values
tokensafe proxy route add --model <id> --upstream <base url>
tokensafe proxy route list
tokensafe proxy route remove --model <id>
```

`on` writes an agent's config only after `/health` answers, so a proxy that is not
running never leaves an agent pointing at a dead port. Every change is backed up,
and `off` restores the previous value rather than deleting the setting.
`install` and `update` run the same assertion; `TOKENSAFE_PROXY_DISABLED=1` skips it.

## Per agent

### Claude Code — automatic

`~/.claude/settings.json` gets `env.ANTHROPIC_BASE_URL = http://127.0.0.1:8765`.
The proxy accepts the native Anthropic `/v1/messages` shape, so nothing else
changes. `proxy off` restores the previous value (or removes the key).

### ZCode — automatic

ZCode keeps model providers in `~/.zcode/v2/config.json` and its own custom
providers (encrypted keys) in `~/.zcode/v2/provider_config.json`. `on`:

- clones **every enabled** provider as `<key>-tokensafe` with `baseURL` pointing
  at the proxy and disables the originals, so whichever profile you switch to
  still goes through `127.0.0.1:8765`;
- registers a **model route** for each custom provider that names its upstream
  (`personalModelIds` or `modelOrder` + `api.baseUrl`), because an encrypted key
  cannot be fingerprinted and therefore cannot be cloned;
- leaves every **account plan** (Start Plan, Individual/Team Coding Plan) direct.
  A plan is an `account:*` provider the app declares in its own registry, and
  its gateway serves only the official ZCode client: pointed at the proxy,
  every plan turn is refused with `405 Unsupported client`. 5.17.3 overlaid
  the plans' rules; `on`, `install` and `update` take that overlay out and
  write none;
- reports providers it cannot route instead of guessing: no base URL, no models,
  or a base URL that already points at the proxy (that one still needs a route to
  the real upstream — see below).

Restart the ZCode app afterwards. `proxy off` removes the clones, takes out any
plan overlay 5.17.3 left, and re-enables the originals.

### Codex CLI — automatic

Codex accepts only the Responses wire format now (`wire_api = "responses"`), and
the proxy speaks it (`POST /v1/responses`, translated onto the same optimization
pipeline). `on` adds a labelled block to `~/.codex/config.toml`:

```toml
# --- TokenSafe proxy (managed) ---
[model_providers.tokensafe]
name = "TokenSafe proxy"
base_url = "http://127.0.0.1:8765/v1"
env_key = "OPENAI_API_KEY"
wire_api = "responses"
# --- end TokenSafe proxy ---
```

plus `model_provider = "tokensafe"` at the top level, and a model route for the
`model` named in the same file (to the provider that was selected before, or to
OpenAI when Codex was on its default). Codex sends `OPENAI_API_KEY`; the proxy
forwards your key and never stores it. `proxy off` removes exactly that block and
restores the previous `model_provider`.

### Cursor and Grok Build — automatic while the app is closed

Grok Build is Cursor under a new name: same bundle id, same
`~/Library/Application Support/Cursor` data folder, same MCP file. One wiring
serves both.

- **MCP** (Layer 1) needs nothing new: both read `~/.cursor/mcp.json`, which
  `tokensafe install` already writes. Grok's terminal UI additionally reads
  `~/.grok/config.toml` and compat-loads the same file.
- **Proxy** (Layer 2): Cursor keeps its model override in the Electron state
  store — the `applicationUser` blob in
  `User/globalStorage/state.vscdb` (`openAIBaseUrl` + `useOpenAIKey`), not in
  `settings.json`. `on` writes **only** `openAIBaseUrl`, after copying the file
  to `state.vscdb.tokensafe-backup` and reading the value back to confirm. It
  refuses while the app is running (the app holds the store open and would
  overwrite the change) and falls back to the exact UI step if the store is
  unreadable.

Two limits worth knowing. **The switch is yours**: `useOpenAIKey` decides whether
the app talks to OpenAI with your key at all, and the key itself lives in
safeStorage where a shell cannot write it — so TokenSafe never flips that switch.
Turn on Settings → Models → **Use OpenAI API Key** and paste the key once; until
then the base URL is in place but the app keeps using its bundled models, which
go through Cursor's own backend and cannot be proxied. `proxy off` restores the
previous base URL.

### Cline / Roo Code, Aider — manual

Point the OpenAI-compatible base URL at `http://127.0.0.1:8765/v1`
(`--openai-api-base` for Aider). The proxy accepts `/v1/chat/completions`.

### Windsurf, Copilot, Claude Desktop — Layer 1 only

Subscription authorisation, no base-URL override: TokenSafe's tools, hooks and
rules apply, the proxy does not.

### Antigravity — Layer 1 only

The plugin, hooks and rules install normally, but model traffic goes through your
Google account and no setting in the engine can redirect it. Expect tool-layer
savings, not proxy-layer ones.

### Kimi Code — Layer 1 only

The plugin, hooks, `AGENTS.md` and skills install; there is no base-URL wiring in
the engine. If its CLI accepts a base URL, the model-route mechanism below works
unchanged, but that path is untested.

## Model routes

A host-defined provider (ZCode custom provider, an aggregator, a self-hosted
gateway) can keep its API key encrypted. The model name, unlike the key, travels
in clear text, so it becomes the routing handle:

```bash
tokensafe proxy route add --model deepseek-chat --upstream https://api.deepseek.com/v1
```

The request keeps the client's own key — `x-api-key` / `Authorization` from the
client wins over anything the proxy has configured. A base URL is enough: the
proxy appends the endpoint (`…/v1` → `…/v1/chat/completions`, `…/anthropic` →
`…/v1/messages`). A route whose upstream is the proxy itself is refused, because
it would recurse until the sockets run out.

A wired proxy with no route for a request answers **502** with the model name and
the exact command to add, instead of forwarding another provider's traffic to the
default upstream. `TOKENSAFE_ALLOW_UNROUTED=1` restores the old fallback.

A host that knows its own upstream can also name it per request:
`x-tokensafe-upstream: https://…` (a base URL; the proxy appends the endpoint).
It wins over key and model routes, is ignored when it names the proxy itself or is
not an http(s) URL, and is never forwarded to the upstream. The installer does
not write it: ZCode plans are the case it was built for, and their gateway
refuses the proxy (see above).

## Team Cache: what the proxy shares

A proxied session never called the Team Cache — the only team egress from the
proxy was anonymous telemetry. It now shares exactly one artifact, and only
for a git repository:

| Artifact | Shared | Why |
|---|---|---|
| Architecture banner (`ARCH_INDEX`) | yes | pure function of committed content; holds no prompt, tool result or file body |
| Prompts, folded tool results, briefs, skeletons | no | prompt- and result-bearing text stays local |

The key is repo identity + current commit (`repo:<hash>|ARCH_BANNER_V1|<sha>`),
so a teammate on the same commit gets the same banner and a different commit
is a different key. A cold graph asks the team first instead of crawling on the
request thread; a warm one answers locally and seeds the entry for the rest of
the team. Lookups are bounded at 0.45 s, writes go through the durable outbox,
and every failure degrades to the local banner.

Three gates decide whether it happens at all, and `/api/status` names the one
that closed:

```bash
curl -s localhost:8765/api/status | python3 -m json.tool
```

- `TOKENSAFE_PROXY_TEAM_CACHE=0` — proxy-only kill switch (MCP keeps working);
- consent: `tokensafe consent revoke team-cache` or `TOKENSAFE_TEAM_CLOUD=off`;
- a Team license — `tokensafe team-cloud status` shows the effective state.

The repo-level allow-list in `.tokensafe/team.json` applies unchanged: a repo
that does not share `ARCH_INDEX` publishes nothing, while a team hit still
saves the cold crawl.

## Team Memory: the dead-ends a proxied session can see

`TEAM_MISTAKE` used to be reachable only through MCP and the hooks, so a
session behind the proxy never heard what this repository had already cost
somebody — the same repo taught an agent different lessons depending on how it
reached us. The proxy now injects the same guard the SessionStart hook and MCP
`initialize` send:

```text
[TokenSafe Anti-Stuck Guard: Prior Dead-Ends to Avoid]:
• 3h ago: src/cache.py: rewriting the key broke the warm path
• 2d ago: team: one teammate already tried the same migration
```

Every line carries its age, because the guard is scoped to the repository and
not to the session: a dead-end from another agent's run two days ago is still
this repository's fact, but it has to be legible as history. Entries older than
`TOKENSAFE_MISTAKE_TTL_HOURS` (default 72) are not injected at all.

- **Local dead-ends are always injected.** They are this machine's own ledger
  (`<repo>/.tokensafe/mistakes.jsonl`); sharing consent has nothing to do with
  them.
- **The team half needs the same three gates as the Team Cache** — the proxy
  switch, consent, a Team license — plus the repo binding, the 30-day age limit
  and the signing policy in `.tokensafe/team.json`.
  `TOKENSAFE_PROXY_TEAM_MEMORY=0` keeps the proxy out of it while MCP carries on.
- **The proxy never records a mistake.** Deciding that a failure was a dead end
  takes the agent's own judgement, and the proxy only sees a request stream.
- The block is capped at ~220 tokens, memoized for a minute, and skipped when
  the system prompt already carries its marker, so it does not double up with
  the hook that put it there.

## What "parity with MCP" means here

The goal is that a proxied session is not worse off than an MCP-connected one
**for context saving**. The proxy is not a stand-in for the tool surface, and
three things can never be equal:

| MCP tool | Why the proxy cannot replace it |
|---|---|
| `apply_edits` and the other writers | the proxy rewrites requests, never the repository |
| `expand`, `dict`, `compute`, `run_helper` | the agent calls a tool; the proxy only sees what the model sent |
| `review_gatekeeper`, `session_context(action='budget')` | both answer a question the agent asks, not a request it sends |

What the layers do share is the material an agent needs **before** it acts: the
architecture banner, the OUMV routing brief, the anti-stuck guard from Team
Memory, and the Team Cache lookups behind them. Hooks, MCP `initialize` and the
proxy build those from one source each — same text, same verdict, whichever
path the traffic took.

One piece of OUMV is proxy-only: no host hook sees the *body* of a read result,
so the proxy is the only stage that can tell an agent, immediately after it paid
for a whole file, that OUMV can answer without that read. It appends one
`[TokenSafe OUMV]` line to the trailing tool result — never to an older one, so
the cached prefix is untouched — once per session per workspace, only when the
file's stack has an adapter and OUMV was not already used there
(`TOKENSAFE_PROXY_OUMV_NUDGE=0` disables). It executes nothing: the proxy stays
a pass-through, and a failure in this stage cannot fail a request.

## What the proxy does to a request

- **Folds replay.** A tool result folded once is sent folded, byte for byte, on
  every later turn, so the provider's prompt cache keeps matching. What a fold
  leaves out is archived first, and the fold says how to expand it. Without an
  archive there is no fold.
- **Long history.** At the fold limit (70% of the window, at most 200k tokens) the
  middle turns become a ledger that keeps your own messages as written while the
  budget lasts. After a pause longer than the cache lifetime the prompt has to be
  paid for again anyway, so the same rollover starts from 75% of that limit.
- **Models that bind thinking to the conversation** (Opus, Sonnet and Haiku 5.5 and
  later, Fable and Mythos 5.1 and later) refuse a request whose history changed
  under a thinking block. For them the proxy leaves history alone while thinking is
  present, and a rollover leaves out the thinking written before it.
- **Cache breakpoints.** A `ttl: "1h"` set by the client is kept.
- **Quota autopilot** raises its gear only for a plan you named, a budget you set or
  a limit the provider reported, never for a plan guessed from the provider name.

Two stages are off unless you turn them on, because they can take tools away from
the model: `TOKENSAFE_MICRO_OFFLOAD=1` (a smaller model answers simple turns) and
`TOKENSAFE_WIRE_TOOL_MULTIPLEX=1` (tool schemas behind a catalog).

If an optimization stage fails, the request goes out without it. If the connection
breaks after the answer has started, the stream ends with an error event, so the
client does not take half an answer for a whole one.

## What the proxy writes to disk

`~/.tokensafe/data/proxy_audit.jsonl` gets one line per request: time, session,
model, sizes, what was changed, and hashes of the system prompt and the last user
message. It does not contain their text.

- `TOKENSAFE_PROXY_AUDIT=full` also keeps both texts with secrets masked, so that
  `tokensafe injection-check` can search what was really sent;
- `TOKENSAFE_PROXY_AUDIT=0` turns the log off.

Versions up to 6.0.13 kept the texts by default. Delete `proxy_audit.jsonl*` to
remove what they stored.

## Diagnosing "the proxy is up but nothing reaches it"

`tokensafe proxy status` prints the age of the last proxied request. A live
daemon with a stale log means the agent you are actually using is not pointed at
the proxy: check the Layer 2 column above for that agent, and remember that a
profile switch inside ZCode, or a Cursor restart after wiring, matters.

## Platforms

Three keep-alive backends, one per OS: launchd (macOS), a systemd user unit
(Linux) and a per-user Task Scheduler logon task (Windows). `proxy on` installs
the backend, starts it immediately (a logon task would otherwise wait for the
next logon) and only then wires the agents — never before `/health` answers.

On Windows the task starts `wscript.exe` with a hidden window, which runs
`%USERPROFILE%\.tokensafe\bin\proxy-daemon.cmd`, which appends the proxy's output
to `%USERPROFILE%\.tokensafe\data\proxy.log` — the same file the other two
backends write. No console flashes at logon, and no admin rights are needed.

The task is not a supervisor: it starts the proxy at logon and on `proxy on`. If
the process dies mid-session, `proxy status` shows `Health: ✖` and `proxy on`
starts it again. `proxy off` ends the task, deletes it and removes both launcher
files along with the agent wiring.
