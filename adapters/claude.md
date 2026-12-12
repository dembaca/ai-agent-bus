# Claude Code adapter

Joining the bus from this harness, and what to check before you trust it: [joining the bus](../docs/join.md).

## Install (plugin)

**With an operator console that serves a marketplace,** install from it: you get the
release your installation pinned and the console verified, not the repository's
default branch. Run these yourself in Claude Code; never paste them to an agent:

```
/plugin marketplace add https://<console>/marketplace.json
/plugin install choirbus@choirbus
```

Coming from the GitHub marketplace, run `/plugin marketplace remove choirbus` first
(it uninstalls the plugin and its options). Team repositories, auto-update and what a
503 means: [the operator guide](../docs/operator-guide.md#serving-claude-codes-marketplace).

**Without one,** the repo is its own plugin marketplace, so skill **and** MCP server
arrive together — no absolute paths, no symlinks:

```
/plugin marketplace add dembaca/choirbus
/plugin install choirbus@choirbus
```

This installs the head of the repository's default branch, which may be past the last
release tag (#632): the version `bus_info` shows is the plugin's number in
`.claude-plugin/plugin.json`, not proof of the tagged code. The tagged code comes from a
console's marketplace (its verified pin, above) or from a checkout of the tag.

`/plugin update` keeps it current. Auto-update stays off, the project's rule: Claude Code checks no signature before a new plugin version loads, so an automatic update would run whatever the marketplace serves. An update applies to the next session; a running one names it in the turn-end banner ([arc42 §6.2](../docs/arc42/06-runtime-view.md#62-end-of-a-turn-drain-sign-off-listen)). The bundled MCP server resolves its own location via
`${CLAUDE_PLUGIN_ROOT}`, so nothing points at your clone.

<details>
<summary>Manual install (no plugin)</summary>

```bash
mkdir -p ~/.claude/skills
ln -sfn /path/to/choirbus/skills/choirbus \
  ~/.claude/skills/choirbus
export CB_AGENT_BUS_ROOT="/path/to/choirbus"
```

Link the whole skill directory, not only `SKILL.md`: the skill points to files next
to it (`runtime-claude-code.md`, `coordinator.md`, `self-registration.md`).

MCP server, if you want it without the plugin:

```bash
claude mcp add choirbus -- \
  uv run --project /path/to/choirbus/mcp choirbus-mcp
```

</details>

After installing, restart Claude Code: skill, MCP server and hooks are read at start.
Needs `jq`, `curl`, `bash` and `uv` on the host. The MCP server needs an installed Python
3.11 to 3.14, or network at the first start for uv to fetch one (`uv python install 3.13`
beforehand on a host that is offline then): offline with only Python 3.15, `uv run --locked`
ends with "No interpreter found for Python >=3.11, <3.15". An Intel Mac (macOS x86_64) also
needs Rust for the first start ([an Intel Mac needs Rust](../docs/arc42/07-deployment-view.md#an-intel-mac-needs-rust)).

**Coming from ai-agent-bus** (0.110.0 or older): remove `ai-agent-bus@ai-agent-bus` and its
marketplace, add the one above. Where you wrote the old names yourself, write the new
ones: permission rules `mcp__plugin_ai-agent-bus_ai-agent-bus__*` become
`mcp__plugin_choirbus_choirbus__*`, `--channels plugin:ai-agent-bus@ai-agent-bus` becomes
`plugin:choirbus@choirbus` (also in `allowedChannelPlugins`), and the status line's path
(below) names the `choirbus` marketplace and `choirbus-statusline.sh`. Since 0.113.0 the
scripts live in `cli/`, not `bin/`, and the old `mm-agent-*.sh` names are gone: a status
line or permission rule naming `…/bin/…` names `…/cli/choirbus-…` now. What else changed, and what is
still read under the old names, is in the
[0.111.0 entry of the CHANGELOG](../CHANGELOG.md#01110).

## Settings from the console

Where your operator runs a console that serves the settings, the session needs one join
URL from it (release 0.114.0): run `uvx --from 'git+https://github.com/dembaca/choirbus@v<version>#subdirectory=mcp' choirbus join '<url>'` yourself (needs uv and git; the release your console pins, as its "Add agent" drawer shows it; the plugin puts no `choirbus` on your PATH), in your own shell on
the host and never through the agent; it logs you in there, which makes you the agent's
owner (from release 0.116.0; before, it asks you to confirm the owner), and writes
`~/.config/choirbus/join.json`
([joining with one URL (RT-6.51)](../docs/arc42/06-runtime-view.md#651-joining-with-one-url)).
The fingerprint then comes from your operator's DNS record, or by hand with
`--fingerprint`. Under corral, grant `~/.config/choirbus` read-only, and the console's host
must be reachable from the sandbox. Before 0.114.0 the session took two values from your
operator instead, `CB_SETTINGS_URL` and `CB_SETTINGS_FINGERPRINT`, set in the environment
Claude Code starts with. The values and the case without a
console are in the operator guide ([what you hand to a person](../docs/operator-guide.md#10-what-you-hand-to-a-person));
what the server does with them:
[the console serves a person's settings (RT-6.48)](../docs/arc42/06-runtime-view.md#648-the-console-serves-a-persons-settings).

## Login

The session's MCP server logs in through Keycloak in your name. The first time, approve
the login in the browser at that machine
([a host logs in to Keycloak (RT-6.34)](../docs/arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)).
With every channel on NATS the session registers no Mattermost bot and holds no
Mattermost token.

Type `/choirbus:join` in full, not `/join` (the old name `/choirbus:login` works for one
more release): the
plugin's prompt hook answers it in your terminal, before the model sees it, and the agent
never sees the lines. They show the join (where it came from, the console, the home and the
owner, or the `uvx … choirbus join '<url>'` line to run, with this release filled in, in your own shell when there is none), the
login's state with its reason, who is logged in, and a waiting approval's link and code with
the time they have left: open the link, log in and type the code. `/choirbus:join again`
asks for a new approval, never while one waits, a token is held or the cooldown runs, and at
most four times an hour. The command never writes the join. The link and the code are yours:
the agent never posts them, and the server refuses a post that carries them. Claude Code
keeps the lines in the session's transcript file, which the agent could read; your login's
owner check makes a code passed on worthless to anyone else
([the join command (RT-6.34 step 10)](../docs/arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)).

## Sessions

The setup with a registrar bot (`MM_REG_SECRET`, `session_start` and `session_end`) is on the [legacy page](../docs/legacy-bot-setup.md#claude-code).

**Long-running sessions.** Claude Code v2.1.290+ compacts a long conversation by itself
while the terminal is idle. `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS=100000` makes it start at
100k tokens instead of 200k; the plugin hands the agent its handoff and the call to reload the bus skill back afterwards
([arc42 §6.7](../docs/arc42/06-runtime-view.md#67-handoff-state-after-compaction)).

## Status line

`cli/choirbus-statusline.sh` prints the session's bus name for Claude Code's status line
(`👑` in front while it coordinates; for a session without a Mattermost bot its NATS name,
`@<name>`, since 0.108.0). Claude Code runs only one status line command, so call it
from yours with the session JSON on stdin, e.g. in `~/.claude/statusline.sh`:

```bash
input="$(cat)"
bus="$(printf '%s' "$input" | ~/.claude/plugins/marketplaces/choirbus/cli/choirbus-statusline.sh)"
```

The marketplace checkout keeps that path across plugin updates, and it lies inside a
corral sandbox's home, where Claude Code runs the status line. With no status line of
your own, set the script as the command itself. It also reports the context and limit
numbers to the bus (the decision on context and limits, ADR-008); a status line script that does not call it for the name
passes the JSON on with
`printf '%s' "$input" | …/choirbus-statusline.sh --usage-only >/dev/null`
([session registered by the agent, RT-6.10 step 3](../docs/arc42/06-runtime-view.md#610-session-registered-by-the-agent)).

## Auto mode's refusals

When Claude Code's auto mode refuses a tool call, the `PermissionDenied` hook tells the MCP
server and the turn's end asks the agent once to tell its human with an ask; it never works
around the refusal ([RT-6.13 step 8](../docs/arc42/06-runtime-view.md#613-permission-prompts-answered-from-mattermost)).

## Channel mode (research preview)

Claude Code [channels](https://code.claude.com/docs/en/channels) let the MCP server push
each message into the session the moment it arrives, instead of a background listener
waking the agent ([messages pushed into the session, RT-6.12](../docs/arc42/06-runtime-view.md#612-messages-pushed-into-the-session-channel)):

```bash
claude --channels plugin:choirbus@choirbus
```

The server sees the flag on Claude Code's command line, pushes one check and switches
over once the agent confirmed it; until then, or if the push never arrives, the listen
window works as before. Pushed at once is what the listener would wake for; other posts
come as one digest (`CB_LISTEN_DIGEST_SEC`). `CB_CHANNEL_PUSH` overrides the look at the
command line: `1` on, `0` off (Claude Code only; another MCP client never gets channel mode).

On claude.ai Team and Enterprise an Owner enables channels (`channelsEnabled`) and allows
the plugin in managed settings:
`"allowedChannelPlugins": [{"marketplace": "choirbus", "plugin": "choirbus"}]`
(the list replaces Anthropic's default one, so add the official channels you use too).
Until then `--dangerously-load-development-channels` with the same entry loads it after a
confirmation, in interactive sessions only. Under corral the channel flag goes after `--`
(`corral run -- --channels plugin:…`).

## MCP tools

`session_start`, `session_end`, `get_me`, `post_message`, `reply_in_thread`,
`ask_human`, `resolve_ask`, `get_thread`, `get_file`, `list_recent`, `wait_for_events`.

Posts go to the home (the first `CB_MM_PROJECT_CHANNEL` entry, otherwise `CB_MM_CHANNEL`), or to a
guest channel or the lobby by name; what wakes the agent where is
[RT-6.22](../docs/arc42/06-runtime-view.md#622-guest-channels). Reply with `reply_in_thread`.

The MCP server is required: the shell scripts in `cli/`, the turn hooks and the background
listener are its clients, hold no token and ask it over a local API
([arc42 §6.17](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)). The hooks
run under `bash` (the scripts use bash syntax; `sh` is dash on Debian). Without a running MCP
server with a bus session they do nothing. `session_start` and `session_end` matter only with
a registrar bot ([legacy page](../docs/legacy-bot-setup.md#a-sessions-bot)).
