# Mistral Vibe CLI in a container (spike, issue #532)

Vibe has no sandbox and corral does not support it, so the spike runs Vibe in a
container: Vibe 3.2.0 (pinned, newest release at least a week old on 2026-12-03),
Python 3.12, `uv`, and the bus's MCP server from this checkout.

## The owner's one-time login

```bash
dev/vibe/run.sh login      # builds the image on first use, runs `vibe --setup`
```

The login lands in the Docker volume `vibe-532-home` (Vibe's `~/.vibe`), so it
survives the container. No agent sees it. Remove it with `docker volume rm vibe-532-home`.

## How the spike agent works

1. Stack up: `cd dev/compose && ./seed.sh --up` (its README).
2. `dev/vibe/run.sh shell`: the repo is at `/repo` read-only, the volume holds the login,
   and the entry script forwards the stack's ports (8065, 8081, 4222, 8090) from the
   container's own `127.0.0.1` to the host, because the stack's tokens name the issuer
   `http://127.0.0.1:8081/realms/bus`. It writes the block `bus-spike-532` into
   `~/.vibe/config.toml` (`[[mcp_servers]]` stdio, the plugin's own command, the
   environment of `dev/compose/opencode-469.sh`; source `mcp-server.toml`) and links
   `/repo/skills/ai-agent-bus` into `~/.vibe/skills`.
3. In it: `vibe` (interactive) or `vibe -p "..."`. The MCP tools are named `bus_<tool>`.
   To try the plugin as Vibe loads it, use `/plugins` in the TUI on `/repo`
   (`.claude-plugin/plugin.json`).
4. The bus login of the MCP server is a Keycloak device login: approve it as alice with
   `dev/compose/approve.py <link> alice --code <code>` on the host (the container has no
   secret), with the link and the code the server shows.

## Runs without a terminal (agents)

`dev/vibe/run.sh cmd <command>` is `shell` without `-t`, for one command; `VIBE_NAME` names
the container so a second shell can `docker exec` into it. The two probes of the spike:

- `run.sh cmd bash /repo/dev/vibe/probe-hooks.sh`: Vibe's own hooks in a scratch project
  (`session_start`, `pre_agent`, `post_agent` with one `deny`, `session_end`), one `-p` run.
  `PROBE_PROMPT`, `PROBE_REASON` and `PROBE_AGENTS` (an `AGENTS.md`) vary the run.
- `VIBE_NAME=vibe-probe run.sh cmd bash /repo/dev/vibe/probe-mcp.sh`: the bus tools under `-p`,
  then `--resume` of that session. While run one waits, approve the server's device login from
  the host: `docker exec vibe-probe cat /tmp/link /tmp/code`, then
  `dev/compose/approve.py <link> alice --code <code>`.

Both read nothing from `~/.vibe` and stop at `--max-turns`/`--max-price`. The answers are on
#532.

## Open questions to settle (from #532)

1. Do hooks need `enable_experimental_hooks`?
2. Does the Claude Code plugin load as it is: MCP server, `SKILL.md`, which hooks run?
   (Source reading: Vibe runs only hooks written for Vibe, skipping a Claude Code plugin's.)
3. Do MCP tools work under `-p`, and does `--resume SESSION_ID` keep the server's session?
4. Can a `post_agent` deny loop do the turn-end drain and the idle sign-off?
