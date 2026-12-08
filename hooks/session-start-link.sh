#!/usr/bin/env bash
# SessionStart hook (matcher "startup|resume|clear"): the NATS login approval that is
# waiting right now, as one line in the agent's terminal (#198), and the settings the
# server found wrong (unknown CB_ names, a home outside CB_NATS_HOMES; #261).
#
# The MCP server holds the device grant while the human has to approve the login
# (decision 10, RT-6.34). With a bot, the human's DM too. It reaches the MCP log, but not the TUI the person works
# in, so this hook asks for it (GET /v1/login) and shows the link and the code —
# never a token — as a systemMessage, then marks it shown, so the next turn's
# notice does not show it again (POST /v1/login/shown, once per login).
#
# A grant may only start after this hook ran (a later re-login): then there is nothing
# here, and the turn's end shows the same one line.
#
# The theft warning (RT-6.34): when the login service saw this owner's login key used from
# two networks in turn (a copy), the agent that tells it holds one "Bus warning" line for
# the human. Every session start shows it again while the record lives (24 h; `start=1`),
# then marks it shown (POST /v1/notice/shown), so this process's next turn end does not.
#
# A refused setting (an old name set alone, #169) ends it at once with one line that
# says why. Otherwise it fails open: no server, no answer, no jq, an API error — exit 0
# without output.
set -uo pipefail

# shellcheck source=../cli/choirbus-lib.sh
CB_ENV_QUIET=1 CB_ENV_DEFER=1 source "$(cd "$(dirname "$0")/../cli" && pwd)/choirbus-lib.sh"
cb_read_hook_input            # drains the payload; only its session id is used
# A setting under an old name alone (no longer read since 0.106.0) or under two names
# that differ (#169): the MCP server refuses to start, so this session has no bus. Say
# why, to the agent and its human, names only (never a value), then stay out.
if [[ -n "$CB_ENV_ERR" ]]; then
  why="Choirbus is off in this session: ${CB_ENV_ERR}. Its MCP server refuses to start until the setting is fixed; tell your human."
  jq -nc --arg m "$why" \
    '{systemMessage: $m, suppressOutput: true,
      hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $m}}' 2>/dev/null || true
  exit 0
fi

# The hook has 5 s (hooks.json); its two calls share 3, so a slow server never holds
# the session's start.
cb_env_set CB_BUS_DEADLINE MM_BUS_DEADLINE "$(( $(date +%s) + 3 ))"
cb_bus GET '/v1/login?start=1' || exit 0
[[ "$CB_BUS_STATUS" == 200 ]] || exit 0

# The server's own wording when it gives one (#198), so every harness shows the same
# line; an older server's answer carries only the link and the code.
text="$(jq -r '.line // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)" || exit 0
if [[ -z "$text" ]]; then
  link="$(jq -r '.link // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)" || exit 0
  code="$(jq -r '.user_code // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)" || exit 0
  # The link and the code together, or nothing: the person types the code at the link.
  if [[ -n "$link" && -n "$code" ]]; then
    text="Bus login: open ${link}, log in and type the code ${code} shown here."
  fi
fi
# What is wrong with the settings (#261, RT-6.34 step 4): every unknown CB_ name and why
# no NATS login starts, one line each, names only. Shown with or without a login line.
notes="$(jq -r '(.notes // []) | map(strings) | join("; ")' <<<"$CB_BUS_BODY" 2>/dev/null)" || notes=""
login_shown=0
[[ -n "$text" ]] && login_shown=1
# The theft warning (RT-6.34): for the human, never a task for the agent.
theft="$(jq -r '.theft // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)" || theft=""
theft_keys="$(jq -c '(.theft_keys // []) | map(strings)' <<<"$CB_BUS_BODY" 2>/dev/null)" || theft_keys="[]"
if [[ -n "$theft" ]]; then
  text="${text:+${text}$'\n'}${theft}"
fi
if [[ -n "$notes" ]]; then
  text="${text:+${text}$'\n'}Bus settings: ${notes}"
fi
[[ -n "$text" ]] || exit 0
# The line first, so a failed jq never marks a line that was not shown. In a Claude Code
# cloud session the model is handed the login line too, to show in its reply (#670).
model=""
if [[ "$login_shown" == 1 ]]; then
  model="$(cb_remote_login "$(jq -r '.line // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)")" ||
    model="$(cb_remote_login "${text%%$'\n'*}")" || model=""
fi
out="$(jq -nc --arg m "$text" --arg c "$model" '{systemMessage: $m, suppressOutput: true}
  + (if $c == "" then {} else {hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $c}} end)')" || exit 0
cb_stat post chars="${#text}" w="other" 2>/dev/null || true
# Printed first: a hook ended at its limit between the two never marks a line not shown (#670).
printf '%s\n' "$out"
if [[ "$login_shown" == 1 ]]; then
  cb_bus POST '/v1/login/shown' '{}' >/dev/null 2>&1 || true
fi
if [[ -n "$theft" && "$theft_keys" != "[]" ]]; then
  cb_bus POST '/v1/notice/shown' "{\"keys\":${theft_keys}}" >/dev/null 2>&1 || true
fi
exit 0
