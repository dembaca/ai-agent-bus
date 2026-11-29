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

The scenarios that describe that model (RT-6.18, RT-6.28 to RT-6.32) still describe it
as it was until step 4a; the installer and the release check that belonged to it go in
step 4b, the registration scripts in step 4c.

## What a corral session needs

- The plugin (or `opencode.json` / the pi extension) installed **in the sandbox**, from
  the marketplace: no read grant into a host copy, no `paths.ro` entry for the bus.
- A login store in the sandbox's private home, written once by the browser flow
  ([RT-6.34](../docs/arc42/06-runtime-view.md#634-login-and-the-local-approval)),
  since a sandbox's `~` is not the host's.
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
