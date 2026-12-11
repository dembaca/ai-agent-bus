#!/usr/bin/env bash
# Stop hook: do not let the agent finish a turn with someone waiting on it.
#
# Runs three checks in order, each blocking the stop with an instruction for the
# agent and a one-line banner for the human:
#   1. drain   — unread mentions/DMs are waiting: collect them via wait_for_events.
#   2. answer, sign-off — a post that reached the agent over the bus has no
#                answer by it in its thread: answer there (once per post); and
#                something changed on the bus since the agent's last IDLE/BYE
#                (it posted, or an addressed event reached it): post one. Both
#                due: one block, the answer first.
#   3. listen  — in a project channel, stay reachable for CB_LISTEN_SEC
#                (default 5400; the 👑 coordinator CB_LISTEN_COORD_SEC, default
#                7200): the agent starts cli/choirbus-listen.sh in the
#                background and ends its turn; the runtime wakes it when a
#                message arrives. Waiting costs no model calls.
# Only when all three let go does the status flip to 💤 idle.
# Spec: RT-6.2, RT-6.3, RT-6.4 in docs/arc42/06-runtime-view.md.
#
# Asks the MCP server (RT-6.17), which counts what came after its read
# watermark (cheap, non-destructive); delivery stays on exactly one path:
# wait_for_events. The human ends the listen window with their next prompt,
# which stops the listener; the 👂 status expires on its own.
#
# Fails open in every direction — no MCP server, no bus session, no jq, an API
# hiccup: exit 0. A chat integration must never be able to wedge a coding session.
set -uo pipefail

# The waiting NATS login line for the human (#198), filled below when a grant waits.
LOGIN_LINE=""
# The theft warning for the human (RT-6.34) and the keys that mark it shown, filled below.
THEFT_LINE=""
THEFT_KEYS="[]"

# shellcheck source=../cli/choirbus-lib.sh
CB_ENV_QUIET=1 CB_ENV_DEFER=1 source "$(cd "$(dirname "$0")/../cli" && pwd)/choirbus-lib.sh"
cb_read_hook_input
[[ -z "$CB_ENV_ERR" ]] || exit 0   # names that differ or an old one alone (#169): logged, the hook stays out

BIN="$(cd "$(dirname "$0")/../cli" && pwd)"

# Whatever way the hook ends, a stop it did not block ends the turn: note it, so
# the summary can say how long turns run (RT-6.9). A blocked stop is a forced
# round inside the same turn.
TURN_BLOCKED=0
turn_end() { [[ "$TURN_BLOCKED" -eq 1 ]] || cb_stat turn_end; }
trap turn_end EXIT

# Drain rounds per turn before a count that wait_for_events cannot clear is
# treated as stale. Bounds the hook against looping forever.
MAX_DRAIN=3
# Waiting costs no model calls (cli/choirbus-listen.sh), so the window is long.
# Claude Code stops a background command after 2 h at most, which caps it.
MAX_BG_SEC=7200
LISTEN_SEC="${CB_LISTEN_SEC:-5400}"
[[ "$LISTEN_SEC" =~ ^[0-9]+$ ]] || LISTEN_SEC=5400
LISTEN_COORD_SEC="${CB_LISTEN_COORD_SEC:-7200}"
[[ "$LISTEN_COORD_SEC" =~ ^[0-9]+$ ]] || LISTEN_COORD_SEC=7200
(( LISTEN_SEC > MAX_BG_SEC )) && LISTEN_SEC=$MAX_BG_SEC
(( LISTEN_COORD_SEC > MAX_BG_SEC )) && LISTEN_COORD_SEC=$MAX_BG_SEC

# The hook has 10 s (hooks.json): all its calls to the server (me, pending,
# last post, presence) share 8 of them, each at most CB_BUS_MAX_TIME. A call
# past the deadline fails like an unreachable server: the check counts as
# nothing to do (RT-6.17).
cb_env_set CB_BUS_DEADLINE MM_BUS_DEADLINE "$(( $(date +%s) + 8 ))"

# The background work Claude Code still runs after this turn (#664): its counts, from this
# Stop's input, for the presence card. One local POST, numbers only; nothing without jq or
# without the list.
cb_background_report

# A NATS login approval that is waiting now reaches the terminal here too (#198): a
# grant can start after the session-start hook ran. One line per login: the shown mark
# goes out only after it was printed.
# read_login: LOGIN_LINE, THEFT_LINE and THEFT_KEYS from GET /v1/login.
read_login() {
  local _link _code
  if cb_bus GET /v1/login && [[ "$CB_BUS_STATUS" == 200 ]]; then
    # The server's own wording when it gives one (#198); an older server's answer
    # carries only the link and the code.
    LOGIN_LINE="$(jq -r '.line // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)"
    if [[ -z "$LOGIN_LINE" ]]; then
      _link="$(jq -r '.link // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)"
      _code="$(jq -r '.user_code // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)"
      # The link and the code together, or nothing: the person types the code at the link.
      if [[ -n "$_link" && -n "$_code" ]]; then
        LOGIN_LINE="Bus login: open ${_link}, log in and type the code ${_code} shown here."
      fi
    fi
    # The theft warning (RT-6.34): not yet shown at a turn end of this server process.
    THEFT_LINE="$(jq -r '.theft // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)" || THEFT_LINE=""
    THEFT_KEYS="$(jq -c '(.theft_keys // []) | map(strings)' <<<"$CB_BUS_BODY" 2>/dev/null)" || THEFT_KEYS="[]"
    [[ -n "$THEFT_KEYS" ]] || THEFT_KEYS="[]"
  fi
}

# theft_banner <banner>: the banner with the theft warning (RT-6.34) appended. The banner is
# the human's; the warning never goes into the reason the model reads. theft_shown marks it
# shown (once per turn end of the server's process), only after the hook's JSON is written,
# so a hook that dies before its output does not lose the warning (review of #362).
theft_banner() {
  local m="$1"
  [[ -z "$THEFT_LINE" ]] || m="${m:+$m$'\n'}$THEFT_LINE"
  printf '%s' "$m"
}
theft_shown() {
  [[ -z "$THEFT_LINE" ]] || cb_bus POST /v1/notice/shown "{\"keys\":${THEFT_KEYS}}" >/dev/null 2>&1 || true
}

# Who the bot is, its project channel and crown: from the MCP server. Without
# it there is no bus session to answer for; a login line or a theft warning still
# reaches the human (a session without a bot, plan B; #198, RT-6.34).
if ! cb_bus_me; then
  read_login
  msg="$(theft_banner "$LOGIN_LINE")"
  # A Claude Code cloud session (#670): the model is handed the line to show, once: not again
  # in a stop this hook's block caused, so a shown mark that fails never loops.
  if [[ "$(jq -r '.stop_hook_active // false' <<<"$CB_HOOK_INPUT" 2>/dev/null)" != true ]] &&
    reason="$(cb_remote_login "$LOGIN_LINE")"; then
    TURN_BLOCKED=1
    jq -nc --arg r "$reason" --arg m "$msg" '{decision:"block", reason:$r, systemMessage:$m}'
  elif [[ -n "$msg" ]]; then
    jq -nc --arg m "$msg" '{systemMessage:$m}'
  fi
  # marked shown only once it was printed (#198, #670)
  if [[ -n "$LOGIN_LINE" ]]; then cb_bus POST /v1/login/shown '{}' >/dev/null 2>&1 || true; fi
  theft_shown
  exit 0
fi

# The status for this turn, set by the MCP server (lease.py, RT-6.6).
presence() {  # presence working|idle | presence listening UNTIL
  local body
  if [[ "$1" == listening ]]; then
    body="$(jq -nc --argjson u "$2" '{state: "listening", until: $u}')"
  else
    body="$(jq -nc --arg s "$1" --arg l "$(basename "${CORRAL_WORKDIR:-$PWD}")" '{state: $s, label: $l}')"
  fi
  cb_bus POST /v1/presence "$body" || true
}

# Turn state: which checks already ran this turn, keyed on the bot.
DRAINS=0 SIGNOFF_ASKED=0 BY_BUS=0 LOGIN_HANDED=0 DENIED_ASKED=0
STATE="$(cb_turn_state_file 2>/dev/null)" || STATE=""
if [[ -n "$STATE" && -f "$STATE" ]]; then
  while IFS='=' read -r k v; do
    [[ "$v" =~ ^[0-9]+$ ]] || continue
    case "$k" in
      DRAINS) DRAINS="$v" ;; SIGNOFF_ASKED) SIGNOFF_ASKED="$v" ;; BY_BUS) BY_BUS="$v" ;;
      LOGIN_HANDED) LOGIN_HANDED="$v" ;; DENIED_ASKED) DENIED_ASKED="$v" ;;
    esac
  done <"$STATE"
fi

# Listen window (cli/choirbus-listen.sh): kept outside the turn state, because a
# turn the runtime starts to deliver a message clears the turn state like any
# new prompt, and the window has to survive that.
LISTEN_SINCE=0 LISTEN_UNTIL=0 LISTEN_ASKED=0 LISTEN_STARTED=0 LISTEN_PID=0 LISTEN_POST=""
LF="$(cb_bot_state_file listen 2>/dev/null)" || LF=""
if [[ -n "$LF" && -f "$LF" ]]; then
  while IFS='=' read -r k v; do
    [[ "$v" =~ ^[0-9]+$ ]] || continue
    case "$k" in
      SINCE) LISTEN_SINCE="$v" ;; UNTIL) LISTEN_UNTIL="$v" ;; ASKED_AT) LISTEN_ASKED="$v" ;;
      STARTED) LISTEN_STARTED="$v" ;; PID) LISTEN_PID="$v" ;; POST) LISTEN_POST="$v" ;;
    esac
  done <"$LF"
fi

save_state() {
  [[ -n "$STATE" ]] || return 0
  cb_state_mkdir "$(dirname "$STATE")" || return 0
  printf 'DRAINS=%s\nSIGNOFF_ASKED=%s\nBY_BUS=%s\nLOGIN_HANDED=%s\nDENIED_ASKED=%s\n' "$DRAINS" "$SIGNOFF_ASKED" \
    "$BY_BUS" "$LOGIN_HANDED" "$DENIED_ASKED" >"$STATE" 2>/dev/null || true
}

save_listen() {
  [[ -n "$LF" ]] || return 0
  cb_state_mkdir "$(dirname "$LF")" || return 0
  printf 'UNTIL=%s\nSINCE=%s\nASKED_AT=%s\nSTARTED=%s\nPID=0\nENDED=\nPOST=%s\n' \
    "$LISTEN_UNTIL" "$LISTEN_SINCE" "$LISTEN_ASKED" "$LISTEN_STARTED" "$LISTEN_POST" >"$LF" 2>/dev/null || true
}

# block <reason for the agent> [banner for the human] [stat kind]. The reason goes to the
# model; the banner (systemMessage) is shown to the human in the terminal, so
# they can tell at a glance why the turn has not ended yet.
block() {
  cb_stat block kind="${3:-other}"
  # The text the model gets, by kind and length only, never the text (RT-6.9 step 1).
  local injected=other
  case "${3:-}" in drain | signoff | listen) injected="$3" ;; esac
  cb_stat inject name="$injected" chars="$(cb_chars "$1")"
  TURN_BLOCKED=1
  save_state
  local m="${2:-}"
  [[ -z "$LOGIN_LINE" ]] || m="${m:+$m$'\n'}$LOGIN_LINE"
  m="$(theft_banner "$m")"
  jq -nc --arg r "$1" --arg m "$m" \
    '{decision:"block", reason:$r} + (if $m == "" then {} else {systemMessage:$m} end)'
  # marked shown only once it was printed (#198, #670)
  if [[ -n "$LOGIN_LINE" ]]; then cb_bus POST /v1/login/shown '{}' >/dev/null 2>&1 || true; fi
  theft_shown
  exit 0
}

# A newer plugin is installed than this session runs (RT-6.2 step 8), or a
# newer release is named in the bridge's signed record (RT-6.30, `release` in
# the server's /v1/last-post answer: only the server reads that record;
# my_last_post runs before every go_idle): say each once per
# version, in the banner the human sees when the turn ends. Prints the notes.
update_note() {
  local newer uf notified rel_notified notes="" newest rline
  uf="$(cb_bot_state_file update 2>/dev/null)" || return 1
  notified="$(sed -n 's/^NOTIFIED=//p' "$uf" 2>/dev/null)" || notified=""
  rel_notified="$(sed -n 's/^RELEASE_NOTIFIED=//p' "$uf" 2>/dev/null)" || rel_notified=""
  if newer="$(cb_newer_plugin 2>/dev/null)" && [[ "$notified" != "$newer" ]]; then
    notified="$newer"
    # cb_read_hook_input took the id from the hook's JSON; without it, the picker.
    notes="$(printf '%s plugin %s is installed, this session runs %s — to switch: quit, then claude --resume %s (not --continue: several sessions share the directory)' \
      "$CB_UPDATE" "$newer" "$(cb_tree_version "$BIN/..")" "${CLAUDE_CODE_SESSION_ID:-<session-id>}")"
  fi
  newest="$RELEASE_NEWEST" rline="$RELEASE_LINE"
  if [[ "$newest" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && -n "$rline" && "$rel_notified" != "$newest" ]]; then
    rel_notified="$newest"
    # A newer release says so (RT-6.30); one older than the session's server is
    # never one to install (RT-6.30 step 6): `older` comes from the server, which
    # decided the line. A human installs it through the harness's marketplace,
    # never an agent (RT-6.30 step 6); the host's installer is gone (plan B piece 14d).
    if [[ "$RELEASE_OLDER" == true ]]; then
      notes="${notes:+$notes$'\n'}$CB_UPDATE $rline"
    else
      notes="${notes:+$notes$'\n'}$CB_UPDATE $rline — a human installs it through the harness's marketplace"
    fi
  fi
  [[ -n "$notes" ]] || return 1
  printf 'NOTIFIED=%s\nRELEASE_NOTIFIED=%s\n' "$notified" "$rel_notified" >"$uf" 2>/dev/null || return 1
  printf '%s' "$notes"
}

# The turn really is ending: flip the status back to idle and forget the turn.
go_idle() {
  presence idle
  [[ -n "$STATE" ]] && rm -f "$STATE"
  [[ -n "$LF" ]] && rm -f "$LF"
  local note msg=""
  if note="$(update_note)"; then msg="$note"; fi
  if [[ -n "$LOGIN_LINE" ]]; then
    msg="${msg:+$msg$'\n'}$LOGIN_LINE"
    cb_bus POST /v1/login/shown '{}' >/dev/null 2>&1 || true
  fi
  msg="$(theft_banner "$msg")"
  if [[ -n "$msg" ]]; then
    jq -nc --arg m "$msg" '{systemMessage:$m}'
  fi
  theft_shown
  exit 0
}

# Latest own post in the work channel: sets LAST_MSG, LAST_AT (epoch ms) and
# SIGNED_OFF (1: an IDLE/BYE and nothing changed on the bus since, ownpost.py).
# Without the 👑 the MCP server puts before a coordinator's posts (RT-6.6).
# The server keeps it in last-<uid>.env (RT-6.2, ownpost.py, choirbus-post.sh)
# and reads the channel's last 100 posts only without that file. Fails when the
# server cannot tell; LAST_AT 0 when the agent never posted there.
# LAST_HEAD: LAST_MSG without the 👑 and the backtick before its bus word
# (`IDLE`, RT-6.14 step 2).
# UNANSWERED: the posts that wait for an answer in their thread (RT-6.2 step 2),
# one `~channel post <root> by <author>` each, `; ` between, those not reminded
# of yet (?unanswered=1). Reading marks nothing: the hook marks the posts it
# blocks for (POST /v1/reminded, UNANSWERED_IDS), so each blocks once.
LAST_MSG="" LAST_HEAD="" LAST_AT=0 SIGNED_OFF=0 RELEASE_NEWEST="" RELEASE_LINE="" RELEASE_OLDER=""
UNANSWERED="" UNANSWERED_N=0 UNANSWERED_IDS="[]"
my_last_post() {
  cb_bus GET '/v1/last-post?unanswered=1' || return 1
  UNANSWERED="$(jq -r '[(.unanswered // [])[] | (if .channel == "DM" then "DM" else "~\(.channel)" end)
                       + " post \(.root_id) by \(.author)"] | join("; ")' <<<"$CB_BUS_BODY" 2>/dev/null \
    | head -n1 | cut -c1-1000)" || UNANSWERED=""
  UNANSWERED_N="$(jq -r '(.unanswered // []) | length' <<<"$CB_BUS_BODY" 2>/dev/null)" || UNANSWERED_N=0
  [[ "$UNANSWERED_N" =~ ^[0-9]+$ ]] || UNANSWERED_N=0
  UNANSWERED_IDS="$(jq -c '[(.unanswered // [])[].post_id | strings]' <<<"$CB_BUS_BODY" 2>/dev/null)" ||
    UNANSWERED_IDS="[]"
  RELEASE_NEWEST="$(jq -r '.release.newest // ""' <<<"$CB_BUS_BODY" 2>/dev/null)" || RELEASE_NEWEST=""
  RELEASE_LINE="$(jq -r '.release.line // ""' <<<"$CB_BUS_BODY" 2>/dev/null | head -n1 | cut -c1-400)" || RELEASE_LINE=""
  RELEASE_OLDER="$(jq -r '.release.older // false' <<<"$CB_BUS_BODY" 2>/dev/null)" || RELEASE_OLDER=""
  LAST_AT="$(jq -r '.at // 0' <<<"$CB_BUS_BODY" 2>/dev/null)" || return 1
  LAST_MSG="$(jq -r '.message // ""' <<<"$CB_BUS_BODY" 2>/dev/null)" || return 1
  LAST_HEAD="${LAST_MSG#"$CB_CROWN"}"
  LAST_HEAD="${LAST_HEAD#"${LAST_HEAD%%[![:space:]]*}"}"
  LAST_HEAD="${LAST_HEAD#\`}"
  SIGNED_OFF="$(jq -r 'if has("signed_off") then (if .signed_off == true then 1 else 0 end)
                       else "" end' <<<"$CB_BUS_BODY" 2>/dev/null)" || SIGNED_OFF=0
  if [[ -z "$SIGNED_OFF" ]]; then
    # A server before 0.65.1 (the plugin updated, the session not restarted)
    # sends no signed_off: the old rule, the latest own post is an IDLE or BYE.
    SIGNED_OFF=0
    [[ "$LAST_HEAD" =~ ^(IDLE|BYE)([^A-Za-z]|$) ]] && SIGNED_OFF=1
  fi
  [[ "$LAST_AT" =~ ^[0-9]+$ ]] || LAST_AT=0
}

# denied_reason_of <GET /v1/denied body>: the reason for the agent when a refusal of auto mode
# is pending and no ask of this session came after it (RT-6.13 step 8); fails when none is due.
denied_reason_of() {
  local n first after
  n="$(jq -r '(.denied // []) | length' <<<"$1" 2>/dev/null)" || return 1
  after="$(jq -r '.asked_after // false' <<<"$1" 2>/dev/null)" || return 1
  [[ "$n" =~ ^[0-9]+$ && "$n" -gt 0 && "$after" != true ]] || return 1
  first="$(jq -r '.denied[-1] | "\(.tool): \(.preview) (\(.reason))"' <<<"$1" 2>/dev/null | head -n1 | cut -c1-700)" ||
    return 1
  [[ -n "$first" ]] || return 1
  printf '%s' "Before this turn ends: auto mode refused ${first}$( ((n > 1)) && printf ' and %s more' "$((n - 1))" )."
  printf '%s' " If the task still needs it and no other allowed way did it, open an ask_human for your human (an approval, go / no-go)"
  printf '%s' " naming the refused action and the classifier's reason (never a secret in it), then end the turn; on a yes try it once more."
  printf '%s' " Refused again after a yes: say so in the ask's thread and stop; never ask again for the same action."
  printf '%s' " Never work around a refusal; a bus approval grants no harness permission (RT-6.13)."
  printf '%s' " If it is no longer needed, end the turn."
}

# --- 1. drain ---------------------------------------------------------------
# Unread mentions, DMs and posts for all agents, counted by the MCP server
# (unread.py there); per channel, with the fyi posts, for the reason.
pending=0
if [[ "$DRAINS" -lt "$MAX_DRAIN" ]] && cb_bus GET '/v1/pending?detail=1'; then
  pending="$(jq -r '.count // 0' <<<"$CB_BUS_BODY" 2>/dev/null || echo 0)"
fi
[[ "$pending" =~ ^[0-9]+$ ]] || pending=0
if [[ "$pending" -gt 0 && "$DRAINS" -lt "$MAX_DRAIN" ]]; then
  DRAINS=$((DRAINS + 1))
  detail="$(jq -r '(.channels // [])[:5][] | "\(.id)\t\(.type)\tpending=\(.pending)"
                   + (if (.fyi // 0) > 0 then "\tfyi=\(.fyi)" else "" end)' <<<"$CB_BUS_BODY" 2>/dev/null)"
  # Ranked by intent (RT-6.14): an agent's fyi post needs no answer.
  fyi="$(awk -F'fyi=' 'NF > 1 { n += $2 } END { print n + 0 }' <<<"$detail")"
  reason="You have ${pending} unread message(s) on the bus"
  if (( fyi > 0 )); then
    reason+=", $(( pending > fyi ? pending - fyi : 0 )) needing action, the rest fyi"
  fi
  reason+="."
  reason+=" Call wait_for_events (timeout_sec 1-3) to collect them, handle or"
  reason+=" acknowledge each one, then finish."
  if [[ -n "$detail" ]]; then
    reason+=$'\n\nPending per channel:\n'"$detail"
  fi
  reason+=$'\n\nIf wait_for_events returns nothing, the count is stale — say so and finish.'
  block "$reason" "$CB_INBOX Collecting ${pending} unread bus message(s)" drain
fi

have_post=0
my_last_post && have_post=1

# --- 2. sign-off ------------------------------------------------------------
# Once the turn ends, nobody on the bus can reach this agent until its human
# resumes it. Other agents should learn that from the channel, so when
# something changed on the bus since the agent's last IDLE or BYE — its latest
# post in the work channel is another, or a mention, DM or task reached it
# after it (RT-6.2 step 2) — ask for a sign-off, once per turn. A turn spent
# only in the terminal changes nothing on the bus and is not asked: the
# sign-off says what the others need, not the whole session. An agent that has
# not posted in the work channel at all is not part of the coordination and is
# left alone. Nor is one answering from inside its listen window: it signed off
# before the window opened, and a second IDLE after each answer is just noise.
# The same holds for a turn a channel push started (RT-6.12): it answers the
# bus, and the agent stays reachable through the channel anyway.
#
# Before that, and whatever the window or the channel: a post that reached the
# agent over the bus and needs an answer (a mention, a DM, a reply in its
# thread, a post for the crown holder; an agent's only when it asks for one;
# never an fyi post) has none by it in its
# thread (RT-6.2 step 2, unanswered.py). An answer only in the terminal reaches
# nobody. Each post blocks once: the hook marks those it blocks for (POST
# /v1/reminded); a mark that fails lets the answer alone go, so a server that
# cannot mark never blocks in a loop. Both due: one block, the answer first.
# Same words as turnend.answer (RT-6.20).
read_login
# A Claude Code cloud session (#670, RT-6.34 step 4): the person sees only the agent's replies,
# so a waiting login's line goes to the model to show, once per login (block marks it shown)
# at most once a turn and never in a stop a block caused, so a shown mark that fails never loops.
if [[ "$LOGIN_HANDED" -eq 0 && "$(jq -r '.stop_hook_active // false' <<<"$CB_HOOK_INPUT" 2>/dev/null)" != true ]] &&
  remote_login="$(cb_remote_login "$LOGIN_LINE")"; then
  LOGIN_HANDED=1
  block "$remote_login" "" login
fi
# Auto mode refused a tool call this turn (#650, RT-6.13 step 8): the PermissionDenied hook told
# the server, and the agent is asked once to tell its human over the bus with an ask, unless it
# opened one after the refusal. Once a turn: the turn state notes it before the block (block
# saves it) and the server's mark hides the refusal, so neither failing alone blocks twice. A
# stop after another check's block in this turn still gets it, where that block saved the turn
# state; where none could be saved, a stop this hook's own block caused is passed over, so
# nothing can loop.
denied_due=1
[[ -f "$STATE" || "$(jq -r '.stop_hook_active // false' <<<"$CB_HOOK_INPUT" 2>/dev/null)" != true ]] || denied_due=0
if [[ "$DENIED_ASKED" -eq 0 && "$denied_due" -eq 1 ]] &&
  cb_bus GET /v1/denied && denied_reason="$(denied_reason_of "$CB_BUS_BODY")"; then
  DENIED_ASKED=1
  cb_bus POST /v1/denied/reminded '{}' >/dev/null 2>&1 || true
  block "$denied_reason" "$CB_ANSWER Auto mode refused a tool call: telling your human on the bus" denied
fi
CHANNEL=0; cb_channel_push && CHANNEL=1
answer_reason="" answer_banner=""
reminded() { cb_bus POST /v1/reminded "$(jq -nc --argjson ids "$UNANSWERED_IDS" '{post_ids: $ids}')"; }
if [[ -n "$UNANSWERED" && "$UNANSWERED_N" -gt 0 ]]; then
  answer_reason="A post that reached you over the bus has no answer in its thread: ${UNANSWERED}. Answer it there"
  answer_reason+=" with reply_in_thread (root_id as given); the bus does not see your terminal. If it needs"
  answer_reason+=" no answer, just finish: this check will not block you again for it."
  answer_banner="$CB_ANSWER Answering on the bus: ${UNANSWERED_N} post(s) without a reply in their thread"
fi
if [[ "$SIGNOFF_ASKED" -eq 0 && "$LISTEN_UNTIL" -eq 0 && "$have_post" -eq 1 && -n "$LAST_MSG" ]] &&
  ! [[ "$BY_BUS" -eq 1 && "$CHANNEL" -eq 1 ]] &&
  [[ "$SIGNED_OFF" -eq 0 ]]; then
  SIGNOFF_ASKED=1
  if [[ "$CHANNEL" -eq 1 ]]; then
    reason="Before this turn ends: messages still reach you through the channel, but the others need to know what you finished and what is next."
  else
    reason="Before this turn ends: once you are idle, other agents on the bus cannot reach you until your human resumes you."
  fi
  reason+=" Reply in your HELLO thread, no prose: a headline \`IDLE · <gist>\`, then a line each for \`**done:**\`, \`**open:**\`, \`**next:**\` (a \`- \` list for several), PRs, issues, tickets and commits as links, post ids in full"
  reason+=" (BYE when the task is done). Give the next step so that you could pick up from it alone: your"
  reason+=" conversation may be compacted while you are idle, and this post is handed back to you then."
  reason+=" If you coordinate and will be gone for long, hand over first."
  reason+=" You are asked because you posted or were sent something on the bus since your last IDLE; this check will not block you again this turn."
  reason+=" Then end the turn with one sentence in your terminal saying what you posted."
  banner="$CB_SIGNOFF Signing off on the bus before going idle"
  if [[ -n "$answer_reason" ]]; then
    reminded || true  # the sign-off blocks once a turn anyway
    reason="$answer_reason"$'\n\n'"Then: $reason"
    banner="$answer_banner"$'\n'"$banner"
  fi
  block "$reason" "$banner" signoff
fi
if [[ -n "$answer_reason" ]] && reminded; then
  block "$answer_reason" "$answer_banner" answer
fi

# --- 3. listen --------------------------------------------------------------
# The coordinator listens longer (RT-6.6): while it listens it stays reachable
# and keeps the crown, so the role does not move the moment its human steps
# away.
if (( CB_CROWN_UNTIL > $(date +%s) )); then
  LISTEN_SEC="$LISTEN_COORD_SEC"
fi
# A request or a reply to the agent's own post typically arrives within a turn
# or two of the others, so in a project channel stay reachable for a while
# before going fully idle. Needs a project channel and a reachable bus —
# listening on a dead one would hold nothing; CB_LISTEN_SEC=0 turns it off. A
# BYE ends the session's part in the coordination, so it skips the window.
# Started as a channel (RT-6.12) and confirmed by the agent,
# the MCP server pushes messages into the session itself: nothing to listen for.
if [[ -n "$LF" && "$LISTEN_SEC" -gt 0 && "$have_post" -eq 1 ]] && ! cb_channel_push &&
  [[ "$CB_BUS_PROJECT" == 1 ]] &&
  ! [[ "$LAST_HEAD" =~ ^BYE([^A-Za-z]|$) ]]; then
  now="$(date +%s)"
  # A listener is already waiting in the background: let the turn end and keep
  # the 👂 status. Without this the hook would ask again on every stop.
  if [[ "$LISTEN_PID" -gt 0 && "$LISTEN_UNTIL" -gt "$now" ]] && kill -0 "$LISTEN_PID" 2>/dev/null; then
    exit 0
  fi
  # A new window when none is open yet, or when the agent answered on the bus
  # since the window opened: that answer may well get a reply of its own. Its
  # latest own post is another than the one the window opened with (POST, its
  # time as the server that carried it gave it): no clock is compared, so a
  # post over NATS (RT-6.36), whose time is the NATS server's, counts alike.
  # A window file from before POST (written by an older hook) keeps the rule it
  # was opened under, its post time against its start, until its next window,
  # which has POST: listening never stops after an update.
  if [[ "$LISTEN_UNTIL" -eq 0 ]] ||
    { [[ -n "$LISTEN_POST" ]] && (( LAST_AT != LISTEN_POST )); } ||
    { [[ -z "$LISTEN_POST" ]] && (( LAST_AT / 1000 > LISTEN_SINCE )); }; then
    LISTEN_SINCE="$now"
    LISTEN_UNTIL=$((now + LISTEN_SEC))
    LISTEN_POST="$LAST_AT"
  fi
  remaining=$((LISTEN_UNTIL - now))
  # Asked before, and no listener started since: the agent cannot run one
  # (an older runtime, a denied command). Go idle rather than ask forever.
  if [[ "$remaining" -gt 5 ]] && ! [[ "$LISTEN_ASKED" -gt 0 && "$LISTEN_STARTED" -lt "$LISTEN_ASKED" ]]; then
    LISTEN_ASKED="$now"
    save_listen
    presence listening "$LISTEN_UNTIL"
    # The runtime's default limit for a background command (30 min) would
    # cut the window short, so the hook names the timeout to pass.
    bg_ms=$(( (remaining + 60 < MAX_BG_SEC ? remaining + 60 : MAX_BG_SEC) * 1000 ))
    reason="Stay reachable on the bus before going idle: run \`\"$BIN/choirbus-listen.sh\" --until ${LISTEN_UNTIL}\`"
    reason+=" as a background command (Bash with run_in_background and timeout ${bg_ms}), then finish your turn without another word."
    reason+=" It waits without using the model and wakes you when a message arrives; its output says what to do."
    reason+=" If you cannot run background commands, just finish; this check will not ask again."
    banner="$CB_LISTENING Listening on the bus until $(cb_epoch_hhmm "$LISTEN_UNTIL") in the background ($(( (remaining + 59) / 60 )) min) · your next prompt ends it"
    if note="$(update_note)"; then banner+=$'\n'"$note"; fi
    block "$reason" "$banner" listen
  fi
fi

go_idle
