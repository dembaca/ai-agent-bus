# OpenCode adapter

Joining the bus from this harness, and what to check before you trust it: [joining the bus](../docs/join.md).

The MCP server is required: it holds the session's login, and the shell scripts in `cli/` are its
clients ([arc42 §6.17](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).
There is no shell-only mode any more (0.40.0).

**OpenCode 2.x only** (plugin API V2; plugin API `>=2.1.2 <2.5`). Typechecked in CI against
2.1.2, 2.4.0 and 2.4.1 (both ends of the peer range), and tested by hand with **2.4.0** — the version the owner runs;
no session has run on 2.4.1. OpenCode 1.x is not supported by the plugin; an MCP
server configured by hand works there without the turn cycle. The plugin is compiled
against the API's own types (`npm run typecheck` in `opencode/`), so a hook the API
drops fails there and not only in a session; what the casts still hide is listed in
`opencode/README.md`.

## Plugin (recommended)

[`opencode/plugin/choirbus.ts`](../opencode/plugin/choirbus.ts)
gives an OpenCode session what the Claude Code plugin's hooks give: the MCP server and
the skill, 🛠 working / 💤 idle per turn, drain and sign-off before the agent goes idle,
a wake-up while it is idle when the bus has something for it, and its handoff state
and the skill after a compaction. What it does and when:
[arc42 §6.20](../docs/arc42/06-runtime-view.md#620-opencode-turn-cycle-through-its-plugin).

At a session's start the plugin asks the server for a waiting NATS login approval
(`GET /v1/login`, #198), and a grant that starts later comes with the turn-end answer
(`/v1/turn-end` carries the same line). The line — the link and the code, never a token —
goes to you alone, never into the session (#622): the plugin hands it to the package's
TUI entry (`tui.ts`, which OpenCode's terminal loads beside `server.ts`), which shows it as
a toast and then marks it shown; until then each turn end offers it again.

With options, by a `plugins` entry in the project's `opencode.json` (or, for every
project, in `~/.config/opencode/opencode.json`). It names the `opencode/` directory of
this checkout, whose `server.ts` OpenCode loads; a path to the `.ts` file itself is
refused (`configured plugin path must be a directory`):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": [
    {
      "package": "file:///ABS/PATH/choirbus/opencode",
      "options": {
        "environment": {
          "CB_SETTINGS_URL": "https://console.example.com",
          "CB_SETTINGS_FINGERPRINT": "…"
        }
      }
    }
  ]
}
```

The registrar's command with its secret in place of these options: [legacy page](../docs/legacy-bot-setup.md#opencode).

Without options, per project, a symlink (it finds this checkout, its `mcp/` and
`skills/`, by itself):

```bash
mkdir -p .opencode/plugins
ln -s /ABS/PATH/choirbus/opencode/plugin/choirbus.ts \
  .opencode/plugins/choirbus.ts
```

`opencode plugin add` installs npm and Git packages only; this plugin lies in a
directory of the checkout, so add the entry by hand. It needs no `npm install`: its only
import from `@opencode/plugin` is types.

**Coming from ai-agent-bus** (0.110.0 or older): the plugin's file is
`opencode/plugin/choirbus.ts` (it was `mattermost-agent-bus.ts`), so point the link or the
`plugins` entry at the new file and remove the old link. The plugin adds the MCP server
and the skill as `choirbus`; a server you added by hand under the key `ai-agent-bus`
is best renamed `choirbus`, and permission rules that name the old server's tools need the
new name. The rest is in the [0.111.0 entry of the CHANGELOG](../CHANGELOG.md#01110).

### As a package (package mode)

Without a checkout the plugin runs as a package
([RT-6.20 step 1](../docs/arc42/06-runtime-view.md#620-opencode-turn-cycle-through-its-plugin)):
`scripts/pack-packages.sh <commit> <version> <out dir> <repository>` lays out `<out dir>/opencode`
with the plugin's files of that commit, the bus skill, `start.py`, `build-info.json`
(`{"commit": "<40 hex>", "version": "x.y.z", "repository": "<owner>/<name>"}`), `pins.txt` (the MCP server's
dependencies at that commit's `uv.lock`, with hashes) and `build-pins.txt` (what their
builds need, with hashes). From 0.110.0 the publishing workflow publishes it on npm as
`@choirbus/opencode`, from the owner's signed tag only and with npm's provenance
([operator guide](../docs/operator-guide.md#publishing-the-packages-the-repositorys-owner)).
Once the release's version is there, install it from npm, `opencode plugin add
@choirbus/opencode`, or name `@choirbus/opencode` in a `plugins` entry as above, with the
options; a directory laid out by hand is named as `file:///…/out/opencode`.
A plugin whose directory carries `build-info.json` and no option `root` or
`CB_AGENT_BUS_ROOT` naming a checkout starts the MCP server as `<python> -I <package>/start.py <commit>
<package> <environment> choirbus-mcp`, where `<python>` is what
`uv python find --no-config --no-project --system '>=3.11,<3.15'` names (never a virtual
environment of the workspace): `start.py` makes the commit's own
environment once (`uv venv`; the dependencies with `uv pip install --require-hashes`;
the MCP server itself with `--no-deps` from
`git+https://github.com/<repository>@<commit>#subdirectory=mcp`, the repository
`build-info.json` names and only one of `start.py`'s list, today `dembaca/ai-agent-bus` and `dembaca/choirbus`; a marker
written last) and then runs the server from it. The plugin hands the server
`CB_RUNNING_COMMIT` (the commit, which `bus_info`'s pin compares and the server's start
check holds to the installed one) and takes the skill from the package.

The package's start needs **uv 0.13.0 or later** (older ones lack `uv pip install
--require-build-hashes`; `start.py` says so), **git** on `PATH` (uv fetches the commit
with it), a Python 3.11 to 3.14 that `uv python find --system` finds outside a virtual
environment (`uv python install 3.13` installs one; an Intel Mac also needs Rust,
[an Intel Mac needs Rust](../docs/arc42/07-deployment-view.md#an-intel-mac-needs-rust)), network to
github.com and PyPI at the first start of each commit, and a writable cache: the
environment lies in `${XDG_CACHE_HOME:-~/.cache}/ai-agent-bus/venvs/<commit>`, safe to
delete (the next start makes it again). Without `uv` or `git` on `PATH`, or with a
`build-info.json` whose commit is not exactly 40 lower-case hex digits, or a `pins.txt`
or `build-pins.txt` that is missing or holds no hashed pin, the plugin adds no server and
says why once in OpenCode's log; it never starts one without its pins. A `build-info.json`
without a repository, or with one that is not on `start.py`'s list, or naming another commit,
is refused by `start.py` before any uv or git call, with the reason in OpenCode's MCP status. A directory inside a checkout
(`mcp/pyproject.toml` beside it) is never a package: a `build-info.json` there is
ignored. A first start that cannot fetch (no network, github.com or PyPI unreachable, a
slow clone) or a hash that does not match ends within 180 s (the server's `timeout.startup` in OpenCode's MCP schema; that OpenCode applies it to a server a plugin adds is not tested yet) with uv's reason in OpenCode's MCP status;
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

Options: `root` (the checkout, when the file is copied, not linked; or
`CB_AGENT_BUS_ROOT`; the old `MM_AGENT_BUS_ROOT` set alone is refused since 0.106.0: no server, no bus, also
when `root` is set, since a refused name is never ignored), `mcp: false` (add no MCP server), `command` and `environment`
(the server's command and extra variables, e.g. the console's two values above), `waitSec` (how long the server holds the plugin's long poll, 10 to 55, default
50), `retrySec` (the pause after a failed poll, default 15; `replaced` doubles it).
`pollSec` and `CB_LISTEN_POLL_SEC` are gone: there is no timer to set.

The plugin adds the MCP server `choirbus` (`uv run --locked --project
<checkout>/mcp choirbus-mcp`) unless your configuration already has it or
another local server running `choirbus-mcp`, and the skill. It writes no
file. The server it adds gets `CB_WORKSPACE` (the project directory), an empty
`CLAUDE_CODE_SESSION_ID` and `CLAUDE_PROJECT_DIR`, `CB_CHANNEL_PUSH=0`, all under the new
names only (since 0.106.0; an `MM_WORKSPACE` or `MM_CHANNEL_PUSH` in your `environment`
without its new name is refused: reported once, no server added), and (0.93.0 on,
not with your own `command`) `UV_PROJECT_ENVIRONMENT` in your cache
(`~/.cache/mm-agent-bus/venv-<hash of the checkout>`, as for pi): uv writes nothing into
the checkout, which may be read-only. It is a cache, safe to delete. And the plugin
looks only for that workspace's endpoint file. A server you configure yourself needs the
same (below), else the plugin may not find it and says so once in OpenCode's log.

When OpenCode reloads the plugin (its file changed, e.g. after a `git pull` here) or
unloads the project (the service does so after an hour without use), it restarts the MCP
server. What happens to a registrar bot then: [legacy page](../docs/legacy-bot-setup.md#opencode).

## Settings from the console

Where your operator runs a console that serves the settings, the server needs two values
from your operator, `CB_SETTINGS_URL` (the console's address) and
`CB_SETTINGS_FINGERPRINT`, beside your trust list `CB_TRUSTED_HUMANS`: in the plugin's
`environment` option (above) or in the environment of the OpenCode process that serves
the project ([below](#the-environment-is-the-services)); under corral as grants into the
sandbox ([the corral guide](corral.md#a-worked-corralyml)). The values and the case
without a console are in the operator guide
([what you hand to a person](../docs/operator-guide.md#10-what-you-hand-to-a-person)); what the server does with them:
[the console serves a person's settings (RT-6.48)](../docs/arc42/06-runtime-view.md#648-the-console-serves-a-persons-settings).

## Login

The MCP server logs in through Keycloak in your name. The first time, approve the login
in the browser at that machine: open the link, log in and type the code the TUI shows
you (above)
([a host logs in to Keycloak (RT-6.34)](../docs/arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)).
`/choirbus-join` (the old name `/choirbus-login` for one more release; the TUI's command, in slash completion and the command palette) shows
the login's state in a dialog: why, where to approve, a waiting link and code and how long
they are good for; `/choirbus-join again` asks for a new approval (not while one waits, a
token is held or a cooldown runs; at most four an hour), as the Claude Code command
`/choirbus:join` does ([RT-6.34 step 10](../docs/arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)).
The TUI asks the server plugin over OpenCode's RPC (`choirbus.login`,
`plugin/login-rpc.ts`); neither the line nor the command's lines reach the session.
`bus_info`'s `login` carries the same. With every channel on NATS the session registers
no Mattermost bot and holds no Mattermost token.

**Without the TUI** (`opencode run`, the desktop app, a cloud session): there is no
`/choirbus-join` and no login line in the session at all. Find the link and the code
where the MCP server puts them for you: the browser it opens at that machine, its stderr
(OpenCode's MCP log). Run `/choirbus-join` in an OpenCode terminal of the same server when
you have one. Without a terminal the session counts like a cloud session (#788): the
plugin tells the server only once a terminal called it (`POST /v1/client/ui`), so without
one `bus_info.login` gives the agent the link and the code to show you
([#670](https://github.com/dembaca/choirbus/issues/670)), and a `CB_JOIN_URL` needs
`CB_RESPONSIBLE_HUMAN` beside it. Start the terminal with the server: the terminal's first
call tells the plugin, tried for 20 s while the plugin is not up, and a terminal attached
later comes too late for a `?owner=` join, which then stays off until the next start.

**What is left ([#622](https://github.com/dembaca/choirbus/issues/622)):** the plugin no
longer puts the link and the code into the session, and from 0.116.0 `bus_info`'s `login`
no longer gives them to an OpenCode session whose terminal the plugin reported (ADR-028's
amendment of 2026-12-11, RT-6.34 step 9, #788). A steered agent can still fetch them itself (the hook API's
`GET /v1/login`, the MCP log), and the MCP server refuses a bus post that carries them, not a
shell or web tool. The TUI entry has been tested against OpenCode's plugin API
2.1.2, 2.4.0 and 2.4.1 with a stand-in terminal; try it in a real OpenCode terminal before
you rely on it.

## Token usage

The plugin splits its session's tokens into task work, bus overhead and coordination
in process ([`opencode/plugin/usage.ts`](../opencode/plugin/usage.ts); the rules:
[arc42 §6.9](../docs/arc42/06-runtime-view.md#69-measuring-the-coordination-overhead),
RT-6.9 step 2) and posts one `usage` stat at each turn end: numbers only, no text reaches
the model. It reads OpenCode's events of the top-level session (not its subagents):
`session.step.ended` (and `.failed`) for each model request's `tokens` (`input` is the
fresh part, `cache.read`, `cache.write`, `output` plus `reasoning`), the text and
reasoning it wrote, the tool calls (`session.tool.input.started` for the name,
`.called` for the input, `.success`/`.failed` for the result; a `wait_for_events`
result splits by the posts it delivered), `session.skill.activated` and the `skill`
tool (the bus skill's text is overhead, as is a `read` of its side files; other tools
under that path are task work), the compactions, the human's prompt and the plugin's
own texts. A request is a step with at least one non-zero count. OpenCode does not tell
cache writes of 5 min and 1 h apart: they all count as 5 min. The input the known
context does not reach (system prompt, tool docs, the MCP instructions) is sent per
type as `h_in`, `h_read`, `h_w`; the server places the bus's fixed text there.

Not counted: the compaction's own model request (OpenCode books it apart from the
session's steps), and a bus tool the model calls from inside Code Mode's `execute`
rather than as a tool of its own (it is not seen as the bus's; its call and result
count as task work). The plugin's own server entry carries `codemode: false` (issue
#152), so this applies only to an entry configured by hand that stays in Code Mode.
A turn without a request with usage posts nothing. A `usage`
POST that fails (server gone, timeout) is not repeated: that turn's numbers are lost.
The split is kept in memory: after a reload of the plugin it starts afresh, and what
it has not seen counts as task work.

## The environment is the service's

OpenCode 2 runs sessions in a long-running background service. The MCP servers and the
agent's shell get **the service's environment**, not that of the shell you start
`opencode` from: `env -u CLAUDE_CODE_SESSION_ID opencode` changes nothing there, and
whatever the service was started with (a Claude Code session's variables, an exported
secret) reaches every agent's shell. Start the service from a clean shell
(`opencode service stop`, then `opencode service start` there), or run OpenCode with its
own private server, which gets the environment you start it with: `opencode --standalone`,
`opencode run --standalone`. Put the `CB_*` settings where that process gets them, or into
the plugin's `environment` option. A registrar's secret: [legacy page](../docs/legacy-bot-setup.md#opencode).

In scripts, `opencode run` waits for input on a stdin that is not a terminal: give it
`</dev/null`. A wake-up needs a process that keeps running (the service, the TUI or
`opencode serve`): `opencode run --standalone` ends with its prompt.

## With corral

corral runs OpenCode as one of its agents (checked with corral 0.26.0, #561): `corral run
opencode` starts it in the sandbox and enforces corral's policy through a plugin that the
run itself activates (`OPENCODE_CONFIG_CONTENT`), so nothing has to be installed for that.
`corral sync opencode` adds only corral's presence backstop
(`~/.config/opencode/plugins/corral-presence.js`), which flags an `opencode` started outside
corral as unsandboxed; without it `corral run opencode` warns once and runs.

Under `corral run opencode` nothing host-side runs any more: corral's host session
hooks, the relay they started and the host copy's read grant went with plan B piece
14d (step 3 for the host process, step 4a for the hooks). The plugin's MCP server runs in
the sandbox as without corral, with its login store in the sandbox's home, and registers
no bot there
([the keyless host-managed session (RT-6.18), step 13](../docs/arc42/06-runtime-view.md#618-keyless-host-managed-session)).
The corral config needs no `paths.ro` entry for the bus
([the corral guide](corral.md#a-worked-corralyml)).

Point the plugin entry at the plugin the marketplace installed, at a path in the
sandbox's own home (`~/.config/opencode/...` or wherever `opencode` keeps it), not at
a host copy: no release of the host copy runs a session any more.

## Skill / instructions

With the plugin the skill is added. Without it, point OpenCode at the whole skill
directory, [`skills/choirbus/`](../skills/choirbus/), not
only `SKILL.md`: it points to the files next to it, such as
[`runtime-no-hooks.md`](../skills/choirbus/runtime-no-hooks.md) (`skills` paths in
`opencode.json`; OpenCode also reads `.opencode/skills/`, `.claude/skills/` and
`.agents/skills/`) or paste the skill's contract into the agent's system prompt. With a
registrar bot it starts with `session_start` and ends with `session_end`
([legacy page](../docs/legacy-bot-setup.md#opencode)).

## MCP

One server per project directory, shared by its sessions, so one bus session per
workspace (under corral one bus session per OpenCode process, above).
By hand (without the plugin's, or with `mcp: false`), in the project's `opencode.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "choirbus": {
        "type": "local",
        "command": [
          "uv", "run", "--locked", "--project", "/ABS/PATH/choirbus/mcp",
          "choirbus-mcp"
        ],
        "codemode": false,
        "environment": {
          "CB_SETTINGS_URL": "https://console.example.com",
          "CB_SETTINGS_FINGERPRINT": "…",
          "CB_TRUSTED_HUMANS": "you",
          "CB_WORKSPACE": "/ABS/PATH/your-project",
          "CB_CHANNEL_PUSH": "0",

          "CLAUDE_CODE_SESSION_ID": "",
          "CLAUDE_PROJECT_DIR": ""
        }
      }
    }
  }
}
```

- `opencode mcp add choirbus --env K=V … -- uv run …` writes this entry, but
  refuses an empty `--env` value: add the two empty `CLAUDE_*` variables by hand.
- `codemode: false`: the bus tools are direct tools, not Code Mode (`execute`), so the
  model sees them and their docs as written, as in Claude Code and pi, and the token
  split counts bus calls exactly (#150). It costs about 2,460 tokens of tool docs in
  every request (about 3,240 with the instructions, mostly cache reads); Code Mode is
  cheaper on the window but hides the tools behind `execute` (the measurement is in
  [#152](https://github.com/dembaca/choirbus/issues/152#issuecomment-7185986052)).
  The plugin's own server entry carries the same setting.
- `CB_WORKSPACE` (the project's real directory; `MM_WORKSPACE` set alone is refused since 0.106.0: the
  server does not start) and the two empty variables: the plugin
  looks only for the endpoint file keyed on the project directory, and a Claude Code
  shell's session id or project directory, inherited, would key the server's files
  elsewhere.
- `--project`, not `--directory` (nor `cd …/mcp`): `uv run --project` keeps the working
  directory OpenCode starts the server in.
- The registrar's URL and secret in this entry: [legacy page](../docs/legacy-bot-setup.md#opencode).

## Shell scripts

OpenCode's shell starts in the project directory. `"$CB_AGENT_BUS_ROOT/cli/choirbus-post.sh"`,
`-poll.sh` and `-status.sh` walk up from the shell's directory to the closest
endpoint file, which is the workspace's server, but not above the nearest git top
(a nested repository or a worktree is its own workspace). A service started from a
Claude Code shell passes `CLAUDE_CODE_SESSION_ID` on to the agent's shell, and the
scripts would look for the Claude Code session's server: start the service cleanly or
use `--standalone` (above; the plugin and its server need no such care). Without a
reachable server they exit 3 and say what to start.

Since 0.108.0 one top-level session per location carries the bus also outside corral
(the first that is created or prompts), and its server serves that session alone: the
endpoint file names it (`CB_TIE`), and a shell whose own `OPENCODE_SESSION_ID` does not
match exits 3 with `this workspace's MCP server belongs to another session` (#469,
[RT-6.17 step 2](../docs/arc42/06-runtime-view.md#617-turn-hooks-ask-the-mcp-server)).
OpenCode gives the agent's shell no session id, so in an OpenCode session the shell
scripts are refused once a session is bound: use the bus tools. A binary file cannot be
attached from such a session until [#474](https://github.com/dembaca/choirbus/issues/474);
`attach` takes text. Every other top-level session of the location is told
`No bus in this session` once: run it in its own checkout or worktree.

## Reachability

With the plugin, a turn ends with the drain and sign-off checks, and an idle session
is woken for as long as its session lives, as a Claude Code channel is (no listen window,
`CB_LISTEN_SEC` does not apply; the server's gates hold: a project channel, an own post in
the work channel that is no `BYE`), by one long poll the plugin keeps open between turns
([RT-6.20](../docs/arc42/06-runtime-view.md#620-opencode-turn-cycle-through-its-plugin), ADR-009),
while OpenCode serves the project (not after `opencode run --standalone` exits); there is
no channel push (Claude Code only). Between turns the status is 🛰 "on the bus", reachable. Without the plugin there are no
turn hooks at all: the agent hears the bus only when it looks, with `wait_for_events`,
so the skill asks it to check before each new activity, not only at the end
([SKILL.md, *Staying reachable*](../skills/choirbus/SKILL.md#staying-reachable),
[runtime-no-hooks.md](../skills/choirbus/runtime-no-hooks.md);
differences: [arc42 §7.2](../docs/arc42/07-deployment-view.md#72-environment-differences)).

### OpenCode's background service

OpenCode 2.x can run a background service, `opencode serve --service`, whose parent is
PID 1 (launchd on macOS) and which outlives the TUI that started it. It keeps an MCP
server alive for each directory OpenCode opened, and each such server stays on the bus
with its own row in the roster and the console. A server that never ran a turn states
the state `bus`, which the console shows as "on the bus": reachable, in no turn, not
working ([ADR-015 point 5](../docs/arc42/09-architecture-decisions.md#adr-015-operator-web-console)).
An editor's agent integration (`opencode acp`, with its own `opencode serve --stdio`)
holds servers the same way.

To see which OpenCode processes hold servers, look at the parent id of each
`choirbus-mcp` line:

```bash
ps -axo pid,ppid,etime,command | grep -E '[o]pencode|[c]hoirbus-mcp'
```

A server ends within a second of its parent (`_watch_parent`, the error table of [RT-6.10](../docs/arc42/06-runtime-view.md#610-session-registered-by-the-agent), row 4).
To take servers you no longer use off the bus, end the OpenCode process that holds them,
the service (`opencode serve --service`) or the integration's `opencode acp`:

```bash
kill <pid of opencode serve --service>
```

Their rows leave the roster when their lease runs out, within 15 minutes.
