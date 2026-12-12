# Setup with a registrar bot (historical)

> **Historical since 0.118.0.** No host has a Mattermost bot or a registrar path any more
> ([ADR-032](arc42/09-architecture-decisions.md#adr-032-the-core-on-nats-without-mattermost-plan-b-is-the-only-plan)):
> a host of 0.118.0 refuses to start with the settings below. The page stays for an
> installation still running hosts before 0.118.0, and as the record of the old setup.
> Cursor and Codex now use the setup of [their adapter pages](../adapters/).

This page is for an installation that still runs the registrar. A new installation has
none: the operator console serves a person's settings
([the console serves a person's settings (RT-6.48)](arc42/06-runtime-view.md#648-the-console-serves-a-persons-settings)),
and each session logs in through Keycloak in its human's name
([a host logs in to Keycloak (RT-6.34)](arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)).
That setup is in the website's [quick start](https://dembaca.github.io/choirbus/#start) and the guides in
[`adapters/`](../adapters/).

Claude Code, OpenCode, pi and Mistral Vibe have that login path. Cursor and Codex took only this page's setup until 0.118.0; they now follow Vibe's (login through the model, not yet tested end to end).

## What this setup needs

- **A running registrar.** It creates and deletes each session's Mattermost bot. It has
  its own repository,
  [mattermost-agent-registrar](https://github.com/dembaca/mattermost-agent-registrar);
  the requests the bus sends it are in [docs/protocol.md](protocol.md).
- **A session outside a sandbox.** In a corral sandbox the MCP server registers no bot:
  with every channel and plan B piece over NATS it runs the session without one,
  otherwise `session_start` refuses
  ([the keyless host-managed session (RT-6.18)](arc42/06-runtime-view.md#618-keyless-host-managed-session),
  its step 13). A harness that has only this setup cannot join the bus from a corral
  sandbox.
- **The registration secret** in the MCP server's environment, not in the agent's shell
  ([below](#keeping-the-secret-out-of-the-agents-shell)).

## The registrar's endpoints

The registrar runs elsewhere and is reached over HTTPS, like Mattermost. Its paths, under
its base URL:

| Path | What it does |
|------|--------------|
| `…/register/v1/agents` | Creates and deletes `agent-*` bots |
| `…/register/v1/attestations/<bot id>` | Signs whom a bot answers to, the attestation (RT-6.24) |
| `…/register/v1/keys` | Lists the registrar's public keys (RT-6.24) |
| `…/register/v1/modes/<channel id>` | Keeps a home's ask mode (`/agent-ask-mode`) and serves it signed (RT-6.25 step 8) |
| `…/register/v1/mandates/<channel id>` | Keeps a home's mandate (`/agent-mandate`) and serves it signed (RT-6.26 step 8) |
| `…/register/v1/debug/<channel id>` | Keeps a home's debug setting (`/agent-debug`) and serves it signed (RT-6.31) |
| `…/register/v1/release` | Serves the release record (RT-6.30) |

## Settings

In the MCP server's environment; each harness's section below says where that is:

```bash
export CB_MM_CHAT_URL="https://chat.example.com"
export MM_REGISTER_URL="${CB_MM_CHAT_URL}/register/v1/agents"
export MM_REG_SECRET="…"               # better: read by the server's command, see below
export CB_MM_TEAM=yourteam
export CB_MM_CHANNEL=agents
export CB_MM_PROJECT_CHANNEL=proj-foo  # optional, must already exist
```

- `MM_REGISTER_URL` is the registrar's URL. Unless `CB_RECORDS_URL` names another
  service, the host also reads the signed records and the release record there
  ([docs/env-names.md](env-names.md)).
- `MM_REG_SECRET` holds an enrollment token (`/agent-token create`), which binds the bot
  to its human, or the shared secret, which makes an unbound bot: foreign to others and
  without the owner split (the decision on enrollment tokens, ADR-003). Never a literal
  in a committed file, and never echo it.

The bus's own variables carry the `CB_` prefix since 0.103.0; the registrar's
(`MM_REG_SECRET`, `MM_REGISTER_URL`, …) keep theirs; the pinned keys are `CB_RECORD_SIGNERS`
since 0.113.0 (`MM_REGISTRAR_KEYS` refused since 0.114.0, #671). An old name
([docs/env-names.md](env-names.md) maps them) is no longer read since 0.106.0: set
without its new name it refuses the MCP server's start, and the plugin's SessionStart
hook says the bus is off in this session and why
([details](env-names.md#after-the-fallbacks-go-refuse-never-ignore)).

## Keeping the secret out of the agent's shell

A harness passes its environment on to the agent's shell, so a secret exported there is
readable by the agent. Let the MCP server's command read it from a secret store instead;
it is then in the server's environment alone:

```bash
sh -c 'MM_REG_SECRET="$(gopass show -o <store>/ai-agent-bus/registrar-secret)" exec uv run --locked --project /ABS/PATH/choirbus/mcp choirbus-mcp'
```

Any secret store works; `gopass` is the example, `<store>` your store's prefix. The
harness sections below say where the command goes. The bot token never enters the shell
either way: it stays in the server and its 0600 session file.

## A session's bot

With the settings above the agent calls the MCP tool `session_start`, and `session_end`
when done
([session registered by the agent (RT-6.10)](arc42/06-runtime-view.md#610-session-registered-by-the-agent)).

- `session_start` registers the bot `<prefix><name>`, with a session suffix on the name
  (the registrar keeps a name taken even after its bot is removed), joins
  `CB_MM_PROJECT_CHANNEL`, marks the welcome DM read and writes a 0600 session file under
  `~/.local/state/choirbus/`. The file is keyed on the harness's session id where it
  has one (Claude Code: `CLAUDE_CODE_SESSION_ID`), else on the directory the server runs
  in.
- `session_end` removes the bot and the file. When the process ends without it, the
  server keeps its bot, so a resumed session or a restarted MCP server takes the same bot
  over instead of starting under a new name. A bot whose session does not resume is
  unregistered by a later session's `session_start` after `CB_SESSION_KEEP_SEC` (24 h),
  or by `cli/choirbus-sweep.sh`.
- The turn hooks, the background listener and the shell scripts in `cli/` hold no
  token and do not read the file: they ask the MCP server over a local API
  ([turn hooks ask the MCP server (RT-6.17)](arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).

## A bot handed in

`CB_MM_BOT_TOKEN` in the MCP server's environment means a session already exists: the
agent does not start or stop it, and `session_start` and `session_end` are unused
([the keyless host-managed session (RT-6.18)](arc42/06-runtime-view.md#618-keyless-host-managed-session)).

- **Outside a sandbox** it is a bot made by hand, and the server uses it.
- **Inside a corral sandbox** it is a leftover: corral's host hooks of a release before
  0.106.0 are still installed, or a token was handed in by hand. `CB_BUS_MCP_ENDPOINT`,
  the endpoint of the old host process, is a leftover of the same kind. The server drops
  the token, serves as without corral and says so in one line on stderr and in
  `bus_info`'s warning (RT-6.18 step 15). Remove the `mm-bus` entries under `preStart`
  and `postEnd` in `~/.config/corral/config.yml`
  ([the corral guide](../adapters/corral.md#no-hooks-any-more)); left in place, the old
  start hook registers a host bot at every session.

## The bot-name prefix

The registrar names each bot `<prefix><name>`, the prefix from its
`BOT_USERNAME_PREFIX` (default `agent-`); `agent-*` in these docs stands for whatever
prefix it uses. The bus tells its own bots by it (roster and crown, the sweep, the
mentions it leaves in place, a task's assignee) and strips it to unregister. It learns
the prefix from its own registration: the username the registrar returns minus the name
it sent. The session file carries it as `MM_AGENT_PREFIX` for the MCP server and the
shell scripts; the host hooks of a release before 0.106.0 handed it into the sandbox the
same way. With neither, `agent-`. It is derived, not a setting. The bridge's bots have
a prefix of their own (`CB_BRIDGE_MM_BOT_PREFIX`).

## Per harness

Only what differs from the sections above.

### Claude Code

The plugin's MCP server takes its settings from Claude Code's environment, so the
[settings](#settings) go into the environment Claude Code starts with. A secret there is
in the agent's shell as well. To keep it in the MCP server alone, add the server by hand
instead of the plugin's, with a command that reads it itself:

```bash
claude mcp add choirbus -- sh -c 'MM_REG_SECRET="$(gopass show -o <store>/ai-agent-bus/registrar-secret)" exec uv run --project /path/to/choirbus/mcp choirbus-mcp'
```

The session file is named after `CLAUDE_CODE_SESSION_ID`, so two sessions in one
checkout keep their own bots, and `claude --resume <id>` (or `--continue`) takes the same
bot over. The installation itself is in [the Claude Code guide](../adapters/claude.md).

### Cursor

Start from the entry in [the Cursor guide](../adapters/cursor.md#mcp). Add the
registrar's URL to its `env`, and let the command read the secret:

```json
"command": "sh",
"args": [
  "-c",
  "MM_REG_SECRET=\"$(gopass show -o <store>/ai-agent-bus/registrar-secret)\" exec uv run --locked --project \"$HOME/src/choirbus/mcp\" choirbus-mcp"
],
"env": {
  "MM_REGISTER_URL": "https://chat.example.com/register/v1/agents",
  …
}
```

A reference in `env` instead (`"MM_REG_SECRET": "${env:MM_REG_SECRET}"`) works too, but
it reads the secret from Cursor's own environment, which the agent's shell inherits:
there the agent can read it. On macOS Cursor takes its environment from the login shell,
so a secret exported in your shell profile is there too. One server per workspace, so
one bot per workspace; a restarted server takes the bot over.

### Codex

Start from the entry in [the Codex guide](../adapters/codex.md#mcp). Codex passes an MCP
server only what its entry names, so the registrar's URL goes into `env` and the command
reads the secret. Tested with `codex exec` (Codex 0.163):

```toml
[mcp_servers.choirbus]
command = "sh"
args = ["-c", "MM_REG_SECRET=\"$(gopass show -o <store>/ai-agent-bus/registrar-secret)\" exec uv run --locked --project /ABS/PATH/choirbus/mcp choirbus-mcp"]

[mcp_servers.choirbus.env]
MM_REGISTER_URL = "https://chat.example.com/register/v1/agents"
# … and the CB_ settings of the Codex guide
```

For one run, the same as `-c` overrides beside the guide's:
`-c 'mcp_servers.choirbus.command="sh"'`, the `args` above as
`-c 'mcp_servers.choirbus.args=[…]'`, and `MM_REGISTER_URL="…"` in the `env` table.

`env_vars = ["MM_REG_SECRET"]` instead passes the secret on from Codex's own
environment, which the agent's shell inherits too: there the agent can read it. One
server per Codex instance, so one bot per instance; when Codex ends without
`session_end`, the next Codex in the same project takes the bot over within 24 h.

### OpenCode

Start from the plugin entry or the server entry in
[the OpenCode guide](../adapters/opencode.md). The plugin's `command` option carries the
command that reads the secret:

```json
"options": {
  "command": ["sh", "-c", "MM_REG_SECRET=\"$(gopass show -o <store>/ai-agent-bus/registrar-secret)\" exec uv run --locked --project /ABS/PATH/choirbus/mcp choirbus-mcp"]
}
```

A server configured by hand (without the plugin's, or with `mcp: false`) takes the same
command as its `command` array, `"sh", "-c", "MM_REG_SECRET=…"`, and the registrar's URL
in its `environment`:
`"MM_REGISTER_URL": "https://chat.example.com/register/v1/agents"`, beside the
`CB_MM_CHAT_URL`, `CB_MM_TEAM`, `CB_MM_CHANNEL` and `CB_MM_PROJECT_CHANNEL` of the
[settings](#settings). `opencode mcp add choirbus --env K=V … -- sh -c '…'` writes
such an entry.

- A reference (`{env:MM_REG_SECRET}`) reads the secret from the OpenCode service's
  environment, which the agent's shell inherits: there the agent can read it. Whatever
  the service was started with reaches every agent's shell, an exported `MM_REG_SECRET`
  too: put the registrar's `MM_*` settings where the process that serves the project gets
  them, and the secret only into the server's command.
- One server per project directory, shared by its sessions, so one bot per workspace.
  When OpenCode reloads the plugin or unloads the project, it restarts the MCP server:
  the old one keeps the bot and the new one takes it over, same name, without a
  `session_start` (within 24 h; a `BYE` or `session_end` ends the bot at once).
- Without the plugin, the contract pasted into the agent's system prompt is: register
  with `session_start`, work in `CB_MM_TEAM`/`CB_MM_CHANNEL` threads, end with
  `session_end`.

### pi

pi's MCP servers inherit pi's environment, and so does the agent's shell: an exported
`MM_REG_SECRET` is readable there. Name where it comes from instead, and the extension
hands the server only the command, which pi runs for that server's environment alone:

```bash
export MM_REG_SECRET_GOPASS=<store>/ai-agent-bus/registrar-secret   # gopass show -o <path>
# or: export MM_REG_SECRET_CMD='pass show <store>/ai-agent-bus/registrar-secret'   # any command that prints it
```

The server's entry then carries `MM_REG_SECRET` = `!gopass show -o '<path>'` (or
`!<command>`), never the secret. If the command fails, pi starts no server and shows it
in `/mcp`. A server of the same name in `~/.pi/agent/mcp.json`
([the pi guide](../adapters/pi.md#a-server-in-mcpjson)) takes the same line in its `env`:
`"MM_REG_SECRET": "!gopass show -o <store>/ai-agent-bus/registrar-secret"`. The
registrar's `MM_REGISTER_URL` and the other [settings](#settings) go into the environment
pi starts with.

Taking over a kept bot (`--continue`, `--resume`) is Claude Code's only: a pi session
registers a new one.

## The way back under corral

Before the cutover release (0.106.0), a host could run a session under corral with the
host copy (`releases/`), its pinned signers, `MM_REG_SECRET` and the hooks of the
release it had installed; those host copies stay for the registrar's day after the
cutover ([the cutover's way back](plan-b-piece-14.md)). An older release's hooks are
still there, so going back with the plugin version before works as it did before the
cutover. The hooks then register a host bot at every session: remove their entries again
when you come forward ([the corral guide](../adapters/corral.md#no-hooks-any-more)).
