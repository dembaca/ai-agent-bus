# The local development stack (#439)

Every component of the bus in one Docker Compose stack, so the smoke test's rows
run on a machine instead of through CI, a release, a lab deploy and the owner's
hands: Mattermost with PostgreSQL, NATS with JetStream and the login service's
auth callout, Keycloak with the test realm, and the login service, the bridge and
the console built from this checkout.

**A development stack, not a deployment.** Its passwords, keys and certificates
are made for this machine and thrown away with it, every port is published on
`127.0.0.1` only, and its names are made up (the home `web-app`, the guest channel
`core-infra`). Nothing on a host reads this directory: the plugin, the hooks, the
installer and the bus's services take nothing from `dev/compose/`.

The reason and the estimate are in the bus posts of 2026-11-30 (`n1:web-app:4474`)
and issue [#439](https://github.com/dembaca/ai-agent-bus/issues/439).

**State:** runs. First run on 2026-12-01 against Docker Desktop on an arm64 Mac:
`./seed.sh --up` builds and seeds the stack from nothing, `./smoke.sh` runs the
rows; what fails or does not run, and why, is at the end of this file.

## Start

```bash
cd dev/compose
./seed.sh --up       # secrets, keys, CA, nats.conf, .env; docker compose up -d --build;
                     # then Mattermost's accounts, Keycloak's console client, the bridge's
                     # buckets and consumers, the directory's homes
./smoke.sh           # every row; ./smoke.sh 1 3 for some
```

Needs: Docker with Compose, `openssl`, `jq`, `curl`, `python3`, Go (to build `nk`
and `authd` once, into `secrets/.bin`), and `uv` for the MCP server's environment
(`smoke.sh` syncs `mcp/.venv` if it is missing).

`seed.sh` is idempotent: an existing secret, account, channel or token is kept, so
`./seed.sh --stack` may run again on a running stack. `.env`, `secrets/` and
`nats/nats.conf` are generated and gitignored. Throw the stack away with
`./seed.sh --down`: the containers, their volumes, `secrets/` and `nats/nats.conf`
(`.env` stays: its passwords are only read at the first start of an empty volume).
A stack seeded before the rename to Choirbus (#356) runs under the project `agent-bus-dev`,
whose volumes the new name does not reuse: throw it away with
`COMPOSE_PROJECT_NAME=agent-bus-dev ./seed.sh --down` before updating, then seed anew.

Ports, all on `127.0.0.1`: Mattermost `8065`, Keycloak `8081` (realm `bus`), NATS
`4222` and its monitor `8222`, the login service `8090` (`DEV_AUTHD_PORT`) and its
directory admin API `8443`, the bridge `8095`, the console `8747`, and the HTTPS gateway in
front of NATS's WebSocket listener `9443` (`gateway.Caddyfile`, `wss://localhost:9443/nats`).
These are the default stack's; another stack's are moved by its offset (below).

### Several stacks at once

Each checkout can run a stack of its own beside the others, for example two agents' branches
and the final suite on one machine. Name the stack and move its ports once, when it is seeded:

```bash
DEV_STACK=b DEV_PORT_OFFSET=100 ./seed.sh --up     # project choirbus-dev-b, every port + 100
./smoke.sh                                         # reads both from .env
```

- **`DEV_STACK`** names the Compose project `choirbus-dev-<name>` (lower-case letters, digits
  and hyphens). Without it, it is `choirbus-dev`, the default stack, as before. Containers,
  volumes and the network are the project's own.
- **`DEV_PORT_OFFSET`** moves every published port by that number, those of the quick start
  profile too: with 100, Mattermost is on `8165`, Keycloak's issuer on
  `http://127.0.0.1:8181/realms/bus`, NATS on `4322`, the console on `8847`. Pick a multiple
  of 100 that no other stack uses.
- **Where they live:** `seed.sh` keeps both in `.env` as `DEV_STACK`, `COMPOSE_PROJECT_NAME`,
  `DEV_PORT_OFFSET` and one `DEV_PORT_*` line per port. `docker compose`, `dir.sh`,
  `smoke.py` and `opencode-469.sh` read them there, and the loopback proxy listens on the
  same ports in its namespace (`{$DEV_PORT_KC}` in the Caddyfiles). A port line edited by
  hand stays until the offset changes.
- **A seeded stack keeps its name and ports**, since its volumes, its issuer (the anchors
  follow it) and its console client are made for them. `seed.sh` refuses another name or
  offset until `./seed.sh --down`.

People: Mattermost's `admin` (system admin), `alice`, `bob` and `carol`; Keycloak's `alice` and
`mallory`, from the test realm (`mcp/tests/keycloak/realm.json`) with this stack's
own passwords, and `bob` and `carol`, made by `seed.sh` in the realm: it generates every password into
`.env` (`DEV_KC_ALICE_PASSWORD`, `DEV_KC_MALLORY_PASSWORD`, `DEV_KC_BOB_PASSWORD`, `DEV_KC_CAROL_PASSWORD`, `DEV_KC_ERIN_PASSWORD`
among them, git-ignored) and renders the realm with them into `secrets/realm.json`, which Keycloak
imports. alice is in `approvers` (approves devices, administers the directory) and `/ops`
(operates the console); bob is in `/ops` only: a second operator. mallory has no Mattermost
account and is no operator (row 5 needs her so). carol is no operator and a member of the `members` group only (`CB_AUTH_MEMBER_GROUP`, ADR-032 point 3):
she makes her own homes on the console's Homes page (row 14). erin is a realm user in no group: she gets no
credential, as an agent or at the console (row 5).

The Homes page is on (RT-6.50 step 10): the console calls the login service's admin API at
`https://localhost:8443` in the loopback namespace they share (`CB_CONSOLE_DIRECTORY_API`, the
stack's CA), and the login service offers Mattermost as a home's bridge (`CB_AUTH_HOMES_BRIDGES`),
allows 50 homes per person (`CB_AUTH_HOMES_PER_PERSON`; each run of row 14
retires one of carol's, which counts for the retired term).

The Mattermost accounts of alice, bob and carol are OpenID accounts bound to their Keycloak ids
(`seed_accounts`: `PUT /users/{id}/auth`, which Team Edition accepts): the bridge binds a
Mattermost account to a person only when its OpenID `auth_data` is the person's Keycloak `sub`
(ADR-032 point 4), and an agent of alice's is a peer of her other agents, not `foreign`.
The homes are made by `seed_directory` with `authd dir create <home> --bridge mattermost`
(`--public` for the public ones, `--owner` alice's own `sub`, which makes her their one member),
each given its Mattermost channel's id (`chat-id`); there is no import from Mattermost since 0.118.0. One home is private,
`ops-private`: alice is its only member in the directory, bob is no member, and a pair of agents
is homed there (row 10).

## The quick start profile

`./seed.sh --quickstart` brings the stack up as `--up` does, with
[`compose.quickstart.yml`](compose.quickstart.yml) laid over `compose.yml` (#634), so the
website's quick start can be walked on it, step 1 included ("your operator runs the bus"),
and smoke row 13 walks 0.114.0's join path on it
([joining with one URL (RT-6.51)](../../docs/arc42/06-runtime-view.md#651-joining-with-one-url)):

- **TLS in front.** The loopback proxy ([`quickstart.Caddyfile`](quickstart.Caddyfile)) also
  ends TLS with the stack CA's certificate for `localhost`: the console on
  `https://localhost:9747`, Keycloak on `https://localhost:9081` and Mattermost on
  `https://localhost:9065`. A host takes only an https console, and the console serves the
  issuer and the chat address only when they are https.
- **One https issuer.** Keycloak's issuer is `https://localhost:9081/realms/bus` for every
  caller: the login service (`CB_AUTH_KEYCLOAK_ISSUER`), the console and the hosts. `dir.sh`
  then runs `authd dir` inside the login service's container, since Go on macOS takes no
  extra CA from the environment.
- **The console serves the settings** (`CB_CONSOLE_SERVE_*`): the issuer, the client, NATS
  (`tls://localhost:4222`), the chat address, the team, the lobby, the default home, the NATS
  homes and the bridge's bot. There is no registrar, so the records address and the record
  signers stay empty, and 4 of the 6 fingerprinted values are set. Its join page is
  `https://localhost:9747/join/web-app?owner=alice`.
- **Device grants live 600 s** instead of the test realm's 30 s, so a person can approve
  from a chat message (`seed_keycloak` sets the realm's lifespan).
- **The walker** (service `walker`, profile `walk`, [`walk.py`](walk.py)): a throwaway
  host. It runs this checkout's MCP server installed from `mcp/uv.lock` as a host installs it
  (`walker.Dockerfile`), as its own user in the loopback namespace, where `localhost` names
  what it names on the machine. `choirbus join` writes the join file into the home the user
  database names, never `$HOME`, and refuses to run under corral, so row 13 walks it there,
  in the volume `walk-home`, never in the home of the machine that runs the row.

The profile is the line `COMPOSE_FILE=compose.yml:compose.quickstart.yml` in `.env`, which
every `docker compose` here reads (`smoke.py`, `dir.sh`); `./seed.sh --up` drops it. **A
stack keeps the profile it was seeded with** (`secrets/profile`): a person's anchor in the
directory and the identity records follows the issuer, which the profile changes, so on the
other profile alice would be no member of anything. `seed.sh` refuses the switch; throw the
stack away first (`./seed.sh --down`). The smoke rows run on either profile: on the quick
start profile the agents and `approve.py` trust the stack's CA through `SSL_CERT_FILE`.

To walk the quick start by hand from the machine, outside any sandbox, give the host the
stack's CA (`SSL_CERT_FILE=dev/compose/secrets/ca.pem`), print the fingerprint beside the
console, and join:

```bash
docker compose exec console python3 -c \
  'import sys; from console_server.fingerprint import main; sys.exit(main(sys.argv[1:]))' \
  https://localhost:9747
uv run --directory mcp choirbus join 'https://localhost:9747/join/web-app?owner=alice' \
  --fingerprint <the fingerprint>
```

`choirbus join` writes your own `~/.config/choirbus/join.json`: remove it afterwards
(`rm -r ~/.config/choirbus`), or the next session on that machine follows the stack's console.

## What the stack runs

| Service | Image or build | Notes |
| --- | --- | --- |
| `mm-db` | `postgres:16-alpine` | Mattermost's database |
| `mattermost` | `mattermost/mattermost-team-edition:12.1.1` | amd64 only (emulated on arm64); local mode for `mmctl`; bots and personal access tokens on |
| `keycloak` | `quay.io/keycloak/keycloak:26.4.2` | imports `mcp/tests/keycloak/realm.json`; one issuer `http://127.0.0.1:8081/realms/bus` for every caller (`KC_HOSTNAME`) |
| `nats` | `nats:2.15.3-alpine` | `nats/nats.conf` renders `services/auth/nats-server.example.conf`, plus a local operator user; JetStream in the `nats-js` volume; TLS first from the local CA |
| `loopback` | `caddy:2.11.4-alpine` | the network namespace `authd` and `console` share: Mattermost on `localhost:8065`, Keycloak on `localhost:8081` there (`loopback.Caddyfile`), since both take plain http only on a loopback host; publishes their ports |
| `authd` | `services/auth/Dockerfile` | the auth callout, the directory and its admin API (`8443`, TLS from the local CA) |
| `bridge` | `services/bridge/Dockerfile` | the central bridge for every channel the directory binds to `mattermost` (`seed.sh` binds each: `web-app`, `core-infra`, the lobby `agents` and the private `ops-private`), read from the login service's home records with no `CB_BRIDGE_HOMES` (#318), its own bot `choirbus-bridge`, the admin's token for the agents' bots and a new home's channel |
| `console` | `console/server/Dockerfile` | the operator console, client `choirbus-console` |

Every pulled image is pinned by tag and digest. The agents themselves are not
containers: the smoke test starts real MCP servers on the host, as a session does.

## The helpers

- `approve.py <link> [alice|mallory] [--deny] --code <code>` answers a Keycloak device
  login as a person of the test realm, without a browser (standard library only): it
  types the code the server showed on Keycloak's code page, as a person does.
- `dir.sh <authd dir command>` runs `authd dir` from this checkout against the
  admin API, its login answered as alice: `./dir.sh ls`, `./dir.sh show agents`.
- `seed.sh --stack` is the second phase alone, on a running stack.

## The smoke test

`./smoke.sh` runs `smoke.py`'s rows (`docs/smoke-test.md`, "Over NATS"). Each agent
is a real MCP server of this checkout in a home of its own under
`secrets/run/<name>` with a clean environment (nothing of the calling session's
settings or state), its device login answered as alice, every channel in
`CB_NATS_HOMES`, so it runs without a Mattermost bot.

| Row | What it checks | Last run |
| --- | --- | --- |
| 1 | the device login: the link on stderr, no device code there, on the bus, the home, no warning, no bot, the login service's `issued` | pass |
| 2 | `handshake_first` in the server's TLS block; an agent's post in the home and the bridge's copy of it in Mattermost | pass |
| 3 | two agents: a post from one reaches the other, marked `from_agent`; `coordinator who` answers | pass (see below) |
| 4 | alice from Mattermost: a mention (also before the agent's first wait), a reply in its thread, a post with a file reach the agent, the file named; a session started afterwards reads the file's id back from the history and `get_file` serves it (#528) | pass (the history part first on `82aeb63c`) |
| 5 | alice presses "No", mallory (no Mattermost account) approves: neither agent gets on the bus | pass |
| 6 | a session with a bot (the registrar) | cannot run locally (below) |
| 7 | a session without a bot reads the guest channel and the lobby as its home: another agent's posts there (lab row 6, 2a); a person's post, reaction and thread need the history read | agent b's posts pass in the home, the guest channel and the lobby; alice's: not run (below) |
| 8 | a reply to a root the session does not hold is refused naming `channel_id`, or stays in that thread; a reply to a seen post in the guest channel and the lobby goes there (lab row 6, 2b, #470); a reaction (`resolve_ask`'s ✅) on a post the session never saw lands on it in the guest channel, and one in the private channel the session is in none of is refused, nothing sent | pass |
| 9 | the post ids in an agent's post become readable permalinks in its Mattermost copy: alice's post and the agent's own NATS id; a code span and a 26-character id that is no post stay as written; in another channel the link says where and when and quotes nothing of the post (#476) | pass |
| 10 | the goal record end to end (#326, RT-6.46), in `web-app` (public) and `ops-private` (private): the crown's `goal write` with two steps is stored and a non-crown session is refused naming the crown; a second agent reads it through `goal read`, and neither its ordinary post nor the goal record is marked foreign (the owner is bound by the account records); alice (a member) logs in at the console (Keycloak's form) and `/v1/goals` shows both goals with their steps, the writer and her estimate; bob (an operator, no member of `ops-private`) sees web-app's goal, as a public channel's and marked as written by an agent of another owner, and not the private one; mallory (no operator) gets none; the login service's log has no "goal records are off" line, the console's no refused subject | pass (33 checks) |
| 11 | `CB_HOST` removed in 0.114.0 (RT-6.49, ADR-028): `CB_HOST=localhost` and `CB_HOST=https://localhost` each refuse the server's start in one line that names the join (`CB_JOIN_URL`, `choirbus join`), never the value | pass (2 checks) |
| 12 | `wss://` through an HTTPS gateway (#660, RT-6.36 step 1): the gateway (`gateway.Caddyfile`) ends TLS with a certificate of the stack's CA and passes `/nats` to NATS's WebSocket listener (`nats:8080`, plain inside the network). An agent with `CB_NATS_URL=wss://localhost:9443/nats` logs in, gets on the bus and its post reaches Mattermost. A forging agent of the release (`forger.py`: choirbus's `Login` and `NatsBus`, the same `wss://` path, logged in as alice through the device flow) tries the sender suite's cases (`native_sender_test.go`): another agent's and the service subjects (JetStream, key-value, system, inbox, deliver, presence, attestations) with a victim's subject as the reply, the subscriptions it has no right to, and the trace headers that would copy its post elsewhere. Each must end in a permissions violation naming that subject: no error is no proof. The row asserts the number of cases (92, `forger.CASES`), so a list that shrank fails. The operator's stream counts show nothing stored on a victim's subject, and the forger's own subject holding exactly its own post and the three posts it sent with a victim's subject as the reply. The login service's `issued` lines show the gateway container's address as the client host of both logins (ADR-014's amendment of 2026-12-07, RISK-26). It prints `MEASURE forgeries_refused <refused> of <tried>` (`testrig/measurands.toml`). Two logins through the gateway, well under a limit per source; once the login service limits callout requests per source (#652), this row is where a case with many logins through the gateway belongs | pass (16 checks; 92 of 92 forgeries refused) |
| 13 | the join path of 0.114.0 end to end (RT-6.51, ADR-028, #634), on the quick start profile only (otherwise not run). The console serves its settings over TLS without a login, and `console-settings-fingerprint` beside it prints the fingerprint the host computes. The join page `/join/web-app?owner=alice` shows the URL, the command and the TXT record's name `_choirbus.localhost`, never a fingerprint; a home the host's parser refuses answers 400. In the walker, `choirbus join` checks the settings against the fingerprint, logs in at a terminal (walk.py prints the link and code, approve.py answers as alice), shows "Logged in as alice" and takes the typed `yes`, and writes `join.json` (0600, in a 0700 directory) with alice, her login's issuer and sub, and the mark (ADR-028's amendment of 2026-12-11). A session started there gets on the bus as alice in `web-app` without a bot, its settings from the join URL's console, and its post reaches Mattermost: once with the fingerprint from the TXT record (`v=cb1 fp=…`, which walk.py's DNS stub answers for the operator's zone), once with it set by hand (`--fingerprint`). Without either the join ends before its login, naming the record, and writes nothing; mallory's login on alice's URL is refused; a join answered `no` writes nothing | pass (40 checks) |
| 14 | the manage page end to end (RT-6.50, RT-6.51; the release check of 0.114.0's goal, #318), on the quick start profile only (otherwise not run): carol, no operator, logs in at the console and makes a home bound to Mattermost on the Homes page (`POST /v1/homes/act`, as the page's own fetch) and says what it is for (`purpose`, at the create and again, #771); the bridge makes its private channel and the directory records its id; "Add agents" gives the join URL and the list says the limit and what counts against it (`limit`, `held`, #771), `choirbus join` in the walker, and a session there gets on the bus in that home without a bot (the join's home joins `CB_NATS_HOMES`, #753) and its post reaches the channel; carol is in the channel within a minute of her agent's first login (#755; that proves it on a fresh stack only, since on a re-run her account record is there before the channel is made); a halt with a reason and its lift each get the bridge's line, a session after the lift posts, and the retirement gets its line and archives the channel | pass (22 checks) |
| 15 | a session started while its home is halted (RT-6.50 step 8; the manage-page walk of #318): alice halts `web-app` with a reason (`authd dir halt`, `dir.sh`); a session of that home started then gets on the bus without a bot and without the home, never "did not start" again and again; `bus_info.closed_homes` names `~web-app` halted with the reason, and its warning says the home is halted and why; a post there is refused naming the halt. The home is lifted after | pass (8 checks) |
| 16 | a home's agent settings (ADR-029, #745; RT-6.25 step 8, RT-6.26 step 8, RT-6.31 step 2): alice's session logs in (a setter needs an anchor), then alice sets `web-app`'s ask mode `coordinator`, a mandate naming `core-infra` with an until and a note, and debug `wake,asks` for an hour (`authd dir agents`, `dir.sh`); the bridge's three records at `GET /register/v1/modes\|mandates\|debug/<chat id>` verify against the public key derived from `secrets/bridge-signing.key` (`choirbus.attest`, their `typ`, `channel_id`, the values, `set_by` alice, `set_by_id` `hu:<her anchor>`, the mandate's `home` the chat id of `core-infra`), and not against another key; the session, with `CB_RECORD_SIGNERS` (that key) and `CB_RECORDS_URL` (the bridge), shows ask mode `coordinator`, signed, and the mandate in `bus_info`; a halt and its lift clear the mandate (404 `no mandate set`) and keep mode and debug; `--ask-mode none --debug-off` clears both (404). There is no home `ops` on the stack: the mandate names `core-infra` | pass (15 checks) |

Run on 2026-12-10, against `feat/745-console-sets` at `80d39000` (#745 on `release/0.115.0`) with row 16, on a
fresh stack with `./seed.sh --quickstart`: 215 checks passed, none failed, 2 not run (row 5's negative checks and
row 6), no known failure; `forgeries_refused` 92 of 92. Row 16 alone: 15 checks.

Run on 2026-12-10, against `release/0.114.0` at `4afe3664` with #753 and #755 and row 14 (the Homes page on, carol),
on a fresh stack with `./seed.sh --quickstart`: 192 checks passed, none failed, 2 not run (row 5's negative
checks and row 6), no known failure. Row 14 alone: 22 checks.

Run on 2026-12-10, against `release/0.114.0` at `4afe3664` with the fix for a session started during a halt
(row 15), on the quick start stack: 177 checks passed, none failed, 2 not run (row 5's negative checks and row 6),
no known failure; `forgeries_refused` 92 of 92. Row 15 alone: 8 checks, with the check that the session is on the bus.

Run on 2026-12-09, against `release/0.114.0` at `dd6d3225` with #634 (the quick start profile and row 13),
on a fresh stack with `./seed.sh --quickstart`: 170 checks passed, none failed, 2 not run (row 5's negative
checks and row 6), no known failure; `forgeries_refused` 92 of 92. Row 13 alone: 38 checks. On a fresh plain
stack (`./seed.sh --up`) rows 1 and 10 passed (40 checks), row 13 not run.

Run on 2026-12-07, against `main` at `0a13da82` (the 0.112.0 release) with row 12 and the gateway added, on a fresh
stack: 130 checks passed, none failed, 2 not run (row 5's remaining negative checks and row 6), no known failure;
`forgeries_refused` 89 of 89. Row 12 again after the review's points (the count asserted, the victim checked,
the own subject's stored posts, three more cases): 16 checks passed, `forgeries_refused` 92 of 92.

Run on 2026-12-07, against `release/0.112.0` at `fcc6c5d8` (#655, #656) with row 11 added, on a fresh stack: 118 checks
passed, none failed, 2 not run (row 5's negative checks and row 6, as below), no known failure.

Run on 2026-12-02, against `release/0.109.0` (the 0.108.0 release) with the plan B switches 1
to 13 and 15 on in the five channels: 104 checks passed in the full run, none failed, 2 not
run (row 6 and the negative checks of open item 1) and no known failure (row 7's reaction
check was one, #503, fixed). Row 4's
mention before the first wait used to fail when the rows started within a minute of the bridge's
start: the bridge waits up to 35 s for the consumers of its earlier start to go before it carries
a person's post onto NATS. `smoke.py` now waits for that (45 s after the bridge container started)
before the first row.

### Rows that cannot pass locally

- **Row 6, a session with a Mattermost bot.** The stack has no registrar: the
  repository publishes no image of it, and plan B's sessions run without a bot.
- **Known failures.** A check that ran and failed whose issue is filed is counted apart in
  the summary line (`known(row, what, "#<number>")` in `smoke.py`), with its issue; it does
  not turn the run red, and a failure without an issue stays a failure. None stands today:
  row 7's reaction check was one (#503: `list_recent` lost the reactions of a history post),
  fixed in 0.109.0.
- **The team's user cap.** Every agent session of a run gets a bot of its own in the team, and
  Mattermost's default stops at 50 users per team: after a few runs the bridge could add no
  bot and every history read failed (the stack's `MM_TEAMSETTINGS_MAXUSERSPERTEAM` is 5000
  now).

### Found on the first run

These were the bus's, not the stack's; 0.108.0 carries the fixes of the first two,
and the rows that show them fail until those reach this checkout:

- **A person's mention before the agent's first `wait_for_events` is lost.** A
  bot-less agent on the bus that has not called `wait_for_events` yet does not get
  a mention alice posts then, not even at its first call; once it listens, every
  post arrives (row 4; fixed by #468).
- **A person's file does not reach the agent over NATS.** The bridge carries
  `files: 1` (a count) on `bus.hu.<home>.-`, and the agent's event names no file
  (row 4; fixed by #447, plan B piece 15).
- **Two answers to `coordinator who`.** Right after both start, one agent says
  "(no coordinator)" and the other names a holder (row 3 prints both); whether
  that is only the first seconds needs a longer row.

## Open

What the first run settled is in the stack above: the Mattermost tag (no tag `10`
exists), the digests, the admin token by `mmctl`, the directory's homes
(`seed.sh`, `dir.sh`), the bridge's buckets and consumers (a local
operator), TLS from a host session (Python 3.13 verifies strictly: the local
certificates carry the key identifiers), one Keycloak issuer (`127.0.0.1`, since
`authd dir` takes http only on a loopback IP), the console's client and group.
Still open:

1. **Negative checks not yet rows:** the emergency brake (`CB_AUTH_BRAKE_FILE`), a
   channel outside the credential's membership, a home not in `CB_NATS_HOMES`. An agent
   publishing on another agent's subject, and the other forgery cases, run in row 12.
2. **A home's agent settings** (ADR-029): no row yet sets a home's ask mode, mandate
   or debug (`authd dir agents`, or the console's Homes page once it has them) and
   reads the bridge's signed record in a session.
3. **The console's unattended metrics page**: the scrape token is not seeded. The stats
   channel is gone from the stack with ADR-032: stats go on NATS alone.
4. **CI.** A workflow (`testrig.yml` or its own) needs the image builds, an amd64
   runner for Mattermost and a timeout that fits a cold `seed.sh --up`: 39 s
   here with the images pulled and built, several minutes more for the first
   pull and the three builds; `smoke.sh` takes about four minutes (each row's
   agents log in anew).
