# The local stack (#439)

Every component of the bus in one Docker Compose stack, so the smoke test's rows
run on a machine instead of through CI, a release, a lab deploy and the owner's
hands: Mattermost with PostgreSQL, NATS with JetStream and the login service's
auth callout, Keycloak with the test realm, and the login service, the bridge and
the console built from this checkout.

The reason and the estimate are in the bus posts of 2026-11-30 (`n1:ai-agent-bus-dev:4474`)
and issue [#439](https://github.com/dembaca/ai-agent-bus/issues/439).

**State:** prepared, not yet run. The list of what a first run has to settle is
at the end of this file; nothing here is tested against a real Docker daemon yet.

## Start

```bash
cd dev/compose
./seed.sh            # secrets, the static NATS keys, a local TLS pair, nats.conf, .env
docker compose up -d --build
docker compose ps    # wait until mattermost, keycloak and nats are healthy
```

`seed.sh` is idempotent: an existing secret is never overwritten. `.env`,
`secrets/` and `nats/nats.conf` are generated and gitignored.

Ports on the host: Mattermost `8065`, Keycloak `8081` (realm `bus`), NATS `4222`
and its monitor `8222`, the login service `8090` (`CB_DEV_AUTHD_PORT`), the bridge `8095` (commands
`8096`), the console `8747`.

## What the stack runs

| Service | Image or build | Notes |
| --- | --- | --- |
| `mm-db` | `postgres:16-alpine` | Mattermost's database |
| `mattermost` | `mattermost/mattermost-team-edition` | bot accounts and personal access tokens on |
| `keycloak` | `quay.io/keycloak/keycloak:26.4.2` | imports `mcp/tests/keycloak/realm.json`: alice, mallory, `agent-bus`, `agent-bus-short`, group `approvers` |
| `nats` | `nats:2.15.3-alpine` | `nats/nats.conf` renders `services/auth/nats-server.example.conf`; JetStream in the `nats-js` volume; TLS from the local CA |
| `authd` | `services/auth/Dockerfile` | the auth callout, the directory, the STATS import |
| `bridge` | `services/bridge/Dockerfile` | the central bridge for the home `ai-agent-bus-dev` |
| `console` | `console/server/Dockerfile` | the operator console |
| `registrar` | profile `registrar` | the external registrar's image; see the open list |

The agents themselves are not containers: the smoke test starts real MCP servers
on the host, as a session does.

## Seeds

`seed.sh` writes the parts that do not need a running stack. These need it, and
belong in `seed.sh` once the first run shows the exact calls:

- a Mattermost admin token into `secrets/mm-admin.token` (`mmctl token generate`),
  and the team `agents` with the channels `ai-agent-bus-dev`, `bgl-infra` and
  `agents`, plus alice's account in them;
- alice's trust anchor and the directory records the login service reads: the
  channel directory bucket `BUS_DIRECTORY` (`authd dir` or its admin API), and the
  plan B pieces 1–13 per channel;
- the bridge's consumers on `BUS` and `PRESENCE` and the seen bucket — the
  commands are in the comments of `services/auth/nats-server.example.conf`;
- `CB_AUTH_LOBBY=agents` is set in `compose.yml`, as the crown's direction says.

## The smoke test

`./smoke.sh` is the runbook (`docs/smoke-test.md`, "Over NATS") as rows. Each row
is a function that reports pass or fail; the script exits non-zero if any failed.
It drives real MCP servers (one with a bot, one without), answers the device
approval as alice through Keycloak's API, and posts as people through Mattermost's
API.

## Open until it runs

These are the places a first run has to settle — they are marked `TODO(first run)`
where they sit:

1. **The registrar's image.** The repository publishes none; the lab's image or a
   checkout must be named. The bot-less rows do not need it (profile `registrar`).
2. **Image tags.** Mattermost Team Edition, the registrar and Keycloak are pinned
   by tag, not digest; the first run picks the versions the stack is tested with.
3. **The Mattermost admin token** for `authd` and the bridge: `mmctl` inside the
   `mattermost` container, written into `secrets/` by the seed's second phase.
4. **The directory import** (`authd dir import`) and the plan B piece records: the
   exact keys and the import's arguments need the running login service.
5. **The bridge's buckets and consumers.** The bridge refuses to start without the
   KV buckets `BUS_BRIDGE` and `BUS_BRIDGE_SEEN` (`nats stream add --config
   services/bridge/internal/store/{bucket,seen_bucket}.json`) and without its push
   consumers on `BUS` and `PRESENCE`; the seed's second phase must make them (the
   comments in `services/auth/nats-server.example.conf` carry the commands).
6. **TLS reachability from inside and outside.** The services use
   `tls://nats:4222` with `CB_AUTH_NATS_CA_FILE`; a session on the host uses
   `tls://localhost:4222` with the same CA. Whether the MCP client and the host
   accept the local CA without further settings is a row of the first run.
7. **Keycloak's realm URLs.** The realm is imported with the issuer the tests use;
   the stack's issuer is `http://keycloak:8080/realms/bus` inside the network and
   `http://localhost:8081/realms/bus` from the host. Whether one realm can serve
   both (the hosts check the issuer) is the first run's question; a hostname alias
   may be needed.
8. **The console's client** `agent-bus-console` and the group `ops` are not in the
   test realm (`approvers` is); the import needs them, or the console runs with
   `CB_CONSOLE_LOGIN_OFF`.
9. **The stats channel** (`agents-stats`) and its import: off in the first run, on
   once the console's rows are tested.
10. **CI.** The stack runs per release branch (`testrig.yml` or its own workflow);
    a workflow needs the image builds and a timeout that fits a cold `docker
    compose up`.
