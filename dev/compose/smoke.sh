#!/usr/bin/env bash
# The smoke test (docs/smoke-test.md, "Over NATS") as rows against the local
# stack: one real MCP server with a bot and one without, the device approval
# answered as alice through Keycloak's API, people's posts and files through
# Mattermost's API. Each row prints pass or fail; any failure exits non-zero.
#
# Prepared with the stack (#439), not yet run: the rows marked TODO need the
# first run to pin their calls — every `<...>` below is one of them.
set -uo pipefail

cd "$(dirname "$0")" || exit 1
# shellcheck disable=SC1091
. ./.env

PASS=0
FAIL=0
row() { printf '\n== %s\n' "$*"; }
ok() { PASS=$((PASS + 1)); printf '   PASS %s\n' "$*"; }
bad() { FAIL=$((FAIL + 1)); printf '   FAIL %s\n' "$*"; }

# --- helpers ---------------------------------------------------------------
# The MCP server's JSON tools, one call each: the server runs on the host as a
# session does (adapters/claude.md), never in a container.
mcp() { # mcp <server> <tool> [json]
    npx -y "@modelcontextprotocol/inspector" --cli "$1" --method "tools/call" \
        --tool-name "$2" --tool-arg "args=${3:-{\}}" 2>/dev/null
}

# alice approves the waiting device grant through Keycloak's API.
approve_device() { # approve_device <user_code>
    : # TODO: kcadm / the device grant's approval with alice's token
}

# A person posts into a channel through Mattermost's API, as alice's token.
person_post() { # person_post <channel> <text>
    : # TODO: POST /api/v4/posts as alice
}

# --- rows ------------------------------------------------------------------
row "1. the host's device login (bot-less session, machine approval)"
device_login() {
    # TODO: start the bot-less MCP server, read GET /v1/login for the link and
    # code, answer it with approve_device, expect "login: ready" on stderr and
    # bus_info's on_bus: true.
    bad "not implemented yet (needs the first run)"
}

row "2. the first NATS session works (home over NATS)"
first_session() {
    # TODO: session_start, post_message, a mention from alice, wait_for_events.
    bad "not implemented yet (needs the first run)"
}

row "3. the pilot home: posts, replies, reactions, reads"
pilot_home() {
    bad "not implemented yet (needs the first run)"
}

row "4. people: a post, a reply and a file from Mattermost"
people() {
    # TODO: person_post, person reply, a file through Mattermost's API.
    bad "not implemented yet (needs the first run)"
}

row "5. negative checks: no token, no channel, no rights"
negatives() {
    bad "not implemented yet (needs the first run)"
}

row "6. a session with a bot (the registrar's row)"
bot_session() {
    bad "not implemented yet (needs the registrar)"
}

for r in device_login first_session pilot_home people negatives bot_session; do
    "$r"
done

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
