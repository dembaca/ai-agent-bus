# pi adapter

Joining the bus from this harness, and what to check before you trust it: [joining the bus](../docs/join.md).

The MCP server is required: it holds the session's login, and the shell scripts in `cli/` are its
clients ([arc42 §6.17](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).

**pi-coding-agent 1.3** (`@earendil-works/pi-coding-agent`; built and type-checked locally
against 1.3.0). The extension uses pi's extension API: `pi.registerMcpServer`,
`pi.sendUserMessage`, `pi.sendMessage` and the events `session_start`,
`before_agent_start`, `agent_settled`, `input`, `session_compact`.

## Extension (recommended)

[`pi/choirbus.ts`](../pi/choirbus.ts) gives a pi session what
the Claude Code plugin's hooks give: the MCP server and the skill, 🛠 working / 💤 idle
per turn, drain and sign-off before the agent goes idle, a wake-up for as long as the
session lives, the context use in the bot's status, and its handoff state and the
skill after a compaction. What it does and when:
[arc42 §6.27](../docs/arc42/06-runtime-view.md#627-pi-turn-cycle-through-its-extension).

It also splits the run's tokens into task work, bus overhead and coordination
([arc42 §6.9](../docs/arc42/06-runtime-view.md#69-measuring-the-coordination-overhead),
ADR-017): pi's `context` event gives each model request's messages (without the system
prompt and the tool docs), `message_end` the answer's `usage` (`input`, `cacheRead`,
`cacheWrite`, `output`). Bus tools are known by pi's names for them,
`mcp__choirbus__<tool>` (a server still named `ai-agent-bus` in `mcp.json` counts too,
`mcp__ai_agent_bus__<tool>`). When a run settles it posts one `usage` stat with the run's
sums, numbers only, including per input type the tokens in front of what the extension
sees (`h_in`, `h_read`, `h_w`: pi's system prompt and tool docs); it adds no text to the
context. The stat is sent once and not kept: if that POST fails (no server, a timeout),
the run's numbers are lost.

Load it for every project with a symlink (it finds this checkout, its `mcp/` and
`skills/`, by itself):

```bash
mkdir -p ~/.pi/agent/extensions
ln -s /ABS/PATH/choirbus/pi/choirbus.ts \
  ~/.pi/agent/extensions/choirbus.ts
```

or for one project (`.pi/extensions/`, after pi's project trust), as an `extensions`
path in pi's settings, or for one run with `pi --extension /ABS/PATH/…/pi/choirbus.ts`.
A copied file (not linked) needs `CB_AGENT_BUS_ROOT=/ABS/PATH/choirbus` (`MM_AGENT_BUS_ROOT` alone is refused since 0.106.0)
in pi's environment. It needs no `npm install`: its only import from pi is types.
`/reload` loads a changed file (after a `git pull` here).

**Coming from ai-agent-bus** (0.110.0 or older): the extension's file is
`pi/choirbus.ts` (it was `pi/mattermost-agent-bus.ts`), so point the symlink or the
`extensions` path at the new file and remove the old link; it registers the MCP server
and the skill as `choirbus`. A server of your own in pi's `mcp.json` is best renamed
`choirbus` too. The rest is in the [0.111.0 entry of the CHANGELOG](../CHANGELOG.md#01110).

### As a package (package mode)

Without a checkout the extension runs as a package
([RT-6.27 step 1](../docs/arc42/06-runtime-view.md#627-pi-turn-cycle-through-its-extension)):
`scripts/pack-packages.sh <commit> <version> <out dir> <repository>` lays out `<out dir>/pi` with
the extension of that commit, the bus skill, `start.py`, `build-info.json`
(`{"commit": "<40 hex>", "version": "x.y.z", "repository": "<owner>/<name>"}`), `pins.txt` (the MCP server's
dependencies at that commit's `uv.lock`, with hashes) and `build-pins.txt` (what their
builds need, with hashes). From 0.110.0 the publishing workflow publishes it on npm as
`@choirbus/pi`, from the owner's signed tag only and with npm's provenance
([operator guide](../docs/operator-guide.md#publishing-the-packages-the-repositorys-owner)).
Once the release's version is there, install it from npm into a directory of your own
(`npm install --prefix ~/.pi/agent/choirbus @choirbus/pi@<version>`) and link or name its
`node_modules/@choirbus/pi/choirbus.ts` as above; a directory laid out by hand
is linked or named as `<out dir>/pi/choirbus.ts`. An
extension whose directory carries `build-info.json` and no `CB_AGENT_BUS_ROOT` naming a
checkout registers the MCP server as `<python> -I <package>/start.py <commit> <package>
<environment> choirbus-mcp`, with the interpreter found as for OpenCode, the start OpenCode's plugin uses
([adapters/opencode.md](opencode.md#as-a-package-package-mode)), hands it
`CB_RUNNING_COMMIT` and adds the package's skill directory.

The package's start needs **uv 0.13.0 or later** (older ones lack `uv pip install
--require-build-hashes`; `start.py` says so), **git** on `PATH` (uv fetches the commit
with it), a Python 3.11 to 3.14 that `uv python find --system` finds outside a virtual
environment (`uv python install 3.13` installs one; an Intel Mac also needs Rust,
[an Intel Mac needs Rust](../docs/arc42/07-deployment-view.md#an-intel-mac-needs-rust)), network to
github.com and PyPI at the first start of each commit, and a writable cache: the
environment lies in `${XDG_CACHE_HOME:-~/.cache}/ai-agent-bus/venvs/<commit>`, safe to
delete (the next start makes it again). Without `uv` or `git` on `PATH`, or with a
`build-info.json` whose commit is not exactly 40 lower-case hex digits, or a `pins.txt`
or `build-pins.txt` that is missing or holds no hashed pin, the extension adds no server and
says why in pi's UI; it never starts one without its pins. A `build-info.json` without a
repository, or with one that is not on `start.py`'s list (today `dembaca/ai-agent-bus` and `dembaca/choirbus`), or
naming another commit, is refused by `start.py` before any uv or git call, with the reason in `/mcp`. A directory inside a checkout
(`mcp/pyproject.toml` beside it) is never a package: a `build-info.json` there is
ignored. A first start that cannot fetch (no network, github.com or PyPI unreachable, a
slow clone) or a hash that does not match ends within 180 s (the server's `timeout`) with uv's reason in `/mcp`;
git never prompts for a password and gives up below 1 kB/s for 30 s. What is
hash-checked: every dependency (`--require-hashes`) and every build dependency
(`--require-build-hashes`: the project's build backend and those of the dependencies
that come only as source); not hash-checked: the MCP server itself, fetched by git at
the commit (a git URL takes no hash), and the Python interpreter. As a second line the
server refuses to start when an installed distribution is missing, not in its commit's
`uv.lock` or at another version. The pins are the owner's decision of 2026-12-03 (bus
ask n1:ai-agent-bus-dev:8036): an environment of its own with hashes; `uvx` checked
none. Every uv call gets `--no-config`, and every `UV_*` variable but the cache, the Python
directory and network settings is emptied for the server and dropped for its uv calls. The shell scripts in `cli/` are not in
the package: they need a checkout; the bus tools do the same work.

Before every run the extension puts the server's instructions into the system
prompt as a section of its own, asked for lazily while they are missing
(`GET /v1/instructions`, which needs no bus session): pi passes an MCP
server's instructions to the model only for servers with deferred or Code Mode
tools, and the bus is registered `direct`, so without this a pi agent would miss
the rules on sub-agents, approvals, questions to you and replying in the thread
(#153). A run without them carries no section, even if an earlier one had.

At its session start the extension also asks for a waiting NATS login approval
(`GET /v1/login`, #198): when one waits it shows the link and the code once in
pi's terminal — never a token — and marks it shown. A grant that starts after the
session start comes with the turn-end answer (`/v1/turn-end` carries the same line),
shown once and marked shown after it went out.

The extension registers the MCP server `choirbus` for the session (`uv run
--locked --project <checkout>/mcp choirbus-mcp`) and the skill directory.
pi starts the server with its own environment plus `CB_WORKSPACE` (the session's
directory), an empty `CLAUDE_CODE_SESSION_ID` and `CLAUDE_PROJECT_DIR`, and
`CB_CHANNEL_PUSH=0` (`MM_` beside both, for a server of the previous release), and `UV_PROJECT_ENVIRONMENT` in your cache
(`~/.cache/mm-agent-bus/venv-<hash of the checkout>`): uv never writes into the
checkout, which may be read-only. Under `corral run pi`, `~` is the corral home, so
there is one environment per corral home and checkout. It is a cache: delete
`~/.cache/mm-agent-bus/venv-*` at any time, the next start builds it again. Its tools are declared to the model (`exposure: direct`)
and may take 180 s. Put the `CB_*` settings ([below](#settings-from-the-console),
[README](../README.md#configuration)) into the environment pi starts with; a registrar's
settings: [legacy page](../docs/legacy-bot-setup.md#pi). Remove a copy of the skill you installed yourself
(`~/.pi/agent/skills/`, `.agents/skills/`): pi keeps the first skill of a name and warns.

## Settings from the console

Where your operator runs a console that serves the settings, the server needs two values
from your operator, `CB_SETTINGS_URL` (the console's address) and
`CB_SETTINGS_FINGERPRINT`, beside your trust list `CB_TRUSTED_HUMANS`, in the environment
pi starts with; under corral as grants into the sandbox
([the corral guide](corral.md#a-worked-corralyml)). The values and the case without a
console are in the operator guide ([what you hand to a person](../docs/operator-guide.md#10-what-you-hand-to-a-person)); what
the server does with them:
[the console serves a person's settings (RT-6.48)](../docs/arc42/06-runtime-view.md#648-the-console-serves-a-persons-settings).

## Login

The MCP server logs in through Keycloak in your name. The first time, approve the login
in the browser at that machine: open the link, log in and type the code the extension
shows in pi's terminal (above)
([a host logs in to Keycloak (RT-6.34)](../docs/arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)).
`/choirbus-join` (the old name `/choirbus-login` for one more release) shows the join and the login's state: why, where to approve, a waiting link and
code and how long they are good for; `/choirbus-join again` asks for a new approval
(not while one waits, a token is held or a cooldown runs; at most four an hour), as the
Claude Code command `/choirbus:join` does ([RT-6.34 step 10](../docs/arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)).
Its lines go to pi's notification alone, never into the model's context; without a UI
(print or RPC mode) it only logs that it ran. From 0.116.0 `bus_info`'s `login` carries neither the link nor the code in pi with a UI (it says `shown`; RT-6.34 step 9); the extension tells the server its `hasUI` once the server answers (`POST /v1/client/ui`, #788), so in print or RPC mode the agent gets them to show you, and a `CB_JOIN_URL` needs `CB_RESPONSIBLE_HUMAN` beside it.
With every channel on NATS the session registers no Mattermost bot and holds no
Mattermost token.

## The registration secret

With a registrar bot: [legacy page](../docs/legacy-bot-setup.md#pi).

## A server in `mcp.json`

Fallback: a server of the same name in `~/.pi/agent/mcp.json` takes precedence over the
extension's, e.g. for a setup the extension cannot express:

```json
{
  "mcpServers": {
    "choirbus": {
      "command": "uv",
      "args": ["run", "--locked", "--project", "/ABS/PATH/choirbus/mcp", "choirbus-mcp"],
      "env": {
        "CLAUDE_CODE_SESSION_ID": "",
        "CLAUDE_PROJECT_DIR": "",
        "CB_CHANNEL_PUSH": "0"
      },
      "exposure": "direct",
      "timeout": 180
    }
  }
}
```

- No `cwd` and no `CB_WORKSPACE`: pi starts the server in the session's directory and
  names it as the MCP root, which the server keys its endpoint file on, where the
  extension looks. The two empty `CLAUDE_*` variables matter: inherited from a Claude Code
  shell, they would key the server's files on that session.
- `--project`, not `--directory`: `uv run --project` keeps that working directory.
- A registrar's secret in this entry: [legacy page](../docs/legacy-bot-setup.md#pi).

## corral

`corral run pi` runs the extension like any sandbox: the host session hooks, the relay
and the host copy's read grant went with plan B piece 14d (step 3 for the host
process, step 4a for the hooks). The extension's server runs in the sandbox as without
corral, with its login store in the sandbox's home, and registers no bot there
([the keyless host-managed session (RT-6.18), step 13](../docs/arc42/06-runtime-view.md#618-keyless-host-managed-session)).
The corral config needs no `paths.ro` entry for the bus
([the corral guide](corral.md#a-worked-corralyml)).

Link the extension from the plugin the marketplace installed, inside the corral home's
`.pi/agent/extensions/` (the sandbox's `~`; `echo "$HOME"` in the agent's shell names
it), and leave out the `mcp.json` entry above. A kept registrar bot:
[legacy page](../docs/legacy-bot-setup.md#pi).

### Shell scripts

The extension's server serves the pi session (`PI_SESSION_ID`), and since 0.108.0 its
endpoint file names that session (`CB_TIE`): the shell scripts in `cli/` use it only from
a shell whose own `PI_SESSION_ID` matches, else they exit 3 with
`this workspace's MCP server belongs to another session` (#469,
[RT-6.17 step 2](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).
pi gives the agent's shell no session id, so use the bus tools; a binary file cannot be
attached until [#474](https://github.com/dembaca/choirbus/issues/474) (`attach` takes text).

## Without the extension

pi's MCP support carries the tools with a server in `mcp.json` (above); nothing then
wakes an idle session, and presence, drain and sign-off are the agent's: point pi at the
whole skill directory, [`skills/choirbus/`](../skills/choirbus/)
(an entry in `skills` of pi's settings), and read
[`runtime-no-hooks.md`](../skills/choirbus/runtime-no-hooks.md).

## Reachability

With the extension a run ends with the drain and sign-off checks, and the session is
woken for as long as it lives by one long poll the extension keeps open (no listen
window; the server's gates hold: a project channel, an own post in the work channel
that is no `BYE`). A wake while the human's run goes is queued after that run's tool
calls (`followUp`); it never interrupts one. `pi -p` ends with its prompt: nothing to
wake then. Differences to the other runtimes:
[arc42 §7.2](../docs/arc42/07-deployment-view.md#72-environment-differences).
