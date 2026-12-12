#!/usr/bin/env bash
# `authd dir` against the local stack, with its device login answered as alice
# by approve.py: the directory's admin API (RT-6.40) in one command.
#
#   ./dir.sh ls
#   ./dir.sh create web-app --public --bridge mattermost
#   ./dir.sh show web-app
#
# It builds authd from this checkout into secrets/.bin once (needs Go), and
# rebuilds with DIR_REBUILD=1. alice is in the admin group (approvers, see
# compose.yml's CB_AUTH_DIRECTORY_ADMIN_GROUP).
set -euo pipefail
cd "$(dirname "$0")"

# This stack's ports (seed.sh keeps them in .env; the defaults without them).
port() { local v; v=$(sed -n "s/^$1=//p" .env 2>/dev/null | tail -1); printf '%s' "${v:-$2}"; }

err=$(mktemp "${TMPDIR:-/tmp}/dir-err.XXXXXX")
trap 'rm -f "$err"' EXIT
if grep -qx 'COMPOSE_FILE=compose.yml:compose.quickstart.yml' .env 2>/dev/null; then
    # The quick start profile (seed.sh --quickstart, #634): the issuer is https, and Go on
    # macOS takes no extra CA from the environment for it. So the command runs in the login
    # service's own container, where localhost:<9081> is Keycloak over TLS as on the machine
    # and SSL_CERT_FILE names the stack's CA (compose.quickstart.yml).
    docker compose exec -T authd /usr/local/bin/authd dir --api "https://localhost:8443" \
        --issuer "https://localhost:$(port DEV_PORT_QS_KC 9081)/realms/bus" --client-id agent-bus \
        --ca-file /run/secrets/ca.pem "$@" 2>"$err" &
    pid=$!
    export SSL_CERT_FILE="$PWD/secrets/ca.pem"   # approve.py's https to Keycloak
else
    BIN=secrets/.bin/authd
    if [ ! -x "$BIN" ] || [ "${DIR_REBUILD:-}" = 1 ]; then
        mkdir -p secrets/.bin
        (cd ../../services/auth && go build -o "$OLDPWD/$BIN" ./cmd/authd)
    fi
    "$BIN" dir --api "https://localhost:$(port DEV_PORT_ADMIN 8443)" \
        --issuer "http://127.0.0.1:$(port DEV_PORT_KC 8081)/realms/bus" --client-id agent-bus \
        --ca-file secrets/ca.pem "$@" 2>"$err" &
    pid=$!
fi

# The link comes first on stderr; answer it as alice, then wait for the command.
link=""
code=""
for _ in $(seq 100); do
    link=$(sed -n 's/^Open \(.*\), log in and type the code .*/\1/p' "$err" | head -1)
    code=$(sed -n 's/^Open .*, log in and type the code \(.*\)$/\1/p' "$err" | head -1)
    [ -n "$link" ] && break
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.2
done
if [ -n "$link" ]; then
    python3 ./approve.py "$link" alice --code "$code" || { kill "$pid" 2>/dev/null; cat "$err" >&2; exit 1; }
fi
rc=0
wait "$pid" || rc=$?
grep -v '^Open .*, log in and type the code ' "$err" >&2 || true
exit "$rc"
