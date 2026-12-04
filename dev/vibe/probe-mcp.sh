#!/usr/bin/env bash
# Spike #532, question 3: do the bus's MCP tools work under -p, and does --resume keep the MCP
# server's session? Runs inside the container (`VIBE_NAME=vibe-probe ./run.sh cmd bash
# /repo/dev/vibe/probe-mcp.sh`), in a scratch project; never reads ~/.vibe. The server's device
# login is approved from the host while run one waits: `docker exec vibe-probe cat /tmp/link /tmp/code`,
# then `dev/compose/approve.py <link> alice --code <code>`. Bounded by --max-turns and --max-price.
set -euo pipefail

proj="$(mktemp -d /tmp/mcp.XXXXXX)"
mkdir -p "$proj/.vibe"
git -C "$proj" init -q
# the session id, from Vibe's own session_start hook (what a basic-level hook would get too)
cat >"$proj/.vibe/hooks.toml" <<TOML
[[hooks]]
name = "probe-sid"
type = "session_start"
command = "jq -r '.source + \" \" + .session_id' >> $proj/sid"
TOML

# The login link the server shows its harness (GET /v1/login of its hook API, RT-6.34), for the
# host to approve; the endpoint file is the server's own state, not Vibe's.
watch_link() {
  for _ in $(seq 120); do
    ep="$(ls "$HOME"/bus-server-home/.local/state/mm-agent-bus/endpoint-*.env 2>/dev/null | head -n1 || true)"
    if [[ -n "$ep" ]]; then
      url="$(sed -nE 's/^CB_BUS_ENDPOINT=//p' "$ep" | tail -n1)"
      key="$(sed -nE 's/^CB_BUS_KEY=//p' "$ep" | tail -n1)"
      login="$(printf 'Authorization: Bearer %s\n' "$key" | curl -s --max-time 5 -H @- "$url/v1/login" || true)"
      link="$(jq -r '.link // empty' <<<"$login" 2>/dev/null || true)"
      code="$(jq -r '.user_code // empty' <<<"$login" 2>/dev/null || true)"
      if [[ -n "$link" && -n "$code" ]]; then printf '%s\n' "$link" >/tmp/link; printf '%s\n' "$code" >/tmp/code; return; fi
    fi
    sleep 1
  done
}
watch_link &

ask() { # ask <label> <vibe args...>: one bounded headless run, its items summarized
  local label="$1"; shift
  set +e
  vibe --trust --workdir "$proj" --max-turns 8 --max-price 0.10 --auto-approve \
    --disabled-tools bash --output json "$@" >"$proj/$label.json" 2>"$proj/$label.err"
  echo "== $label: vibe exit $?"
  set -e
  # every item but the model's reasoning; a resumed run's export repeats the earlier turns
  jq -r '.[]? | select(.type != "reasoning")
    | "\(.role // .type // (keys | join(","))): \((.content // .text // .message // .output // .result // .error // "") | tostring | .[0:300])"' "$proj/$label.json" || true
  tail -n 5 "$proj/$label.err"
}

ask one -p "Call the tool bus_bus_info and quote its fields login, over_nats and version. Then call bus_wait_for_events with timeout_sec 100. Then call bus_get_me and quote its result. Then stop."
echo "== session ids: $(tr '\n' ' ' <"$proj/sid")"
sid="$(awk 'NR==1{print $2}' "$proj/sid")"
ask two --resume "$sid" -p "Call bus_get_me again and quote its result, then say whether it is the same id as before. Then stop."
echo "== session ids: $(tr '\n' ' ' <"$proj/sid")"
