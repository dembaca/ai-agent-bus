#!/usr/bin/env bash
# This session's NATS login, for the person at the machine (RT-6.34 step 10): what
# bus_info.login says, as lines, through this session's MCP server (RT-6.17).
#
#   choirbus-login.sh          # the join, then the state: a token held (and as whom), waiting
#                              # (and how), cooling, error, none
#   choirbus-login.sh again    # a new approval now, unless one waits, a token is held or the
#                              # cooldown runs (never shortened); at most 4 an hour
#
# Claude Code's /choirbus:join runs it from its UserPromptSubmit hook, its lines shown to the
# person only (hooks/join-command.sh, #772); the person may run it in their own shell too. It
# prints only the named fields - the join (where it came from, the console, the home, the
# owner, or the line to run without one), the state, who logged in, the reason, the waiting
# approval's link and code, how long they are good for and when a new approval can start -
# never the server's raw answer, so nothing else it might carry reaches the terminal. The link and the code are the person's: never post them on the
# bus (the server refuses a post that carries them, RT-6.34 step 11).
#
# Exit 0 with the lines; 1 when the server answered with an error; 2 for a wrong argument or
# no jq; 3 when no MCP server of this session answers (no token here, nothing to ask).
set -uo pipefail

LIB="$(cd "$(dirname "$0")" && pwd)/choirbus-lib.sh"
# shellcheck source=choirbus-lib.sh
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
  echo "choirbus-login.sh: needs jq" >&2
  exit 2
fi

# What failed at the last start, from the file the server leaves in the state directory (#825):
# data only, never run: control characters dropped, at most 300 characters per text, a file
# older than 3 days left out.
last_start() {
  local f="${XDG_STATE_HOME:-$HOME/.local/state}/choirbus/start-stage.json" now age at
  [[ -f "$f" && ! -L "$f" ]] || return 0
  now="$(date +%s)"
  jq -r --argjson now "$now" '
    def clean: strings | gsub("[[:cntrl:]]"; "") | .[0:300];
    (if type == "array" then .[] else empty end)
    | select((.at | type) == "number" and ($now - .at) < 259200 and ($now - .at) >= 0)
    | "\(($now - .at) | floor)\t\(.stage | clean)\t\(.why | clean)\t\(.step | clean)"' \
    "$f" 2>/dev/null | while IFS=$'\t' read -r age stage why step; do
    [[ -n "$stage" ]] || continue
    if (( age < 90 )); then at="${age} s ago"
    elif (( age < 5400 )); then at="$(( age / 60 )) min ago"
    elif (( age < 129600 )); then at="$(( age / 3600 )) h ago"
    else at="$(( age / 86400 )) days ago"; fi
    echo "Last start (${at}): ${stage}: ${why}. Next: ${step}."
  done
}

if [[ "$method" == POST ]]; then
  cb_bus POST "$path" '{}'
else
  cb_bus GET "$path"
fi
ok=$?
status="${CB_BUS_STATUS:-}"
if (( ok != 0 )) && [[ -z "$status" || "$status" == 000 || "$status" == 401 || -n "${cb_bus_session_refused:-}" ]]; then
  echo "No MCP server of this session answers, so its login state is not known here."
  cb_bus_explain
  last_start
  exit 3
fi
if (( ok != 0 )) && [[ "$status" != 503 ]]; then
  cb_bus_explain
  exit 1
fi

# One field as one printable line: control characters dropped, at most 300 characters.
field() {
  jq -r --arg k "$1" '.[$k] // empty | if type == "number" then floor | tostring else . end
    | strings | gsub("[[:cntrl:]]"; "") | .[0:300]' <<<"$CB_BUS_BODY" 2>/dev/null
}

# One field of the join (hostjoin.info), as field does.
join_field() {
  jq -r --arg k "$1" '.join[$k] // empty | strings | gsub("[[:cntrl:]]"; "") | .[0:300]' \
    <<<"$CB_BUS_BODY" 2>/dev/null
}

state="$(field state)"
case "$state" in
  token | waiting | cooling | error | starting | none) ;;
  *)
    echo "choirbus-login.sh: the MCP server gave no login state (HTTP ${status})" >&2
    exit 1
    ;;
esac

# The join command, as the server prints it (`line`); an older server sends none, so the build is
# taken from its note's version, else this plugin's own. The line needs uv and git.
line="$(join_field line)"
if [[ -z "$line" ]]; then
  ver="$(join_field note | sed -n 's/.*choirbus@v\([0-9][0-9.]*\)#.*/\1/p' | head -n 1)"
  [[ -n "$ver" ]] || ver="$(jq -r '.version // empty' "$(dirname "$0")/../.claude-plugin/plugin.json" 2>/dev/null)"
  line="uvx --from 'git+https://github.com/dembaca/choirbus@v${ver:-<version>}#subdirectory=mcp' choirbus join '<url>'"
fi
with_line=""
source_="$(join_field source)"
case "$source_" in
  file)
    file="$(join_field file)"
    echo "Join: from the join file${file:+ (${file})}"
    ;;
  env) echo "Join: from CB_JOIN_URL" ;;
  none)
    echo "Join: none yet. Get a join URL from the console's \"Add agent\"."
    echo "Join with, in your own shell on this host: ${line}"
    with_line=1
    ;;
esac
console="$(join_field console)"
[[ -n "$console" ]] && echo "Console: ${console}"
home="$(join_field home)"
[[ -n "$home" ]] && echo "Home: ${home}"
owner="$(join_field owner)"
[[ -n "$owner" ]] && echo "Owner: ${owner}"
why="$(join_field reason)"
if [[ -n "$why" ]]; then
  echo "Join refused: ${why}"
  [[ -n "$with_line" ]] || echo "Join with, in your own shell on this host: ${line}"
fi

# What failed at this start, with the next step (server: `start`); text as data, as field does.
jq -r '.start // [] | if type == "array" then .[] else empty end
  | select(type == "object")
  | "Start: \(.stage | strings | gsub("[[:cntrl:]]"; "") | .[0:300]): \(.why | strings | gsub("[[:cntrl:]]"; "") | .[0:300]). Next: \(.step | strings | gsub("[[:cntrl:]]"; "") | .[0:300])."' \
  <<<"$CB_BUS_BODY" 2>/dev/null
echo "Login state: ${state}"
# a name, never a number turned into one
user="$(jq -r '.logged_in_as // empty | strings | gsub("[[:cntrl:]]"; "") | .[0:300]' <<<"$CB_BUS_BODY" 2>/dev/null)"
[[ -n "$user" ]] && echo "Logged in as: ${user}"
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
