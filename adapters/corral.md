# corral adapter

[corral](https://github.com/go-corral/corral) sandboxes Claude Code, pi and OpenCode.
The bus runs **inside** it, like in any other sandbox: with every plan B piece on, a
session registers no bot and reaches the bus over NATS and the login service; with a
piece off it registers one through the plugin's MCP server, whose 0600 session file
holds the token ([arc42 §6.10](../docs/arc42/06-runtime-view.md#610-session-registered-by-the-agent),
the cutover release's `Needs:`).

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
scenarios that belonged to them went with step 4b, the registration scripts follow in
step 4c.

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
- **The sandbox has no `CB_NATS_HOMES` or no `CB_LOGIN_*` grant:** the session runs on
  Mattermost as before, `bus_info` shows no `over_nats`, and unless its home's record
  says every piece is on it registers a bot — the flip is then not what the session
  tests. With the grants and every piece on, it registers none (the cutover release's
  `Needs:`).

## What a corral session needs

- The plugin (or `opencode.json` / the pi extension) installed **in the sandbox**, from
  the marketplace: no read grant into a host copy, no `paths.ro` entry for the bus.
- A login store in the sandbox's private home, written once by the browser flow
  ([RT-6.34](../docs/arc42/06-runtime-view.md#634-login-and-the-local-approval)),
  since a sandbox's `~` is not the host's.
- **Where a console serves the settings** (release 0.110.0): the grants
  `CB_SETTINGS_URL` and `CB_SETTINGS_FINGERPRINT` instead of the eleven values it
  serves, `CB_NATS_CA_FILE` read-only where the bus uses a private CA, and the
  console's host reachable from the sandbox. The cache of the console's answer and the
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

## The way back

Before the cutover release, a host could run a session under corral with the host copy
(`releases/`), its pinned signers, `MM_REG_SECRET` and the hooks of the release it had
installed; those host copies stay for the registrar's day after the cutover
([the cutover's way back](../docs/plan-b-piece-14.md)). An older release's hooks are
still there, so going back with the plugin version before works as it did before this
step.
