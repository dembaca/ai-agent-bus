#!/usr/bin/env bash
# Prepares the local stack: generated secrets, the static NATS keys, a local TLS
# pair, the rendered nats.conf, and .env. Idempotent: it never overwrites an
# existing secret, so a second run keeps the stack's identity.
#
#   ./seed.sh                 # secrets + configs only
#   ./seed.sh --up            # then docker compose up -d --build
#
# Needs: docker, openssl, and either `nk` (go install
# github.com/nats-io/nkeys/nk@latest) or the golang image for a one-off run.
set -euo pipefail

cd "$(dirname "$0")"
umask 077

HOME_CHANNEL=${CB_BRIDGE_HOMES:-ai-agent-bus-dev}
SECRETS=secrets
CONF=nats/nats.conf
mkdir -p "$SECRETS" "$(dirname "$CONF")"

say() { printf '%s\n' "$*" >&2; }

# --- random passwords and the registrar secret, once ------------------------
if [ ! -f .env ]; then
    {
        printf 'MM_DB_PASSWORD=%s\n' "$(openssl rand -hex 16)"
        printf 'KC_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 16)"
        printf 'MM_REG_SECRET=%s\n' "$(openssl rand -hex 24)"
    } > .env
    say "wrote .env (gitignored)"
fi
# shellcheck disable=SC1091
. ./.env

# --- nk, from PATH or a one-off container -----------------------------------
NK_BIN=$(command -v nk || true)
nk() {
    if [ -n "$NK_BIN" ]; then
        "$NK_BIN" "$@"
    else
        docker run --rm -i golang:1.27-bookworm sh -c \
            'go install github.com/nats-io/nkeys/nk@latest >/dev/null 2>&1 && exec "$(go env GOPATH)/bin/nk" "$@"' \
            nk "$@"
    fi
}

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
BRIDGE_USER=$(key user "$SECRETS/bridge-user.seed")
CONSOLE_METRICS=$(key user "$SECRETS/console-metrics.seed")
# The console's own NATS user and the bridge's signing key are the services'
# settings, not the callout's: their names follow the READMEs.
if [ ! -f "$SECRETS/console-user.seed" ]; then
    key user "$SECRETS/console-user.seed" >/dev/null
fi
if [ ! -f "$SECRETS/bridge-signing.key" ]; then
    # base64 of a 32-byte Ed25519 seed, as CB_BRIDGE_SIGNING_KEY_FILE reads it (a
    # PEM key would be refused).
    openssl rand 32 | openssl base64 -A > "$SECRETS/bridge-signing.key"
    printf '\n' >> "$SECRETS/bridge-signing.key"
fi

# --- a local CA and the NATS server's certificate ---------------------------
if [ ! -f "$SECRETS/ca.pem" ]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
        -subj "/CN=ai-agent-bus-dev CA" \
        -keyout "$SECRETS/ca-key.pem" -out "$SECRETS/ca.pem" >/dev/null 2>&1
fi
if [ ! -f "$SECRETS/server.pem" ]; then
    openssl req -newkey rsa:2048 -nodes \
        -subj "/CN=nats" \
        -keyout "$SECRETS/server-key.pem" -out "$SECRETS/server.csr" >/dev/null 2>&1
    cat > "$SECRETS/server.ext" <<'EXT'
subjectAltName=DNS:nats,DNS:localhost,IP:127.0.0.1
extendedKeyUsage=serverAuth
EXT
    openssl x509 -req -days 30 -in "$SECRETS/server.csr" \
        -CA "$SECRETS/ca.pem" -CAkey "$SECRETS/ca-key.pem" -CAcreateserial \
        -extfile "$SECRETS/server.ext" -out "$SECRETS/server.pem" >/dev/null 2>&1
    rm -f "$SECRETS/server.csr" "$SECRETS/server.ext"
fi

# --- the rendered NATS configuration ---------------------------------------
# From the repository's example, so the two never drift: every placeholder gets
# the key or path this stack uses.
sed -e "s|<SERVICE_USER_PUBLIC_NKEY>|$CALL_OUT|g" \
    -e "s|<JS_USER_PUBLIC_NKEY>|$JS_USER|g" \
    -e "s|<ISSUER_ACCOUNT_PUBLIC_KEY>|$ISSUER|g" \
    -e "s|<XKEY_PUBLIC_KEY>|$XKEY|g" \
    -e "s|<BRIDGE_USER_PUBLIC_NKEY>|$BRIDGE_USER|g" \
    -e "s|<CONSOLE_METRICS_PUBLIC_NKEY>|$CONSOLE_METRICS|g" \
    -e "s|<PATH_TO_SERVER_CERT>|/run/secrets/server.pem|g" \
    -e "s|<PATH_TO_SERVER_KEY>|/run/secrets/server-key.pem|g" \
    -e "s|<JETSTREAM_STORE_DIR>|/data/jetstream|g" \
    -e "s|<HOME>|$HOME_CHANNEL|g" \
    ../../services/auth/nats-server.example.conf > "$CONF"
chmod 0644 "$CONF"
say "wrote $CONF (gitignored, keys rendered in)"

# --- what still needs a running stack --------------------------------------
cat >&2 <<'TODO'
Still to seed once the stack is up (README.md, "Seeds", and the open list):
  - the Mattermost admin token into secrets/mm-admin.token (mmctl);
  - team "agents", the channels ai-agent-bus-dev, bgl-infra, agents, alice;
  - alice's member record and the trust list, plan B pieces 1-13 per channel;
  - the bridge's BUS/PRESENCE consumers and the seen bucket (the comments in
    services/auth/nats-server.example.conf name the commands).
TODO

if [ "${1:-}" = "--up" ]; then
    docker compose up -d --build
fi
