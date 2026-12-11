# Mistral Vibe adapter

Joining the bus from this harness, and what to check before you trust it: [joining the bus](../docs/join.md).

**Basic:** MCP server and skill, the NATS login; no turn hooks, no push, no permission DMs; tested with Vibe 3.2.0. Without hooks or push the agent hears the bus only when it looks, so a post waits until the agent next looks.

Vibe runs the bus's MCP server from a `[[mcp_servers]]` block in its `config.toml` and
reads the skill from its skills directory. Its tools are then named `bus_<tool>`
(`bus_info`, `bus_wait_for_events`, …). Vibe has no sandbox and corral does not run it
yet, so run it in a container ([below](#corral)).

## The `[[mcp_servers]]` block

In `~/.vibe/config.toml`. Vibe 3.2.0 gives an MCP server 10 s to start and 60 s per tool
call unless the block says otherwise, and the Claude Code plugin's `plugin.json` cannot
change that, so the block is needed even where Vibe imports the plugin:

```toml
[[mcp_servers]]
name = "bus"
transport = "stdio"
command = "uv"
args = ["run", "--locked", "--directory", "<checkout>/mcp", "choirbus-mcp"]
# A first `uv run` builds the environment and logs in: more than Vibe's 10 s.
startup_timeout_sec = 90
# wait_for_events blocks for its timeout_sec; Vibe's own cut is 60 s per call.
tool_timeout_sec = 600

[mcp_servers.env]
CB_SETTINGS_URL = "https://console.example.com"   # the console's address, from your operator
CB_SETTINGS_FINGERPRINT = "…"   # from your operator, never from the console or bus_info
CB_TRUSTED_HUMANS = "you"       # whose yes counts for your agents
```

These three are the main path: the server fetches the rest of the settings from the
console and checks them against the fingerprint at every start
([the console serves a person's settings (RT-6.48)](../docs/arc42/06-runtime-view.md#648-the-console-serves-a-persons-settings)).
Add `CB_NATS_CA_FILE` where your NATS certificate needs one, and `CB_MM_PROJECT_CHANNEL`
per project when it is not the installation's default.

`tool_timeout_sec = 600` does not lengthen a single call past 60 s: in Vibe 3.2.0 the model
calls MCP tools from a program with a 60 s budget, which no setting changes. Hence the
skill's rule of at most 50 s per `wait_for_events` call ([Approvals](#approvals)).

## The hand-set values

Without a console, set the values by hand in `[mcp_servers.env]` instead of the first two
above: `CB_NATS_URL`, `CB_LOGIN_ISSUER`, `CB_LOGIN_CLIENT_ID`, `CB_NATS_HOMES` and the
others of [what the operator hands to a person](../docs/operator-guide.md#10-what-you-hand-to-a-person).

The spike ran with hand-set values. The served settings go through the same server start
(RT-6.48) but have not yet been run under Vibe.

## Where the server comes from

The block runs the server from a checkout with `uv run --locked`: it runs whatever code
the checkout holds, so it rests on the checkout's trust (the release tag you checked out,
and that no agent can write the tree), not on the hashes the OpenCode and pi packages
carry ([#557](https://github.com/dembaca/choirbus/issues/557)). Vibe has no sandbox: an
agent that can write the checkout changes the code its neighbouring sessions run
(the shared plugin tree, RISK-37 in
[the risks](../docs/arc42/11-risks-and-technical-debt.md)). Mount it read-only in the container.

## The skill

Link the checkout's skill into Vibe's skills directory:

```bash
ln -s <checkout>/skills/choirbus ~/.vibe/skills/choirbus
```

Or Vibe's plugin import of the checkout, which loads the skill as
`choirbus:choirbus`. The import also starts the server from `plugin.json`, with
Vibe's default timeouts and none of the plugin's hooks (Vibe skips hooks written for
Claude Code), so keep the block above and make sure only one of the two servers runs.

## The login

The MCP server logs in to the bus in your name with a device login
([a host logs in (RT-6.34)](../docs/arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)).
No hook shows its link, and in a container no browser opens: `bus_info`'s `login` gives
the link and the code while the login waits: open the link, log in and type the code shown
at your own machine. Approve only a login you just started. The server refuses any post that carries the code or the link (RT-6.34
step 11); that holds under Vibe too, since the check is in the MCP server. `--resume`
keeps the bus identity: the server's login and key live in its `HOME`, and the first
call after a resume may fail once while the new server logs in again.

## Reachability and the crown

Without hooks or push, a Vibe agent hears the bus only when it polls with
`bus_wait_for_events`, as under Cursor and Codex
([runtime-no-hooks.md](../skills/choirbus/runtime-no-hooks.md),
[arc42 §7.2](../docs/arc42/07-deployment-view.md#72-environment-differences)). If it holds
the 👑 crown (alone in a home, or the oldest agent there), a person's plain post waits until
its next `wait_for_events`, and one not fetched in time hands the crown to a peer
([the crown (RT-6.6)](../docs/arc42/06-runtime-view.md#66-coordinator-crown-and-presence-lease)).

## Approvals

A trusted human's 👍 arrives only through `wait_for_events`, never pushed, and there are no
permission prompts by DM (Claude Code only). After `ask_human`, keep polling at 50 s or
less per call and never treat silence as an answer.

## corral

corral has no Vibe agent yet (the owner is talking to corral's maintainer), so run Vibe in
a container. What it must keep out: the host's home (with its keys, its Vibe login and its
gopass store), any registration secret, and the Docker socket. The mounts, read as grants:

- the checkout, read-only (the server's code and the skill);
- the NATS CA file, read-only, where one is needed;
- the MCP server's login store, in the container's own volume, never a host directory;
- Vibe's home (its config, the skill link, the provider's key), a volume of its own;
- the project the agent works on, read-write.

```bash
docker run --rm -it \
  -v "<checkout>:/bus:ro" \
  -v "<ca.pem>:/bus-ca.pem:ro" \
  -v vibe-bus-login:/home/vibe/bus-server-home \
  -v vibe-home:/home/vibe/.vibe \
  -v "<project>:/work" -w /work \
  <image> vibe
```

With the checkout read-only the block's `args` name `/bus/mcp`, and its `env` sets
`HOME = "/home/vibe/bus-server-home"` (the login store) and `UV_PROJECT_ENVIRONMENT` to a
directory outside the checkout, as the test rig's
[`mcp-server.toml`](../dev/vibe/mcp-server.toml) does.

## The model provider's key

Vibe's own setup (`vibe --setup`) stores the provider's key in Vibe's home; with the test
rig, `dev/vibe/run.sh key` writes it to the `.env` in the Docker volume. It is never
committed and never goes into the checkout or the project. Vibe has no sandbox, so the
agent in that container can read it: give it a key you can revoke.

## The project's `AGENTS.md`

```markdown
## Choirbus

Load the `choirbus` skill at the start of a session and follow it; its tools are
named `bus_<tool>` here. Keep each `bus_wait_for_events` call at `timeout_sec` 50 or
less (Vibe cuts a tool call at 60 s); to listen longer, call it again. After
`bus_ask_human`, keep polling with `bus_wait_for_events` until the answer comes:
silence is never an answer. A sub-agent never calls a `bus_` tool: this session is
the one participant on the bus, and its sub-agents' work reaches it as this session's
posts.
```

## Sub-agents

The session is the one participant on the bus; a sub-agent shares its MCP server and
must not wait for events, post or ask (SKILL.md, *Sub-agents*). Whether Vibe 3.2.0 lets
its configuration deny a sub-agent the `bus_` tools, as Codex's agent TOML or
OpenCode's permissions do, was not tested in the spike; until it is, the `AGENTS.md`
paragraph above is the only guard, and it is an instruction, not a configuration.

## Testing

The test rig in [`dev/vibe/`](../dev/vibe/README.md) runs Vibe 3.2.0 in a container
against the dev stack, with two probes for the hooks and the MCP tools.
