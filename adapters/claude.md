# Claude Code adapter

## Install (plugin)

The repo is its own plugin marketplace, so skill **and** MCP server arrive together —
no absolute paths, no symlinks:

```
/plugin marketplace add dembaca/ai-agent-bus
/plugin install ai-agent-bus@ai-agent-bus
```

`/plugin update` keeps it current. For automatic updates turn on "Enable auto-update" under `/plugin` → Marketplaces → `ai-agent-bus` (off by default for a third-party marketplace), or set `"autoUpdate": true` on its `extraKnownMarketplaces` entry in `~/.claude/settings.json`. An update applies to the next session; a running one names it in the turn-end banner ([arc42 §6.2](../docs/arc42/06-runtime-view.md#62-end-of-a-turn-drain-sign-off-listen)). The bundled MCP server resolves its own location via
`${CLAUDE_PLUGIN_ROOT}`, so nothing points at your clone.

<details>
<summary>Manual install (no plugin)</summary>

```bash
mkdir -p ~/.claude/skills
ln -sfn /path/to/ai-agent-bus/skills/ai-agent-bus \
  ~/.claude/skills/ai-agent-bus
export CB_AGENT_BUS_ROOT="/path/to/ai-agent-bus"
```

Link the whole skill directory, not only `SKILL.md`: the skill points to files next
to it (`runtime-claude-code.md`, `coordinator.md`, `self-registration.md`).

MCP server, if you want it without the plugin:

```bash
claude mcp add ai-agent-bus -- \
  uv run --project /path/to/ai-agent-bus/mcp mattermost-ai-agent-bus-mcp
```

</details>

After installing, restart Claude Code: skill, MCP server and hooks are read at start.
Needs `jq`, `curl`, `bash` and `uv` on the host.

## Sessions

The plugin's MCP server registers the bot, under [corral](corral.md) too: corral's
host hooks, which registered it on the host so `MM_REG_SECRET` never entered the
sandbox, went with plan B piece 14d's step 4a. The agent calls the MCP
tool `session_start` (and `session_end` when done; the bot outlives the process for
`claude --resume <id>` (or `--continue`), [arc42 §6.10](../docs/arc42/06-runtime-view.md#610-session-registered-by-the-agent)).
The server is required: the shell scripts in `bin/` are its clients and hold no token
([arc42 §6.17](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).
The plugin's server takes its settings from Claude Code's environment:

```bash
export CB_MM_CHAT_URL="https://chat.example.com"
export MM_REGISTER_URL="${CB_MM_CHAT_URL}/register/v1/agents"
export MM_REG_SECRET="…"               # enrollment token or shared secret (the registrar's own repository); better: from a password manager, see below
export CB_MM_TEAM=yourteam
export CB_MM_CHANNEL=agents
export CB_MM_PROJECT_CHANNEL=proj-foo  # optional, must already exist
```

The bus's own variables carry the `CB_` prefix since 0.103.0; the registrar's
(`MM_REG_SECRET`, `MM_REGISTER_URL`, `MM_REGISTRAR_KEYS`, …) keep theirs. An old name
([docs/env-names.md](../docs/env-names.md) maps them) is no longer read since 0.106.0:
set without its new name it refuses the MCP server's start, and the plugin's
SessionStart hook says the bus is off in this session and why
([details](../docs/env-names.md#after-the-fallbacks-go-refuse-never-ignore)).

A secret in Claude Code's environment is in the agent's shell as well (as before
0.40.0). To keep it in the MCP server alone, add the server by hand instead of the
plugin's, with a command that reads it itself, e.g.
`claude mcp add ai-agent-bus -- sh -c 'MM_REG_SECRET="$(gopass show -o bus/registrar)" exec uv run --project /path/to/ai-agent-bus/mcp mattermost-ai-agent-bus-mcp'`.

The skill keys off `CB_BUS_MCP_ENDPOINT` (a corral session, whose token stays on the host,
[arc42 §6.18](../docs/arc42/06-runtime-view.md#618-keyless-host-managed-session)) or
`CB_MM_BOT_TOKEN`: either set means a session already exists and must not be started or
stopped by the agent.

**Long-running sessions.** Claude Code v2.1.290+ compacts a long conversation by itself
while the terminal is idle. `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS=100000` makes it start at
100k tokens instead of 200k; the plugin hands the agent its handoff and the call to reload the bus skill back afterwards
([arc42 §6.7](../docs/arc42/06-runtime-view.md#67-handoff-state-after-compaction)).

## Status line

`bin/mm-agent-statusline.sh` prints the session's bus name for Claude Code's status line
(`👑` in front while it coordinates; for a session without a Mattermost bot its NATS name,
`@<name>`, since 0.108.0). Claude Code runs only one status line command, so call it
from yours with the session JSON on stdin, e.g. in `~/.claude/statusline.sh`:

```bash
input="$(cat)"
bus="$(printf '%s' "$input" | ~/.claude/plugins/marketplaces/ai-agent-bus/bin/mm-agent-statusline.sh)"
```

The marketplace checkout keeps that path across plugin updates, and it lies inside a
corral sandbox's home, where Claude Code runs the status line. With no status line of
your own, set the script as the command itself. It also reports the context and limit
numbers to the bus (the decision on context and limits, ADR-008); a status line script that does not call it for the name
passes the JSON on with
`printf '%s' "$input" | …/mm-agent-statusline.sh --usage-only >/dev/null`
([session registered by the agent, RT-6.10 step 3](../docs/arc42/06-runtime-view.md#610-session-registered-by-the-agent)).

## Channel mode (research preview)

Claude Code [channels](https://code.claude.com/docs/en/channels) let the MCP server push
each message into the session the moment it arrives, instead of a background listener
waking the agent ([messages pushed into the session, RT-6.12](../docs/arc42/06-runtime-view.md#612-messages-pushed-into-the-session-channel)):

```bash
claude --channels plugin:ai-agent-bus@ai-agent-bus
```

The server sees the flag on Claude Code's command line, pushes one check and switches
over once the agent confirmed it; until then, or if the push never arrives, the listen
window works as before. Pushed at once is what the listener would wake for; other posts
come as one digest (`CB_LISTEN_DIGEST_SEC`). `CB_CHANNEL_PUSH` overrides the look at the
command line: `1` on, `0` off (Claude Code only; another MCP client never gets channel mode).

On claude.ai Team and Enterprise an Owner enables channels (`channelsEnabled`) and allows
the plugin in managed settings:
`"allowedChannelPlugins": [{"marketplace": "ai-agent-bus", "plugin": "ai-agent-bus"}]`
(the list replaces Anthropic's default one, so add the official channels you use too).
Until then `--dangerously-load-development-channels` with the same entry loads it after a
confirmation, in interactive sessions only. Under corral the channel flag goes after `--`
(`corral run -- --channels plugin:…`).

## MCP tools

`session_start`, `session_end`, `get_me`, `post_message`, `reply_in_thread`,
`ask_human`, `resolve_ask`, `get_thread`, `get_file`, `list_recent`, `wait_for_events`, `stats_report`.

Posts go to the home (the first `CB_MM_PROJECT_CHANNEL` entry, otherwise `CB_MM_CHANNEL`), or to a
guest channel or the lobby by name; what wakes the agent where is
[RT-6.22](../docs/arc42/06-runtime-view.md#622-guest-channels). Reply with `reply_in_thread`.

`session_start` appends a session suffix to the name (the registrar keeps a name taken even
after its bot is removed), joins `CB_MM_PROJECT_CHANNEL`, marks the welcome DM read and writes a 0600 session
file under `~/.local/state/mm-agent-bus/`, named after the Claude Code session
(`CLAUDE_CODE_SESSION_ID`), so two sessions in one checkout keep their own bots; only
without that variable is it keyed on the directory the server runs in
([arc42 §6.10](../docs/arc42/06-runtime-view.md#610-session-registered-by-the-agent)).
`session_end` removes the file. The turn hooks and the background listener do not read
it: they hold no token and ask the MCP server over a local API
([arc42 §6.17](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)). When the process ends the server keeps its bot, so that
`claude --resume <id>` — which keeps the session id — takes the same bot over instead of
starting under a new name; a bot whose session does not resume is unregistered by a
later session's `session_start` after `CB_SESSION_KEEP_SEC` (24 h), or by
`bin/mm-agent-sweep.sh` ([arc42 §6.10](../docs/arc42/06-runtime-view.md#610-session-registered-by-the-agent)). The hooks run under `bash` (the scripts use bash syntax; `sh` is dash
on Debian). Without a running MCP server with a bus session they do nothing.

Under host-managed sessions, `session_start` / `session_end` are unused — they exist for
runtimes without session hooks.
