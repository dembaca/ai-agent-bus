#!/usr/bin/env bash
# Clean up what sessions left on this host.
#
#   choirbus-sweep.sh            # dry run: list what would be removed
#   choirbus-sweep.sh --apply    # actually remove
#   choirbus-sweep.sh --apply --force   # include sessions that still look live
#
# Since ADR-032 no host registers or unregisters a Mattermost bot (the bridge owns every bot),
# so the sweep touches no Mattermost API and needs no token: a session file of an older release
# (its bot, and its token) is removed with its host state once its session is over; the bot
# itself is the operator's to remove in Mattermost. A file counts as abandoned only once its
# session process is gone; one an MCP server left on ending (CB_SERVER_ENDED, or mcp-*.env)
# waits CB_SESSION_KEEP_SEC (default 24 h), counted from that mark. --force includes them sooner.
#
# A session file exists for the whole run of a session, so it is NOT evidence
# that a session is over. Each file records CB_SESSION_PID, the supervising
# process; while that process is alive the session is in use and is skipped.
#
# Per-bot state files next to them (asks-, coord-, gate-, last-, listen-, presence-, turn-, update-<uid>.env,
# stats-<uid>.jsonl, permission-<uid>.log) hold no token and are not sessions. Last, the sweep removes
# those whose bot has no session file left and that were untouched for a day: a
# live session keeps writing them, and one whose token was exported by hand has
# no session file but would lose its crown lease if they went sooner.
#
# Since plan B piece 2b (RT-6.2 step 9) a session keys its kept state by its NATS
# name (25 lower-case base32 characters) instead of the bot id: any
# <kind>-<name>.env/.jsonl/.log/.lock, by that pattern, whatever the kind, so
# files that move to the name later need no change here (RT-6.1 step 7). A
# running MCP server names its key in its endpoint file (CB_STATE_KEY); the
# marker copied-<name>.env ties a name to its bots (CB_COPIED_FROM=<bot id>, one
# line per bot that used it). A name's files go when no running server names it,
# its marker names no bot with a session file or a running MCP server and none
# of them was touched for a day; without a marker nothing ties the name to a
# session, so they stay (--force includes them by the day rule). A name whose
# marker says a later start of its session took it over (CB_TAKEN_BY=<name>,
# RT-6.2 step 9) is tied to no bot: its files go by the day rule.
#
# A host process of a release before 0.106.0 (RT-6.18) may have left files on
# this machine, and does while its host has not updated: its session file
# records CB_BUS_HOST_PID, and the process keeps its files in <sid>.host.json,
# <sid>.host.log and hosted/<sid>/. No 0.106.0 session writes them any more.
# While such a process runs, its session is left alone (it ends with its
# watchdog and unregisters the bot itself); the files go only once the session
# file is gone: the readiness file at once, the log after a day, the state
# directory after an hour.
#
# Runs on the HOST: session files never enter a sandbox.
set -uo pipefail

here="${0%/*}"
[[ "$here" != "$0" ]] || here=.
BIN="$(cd -P "$here" && pwd -P)"
LIB="$BIN/choirbus-lib.sh"
# shellcheck source=choirbus-lib.sh
source "$LIB"
# Commands only from PATH entries no sandbox can write, and from / (arc42 §7.3).
cb_safe_path
cd /

APPLY=0
FORCE=0
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,47p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

# The folder this release writes: sections 2 to 4 clean it. The session files and the
# endpoint files of live servers are read in every state folder (cb_state_dirs, #356): a
# session of a release that writes the other folder is live too, and its bot no orphan.
# A state folder this user does not own (cb_state_ok) is neither read nor cleaned: a path that
# does not exist stands in for it.
STATE_DIR="$(cb_state_dir)" || { echo "sweep: the state folder is not this user's own directory: not cleaned" >&2
  STATE_DIR=/nonexistent/choirbus-state-refused; }
STATE_DIRS=()
while IFS= read -r d; do STATE_DIRS+=("$d"); done < <(cb_state_dirs)
# every_dir PATTERN: the matches of PATTERN in every state folder, into FOUND (nullglob on).
every_dir() {
  local d
  FOUND=()
  for d in "${STATE_DIRS[@]}"; do
    # shellcheck disable=SC2206  # PATTERN is a glob of ours, meant to expand
    FOUND+=("$d"/$1)
  done
}
removed=0
kept=0
skipped=0
ACTIVE_NAMES=()
KEEP_SEC="$(cb_keep_sec)"

note() { echo "$*" >&2; }

# field FILE KEY [OLD_KEY]: the new key first, else the old one (#169).
field() { cb_kv "$@"; }

# A session is live when its supervising process still exists. Only `kill -0`, no
# start-time check: a recycled pid keeps a gone session's files (bot-id and NATS
# name alike) while the foreign process runs, which is the safe direction.
is_live() {
  local pid="$1"
  [[ -n "$pid" && "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null
}

# Per-bot state, not a session: the uid in its name, never a token. The .env kinds
# are the MCP server's session_file.STATE_KINDS (#327) plus the channel record,
# the nonce and the older hooks' listen, turn and update files; the locks one
# sender per bot takes (session_file.lock_key: the reminders, the ask queue, the
# stats part). A counter move a kill interrupted leaves its claim on the source
# side, stats-<uid>.jsonl.moving-<pid> (RT-6.2 step 9): the bot's file too.
STATE_RE='^(askmode|asks|channel|coord|gate|last|listen|nonce|notice|presence|read|remind|stall|theft|threads|turn|unanswered|update)-[a-z0-9]{26}\.env$|^(asks|remind|stats)-[a-z0-9]{26}\.lock$|^stats-[a-z0-9]{26}\.jsonl(\.moving-[0-9]+)?$|^(permission|crown)-[a-z0-9]{26}\.log$'
# The MCP server's hook API endpoint (RT-6.17, endpoint-[sid-]<key>.env): no
# session and no token. A server removes its own at exit; one left by a crash
# names a port nobody listens on, and the hooks stay quiet. Section 3 removes
# those whose server is gone.
# `.env.tmp` too: a signal between the temp file and its `os.replace`
# leaves one, and nothing else would ever remove it (review of #34).
ENDPOINT_RE='^endpoint-(sid-)?[0-9a-f]{16}\.env(\.tmp)?$'
is_state_file() { [[ "$(basename "$1")" =~ $STATE_RE ]]; }
# Per-agent state keyed by the NATS name (RT-6.1 step 7, RT-6.2 step 9): any kind, by
# pattern (natsbus.NAME_HASH_LEN characters of lower-case base32, no prefix since #274),
# so the kinds that move to the name later are covered without a list. A file holding
# a bot's token or registration name is a session, whatever its name.
# A counter move a crash interrupted leaves <kind>-<name>.jsonl.moving-<pid> (RT-6.2 step 9):
# the name's file too.
NAME_STATE_RE='^[a-z]+-[a-z2-7]{25}\.(env|jsonl|log|lock)(\.moving-[0-9]+)?$'
# Whether a process holds the flock on $1 (macOS has no flock(1): perl's flock, the same
# BSD lock the MCP server takes). Without perl a lock file counts as held: kept. The probe
# takes a shared lock, never the exclusive one the server holds: a held exclusive lock
# refuses it, another probe does not, and a server that starts in the probe's instant
# tries again (session_file._flock, RT-6.2 step 9).
lock_held() {
  [[ -f "$1" && ! -L "$1" ]] || return 1
  command -v perl >/dev/null 2>&1 || return 0
  perl -e 'use Fcntl qw(:flock); open(my $f, "<", $ARGV[0]) or exit 1; exit(flock($f, LOCK_SH | LOCK_NB) ? 1 : 0)' "$1"
}
is_name_state_file() {
  [[ "$(basename "$1")" =~ $NAME_STATE_RE ]] || return 1
  ! grep -Eq '^(export )?(CB_MM_BOT_TOKEN|MM_BOT_TOKEN|MM_REG_BOT_NAME|MM_BOT_NAME)=' "$1" 2>/dev/null
}
not_a_session() {
  is_state_file "$1" || [[ "$(basename "$1")" =~ $ENDPOINT_RE ]] || is_name_state_file "$1"
}

# The registrar's username prefix (arc42 §7.1): this shell's own bot tells it,
# else the first session file that does, else the default "agent-".
PREFIX="$(cb_agent_prefix)"
if [[ -z "${MM_AGENT_PREFIX:-}" && -z "${MM_REG_BOT_NAME:-}" ]]; then
  shopt -s nullglob
  every_dir '*.env'
  for f in ${FOUND+"${FOUND[@]}"}; do
    not_a_session "$f" && continue
    [[ -n "$(field "$f" MM_AGENT_PREFIX)$(field "$f" MM_REG_BOT_NAME)" ]] || continue
    PREFIX="$(MM_AGENT_PREFIX="$(field "$f" MM_AGENT_PREFIX)" \
      CB_MM_BOT_USERNAME="$(field "$f" CB_MM_BOT_USERNAME MM_BOT_USERNAME)" \
      MM_REG_BOT_NAME="$(field "$f" MM_REG_BOT_NAME)" cb_agent_prefix)"
    break
  done
  shopt -u nullglob
fi

# --- 1. session files --------------------------------------------------------
# A corral start that died while taking a kept bot over left its claim: back
# under its name first, so it is seen below (RT-6.18 step 10).
[[ "$APPLY" -eq 0 ]] || cb_restore_claims "$STATE_DIR"
shopt -s nullglob
every_dir '*.env'
for f in ${FOUND+"${FOUND[@]}"}; do
  not_a_session "$f" && continue
  name="$(field "$f" MM_REG_BOT_NAME)"
  # Files from before MM_REG_BOT_NAME carry only the username.
  [[ -n "$name" ]] || { name="$(field "$f" CB_MM_BOT_USERNAME MM_BOT_USERNAME)"; name="${name#"$PREFIX"}"; }
  [[ -n "$name" ]] || { note "skip $(basename "$f") (no bot name)"; continue; }

  pid="$(field "$f" CB_SESSION_PID MM_SESSION_PID)"
  hpid="$(field "$f" CB_BUS_HOST_PID MM_BUS_HOST_PID)"
  # A server without a session id that ended marked its file and kept the bot
  # for the workspace's next server (RT-6.10): its harness (CB_SESSION_PID)
  # may live on, so only the grace period below counts.
  # So does a corral session's bot that postEnd kept for `claude --continue`
  # (RT-6.18 step 9).
  ended=0
  ended_at="$(field "$f" CB_SERVER_ENDED MM_SERVER_ENDED)"
  if [[ -n "$ended_at" ]]; then
    pid="" hpid="" ended=1
  fi
  if [[ "$FORCE" -eq 0 ]] && ! is_live "$pid" && is_live "$hpid"; then
    note "HOSTED  ${name} (its MCP server on the host, pid ${hpid}, still runs and ends with its watchdog) — leaving it alone"
    ACTIVE_NAMES+=("$name")
    skipped=$((skipped + 1))
    continue
  fi
  if [[ "$FORCE" -eq 0 ]] && is_live "$pid"; then
    note "ACTIVE  ${name} (pid ${pid} alive) — leaving it alone"
    ACTIVE_NAMES+=("$name")
    skipped=$((skipped + 1))
    continue
  fi
  if [[ "$FORCE" -eq 0 && -z "$pid" && "$ended" -eq 0 ]]; then
    # Written before this guard existed: cannot prove it is dead.
    note "UNKNOWN ${name} (no CB_SESSION_PID) — skipping; use --force to include"
    ACTIVE_NAMES+=("$name")
    skipped=$((skipped + 1))
    continue
  fi
  # A kept bot (an MCP-registered one, RT-6.10, or a corral session's,
  # RT-6.18 step 9) waits out the grace period: counted from its end mark,
  # else from the file's mtime, which the MCP server's exit touches.
  if [[ "$FORCE" -eq 0 && ( "$ended" -eq 1 || "$(basename "$f")" == mcp-* ) ]]; then
    if [[ "$ended_at" =~ ^[0-9]+$ ]]; then
      age=$(( $(date +%s) - ended_at ))
    else
      age=$(( $(date +%s) - $(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f") ))
    fi
    if (( age < KEEP_SEC )); then
      note "KEPT    ${name} (ended $((age / 3600)) h ago, kept for a restart until $((KEEP_SEC / 3600)) h) — use --force to include"
      ACTIVE_NAMES+=("$name")
      skipped=$((skipped + 1))
      continue
    fi
  fi

  # Since ADR-032 no host unregisters a bot: a bot of a session file from an older release is the
  # bridge's and the operator's to remove in Mattermost. The file, which may hold its token, goes.
  if [[ "$APPLY" -eq 0 ]]; then
    echo "would remove $(basename "$f")  (${name}: its session is over)"
    continue
  fi
  if rm -f "$f"; then
    d="$(dirname "$f")/hosted/$(basename "$f" .env)"
    if [[ -d "$d" && ! -L "$d" ]]; then rm -rf "$d"; fi
    note "removed $(basename "$f") (${name}: its session is over)"
    removed=$((removed + 1))
  else
    note "FAILED ${name}: could not remove $(basename "$f")"
    kept=$((kept + 1))
  fi
done
shopt -u nullglob

# --- 2. state files of bots without a session ---------------------------------
# Bots that still have a session file (live, or kept after a failed unregister)
# keep their state; so does this shell's own bot.
KEEP_UIDS=" ${CB_MM_BOT_USER_ID:-} "
shopt -s nullglob
every_dir '*.env'
for f in ${FOUND+"${FOUND[@]}"}; do
  not_a_session "$f" || KEEP_UIDS+="$(field "$f" CB_MM_BOT_USER_ID MM_BOT_USER_ID) "
done
# So do the bots of MCP servers that still run (their endpoint file, RT-6.17),
# and the NATS names they key their state by (CB_STATE_KEY, section 2b).
KEEP_NAMES=" "
every_dir 'endpoint-*.env'
for f in ${FOUND+"${FOUND[@]}"}; do
  [[ "$(basename "$f")" =~ $ENDPOINT_RE ]] || continue
  is_live "$(field "$f" CB_BUS_PID MM_BUS_PID)" || continue
  KEEP_UIDS+="$(field "$f" CB_MM_BOT_USER_ID MM_BOT_USER_ID) "
  KEEP_NAMES+="$(field "$f" CB_STATE_KEY) "
done
stale=0
for f in "$STATE_DIR"/*-*.env "$STATE_DIR"/*-*.lock "$STATE_DIR"/stats-*.jsonl "$STATE_DIR"/stats-*.jsonl.moving-* "$STATE_DIR"/permission-*.log "$STATE_DIR"/crown-*.log; do
  is_state_file "$f" || continue
  [[ "$f" == *.lock ]] && lock_held "$f" && continue   # a server still takes it
  uid="$(basename "$f")"; uid="${uid#*-}"; uid="${uid%%.*}"
  [[ "$KEEP_UIDS" == *" $uid "* ]] && continue
  [[ -n "$(find "$f" -mtime +0 2>/dev/null)" ]] || continue   # touched within a day
  stale=$((stale + 1))
  [[ "$APPLY" -eq 1 ]] && rm -f "$f"
done
shopt -u nullglob
if (( stale > 0 )); then
  if [[ "$APPLY" -eq 1 ]]; then
    note "removed ${stale} state file(s) of bots without a session"
  else
    echo "would remove ${stale} state file(s) of bots without a session"
  fi
fi

# --- 2b. state files keyed by a NATS name (RT-6.1 step 7, RT-6.2 step 9) ------
# A name is in use while a running MCP server keys its state by it (CB_STATE_KEY
# in its endpoint file), while its marker copied-<name>.env names a bot kept
# above, or while any of its files was touched within a day. Without a marker nothing ties
# the name to a session: its files stay, unless --force.
shopt -s nullglob
NAMES=" "
for f in "$STATE_DIR"/*-*.env "$STATE_DIR"/*-*.jsonl "$STATE_DIR"/*-*.log "$STATE_DIR"/*-*.lock \
         "$STATE_DIR"/*-*.jsonl.moving-*; do
  is_name_state_file "$f" || continue
  n="$(basename "$f")"; n="${n#*-}"; n="${n%%.*}"
  [[ "$NAMES" == *" $n "* ]] || NAMES+="$n "
done
named=0
untied=0
for n in $NAMES; do
  [[ "$KEEP_NAMES" == *" $n "* ]] && continue
  # A process that holds the name's lock (key-<name>.lock, RT-6.2 step 9) runs: its name
  # is in use, whatever its endpoint file says.
  lock_held "$STATE_DIR/key-$n.lock" && continue
  files=()
  for f in "$STATE_DIR"/*-"$n".env "$STATE_DIR"/*-"$n".jsonl "$STATE_DIR"/*-"$n".log "$STATE_DIR"/*-"$n".lock \
           "$STATE_DIR"/*-"$n".jsonl.moving-*; do
    is_name_state_file "$f" && files+=("$f")
  done
  (( ${#files[@]} )) || continue   # bash 3.2 with set -u: no empty "${files[@]}"
  marker="$STATE_DIR/copied-$n.env"
  if [[ -f "$marker" && ! -L "$marker" ]]; then
    tied=0
    taken=0
    while IFS='=' read -r k v; do
      [[ "$k" == CB_COPIED_FROM && "$v" =~ ^[a-z0-9]{26}$ && "$KEEP_UIDS" == *" $v "* ]] && tied=1
      [[ "$k" == CB_TAKEN_BY ]] && taken=1
    done <"$marker"
    # A name a later start of its session took over (CB_TAKEN_BY) is tied to no bot:
    # the day rule alone decides.
    [[ "$tied" -eq 1 && "$taken" -eq 0 ]] && continue
  elif [[ "$FORCE" -eq 0 ]]; then
    untied=$((untied + ${#files[@]}))
    continue
  fi
  fresh=0
  for f in "${files[@]}"; do
    [[ -n "$(find "$f" -mtime +0 2>/dev/null)" ]] || fresh=1   # touched within a day
  done
  [[ "$fresh" -eq 1 ]] && continue
  # A start may have written the marker since the check above.
  [[ -f "$marker" && -z "$(find "$marker" -mtime +0 2>/dev/null)" ]] && continue
  named=$((named + ${#files[@]}))
  [[ "$APPLY" -eq 1 ]] && rm -f "${files[@]}"
done
shopt -u nullglob
if (( named > 0 )); then
  if [[ "$APPLY" -eq 1 ]]; then
    note "removed ${named} state file(s) keyed by a NATS name no session uses"
  else
    echo "would remove ${named} state file(s) keyed by a NATS name no session uses"
  fi
fi
if (( untied > 0 )); then
  note "left ${untied} state file(s) keyed by a NATS name without copied-<name>.env (no session tied to them) — use --force to include those untouched for a day"
fi

# --- 3. endpoint files of servers that are gone ------------------------------
# A crashed MCP server leaves its endpoint file (RT-6.17). Removed once its
# CB_BUS_PID is no longer alive and the file is an hour old: a server starting
# right now may not have been seen alive yet.
gone=0
for f in "$STATE_DIR"/endpoint-*.env "$STATE_DIR"/endpoint-*.env.tmp; do
  [[ "$(basename "$f")" =~ $ENDPOINT_RE ]] || continue
  is_live "$(field "$f" CB_BUS_PID MM_BUS_PID)" && continue
  [[ -n "$(find "$f" -mmin +60 2>/dev/null)" ]] || continue
  gone=$((gone + 1))
  [[ "$APPLY" -eq 1 ]] && rm -f "$f"
done
if (( gone > 0 )); then
  if [[ "$APPLY" -eq 1 ]]; then
    note "removed ${gone} endpoint file(s) of MCP servers that are gone"
  else
    echo "would remove ${gone} endpoint file(s) of MCP servers that are gone"
  fi
fi

# --- 4. files of host processes a release before 0.106.0 ran (RT-6.18) --------
# No 0.106.0 session leaves these: a host process of an older release may have,
# and still does while its host has not updated. Removed as before, once its
# session file is gone.
hostfiles=0
shopt -s nullglob
for f in "$STATE_DIR"/*.host.json "$STATE_DIR"/*.host.log; do
  [[ -f "${f%.host.*}.env" ]] && continue
  [[ "$f" == *.json || -n "$(find "$f" -mmin +1440 2>/dev/null)" ]] || continue
  hostfiles=$((hostfiles + 1))
  [[ "$APPLY" -eq 1 ]] && rm -f "$f"
done
for d in "$STATE_DIR"/hosted/*; do
  [[ -d "$d" && ! -L "$d" ]] || continue
  [[ -f "$STATE_DIR/$(basename "$d").env" ]] && continue
  # A start is taking the kept bot over (RT-6.18 step 10): the directory is its.
  compgen -G "$STATE_DIR/.$(basename "$d").env.taken-*" >/dev/null && continue
  [[ -n "$(find "$d" -maxdepth 0 -mmin +60 2>/dev/null)" ]] || continue
  hostfiles=$((hostfiles + 1))
  [[ "$APPLY" -eq 1 ]] && rm -rf "$d"
done
shopt -u nullglob
if (( hostfiles > 0 )); then
  if [[ "$APPLY" -eq 1 ]]; then
    note "removed ${hostfiles} file(s) of host processes whose session ended"
  else
    echo "would remove ${hostfiles} file(s) of host processes whose session ended"
  fi
fi

if [[ "$APPLY" -eq 1 ]]; then
  note "sweep done: ${removed} removed, ${kept} failed, ${skipped} left alone as active"
else
  note "dry run — re-run with --apply to remove"
fi
