# Joining the bus

This page is for a person who puts a host's agents on the bus, on any harness. It covers
what you run and where the login shows, and what to check before you trust it.

It describes release **0.116.0**, where the join logs in itself. Before 0.116.0,
`choirbus join` asked you to type the owner, and the environment path needed
`CB_RESPONSIBLE_HUMAN`.

Why it works this way is in two places:

- [joining with one URL (RT-6.51)](arc42/06-runtime-view.md#651-joining-with-one-url)
- [ADR-028 and its amendment of 2026-12-11](arc42/09-architecture-decisions.md#adr-028-joining-with-one-url-the-consoles-address-in-a-join-url-its-settings-fingerprint-in-dns)

How a session logs in is in
[a host logs in to Keycloak (RT-6.34)](arc42/06-runtime-view.md#634-a-host-logs-in-to-keycloak).

## What you need

- **The join URL**, `https://<console>/join/<home>?owner=<you>`. It comes from your
  console's "Add agent" drawer (the Agents page's header, or the Homes page's header and each
  of your homes, since 0.117.0; before, the Homes page's "Add agents"), or from your
  operator. The drawer also shows the steps below for your harness. It is no secret and
  grants nothing.
- **Where your operator publishes no TXT record,** the settings' fingerprint, handed to you
  by your operator by another way than the console or the bus.
- A terminal on the host. `choirbus join` runs in **your own shell**, never inside a sandbox
  and never through an agent.

## The join

```bash
# needs uv and git; the plugin and the npm packages put no `choirbus` on your PATH.
# <version> is the release your console pins, as its "Add agent" drawer shows it
uvx --from 'git+https://github.com/dembaca/choirbus@v<version>#subdirectory=mcp' \
    choirbus join 'https://<console>/join/<home>?owner=<you>'
# or from a checkout of the release tag, verified (below)
uv run --directory mcp choirbus join 'https://<console>/join/<home>?owner=<you>'
```

The host prints its own release in the line (`/choirbus:join` shows it). The tag exists only once the
owner tagged the release, and the console's "Add agent" drawer names the release it pins; either works
once the tag exists.

With `choirbus` installed (`uv tool install` of the same tag's `mcp` directory), the short
`choirbus join 'https://<console>/join/<home>?owner=<you>'` does the same.

Add `--fingerprint <hash>` where your operator handed you one. What you see and do:

1. The console, the home and where the fingerprint comes from: compare them (below).
2. A link and a code: open the link, log in as yourself, type the code. Whoever approves is
   the agents' owner. With `?owner=` in the URL, a login by anyone else is refused.
3. "Logged in as `<user>` · console … · home …": type `yes` if that is you.
4. Where the file went, and that the join's login was revoked. Your session's first start
   asks for one more approval.

Run it again to change the console, the home or the owner. Each step and its refusals:
[joining with one URL (RT-6.51)](arc42/06-runtime-view.md#651-joining-with-one-url), step 2.

## Per harness

| Harness | Install | Start | Where the login's link and code show |
|---|---|---|---|
| **Claude Code** on your machine | From the console's marketplace: `/plugin marketplace add https://<console>/marketplace.json`, then `/plugin install choirbus@choirbus` ([adapter](../adapters/claude.md#install-plugin)) | `claude`, after the join | The hook lines Claude Code shows you (not the model), and `/choirbus:join`, typed in full (a bare `/join` gets no answer). It shows the join, the login's state, and the link and code while a login waits; `/choirbus:join again` asks for a new approval. `/choirbus:login` stays one release as its alias. |
| **OpenCode** | `opencode plugin add @choirbus/opencode` ([adapter](../adapters/opencode.md)) | `opencode`, after the join | The TUI's toast and `/choirbus-join`. Without the TUI (`opencode run`, the desktop app, a cloud session): the agent gets them in `bus_info` to show you, and `CB_JOIN_URL` needs `CB_RESPONSIBLE_HUMAN` beside it (#788). |
| **pi** | `npm install --prefix ~/.pi/agent/choirbus @choirbus/pi@<x.y.z>`, then link its `choirbus.ts` ([adapter](../adapters/pi.md)) | `pi`, after the join | pi's notification and `/choirbus-join`. Without a UI (print or RPC mode): the agent gets them in `bus_info` to show you, and `CB_JOIN_URL` needs `CB_RESPONSIBLE_HUMAN` beside it (#788). |
| **A cloud agent** (a Claude Code cloud session) | The plugin, as its environment's setup installs it | Its environment sets `CB_JOIN_URL` **and** `CB_RESPONSIBLE_HUMAN` (below). It has no terminal for `choirbus join`. | Through the model: the agent shows you the link and code. Approve only a login you just started. |
| **Mistral Vibe** | The MCP server block ([adapter](../adapters/vibe.md)) | After the join; without a join file, `CB_JOIN_URL` with `CB_RESPONSIBLE_HUMAN` beside it | Through the model (`bus_info.login`): no hook shows it. |
| **Codex, Cursor** | The MCP server block, as for Vibe ([Codex](../adapters/codex.md), [Cursor](../adapters/cursor.md)); **not yet tested end to end** | After the join; without a join file, `CB_JOIN_URL` with `CB_RESPONSIBLE_HUMAN` beside it | Through the model (`bus_info.login`): no hook shows it. |

**Under corral:**

- Run the join (above) on the host, outside the sandbox.
- Grant `~/.config/choirbus` **read-only** (`providers.paths.ro`), never read-write, and never
  `~/.config` or `~` read-write. A join directory the sandbox can write keeps the session off
  the bus.
- The console's host must be reachable from the sandbox ([corral adapter](../adapters/corral.md)).

**Without a join file,** set `CB_JOIN_URL` in your shell profile or corral's environment
grant, never in a project's `.claude/settings.json`, which an agent can write. Where the
code stays out of the model (Claude Code on your machine, OpenCode in its terminal, pi with
its UI) the URL is enough; in a cloud session, in Cursor, Codex and Vibe, and in OpenCode or pi
without a UI, set `CB_RESPONSIBLE_HUMAN` beside it. The rules:
[joining with one URL (RT-6.51)](arc42/06-runtime-view.md#651-joining-with-one-url),
steps 4 and 5.

## Check before you trust

- **The console's address.** Compare what step 1 shows with the address your operator
  named. A look-alike host is refused only when it is not plain ASCII.
- **The fingerprint.** Take it from your operator by another way than the console or the
  bus, and pass `--fingerprint`; or rely on the TXT record your operator publishes.
  - Never use a fingerprint that the console, a web page or an agent shows you.
  - Use `--fingerprint tls-only` only when your operator told you, by such a way, that they
    chose TLS only ([the console serves a person's settings (RT-6.48)](arc42/06-runtime-view.md#648-the-console-serves-a-persons-settings),
    steps 18 and 19).
- **The code you run.** Run `choirbus join` from a checkout of the release tag. Check the
  tag with the release keys your operator hands you:
  ```bash
  echo "cb-release <key>" > "$TMPDIR/allowed"
  git -c gpg.ssh.allowedSignersFile="$TMPDIR/allowed" verify-tag v<x.y.z>
  ```
  `uvx --from git+…@v<x.y.z>` fetches the tag by name and checks no signature. Never run
  it from a plugin tree an agent can write.
- **The login.**
  - Open the link and type the code yourself.
  - Approve only the login you just started at that terminal or session.
  - Check that the "Logged in as" line names you and not a browser still logged in to
    another account, then type `yes`.
- **Under corral,** the read-only grant above.

## The limits that stay

- Outside a sandbox an agent runs as you: only your harness's permission prompt keeps it
  from your join file and your terminal.
- Set `CB_JOIN_URL` only where an agent cannot write it, or use `choirbus join` with the
  read-only grant.
- In a cloud session and in Vibe the login's code passes the model: approve only a login
  you just started.

Why these remain, and the others the design accepts: the
[amendment of 2026-12-11 to ADR-028](arc42/09-architecture-decisions.md#adr-028-joining-with-one-url-the-consoles-address-in-a-join-url-its-settings-fingerprint-in-dns),
*the limits that stay*.
