#!/usr/bin/env bash
# #469 / PR #477 on a real OpenCode: two top-level sessions of one OpenCode service in
# one checkout, against the local Compose stack (dev/compose, its README). Checks:
#   1. the first session binds the location's MCP server: after OpenCode's reload the
#      server serves it (OPENCODE_SESSION_ID), and its bus tools work;
#   2. the second session is told "No bus in this session", and its bus tool call
#      fails with that text (RT-6.20 step 1); the note and the tool's error read alike,
#      so "once" is for a look at two-export.json;
#   3. a shell of that checkout without the first session's id gets exit 3 from
#      mm-agent-post.sh, with the reason, and posts nothing (RT-6.17 step 2);
#   4. the reload left an endpoint file: the new server's, naming the session
#      (CB_TIE), alive and answering (RT-6.17 error handling, no race).
#
# Run it on the host, not under corral (corral refuses an OpenCode config, by design),
# with the stack up (./seed.sh --up, then docker compose ps) and a model OpenCode can use:
#
#   OC_MODEL=<provider>/<model> dev/compose/opencode-469.sh
#
# It prints PASS or FAIL per check and exits 0 only when all four pass. Everything it
# makes (workspace, state, the server's home, logs) is in one temporary directory,
# named at the end; the MCP server gets a home of its own there, so its login is kept
# in a file there and never in the system keychain. OC_PORT (default 4597) is the
# port of the OpenCode service it starts; OC_KEEP=1 keeps the directory.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO="$(cd "$HERE/../.." && pwd -P)"
PORT="${OC_PORT:-4597}"
URL="http://127.0.0.1:$PORT"
MODEL="${OC_MODEL:-}"
FAILED=0

die() { FAILED=1; echo "opencode-469: $*" >&2; exit 2; }
sha16() { printf '%s' "$1" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16; }
result() { # result <n> <PASS|FAIL> <text>
  echo "$2  $1. $3"
  [[ "$2" == PASS ]] || FAILED=1
}

[[ -n "$MODEL" ]] || die "set OC_MODEL to a model OpenCode can use (provider/model)"
[[ -z "${CORRAL_SANDBOX:-}" ]] || die "run it outside corral: corral refuses an OpenCode config"
for tool in opencode curl jq python3 git; do
  command -v "$tool" >/dev/null || die "$tool is missing"
done
[[ "$(opencode --version 2>&1)" =~ v?2\. ]] || die "OpenCode 2.x needed, found: $(opencode --version 2>&1)"
[[ -f "$HERE/secrets/ca.pem" && -f "$HERE/.env" ]] || die "no stack seeded in $HERE (secrets/ca.pem, .env): run ./seed.sh --up first"
[[ -f "$REPO/opencode/server.ts" ]] || die "no OpenCode plugin in $REPO/opencode"
curl -fsS -o /dev/null http://127.0.0.1:8081/realms/bus || die "Keycloak of the stack does not answer on :8081"

# The service also loads the person's own OpenCode configuration: if that already loads the
# bus plugin (an installed one), two plugins of different versions would run in one service
# and the four results would say nothing about this checkout.
for cfg in "${XDG_CONFIG_HOME:-$HOME/.config}/opencode" "$HOME/.opencode"; do
  if [[ -d "$cfg" ]] && grep -rIl -e 'mattermost-agent-bus' -e 'ai-agent-bus' "$cfg" >/dev/null 2>&1; then
    die "$cfg already loads the bus plugin: take it out for this run (or point XDG_CONFIG_HOME at a directory with only your model provider), so only this checkout's plugin runs"
  fi
done

WORK="$(mktemp -d "${TMPDIR:-/tmp}/opencode-469.XXXXXX")"
WORK="$(cd "$WORK" && pwd -P)"
WS="$WORK/ws" STATE="$WORK/state" SRVHOME="$WORK/server-home"
mkdir -p "$WS" "$STATE" "$SRVHOME"
git -C "$WS" init -q
SERVE_PID=""
cleanup() {
  # The bus server outlives a killed service: end it by the pid in its endpoint file.
  local spid
  spid="$(sed -nE 's/^CB_BUS_PID=//p' "${ENDPOINT:-/nonexistent}" 2>/dev/null | tail -n1)"
  [[ "$spid" =~ ^[0-9]+$ ]] && kill "$spid" 2>/dev/null || true
  [[ -n "$SERVE_PID" ]] && kill "$SERVE_PID" 2>/dev/null || true
  if [[ "${OC_KEEP:-}" == 1 || "$FAILED" != 0 ]]; then
    echo "kept: $WORK (serve.log, the sessions' exports, the state directory; the server's home holds the test login's tokens, so remove it when done)"
  else
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT

# The plugin of this checkout; the server's own home (a file key store, RISK-26's note
# on the keychain does not apply), the uv cache shared so its venv builds offline.
jq -n --arg plugin "file://$REPO/opencode" --arg home "$SRVHOME" \
      --arg uvcache "${UV_CACHE_DIR:-$HOME/.cache/uv}" '{
  "$schema": "https://opencode.ai/config.json",
  plugins: [{package: $plugin, options: {environment: {HOME: $home, UV_CACHE_DIR: $uvcache}}}]
}' >"$WS/opencode.json"

# The stack's values, as dev/compose/smoke.py gives its sessions. XDG_STATE_HOME is the
# service's too: the plugin and the shell find the server's endpoint file there.
export XDG_STATE_HOME="$STATE"
export CB_MM_CHAT_URL=http://localhost:8065 CB_MM_TEAM=agents CB_MM_CHANNEL=agents
export CB_MM_PROJECT_CHANNEL=web-app,core-infra CB_MM_BRIDGE_BOT=agent-bus-bridge
export CB_NATS_URL=tls://localhost:4222 CB_NATS_CA_FILE="$HERE/secrets/ca.pem"
export CB_NATS_HOMES=web-app,core-infra,agents,agents-stats
export CB_LOGIN_ISSUER=http://127.0.0.1:8081/realms/bus CB_LOGIN_CLIENT_ID=agent-bus
export CB_TRUSTED_HUMANS=alice
# No relay, no other session's id: the case of #469 without corral.
unset CB_BUS_MCP_ENDPOINT CB_BUS_ENDPOINT CB_BUS_KEY CLAUDE_CODE_SESSION_ID CLAUDE_PROJECT_DIR \
      OPENCODE_SESSION_ID PI_SESSION_ID CB_WORKSPACE

(cd "$WS" && exec opencode serve --port "$PORT" --log-level debug) >"$WORK/serve.log" 2>&1 &
SERVE_PID=$!
for _ in $(seq 60); do curl -s -o /dev/null "$URL" && break; sleep 1; done
curl -s -o /dev/null "$URL" || die "the OpenCode service did not start (see $WORK/serve.log)"

run() { (cd "$WS" && opencode run --server "$URL" -m "$MODEL" "$@"); }
session_id() { # the id of the top-level session with this title
  (cd "$WS" && opencode session list --server "$URL" --format json) | jq -r --arg t "$1" '[.. | objects | select(.title? == $t)][0] | (.id // .sessionID // empty)'
}
ENDPOINT="$STATE/mm-agent-bus/endpoint-$(sha16 "$WS").env"
kv() { sed -nE "s/^$2=//p" "$1" 2>/dev/null | tail -n1; }
api() { # api <session id> <method> <path>: the hook API as that session's plugin asks it
  printf 'Authorization: Bearer %s\n' "$(kv "$ENDPOINT" CB_BUS_KEY)" |
    curl -sS -H @- -H "X-Bus-Client-Session: $1" -X "$2" -w '\n%{http_code}' "$(kv "$ENDPOINT" CB_BUS_ENDPOINT)$3"
}

# Session one: created first, so it binds the location (RT-6.20 step 1).
run --title oc469-one "Reply with the single word ok." >"$WORK/one-a.out" 2>&1 || true
ONE="$(session_id oc469-one)"
[[ -n "$ONE" ]] || die "session one was not created (see $WORK/one-a.out)"
TIE="opencode:$(sha16 "$ONE")"
for _ in $(seq 60); do [[ "$(kv "$ENDPOINT" CB_TIE)" == "$TIE" ]] && break; sleep 1; done

# Its server logs in to the stack: alice approves the waiting device login.
LINK=""
for _ in $(seq 60); do
  LINK="$(api "$ONE" GET /v1/login 2>/dev/null | sed '$d' | jq -r '.link // empty' 2>/dev/null || true)"
  [[ -n "$LINK" ]] && break
  sleep 1
done
[[ -n "$LINK" ]] && python3 "$HERE/approve.py" "$LINK" alice >"$WORK/approve.out" 2>&1 || true
ME=""
for _ in $(seq 90); do
  ME="$(api "$ONE" GET /v1/me 2>/dev/null || true)"
  [[ "${ME##*$'\n'}" == 200 ]] && break
  sleep 1
done

# 1. The bound session's bus tools.
run --session "$ONE" --format json \
  "Call the tool ai-agent-bus_bus_info exactly once, then reply with its version field only." >"$WORK/one-b.out" 2>&1 || true
if [[ "$(kv "$ENDPOINT" CB_TIE)" == "$TIE" ]] && grep -q 'on_bus' "$WORK/one-b.out" &&
   ! grep -q 'No bus in this session' "$WORK/one-b.out"; then
  result 1 PASS "session one binds; its server serves it ($TIE) and bus_info answers"
else
  result 1 FAIL "session one: tie '$(kv "$ENDPOINT" CB_TIE)', want '$TIE'; bus_info answer in one-b.out"
fi

# 2. The second session: told once, its bus tool refused.
run --title oc469-two \
  "Call the tool ai-agent-bus_bus_info exactly once, then reply with what it returned." >"$WORK/two.out" 2>&1 || true
TWO="$(session_id oc469-two)"
told=0
if [[ -n "$TWO" ]]; then
  (cd "$WS" && opencode session export "$TWO" --server "$URL") >"$WORK/two-export.json" 2>/dev/null || true
  told="$(grep -o 'No bus in this session: this OpenCode server already carries the bus' "$WORK/two-export.json" | wc -l | tr -d ' ')"
fi
if [[ -n "$TWO" ]] && grep -q 'No bus in this session' "$WORK/two.out" && (( told >= 1 )); then
  result 2 PASS "session two is told 'No bus in this session' and its bus tool call fails with it"
else
  result 2 FAIL "session two (${TWO:-not created}): the note or the refused tool call is missing (two.out, two-export.json)"
fi

# 3. A shell of the checkout without session one's id: exit 3, nothing posted.
set +e
(cd "$WS" && bash "$REPO/bin/mm-agent-post.sh" "opencode-469 probe: must not be posted") >"$WORK/post.out" 2>"$WORK/post.err"
rc=$?
set -e
# What the home shows afterwards, asked as session one: the probe must not be there.
home_posts="$(api "$ONE" GET '/v1/posts?channel=web-app&limit=50' 2>/dev/null | sed '$d')"
if (( rc == 3 )) && grep -q "belongs to another session (opencode)" "$WORK/post.err" &&
   [[ -n "$home_posts" ]] && ! grep -q 'opencode-469 probe' <<<"$home_posts"; then
  result 3 PASS "mm-agent-post.sh exits 3 ($(head -n1 "$WORK/post.err")) and the home shows no probe"
else
  result 3 FAIL "mm-agent-post.sh exit $rc (want 3): $(head -n1 "$WORK/post.err"); the home read ${home_posts:+worked}${home_posts:-failed}"
fi

# 4. The endpoint file after the reload: the live server of session one.
pid="$(kv "$ENDPOINT" CB_BUS_PID)"
if [[ -f "$ENDPOINT" && "$(kv "$ENDPOINT" CB_TIE)" == "$TIE" && -n "$pid" ]] && kill -0 "$pid" 2>/dev/null &&
   [[ "${ME##*$'\n'}" == 200 ]] && [[ "$(api "$ONE" GET /v1/me | tail -n1)" == 200 ]]; then
  result 4 PASS "the endpoint file names session one; its server (pid $pid) answers"
else
  result 4 FAIL "endpoint file $ENDPOINT: tie '$(kv "$ENDPOINT" CB_TIE)', pid '${pid:-none}', /v1/me '${ME##*$'\n'}'"
fi

exit "$FAILED"
