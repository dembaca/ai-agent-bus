#!/usr/bin/env bash
# UserPromptSubmit hook: this agent just started working on something.
#
# Flips the agent's status on the bus to 🛠 working. The matching flip back to 💤 idle
# happens in the Stop hook, but only when the turn is actually allowed to end —
# a blocked stop means we are still busy.
#
# Carries no content: presence and a project label, never the prompt.
# Asks the MCP server (RT-6.17), never Mattermost. The local steps come first
# and need no server: with the bot's id from the environment or the server's
# endpoint file, a new turn always clears the last turn's state and stops a
# running listener. Only the status waits on the server; without one, or
# without a bus session, nothing more happens, and nothing is printed.
# Spec: RT-6.2 (step 6), RT-6.3 in docs/arc42/06-runtime-view.md.
set -uo pipefail

# shellcheck source=../cli/choirbus-lib.sh
CB_ENV_QUIET=1 CB_ENV_DEFER=1 source "$(cd "$(dirname "$0")/../cli" && pwd)/choirbus-lib.sh"
cb_read_hook_input            # drains the payload: its session id, and whether the bus woke the turn
[[ -z "$CB_ENV_ERR" ]] || exit 0   # names that differ or an old one alone (#169): logged, the hook stays out
# /choirbus:join (#772): a prompt that is exactly the command is answered here, to the person
# alone, and blocked: no turn starts, so the status stays as it is.
typed="$(jq -r '.prompt // "" | gsub("^[[:space:]]+|[[:space:]]+$"; "")' <<<"$CB_HOOK_INPUT" 2>/dev/null)" || typed=""
case "$typed" in
  /choirbus:join | "/choirbus:join again" | /choirbus:login | "/choirbus:login again")
    out="$(bash "$(dirname "$0")/join-command.sh" "$typed")"
    if [[ -n "$out" ]]; then
      printf '%s\n' "$out"
      exit 0
    fi
    ;;
esac
# The hook has 5 s (hooks.json); every call to the server fits in 4.
cb_env_set CB_BUS_DEADLINE MM_BUS_DEADLINE "$(( $(date +%s) + 4 ))"
cb_bus_uid || cb_bus_me || exit 0   # the bot's id keys the turn and listen state

# The turn begins: tell the server first, before anything else may use up the
# 5 s. Its sign-of-life rule (RT-6.6 step 1) counts a turn only from here; a
# turn it does not know runs as no turn, and a push in it turns the agent
# silent after 45 s, its crown with it (#64). A killed listener writes nothing.
cb_bus POST /v1/presence "$(jq -nc --arg l "$(basename "${CORRAL_WORKDIR:-$PWD}")" \
  '{state: "working", label: $l}')" || true

# Who started this turn: the bus (a channel push, or the listener that ended on
# a message) or the human. The Stop hook that ends the turn notes the end, so
# the summary can say how long it ran (RT-6.9).
by=human

# A new turn: forget what the Stop hook checked in the last one.
state="$(cb_turn_state_file 2>/dev/null)" && rm -f "$state"
# A turn the channel push started (RT-6.12) answers the bus; like an answer
# from inside a listen window it needs no sign-off of its own. The plugin's tag
# is `choirbus` alone since 0.113.0 (#356; the old names were read until 0.112.0).
prompt="$(jq -r '.prompt // ""' <<<"$CB_HOOK_INPUT" 2>/dev/null)" || prompt=""
if [[ -n "${state:-}" ]] && cb_channel_push && [[ "$prompt" == '<channel source="plugin:choirbus:'* ]]; then
  cb_state_mkdir "$(dirname "$state")" && printf 'BY_BUS=1\n' >"$state" 2>/dev/null
  by=bus
fi

# Listen window (RT-6.2, RT-6.3). A listener still running means the human is
# back before anything arrived: stop it and close the window. A listener that
# ended on a message is what started this turn: keep the window, so the Stop
# hook resumes it afterwards instead of asking for a second sign-off. So does
# a window that just ran out: its end started this turn, not the human, and
# removing it would make the Stop hook open the next one — a turn every
# window, for good.
if lf="$(cb_bot_state_file listen 2>/dev/null)" && [[ -f "$lf" ]]; then
  pid="$(sed -n 's/^PID=//p' "$lf" | head -1)"
  ended="$(sed -n 's/^ENDED=//p' "$lf" | head -1)"
  if [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 0 ]] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    rm -f "$lf"
  elif [[ "$ended" == over && -n "$(find "$lf" -mmin -2 2>/dev/null)" ]]; then
    by=bus
  elif [[ "$ended" != event ]]; then
    rm -f "$lf"
  else
    by=bus
  fi
fi

cb_stat turn by="$by"
# Where Claude Code books each request's tokens: the MCP server measures the
# bus's share from it at session end (RT-6.9).
transcript="$(jq -r '.transcript_path // ""' <<<"${CB_HOOK_INPUT:-}" 2>/dev/null)" || transcript=""
[[ -z "$transcript" ]] || cb_stat transcript "path=$transcript"

exit 0
