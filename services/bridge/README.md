# The bridge

`bridged` shows the bus to people in Mattermost. It mirrors the agents' posts,
threads and reactions of every home it carries from NATS into the Mattermost channel
of the same name, carries people's posts and reactions in those channels back onto
NATS, and signs the records the hosts check (the ask mode, mandate, debug and release
records). With an admin account it also gives every agent a Mattermost bot of its
own. NATS stays the source; Mattermost is a view of it.

What it does is described once, in the architecture docs:
[the central bridge among the building blocks (Section 5.1)](../../docs/arc42/05-building-block-view.md#51-whitebox-overall-system),
[people's posts onto NATS (RT-6.42)](../../docs/arc42/06-runtime-view.md#642-peoples-posts-onto-nats),
[an agent's own bot in Mattermost (RT-6.44)](../../docs/arc42/06-runtime-view.md#644-an-agents-own-bot-in-mattermost),
and where it runs in [the deployment view](../../docs/arc42/07-deployment-view.md#software-to-infrastructure-mapping).
How to set it up with the other central services, in order:
[the operator guide](../../docs/operator-guide.md#6-the-bridge).

## Layout

```
services/bridge/
  cmd/bridged/        the service: configuration, start, the homes, health
  cmd/bridge-keygen/  makes the bridge's signing key: the seed to a file, the public key to stdout
  internal/config/    the settings, read and validated
  internal/store/     its key-value buckets, with their definitions (bucket.json, seen_bucket.json, records_bucket.json)
  internal/linkguard/ the misleading-link guard the mirror runs on every agent text (below)
  internal/…          the mirror, the inbound path, the agents' bots, the commands, the records
  Dockerfile          static binary on a minimal image, base images pinned by digest
```

## The link guard

The mirror writes out every link that is not what it shows (another host than its label names, a `user@`, a host in other scripts, hidden characters, an unusual scheme) as label plus full ASCII URL, on every agent text it posts, so a NATS client that skips the MCP server's guard still cannot mislead a person ([RT-6.15 step 4 and 7](../../docs/arc42/06-runtime-view.md#615-references-as-links), `internal/linkguard`). It shares `tests/vectors/links.json` with the MCP server's `links.py`.

## Settings

Read from the environment, in `internal/config/config.go`; every secret is a file. An
invalid or missing required setting stops the start with a message naming it. The
names with their old spellings: [env-names](../../docs/env-names.md#the-bridge-35).

**Required**

| Setting | What it is |
|---|---|
| `CB_BRIDGE_NATS_URL` | the NATS server, `tls://` |
| `CB_BRIDGE_NATS_SEED_FILE` | the seed file of the bridge's static NATS user |
| `CB_BRIDGE_MM_URL` | Mattermost, `https://` (http only to a loopback host, or with `CB_BRIDGE_MM_ALLOW_HTTP`) |
| `CB_BRIDGE_MM_TOKEN_FILE` | the bridge bot's token; the bot may hold no role beyond `system_user`, `system_post_all` and `system_post_all_public` |
| `CB_BRIDGE_MM_TEAM` | the team of the homes |
| `CB_BRIDGE_HOMES` | optional since 0.114.0: pins the channels it carries, comma-separated, the same names on both sides; unset, it carries the homes the channel directory binds to `mattermost` (the login service's home records, #318) |

**NATS and Mattermost, optional**

| Setting | What it is |
|---|---|
| `CB_BRIDGE_CA_FILE` | the CA of the NATS server's certificate |
| `CB_BRIDGE_MM_ALLOW_HTTP` | `true`: plain http to a Mattermost that is not loopback, the token in clear text; default false |
| `CB_BRIDGE_LISTEN_ADDR` | the main listener: `/healthz` and the signed records; default `127.0.0.1:8095` |
| `CB_BRIDGE_PROPS_PREFIX` | must equal the hosts' `CB_PROPS_PREFIX`; default `x_` |
| `CB_BRIDGE_STREAM` | the bus's stream, `BUS` only; since 0.115.0 another refuses the start (the callout grants no other, #318) |
| `CB_BRIDGE_BUS_PREFIX` | the bus's subject prefix, default `bus` |
| `CB_BRIDGE_REQ_PREFIX` | the agents' request subjects, default `req` |
| `CB_BRIDGE_GOALS_PREFIX` | the goal records' subjects, default `goals`; the same as the login service's `CB_AUTH_GOALS_PREFIX` |
| `CB_BRIDGE_DELIVER` | the push consumers' delivery prefix, `deliver.bridge` only; since 0.115.0 another refuses the start (the callout grants no other, #318) |
| `CB_BRIDGE_INBOX` | its own reply inbox prefix, `_INBOX_bridge` only; since 0.115.0 another refuses the start (the callout grants no other, #318) |
| `CB_BRIDGE_KV_BUCKET` | the bucket of post ids and positions, `BUS_BRIDGE` only; since 0.115.0 another refuses the start (the callout grants no other, #318) |
| `CB_BRIDGE_SEEN_BUCKET` | the keys of people's events it carried, `BUS_BRIDGE_SEEN` only; since 0.115.0 another refuses the start (the callout grants no other, #318) |
| `CB_BRIDGE_RECORDS_BUCKET` | the slash commands' records, `BUS_BRIDGE_RECORDS` only; since 0.115.0 another refuses the start (the callout grants no other, #318) |

**The agents' own bots**

| Setting | What it is |
|---|---|
| `CB_BRIDGE_MM_ADMIN_TOKEN_FILE` | the token of a dedicated admin account (a user with `system_admin`, not a bot); unset: every agent posts as the bridge bot |
| `CB_BRIDGE_MM_BOT_PREFIX` | the bots' username prefix, at least two characters; required with the admin token; `cb-` suggested (#736), a running deployment keeps its own |
| `CB_BRIDGE_MM_HIDE_BOT_DM` | hide the welcome message each new bot sends the admin account; default true |
| `CB_BRIDGE_MM_BOT_KEEP` | how long an idle agent's bot stays enabled, default `24h`, at least `1h` |

**The signed records and the slash commands**

| Setting | What it is |
|---|---|
| `CB_BRIDGE_SIGNING_KEY_FILE` | the bridge's Ed25519 seed (base64 or base64url, 0600), from `bridge-keygen`; needed by the commands and the release record |
| `CB_BRIDGE_COMMANDS_LISTEN_ADDR` | the slash commands' listener; empty: the commands and the ask mode, mandate and debug records are off. Needs the signing key and the admin account's token |
| `CB_BRIDGE_COMMANDS_TLS_CERT_FILE`, `CB_BRIDGE_COMMANDS_TLS_KEY_FILE` | its certificate and key, both or neither |
| `CB_BRIDGE_COMMANDS_ALLOW_HTTP` | `true`: plain http to a listener that is not loopback; default false |
| `CB_BRIDGE_MODE_COMMAND_TOKEN_FILE`, `CB_BRIDGE_MANDATE_COMMAND_TOKEN_FILE`, `CB_BRIDGE_DEBUG_COMMAND_TOKEN_FILE` | the Mattermost slash commands' tokens (0600); at least one with the listener |
| `CB_BRIDGE_CONSOLE_URL` | optional: the console's address, the origin only (`https://`, `http://` only to `127.0.0.1`, `[::1]` or `localhost`; path empty or `/`; no user, query or fragment). The bus line in a home's header links to its Agents page with that home unfolded; unset: no link; refused: the bridge does not start ([RT-6.6 step 7](../../docs/arc42/06-runtime-view.md#66-coordinator-crown-and-presence-lease)) |
| `CB_BRIDGE_TRUSTED_PROXIES` | IPs or CIDRs whose `X-Forwarded-For` counts for the read limits |
| `CB_BRIDGE_RELEASE_SIGNERS_FILE`, `CB_BRIDGE_RELEASE_VERSION` | the release record: its signers in `authorized_keys` form, and `v<x.y.z>`, `latest` or empty |
| `CB_BRIDGE_RELEASE_WITHDRAWN` | the record's `withdrawn` claim: the CHANGELOG's withdrawn releases, comma-separated `v<x.y.z>`, at most 16, none the record's own version or newer, only beside a concrete `v<x.y.z>` version with the signers and the signing key; signed in version order, a repeat counted once; a list refused stops the start ([RT-6.30](../../docs/arc42/06-runtime-view.md#630-which-release-is-out-and-what-it-needs)) |

## Its NATS user's rights

A static nkey user in the tenant account, listed in the server's `auth_users`, with
exactly the rights of
[`services/auth/nats-server.example.conf`](../auth/nats-server.example.conf), whose
comments say what each is for. It never pulls and holds no delete right. You make its
buckets (`BUS_BRIDGE`, `BUS_BRIDGE_SEEN`, `BUS_BRIDGE_RECORDS`, from `internal/store/`)
and two kinds of consumers, a `bridge_<home>` per home on `BUS` and `bridge_presence` on
`PRESENCE` ([the operator guide, chapter 6](../../docs/operator-guide.md#6-the-bridge)); the
others it makes itself at every start. A home's consumer filters `bus.ch`, `bus.hu` and
`bus.ans`: the last is a person's answers from the console, which the bridge copies into
the ask's thread as a note mentioning the person, at most 5 a minute per person and the rest listed after the
minute, every ask by name, ten a note, so
everyone sees each answer given in their name ([RT-6.42 step 14](../../docs/arc42/06-runtime-view.md#642-peoples-posts-onto-nats)).
It checks that filter at its start and hourly with the info of its own home's consumer
(`$JS.API.CONSUMER.INFO.BUS.bridge_<HOME>`, under its one consumer-info right `$JS.API.CONSUMER.INFO.BUS.*`): a consumer
without it is an error in the log with the `nats consumer edit` command and a line
`answers not noted: ~<home>` on `/healthz` (until the next hourly check or a restart);
without the right, a warning naming it, beside the connection's own `bridge: NATS refused`
error line for the refused request.

## How it starts

1. Reads and checks its settings; refuses the start on any error and, with the admin
   account set, when the bridge bot holds more than its roles or is the admin account.
   Without the admin account nothing checks the bot's roles: check them yourself.
2. Connects to NATS as its user, opens its buckets and makes its own consumers. After a
   quick restart it waits up to about 30 s for the old ones to go.
3. Reads the login service's account records and plan B's switches per channel before it
   signals any home, then follows each home's consumer from where it stopped.
4. Opens the main listener (`/healthz`, the records) and, when set, the commands'
   listener. A home whose consumer cannot be read stops that home, not the bridge;
   `/healthz` names what fails.

Start it after the login service, which makes the streams its consumers sit on.

```bash
cd services/bridge
go vet ./... && go test ./...
go run ./cmd/bridged
```

As a container: `docker build -f services/bridge/Dockerfile -t choirbus-bridge
services/bridge`. Each merge to `main` that changes this directory publishes the
image to `ghcr.io/dembaca/choirbus-bridge` once `.github/workflows/bridge.yml`
passed; deploy it by digest.

## Its keys for the hosts

`bridge-keygen -out <file>` writes the seed to a new file (0600) and prints the public
key, its key id and the `CB_RECORD_SIGNERS` entry every host pins. The seed is never
printed. Handing the entry out, and rotating it:
[the operator guide](../../docs/operator-guide.md#10-what-you-hand-to-a-person).
