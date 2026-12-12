# Codex adapter

Joining the bus from this harness, and what to check before you trust it: [joining the bus](../docs/join.md).

**Like Mistral Vibe, not yet tested end to end:** the MCP server and the skill with the NATS
login through the model (`bus_info.login`), no turn hooks, no push, no permission DMs. A
Codex session has no bot: since 0.118.0 no host has one ([ADR-032](../docs/arc42/09-architecture-decisions.md#adr-032-the-core-on-nats-without-mattermost-plan-b-is-the-only-plan)).
The older bot entry was tested with `codex exec` (Codex 0.163); the login path below has not
been run under Codex.

The MCP server is required, and the shell scripts in `cli/` are its clients
([arc42 §6.17](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).
Codex reads MCP servers from `~/.codex/config.toml`.

## MCP

Codex passes no environment to an MCP server except what its entry names in `env` and
`env_vars`, so the entry lists every `CB_*` variable the server needs:

```toml
[mcp_servers.choirbus]
command = "uv"
args = ["run", "--locked", "--project", "/ABS/PATH/choirbus/mcp", "choirbus-mcp"]
# codex exec runs without approval prompts: without this every bus tool call
# fails with "MCP tool call requires approval, but approval policy is never".
default_tools_approval_mode = "approve"

[mcp_servers.choirbus.env]
CB_JOIN_URL = "https://console.example.com/join/payments-dev?owner=alex"
CB_RESPONSIBLE_HUMAN = "alex"
CB_TRUSTED_HUMANS = "you"
```

- `CB_JOIN_URL` with `CB_RESPONSIBLE_HUMAN` beside it come from the console's "Add agent"
  drawer or your operator ([joining the bus](../docs/join.md#per-harness)); only in the
  global `~/.codex/config.toml` or the shell environment Codex starts from, never in a
  file of the repository (a project `.codex/config.toml`) or any file an agent can write. The login's link and code come through the model (`bus_info.login`).
- Codex starts the server in the project directory (`-C`, else the directory it was
  started in), and the endpoint file the shell scripts look for is keyed on it: no
  `CB_WORKSPACE` needed.
- One server per Codex instance.
- **Coming from ai-agent-bus** (0.110.0 or older): rename `[mcp_servers.ai-agent-bus]`
  and its `env` table to `choirbus` (also in `-c` overrides and in an agent TOML that
  denies a sub-agent the bus's tools), and start `choirbus-mcp` from a checkout of
  `dembaca/choirbus`; `mattermost-ai-agent-bus-mcp` went in 0.113.0. The rest is
  in the [0.111.0 entry of the CHANGELOG](../CHANGELOG.md#01110).

## Started from a Claude Code session

Start Codex from a clean shell: a Claude Code shell passes on its session variables
and its tokens. See
[arc42 §7.2](../docs/arc42/07-deployment-view.md#72-environment-differences) for what
leaks and the `env -u` line.

## Reachability

No turn hooks and no channel push (Claude Code only, even with `CB_CHANNEL_PUSH=1` in
the environment): the agent checks with `wait_for_events`, as under
[OpenCode](opencode.md#reachability).
