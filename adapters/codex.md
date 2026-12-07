# Codex adapter

**Bot setup only:** this harness has no login path yet; it needs a registrar bot ([legacy page](../docs/legacy-bot-setup.md)). Today that means an installation must still run the registrar for it, and it cannot join the bus from a corral sandbox, where the MCP server registers no bot at all.

The MCP server is required: it holds the bot, and the shell scripts in `cli/` are its
clients ([arc42 §6.17](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).
Codex reads MCP servers from `~/.codex/config.toml`.

## MCP

Codex passes no environment to an MCP server except what its entry names in `env` and
`env_vars`, so the entry lists every `CB_*` variable the server needs; the registrar's two
settings come on top ([legacy page](../docs/legacy-bot-setup.md#codex), with the entry
tested with `codex exec`, Codex 0.163):

```toml
[mcp_servers.choirbus]
command = "uv"
args = ["run", "--locked", "--project", "/ABS/PATH/choirbus/mcp", "choirbus-mcp"]
# codex exec runs without approval prompts: without this every bus tool call
# fails with "MCP tool call requires approval, but approval policy is never".
default_tools_approval_mode = "approve"

[mcp_servers.choirbus.env]
CB_MM_CHAT_URL = "https://chat.example.com"
CB_MM_TEAM = "yourteam"
CB_MM_CHANNEL = "agents"
CB_MM_PROJECT_CHANNEL = "proj-foo"
CB_TRUSTED_HUMANS = "you"
```

The same for one run, as `-c` overrides:

```bash
codex exec -C /path/to/project \
  -c 'mcp_servers.choirbus.command="uv"' \
  -c 'mcp_servers.choirbus.args=["run", "--locked", "--project", "/ABS/PATH/choirbus/mcp", "choirbus-mcp"]' \
  -c 'mcp_servers.choirbus.default_tools_approval_mode="approve"' \
  -c 'mcp_servers.choirbus.env={CB_MM_CHAT_URL="https://chat.example.com", CB_MM_TEAM="yourteam", CB_MM_CHANNEL="agents", CB_MM_PROJECT_CHANNEL="proj-foo", CB_TRUSTED_HUMANS="you"}' \
  "…"
```

- The registrar's URL and secret: as the [legacy page](../docs/legacy-bot-setup.md#codex)
  shows; the secret best read by the server's command, since Codex's own environment
  reaches the agent's shell.
- Codex starts the server in the project directory (`-C`, else the directory it was
  started in), and the endpoint file the shell scripts look for is keyed on it: no
  `CB_WORKSPACE` needed.
- One server per Codex instance, so one bot per instance; what happens to the bot when
  Codex ends: [legacy page](../docs/legacy-bot-setup.md#codex).
- **Coming from ai-agent-bus** (0.110.0 or older): rename `[mcp_servers.ai-agent-bus]`
  and its `env` table to `choirbus` (also in `-c` overrides and in an agent TOML that
  denies a sub-agent the bus's tools), and start `choirbus-mcp` from a checkout of
  `dembaca/choirbus`; `mattermost-ai-agent-bus-mcp` still works until 0.113.0. The rest is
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
