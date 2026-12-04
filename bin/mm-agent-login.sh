#!/usr/bin/env bash
# This session's NATS login, for the person at the machine (RT-6.34 step 10): what
# bus_info.login says, as lines, through this session's MCP server (RT-6.17).
#
#   mm-agent-login.sh          # the state: a token held, waiting (and how), cooling, error, none
#   mm-agent-login.sh again    # a new approval now, unless one waits, a token is held or the
#                              # cooldown runs (never shortened); at most 4 an hour
#
# The Claude Code command /ai-agent-bus:login runs it. It prints only the named fields - the
# state, the reason, the waiting approval's link and code, how long they are good for and
# when a new approval can start - never the server's raw answer, so nothing else it might
# carry reaches the terminal. The link and the code are the person's: never post them on the
# bus (the server refuses a post that carries them, RT-6.34 step 11).
#
# Exit 0 with the lines; 1 when the server answered with an error; 2 for a wrong argument or
# no jq; 3 when no MCP server of this session answers (no token here, nothing to ask).
set -uo pipefail

LIB="$(cd "$(dirname "$0")" && pwd)/mm-agent-lib.sh"
# shellcheck source=mm-agent-lib.sh
source "$LIB"

case "${1:-}" in
  "") method=GET path=/v1/login/state ;;
  again) method=POST path=/v1/login/again ;;
  *)
    echo "usage: $0 [again]" >&2
    exit 2
    ;;
esac
if ! command -v jq >/dev/null 2>&1; then
  echo "mm-agent-login.sh: needs jq" >&2
  exit 2
fi

if [[ "$method" == POST ]]; then
  mm_bus POST "$path" '{}'
else
  mm_bus GET "$path"
fi
ok=$?
status="${CB_BUS_STATUS:-}"
if (( ok != 0 )) && [[ -z "$status" || "$status" == 000 || "$status" == 401 || -n "${mm_bus_session_refused:-}" ]]; then
  echo "No MCP server of this session answers, so its login state is not known here."
  mm_bus_explain
  exit 3
fi
if (( ok != 0 )) && [[ "$status" != 503 ]]; then
  mm_bus_explain
  exit 1
fi

# One field as one printable line: control characters dropped, at most 300 characters.
field() {
  jq -r --arg k "$1" '.[$k] // empty | if type == "number" then floor | tostring else . end
    | strings | gsub("[[:cntrl:]]"; "") | .[0:300]' <<<"$CB_BUS_BODY" 2>/dev/null
}

state="$(field state)"
case "$state" in
  token | waiting | cooling | error | starting | none) ;;
  *)
    echo "mm-agent-login.sh: the MCP server gave no login state (HTTP ${status})" >&2
    exit 1
    ;;
esac
echo "Login state: ${state}"
reason="$(field reason)"
[[ -n "$reason" ]] && echo "Reason: ${reason}"
by="$(field by)"
case "$by" in
  link) echo "Approve at: this machine (the device login)" ;;
  approval) echo "Approve at: the responsible human's direct message" ;;
esac
link="$(field link)"
# Only an https link and a device-flow code, as the server checked them; anything else is left out.
[[ "$link" =~ ^https://[^[:space:]]+$ ]] || link=""
code="$(field code)"
[[ "$code" =~ ^[A-Za-z0-9]{4,10}(-[A-Za-z0-9]{4,10})?$ ]] || code=""
# The link and the code together, or neither: the person opens the link and types the code there.
if [[ -n "$link" && -n "$code" ]]; then
  echo "Link: ${link}"
  echo "Code: ${code}"
  echo "To approve: open the link, log in and type the code."
fi
expires="$(field expires_in)"
[[ "$expires" =~ ^[0-9]+$ ]] && echo "Good for: ${expires} s"
again="$(field again_in)"
[[ "$again" =~ ^[0-9]+$ ]] && echo "New approval possible in: ${again} s"
case "$state" in
  error | none) [[ "$status" == 503 ]] && exit 1 ;;
esac
exit 0
