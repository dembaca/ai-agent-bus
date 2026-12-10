#!/usr/bin/env bash
# #469 / PR #477 on a real OpenCode: two top-level sessions of one OpenCode service in
# one checkout, against the local Compose stack (dev/compose, its README). Checks:
#   1. the first session binds the location's MCP server: after OpenCode's reload the
#      server serves it (OPENCODE_SESSION_ID), and its bus tools work;
#   2. the second session is told "No bus in this session", and its bus tool call is
#      refused with that text (RT-6.20 step 1);
#   3. a shell of that checkout without the first session's id gets exit 3 from
#      choirbus-post.sh, with the reason, and the home shows no post of it (RT-6.17 step 2);
#   4. the reload left an endpoint file: the new server's, naming the session
#      (CB_TIE), alive and answering (RT-6.17 error handling, no race).
#
# Run it on the host, not under corral (corral refuses an OpenCode config, by design),
# with the stack up (./seed.sh --up, then docker compose ps) and a model OpenCode can use:
#
#   OC_MODEL=<provider>/<model> dev/compose/opencode-469.sh
#
# ISOLATION. The OpenCode service runs under `env -i` with an environment made here, and
# with a home, config, data and state directory of its own under one temporary directory:
# it reads none of your OpenCode configuration (so no installed bus plugin, no MCP entry
# for a real bus), writes none of your sessions, and inherits none of your CB_* or MM_*
# settings. Only this checkout's plugin runs, against the local stack. What it cannot
# take from your own home is your model provider, so give it one:
#   OC_PASS_ENV="ANTHROPIC_API_KEY OPENAI_API_KEY"  names of environment variables to pass in
#   OC_AUTH_FILE=~/.local/share/opencode/auth.json  a credentials file, copied (0600) into
#                                                   the service's own data directory
# Values never go on a command line or into a log; the temporary directory holds them
# until the script ends (and after a failure, see "kept:" below).
#
# It prints PASS or FAIL per check and exits 0 only when all four pass; a check that
# cannot be made reports FAIL and the others still run. OC_PORT (default 4597) is the port
# of the service, which must be free; OC_KEEP=1 keeps the temporary directory.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO="$(cd "$HERE/../.." && pwd -P)"
PORT="${OC_PORT:-4597}"
URL="http://127.0.0.1:$PORT"
MODEL="${OC_MODEL:-}"
# This stack's ports (seed.sh keeps them in .env; the defaults without them).
port() { local v; v=$(sed -n "s/^$1=//p" "$HERE/.env" 2>/dev/null | tail -1); printf '%s' "${v:-$2}"; }
KC_PORT=$(port DEV_PORT_KC 8081)
ISSUER="http://127.0.0.1:$KC_PORT/realms/bus"
FAILED=0

die() { FAILED=1; echo "opencode-469: $*" >&2; exit 2; }
sha16() { printf '%s' "$1" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16; }
result() { # result <n> <PASS|FAIL> <text>
  echo "$2  $1. $3"
  [[ "$2" == PASS ]] || FAILED=1
}

[[ -n "$MODEL" ]] || die "set OC_MODEL to a model OpenCode can use (provider/model)"
[[ -z "${CORRAL_SANDBOX:-}" ]] || die "run it outside corral: corral refuses an OpenCode config"
for tool in opencode curl jq python3 git env; do
  command -v "$tool" >/dev/null || die "$tool is missing"
done
[[ "$(opencode --version 2>&1)" =~ ^v?2\. ]] || die "OpenCode 2.x needed, found: $(opencode --version 2>&1)"
[[ -f "$HERE/secrets/ca.pem" && -f "$HERE/.env" ]] || die "no stack seeded in $HERE (secrets/ca.pem, .env): run ./seed.sh --up first"
[[ -f "$REPO/opencode/server.ts" ]] || die "no OpenCode plugin in $REPO/opencode"
curl -fsS -o /dev/null "$ISSUER" || die "Keycloak of the stack does not answer on :$KC_PORT"
if curl -s -o /dev/null --max-time 2 "$URL"; then
  die "something already answers on $URL: set OC_PORT to a free port"
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/opencode-469.XXXXXX")" || die "mktemp failed: no temporary directory"
[[ -n "$WORK" && -d "$WORK" ]] || die "mktemp gave no directory"
WORK="$(cd "$WORK" && pwd -P)" || die "the temporary directory is not reachable"
# Only a directory this script made is ever changed or removed.
[[ "${WORK##*/}" == opencode-469.?????? && "$WORK" != "$HOME" && "$WORK" != "$PWD" && "$WORK" != / ]] ||
  die "the temporary directory is not the one mktemp made: $WORK"
WS="$WORK/ws"
OCHOME="$WORK/oc-home"          # the service's HOME: its config, data, cache and state
SRVHOME="$WORK/server-home"     # the bus MCP server's HOME (a file key store there)
STATE="$OCHOME/.local/state"
mkdir -p "$WS" "$OCHOME/.config" "$OCHOME/.local/share/opencode" "$STATE" "$OCHOME/tmp" "$SRVHOME"
chmod 0700 "$WORK"
git -C "$WS" init -q
SERVE_PID=""
ENDPOINT="$STATE/mm-agent-bus/endpoint-$(sha16 "$WS").env"
kv() { sed -nE "s/^$2=//p" "$1" 2>/dev/null | tail -n1; }

cleanup() {
  # The bus server outlives a killed service: end it by the pid in its endpoint file, then
  # the service, and wait for it before anything is removed.
  local spid
  spid="$(kv "$ENDPOINT" CB_BUS_PID)"
  [[ "$spid" =~ ^[0-9]+$ ]] && (( spid > 1 )) && kill "$spid" 2>/dev/null
  if [[ -n "$SERVE_PID" ]]; then
    kill "$SERVE_PID" 2>/dev/null
    for _ in $(seq 20); do kill -0 "$SERVE_PID" 2>/dev/null || break; sleep 0.5; done
    kill -9 "$SERVE_PID" 2>/dev/null
    wait "$SERVE_PID" 2>/dev/null
  fi
  if [[ "${OC_KEEP:-}" == 1 || "$FAILED" != 0 || "${WORK##*/}" != opencode-469.?????? ]]; then
    echo "kept: $WORK (serve.log, the sessions' exports, the state directory; the server's home and the service's data hold the test login's tokens and any credentials you passed, so remove it when done)"
  else
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT

# The model provider, from the person's own setup, into the service's own directories.
if [[ -n "${OC_AUTH_FILE:-}" ]]; then
  [[ -f "$OC_AUTH_FILE" ]] || die "OC_AUTH_FILE is no file: $OC_AUTH_FILE"
  install -m 0600 "$OC_AUTH_FILE" "$OCHOME/.local/share/opencode/auth.json"
fi

# The plugin of this checkout; the MCP server's own home (a file key store, never the system
# keychain), the uv cache shared so its venv builds offline.
jq -n --arg plugin "file://$REPO/opencode" --arg home "$SRVHOME" \
      --arg uvcache "${UV_CACHE_DIR:-$HOME/.cache/uv}" '{
  "$schema": "https://opencode.ai/config.json",
  plugins: [{package: $plugin, options: {environment: {HOME: $home, UV_CACHE_DIR: $uvcache}}}]
}' >"$WS/opencode.json"

# The environment of the service and its clients: nothing inherited but PATH, LANG and the
# names in OC_PASS_ENV. The stack's values are those dev/compose/smoke.py gives its sessions.
OCENV=(
  "PATH=$PATH" "LANG=${LANG:-C.UTF-8}"
  "HOME=$OCHOME" "XDG_CONFIG_HOME=$OCHOME/.config" "XDG_DATA_HOME=$OCHOME/.local/share"
  "XDG_STATE_HOME=$STATE" "XDG_CACHE_HOME=$OCHOME/.cache" "TMPDIR=$OCHOME/tmp"
  "CB_AGENT_BUS_ROOT=$REPO"
  "CB_MM_CHAT_URL=http://localhost:$(port DEV_PORT_MM 8065)" "CB_MM_TEAM=agents" "CB_MM_CHANNEL=agents"
  "CB_MM_PROJECT_CHANNEL=web-app,core-infra" "CB_MM_BRIDGE_BOT=choirbus-bridge"
  "CB_NATS_URL=tls://localhost:$(port DEV_PORT_NATS 4222)" "CB_NATS_CA_FILE=$HERE/secrets/ca.pem"
  "CB_NATS_HOMES=web-app,core-infra,agents"
  "CB_LOGIN_ISSUER=$ISSUER" "CB_LOGIN_CLIENT_ID=agent-bus" "CB_TRUSTED_HUMANS=alice"
)
for name in ${OC_PASS_ENV:-}; do
  [[ "$name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "OC_PASS_ENV names a variable: $name"
  # A name here would win over the isolation: never the stack's, the home's or the harnesses'.
  case "$name" in
    CB_*|MM_*|OPENCODE*|XDG_*|CLAUDE*|PI_*|CURSOR*|CORRAL*|HOME|PATH|TMPDIR|LANG|LC_*|LD_*|DYLD_*|BASH_*|ENV|SHELL|IFS|PWD|OLDPWD)
      die "OC_PASS_ENV may name a model provider's variable only, not $name" ;;
  esac
  [[ -n "${!name:-}" ]] && OCENV+=("$name=${!name}")
done
oce() { env -i "${OCENV[@]}" "$@"; }

(cd "$WS" && exec env -i "${OCENV[@]}" opencode serve --port "$PORT" --log-level debug) >"$WORK/serve.log" 2>&1 &
SERVE_PID=$!
for _ in $(seq 60); do curl -s -o /dev/null --max-time 2 "$URL" && break; sleep 1; done
kill -0 "$SERVE_PID" 2>/dev/null || die "the OpenCode service did not start (see $WORK/serve.log)"
curl -s -o /dev/null --max-time 2 "$URL" || die "the OpenCode service did not answer (see $WORK/serve.log)"

run() { (cd "$WS" && oce opencode run --server "$URL" -m "$MODEL" "$@"); }
session_id() { # the id of the top-level session with this title
  (cd "$WS" && oce opencode session list --server "$URL" --format json) |
    jq -r --arg t "$1" '[.. | objects | select(.title? == $t)][0] | (.id // .sessionID // empty)'
}
api() { # api <session id> <method> <path>: the hook API as that session's plugin asks it
  printf 'Authorization: Bearer %s\n' "$(kv "$ENDPOINT" CB_BUS_KEY)" |
    curl -sS --max-time 20 -H @- -H "X-Bus-Client-Session: $1" -X "$2" -w '\n%{http_code}' \
      "$(kv "$ENDPOINT" CB_BUS_ENDPOINT)$3"
}

# Session one: created first, so it binds the location (RT-6.20 step 1).
run --title oc469-one "Reply with the single word ok." >"$WORK/one-a.out" 2>&1
ONE="$(session_id oc469-one)"
[[ -n "$ONE" ]] || die "session one was not created (see $WORK/one-a.out)"
TIE="opencode:$(sha16 "$ONE")"
for _ in $(seq 60); do [[ "$(kv "$ENDPOINT" CB_TIE)" == "$TIE" ]] && break; sleep 1; done

# Its server logs in to the stack: alice approves the waiting device login, but only a link
# of the local Keycloak.
LINK=""
CODE=""
for _ in $(seq 60); do
  LOGIN="$(api "$ONE" GET /v1/login 2>/dev/null | sed '$d')"
  LINK="$(jq -r '.link // empty' <<<"$LOGIN" 2>/dev/null)"
  CODE="$(jq -r '.user_code // empty' <<<"$LOGIN" 2>/dev/null)"
  [[ -n "$LINK" && -n "$CODE" ]] && break
  sleep 1
done
if [[ -n "$LINK" ]]; then
  [[ "$LINK" == "$ISSUER"/* || "$LINK" == "http://127.0.0.1:$KC_PORT/"* || "$LINK" == "http://localhost:$KC_PORT/"* ]] ||
    die "the login link is not the local Keycloak's, so it is not approved: ${LINK%%\?*}"
  python3 "$HERE/approve.py" "$LINK" alice --code "$CODE" >"$WORK/approve.out" 2>&1
fi
ME=""
for _ in $(seq 90); do
  ME="$(api "$ONE" GET /v1/me 2>/dev/null)"
  [[ "${ME##*$'\n'}" == 200 ]] && break
  sleep 1
done

# 1. The bound session's bus tools.
run --session "$ONE" --format json \
  "Call the tool choirbus_bus_info exactly once, then reply with its version field only." >"$WORK/one-b.out" 2>&1
if [[ "$(kv "$ENDPOINT" CB_TIE)" == "$TIE" ]] && grep -qE 'on_bus[\\"]*[[:space:]]*:[[:space:]]*true' "$WORK/one-b.out" &&
   ! grep -q 'No bus in this session' "$WORK/one-b.out"; then
  result 1 PASS "session one binds; its server serves it ($TIE) and bus_info answers"
else
  result 1 FAIL "session one: tie '$(kv "$ENDPOINT" CB_TIE)', want '$TIE'; bus_info answer in one-b.out"
fi

# 2. The second session: told once, its bus tool call refused.
run --title oc469-two \
  "Call the tool choirbus_bus_info exactly once, then reply with what it returned." >"$WORK/two.out" 2>&1
TWO="$(session_id oc469-two)"
notes=0 refusals=0
if [[ -n "$TWO" ]]; then
  (cd "$WS" && oce opencode session export "$TWO" --server "$URL") >"$WORK/two-export.json" 2>/dev/null
  notes="$(grep -o 'No bus in this session: this OpenCode server already carries the bus' "$WORK/two-export.json" | wc -l | tr -d ' ')"
  # The refusal: the call went to the plugin's refusal tool, by its name.
  refusals="$(grep -o 'choirbus_not_in_this_session' "$WORK/two-export.json" | wc -l | tr -d ' ')"
fi
if [[ -n "$TWO" ]] && (( notes >= 1 )) && (( refusals >= 1 )) &&
   ! grep -qE 'on_bus[\\"]*[[:space:]]*:[[:space:]]*(true|false)' "$WORK/two-export.json"; then
  result 2 PASS "session two is told 'No bus in this session' ($notes times in its export) and its bus tool call went to the refusal tool ($refusals mentions); bus_info never answered"
else
  result 2 FAIL "session two (${TWO:-not created}): notes $notes, refusal-tool mentions $refusals (both must be 1 or more; the model quoting the note is no refusal), bus_info answered: $(grep -cE 'on_bus[\\"]*[[:space:]]*:' "$WORK/two-export.json" 2>/dev/null) (two.out, two-export.json)"
fi

# 3. A shell of the checkout without session one's id: exit 3, and the home shows no post of it.
(cd "$WS" && env -i "${OCENV[@]}" bash "$REPO/cli/choirbus-post.sh" "opencode-469 probe: must not be posted") >"$WORK/post.out" 2>"$WORK/post.err"
rc=$?
home_raw="$(api "$ONE" GET '/v1/posts?channel=web-app&limit=50' 2>/dev/null)"
home_code="${home_raw##*$'\n'}"
home_posts="${home_raw%$'\n'*}"
[[ "$home_code" == 200 ]] || home_posts=""
if (( rc == 3 )) && grep -q "belongs to another session (opencode)" "$WORK/post.err" &&
   [[ -n "$home_posts" ]] && ! grep -q 'opencode-469 probe' <<<"$home_posts"; then
  result 3 PASS "choirbus-post.sh exits 3 ($(head -n1 "$WORK/post.err")) and the home shows no probe"
else
  result 3 FAIL "choirbus-post.sh exit $rc (want 3): $(head -n1 "$WORK/post.err"); the home read $([[ -n "$home_posts" ]] && echo worked || echo "failed (HTTP ${home_code:-none})")"
fi

# 4. The endpoint file after the reload: the live server of session one.
pid="$(kv "$ENDPOINT" CB_BUS_PID)"
if [[ -f "$ENDPOINT" && "$(kv "$ENDPOINT" CB_TIE)" == "$TIE" && "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null &&
   [[ "${ME##*$'\n'}" == 200 ]] && [[ "$(api "$ONE" GET /v1/me | tail -n1)" == 200 ]]; then
  result 4 PASS "the endpoint file names session one; its server (pid $pid) answers"
else
  result 4 FAIL "endpoint file $ENDPOINT: tie '$(kv "$ENDPOINT" CB_TIE)', pid '${pid:-none}', /v1/me '${ME##*$'\n'}'"
fi

exit "$FAILED"
