#!/usr/bin/env bash
# Prepares the local stack: generated secrets, the static NATS keys, a local TLS
# pair, the rendered nats.conf, and .env. Idempotent: it never overwrites an
# existing secret, so a second run keeps the stack's identity.
#
#   ./seed.sh                 # secrets + configs only
#   ./seed.sh --up            # then docker compose up -d --build, and the
#                             # second phase: Mattermost's accounts and tokens
#   ./seed.sh --quickstart    # as --up, with the quick start profile laid over
#                             # (compose.quickstart.yml, #634): the console's
#                             # settings, Keycloak and Mattermost over TLS
#   ./seed.sh --stack         # the second phase alone, on a running stack
#   ./seed.sh --down         # the stack thrown away: containers, volumes,
#                             # secrets/ and nats/nats.conf (.env stays: its
#                             # passwords are read at an empty volume's start)
#
# A development stack, not a deployment: nothing on a host reads this directory.
# Needs: docker, openssl, jq, and `nk` on PATH or Go to build it (go install
# github.com/nats-io/nkeys/nk@$NK_VERSION, into secrets/.bin).
set -euo pipefail

cd "$(dirname "$0")"
umask 077

# The home and the channels people post in. The bridge carries every channel the
# directory binds to mattermost (#318), the stats channel too; the list only fills
# the <HOME> of the example configuration's comments.
HOME_CHANNEL=web-app
# ops-private is the one private channel: the directory lists alice alone as its member, so
# row 10 can show a member reading its goals and an operator who is no member not.
PRIVATE_CHANNEL=ops-private
BRIDGE_HOMES=("$HOME_CHANNEL" core-infra agents "$PRIVATE_CHANNEL")
SECRETS=secrets
CONF=nats/nats.conf
# The version services/auth/go.mod pins, so a run builds the same tool.
NK_VERSION=v0.4.17
say() { printf '%s\n' "$*" >&2; }

# --- the stack's name and ports -----------------------------------------------
# Several stacks run side by side on one machine, one per checkout: DEV_STACK names the stack
# (Compose project choirbus-dev-<name>; none: choirbus-dev, as before), DEV_PORT_OFFSET moves
# every port it publishes (0: the ports below). Given once in the environment
# (`DEV_STACK=b DEV_PORT_OFFSET=100 ./seed.sh --up`), both are kept in .env with each port,
# where docker compose, dir.sh and smoke.py read them. The port lines are written when the
# offset is first set or changes; a line edited by hand stays until then.
PORTS=(DEV_PORT_MM=8065 DEV_PORT_KC=8081 DEV_PORT_NATS=4222 DEV_PORT_NATS_MON=8222
       DEV_PORT_GATEWAY=9443 DEV_AUTHD_PORT=8090 DEV_PORT_ADMIN=8443 DEV_PORT_CONSOLE=8747
       DEV_PORT_BRIDGE=8095
       DEV_PORT_QS_CONSOLE=9747 DEV_PORT_QS_KC=9081 DEV_PORT_QS_MM=9065)
env_get() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -1; }
env_set() {
    grep -v "^$1=" .env > .env.new 2>/dev/null || true
    printf '%s=%s\n' "$1" "$2" >> .env.new
    mv .env.new .env
}
env_drop() {
    grep -v "^$1=" .env > .env.new 2>/dev/null || true
    mv .env.new .env
}
stack_settings() {
    touch .env
    local saved_stack saved_off stack off p
    saved_stack=$(env_get DEV_STACK)
    saved_off=$(env_get DEV_PORT_OFFSET)
    stack=${DEV_STACK-$saved_stack}
    off=${DEV_PORT_OFFSET-${saved_off:-0}}
    if ! [[ $stack =~ ^([a-z0-9][a-z0-9-]{0,29})?$ ]]; then
        say "DEV_STACK: lower-case letters, digits and hyphens, at most 30"; return 1
    fi
    if ! [[ $off =~ ^[0-9]{1,5}$ ]] || ((off > 50000)); then
        say "DEV_PORT_OFFSET: a whole number from 0 to 50000"; return 1
    fi
    # A seeded stack keeps its name and ports: its volumes, its Keycloak issuer (the anchors
    # follow it) and its client's addresses are made for them.
    if [ -d "$SECRETS" ] && { [ "$stack" != "$saved_stack" ] || [ "$off" != "${saved_off:-0}" ]; }; then
        say "this stack was seeded as '${saved_stack:-(none)}' with port offset ${saved_off:-0}; ./seed.sh --down first"
        return 1
    fi
    if [ "$off" != "$saved_off" ]; then
        for p in "${PORTS[@]}"; do env_set "${p%%=*}" $(( ${p#*=} + off )); done
        env_set DEV_PORT_OFFSET "$off"
    fi
    # an empty name given (DEV_STACK=) is the default stack again: its line goes
    if [ -n "$stack" ]; then env_set DEV_STACK "$stack"; else env_drop DEV_STACK; fi
    env_set COMPOSE_PROJECT_NAME "choirbus-dev${stack:+-$stack}"
}
stack_settings
# A name the caller sets wins, as it does for docker compose (an old stack's, README).
COMPOSE_PROJECT_NAME=${COMPOSE_PROJECT_NAME:-$(env_get COMPOSE_PROJECT_NAME)}
export COMPOSE_PROJECT_NAME

# The quick start profile is one line in .env, which docker compose reads wherever it runs
# here (smoke.py, dir.sh): COMPOSE_FILE with compose.quickstart.yml laid over compose.yml.
QUICKSTART_LINE="COMPOSE_FILE=compose.yml:compose.quickstart.yml"
quickstart() { grep -qx "$QUICKSTART_LINE" .env 2>/dev/null; }
# profile <on|off>: the line written or dropped; the rest of .env is kept as it is. A stack is
# seeded under one profile for good: a person's anchor in the directory and the account records
# follows the issuer, which the profile changes (http or https), so on the other profile alice is
# no member of anything and her sessions get no plan B records. secrets/profile says which.
profile() {
    local want=plain
    if [ "$1" = on ]; then want=quickstart; fi
    if [ -s "$SECRETS/profile" ] && [ "$(cat "$SECRETS/profile")" != "$want" ]; then
        say "this stack was seeded with the $(cat "$SECRETS/profile") profile; the anchors follow the issuer,"
        say "so the $want profile needs a fresh stack: ./seed.sh --down first"
        return 1
    fi
    printf '%s\n' "$want" > "$SECRETS/profile"
    touch .env
    grep -v '^COMPOSE_FILE=' .env > .env.new || true
    if [ "$1" = on ]; then printf '%s\n' "$QUICKSTART_LINE" >> .env.new; fi
    mv .env.new .env
}

if [ "${1:-}" = --down ]; then
    docker compose down -v --remove-orphans || say "docker compose down failed; removing the files anyway"
    rm -rf "$SECRETS" "$CONF"
    say "removed: the containers, their volumes, $SECRETS/ and $CONF (.env kept)"
    exit 0
fi
mkdir -p "$SECRETS" "$(dirname "$CONF")"

# --- random passwords, once each ---------------------------------------------
# A line that is there is kept; a missing one is added, so an older .env gets
# the names added since (a database password takes effect only on an empty
# volume: after a rename, `docker compose down -v` first).
touch .env
for v in DEV_MM_DB_PASSWORD KC_ADMIN_PASSWORD DEV_MM_ADMIN_PASSWORD DEV_MM_ALICE_PASSWORD \
         DEV_KC_ALICE_PASSWORD DEV_KC_MALLORY_PASSWORD DEV_MM_BOB_PASSWORD DEV_KC_BOB_PASSWORD \
         DEV_MM_CAROL_PASSWORD DEV_KC_CAROL_PASSWORD DEV_KC_ERIN_PASSWORD; do
    if ! grep -q "^$v=" .env; then
        # Mattermost's password rules want a capital, a digit and a symbol.
        printf '%s=Aa1-%s\n' "$v" "$(openssl rand -hex 16)" >> .env
        say "added $v to .env (gitignored)"
    fi
done
# shellcheck disable=SC1091
. ./.env

# --- the test realm, with this stack's own passwords ------------------------
# mcp/tests/keycloak/realm.json with alice's and mallory's passwords replaced by
# the generated ones of .env (approve.py reads them there); Keycloak imports it at
# its first start on an empty volume.
if [ ! -f "$SECRETS/realm.json" ]; then
    jq --arg alice "$DEV_KC_ALICE_PASSWORD" --arg mallory "$DEV_KC_MALLORY_PASSWORD" '
        .users |= map(if .username == "alice" then .credentials = [{type: "password", value: $alice, temporary: false}]
                      elif .username == "mallory" then .credentials = [{type: "password", value: $mallory, temporary: false}]
                      else . end)' ../../mcp/tests/keycloak/realm.json > "$SECRETS/realm.json"
    # Read by Keycloak's user in its container.
    chmod 0644 "$SECRETS/realm.json"
    say "wrote $SECRETS/realm.json (the test realm, this stack's passwords)"
fi

# --- nk, from PATH or a one-off container -----------------------------------
NK_BIN=$(command -v nk || true)
if [ -z "$NK_BIN" ] && command -v go >/dev/null 2>&1; then
    # One build into the gitignored secrets dir, instead of a container per key.
    GOBIN="$PWD/$SECRETS/.bin" go install "github.com/nats-io/nkeys/nk@$NK_VERSION"
    NK_BIN="$PWD/$SECRETS/.bin/nk"
fi
[ -n "$NK_BIN" ] || { say "needs nk on PATH, or Go to build it (README)"; exit 1; }
nk() { "$NK_BIN" "$@"; }

# key <kind> <file>: the seed into the file, the public key on stdout.
key() {
    local kind=$1 file=$2
    if [ -f "$file" ]; then
        nk -inkey "$file" -pubout
        return
    fi
    nk -gen "$kind" > "$file"
    nk -inkey "$file" -pubout
}

CALL_OUT=$(key user "$SECRETS/callout-user.seed")
ISSUER=$(key account "$SECRETS/issuer.seed")
XKEY=$(key curve "$SECRETS/xkey.seed")
JS_USER=$(key user "$SECRETS/js-user.seed")
bridge_user_key=$(key user "$SECRETS/bridge-user.seed")
# The bridge logs in through the login service's callout with this key (no static
# user in nats.conf): the public key goes into .env, which compose gives the login
# service as CB_AUTH_BRIDGE_NKEY. Rewritten at every run, since the seed may be new.
env_set CB_AUTH_BRIDGE_NKEY "$bridge_user_key"
console_metrics_key=$(key user "$SECRETS/console-metrics.seed")
# The local stack's operator: a user of the tenant account without limits, for
# the nats CLI's buckets and consumers below. A deployment has its own; the
# repository's example names none, so the rendering below adds it.
OPS_USER=$(key user "$SECRETS/ops-user.seed")
# The bridge's signing key is the service's setting, not the callout's.
if [ ! -f "$SECRETS/bridge-signing.key" ]; then
    # base64 of a 32-byte Ed25519 seed, as CB_BRIDGE_SIGNING_KEY_FILE reads it (a
    # PEM key would be refused).
    openssl rand 32 | openssl base64 -A > "$SECRETS/bridge-signing.key"
    printf '\n' >> "$SECRETS/bridge-signing.key"
fi

# The two tokens come in the second phase, on a running stack; compose.yml mounts
# each file on its own, and Docker would make a directory for a missing one. Empty
# until then: keep() below fills an empty file in place, which the mounts see.
touch "$SECRETS/mm-admin.token" "$SECRETS/bridge-mm.token"

# --- a local CA and the NATS server's certificate ---------------------------
# With the extensions a strict verifier asks for (Python 3.13's default
# VERIFY_X509_STRICT refuses a server certificate without an Authority Key
# Identifier: "Missing Authority Key Identifier").
if [ ! -f "$SECRETS/ca.pem" ]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
        -subj "/CN=choirbus-dev CA" \
        -addext "basicConstraints=critical,CA:TRUE" \
        -addext "keyUsage=critical,keyCertSign,cRLSign" \
        -addext "subjectKeyIdentifier=hash" \
        -keyout "$SECRETS/ca-key.pem" -out "$SECRETS/ca.pem" >/dev/null 2>&1
fi
if [ ! -f "$SECRETS/server.pem" ]; then
    openssl req -newkey rsa:2048 -nodes \
        -subj "/CN=nats" \
        -keyout "$SECRETS/server-key.pem" -out "$SECRETS/server.csr" >/dev/null 2>&1
    cat > "$SECRETS/server.ext" <<'EXT'
subjectAltName=DNS:nats,DNS:localhost,IP:127.0.0.1
extendedKeyUsage=serverAuth
keyUsage=critical,digitalSignature,keyEncipherment
basicConstraints=critical,CA:FALSE
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
EXT
    openssl x509 -req -days 30 -in "$SECRETS/server.csr" \
        -CA "$SECRETS/ca.pem" -CAkey "$SECRETS/ca-key.pem" -CAcreateserial \
        -extfile "$SECRETS/server.ext" -out "$SECRETS/server.pem" >/dev/null 2>&1
    rm -f "$SECRETS/server.csr" "$SECRETS/server.ext"
fi

# The HTTPS gateway's certificate (gateway.Caddyfile, smoke row 12, #660): the same CA,
# for the name a host dials, localhost.
if [ ! -f "$SECRETS/gateway.pem" ]; then
    openssl req -newkey rsa:2048 -nodes \
        -subj "/CN=localhost" \
        -keyout "$SECRETS/gateway-key.pem" -out "$SECRETS/gateway.csr" >/dev/null 2>&1
    cat > "$SECRETS/gateway.ext" <<'EXT'
subjectAltName=DNS:localhost,IP:127.0.0.1
extendedKeyUsage=serverAuth
keyUsage=critical,digitalSignature,keyEncipherment
basicConstraints=critical,CA:FALSE
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
EXT
    openssl x509 -req -days 30 -in "$SECRETS/gateway.csr" \
        -CA "$SECRETS/ca.pem" -CAkey "$SECRETS/ca-key.pem" -CAcreateserial \
        -extfile "$SECRETS/gateway.ext" -out "$SECRETS/gateway.pem" >/dev/null 2>&1
    rm -f "$SECRETS/gateway.csr" "$SECRETS/gateway.ext"
    chmod 0600 "$SECRETS/gateway-key.pem"
fi

# --- the rendered NATS configuration ---------------------------------------
# From the repository's example, so the two never drift: every placeholder gets
# the key or path this stack uses.
sed -e "s|<SERVICE_USER_PUBLIC_NKEY>|$CALL_OUT|g" \
    -e "s|<JS_USER_PUBLIC_NKEY>|$JS_USER|g" \
    -e "s|<ISSUER_ACCOUNT_PUBLIC_KEY>|$ISSUER|g" \
    -e "s|<XKEY_PUBLIC_KEY>|$XKEY|g" \
    -e "s|<BRIDGE_USER_PUBLIC_NKEY>|$bridge_user_key|g" \
    -e "s|<CONSOLE_METRICS_PUBLIC_NKEY>|$console_metrics_key|g" \
    -e "s|<PATH_TO_SERVER_CERT>|/run/secrets/server.pem|g" \
    -e "s|<PATH_TO_SERVER_KEY>|/run/secrets/server-key.pem|g" \
    -e "s|<JETSTREAM_STORE_DIR>|/data/jetstream|g" \
    ../../services/auth/nats-server.example.conf |
# A permission line naming <HOME> once per channel the bridge serves; in a comment
# the first one alone.
awk -v homes="${BRIDGE_HOMES[*]}" '
    /<HOME>/ {
        n = split(homes, h, " ")
        if ($0 ~ /^[ \t]*#/) n = 1
        for (i = 1; i <= n; i++) { line = $0; gsub(/<HOME>/, h[i], line); print line }
        next
    }
    { print }' |
awk -v ops="$OPS_USER" '
    /^  BUS \{/ { bus = 1 }
    bus && !done && /users: \[/ {
        print
        print "      { nkey: \"" ops "\" }  # the local operator (dev/compose/seed.sh)"
        done = 1
        next
    }
    /auth_users: \[ / { sub(/auth_users: \[ /, "auth_users: [ \"" ops "\", ") }
    { print }' > "$CONF"
# The WebSocket listener the HTTPS gateway passes /nats to (gateway.Caddyfile, smoke row
# 12, #660): plain inside the compose network, its port not published; agents' credentials
# allow it (the login service, #658), a person's do not.
cat >> "$CONF" <<'WS'

# The NATS WebSocket listener behind the stack's HTTPS gateway (dev/compose/seed.sh, #660)
websocket {
  port: 8080
  no_tls: true
}
WS
grep -q "$OPS_USER" "$CONF" || { say "the operator did not get into $CONF"; exit 1; }
! grep -q '<HOME>' "$CONF" || { say "a <HOME> was left in $CONF"; exit 1; }
chmod 0644 "$CONF"
say "wrote $CONF (gitignored, keys rendered in)"

# --- the second phase: Mattermost, on a running stack -----------------------
# mmctl in local mode inside the container (MM_SERVICESETTINGS_ENABLELOCALMODE):
# no token is needed to make the first one. Every call is idempotent: an
# account, team or channel that exists is kept, a token file that exists too.
TEAM=agents
CHANNELS=("$HOME_CHANNEL" core-infra agents)  # the public ones; $PRIVATE_CHANNEL is made apart
bridge_bot=choirbus-bridge

mm_url=http://localhost:${DEV_PORT_MM}

mm() { docker compose exec -T mattermost mmctl --local "$@"; }
quiet() { "$@" >/dev/null 2>&1 || true; }
# api <method> <path> [json]: Mattermost's REST API as the admin. Bots are made
# here: mmctl refuses `bot create` in local mode.
api() {
    curl -fsS -X "$1" -H "Authorization: Bearer $(cat "$SECRETS/mm-admin.token")" \
        -H 'Content-Type: application/json' ${3:+--data "$3"} "$mm_url/api/v4$2"
}

# stale <file>: empty the token file when Mattermost refuses its token (a stack
# whose volumes were reset by hand keeps secrets/ with an old database's tokens),
# so keep() makes a new one.
stale() {
    [ -s "$1" ] || return 0
    curl -fsS -o /dev/null -H "Authorization: Bearer $(cat "$1")" "$mm_url/api/v4/users/me" 2>/dev/null && return 0
    say "$1: Mattermost refuses this token (an earlier stack's); making a new one"
    : > "$1"
}

# keep <file> <command…>: the command's output (a token) into the file, unless
# the file is there; nothing half-written is left behind.
keep() {
    local file=$1; shift
    [ -s "$file" ] && return
    local t
    t=$("$@" | jq -r 'if type == "array" then .[0].token else .token end') || t=""
    [ -n "$t" ] && [ "$t" != null ] || { say "no token for $file"; return 1; }
    printf '%s\n' "$t" > "$file"
}

# natsops <args…>: the nats CLI as the local operator, in the stack's network,
# with the bridge's bucket definitions mounted at /store.
natsops() {
    docker run --rm -i --network "${COMPOSE_PROJECT_NAME}_default" \
        -v "$PWD/$SECRETS:/run/secrets:ro" \
        -v "$PWD/../../services/bridge/internal/store:/store:ro" \
        natsio/nats-box:0.20.2@sha256:5162fca0f56ebe6f78e612e1ded143ce978e088393476033020e6251358dba6f nats --server tls://nats:4222 --tlsca /run/secrets/ca.pem \
        --tlsfirst --nkey /run/secrets/ops-user.seed "$@"
}

# kc <args…>: Keycloak's admin CLI inside its container, logged in as the
# bootstrap admin of .env.
kc() { docker compose exec -T keycloak /opt/keycloak/bin/kcadm.sh "$@"; }

# The console's own client and the operators' group (README): the
# test realm the login service's tests import has neither. alice is in both
# groups, so she approves devices and operates the console.
seed_keycloak() {
    for _ in $(seq 90); do
        kc config credentials --server http://localhost:8080 --realm master \
            --user admin --password "$KC_ADMIN_PASSWORD" >/dev/null 2>&1 && break
        sleep 2
    done
    quiet kc create groups -r bus -s name=ops
    if ! kc get clients -r bus -q clientId=choirbus-console --fields clientId | grep -q choirbus-console; then
        kc create clients -r bus -f - >/dev/null 2>&1 <<'JSON'
{
  "clientId": "choirbus-console",
  "publicClient": true,
  "standardFlowEnabled": true,
  "directAccessGrantsEnabled": false,
  "implicitFlowEnabled": false,
  "serviceAccountsEnabled": false,
  "redirectUris": [],
  "attributes": {
    "pkce.code.challenge.method": "S256",
    "post.logout.redirect.uris": "",
    "oauth2.device.authorization.grant.enabled": "false"
  },
  "defaultClientScopes": ["basic", "roles"],
  "optionalClientScopes": [],
  "protocolMappers": [
    {"name": "audience", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
     "config": {"included.client.audience": "choirbus-console", "access.token.claim": "true", "id.token.claim": "false"}},
    {"name": "groups", "protocol": "openid-connect", "protocolMapper": "oidc-group-membership-mapper",
     "config": {"claim.name": "groups", "full.path": "true", "access.token.claim": "true", "id.token.claim": "false", "userinfo.token.claim": "false"}},
    {"name": "preferred_username", "protocol": "openid-connect", "protocolMapper": "oidc-usermodel-attribute-mapper",
     "config": {"user.attribute": "username", "claim.name": "preferred_username", "jsonType.label": "String", "access.token.claim": "true", "id.token.claim": "false"}}
  ]
}
JSON
    fi
    # The console's addresses on this stack's ports, plain and in the quick start profile
    # (#634), set on every run, so a client made before either knows them.
    local cid life=30 plain="http://localhost:$DEV_PORT_CONSOLE" tls="https://localhost:$DEV_PORT_QS_CONSOLE"
    cid=$(kc get clients -r bus -q clientId=choirbus-console --fields id | jq -r '.[0].id')
    kc update "clients/$cid" -r bus \
        -s "redirectUris=[\"$plain/callback\",\"$tls/callback\"]" \
        -s "attributes.\"post.logout.redirect.uris\"=$plain/##$tls/"
    # The device grant's life: the test realm's 30 s, or 600 s in the quick start profile,
    # where a person approves from a chat message (#634).
    if quickstart; then life=600; fi
    kc update realms/bus -s "attributes.oauth2DeviceCodeLifespan=$life"
    local uid gid
    uid=$(kc get users -r bus -q username=alice --fields id | jq -r '.[0].id')
    gid=$(kc get groups -r bus -q search=ops --fields id,name | jq -r '.[] | select(.name == "ops") | .id')
    quiet kc update "users/$uid/groups/$gid" -r bus -n
    # bob: a second operator (the console's group) who is no member of the private channel
    if [ -z "$(kc get users -r bus -q username=bob --fields id | jq -r '.[0].id // empty')" ]; then
        kc create users -r bus -s username=bob -s enabled=true -s emailVerified=true \
            -s email=bob@example.test -s firstName=Bob -s lastName=Operator >/dev/null
        kc set-password -r bus --username bob --new-password "$DEV_KC_BOB_PASSWORD"
    fi
    uid=$(kc get users -r bus -q username=bob --fields id | jq -r '.[0].id')
    quiet kc update "users/$uid/groups/$gid" -r bus -n
    # the bus's member group (CB_AUTH_MEMBER_GROUP): the realm has it; bob and carol join it here
    local mid
    mid=$(kc get groups -r bus -q search=members --fields id,name | jq -r '.[] | select(.name == "members") | .id')
    quiet kc update "users/$uid/groups/$mid" -r bus -n
    # carol: no operator, member of nothing; she makes her own home on the Homes page (row 14)
    if [ -z "$(kc get users -r bus -q username=carol --fields id | jq -r '.[0].id // empty')" ]; then
        kc create users -r bus -s username=carol -s enabled=true -s emailVerified=true \
            -s email=carol@example.test -s firstName=Carol -s lastName=Person >/dev/null
        kc set-password -r bus --username carol --new-password "$DEV_KC_CAROL_PASSWORD"
    fi
    uid=$(kc get users -r bus -q username=carol --fields id | jq -r '.[0].id')
    quiet kc update "users/$uid/groups/$mid" -r bus -n
    # erin: a person of the realm in no group, so outside the bus's member group (row 5's outsider)
    if [ -z "$(kc get users -r bus -q username=erin --fields id | jq -r '.[0].id // empty')" ]; then
        kc create users -r bus -s username=erin -s enabled=true -s emailVerified=true \
            -s email=erin@example.test -s firstName=Erin -s lastName=Outsider >/dev/null
        kc set-password -r bus --username erin --new-password "$DEV_KC_ERIN_PASSWORD"
    fi
    # the realm role the agents' device flow asks for (RT-6.34): without it Keycloak would refuse erin
    # before the login service sees her token, and the group would never be what refuses her
    quiet kc add-roles -r bus --uusername erin --rolename offline_access
    say "Keycloak: client choirbus-console, group ops with alice and bob, carol in the members group only, erin in no group, device grants $life s"
}

# kc_sub <username>: the person's Keycloak id, the `sub` of every token of theirs.
kc_sub() { kc get users -r bus -q "username=$1" --fields id | jq -r '.[0].id'; }

# The account records (RT-6.42 step 3): a login writes one only for a Mattermost account that is
# proven to be the token's person, an OpenID account whose auth_data is the token's `sub`. The
# stack's accounts are password accounts, so each person's is converted here, as an operator does
# on a real server, and an agent of alice's then reads as a peer of her other agents. A second
# operator, bob, has one too and is a member of nothing private; carol, no operator, too, so the
# bridge adds her to the channel of the home she makes (row 14).
seed_accounts() {
    local u sub id
    for u in alice bob carol; do
        sub=$(kc_sub "$u")
        [ -n "$sub" ] && [ "$sub" != null ] || { say "no Keycloak user $u"; return 1; }
        id=$(api GET "/users/username/$u" | jq -r .id)
        if [ "$(api GET "/users/$id" | jq -r '.auth_service + "/" + .auth_data')" != "openid/$sub" ]; then
            api PUT "/users/$id/auth" "{\"auth_data\":\"$sub\",\"auth_service\":\"openid\",\"password\":\"\"}" >/dev/null
        fi
    done
    say "Mattermost: the accounts of alice, bob and carol are OpenID accounts bound to their Keycloak ids"
}

# The bridge's buckets and push consumers (README): the commands of
# services/auth/nats-server.example.conf's comments. BUS and PRESENCE are the
# login service's to make, so this waits for them.
seed_nats() {
    for _ in $(seq 60); do
        natsops stream info BUS >/dev/null 2>&1 && natsops stream info PRESENCE >/dev/null 2>&1 && break
        sleep 2
    done
    for b in bucket seen_bucket records_bucket; do
        quiet natsops stream add --config "/store/$b.json"
    done
    # each home's bridge_<home> is the login service's to make (#318)
    quiet natsops consumer add PRESENCE bridge_presence --filter 'presence.*.*' \
        --target deliver.bridge.presence --deliver last_per_subject --ack none --defaults
    natsops stream ls -n | grep -q KV_BUS_BRIDGE_SEEN || { say "the bridge's buckets are missing"; return 1; }
    say "NATS: the bridge's buckets and its presence consumer"
}

# The channel directory (README): the homes are made with `authd dir create --bridge mattermost`
# (the bridge carries them) and get the id of their Mattermost channel (`chat-id`), which the
# bridge needs before it carries one; alice (`--owner`, an administrator's own `sub`) owns every
# home and so is its one member. Plan B is the only plan (ADR-032): no home has a switch to set. A home that
# exists is kept, so the seed can run again; `authd dir init` marks the directory as made on purpose.
seed_directory() {
    for _ in $(seq 60); do
        curl -sk -o /dev/null "https://localhost:${DEV_PORT_ADMIN}/" && break
        sleep 2
    done
    local alice_sub c id
    alice_sub=$(kc_sub alice)
    [ -n "$alice_sub" ] && [ "$alice_sub" != null ] || { say "no Keycloak user alice"; return 1; }
    for c in "${CHANNELS[@]}" "$PRIVATE_CHANNEL"; do
        if ! ./dir.sh show "$c" >/dev/null 2>&1; then
            if [ "$c" = "$PRIVATE_CHANNEL" ]; then
                ./dir.sh create "$c" --bridge mattermost --owner "$alice_sub" 2>&1 | grep -v '^approve' >&2
            else
                ./dir.sh create "$c" --public --bridge mattermost --owner "$alice_sub" 2>&1 | grep -v '^approve' >&2
            fi
        fi
        id=$(api GET "/teams/name/$TEAM/channels/name/$c" | jq -r .id)
        [ -n "$id" ] && [ "$id" != null ] || { say "no Mattermost channel $c"; return 1; }
        quiet ./dir.sh chat-id "$c" mattermost "$id"
    done
    quiet ./dir.sh init
    # The private channel is private in the directory, and its one member is alice; bob is in
    # none, so he is no member (README).
    [ "$(./dir.sh ls --json 2>/dev/null | jq -r --arg c "$PRIVATE_CHANNEL" '.[] | select(.name == $c) | .public')" = false ] ||
        { say "$PRIVATE_CHANNEL is not private in the directory"; return 1; }
}

seed_stack() {
    say "waiting for Mattermost"
    for _ in $(seq 120); do
        mm system status >/dev/null 2>&1 && break
        sleep 2
    done
    mm system status >/dev/null 2>&1 || { say "Mattermost did not come up"; return 1; }

    quiet mm user create --email admin@example.test --username admin \
        --password "$DEV_MM_ADMIN_PASSWORD" --system-admin
    quiet mm user create --email alice@example.test --username alice \
        --password "$DEV_MM_ALICE_PASSWORD"
    quiet mm user create --email bob@example.test --username bob \
        --password "$DEV_MM_BOB_PASSWORD"
    quiet mm user create --email carol@example.test --username carol \
        --password "$DEV_MM_CAROL_PASSWORD"
    quiet mm team create --name "$TEAM" --display-name Agents
    stale "$SECRETS/mm-admin.token"
    keep "$SECRETS/mm-admin.token" mm token generate admin "local stack" --json
    quiet api POST /bots "{\"username\":\"$bridge_bot\",\"display_name\":\"agent bus bridge\"}"
    local bot_id
    bot_id=$(api GET "/users/username/$bridge_bot" | jq -r .id)
    quiet mm team users add "$TEAM" admin alice bob carol "$bridge_bot"
    for c in "${CHANNELS[@]}"; do
        quiet mm channel create --team "$TEAM" --name "$c" --display-name "$c"
        quiet mm channel users add "$TEAM:$c" admin alice "$bridge_bot"
    done
    # the private channel: alice and the bridge are in it, bob is not
    quiet mm channel create --team "$TEAM" --name "$PRIVATE_CHANNEL" --display-name "$PRIVATE_CHANNEL" --private
    quiet mm channel users add "$TEAM:$PRIVATE_CHANNEL" admin alice "$bridge_bot"
    stale "$SECRETS/bridge-mm.token"
    keep "$SECRETS/bridge-mm.token" api POST "/users/$bot_id/tokens" '{"description":"local stack"}'
    say "Mattermost: team $TEAM, channels ${CHANNELS[*]}, admin, alice, $bridge_bot; tokens in $SECRETS/"
    seed_keycloak
    seed_accounts
    # The services read the tokens at start: the login service first, since it
    # makes the streams the bridge's consumers sit on.
    docker compose restart authd >/dev/null 2>&1
    seed_nats
    seed_directory
    docker compose restart bridge console >/dev/null 2>&1
    say "done: docker compose ps; then ./smoke.sh"
}

case "${1:-}" in
    --up) profile off && docker compose up -d --build && seed_stack ;;
    --quickstart) profile on && docker compose up -d --build && docker compose build walker && seed_stack &&
        say "quick start profile: the console's settings at https://localhost:${DEV_PORT_QS_CONSOLE}/settings/v1 (CA: $SECRETS/ca.pem)" ;;
    --stack) seed_stack ;;
    "") say "next: docker compose up -d --build && ./seed.sh --stack (or ./seed.sh --up)" ;;
esac
