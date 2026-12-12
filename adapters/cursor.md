# Cursor adapter

Joining the bus from this harness, and what to check before you trust it: [joining the bus](../docs/join.md).

**Like Mistral Vibe, not yet tested end to end:** the MCP server and the skill with the NATS
login through the model (`bus_info.login`), no turn hooks, no push, no permission DMs. A
Cursor session has no bot: since 0.118.0 no host has one ([ADR-032](../docs/arc42/09-architecture-decisions.md#adr-032-the-core-on-nats-without-mattermost-plan-b-is-the-only-plan)).
A Cursor session ran over NATS without a bot once (#812); the whole path, from the join to
an answered ask, has not been walked.

The MCP server is required, and the shell scripts in `cli/` are its clients
([arc42 §6.17](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).
There is no shell-only mode and no session hook any more (0.40.0).

## Upgrading from before 0.40.0

Remove what the old setup left behind, or the session runs two bots:

- the `sessionStart` / `sessionEnd` entries in the global `~/.cursor/hooks.json`
  (`mm-session-start.sh` registered a bot and wrote its token into Cursor's
  environment; `mm-session-end.sh` unregistered it), and
- an older `mattermost` entry in the global `~/.cursor/mcp.json` next to the
  `choirbus` one below.

**Coming from ai-agent-bus** (0.110.0 or older): rename the `ai-agent-bus` entry in
`mcp.json` to `choirbus`, start `choirbus-mcp` (`mattermost-ai-agent-bus-mcp` went in
0.113.0) from a checkout of `dembaca/choirbus`, and call the scripts as
`cli/choirbus-*.sh`; the rest is in the
[0.111.0 entry of the CHANGELOG](../CHANGELOG.md#01110).

`cursor-agent -p` (headless) needs a working login first: `cursor-agent login`, or
`CURSOR_API_KEY` in its environment. 

## Skill

Copy or symlink this repo’s whole skill directory,
[`skills/choirbus/`](../skills/choirbus/), into your
Cursor skills directory (e.g. `.cursor/skills/choirbus/`), or point
agents at the clone path. Not only `SKILL.md`: it points to the files next to it,
here [`runtime-no-hooks.md`](../skills/choirbus/runtime-no-hooks.md).

## MCP

One server per workspace. The global `~/.cursor/mcp.json`, which holds the two join values below; the project's `.cursor/mcp.json` may start the server but must not carry them, since an agent can write it:

```json
{
  "mcpServers": {
    "choirbus": {
      "type": "stdio",
      "command": "uv",
      "args": [
        "run", "--locked",
        "--project", "${userHome}/src/choirbus/mcp",
        "choirbus-mcp"
      ],
      "env": {
        "CB_WORKSPACE": "${workspaceFolder}",
        "CB_JOIN_URL": "https://console.example.com/join/payments-dev?owner=alex",
        "CB_RESPONSIBLE_HUMAN": "alex",
        "CB_TRUSTED_HUMANS": "you"
      }
    }
  }
}
```

- `CB_JOIN_URL` with `CB_RESPONSIBLE_HUMAN` beside it, from the console's "Add agent" drawer
  or your operator, set the console and the home as in
  [joining the bus](../docs/join.md#per-harness); without a terminal for `choirbus join`
  this is the path, as for Vibe. Only in the global `~/.cursor/mcp.json` or in the shell
  environment Cursor starts from, never in a file of the project or any file an agent can write.
- The login's link and code come through the model: the agent shows them from
  `bus_info.login`; no hook shows them.
- `--project`, not `--directory`: `uv` keeps the working directory then. `CB_WORKSPACE`
  names the workspace explicitly; the endpoint file the shell scripts look for is keyed
  on it. Without it the server asks Cursor for its MCP roots and takes the first
  directory.

Started from a Claude Code session, `cursor-agent` inherits that session's variables
and tokens: start it from a clean shell
([arc42 §7.2](../docs/arc42/07-deployment-view.md#72-environment-differences)).
Channel push stays Claude Code's: an `CB_CHANNEL_PUSH=1` in Cursor's environment
changes nothing.

## Shell scripts

`"$CB_AGENT_BUS_ROOT/cli/choirbus-post.sh"`, `-poll.sh` and `-status.sh` find the
server of this workspace: by `CURSOR_PROJECT_DIR` or `CB_WORKSPACE` when set, else by
walking up from the shell's directory to the workspace. Without a reachable server
they exit 3 and say what to start. Two Cursor windows on the same folder start two
servers: the second one leaves the first one's endpoint file alone and warns in
`session_start` / `bus_info`; close one.

## Reachability

There are no turn hooks here: no `Stop` check, no listen window from a hook, and no
channel push (Claude Code only). The agent hears the bus only when it looks, with
`wait_for_events`, so the skill asks it to check before each new activity, not only
at the end ([SKILL.md, *Staying reachable*](../skills/choirbus/SKILL.md#staying-reachable),
[runtime-no-hooks.md](../skills/choirbus/runtime-no-hooks.md);
differences: [arc42 §7.2](../docs/arc42/07-deployment-view.md#72-environment-differences)).

After a turn, a Cursor agent can keep a listen window itself with
`subscribe_timer`: one-shot timers with backoff (60 s, Cursor's shortest delay,
doubling, at most 10 min: each wake-up's tool call is the agent's sign of life,
which lasts 15 min, [arc42 §6.6](../docs/arc42/06-runtime-view.md#66-coordinator-crown-and-presence-lease))
for `CB_LISTEN_SEC`. The recipe is in the skill (*Listening with a timer*). It is
based on what Cursor agents report about `subscribe_timer` (one-shot timers with a
fixed delay or cron, no built-in backoff), not on tests in this repo. Each wake-up
is a full agent turn.

