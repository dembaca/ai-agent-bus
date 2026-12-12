# Environment variable names: the `CB_` prefix

## Purpose and status

Every environment variable this project defines gets the `CB_` prefix
(choirbus). A variable that exists only because of Mattermost gets `CB_MM_`.
The owner decided this on 2026-11-26 ([#169](https://github.com/dembaca/choirbus/issues/169)).

**Held to the code.** `scripts/doc-check.py` reads this page and the tree: failing
CI is a name the code reads that the page does not list, and a mapping whose old
name no code mentions (the registrar's kept names excepted).

**Status.** This page is the mapping and the rules. The renames came in one
pull request per component and shipped together as release 0.103.0: from then
on each component read the `CB_` names, with the old names as a fallback. The
release 0.106.0 (the removal release) takes the fallbacks out of every
component at once, in one pull request for #169: an old name is no longer read,
and set without its new name it refuses the start
([After the fallbacks go](#after-the-fallbacks-go-refuse-never-ignore)). Where
the [README configuration table](../README.md#configuration), the
[arc42 docs](arc42) and the adapter docs still name an old name, it is a name
that is refused.

The renames, in 0.103.0:

- the login service and `authd` ([#175](https://github.com/dembaca/choirbus/pull/175)),
  in `services/auth`, package `internal/envname`; the names of
  [their table](#the-login-service-and-authd-49);
- the MCP server (`mcp/src/choirbus/config.py`), the hooks,
  the shell scripts (`cli/choirbus-lib.sh`), the host installer and the `Needs:`
  grammar ([#180](https://github.com/dembaca/choirbus/pull/180));
- the central bridge ([#176](https://github.com/dembaca/choirbus/pull/176)),
  in `services/bridge`, `internal/config/env.go`; the names of
  [its table](#the-bridge-37);
- the OpenCode and pi plugins ([#181](https://github.com/dembaca/choirbus/pull/181)),
  `envFirst`/`fileFirst` in both files;
- the console ([#188](https://github.com/dembaca/choirbus/pull/188)),
  `console/server/src/console_server/config.py`; the names of
  [its table](#the-console-42).

The removal, in 0.106.0, by component (what each one shows:
[After the fallbacks go](#after-the-fallbacks-go-refuse-never-ignore)):

- the MCP server: `lookup` and `check` in `config.py`, the refusal
  `EnvRefused` (a subclass of `EnvConflict`) with its text from `refusal()`
  and the release in `REMOVED_IN`;
- the shell scripts and hooks: `cb_env` in `cli/choirbus-lib.sh`, whose
  `CB_ENV_NAMES` now also lists the settings only the MCP server reads, so the
  session-start hooks find an old one of those too;
- the login service and `authd`: `internal/envname`;
- the bridge: `internal/config/env.go` (`Env.Get`; the constant
  `oldNamesRemoved` that held the refusal in waiting is gone);
- the console: `_old_names()` in `console/server/src/console_server/config.py`
  (the old names are the keys of `RENAMED`), and `console/web/vite.config.ts`
  for `VITE_CONSOLE_API`;
- the OpenCode and pi plugins: `envFirst` and `EnvRefused` in both files.

## The rules

### Which prefix

- An `MM_` variable that exists only because of Mattermost (URLs, tokens, the
  team, channel names, bots, features only Mattermost has) becomes
  `CB_MM_<rest>`.
- The registrar's settings are not renamed: they go with the registrar
  (see [Goes with the registrar](#goes-with-the-registrar-9)).
- Every other `MM_` variable becomes `CB_<rest>`: NATS, the Keycloak login,
  the host, the bus itself, release keys, timings.
- `AUTH_X` (the login service) becomes `CB_AUTH_X`, `AUTHD_X` (its command
  line tool `authd`) becomes `CB_AUTHD_X`, `BRIDGE_X` becomes `CB_BRIDGE_X`,
  `CONSOLE_X` becomes `CB_CONSOLE_X`. A Mattermost part inside keeps its `MM`:
  `BRIDGE_MM_URL` becomes `CB_BRIDGE_MM_URL`.
- Names of other products keep their names: `HOME`, `PATH`, `CLAUDE_*`,
  `CORRAL_*`, `OPENCODE_*` and the like (see [Excluded names](#excluded-names)).

### The reading rule

Each component reads its variables like this:

1. It reads the new name, and only the new name.
2. An old name set without its new name refuses the start and names both
   (never a value), since 0.106.0; see
   [After the fallbacks go](#after-the-fallbacks-go-refuse-never-ignore).
   From 0.103.0 to 0.105.0 the old name was read instead, with one
   deprecation warning per process that named the new name.
3. If both names are set to different values, the component refuses to
   start and names both (never a secret's value). Both set to the same
   value pass, with one warning per process that the old name can go.
4. The fallbacks went in 0.106.0, the cutover release (the owner's decision of
   2026-11-28, which moved them from 0.105.0; 0.104.0 and 0.105.0 still read the
   old names), called *the removal release* below.

A shell script that cannot log a warning (a hook that must stay quiet,
`CB_ENV_QUIET=1`) writes it to `env-names.log` in its state directory
instead; a refusal goes into `CB_ENV_ERR`, and the hook decides what to show
(see below). Two cases differ, since no person set the old name there:

- A value the bus writes for itself (marked *internal* below) is still read
  under its old name alone, without a word, and never refused: an older
  writer of the bus may hand it over that way
  ([Values the bus writes for itself](#values-the-bus-writes-for-itself)).
- Inside a keyless sandbox, that is with `CB_BUS_MCP_ENDPOINT` or
  `MM_BUS_MCP_ENDPOINT` set, an old corral host session hook wrote the
  settings (the server names those hooks in one line, RT-6.18 step 15). A
  hook of 0.103.0 to 0.105.0 writes both names, equal: no warning. A hook
  before 0.103.0 wrote the old names only: they are refused as anywhere, and
  for a name the hook writes the refusal says where it came from.

Rule 3 holds in both: names that differ refuse.

What counts as set:

- **Empty counts as set.** A name that is in the environment with an empty
  value is set: an empty new name is set, an empty old name alone is
  refused, and an empty value next to a non-empty one is a disagreement
  (rule 3). Two
  settings give "empty" a meaning of its own, so anything else would turn
  them around: `MM_STATS_CHANNEL=""` switches the statistics off (`stats.py`,
  function `channel`).
- **An unexpanded placeholder: unset in the MCP server and the hooks, a
  refusal in the Go services and the console.** A value that is exactly
  `${NAME}` is a plugin manifest's placeholder that was not expanded. The MCP server,
  the hooks and the OpenCode and pi plugins start from a manifest, so there it counts
  as unset, as `env()` in `mcp/src/choirbus/config.py` does; every
  reader there uses that one helper, or its twin in the hooks and the plugins. An
  old name next to a placeholder in its new name is therefore an old name alone,
  and refused. A service
  without a plugin manifest — the Go services under `services/` and the
  console — therefore has only a deployment mistake there: read as unset, it
  would silently drop the setting, a pinned CA file for one, and the system
  roots would apply. Such a service refuses the start with an error that
  names the variable, never its value.
- **Three names for one setting.** Two settings have an alias today:
  `MATTERMOST_URL` for `MM_CHAT_URL` and `MATTERMOST_TOKEN` for
  `MM_BOT_TOKEN`. In 0.103.0 each of them has three names
  (`CB_MM_CHAT_URL`, `MM_CHAT_URL`, `MATTERMOST_URL` and `CB_MM_BOT_TOKEN`,
  `MM_BOT_TOKEN`, `MATTERMOST_TOKEN`). Every one of the three that is set
  must have the same value, or the component refuses to start and names the
  names that differ. Since 0.106.0 only the new name is read: an old one set
  without it refuses, and the refusal names the first old name that is set
  (`MM_CHAT_URL` before `MATTERMOST_URL`).

### Unknown names are warned about

The MCP server checks its environment at start (`config.unknown_names`): every
`CB_` name that this page does not list (and no other component's prefix
covers) becomes one warning line, `unknown setting CB_PROJECT_CHANNEL (did you
mean CB_MM_PROJECT_CHANNEL?)`, with the closest known name, the `CB_MM_` prefix
swap first. It shows in `bus_info`'s and `session_start`'s `warning` and once in
the session-start hook's line (RT-6.34 step 4). Names only, never a value.
An environment name may hold any character but `=`, so only names of the form
`[A-Z0-9_]{1,64}` are shown, and at most ten of them (`config.UNKNOWN_CAP`); the odd names
and those over the cap are counted in a last line, `and 3 more unknown CB_ settings`
(#269), so a host with many foreign `CB_` variables does not get a long line.
`tests/hooks/test_env_names.py` pins that every name this page lists is known to it.

### After the fallbacks go: refuse, never ignore

An old name that is simply no longer read fails open: an operator who did
not migrate loses the setting without a word, and for some settings that
switches a protection off. So from the removal release on, and for at least
one release after it, a component that finds an old name set **without** its
new name (empty counts as set) refuses to start and names both, never a
value:

    <OLD> is no longer read since 0.106.0; set <NEW> instead

With both names set, rule 3 of the reading rule still holds: different
values refuse, equal values pass with one warning per process that the old
name can go. The names of
[Goes with the registrar](#goes-with-the-registrar-9) are not touched.

### Renamed with a grace release

A setting renamed after the removal release keeps its old name readable for
one release, so no host loses it on the update (#671). The old name set alone
is read, with one notice per process that names the release that refuses it;
both names set with different values refuse the start, as in rule 3; equal
values pass with a notice that the old name can go. Never a value in a notice.

    <OLD> is read only until <x.y.z>, which refuses it: set <NEW> instead

The set is `config.GRACE` (and `GRACE_UNTIL`) in the MCP server, the same as
`CB_ENV_GRACE` and `CB_ENV_GRACE_UNTIL` in `cli/choirbus-lib.sh`; tests hold
them to one another. **It is empty since 0.114.0:** its one setting's grace
release, 0.113.0, is over. `MM_REGISTRAR_KEYS` (now `CB_RECORD_SIGNERS`) and the
console's `CB_CONSOLE_SERVE_REGISTRAR_KEYS` (now
`CB_CONSOLE_SERVE_RECORD_SIGNERS`) are refused like every old name, with the
release that stopped reading them:

    MM_REGISTRAR_KEYS is no longer read since 0.114.0; set CB_RECORD_SIGNERS instead

That release comes from `config.REMOVED_SINCE` in the MCP server (0.106.0 where
it names none), `cb_env_removed_since` in `cli/choirbus-lib.sh` and the console's
`RENAMED_LATER`; tests hold the first two to one another. The console still
serves the keys under the form's label `MM_REGISTRAR_KEYS` (RT-6.48), which the
host applies as `CB_RECORD_SIGNERS`: a label, no setting, so no settings
fingerprint changed with the rename.

Where each component shows it (built in 0.106.0):

- **The MCP server** does not start: the message goes to stderr, prefixed
  `choirbus:`, and `config.check()` puts every refused setting into one
  message, separated by `;`.
- **The shell scripts** (`cb_env` in `cli/choirbus-lib.sh`) put the text into
  `CB_ENV_ERR` and return 2; a script that sources the library without
  `CB_ENV_DEFER=1` writes `refused: <reason>` and exits 2.
- **The plugin's SessionStart hook** (`hooks/session-start-link.sh`), in a corral
  sandbox as anywhere,
  shows, as `systemMessage` and as `additionalContext`:
  `Choirbus is off in this session: <reason>. Its MCP server refuses to start until the setting is fixed; tell your human.`
  The other hooks stay silent: the session has no bus.
- **The login service and `authd`** refuse the start, also with the callout
  off, with exit code 2 and the message in their JSON log; `authd`'s
  directory commands exit 2 with the message on stderr before any request.
  Several old names set alone give one line each; an old name equal to its new
  one, one warning.
- **The bridge** stops at its start (`bridge: stopped`, exit code 1, the
  message in its JSON log).
- **The console server** refuses its start (`ConfigError`); a placeholder in a
  new name refuses as before. Its build refuses `VITE_CONSOLE_API` set alone
  or to a value other than `VITE_CB_CONSOLE_API`, and warns when the two are
  equal; the app reads `VITE_CB_CONSOLE_API` only.
- **The OpenCode and pi plugins**: `MM_AGENT_BUS_ROOT` set alone starts no
  server and gives no bus, and the reason is printed once. In an OpenCode
  user's `environment` for the server, `MM_WORKSPACE` or `MM_CHANNEL_PUSH`
  set alone or to a value other than its new name is reported once and no
  server is added.

The lines exactly as they come, for one old name set alone (other names alike;
several in the MCP server's message are joined by `; `). The MCP server does not start,
so no bus tool answers in that session, `bus_info` included: the line is in the
harness's log of its MCP servers, and in Claude Code also the hook's message.

| Where | The line | Pinned by |
|---|---|---|
| Claude Code, in the terminal and the agent's context (the SessionStart hook) | `Choirbus is off in this session: MM_TRUSTED_HUMANS is no longer read since 0.106.0; set CB_TRUSTED_HUMANS instead. Its MCP server refuses to start until the setting is fixed; tell your human.` | `tests/hooks/test_env_names_shell.py`, `test_the_session_start_link_hook_says_why_the_bus_is_off` (its start and the reason) |
| The MCP server, on stderr, exit 1 (Claude Code, OpenCode, pi, Cursor) | `choirbus: MM_TRUSTED_HUMANS is no longer read since 0.106.0; set CB_TRUSTED_HUMANS instead` | `mcp/tests/test_env_names.py`, `test_a_protective_setting_under_its_old_name_alone_refuses_the_start` (the reason and exit 1, not the prefix) |
| OpenCode, once, no server added | `[choirbus] MM_AGENT_BUS_ROOT is no longer read since 0.106.0; set CB_AGENT_BUS_ROOT instead`; in a user `environment`, `[choirbus] MM_WORKSPACE is no longer read since 0.106.0; set CB_WORKSPACE instead` | `opencode/test/plugin.test.ts`, "an old MM_AGENT_BUS_ROOT alone starts no bus, and says why once" and "a user's environment with an old name alone, or differing, adds no server" |
| pi, once, no server added | `[choirbus] MM_AGENT_BUS_ROOT is no longer read since 0.106.0; set CB_AGENT_BUS_ROOT instead` | `pi/test/extension.test.ts`, "an old MM_AGENT_BUS_ROOT alone registers no MCP server" (the reason, not the prefix) |
| The login service, JSON on stdout, exit 2 | `{"time":"…","level":"ERROR","msg":"configuration","err":"AUTH_BRAKE_FILE is no longer read since 0.106.0; set CB_AUTH_BRAKE_FILE instead"}` | `services/auth/cmd/authd/main_test.go`, `TestRunRefusesAnOldNameAlone` (the reason and exit 2, not the record) |
| `authd dir`, on stderr, exit 2 | `authd dir: AUTHD_DIR_CA_FILE is no longer read since 0.106.0; set CB_AUTHD_DIR_CA_FILE instead`, then `(authd dir -h shows the usage)` | `services/auth/internal/dircli/dircli_test.go`, `TestOldNamesRefuse` (the reason) |
| The bridge, JSON on stderr, exit 1 | `{"time":"…","level":"ERROR","msg":"bridge: stopped","error":"BRIDGE_HOMES is no longer read since 0.106.0; set CB_BRIDGE_HOMES instead"}` | `services/bridge/internal/config/env_test.go`, `TestEveryOldNameAloneRefusesLoad` (the reason; the log record is not pinned) |
| The console server, on stderr, exit 1 | `console: CONSOLE_PUBLIC_URL is no longer read since 0.106.0; set CB_CONSOLE_PUBLIC_URL instead` | `console/server/tests/test_config.py`, `test_an_old_name_alone_refuses_the_start` (the reason; the `console:` line is not pinned) |

Two exceptions, both values the bus wrote and no person set:

- **Internal values** (marked *internal* in the tables, `config.INTERNAL` and
  `CB_ENV_INTERNAL`) are still read under their old name alone, quietly and
  never refused; names that differ still refuse. Among them are
  `MM_BUS_ENDPOINT` and `MM_BUS_KEY`, which the plugins read, and
  `MM_BUS_MCP_ENDPOINT`, which an old corral host hook sets.
- **Files the bus wrote** are read as before: either spelling, the last line
  winning (`config.value`, `cb_kv`, `cb_load_env_file`); see
  [Values the bus writes for itself](#values-the-bus-writes-for-itself).

Nothing deletes the corral hooks a host installed (`adapters/corral.md`), so on
a host whose hooks predate 0.103.0 they still write the old names alone into
the sandbox: that session gets no bus, and the refusal names both. For a
setting those hooks wrote there (the chat, bot, team, channel, kind, push,
stats channel and human settings: `config.HOOK_WRITTEN`, `CB_ENV_HOOK_WRITTEN`
in the shell; the hooks are deleted, so the set is pinned as it was and a test
holds both to one list) in a keyless sandbox, the refusal ends with
`(an old corral host hook wrote it here, from a release before 0.103.0: remove the mm-bus entries under preStart and postEnd in ~/.config/corral/config.yml)`;
any other old name there (one an env grant passes in) gets the plain refusal.
Equal names there pass without a warning.

These settings weaken a protection when an old name is ignored; they are the
reason for the rule and its tests name each of them:

- `MM_RELEASE_SIGNERS`: up to 0.105.0, without it and without a pinned signers
  file an update installed without a signature check; since 0.106.0 nothing
  reads it (the installer went), but its old name still refuses. Since nothing on
  a host reads `CB_RELEASE_SIGNERS` or `CB_RELEASE_URL` either (`config.UNREAD`,
  `CB_ENV_UNREAD` in the shell lib, one set), the refusal for `MM_RELEASE_SIGNERS`
  and `MM_RELEASE_URL` reads `<OLD> is no longer read since 0.106.0, and nothing
  on a host replaces it: remove it` instead of naming the new name.
- `MM_TRUSTED_HUMANS`, `MM_TRUSTED_HUMAN_USER_IDS`, `MM_OWNER`,
  `MM_OWNER_USER_ID`, `MM_RESPONSIBLE_HUMAN`: who may approve; without them
  other rules decide who is trusted.
- `MM_NATS_CA_FILE`, `AUTH_NATS_CA_FILE`, `CONSOLE_NATS_CA_FILE`,
  `BRIDGE_CA_FILE`, `AUTHD_DIR_CA_FILE`: the pinned certificate authority;
  without it the system's roots count.
- `AUTH_BRAKE_FILE` (the emergency brake), `AUTH_DIRECTORY_IMPORTED` (guards
  the directory on NATS after the import), `AUTH_APPROVER_GROUP`,
  `AUTH_OPERATOR_GROUP`, `AUTH_DIRECTORY_ADMIN_GROUP`,
  `AUTH_KEYCLOAK_AUDIENCE`, `AUTH_NAME_BINDING`, `CONSOLE_OPERATOR_GROUP`:
  the login service's and the console's checks of who may do what.

The rule covers every renamed name, not only these. A few more change
behaviour silently when ignored without weakening a protection, for example
`MM_LOGIN_NKEY` set to `host` for a session with a bot: it falls back to an
ephemeral key, and the session loses its name across a restart (#163). A
session without a bot keeps `host` by default since #412. The refusal catches those too.

`MM_REGISTRAR_KEYS` (the pinned keys) is not on the list: it became
`CB_RECORD_SIGNERS` in 0.113.0, its old name read for one release (see
[Renamed with a grace release](#renamed-with-a-grace-release)).

### Lists of names

Some code does not read one name but keeps a list of them: what may pass to
a child process, what must never pass, what is unset or removed after use.
A list that knows only one spelling either lets the other one through (a
deny or unset list) or drops it (an allow or pass list). So in 0.103.0
**every such list carried both the old and the new name**, and a pattern
that matches `MM_` names also matches `CB_` names. In the removal release
the old names leave the pass lists (the one there was, `mm_registrar_release`'s for
the release record check, went with that check in plan B piece 14d), but
stay in the deny and unset lists for as long as the refusal above lasts: a
deny entry too many costs nothing. The old-to-new maps themselves
(`config.RENAMED` in the MCP server, `CB_ENV_NAMES` in the shell, `RENAMED`
in the console, the tables in `internal/envname` and in the bridge's
`internal/config`) stay as the lists of the refused names.

A list that is only read through the reading rule (`config.env` in the MCP
server) names the new name only: the reading rule finds, and refuses, the
old name. Those are `TRUSTED_VARS`, `SANDBOX_MARKERS` and `WORKSPACE_VARS`
below.

The lists, by the symbol or line that holds them:

| List | Where | What it does |
|---|---|---|
| `CB_ENV_NAMES` | `cli/choirbus-lib.sh` | every setting the scripts and hooks read, each new name with its old ones, and since 0.106.0 also the settings only the MCP server reads, so the shell refuses their old names too; a test holds it to `RENAMED` in `config.py` |
| `cb_load_env_file` | `cli/choirbus-lib.sh` | the session file keys a script takes into its environment: either spelling read, exported under the new name only since 0.106.0 (`cb_env_set` unsets the old ones) |
| `TRUSTED_VARS` | `mcp/src/choirbus/owners.py` | the trust settings; read through the reading rule, new names only |
| `SANDBOX_MARKERS` | `mcp/src/choirbus/sandbox.py` | the names that say "inside a sandbox"; read through the reading rule, new names only |
| `WORKSPACE_VARS` | `mcp/src/choirbus/session_file.py` | where the workspace comes from; read through the reading rule, new names only |
| the test rig's filter | `testrig/src/bus_testrig/bus.py`, function `_clean_env` | drops every inherited `CB_`, `MM_` and `MATTERMOST_` name |
| the plugins' server environment | `opencode/plugin/choirbus.ts`, function `addMcp`; `pi/choirbus.ts`, function `mcpConfig` | what the plugins hand the MCP server they start: `CB_WORKSPACE` and `CB_CHANNEL_PUSH`, new names only since 0.106.0 |

The registrar's names (`MM_REG_SECRET`, `MM_REG_SECRET_GOPASS`,
`MM_REG_BOT_NAME` and the others of
[Goes with the registrar](#goes-with-the-registrar-9)) keep their names, so
their entries in these lists stay as they are and get no new spelling.

### Values the bus writes for itself

Values the bus sets for its own children or writes into its own files
(marked *internal* in the tables, and the keys in
[the session files](#keys-in-the-session-files-19)) are written under **both**
names from 0.103.0 on, so a reader of the old version still finds them, and every
reader accepts either name. In the environment the new name is read, and an
internal value under its old name alone is still taken, quietly (the reading
rule's exception). In a file the bus wrote, the last line of either
spelling wins and keys that differ never refuse: a downgraded writer
appends its old key after the new one, and the later line is the true one
(`config.value` in the MCP server, `cb_kv` and `cb_load_env_file` in
`cli/choirbus-lib.sh`; `session_file.parse` keeps each key at its last line). A server, a
hook and a sweep of different versions meet during an update, and a kept
session file lives up to a day. This holds for:

- the session files, `session_file.py:328-340` (including the alias keys
  `MATTERMOST_URL` and `MATTERMOST_TOKEN`);
- the endpoint files `endpoint-*.env`, written in `hookapi.py:328-331`
  (`MM_BUS_ENDPOINT`, `MM_BUS_KEY`, `MM_BUS_PID`, `MM_BOT_USER_ID`,
  `MM_BUS_CLIENT`): an old `cli/choirbus-sweep.sh:271` must still find
  `MM_BUS_PID`, the OpenCode and pi plugins take `CB_BUS_ENDPOINT`/`CB_BUS_KEY`
  or their old spellings from them, the last line of either winning.

Writing both names doubles every secret that travels this way, so the
[lists of names](#lists-of-names) had to hold both before the writers did.

**In the removal release the writers above still write both names**: an
older sweep or kept session file may meet one of
0.106.0 during an update. They go to the new name only in a later release.
What the bus hands a process of its own version is new names only since
0.106.0, since such a reader no longer reads the old ones:

- the variables set for children (`config.put` in the MCP server and
  `cb_env_set` in `cli/choirbus-lib.sh`; they unset the old names, so none
  inherited is left to disagree);
- the server entry the OpenCode and pi plugins write (OpenCode's
  `environment`: `CB_WORKSPACE` and `CB_CHANNEL_PUSH`).

The readers of the internal values still accept the old name alone in that
release, since a value the bus wrote itself is no setting a person could
lose.

### Collision check

The tables below map 158 old names (each name counted once) to new names;
10 more keep their names and go with the registrar. The check for this page
found:

- No new name was in use in the repository before the rename: no `CB_`
  name existed. The built components' new names are the ones in these
  tables.
- No two old names map to one new name, with two deliberate exceptions.
  `MATTERMOST_URL` is today an alias of `MM_CHAT_URL`, and `MATTERMOST_TOKEN`
  an alias of `MM_BOT_TOKEN`. Each pair is one setting already, so each maps
  to one new name, and the alias is dropped with the fallbacks.
- No new `CB_X` equals a new `CB_MM_X`, `CB_AUTH_X`, `CB_BRIDGE_X` or
  `CB_CONSOLE_X` name.

## The tables

Columns: the old name, the new name, whether the variable is
Mattermost-specific, where it appears, and a note. "Where it appears" lists
every file outside the tests that names it: it reads it, sets it, passes it
on, or names it in a comment or a message. The rename touches each of them. Paths without a
directory in the first two tables are in `mcp/src/choirbus/`.
A name read by several components appears in each component's table, since
each component's pull request renames its own reads.

### The MCP server and the plugin (60)

| Old name | New name | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `MM_ACK_WAIT_SEC` | `CB_ACK_WAIT_SEC` | no | `askroute.py`, `lease.py`, `life.py`, `receipt.py` | |
| `MM_AGENT_KIND` | `CB_AGENT_KIND` | no | `attest.py`, `client.py`, `server.py`, `stats.py` | session or autonomous |
| `MM_ASK_REMIND_SEC` | `CB_ASK_REMIND_SEC` | no | `remind.py` | |
| `MM_ASK_ROUTE` | `CB_ASK_ROUTE` | no | `askroute.py`, `server.py` | |
| `MM_ASK_ROUTE_WAIT_MIN` | `CB_ASK_ROUTE_WAIT_MIN` | no | `askroute.py` | |
| `MM_BOT_TOKEN` | `CB_MM_BOT_TOKEN` | yes | `client.py`, `compose.py`, `registration.py`, `sandbox.py`, `server.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-status.sh`, `cli/choirbus-sweep.sh`, `testrig/src/bus_testrig/bus.py` | |
| `MATTERMOST_TOKEN` | `CB_MM_BOT_TOKEN` | yes | `client.py`, `server.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-status.sh`, `cli/choirbus-sweep.sh` | alias of `MM_BOT_TOKEN` today; dropped with the fallbacks |
| `MM_BOT_USER_ID` | `CB_MM_BOT_USER_ID` | yes | `client.py`, `hookapi.py`, `lease.py`, `nats_port.py`, `owners.py`, `server.py`, `session_file.py`, `stats.py`; `cli/choirbus-lib.sh`, `cli/choirbus-listen.sh`, `cli/choirbus-status.sh`, `cli/choirbus-statusline.sh`, `cli/choirbus-sweep.sh` | |
| `MM_BOT_USERNAME` | `CB_MM_BOT_USERNAME` | yes | `client.py`, `nats_port.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-listen.sh`, `cli/choirbus-statusline.sh`, `cli/choirbus-sweep.sh` | |
| `MM_BRIDGE_BOT` | `CB_MM_BRIDGE_BOT` | yes | `compose.py`, `lease.py`, `nats_port.py` | the bridge's Mattermost bot account |
| `MM_BUS_ENDPOINT` | `CB_BUS_ENDPOINT` | no | `hookapi.py`, `sandbox.py`; `cli/choirbus-lib.sh` | internal: the hook API, set by the host hook |
| `MM_BUS_KEPT_SID` | `CB_BUS_KEPT_SID` | no |  | internal |
| `MM_BUS_KEY` | `CB_BUS_KEY` | no | `hookapi.py`; `cli/choirbus-lib.sh` | internal |
| `MM_BUS_MCP_ENDPOINT` | `CB_BUS_MCP_ENDPOINT` | no | `sandbox.py`; `cli/choirbus-lib.sh`, `cli/choirbus-statusline.sh` | internal |
| `MM_BUS_UNAVAILABLE` | `CB_BUS_UNAVAILABLE` | no | `sandbox.py` (the guard, RT-6.18 step 15); | internal |
| `MM_CHANNEL` | `CB_MM_CHANNEL` | yes | `client.py`, `compose.py`, `homes.py`, `port.py`, `server.py`, `session_file.py`, `websocket_inbox.py`; `cli/choirbus-lib.sh`, `cli/choirbus-poll.sh`, `cli/choirbus-post.sh`, `testrig/src/bus_testrig/bus.py` | the lobby's channel name |
| `MM_CHANNEL_ID` | `CB_MM_CHANNEL_ID` | yes | `client.py`, `homes.py`; `cli/choirbus-lib.sh` | |
| `MM_CHANNEL_PUSH` | `CB_CHANNEL_PUSH` | no | `channel.py`, `server.py`; `cli/choirbus-lib.sh`, `testrig/src/bus_testrig/bus.py` | Claude Code's channel mode, not a Mattermost channel |
| `MM_CHAT_URL` | `CB_MM_CHAT_URL` | yes | `client.py`, `compose.py`, `release.py`, `server.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-status.sh`, `testrig/src/bus_testrig/bus.py` | |
| `MATTERMOST_URL` | `CB_MM_CHAT_URL` | yes | `client.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-status.sh` | alias of `MM_CHAT_URL` today; dropped with the fallbacks |
| `MM_CROWN_BEAT_SEC` | `CB_CROWN_BEAT_SEC` | no | `lease.py` | the bridge reads it too ([its table](#the-bridge-37), #597) |
| `MM_CROWN_LEASE_SEC` | `CB_CROWN_LEASE_SEC` | no | `lease.py`, `life.py` | |
| `MM_HEARTBEAT_SEC` | `CB_HEARTBEAT_SEC` | no | `lease.py` | |
| `MM_LEASE_SEC` | `CB_LEASE_SEC` | no | `departed.py`, `lease.py`, `life.py`; `cli/choirbus-lib.sh`, `cli/choirbus-status.sh` | |
| `MM_LISTEN_COORD_SEC` | `CB_LISTEN_COORD_SEC` | no | `turnend.py`; `hooks/hooks.json`, `hooks/stop-inbox-check.sh` | |
| `MM_LISTEN_DIGEST_SEC` | `CB_LISTEN_DIGEST_SEC` | no | `channel.py`, `server.py`; `cli/choirbus-listen.sh` | |
| `MM_LISTEN_SEC` | `CB_LISTEN_SEC` | no | `turnend.py`; `hooks/hooks.json`, `hooks/stop-inbox-check.sh` | |
| `MM_LOGIN_CLIENT_ID` | `CB_LOGIN_CLIENT_ID` | no | `compose.py`, `login.py` | |
| `MM_LOGIN_ISSUER` | `CB_LOGIN_ISSUER` | no | `compose.py`, `login.py` | |
| `MM_LOGIN_NKEY` | `CB_LOGIN_NKEY` | no | `login.py` | |
| `MM_NATS_CA_FILE` | `CB_NATS_CA_FILE` | no | `compose.py`, `natsbus.py` | |
| `MM_NATS_HOMES` | `CB_NATS_HOMES` | no | `compose.py`, `lease.py`, `nats_port.py`, `server.py` | The channels over NATS: homes, and the guests and the lobby the hello asks for (plan B piece 12, RT-6.22 step 7) |
| `MM_NATS_MEMORY` | `CB_NATS_MEMORY` | no | `compose.py` | |
| `MM_NATS_URL` | `CB_NATS_URL` | no | `compose.py` | |
| `MM_OWNER` | `CB_OWNER` | no | `attest.py`, `client.py`, `compose.py`, `owners.py`, `permission.py`; `cli/choirbus-lib.sh` | human names; the NATS side reads them too |
| `MM_OWNER_USER_ID` | `CB_MM_OWNER_USER_ID` | yes | `client.py`, `owners.py`, `permission.py` | a Mattermost user id |
| `MM_PROJECT_CHANNEL` | `CB_MM_PROJECT_CHANNEL` | yes | `client.py`, `config.py`, `port.py`, `server.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-poll.sh`, `cli/choirbus-post.sh` | |
| `MM_PROJECT_CHANNEL_ID` | `CB_MM_PROJECT_CHANNEL_ID` | yes | `client.py`, `homes.py`, `hookapi.py`; `cli/choirbus-lib.sh` | |
| `MM_PROPS_PREFIX` | `CB_PROPS_PREFIX` | no | `a2a.py`, `compose.py`, `nats_port.py`, `natsbus.py`, `server.py`; `services/bridge/internal/config/config.go`, `services/bridge/internal/message/message.go`, `services/bridge/internal/mirror/mirror.go`, `services/bridge/internal/reader/reader.go` | one setting of the whole bus: the NATS messages carry the same keys |
| `MM_REMIND_MAX_SEC` | `CB_REMIND_MAX_SEC` | no | `remind.py`, `stall.py` | |
| `MM_RESPONSIBLE_HUMAN` | `CB_RESPONSIBLE_HUMAN` | no | `attest.py`, `login.py`, `owners.py`, `profile.py`, `server.py`; `cli/choirbus-lib.sh` | |
| `MM_SESSION_KEEP_SEC` | `CB_SESSION_KEEP_SEC` | no | `client.py`, `server.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-sweep.sh` | |
| `MM_STALL_SEC` | `CB_STALL_SEC` | no | `stall.py` | |
| `MM_REGISTRAR_KEYS` | `CB_RECORD_SIGNERS` | no | `askroute.py`, `attest.py`, `client.py`, `config.py`, `debug.py`, `hostsettings.py`, `mandate.py`, `owners.py`, `release.py`, `served.py`; `cli/choirbus-lib.sh` | renamed in 0.113.0 (#671), the old name read in 0.113.0 with a notice and refused since 0.114.0 ([Renamed with a grace release](#renamed-with-a-grace-release)); the pinned public keys of the bridge's signed records. The console serves it under the label `MM_REGISTRAR_KEYS` (RT-6.48) |
| `MM_STATS_CHANNEL` | `CB_MM_STATS_CHANNEL` | yes | `server.py`, `stats.py`; `cli/choirbus-lib.sh`; `services/auth` (`internal/app/callout.go`) | the switch: `off` (also `none`, `0`, `false` or empty) counts nothing; the parts go on NATS under the login service's stats prefix. Since 0.110.0 no host posts to or reads the channel it names (#542): the name only says "off" or not; the login service's STATS import, which read the channel, is gone in 0.118.0 (ADR-032), and the login service still knows the name, so a set value is ignored, never a refusal |
| `MM_TEAM` | `CB_MM_TEAM` | yes | `client.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-poll.sh`, `testrig/src/bus_testrig/bus.py` | |
| `MM_TRUSTED_HUMAN_USER_IDS` | `CB_MM_TRUSTED_HUMAN_USER_IDS` | yes | `client.py`, `owners.py`, `permission.py`; | Mattermost user ids |
| `MM_TRUSTED_HUMANS` | `CB_TRUSTED_HUMANS` | no | `attest.py`, `client.py`, `compose.py`, `login.py`, `natsbus.py`, `owners.py`, `permission.py`, `profile.py`, `server.py`; `cli/choirbus-lib.sh`, `services/auth/internal/callout/service.go`, `services/auth/internal/directory/directory.go` | human names; the NATS side reads them too |
| `MM_TYPING_SEC` | `CB_MM_TYPING_SEC` | yes | `server.py` | Mattermost's typing indicator |
| `MM_WORKSPACE` | `CB_WORKSPACE` | no | `hookapi.py`, `session_file.py`; `cli/choirbus-lib.sh` | |
| `CB_AGENT_PROJECT` | `CB_AGENT_PROJECT` | no | `natsbus.py` | #413 (ADR-018): the hello's project word of the readable name — another word than the workspace's directory name, or empty for none; host-stated, unverified (the agent may write its own session's settings where the sandbox allows), and readable by every reader of the records |
| `MM_RELEASE_SIGNERS` | `CB_RELEASE_SIGNERS` | no | read by nothing since 0.106.0; refused as an old name (`config.py`, `cli/choirbus-lib.sh`) | also in the hooks table |
| `MM_RELEASE_URL` | `CB_RELEASE_URL` | no | read by nothing since 0.106.0; refused as an old name (`config.py`, `cli/choirbus-lib.sh`) | also in the hooks table |
| `CB_RECORDS_URL` | `CB_RECORDS_URL` | no | `release.py` | new with plan B piece 14b (#244): no old spelling; the bridge's address for the signed records, where the release notice reads `GET …/register/v1/release` and checks the bridge's signature; unset: off, the host's release check as before. Since plan B gate 6 also where the ask mode, mandate and debug records are read (`…/register/v1/{modes,mandates,debug}/<channel id>`, RT-6.25 step 8, RT-6.26 step 8, RT-6.31 step 2; unset: the registrar's as before; set but refused: none read). The attestations stay the registrar's |
| `CB_PLANB_TEST` | `CB_PLANB_TEST` | no | `config.py` (known, not read) | new with #244: no old spelling; plan B pieces switched on for tests. Since 0.118.0 every piece is on (ADR-032 point 1) and the MCP server reads it no more; the testrig still sets it, which does nothing |
| `CB_SETTINGS_URL` | `CB_SETTINGS_URL` | no | `hostsettings.py`, `server.py`, `lease.py` (the header's console link, RT-6.6 step 7) | new with release 0.110.0 (RT-6.48 step 8): no old spelling; the operator console's address, `https://` only; the MCP server fetches `<address>/settings/v1` once at its start and fills the names not set by hand when the fingerprint matches. Unset: nothing is fetched, everything as before; 0.114.0 reads it for the last time, with a notice at every start that names the join (ADR-028 point 1), and a join URL beside it wins; 0.115.0 removes it |
| `CB_HOST` | `CB_HOST` | no | `config.py` (`REMOVED`) | new with release 0.112.0 (#653), removed in 0.114.0 (ADR-028, RT-6.49): set, also empty, it refuses the start in one line that names `CB_JOIN_URL` and `choirbus join`, never its value; still a known name, so it is never reported as unknown |
| `CB_JOIN_URL` | `CB_JOIN_URL` | no | `hostjoin.py`, `joinfile.py` | new with release 0.114.0 (ADR-028, RT-6.51): no old spelling; the join URL `https://<console>/join[/<home>][?owner=<username>]`, read only where the person's join file (`~/.config/choirbus/join.json`, written by `choirbus join` at the host's terminal) is missing; its `?owner=` is the expected owner where the harness keeps the login's code from the model (since 0.116.0, ADR-028's amendment of 2026-12-11), else the responsible human is set by hand beside it (a cloud session, Cursor, Codex, Vibe). From the person's shell profile or corral's environment grant, never from a file the agent can write; no fragment |
| `CB_SETTINGS_FINGERPRINT` | `CB_SETTINGS_FINGERPRINT` | no | `hostsettings.py`, `server.py` | new with release 0.110.0 (RT-6.48 step 9): no old spelling; the fingerprint the operator handed out by another way than the console, 64 hex characters, or two comma-separated (the current and the next) during a rotation; from 0.114.0 also `tls-only` alone, the person's choice to follow the console without a fingerprint (RT-6.48 step 19); anything else refuses. Set, it comes before the operator's TXT record at `_choirbus.<host>` (RT-6.48 step 18, ADR-028); unset, the record gives the fingerprint. Never the computed value `bus_info` shows |
| `CB_RUNNING_COMMIT` | `CB_RUNNING_COMMIT` | no | `pins.py`, `release.py`, `hostsettings.py` | new with release 0.110.0 (RT-6.20 and RT-6.27 step 1): no old spelling; set by an OpenCode or pi package, never by a person: the commit it started the MCP server from, from the package's own `build-info.json`; a checkout's entry sets it empty. Only exactly 40 lower-case hex digits count, another form is ignored with a log line. `bus_info.settings.pin` then compares tag and commit (RT-6.48 step 13), and the start check (`pins.check`) refuses a server whose installed commit is another and treats a server without an install record as a package |

#### Why the channel names get `CB_MM_` and `BRIDGE_HOMES` does not

`MM_CHANNEL` (the lobby) and `MM_PROJECT_CHANNEL` (the home and the guest
channels) name homes, and so does `BRIDGE_HOMES`. The first two are settings
of the Mattermost adapter: `client.py` reads them together with `MM_TEAM`,
and the MCP server resolves them in that
Mattermost team to the channel ids `MM_CHANNEL_ID` and
`MM_PROJECT_CHANNEL_ID`. A session that runs over NATS still gets its home
and lobby from that adapter: `compose.py` wraps the Mattermost adapter in the
NATS port and hands it the adapter's channel names, and `MM_NATS_HOMES` only
picks which of them run over NATS. There is no way today to name a home
without a Mattermost channel, so the two are Mattermost settings.
`BRIDGE_HOMES` is the bridge's choice of which homes it mirrors; its values
are home names on both sides, and the setting is about mirroring, not about
Mattermost. Once a home can exist without Mattermost, the two channel
settings need a `CB_` name that is not about Mattermost; that is a change of
its own, not part of this rename.

### Hooks and scripts (11)

These live in `cli/` and `hooks/`. The scripts also read most names of the table
above; those are renamed there (the corral host hooks' rows went with the hooks, plan B
piece 14d step 4a).

| Old name | New name | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `MM_AGENT_SESSION_FILE` | `CB_AGENT_SESSION_FILE` | no | `cli/choirbus-lib.sh` | |
| `MM_BOT_TOKEN_FD` | `CB_MM_BOT_TOKEN_FD` | yes | `cli/choirbus-lib.sh`, `cli/choirbus-status.sh` | internal: hands the token to a helper on a file descriptor |
| `MM_BUS_DEADLINE` | `CB_BUS_DEADLINE` | no | `cli/choirbus-lib.sh`, `hooks/after-compact.sh`, `hooks/stop-inbox-check.sh`, `hooks/turn-status.sh` | internal; set by `hooks/stop-inbox-check.sh`, `hooks/after-compact.sh` |
| `MM_BUS_HOOK_DISPATCH` | `CB_BUS_HOOK_DISPATCH` | no |  | |
| `MM_BUS_HOST_DIR` | `CB_BUS_HOST_DIR` | no | `cli/choirbus-lib.sh` | |
| `MM_BUS_MAX_TIME` | `CB_BUS_MAX_TIME` | no | `cli/choirbus-lib.sh`, `cli/choirbus-poll.sh`, `cli/choirbus-post.sh`, `cli/choirbus-statusline.sh`, `hooks/stop-inbox-check.sh` | |
| `MM_BUS_UPLOAD` | `CB_BUS_UPLOAD` | no | `cli/choirbus-lib.sh`, `cli/choirbus-post.sh` | internal; set by `cli/choirbus-post.sh` |
| `MM_LISTEN_POLL_SEC` | `CB_LISTEN_POLL_SEC` | no | `cli/choirbus-listen.sh` | |
| `MM_RELEASE_SIGNERS` | `CB_RELEASE_SIGNERS` | no | read by nothing since 0.106.0; refused as an old name (`config.py`, `cli/choirbus-lib.sh`) | |
| `MM_RELEASE_URL` | `CB_RELEASE_URL` | no | read by nothing since 0.106.0; refused as an old name (`config.py`, `cli/choirbus-lib.sh`) | |
| `MM_TEAM_ID` | `CB_MM_TEAM_ID` | yes | `cli/choirbus-lib.sh`, `cli/choirbus-sweep.sh` | |

#### Keys in the session files (19)

These are keys in the files the bus writes into the host's state directory
(`KEY=value` lines), not variables a person sets. A kept session file lives
up to a day, so in 0.103.0 the writer writes both keys and the readers take
either (see [Values the bus writes for itself](#values-the-bus-writes-for-itself)).

| Old key | New key | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `MM_BUS_CLIENT` | `CB_BUS_CLIENT` | no | `hookapi.py` | |
| `MM_BUS_HOST_PID` | `CB_BUS_HOST_PID` | no | `cli/choirbus-sweep.sh` | |
| `MM_BUS_HOST_START` | `CB_BUS_HOST_START` | no |  | |
| `MM_BUS_PID` | `CB_BUS_PID` | no | `hookapi.py`; `cli/choirbus-sweep.sh` | |
| `MM_CLAUDE_SID` | `CB_CLAUDE_SID` | no |  | in `claude-sid.env` |
| `CB_COPIED_FROM` | `CB_COPIED_FROM` | no | `session_file.py`; `cli/choirbus-sweep.sh` | new with plan B piece 2b: no old spelling, in `copied-<name>.env`, one line per bot id copied from (RT-6.2 step 9); the sweep ties a NATS name to its bots by it (RT-6.1 step 7) |
| `CB_APPENDED` | `CB_APPENDED` | no | `session_file.py` | new with plan B piece 14c-1c: no old spelling, in `copied-<name>.env`, a counter claim appended whole to the name's `stats-` file whose removal failed, written when an open takeover is narrowed to its counters (`CB_MOVING`): the claim is removed later, never appended again (RT-6.2 step 9) |
| `CB_APPENDING` | `CB_APPENDING` | no | `session_file.py` | new with plan B piece 14c-1b: no old spelling, in `copied-<name>.env`, `<claim file>:<size>`: an append of a counter claim into the name's `stats-` file, journaled before it, so the next start tells a done append from one a kill cut short (RT-6.2 step 9) |
| `CB_TAKING` | `CB_TAKING` | no | `session_file.py` | new with plan B piece 14c-1b: no old spelling, in `copied-<name>.env`, the key whose state the name is taking over; written before the copy, removed after it, so a start finds a takeover a kill interrupted and finishes it (RT-6.2 step 9) |
| `CB_MOVING` | `CB_MOVING` | no | `session_file.py` | new with plan B piece 14c-1c: no old spelling, in `copied-<name>.env`, the key whose counters the name still has to move: a takeover whose counter move a claim left behind kept open, narrowed from `CB_TAKING` while the name runs on, so a later start moves only the counters (RT-6.2 step 9) |
| `CB_TAKEN_BY` | `CB_TAKEN_BY` | no | `session_file.py`; `cli/choirbus-sweep.sh` | new with plan B piece 14c-1: no old spelling, in `copied-<name>.env`, the name of the later start of the session that took the name's state over (RT-6.2 step 9); the sweep ties such a name to no bot (RT-6.1 step 7) |
| `CB_TIE` | `CB_TIE` | no | `session_file.py` | new with plan B piece 14c-1: no old spelling, in `copied-<name>.env`, `<harness>:<16 hex>` (`claude`, `opencode`, `pi` or `workspace`, then sha1 of the session id or the workspace, as `keyed_path` hashes it): which session the name served, for the takeover at its next start (RT-6.2 step 9) |
| `MM_KEPT_CLAUDE_SID` | `CB_KEPT_CLAUDE_SID` | no | `cli/choirbus-lib.sh` | |
| `MM_KEPT_WORKDIR` | `CB_KEPT_WORKDIR` | no | `cli/choirbus-lib.sh` | |
| `MM_SERVER_ENDED` | `CB_SERVER_ENDED` | no | `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-sweep.sh` | |
| `CB_SESSION_NONCE` | `CB_SESSION_NONCE` | no | `session_file.py` | new in 0.103.0: no old spelling, in `nonce-<uid>.env` (#163) |
| `MM_AGENT_ALIAS` | `CB_AGENT_ALIAS` | no | `hookapi.py`; `cli/choirbus-lib.sh` (`cb_agent_alias`), `cli/choirbus-statusline.sh` | new with #413 (ADR-018): in the endpoint file, the readable name the session's own record states, shown beside the NATS name by the status line; never a key of anything |
| `CB_STATE_KEY` | `CB_STATE_KEY` | no | `hookapi.py`; `cli/choirbus-lib.sh`, `cli/choirbus-sweep.sh` | new with plan B piece 14 gate 8: no old spelling, in the endpoint file, the NATS name the server keys its kept state by (RT-6.2 step 9); the sweep keeps that name's files while `CB_BUS_PID` lives (RT-6.1 step 7); since piece 14c-1 `cb_state_key` keys the scripts' per-bot files by it, else by the `state_key` of `/v1/me`, else by the bot id |
| `MM_SESSION_PID` | `CB_SESSION_PID` | no | `client.py`, `session_file.py`; `cli/choirbus-sweep.sh` | |

The session files also carry variables from the first table
(`MM_BOT_TOKEN`, `MM_BOT_USERNAME`, `MM_BOT_USER_ID`, `MM_BUS_KEY` and
others). Those keys follow the same mapping and the same rule; their readers
include `cli/choirbus-statusline.sh`, which takes `MM_BOT_USERNAME` and
`MM_BOT_USER_ID` from the session file. The registrar's keys in them
(`MM_REG_BOT_NAME`, `MM_AGENT_PREFIX`, `MM_BOT_ATTESTATION`) keep their
names.

#### Shell variables that are not environment

These names look like settings but are globals inside the scripts: function
results, file names, the release check's state and the emoji constants of
`cli/choirbus-symbols.sh`. Nobody sets them from outside. The hooks pull
request renamed them by the same rule, without a fallback (each was the same
name with `MM_` for `CB_`):

- under `CB_MM_…`: `CB_MM_API_BODY`, `CB_MM_API_STATUS`;
- under `CB_…`: `CB_ANSWER`, `CB_AUTO_FILE`, `CB_AUTO_LOG`, `CB_BUS_BODY`,
  `CB_BUS_CHANNEL`, `CB_BUS_FROM`, `CB_BUS_PROJECT`, `CB_BUS_STATUS`,
  `CB_CREDS_FROM_FD`, `CB_CROWN`, `CB_CROWN_UNTIL`, `CB_HOLD_FILE`,
  `CB_HOOK_INPUT`, `CB_INBOX`, `CB_LISTENING`,
  `CB_SIGNOFF`, `CB_UPDATE`;
- kept: `BUS_KEY` (a shell local in the session-start hook, the bus's key passed
  from fd; it reaches the server as `CB_BUS_KEY`);
- new with the rename, the reading rule's own state in `cli/choirbus-lib.sh`:
  `CB_ENV_DEFER`, `CB_ENV_ERR`, `CB_ENV_HOOK_WRITTEN`, `CB_ENV_INTERNAL`, `CB_ENV_NAMES`,
  `CB_ENV_QUIET`, `CB_ENV_UNREAD` (#542), `CB_ENV_WARNED`, `CB_ENV_GRACE` and
  `CB_ENV_GRACE_UNTIL` (#671, the grace release);
- not renamed, they go with the registrar: `MM_UNREG_HTTP`,
  `MM_UNREG_TOKEN_HTTP`, `MM_UNREG_WHY` (unregistering a bot) and
  `MM_RR_KEYS`, `MM_RR_KID`, `MM_RR_STATUS`, `MM_RR_VERSION`, `MM_RR_WHY`
  (the registrar's release record).

### The login service and authd (61)

All in `services/auth/`. Its binary `authd` runs the service; its directory
commands read the two `AUTHD_` names and two of the service's names (noted).
Besides the files a row lists, every name here appears in the service's
rename table `internal/envname/envname.go`, which maps each new name to its
old one; `CB_AUTH_LDAP_ID_CLAIM` (#266), the three `CB_AUTH_CALLOUT_` names
(#652) the four `CB_AUTH_HOMES_` names and the two `CB_AUTH_REALM_` names (ADR-023) are new since the rename and give their own name as the old one, as the bridge's `CB_BRIDGE_MM_BOT_KEEP` does. One row
is not the service's own: `CB_MM_STATS_CHANNEL` is the MCP
server's setting, listed with it above, which the login service no longer reads
(its STATS import is gone, 0.118.0; the name stays known, so a set value is ignored).

| Old name | New name | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `AUTH_ACCOUNT` | `CB_AUTH_ACCOUNT` | no | `internal/app/callout.go` | |
| `AUTH_ADMIN_LISTEN_ADDR` | `CB_AUTH_ADMIN_LISTEN_ADDR` | no | `internal/app/callout.go` | |
| `AUTH_ADMIN_TLS_CERT_FILE` | `CB_AUTH_ADMIN_TLS_CERT_FILE` | no | `internal/app/callout.go` | |
| `AUTH_ADMIN_TLS_KEY_FILE` | `CB_AUTH_ADMIN_TLS_KEY_FILE` | no | `internal/app/callout.go` | |
| `AUTH_APPROVER_CLAIM` | `CB_AUTH_APPROVER_CLAIM` | no | `internal/app/callout.go` | |
| `AUTH_APPROVER_GROUP` | `CB_AUTH_APPROVER_GROUP` | no | `internal/app/callout.go` | |
| `AUTH_BRAKE_FILE` | `CB_AUTH_BRAKE_FILE` | no | `internal/app/callout.go` | |
| `AUTH_CONSOLE_CLIENT_ID` | `CB_AUTH_CONSOLE_CLIENT_ID` | no | `internal/app/callout.go`, `internal/callout/person.go` | |
| `AUTH_CONSOLE_METRICS` | `CB_AUTH_CONSOLE_METRICS` | no | `internal/app/callout.go`, `internal/callout/person.go`; the console's docs | the unattended metrics page's consumers (#158, RT-6.43 step 10): `true` or `false` |
| `AUTH_DIRECTORY_ADMIN_GROUP` | `CB_AUTH_DIRECTORY_ADMIN_GROUP` | no | `internal/app/callout.go` | |
| `AUTH_DIRECTORY_BUCKET` | `CB_AUTH_DIRECTORY_BUCKET` | no | `internal/app/callout.go` | |
| `AUTH_DIRECTORY_IMPORTED` | `CB_AUTH_DIRECTORY_IMPORTED` | no | `internal/app/callout.go`, `internal/admin/import.go`, `internal/directory/directory.go` | guards the directory on NATS after the import |
| `AUTH_ISSUER_SEED_FILE` | `CB_AUTH_ISSUER_SEED_FILE` | no | `internal/app/callout.go` | |
| `AUTH_JS_SEED_FILE` | `CB_AUTH_JS_SEED_FILE` | no | `internal/app/callout.go` | |
| `AUTH_JS_URL` | `CB_AUTH_JS_URL` | no | `internal/app/callout.go` | |
| `AUTH_KEYCLOAK_AUDIENCE` | `CB_AUTH_KEYCLOAK_AUDIENCE` | no | `internal/app/callout.go` | |
| `AUTH_KEYCLOAK_CLIENT_ID` | `CB_AUTH_KEYCLOAK_CLIENT_ID` | no | `internal/app/callout.go`, `internal/dircli/dircli.go` | also `authd` |
| `AUTH_KEYCLOAK_ISSUER` | `CB_AUTH_KEYCLOAK_ISSUER` | no | `internal/app/callout.go`, `internal/dircli/dircli.go` | also `authd` |
| `AUTH_KEYCLOAK_JWKS_URL` | `CB_AUTH_KEYCLOAK_JWKS_URL` | no | `internal/app/callout.go` | |
| `CB_AUTH_LDAP_ID_CLAIM` | `CB_AUTH_LDAP_ID_CLAIM` | no | `internal/app/callout.go`, `internal/token/config.go` | new with #266: no old spelling; the token claim with the LDAP entry's id, default `ldap_id`: a Mattermost LDAP account whose `auth_data` equals it is proven (RT-6.42 step 3) |
| `CB_AUTH_MEMBER_GROUP` | `CB_AUTH_MEMBER_GROUP` | no | `internal/app/callout.go`, `internal/callout/service.go`, `internal/admin/admin.go` | new with 0.118.0 (ADR-032 point 3): no old spelling; **required**, unset the login service refuses to start naming it: the Keycloak group (as the group mapper writes it, with or without a leading `/`) whose members may use the bus; an agent's token without it gets no credential (`login: not a member of the bus's group`), a console person without it is outside the login rule (RT-6.50 step 1) |
| `CB_AUTH_REALM_CLIENT_ID` | `CB_AUTH_REALM_CLIENT_ID` | no | `internal/app/callout.go`, `internal/realm/realm.go` | new with ADR-023: no old spelling; a confidential Keycloak client whose service account may only read the realm's users (`view-users`), for the orphan check (RT-6.50 step 7); with `CB_AUTH_REALM_SECRET_FILE`, both or neither; unset: the check answers 501 |
| `CB_AUTH_REALM_SECRET_FILE` | `CB_AUTH_REALM_SECRET_FILE` | no | `internal/app/callout.go` | new with ADR-023: no old spelling; the file with that client's secret, read once at the start |
| `CB_AUTH_HOMES_BRIDGES` | `CB_AUTH_HOMES_BRIDGES` | no | `internal/app/callout.go`, `internal/admin/homes.go` | new with ADR-023: no old spelling; the chat products a person may bind their own home to (RT-6.50 step 2), comma-separated, only `mattermost` today; unset: none, a person's home lives on NATS |
| `CB_AUTH_HOMES_PER_PERSON` | `CB_AUTH_HOMES_PER_PERSON` | no | `internal/app/callout.go`, `internal/admin/homes.go` | new with ADR-023: no old spelling; how many homes one person holds (RT-6.50 step 3), default 3; `0` turns making homes off, accepting an offer stays |
| `CB_AUTH_HOMES_PLANB` | `CB_AUTH_HOMES_PLANB` | no | `internal/app/callout.go`, `internal/admin/homes.go` | new with ADR-023: no old spelling; removed in 0.118.0 (ADR-032 point 1): set, also with a value that was valid, it refuses the login service's start in one line naming the setting; still a known name |
| `CB_AUTH_HOMES_RETIRED_TERM` | `CB_AUTH_HOMES_RETIRED_TERM` | no | `internal/app/callout.go`, `internal/admin/homes.go` | new with ADR-023: no old spelling; how long a retired home still counts against its owner's limit (RT-6.50 step 3), a Go duration, default `720h` |
| `CB_AUTH_BRIDGE_NKEY` | `CB_AUTH_BRIDGE_NKEY` | no | `internal/app/callout.go`, `internal/callout/bridge.go` | new with #318: no old spelling; the central bridge's public user nkey (the public half of its `CB_BRIDGE_NATS_SEED_FILE`); set, the bridge logs in through the callout and gets its rights per home from the directory (RT-6.39 step 7); unset, the bridge needs the static user of the fallback |
| `CB_AUTH_CALLOUT_BURST` | `CB_AUTH_CALLOUT_BURST` | no | `internal/app/callout.go`, `internal/callout/limit.go` | new with #652: no old spelling; the most requests one source may make at once in the auth callout's limit per source, default 30 |
| `CB_AUTH_CALLOUT_GATEWAYS` | `CB_AUTH_CALLOUT_GATEWAYS` | no | `internal/app/callout.go`, `internal/callout/limit.go` | new with #652: no old spelling; IPs and CIDRs that carry many clients (the HTTPS gateway in front of the NATS WebSocket listener, a known NAT), with 20 times the rate and burst; a wrong entry refuses the start |
| `CB_AUTH_CALLOUT_RATE` | `CB_AUTH_CALLOUT_RATE` | no | `internal/app/callout.go`, `internal/callout/limit.go` | new with #652: no old spelling; the auth callout's requests per second and source (an IPv4 address, an IPv6 /64), default 1; `0` turns the limit off |
| `CB_AUTH_ASKCARDS_PREFIX` | `CB_AUTH_ASKCARDS_PREFIX` | no | `internal/app/callout.go`, `internal/callout/perms.go`, `internal/consumers/streams.go`; `console/server` (`askcards.py`: a warning at start) | new with #667: no old spelling; only the default works for the console and the agents, which read `askcards` alone; the ask cards' subject prefix (stream `ASKCARDS`, `<askcards>.<home>.<agent>.<ask seq>`), default `askcards`; must differ from the subject, presence, stats, goals and request prefixes |
| `AUTH_LISTEN_ADDR` | `CB_AUTH_LISTEN_ADDR` | no | `internal/config/config.go` | |
| `AUTH_LOBBY` | `CB_AUTH_LOBBY` | no | `internal/app/callout.go`; a comment in `natsbus.py` | the lobby on NATS; must equal the sessions' `CB_MM_CHANNEL`. A session without a bot gets the lobby only from here: unset, the hello's lobby is not granted, the login service logs `CB_AUTH_LOBBY is unset` (or `names another lobby`), and the session's no-bot reason names the ungranted lobby (#428) |
| `AUTH_LOG_LEVEL` | `CB_AUTH_LOG_LEVEL` | no | `internal/config/config.go` | |
| `AUTH_MATTERMOST_TEAM` | `CB_AUTH_MM_TEAM` | yes | `internal/app/callout.go` | `MATTERMOST` shortened to `MM`, as in the bridge; removed in 0.118.0 (ADR-032 point 3): set, it refuses the login service's start in one line naming the setting; still a known name |
| `AUTH_MATTERMOST_TOKEN_FILE` | `CB_AUTH_MM_TOKEN_FILE` | yes | `internal/app/callout.go` | as above, removed alike: the login service holds no Mattermost token |
| `AUTH_MATTERMOST_URL` | `CB_AUTH_MM_URL` | yes | `internal/app/callout.go` | as above, removed alike |
| `AUTH_NAME_BINDING` | `CB_AUTH_NAME_BINDING` | no | `internal/app/callout.go` | removed in 0.118.0 (ADR-032 point 3): it judged a Mattermost account's way of logging in, which the login service no longer asks; set, it refuses the start; still a known name |
| `AUTH_NAME_PREFIX` | `CB_AUTH_NAME_PREFIX` | no | `internal/app/callout.go` | |
| `AUTH_NATS_CA_FILE` | `CB_AUTH_NATS_CA_FILE` | no | `internal/app/callout.go` | |
| `AUTH_NATS_CERT_FILE` | `CB_AUTH_NATS_CERT_FILE` | no | `internal/app/callout.go` | |
| `AUTH_NATS_KEY_FILE` | `CB_AUTH_NATS_KEY_FILE` | no | `internal/app/callout.go` | |
| `AUTH_NATS_SEED_FILE` | `CB_AUTH_NATS_SEED_FILE` | no | `internal/app/callout.go` | |
| `AUTH_NATS_URL` | `CB_AUTH_NATS_URL` | no | `internal/app/callout.go`, `cmd/authd/main.go` | |
| `AUTH_OPERATOR_GROUP` | `CB_AUTH_OPERATOR_GROUP` | no | `internal/app/callout.go`, `internal/callout/person.go` | |
| `AUTH_PERSON_MAX_LOGINS` | `CB_AUTH_PERSON_MAX_LOGINS` | no | `internal/app/callout.go`, `internal/callout/person.go` | |
| `AUTH_PERSON_PREFIX` | `CB_AUTH_PERSON_PREFIX` | no | `internal/app/callout.go`, `internal/callout/person.go` | |
| `AUTH_PLAIN_REQUESTS` | `CB_AUTH_PLAIN_REQUESTS` | no | `internal/app/callout.go` | |
| `AUTH_PRESENCE_PREFIX` | `CB_AUTH_PRESENCE_PREFIX` | no | `internal/app/callout.go` | |
| `AUTH_REQUEST_TIMEOUT` | `CB_AUTH_REQUEST_TIMEOUT` | no | `internal/app/callout.go` | |
| `AUTH_REQ_PREFIX` | `CB_AUTH_REQ_PREFIX` | no | `internal/app/callout.go` | the request subjects' prefix (ADR-014 phase 5), default `req` |
| `AUTH_SHUTDOWN_TIMEOUT` | `CB_AUTH_SHUTDOWN_TIMEOUT` | no | `internal/config/config.go` | |
| `AUTH_STATS_PREFIX` | `CB_AUTH_STATS_PREFIX` | no | `internal/app/callout.go`, `internal/callout/perms.go`, `internal/consumers/streams.go`; a comment in `natsbus.py` | |
| `AUTH_GOALS_PREFIX` | `CB_AUTH_GOALS_PREFIX` | no | `internal/app/callout.go`, `internal/callout/perms.go`, `internal/consumers/streams.go` | the goal records' subject prefix (RT-6.46), default `goals`; the bridge's `CB_BRIDGE_GOALS_PREFIX` names the same |
| `AUTH_SUBJECT_PREFIX` | `CB_AUTH_SUBJECT_PREFIX` | no | `internal/app/callout.go` | |
| `AUTH_TOKEN_LEEWAY` | `CB_AUTH_TOKEN_LEEWAY` | no | `internal/app/callout.go` | |
| `AUTH_XKEY_SEED_FILE` | `CB_AUTH_XKEY_SEED_FILE` | no | `internal/app/callout.go` | |
| `AUTHD_DIR_API` | `CB_AUTHD_DIR_API` | no | `internal/dircli/dircli.go` | `authd` only |
| `AUTHD_DIR_CA_FILE` | `CB_AUTHD_DIR_CA_FILE` | no | `internal/dircli/dircli.go` | `authd` only |
| `MM_STATS_CHANNEL` | `CB_MM_STATS_CHANNEL` | yes | `internal/app/callout.go` | the MCP server's setting (above); since 0.118.0 (ADR-032) the login service reads it no longer, its STATS import is gone: a set value is ignored |

`services/auth/nats-server.example.conf` names several of them in comments;
it changes with the service.

### The bridge (37)

All in `services/bridge/`, read in `internal/config/config.go`. The last
three renames come with the bridge's agent bots
([#166](https://github.com/dembaca/choirbus/pull/166), not merged when
this was written); the sweep's keep time (#151 step 2), the slash commands'
ten (#151 step 3, eight of them removed again in 0.115.0) and the release record's two (#151 step 4) are new after the
rename and have no old spelling. The bridge as a whole exists for
Mattermost; the column says whether the setting itself is about Mattermost.

| Old name | New name | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `BRIDGE_BUS_PREFIX` | `CB_BRIDGE_BUS_PREFIX` | no | `internal/config/config.go` | |
| `BRIDGE_CA_FILE` | `CB_BRIDGE_CA_FILE` | no | `internal/config/config.go`, `cmd/bridged/main.go` | |
| `BRIDGE_DELIVER` | `CB_BRIDGE_DELIVER` | no | `internal/config/config.go` | only `deliver.bridge` since 0.115.0: the callout grants no other (#318) |
| `BRIDGE_REQ_PREFIX` | `CB_BRIDGE_REQ_PREFIX` | no | `internal/config/config.go` | the request subjects' prefix (ADR-014 phase 5), default `req` |
| `BRIDGE_GOALS_PREFIX` | `CB_BRIDGE_GOALS_PREFIX` | no | `internal/config/config.go` | the goal records' subject prefix (RT-6.46), default `goals`; the login service's `CB_AUTH_GOALS_PREFIX` names the same |
| `BRIDGE_HOMES` | `CB_BRIDGE_HOMES` | no | `internal/config/config.go` | the homes' names on both sides; optional since 0.114.0, unset the directory's records decide |
| `BRIDGE_INBOX` | `CB_BRIDGE_INBOX` | no | `internal/config/config.go` | only `_INBOX_bridge` since 0.115.0: the callout grants no other (#318) |
| `BRIDGE_KV_BUCKET` | `CB_BRIDGE_KV_BUCKET` | no | `internal/config/config.go` | only `BUS_BRIDGE` since 0.115.0: the callout grants no other (#318) |
| `BRIDGE_LISTEN_ADDR` | `CB_BRIDGE_LISTEN_ADDR` | no | `internal/config/config.go` | |
| `BRIDGE_MM_ALLOW_HTTP` | `CB_BRIDGE_MM_ALLOW_HTTP` | yes | `internal/config/config.go`, `cmd/bridged/main.go`, `internal/mmws/mmws.go`, `internal/registrar/mattermost/adapter.go` | |
| `BRIDGE_MM_TEAM` | `CB_BRIDGE_MM_TEAM` | yes | `internal/config/config.go` | |
| `BRIDGE_MM_TOKEN_FILE` | `CB_BRIDGE_MM_TOKEN_FILE` | yes | `internal/config/config.go` | |
| `BRIDGE_MM_URL` | `CB_BRIDGE_MM_URL` | yes | `internal/config/config.go`, `cmd/bridged/main.go` | |
| `BRIDGE_NATS_SEED_FILE` | `CB_BRIDGE_NATS_SEED_FILE` | no | `internal/config/config.go`, `cmd/bridged/main.go` | |
| `BRIDGE_NATS_URL` | `CB_BRIDGE_NATS_URL` | no | `internal/config/config.go` | |
| `BRIDGE_PROPS_PREFIX` | `CB_BRIDGE_PROPS_PREFIX` | no | `internal/config/config.go` | must equal the homes' `CB_PROPS_PREFIX` |
| `BRIDGE_SEEN_BUCKET` | `CB_BRIDGE_SEEN_BUCKET` | no | `internal/config/config.go` | only `BUS_BRIDGE_SEEN` since 0.115.0: the callout grants no other (#318) |
| `BRIDGE_STREAM` | `CB_BRIDGE_STREAM` | no | `internal/config/config.go` | only `BUS` since 0.115.0: the callout grants no other (#318) |
| `BRIDGE_MM_ADMIN_TOKEN_FILE` | `CB_BRIDGE_MM_ADMIN_TOKEN_FILE` | yes | `internal/config/config.go` | new with #166 |
| `BRIDGE_BOT_PREFIX` | `CB_BRIDGE_MM_BOT_PREFIX` | yes | `internal/config/config.go` | new with #166; the Mattermost bots' username prefix (at least two characters, #274) |
| `BRIDGE_HIDE_BOT_DM` | `CB_BRIDGE_MM_HIDE_BOT_DM` | yes | `internal/config/config.go` | new with #166; a Mattermost direct message |
| `CB_BRIDGE_MM_BOT_KEEP` | `CB_BRIDGE_MM_BOT_KEEP` | yes | `internal/config/config.go` | new with #151 step 2: no old spelling; the sweep's keep time for the agents' bots |
| `CB_BRIDGE_COMMANDS_ALLOW_HTTP` | `CB_BRIDGE_COMMANDS_ALLOW_HTTP` | no | `internal/config/config.go` | was: plain http to a listener that is not loopback; removed in 0.115.0 with the slash commands (ADR-029): set, it refuses the bridge's start in one line naming the console (`config.Gone`); still a known name |
| `CB_BRIDGE_COMMANDS_LISTEN_ADDR` | `CB_BRIDGE_COMMANDS_LISTEN_ADDR` | no | `internal/config/config.go` | was: the command listener; removed in 0.115.0 with the slash commands (ADR-029): set, it refuses the bridge's start in one line naming the console (`config.Gone`); still a known name; the records are on with `CB_BRIDGE_SIGNING_KEY_FILE` |
| `CB_BRIDGE_COMMANDS_TLS_CERT_FILE` | `CB_BRIDGE_COMMANDS_TLS_CERT_FILE` | no | `internal/config/config.go` | was: the command listener's certificate; removed in 0.115.0 with the slash commands (ADR-029): set, it refuses the bridge's start in one line naming the console (`config.Gone`); still a known name |
| `CB_BRIDGE_COMMANDS_TLS_KEY_FILE` | `CB_BRIDGE_COMMANDS_TLS_KEY_FILE` | no | same | was: its key; removed in 0.115.0 with the slash commands (ADR-029): set, it refuses the bridge's start in one line naming the console (`config.Gone`); still a known name |
| `CB_BRIDGE_DEBUG_COMMAND_TOKEN_FILE` | `CB_BRIDGE_DEBUG_COMMAND_TOKEN_FILE` | yes | `internal/config/config.go` | was: the debug command's tokens; removed in 0.115.0 with the slash commands (ADR-029): set, it refuses the bridge's start in one line naming the console (`config.Gone`); still a known name |
| `CB_BRIDGE_MANDATE_COMMAND_TOKEN_FILE` | `CB_BRIDGE_MANDATE_COMMAND_TOKEN_FILE` | yes | same | was: the mandate command's tokens; removed in 0.115.0 with the slash commands (ADR-029): set, it refuses the bridge's start in one line naming the console (`config.Gone`); still a known name |
| `CB_BRIDGE_MODE_COMMAND_TOKEN_FILE` | `CB_BRIDGE_MODE_COMMAND_TOKEN_FILE` | yes | same | was: the mode command's tokens; removed in 0.115.0 with the slash commands (ADR-029): set, it refuses the bridge's start in one line naming the console (`config.Gone`); still a known name |
| `CB_BRIDGE_RECORDS_BUCKET` | `CB_BRIDGE_RECORDS_BUCKET` | no | `internal/config/config.go` | was: the commands' records bucket, default `BUS_BRIDGE_RECORDS`; removed in 0.115.0 with the slash commands (ADR-029): set, it refuses the bridge's start in one line naming the console (`config.Gone`); still a known name |
| `CB_BRIDGE_SIGNING_KEY_FILE` | `CB_BRIDGE_SIGNING_KEY_FILE` | no | `internal/config/config.go`, `cmd/bridged/main.go` | base64 or base64url of a 32-byte seed, 0600; since 0.115.0 set alone it turns the mode, mandate, debug and crown records on (ADR-029) |
| `CB_BRIDGE_TRUSTED_PROXIES` | `CB_BRIDGE_TRUSTED_PROXIES` | no | `internal/config/config.go`, `internal/commands` | IPs or CIDRs, comma-separated; only their `X-Forwarded-For` counts for the read buckets, empty: the peer's address |
| `CB_BRIDGE_RELEASE_SIGNERS_FILE` | `CB_BRIDGE_RELEASE_SIGNERS_FILE` | no | `internal/config/config.go`, `cmd/bridged/main.go` | the release record's signers in authorized_keys form; unset: the registrar's exact 404 |
| `CB_BRIDGE_RELEASE_VERSION` | `CB_BRIDGE_RELEASE_VERSION` | no | same | `v<x.y.z>` (each number at most six digits since 0.110.0), `latest`, or empty (keys only) |
| `CB_BRIDGE_RELEASE_WITHDRAWN` | `CB_BRIDGE_RELEASE_WITHDRAWN` | no | same | new with 0.110.0: the withdrawn releases, comma-separated `v<x.y.z>`, at most 16, none the record's own version or newer; only beside a concrete `CB_BRIDGE_RELEASE_VERSION` (`v<x.y.z>`, not `latest` or unset), with `CB_BRIDGE_RELEASE_SIGNERS_FILE` and `CB_BRIDGE_SIGNING_KEY_FILE`, else the bridge does not start; signed as the record's `withdrawn` claim; unset: no claim |
| `CB_BRIDGE_CONSOLE_URL` | `CB_BRIDGE_CONSOLE_URL` | no | `internal/config/config.go`, `internal/netloc`, `internal/header` | new with 0.110.0 (#541): the console's address, the origin only (`https://`, `http://` only to `127.0.0.1`, `[::1]` or `localhost`; path empty or `/`; no user, query or fragment; the rule of RT-6.6 step 7); the channel header's words link to its Agents page with the home unfolded; unset: no link; refused: the bridge does not start |
| `CB_CROWN_BEAT_SEC` | `CB_CROWN_BEAT_SEC` | no | `internal/config/config.go`, `cmd/bridged/crowns.go` | the hosts' own setting, read by the bridge too since #597 (no `CB_BRIDGE_` name of its own, no old spelling here): the crown beat, read as `lease.crown_beat_sec` reads it (unset 60, digits at least 15; any other value or one above a day stops the bridge's start); a handover names its taker the holder for two beats (RT-6.38 step 12), so set it alike on the hosts and the bridge |

`BRIDGE_BOT_PREFIX` and `BRIDGE_HIDE_BOT_DM` (#166) are about Mattermost but
have no `MM` in their names; the rename gives them one, as the rule says:
`CB_BRIDGE_MM_BOT_PREFIX` and `CB_BRIDGE_MM_HIDE_BOT_DM`.

### The console (42)
| Old name | New name | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `CONSOLE_ADDR` | `CB_CONSOLE_ADDR` | no | `console/server/src/console_server/config.py` | |
| `CONSOLE_CLIENT_ID` | `CB_CONSOLE_CLIENT_ID` | no | same | |
| `CONSOLE_ISSUER` | `CB_CONSOLE_ISSUER` | no | same | |
| `CONSOLE_LOGIN_OFF` | `CB_CONSOLE_LOGIN_OFF` | no | same | |
| `CONSOLE_NATS_CA_FILE` | `CB_CONSOLE_NATS_CA_FILE` | no | same | |
| `CONSOLE_NATS_SEED_FILE` | `CB_CONSOLE_NATS_SEED_FILE` | no | same | |
| `CONSOLE_NATS_URL` | `CB_CONSOLE_NATS_URL` | no | same | |
| `CONSOLE_OPERATOR_GROUP` | `CB_CONSOLE_OPERATOR_GROUP` | no | same | |
| `CONSOLE_PRESENCE_STREAM` | `CB_CONSOLE_PRESENCE_STREAM` | no | same | |
| `CONSOLE_METRICS_LISTEN_ADDR` | `CB_CONSOLE_METRICS_LISTEN_ADDR` | no | `console/server/src/console_server/config.py` | the unattended metrics page's listener (#158, RT-6.43 step 10) |
| `CONSOLE_METRICS_NKEY_SEED_FILE` | `CB_CONSOLE_METRICS_NKEY_SEED_FILE` | no | same; `services/auth/nats-server.example.conf` (a comment) | pairs with `CB_CONSOLE_METRICS_TOKEN_FILE`; refused when open to group or world (`defaultMode: 0400` and the console's uid under Kubernetes) |
| `CONSOLE_METRICS_TOKEN_FILE` | `CB_CONSOLE_METRICS_TOKEN_FILE` | no | same | pairs with the seed file; both or neither |
| `CONSOLE_PRESENCE_SUBJECT` | `CB_CONSOLE_PRESENCE_SUBJECT` | no | same | |
| `CONSOLE_PUBLIC_URL` | `CB_CONSOLE_PUBLIC_URL` | no | same | |
| `CONSOLE_SESSION_SEC` | `CB_CONSOLE_SESSION_SEC` | no | same | |
| `CONSOLE_STATS_STREAM` | `CB_CONSOLE_STATS_STREAM` | no | same | |
| `CONSOLE_STATS_SUBJECT` | `CB_CONSOLE_STATS_SUBJECT` | no | same | |
| `CB_CONSOLE_BUS_SUBJECT` | `CB_CONSOLE_BUS_SUBJECT` | no | same | new with #285 (RT-6.43 step 14): no old spelling; the bus's subject prefix for a person's answer, the login service's `CB_AUTH_SUBJECT_PREFIX`, default `bus` |
| `CB_CONSOLE_NAME_PREFIXES` | `CB_CONSOLE_NAME_PREFIXES` | no | same, `fleet.py` | new with #467: no old spelling; the bot username prefixes the agent list strips |
| `CONSOLE_TOKEN_ALGS` | `CB_CONSOLE_TOKEN_ALGS` | no | same | |
| `CB_CONSOLE_SERVE_LOGIN_ISSUER` | `CB_CONSOLE_SERVE_LOGIN_ISSUER` | no | `console/server/src/console_server/config.py` | new with 0.110.0 (RT-6.48): no old spelling; served as `CB_LOGIN_ISSUER`; `https://` with a host, no user, query or fragment; never the console's own issuer, client or NATS address, no blank, backslash, control, format (a bidi mark, a zero-width space) or lone surrogate character in any served value |
| `CB_CONSOLE_SERVE_LOGIN_CLIENT_ID` | `CB_CONSOLE_SERVE_LOGIN_CLIENT_ID` | no | same | served as `CB_LOGIN_CLIENT_ID` |
| `CB_CONSOLE_SERVE_NATS_URL` | `CB_CONSOLE_SERVE_NATS_URL` | no | same | served as `CB_NATS_URL`; one or more `tls://` URLs, comma-separated, no empty item |
| `CB_CONSOLE_SERVE_RECORDS_URL` | `CB_CONSOLE_SERVE_RECORDS_URL` | no | same | served as `CB_RECORDS_URL`; `https://`, as the issuer |
| `CB_CONSOLE_SERVE_REGISTRAR_KEYS` | `CB_CONSOLE_SERVE_RECORD_SIGNERS` | no | same | served as the label `MM_REGISTRAR_KEYS`, which hosts apply as `CB_RECORD_SIGNERS`; every entry a key, parsed as the hosts parse `CB_RECORD_SIGNERS`; renamed in 0.113.0 (#671), the old name read in 0.113.0 with a notice and refused since 0.114.0 |
| `CB_CONSOLE_SERVE_MM_CHAT_URL` | `CB_CONSOLE_SERVE_MM_CHAT_URL` | yes | same | served as `CB_MM_CHAT_URL`; `https://`, as the issuer |
| `CB_CONSOLE_SERVE_MM_TEAM` | `CB_CONSOLE_SERVE_MM_TEAM` | yes | same | served as `CB_MM_TEAM` |
| `CB_CONSOLE_SERVE_MM_CHANNEL` | `CB_CONSOLE_SERVE_MM_CHANNEL` | yes | same | served as `CB_MM_CHANNEL` |
| `CB_CONSOLE_SERVE_MM_PROJECT_CHANNEL` | `CB_CONSOLE_SERVE_MM_PROJECT_CHANNEL` | yes | same | served as `CB_MM_PROJECT_CHANNEL` |
| `CB_CONSOLE_SERVE_NATS_HOMES` | `CB_CONSOLE_SERVE_NATS_HOMES` | no | same | served as `CB_NATS_HOMES` |
| `CB_CONSOLE_SERVE_MM_BRIDGE_BOT` | `CB_CONSOLE_SERVE_MM_BRIDGE_BOT` | yes | same | served as `CB_MM_BRIDGE_BOT` |
| `CB_CONSOLE_TRUSTED_PROXIES` | `CB_CONSOLE_TRUSTED_PROXIES` | no | same, `served.py` | new with 0.110.0: IPs or CIDRs, comma-separated, as `CB_BRIDGE_TRUSTED_PROXIES`; only their `X-Forwarded-For` gives `/settings/v1` a per-client bucket, empty: the global bucket alone |
| `CB_CONSOLE_PIN_TAG` | `CB_CONSOLE_PIN_TAG` | no | same, `pin.py` | new with 0.110.0: the pinned release, `v<x.y.z>`; with `CB_CONSOLE_PIN_COMMIT`, both or neither |
| `CB_CONSOLE_PIN_COMMIT` | `CB_CONSOLE_PIN_COMMIT` | no | same | new with 0.110.0: the pinned tag's commit, 40 hex |
| `CB_CONSOLE_PIN_TAG_FILE` | `CB_CONSOLE_PIN_TAG_FILE` | no | same | new with 0.110.0: the tag object's bytes (`git cat-file tag v<x.y.z>`), checked at the start |
| `CB_CONSOLE_RELEASE_SIGNERS_FILE` | `CB_CONSOLE_RELEASE_SIGNERS_FILE` | no | same | new with 0.110.0: the release keys in authorized_keys form, no options; unset: the pin is `unknown signer` |
| `CB_CONSOLE_MARKETPLACE_REPO` | `CB_CONSOLE_MARKETPLACE_REPO` | no | same, `config.py`, `marketplace.py` | new with 0.111.0: the repository Claude Code's marketplace at `/marketplace.json` names, `owner/repo`, only an entry of `REPOSITORIES` in `scripts/package-start.py` (today `dembaca/ai-agent-bus`), compared as written; another value stops the start; unset: no marketplace (404) |
| `CB_CONSOLE_MARKETPLACE_NAME` | `CB_CONSOLE_MARKETPLACE_NAME` | no | same, `config.py` | new with 0.111.0: the marketplace's name, default `choirbus`; Claude Code's rule for a marketplace's name, none of its own names; another value stops the start |
| `CB_CONSOLE_DIRECTORY_API` | `CB_CONSOLE_DIRECTORY_API` | no | same, `config.py`, `homes.py` | new with 0.114.0 (RT-6.50 step 10): the login service's admin API, `https://` or `http://` on loopback, no path; the Homes page's calls go there as the person; unset: the page is off (501) |
| `CB_CONSOLE_DIRECTORY_CA_FILE` | `CB_CONSOLE_DIRECTORY_CA_FILE` | no | same | new with 0.114.0: the admin listener's CA; only beside `CB_CONSOLE_DIRECTORY_API` |
| `CONSOLE_WEB_DIR` | `CB_CONSOLE_WEB_DIR` | no | same, `app.py`; `console/server/Dockerfile` | |
| `VITE_CONSOLE_API` | `VITE_CB_CONSOLE_API` | no | `console/web/src/main.tsx`, `console/web/src/api/http.ts`, `console/web/vite.config.ts`; `console/server/Dockerfile` | build time only; Vite passes only `VITE_` names to the page, so `VITE_` stays in front; since 0.106.0 the app reads the new name only, and `vite.config.ts` refuses the build when the old name is set alone or to a different value, and warns when both are equal (0.103.0 to 0.105.0: the new name first, else the old one) |
### The OpenCode plugin (7)

Read in `opencode/plugin/choirbus.ts`, or handed by it to the MCP
server it starts.

| Old name | New name | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `MM_AGENT_BUS_ROOT` | `CB_AGENT_BUS_ROOT` | no | `opencode/plugin/choirbus.ts` | the bus checkout; also in the Claude Code and Cursor adapter docs and in `skills/choirbus/SKILL.md` (under its new name since 0.106.0); set alone since 0.106.0: no server, no bus, the reason printed once |
| `MM_BUS_ENDPOINT` | `CB_BUS_ENDPOINT` | no | same | internal: the old name alone still read |
| `MM_BUS_KEY` | `CB_BUS_KEY` | no | same | internal: the old name alone still read |
| `MM_BUS_MCP_ENDPOINT` | `CB_BUS_MCP_ENDPOINT` | no | same | internal: the old name alone still read |
| `MM_CHANNEL_PUSH` | `CB_CHANNEL_PUSH` | no | same | handed to the server, under the new name only since 0.106.0; in a user's `environment` the old name alone or differing: reported, no server |
| `MM_WORKSPACE` | `CB_WORKSPACE` | no | same | handed to the server, under the new name only since 0.106.0; in a user's `environment` the old name alone or differing: reported, no server |
| `CB_RUNNING_COMMIT` | `CB_RUNNING_COMMIT` | no | same | new with release 0.110.0: no old spelling; handed to the server in package mode, the commit of the package's `build-info.json`, over one in the user's `environment`; empty in checkout mode, so an inherited one never reaches a checkout's server (RT-6.20 step 1) |

### The pi extension (7)

Read in `pi/choirbus.ts`, or handed by it to the MCP server it
starts.

| Old name | New name | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `MM_AGENT_BUS_ROOT` | `CB_AGENT_BUS_ROOT` | no | `pi/choirbus.ts` | set alone since 0.106.0: no server, no bus, the reason printed once |
| `MM_BUS_ENDPOINT` | `CB_BUS_ENDPOINT` | no | same | internal: the old name alone still read |
| `MM_BUS_KEY` | `CB_BUS_KEY` | no | same | internal: the old name alone still read |
| `MM_BUS_MCP_ENDPOINT` | `CB_BUS_MCP_ENDPOINT` | no | same | internal: the old name alone still read |
| `MM_CHANNEL_PUSH` | `CB_CHANNEL_PUSH` | no | same | handed to the server, under the new name only since 0.106.0 |
| `MM_WORKSPACE` | `CB_WORKSPACE` | no | same | handed to the server, under the new name only since 0.106.0 |
| `CB_RUNNING_COMMIT` | `CB_RUNNING_COMMIT` | no | same | new with release 0.110.0: no old spelling; handed to the server in package mode, the commit of the package's `build-info.json`; empty in checkout mode, so an inherited one never reaches a checkout's server (RT-6.27 step 1) |

### Tests and CI (6)

The test suites read these; the workflows in `.github/workflows/` set them.
They need no fallback: the tests and the workflows change in one pull request. One
exception was `MM_TEST_NATS`, read beside `CB_TEST_NATS` until 0.112.0 (#356); since 0.113.0
the tests read the `CB_` names alone, `CB_NATS_SERVER` too.

| Old name | New name | Mattermost | Where it appears | Note |
|---|---|---|---|---|
| `MM_NATS_SERVER` | `CB_NATS_SERVER` | no | `mcp/tests/test_natsbus.py`, `mcp/tests/test_nats_port.py`, `console/server/tests/test_nats_live.py` | set in `checks.yml` |
| `MM_TEST_NATS` | `CB_TEST_NATS` | no | the same tests (`live_nats` in `mcp/tests/test_natsbus.py`), `console/server/tests/test_metrics_live.py` | the new name set in `checks.yml`; the old one was read until 0.112.0 |
| `MM_TEST_KEYCLOAK` | `CB_TEST_KEYCLOAK` | no | `mcp/tests/test_login_keycloak.py` | set in `keycloak.yml` |
| `MM_TEST_FD_TOKEN` | `CB_MM_TEST_FD_TOKEN` | yes | `tests/hooks/conftest.py` | a test's own hand-off of the bot token |
| `BUS_TESTRIG_PYTHON` | `CB_TESTRIG_PYTHON` | no | `testrig/src/bus_testrig/bus.py` | |
| `BUS_TESTRIG_REQUIRE_BUS` | `CB_TESTRIG_REQUIRE_BUS` | no | `testrig/tests/conftest.py`, `testrig/tests/test_bus_process.py` | set in `testrig.yml` |

### Goes with the registrar (9)

The owner decided on 2026-11-26 that the registrar goes soon
([#151](https://github.com/dembaca/choirbus/issues/151), steps 3 to 5),
so its settings are **not renamed**: they keep their old names until they go
with it. They need no fallback, no refusal and no new spelling in the
[lists of names](#lists-of-names); their entries there stay as they are.

| Old name | Where it appears | Why it goes with the registrar |
|---|---|---|
| `MM_REG_SECRET` | `attest.py`, `client.py`, `profile.py`, `registration.py`, `server.py`; `cli/choirbus-lib.sh`, `cli/choirbus-sweep.sh`, `opencode/plugin/choirbus.ts`, `pi/choirbus.ts` | the enrollment secret a bot is registered with |
| `MM_REG_SECRET_GOPASS` | `pi/choirbus.ts` | where the secret is read from |
| `MM_REG_SECRET_CMD` | `pi/choirbus.ts` | the same, as a command (pi only) |
| `MM_REG_SECRET_FD` | `cli/choirbus-lib.sh` | hands the secret to a helper on a file descriptor |
| `MM_REGISTER` | `cli/choirbus-lib.sh` | `always` registers a bot in every session |
| `MM_REGISTER_URL` | `client.py`, `compose.py`, `release.py`, `server.py`; `cli/choirbus-lib.sh` | the registrar's URL; it also serves the release record |
| `MM_REG_BOT_NAME` | `client.py`, `server.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-sweep.sh` | the registrar's short name of the bot; names the session file and unregisters the bot |
| `MM_AGENT_PREFIX` | `client.py`, `session_file.py`; `cli/choirbus-lib.sh`, `cli/choirbus-sweep.sh` | the username prefix of the registrar's bots, set from its answer (`client.py`); the bridge's bots have their own, `BRIDGE_BOT_PREFIX` |
| `MM_BOT_ATTESTATION` | `attest.py`, `session_file.py`; `cli/choirbus-lib.sh` | the registrar's signed record of the bot |

`MM_REGISTRAR_KEYS`, the pinned keys, used to be here. It pins more than the
registrar's bots: it checks every signed record the bridge serves (the release
record, ask mode, mandate, debug, the crown record). So it did not go with the
registrar but became `CB_RECORD_SIGNERS` in 0.113.0 (#671), its old name refused
since 0.114.0 (see [Renamed with a grace release](#renamed-with-a-grace-release)).

`MM_REGISTER_URL` likewise names more than the registrar: it is also where
hosts read the signed records and the release record. The hosts' setting for
that address is `CB_RECORDS_URL` (decided 2026-11-27 by the owner, in phase 5
of the NATS decision as plan B,
[ADR-014](arc42/09-architecture-decisions.md)); it is built for the release
record with plan B piece 14b (unset: off, the host's release check as before),
and for the ask mode, mandate and debug records with plan B gate 6 (unset: the
registrar's, as before). Until then `MM_REGISTER_URL` keeps
working under its name. `MM_REG_SECRET`, `MM_REG_SECRET_GOPASS` and
`MM_REG_SECRET_CMD` get no new name: hosts delete them, and the stored value
they point to, two weeks after the registrar's shutdown (the same decision).

### Excluded names

Not renamed, because they are not our environment variables. Each name with
its reason; `scripts/doc-check.py` reads this table as the guard's exclusion
list, so a name here is one the guard accepts in the code without a mapping.

| Name | Why it is not renamed |
|---|---|
| `HOME` | another product’s variable we read |
| `CONSOLE_METRICS_PUBLIC_NKEY` | the NATS example config's `<…>` placeholder: the nkey is set at the server, never in the env (#168) |
| `MM_SERVICESETTINGS_SITEURL` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `MM_SERVICESETTINGS_ENABLELOCALMODE` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `MM_SERVICESETTINGS_ENABLEBOTACCOUNTCREATION` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `MM_SQLSETTINGS_DRIVERNAME` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `MM_SQLSETTINGS_DATASOURCE` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `MM_TEAMSETTINGS_ENABLEOPENSERVER` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `MM_TEAMSETTINGS_MAXUSERSPERTEAM` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `MM_FILESETTINGS_DIRECTORY` | Mattermost's own setting, which the local stack (`dev/compose`) sets for its server |
| `PATH` | another product’s variable we read |
| `TMPDIR` | another product’s variable we read |
| `TZ` | another product’s variable we read |
| `XDG_STATE_HOME` | another product’s variable we read |
| `DISPLAY` | another product’s variable we read |
| `WAYLAND_DISPLAY` | another product’s variable we read |
| `SSL_CERT_FILE` | another product’s variable we read |
| `SSL_CERT_DIR` | another product’s variable we read |
| `HTTPS_PROXY` | another product’s variable we read |
| `NO_PROXY` | another product’s variable we read |
| `CLAUDECODE` | another product’s variable we read |
| `CLAUDE_CODE_SESSION_ID` | another product’s variable we read |
| `CLAUDE_PLUGIN_ROOT` | another product’s variable we read |
| `CLAUDE_PROJECT_DIR` | another product’s variable we read |
| `CLAUDE_SESSION_ID` | another product’s variable we read |
| `CORRAL_AGENT` | another product’s variable we read |
| `CORRAL_AGENT_EXIT` | another product’s variable we read |
| `CORRAL_SANDBOX` | another product’s variable we read |
| `CORRAL_SESSION_ID` | another product’s variable we read |
| `CORRAL_WORKDIR` | another product’s variable we read |
| `OPENCODE_SESSION_ID` | another product’s variable we read |
| `GITHUB_ACTIONS` | another product’s variable we read |
| `GITHUB_ENV` | another product’s variable we read |
| `BUS_BRIDGE` | a NATS bucket name, a constant |
| `BUS_BRIDGE_SEEN` | a NATS bucket name, a constant |
| `BUS_BRIDGE_RECORDS` | a NATS bucket name, a constant |
| `BUS_DIRECTORY` | a NATS bucket name, a constant |
| `BUS_NOTICES` | a NATS bucket name, a constant (the theft notices, RT-6.34) |
| `KV_BUS_NOTICES` | that bucket's stream name, a constant |
| `BRIDGE_KEYS` | the Python constant `_BRIDGE_KEYS` |
| `BRIDGE_TTL_SEC` | a constant in `nats_port.py` |
| `BRIDGE_USER_PUBLIC_NKEY` | a placeholder in `nats-server.example.conf` |
| `CONSOLE_FAMILIES` | a test constant |
| `CONSOLE_NATS` | a test constant |
| `MM_A` | a test placeholder |
| `MM_B` | a test placeholder |
| `MM_BAR` | a test placeholder |
| `MM_FOO` | a test placeholder |
| `MM_X` | a test placeholder |
| `MM_OLD` | a test placeholder |
| `MM_OTHER` | a test placeholder |
| `MM_ID` | a test placeholder |
| `MM_BOT_NAME` | only in `tests/hooks/test_sweep.py`, the key of an old session file format; no code reads it |
| `MM_API` | a name stem in patterns and comments (`MM_API_BODY` and the like) |
| `MM_BUS_HOST` | a name stem in patterns and comments |
| `MM_KEPT` | a name stem in patterns and comments |
| `MM_REL` | a name stem in patterns and comments |
| `MM_RR` | a name stem in patterns and comments |

Script locals in upper case (`STATE_DIR`, `ROOT`, `LISTEN_UNTIL` and so on) are
set and read inside one script; they are covered by
[the shell variables that are not environment](#shell-variables-that-are-not-environment).
## The `Needs:` rule

A CHANGELOG entry may say what its release needs first, in a `Needs:` line.
Every agent's update notice shows it, so its grammar is narrow. Today it
allows `CB_*` and `MM_*` names, versions and short lowercase words. The grammar
lives in three places:

- `CLAUDE.md`, section "Releasing";
- `NEEDS_PATTERN` in `mcp/src/choirbus/release.py`;
- `scripts/doc-check.py`, which reads the pattern from `release.py`; its
  error text ("Needs: takes CB_* and MM_* variables, …") names the names
  itself and changes with the pattern.

The change: the grammar allows `CB_*` names, and `MM_*` names too while the
fallbacks exist and while the registrar's names keep `MM_`. `MM_*` leaves
the grammar only when neither is left.

A server or host script before 0.103.0 checks the line with the old grammar
and skips a line it does not accept. So the `Needs:` line of 0.103.0 itself
names the old `MM_*` names, which still work through the fallbacks; it must
not name `CB_*` names.

The removal release has the same problem: a host still at 0.102.0 or older
can jump straight to it, and it reads that release's `Needs:` line with the
old grammar. So the removal release's `Needs:` line must not name `CB_*`
names either. It says what it needs with versions and lowercase words only,
for example `Needs: host copy at 0.103.0 or newer, new names set.` The
`CB_` names themselves go into the CHANGELOG entry's text, which every
version shows.

The pull request of the MCP server and the hooks changed all four together:
the grammar takes `CB_*` and `MM_*` names.

## Other places that change with the rename

Each component's pull request also updates:

- **The lab:** the manifests in the lab's infrastructure repository set the old names. They change
  through their own ask to the owner, after 0.103.0 is out, while the
  fallbacks still read the old names.
- **`.envrc` and configuration examples:** `.env.example`, the examples in
  `adapters/*.md` (Claude Code, Codex, corral, Cursor, OpenCode, pi),
  `console/server/README.md`, `services/auth/README.md`,
  `services/auth/nats-server.example.conf` and `console/server/Dockerfile`.
- **The website:** the quick start and every other name in `site/index.html`.
- **The README configuration section** ([README.md](../README.md#configuration)):
  its table of variables.
- **Texts agents read at runtime:** the hook `reason` texts, the
  `hooks/hooks.json` description (it names `MM_LISTEN_SEC` and
  `MM_LISTEN_COORD_SEC`), the MCP `instructions` in
  `mcp/src/choirbus/server.py` (they name `MM_CHANNEL` and
  `MM_LISTEN_DIGEST_SEC`), and the deprecation and error messages.
- **The skill:** `skills/choirbus/SKILL.md` and its pages
  (`channels.md`, `runtime-claude-code.md`, `runtime-no-hooks.md`,
  `self-registration.md`).
- **The specification:** the arc42 sections under [docs/arc42](arc42),
  [docs/protocol.md](protocol.md) and [docs/smoke-test.md](smoke-test.md).
- **CI:** the names the workflows set (see [Tests and CI](#tests-and-ci-6)).
- **The CHANGELOG of 0.103.0 and of the removal release:** every rename
  under `### Breaking`, each with a `Needs:` line as above (no `CB_` names
  in either).
- **doc-check:** a rule that refuses a new environment variable without the
  `CB_` prefix, as the issue proposes: not built yet. The check that every
  name the code reads is on this page, and every old name it maps is still in
  the code, is built (`scripts/doc-check.py`, [#177](https://github.com/dembaca/choirbus/pull/177)).
