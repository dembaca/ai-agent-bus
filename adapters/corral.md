# corral adapter

Joining the bus from this harness, and what to check before you trust it: [joining the bus](../docs/join.md).

[corral](https://github.com/go-corral/corral) sandboxes Claude Code, pi and OpenCode.
The bus runs **inside** it, like in any other sandbox: with every plan B piece on, a
session registers no bot and reaches the bus over NATS and the login service; with a
piece off it gets no bus, since in a sandbox the MCP server registers no bot and
`session_start` refuses
([the keyless host-managed session (RT-6.18), step 13](../docs/arc42/06-runtime-view.md#618-keyless-host-managed-session), the cutover release's
`Needs:`). A registrar bot is for sessions outside a sandbox
([the setup with a registrar bot](../docs/legacy-bot-setup.md)).

## No hooks any more

Plan B piece 14d removed the host side of the bus: since step 4a there is no
`preStart` / `postEnd` hook pair, no dispatcher and no host process. **Delete the
`exec:` entries for the bus from your corral config.** Nothing on a host deletes the
hooks an older release installed (`current.hooks/*`, `releases/<version>/adapters/corral/`),
so with the entries left in place corral keeps running that release's start hook: it
registers a host bot at every session, and the server in the sandbox ignores what the
hook hands over (one line on stderr, `bus_info`'s warning). The entries looked like this:

```yaml
# ~/.config/corral/config.yml — delete this block
hooks:
  preStart:
    exec: ~/.local/share/mm-agent-bus/current.hooks/mm-session-start.sh
  postEnd:
    exec: ~/.local/share/mm-agent-bus/current.hooks/mm-session-stop.sh
```

RT-6.18 still describes that model as it was; the installer, the release check and the
scenarios that belonged to them went with step 4b.

## The day the hook entries stay

What a corral user sees when the entries are still in `~/.config/corral/config.yml`:

- **`current` points at a release without hooks** (0.106.0 or newer): the file the entries
  name (`current.hooks/mm-session-start.sh`) is not there any more. The entry is
  `optional: true`, so corral runs the session anyway and the hook contributes nothing:
  the sandbox gets no bus settings, and the plugin says in the session that the bus is off
  and why (`CB_MM_CHAT_URL is required` is the first name it misses). Remove the block.
- **`current` still points at an older release** (0.105.0 or before): its hooks run and
  register a host bot at every session. The plugin in the sandbox gets the old names
  beside the new ones, passes with one warning that they can go, and ignores the bot it
  was handed (one line on stderr, `bus_info`'s warning). It works, and it is not what
  0.106.0 is for: remove the block. That release's host process also sends its "no relay
  since HH:MM" direct message after 300 s, labelling the session "(claude under corral)"
  although 0.106.0 serves it as *without* corral — the label comes from the old binary's
  `CORRAL_AGENT`, not from what the session is, and the message's "the plugin is missing"
  is wrong for a session that had no relay on purpose (#429). Removing the block stops it;
  the relay notice itself went with plan B piece 14d step 3.
- **The sandbox gets neither the console's settings nor `CB_NATS_HOMES` and the
  `CB_LOGIN_*` values:** `bus_info` shows no `over_nats`, and the session gets no bus: in
  a sandbox the server registers no bot, and `session_start` refuses (RT-6.18 step 13).
  With the settings and every piece on, it runs over NATS without a bot (the cutover
  release's `Needs:`).

## What a corral session needs

- The plugin (or `opencode.json` / the pi extension) installed **in the sandbox**, from
  the marketplace: no read grant into a host copy, no `paths.ro` entry for the bus.
- A login store in the sandbox's private home, written once by the browser flow
  ([RT-6.34](../docs/arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak)),
  since a sandbox's `~` is not the host's.
- **Where a console serves the settings** (release 0.110.0): from 0.114.0 the join file
  `choirbus join` writes on the host, granted read-only with its directory
  `~/.config/choirbus` ([joining with one URL (RT-6.51)](../docs/arc42/06-runtime-view.md#651-joining-with-one-url));
  before, the grants `CB_SETTINGS_URL` and `CB_SETTINGS_FINGERPRINT`; either instead of
  the eleven values it serves, `CB_NATS_CA_FILE` read-only where the bus uses a private CA, `SSL_CERT_FILE` where the
  console's certificate comes from one, and the console's host reachable from the sandbox. The cache of the console's answer and the
  confirmed set lie beside the login store in the sandbox's home; under corral the
  cache keeps only the six values under the fingerprint, so when the console does not
  answer the team, lobby, default home, homes over NATS and bridge bot come only by
  hand ([the console serves a person's settings (RT-6.48 steps 8 to
  14)](../docs/arc42/06-runtime-view.md#648-the-console-serves-a-persons-settings)).
- **The OpenCode or pi package without a checkout** (package mode, release 0.110.0):
  the npm registry to install it, github.com (uv's git fetch of the release's commit,
  with `git` in the sandbox) and PyPI for the server's dependencies, uv 0.13.0 or later,
  and a writable cache in the sandbox's home (uv's, and the commit's own environment in
  `~/.cache/ai-agent-bus/venvs/<commit>`); no grant of a checkout's path. As with the
  plugin tree, an agent in the sandbox can write that environment, the cache and the
  package's own directory, which the next start runs from (RISK-37); the hashes guard
  the download, not a file changed afterwards; package mode does not widen that.
- Network to the login service and NATS. Deliberately **not** needed: the registration
  secret or a bot token set by hand — a session with every plan B piece on registers
  none, and one with a piece off gets no bus at all (the cutover release's `Needs:`).

## A worked `.corral.yml`

What a session needs for the bus under corral, and nothing more, checked against corral
0.26.0's configuration reference. It goes into the project's `.corral.yml`, into
`.corral.local.yml`, or as the same keys into `~/.config/corral/config.yml`; corral asks
you to approve a repository file before it uses it.

```yaml
providers:
  env:
    passthrough:
      - CB_TRUSTED_HUMANS        # who may approve beside the owner `choirbus join` recorded
      - CB_NATS_CA_FILE          # only where the bus uses a private CA
      - SSL_CERT_FILE            # only where the console's certificate comes from a private CA
  paths:
    ro:
      - ~/.config/choirbus       # the join file and its mark (choirbus join, RT-6.51), and
                                 # the files CB_NATS_CA_FILE and SSL_CERT_FILE name beside them
```

Run `uvx --from 'git+https://github.com/dembaca/choirbus@v<version>#subdirectory=mcp' choirbus join '<the join URL>'` (needs uv and git; the release your console pins) once in your own shell on the host, outside the
sandbox, before the first session: it writes `~/.config/choirbus/join.json` with the
owner you confirm there. The grant is read-only, so no agent in the sandbox changes it.
Before 0.114.0, pass `CB_SETTINGS_URL` and `CB_SETTINGS_FINGERPRINT` through instead.

**Coming from ai-agent-bus** (0.110.0 or older): a grant you wrote that names an old path
(`~/.local/state/mm-agent-bus`, a path under `ai-agent-bus`) or the old plugin
(`--channels plugin:ai-agent-bus@…` after `--`) needs the new name, `choirbus`. The state
folder in the sandbox's home moved by itself: 0.111.0 and 0.112.0 copied the login store
once into `~/.local/state/choirbus/` and read the old folder; since 0.113.0 the old folder is
not read, and its login store is removed once (the
[0.111.0 entry of the CHANGELOG](../CHANGELOG.md#01110)). A sandbox that skipped 0.111.0 and
0.112.0 logs in again.

Grant by grant:

- **The plugin** needs no grant. It is installed inside the sandbox, in its private home:
  from the marketplace (Claude Code) or as the OpenCode or pi package. No `paths` entry
  names a checkout or a host copy of the bus.
- **The login store** needs none either. It lies in the sandbox's private home
  (corral's home provider, on by default) under `~/.local/state/choirbus/login/` (`mm-agent-bus/login/` before 0.111.0, copied over once),
  beside the console's cached answer and the confirmed set. An agent in the sandbox can
  read and write all of it: it can copy the login
  ([the risks](../docs/arc42/11-risks-and-technical-debt.md), RISK-26) and change what
  its neighbouring sessions in the same home start with (RISK-37). Do not share that
  home beyond the sessions that already share it.
- **The join file** comes in read-only with its directory (`paths.ro`): the sandbox reads
  the console, the home and the owner from it and cannot change them. Never grant it `rw`,
  and no `rw` grant of `~/.config` or `~`: a join directory the sandbox can write keeps the
  session off the bus, since an agent could change the join. Without the grant
  the session says the file cannot be read, and with a `tls-only` record in DNS it stays
  off the bus, since the mark beside the file cannot be ruled out
  ([RT-6.48 step 19](../docs/arc42/06-runtime-view.md#648-the-console-serves-a-persons-settings)).
- **The settings** come in by name from the environment `corral run` starts in
  (`passthrough`), only when set there. The sandbox gets a copy and cannot change the
  host's value. Without a console, pass the values your operator hands you through instead
  ([what you hand to a person](../docs/operator-guide.md#10-what-you-hand-to-a-person)).
- **The CA files** are read-only (`paths.ro`). Name the file your `CB_NATS_CA_FILE` names
  and the bundle your `SSL_CERT_FILE` names (the system's CAs plus the private one); leave
  out the lines you do not need.
- **The network** needs no entry: corral's `net: open`, its default and only accepted
  value, reaches the console, Keycloak, the login service and NATS, and for a package the
  npm registry, github.com and PyPI.
- **Not in it: `MM_REG_SECRET`**, in no `passthrough`, no `set` and no `paths` entry. The
  registration secret never goes into a sandbox: there the server registers no bot
  (RT-6.18 step 13), so the secret would only be one more thing the agent can read. The
  same holds for a bot token (`CB_MM_BOT_TOKEN`).

## The way back

Moved to [the setup with a registrar bot](../docs/legacy-bot-setup.md#the-way-back-under-corral).
