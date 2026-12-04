#!/usr/bin/env bash
# `authd dir` against the local stack, with its device login answered as alice
# by approve.py: the directory's admin API (RT-6.40) in one command.
#
#   ./dir.sh ls
#   ./dir.sh import
#   ./dir.sh planb web-app 1,2,3,4,5,6,7,8,9,10,11,12,13,15
#
# It builds authd from this checkout into secrets/.bin once (needs Go), and
# rebuilds with DIR_REBUILD=1. alice is in the admin group (approvers, see
# compose.yml's CB_AUTH_DIRECTORY_ADMIN_GROUP).
set -euo pipefail
cd "$(dirname "$0")"

BIN=secrets/.bin/authd
if [ ! -x "$BIN" ] || [ "${DIR_REBUILD:-}" = 1 ]; then
    mkdir -p secrets/.bin
    (cd ../../services/auth && go build -o "$OLDPWD/$BIN" ./cmd/authd)
fi

err=$(mktemp "${TMPDIR:-/tmp}/dir-err.XXXXXX")
trap 'rm -f "$err"' EXIT
"$BIN" dir --api "https://localhost:8443" \
    --issuer http://127.0.0.1:8081/realms/bus --client-id agent-bus \
    --ca-file secrets/ca.pem "$@" 2>"$err" &
pid=$!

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
