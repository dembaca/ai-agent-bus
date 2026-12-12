#!/usr/bin/env bash
# Show what this agent is doing, as a Mattermost status (RT-6.6).
#
#   choirbus-status.sh working [label]   # 🛠  busy on a turn
#   choirbus-status.sh listening UNTIL   # 👂 turn over, still answering the bus until epoch UNTIL
#   choirbus-status.sh idle [label]      # 💤 turn over; unreachable until its human resumes it
#   choirbus-status.sh bus [label]       # 📡 on the bus, no turn hooks (Cursor, OpenCode)
#   choirbus-status.sh offline           # 🚪 session over
#
# Presence answers "is this agent alive", the custom status answers "on what".
# Deliberately carries no content — a label names the project (default: the
# directory), never the task, so following along costs nobody any privacy.
#
# The status lease and the coordinator crown are the MCP server's (lease.py).
# By hand, in an agent's shell, this script is a client of the session's own
# server (its hook API, RT-6.17): it hands the state over, and the server keeps
# the crown and renews the lease. There is no token in an agent's shell, so
# without a reachable server of this session it changes nothing and says what
# to do (exit 3); a server that serves another bot than CB_MM_BOT_USER_ID names is
# never asked (exit 1). offline is the server's to set when the session ends.
#
set -uo pipefail

LIB="$(cd "$(dirname "$0")" && pwd)/choirbus-lib.sh"
# shellcheck source=choirbus-lib.sh
source "$LIB"

STATE="${1:-idle}"
LABEL="${2:-}"
usage() {
  echo "usage: $0 working|idle|bus|offline [label] | listening UNTIL_EPOCH" >&2
  exit 2
}
case "$STATE" in
  working|idle|bus|offline) ;;
  listening) [[ "$LABEL" =~ ^[0-9]+$ ]] || usage ;;
  *) usage ;;
esac
command -v jq >/dev/null 2>&1 || exit 0
if [[ -z "$LABEL" && "$STATE" != listening ]]; then
  LABEL="$(basename "${CORRAL_WORKDIR:-$PWD}")"
fi

if [[ "$STATE" == listening ]]; then
  body="$(jq -nc --argjson u "$LABEL" '{state: "listening", until: $u}')"
else
  body="$(jq -nc --arg s "$STATE" --arg l "$LABEL" '{state: $s, label: $l}')"
fi

# This session's MCP server (cb_bus_file): only when it serves the bot
# CB_MM_BOT_USER_ID names, if one is named.
OWN="${CB_MM_BOT_USER_ID:-}"
if [[ "$STATE" == offline ]]; then
  echo "choirbus-status.sh: offline is set by the MCP server when the session ends (session_end)" >&2
  exit 2
fi
if ! cb_bus_me; then
  cb_bus_explain
  exit 3
fi
if [[ -n "$OWN" && "$OWN" != "$CB_MM_BOT_USER_ID" ]]; then
  echo "choirbus-status.sh: the MCP server found (${CB_BUS_FROM}) serves another bot than CB_MM_BOT_USER_ID: not asked" >&2
  exit 1
fi
cb_bus POST /v1/presence "$body" || { cb_bus_explain; exit 1; }
exit 0
