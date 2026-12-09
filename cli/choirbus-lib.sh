#!/usr/bin/env bash
# Shared helpers for choirbus-*.sh (source this file; do not exec).
# shellcheck shell=bash

# shellcheck source=choirbus-symbols.sh
# Pure bash: the hardened callers run it with no command from the workdir (dirname, cd).
source "${BASH_SOURCE[0]%/*}/choirbus-symbols.sh"

# --- environment names: CB_ only, an old MM_ name refused (#169) ---------------
# The reading rule of docs/env-names.md since 0.106.0, the twin of lookup() in
# mcp/.../config.py. cb_env NEW OLD [OLD2]: only NEW is read; empty counts as
# set (${VAR+set}), a value that is exactly ${NAME} (a manifest's unexpanded
# placeholder) counts as unset and is dropped. An old name set without NEW
# refuses: "<OLD> is no longer read since 0.106.0; set <NEW> instead" goes to
# CB_ENV_ERR (for a NEW in CB_ENV_UNREAD: "…, and nothing on a host replaces it:
# remove it") and the return is 2, since ignoring it would drop the setting
# without a word, for some a protection. Names that are set to different values
# refuse alike (CB_ENV_ERR names them, never a value). An old name beside an
# equal NEW logs once per process that it can go (not in a keyless sandbox:
# cb_env_keyless). A value in CB_ENV_INTERNAL is still read under its old name,
# quietly, and copied to NEW. Warnings go to stderr, or with CB_ENV_QUIET=1 (a
# hook that must stay quiet) to env-names.log in the state directory.
CB_ENV_ERR="" CB_ENV_WARNED=" "
# Values the bus writes for itself (config.INTERNAL in mcp/.../config.py, the
# same set; a test compares them): no person sets them, so an old name there
# (an older writer of the bus) is still read, without a word.
CB_ENV_INTERNAL=" CB_BUS_ENDPOINT CB_BUS_KEPT_SID CB_BUS_KEY CB_BUS_MCP_ENDPOINT CB_BUS_UNAVAILABLE
 CB_CHANNEL_PUSH CB_MM_BOT_TOKEN_FD CB_BUS_DEADLINE CB_BUS_UPLOAD CB_BUS_CLIENT CB_BUS_HOST_PID CB_BUS_HOST_START CB_BUS_PID CB_CLAUDE_SID
 CB_KEPT_CLAUDE_SID CB_KEPT_WORKDIR CB_SERVER_ENDED CB_SESSION_PID CB_BUS_HOOK_DISPATCH "
CB_ENV_INTERNAL="${CB_ENV_INTERNAL//$'\n'/ }"
# The old names an old corral host hook writes into a keyless sandbox (config.HOOK_WRITTEN,
# the same set, pinned since the hook is deleted; a test holds both to one list): only
# their refusal there says the hook wrote it.
CB_ENV_HOOK_WRITTEN=" MM_CHAT_URL MATTERMOST_URL MM_BOT_USERNAME MM_BOT_USER_ID MM_TEAM MM_TEAM_ID
 MM_CHANNEL MM_CHANNEL_ID MM_AGENT_KIND MM_STATS_CHANNEL MM_CHANNEL_PUSH MM_RESPONSIBLE_HUMAN
 MM_TRUSTED_HUMANS MM_TRUSTED_HUMAN_USER_IDS MM_PROJECT_CHANNEL MM_PROJECT_CHANNEL_ID "
CB_ENV_HOOK_WRITTEN="${CB_ENV_HOOK_WRITTEN//$'\n'/ }"
# New names nothing on a host reads any more (config.UNREAD, the same set; a test holds both
# to it): an old name of one set alone refuses with "remove it", not "set <NEW> instead".
CB_ENV_UNREAD=" CB_RELEASE_SIGNERS CB_RELEASE_URL "
# Settings renamed after 0.106.0 whose old name is still read until CB_ENV_GRACE_UNTIL, with a
# notice (config.GRACE and GRACE_UNTIL, the same; a test holds both to it). Empty since 0.114.0:
# the one grace release (#671) is over.
CB_ENV_GRACE=" "
CB_ENV_GRACE_UNTIL=0.114.0
# NEW=VERSION: the release from which the old name of NEW is refused, where that is not 0.106.0
# (config.REMOVED_SINCE, the same; a test holds both to it).
cb_env_removed_since=" CB_RECORD_SIGNERS=0.114.0 "
# cb_env_since NEW: the release that stopped reading the old names of NEW.
cb_env_since() {
  local m
  m="${cb_env_removed_since#* "$1"=}"
  [[ "$m" != "$cb_env_removed_since" ]] || { printf '%s' 0.106.0; return 0; }
  printf '%s' "${m%% *}"
}
# The state folder under ${XDG_STATE_HOME:-~/.local/state} (#356, session_file.STATE_DIR_NAMES
# and STATE_DIR_NAME, the same name): `choirbus` alone since 0.113.0; `mm-agent-bus`, written
# before 0.111.0, was read until 0.112.0.
cb_state_names="choirbus"
cb_state_name=choirbus
# cb_state_ok DIR: DIR is a real directory (not a link) of this user; its group may write it,
# since a `mkdir -p` under umask 002 makes it 0775 (session_file.written_dir_problem's rule).
cb_state_ok() {
  [[ -d "$1" && ! -L "$1" && -O "$1" ]]
}

# cb_state_mkdir DIR: make DIR (0700 where new) before a write into it; fails, so nothing is
# written, when DIR is the state folder this release writes and cb_state_ok refuses it. Every
# shell writer of the state folder calls it in place of a bare `mkdir -p`.
cb_state_mkdir() {
  (umask 077 && mkdir -p "$1") 2>/dev/null || return 1
  [[ "$1" != "${XDG_STATE_HOME:-$HOME/.local/state}/$cb_state_name" ]] || cb_state_ok "$1"
}
cb_env_warn() {
  local f
  if [[ "${CB_ENV_QUIET:-}" == 1 ]]; then
    f="${XDG_STATE_HOME:-$HOME/.local/state}/$cb_state_name"
    { cb_state_mkdir "$f" && printf '%s %s: %s\n' "$(date -u +%FT%TZ)" "${0##*/}" "$1" >>"$f/env-names.log"; } 2>/dev/null || true
  else
    printf 'mm-bus: %s\n' "$1" >&2
  fi
}
# A keyless sandbox: the host hook started the session's MCP server and wrote
# the settings here (config.keyless_sandbox). A hook of 0.103.0 to 0.105.0 writes
# both names, equal: no "can go" warning. One before 0.103.0 writes the old names
# only: refused like anywhere, and the reason says the host's hook wrote them.
cb_env_keyless() {
  local n
  for n in CB_BUS_MCP_ENDPOINT MM_BUS_MCP_ENDPOINT; do
    [[ -n "${!n+set}" && ! "${!n}" =~ ^\$\{[A-Za-z_][A-Za-z0-9_]*\}$ ]] && return 0
  done
  return 1
}
cb_env() {
  local new="$1" n v val="" from="" differ="" also="" x=0
  for n in "$@"; do
    [[ -n "${!n+set}" ]] || continue
    v="${!n}"
    if [[ "$v" =~ ^\$\{[A-Za-z_][A-Za-z0-9_]*\}$ ]]; then unset "$n"; continue; fi
    if [[ -z "$from" ]]; then
      from="$n" val="$v"
    elif [[ "$v" != "$val" ]]; then
      differ+=", ${n}"
    else
      also+=" ${n}"
    fi
  done
  [[ -n "$from" ]] || return 0
  if [[ -n "$differ" ]]; then
    CB_ENV_ERR+="${CB_ENV_ERR:+; }${from}${differ} are set to different values; set only ${new}"
    return 2
  fi
  if [[ "$from" == "$new" ]]; then
    [[ -n "$also" && "$CB_ENV_INTERNAL" != *" $new "* ]] && ! cb_env_keyless || return 0
    for n in $also; do
      [[ "$CB_ENV_WARNED" != *" $n "* ]] || continue
      CB_ENV_WARNED+="$n "
      if [[ "$CB_ENV_GRACE" == *" $new "* ]]; then
        cb_env_warn "${n} is read only until ${CB_ENV_GRACE_UNTIL} and holds the same value as ${new}: remove ${n}"
      else
        cb_env_warn "${n} is no longer read since $(cb_env_since "$new") and holds the same value as ${new}: remove ${n}"
      fi
    done
    return 0
  fi
  if [[ "$CB_ENV_GRACE" == *" $new "* ]]; then
    # Renamed after 0.106.0 (#671): the old name alone is still read, with a notice.
    if [[ "$CB_ENV_WARNED" != *" $from "* ]]; then
      CB_ENV_WARNED+="$from "
      cb_env_warn "${from} is read only until ${CB_ENV_GRACE_UNTIL}, which refuses it: set ${new} instead"
    fi
  elif [[ "$CB_ENV_INTERNAL" != *" $new "* ]]; then
    if [[ "$CB_ENV_UNREAD" == *" $new "* ]]; then
      CB_ENV_ERR+="${CB_ENV_ERR:+; }${from} is no longer read since $(cb_env_since "$new"), and nothing on a host replaces it: remove it"
    else
      CB_ENV_ERR+="${CB_ENV_ERR:+; }${from} is no longer read since $(cb_env_since "$new"); set ${new} instead"
    fi
    if [[ "$CB_ENV_HOOK_WRITTEN" == *" $from "* ]] && cb_env_keyless; then
      CB_ENV_ERR+=" (an old corral host hook wrote it here, from a release before 0.103.0: remove the mm-bus entries under preStart and postEnd in ~/.config/corral/config.yml)"
    fi
    return 2
  fi
  # A value the bus wrote under its old name only (an older writer): read as NEW.
  [[ "$(declare -p "$from" 2>/dev/null)" =~ ^declare\ -[a-zA-Z]*x ]] && x=1
  printf -v "$new" '%s' "$val"
  if [[ "$x" -eq 1 ]]; then export "${new?}"; fi
  return 0
}

# cb_env_set NEW OLD... VALUE: a value the bus sets for its children, exported
# under NEW only (#169, since 0.106.0 its children read nothing else); the old
# names go, so none inherited is left to disagree with it.
cb_env_set() {
  local n new="$1" val="${*: -1}"
  for n in "${@:2:$#-2}"; do unset "$n"; done
  printf -v "$new" '%s' "$val"
  export "${new?}"
}

# Every renamed setting but the internal ones the scripts do not read, new name first
# (docs/env-names.md; config.RENAMED, a test compares them).
CB_ENV_NAMES=(
  "CB_MM_CHAT_URL MM_CHAT_URL MATTERMOST_URL" "CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN"
  "CB_AGENT_KIND MM_AGENT_KIND" "CB_MM_BOT_USER_ID MM_BOT_USER_ID" "CB_MM_BOT_USERNAME MM_BOT_USERNAME"
  "CB_BUS_ENDPOINT MM_BUS_ENDPOINT" "CB_BUS_KEPT_SID MM_BUS_KEPT_SID" "CB_BUS_KEY MM_BUS_KEY"
  "CB_BUS_MCP_ENDPOINT MM_BUS_MCP_ENDPOINT" "CB_BUS_UNAVAILABLE MM_BUS_UNAVAILABLE"
  "CB_MM_CHANNEL MM_CHANNEL" "CB_MM_CHANNEL_ID MM_CHANNEL_ID" "CB_CHANNEL_PUSH MM_CHANNEL_PUSH"
  "CB_LEASE_SEC MM_LEASE_SEC" "CB_LISTEN_COORD_SEC MM_LISTEN_COORD_SEC" "CB_LISTEN_DIGEST_SEC MM_LISTEN_DIGEST_SEC"
  "CB_LISTEN_SEC MM_LISTEN_SEC" "CB_OWNER MM_OWNER" "CB_MM_PROJECT_CHANNEL MM_PROJECT_CHANNEL"
  "CB_MM_PROJECT_CHANNEL_ID MM_PROJECT_CHANNEL_ID" "CB_RESPONSIBLE_HUMAN MM_RESPONSIBLE_HUMAN"
  "CB_SESSION_KEEP_SEC MM_SESSION_KEEP_SEC" "CB_MM_STATS_CHANNEL MM_STATS_CHANNEL" "CB_MM_TEAM MM_TEAM"
  "CB_MM_TRUSTED_HUMAN_USER_IDS MM_TRUSTED_HUMAN_USER_IDS" "CB_TRUSTED_HUMANS MM_TRUSTED_HUMANS"
  "CB_WORKSPACE MM_WORKSPACE" "CB_RELEASE_SIGNERS MM_RELEASE_SIGNERS" "CB_RELEASE_URL MM_RELEASE_URL"
  "CB_AGENT_SESSION_FILE MM_AGENT_SESSION_FILE" "CB_BUS_DEADLINE MM_BUS_DEADLINE"
  "CB_BUS_HOST_DIR MM_BUS_HOST_DIR" "CB_BUS_MAX_TIME MM_BUS_MAX_TIME" "CB_BUS_UPLOAD MM_BUS_UPLOAD"
  "CB_LISTEN_POLL_SEC MM_LISTEN_POLL_SEC" "CB_MM_TEAM_ID MM_TEAM_ID" "CB_BUS_HOOK_DISPATCH MM_BUS_HOOK_DISPATCH" "CB_NATS_HOMES MM_NATS_HOMES"
  # Not read here, only checked: the MCP server's own settings. An old name of one
  # of them set alone refuses here too (since 0.106.0), so the session-start hook
  # says why instead of a host process that does not start.
  "CB_ACK_WAIT_SEC MM_ACK_WAIT_SEC" "CB_ASK_REMIND_SEC MM_ASK_REMIND_SEC" "CB_ASK_ROUTE MM_ASK_ROUTE"
  "CB_ASK_ROUTE_WAIT_MIN MM_ASK_ROUTE_WAIT_MIN" "CB_MM_BRIDGE_BOT MM_BRIDGE_BOT"
  "CB_CROWN_BEAT_SEC MM_CROWN_BEAT_SEC" "CB_CROWN_LEASE_SEC MM_CROWN_LEASE_SEC"
  "CB_HEARTBEAT_SEC MM_HEARTBEAT_SEC" "CB_LOGIN_CLIENT_ID MM_LOGIN_CLIENT_ID"
  "CB_LOGIN_ISSUER MM_LOGIN_ISSUER" "CB_LOGIN_NKEY MM_LOGIN_NKEY" "CB_NATS_CA_FILE MM_NATS_CA_FILE"
  "CB_NATS_MEMORY MM_NATS_MEMORY" "CB_NATS_URL MM_NATS_URL" "CB_MM_OWNER_USER_ID MM_OWNER_USER_ID"
  "CB_PROPS_PREFIX MM_PROPS_PREFIX" "CB_REMIND_MAX_SEC MM_REMIND_MAX_SEC" "CB_STALL_SEC MM_STALL_SEC"
  "CB_MM_TYPING_SEC MM_TYPING_SEC" "CB_RECORD_SIGNERS MM_REGISTRAR_KEYS"
)
# cb_env_all: cb_env for each of them; 2 when any refuses (CB_ENV_ERR says which).
cb_env_all() {
  local p rc=0
  for p in "${CB_ENV_NAMES[@]}"; do
    # shellcheck disable=SC2086 # the names of one setting, split on purpose
    cb_env $p || rc=2
  done
  # A quiet hook decides itself what to do, but the log says why.
  [[ "$rc" -eq 0 || "${CB_ENV_QUIET:-}" != 1 ]] || cb_env_warn "refused: ${CB_ENV_ERR}"
  return "$rc"
}

cb_chat_url() {
  local url="${CB_MM_CHAT_URL:-}"
  if [[ -z "$url" ]]; then
    echo "CB_MM_CHAT_URL is required" >&2
    return 2
  fi
  printf '%s' "${url%/}"
}

cb_register_url() {
  local chat reg
  chat="$(cb_chat_url)" || return $?
  reg="${MM_REGISTER_URL:-${chat}/register/v1/agents}"
  printf '%s' "${reg%/}"
}

cb_bot_token() {
  local tok="${CB_MM_BOT_TOKEN:-}"
  if [[ -z "$tok" ]]; then
    echo "CB_MM_BOT_TOKEN is required" >&2
    return 2
  fi
  printf '%s' "$tok"
}

# Credentials on an inherited fd (arc42 §7.3). The corral host hooks never put
# the bot token or the registration secret into any process environment or
# argv: on macOS a sandbox can read every same-user process's initial
# environment (KERN_PROCARGS2). They start a helper with CB_MM_BOT_TOKEN_FD=3 or
# MM_REG_SECRET_FD=3 and the value on that fd (cb_with_token, cb_with_secret);
# sourcing this file reads it into a shell variable that is not exported, so
# nothing this script starts sees it. Without the *_FD variables (an operator's
# shell: sweep, stats) the environment is used as before. An agent's shell has
# neither: its scripts ask the session's MCP server (cb_bus, RT-6.17).
cb_creds_from_fds() {
  local v fdv fd from_fd=0
  for v in CB_MM_BOT_TOKEN MM_REG_SECRET; do
    fdv="${v}_FD"
    fd="${!fdv:-}"
    # An older caller hands the token on MM_BOT_TOKEN_FD (#169).
    [[ "$v" != CB_MM_BOT_TOKEN || -n "${CB_MM_BOT_TOKEN_FD+set}" ]] || fd="${MM_BOT_TOKEN_FD:-}"
    [[ "$v" != CB_MM_BOT_TOKEN ]] || unset MM_BOT_TOKEN_FD
    [[ -n "$fd" ]] || continue
    unset "$fdv"
    from_fd=1
    [[ "$fd" =~ ^[3-9]$ ]] || continue
    # The fd's token replaces one the environment brought, under every name.
    [[ "$v" != CB_MM_BOT_TOKEN ]] || unset MM_BOT_TOKEN MATTERMOST_TOKEN
    IFS= read -r "${v?}" <&"$fd" || true
    eval "exec ${fd}<&-"
  done
  if [[ "$from_fd" -eq 1 ]]; then
    export -n CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN MM_REG_SECRET
    # shellcheck disable=SC2034  # read by the scripts that source this lib (choirbus-status.sh)
    CB_CREDS_FROM_FD=1
  fi
  return 0
}
cb_creds_from_fds
# The names, once: a script exits on names that differ; a hook that set
# CB_ENV_DEFER=1 before sourcing this file decides itself (CB_ENV_ERR).
if ! cb_env_all && [[ "${CB_ENV_DEFER:-}" != 1 ]]; then
  cb_env_warn "refused: ${CB_ENV_ERR}"
  exit 2
fi

# Run a command with the bot token / the registration secret on fd 3 only: the
# value goes through a pipe from the shell's builtin printf, never through an
# environment or an argv (arc42 §7.3). The caller must not export it.
#   cb_with_token "$BIN/choirbus-status.sh" offline
cb_with_token() { CB_MM_BOT_TOKEN_FD=3 MM_BOT_TOKEN_FD=3 "$@" 3< <(printf '%s\n' "${CB_MM_BOT_TOKEN:-}"); }
cb_with_secret() { MM_REG_SECRET_FD=3 "$@" 3< <(printf '%s\n' "${MM_REG_SECRET:-}"); }

# Unregister bot NAME as the corral host hooks do: with its own token first,
# which the registrar always accepts for it, then with the registration secret;
# the helper's output is dropped. On failure MM_UNREG_WHY says why, for a log:
# "token: <reason>; secret: <reason>", each the helper's stderr on one line,
# printable, cut to 160, with the token and the secret blanked.
# MM_UNREG_TOKEN_HTTP is the registrar's status for the token attempt ("" for
# none or no answer).
#   cb_unregister_bot "$NAME" || log "could not unregister ${NAME}: ${MM_UNREG_WHY}"
cb_unregister_bot() {
  local name="$1" tok="no token" sec="no secret"
  MM_UNREG_WHY="" MM_UNREG_TOKEN_HTTP=""
  if [[ -n "${CB_MM_BOT_TOKEN:-}" ]]; then
    cb_unregister_with cb_with_token "$name" && return 0
    tok="$MM_UNREG_WHY" MM_UNREG_TOKEN_HTTP="$MM_UNREG_HTTP"
  fi
  if [[ -n "${MM_REG_SECRET:-}" ]]; then
    cb_unregister_with cb_with_secret "$name" && return 0
    sec="$MM_UNREG_WHY"
  fi
  MM_UNREG_WHY="token: ${tok}; secret: ${sec}"
  return 1
}
# As cb_unregister_bot, for a bot whose MCP server may have unregistered it
# first (its exit work, RT-6.18 step 7): returns 0 unregistered, 2 gone already
# (cb_token_gone), 1 failed (MM_UNREG_WHY says why).
#   cb_unregister_or_gone "$NAME" || rc=$?
cb_unregister_or_gone() {
  cb_unregister_bot "$1" && return 0
  if cb_token_gone "$MM_UNREG_TOKEN_HTTP"; then return 2; fi
  return 1
}
# The bot of this shell's token is gone already (RT-6.1 step 7): the
# registrar refused that token (HTTP status $1: 401, or 404) and Mattermost
# does too (401 on /users/me). A registrar that fails (5xx) or does not answer,
# and any other answer of Mattermost, prove nothing. cb_api runs in a
# subshell, so MM_API_* stay as they were.
cb_token_gone() {
  [[ "$1" == 401 || "$1" == 404 ]] || return 1
  [[ -n "${CB_MM_BOT_TOKEN:-}" ]] || return 1
  [[ "$( (cb_api GET "/api/v4/users/me" >/dev/null 2>&1 || exit 0; printf '%s' "$CB_MM_API_STATUS") )" == 401 ]]
}
# One unregister through the helper; on failure MM_UNREG_WHY (as above) and
# MM_UNREG_HTTP, the status the helper reports ("" for none).
cb_unregister_with() {
  local out v
  MM_UNREG_WHY="" MM_UNREG_HTTP=""
  out="$("$1" "${BASH_SOURCE[0]%/*}/choirbus-unregister.sh" "$2" 2>&1 >/dev/null)" && return 0
  if [[ "$out" =~ ^unregister\ failed\ http=([0-9]{3}) ]]; then MM_UNREG_HTTP="${BASH_REMATCH[1]}"; fi
  for v in "${CB_MM_BOT_TOKEN:-}" "${MM_REG_SECRET:-}"; do
    [[ -z "$v" ]] || out="${out//"$v"/[hidden]}"
  done
  out="$(printf '%s' "$out" | tr '\n\t' '  ' | tr -cd '[:print:]' | cut -c1-160)" || out=""
  MM_UNREG_WHY="${out:-no reason given}"
  return 1
}

# What a corral sandbox can write (arc42 §7.1, §7.3): every corral home,
# ~/.claude (the homes share it), the session's workdir and corral's temporary
# directories. A path that is not absolute or has a . or .. component counts as
# one, too: what it names depends on where one stands and on the symlinks on the
# way. Compared without regard to case, as macOS volumes do. The corral hooks
# carry the same check inline (they source nothing before it).
cb_sandbox_can_write() {
  local p="$1/" r real nc=0 rc=1
  [[ "$1" == /* && "$p" != */../* && "$p" != */./* ]] || return 0
  shopt -q nocasematch && nc=1
  shopt -s nocasematch
  case "$p" in /tmp/corral-* | /private/tmp/corral-*) rc=0 ;; esac
  for r in "$HOME/.cache/corral" "$HOME/.claude" "${CORRAL_WORKDIR:-}" "${TMPDIR:-}"; do
    [[ "$rc" -eq 1 && -n "$r" ]] || continue
    [[ "$r" != "${TMPDIR:-}" || "$r" == *corral* ]] || continue
    real="$(cd -P "$r" 2>/dev/null && pwd -P)" || real="$r"
    if [[ "$p" == "${r%/}/"* || "$p" == "${real%/}/"* ]]; then rc=0; fi
  done
  [[ "$nc" -eq 1 ]] || shopt -u nocasematch
  return "$rc"
}

# Host scripts (installer, sweep) look commands up only in absolute PATH
# entries no sandbox can write, and work from /: started in a workdir, a `.` or
# relative entry would find the sandbox's curl (arc42 §7.3).
cb_safe_path() {
  local rest="${PATH:-}:" e out=""
  while [[ -n "$rest" ]]; do
    e="${rest%%:*}" rest="${rest#*:}"
    cb_sandbox_can_write "${e%/}" || out="${out:+$out:}$e"
  done
  PATH="${out:-/usr/bin:/bin:/usr/sbin:/sbin}"
  export PATH
}

# Print a regular file, at most $2 bytes (default 64 KiB), giving up after one
# second: for files a sandbox may have replaced with a FIFO or a device, which
# would block a host hook (arc42 §7.1).
cb_read_file() {
  local f="$1" max="${2:-65536}" pid w rc
  [[ -f "$f" ]] || return 1
  head -c "$max" <"$f" 2>/dev/null &
  pid=$!
  { sleep 1; kill "$pid"; } >/dev/null 2>&1 &
  w=$!
  wait "$pid" 2>/dev/null
  rc=$?
  kill "$w" 2>/dev/null && wait "$w" 2>/dev/null
  return "$rc"
}

# The state folder this release writes (cb_state_name). Fails, printing nothing, when it is
# there but not this user's own real directory (cb_state_ok): nothing is read or written in a
# folder someone else made first (#356, session_file.written_dir_problem).
cb_state_dir() {
  local d="${XDG_STATE_HOME:-$HOME/.local/state}/$cb_state_name"
  [[ ! -e "$d" && ! -L "$d" ]] || cb_state_ok "$d" || return 1
  printf '%s' "$d"
}

# Every state folder a reader trusts, one per line, newest name first (cb_state_names, #356):
# each a real directory (not a link) of this user. The one this release writes may be open to
# the group (a `mkdir -p` under umask 002 makes it 0775: session_file.written_dir_problem, the
# same rule); each other one must be closed to group and others (session_file.other_state_dirs).
# A mode that stat cannot tell fails closed. Where a file of another process may lie, a server
# of a release that writes the other folder included.
cb_state_dirs() {
  local n d m
  for n in $cb_state_names; do
    d="${XDG_STATE_HOME:-$HOME/.local/state}/$n"
    [[ -d "$d" && ! -L "$d" && -O "$d" ]] || continue
    if [[ "$n" != "$cb_state_name" ]]; then
      m="$(stat -c %a "$d" 2>/dev/null || stat -f %Lp "$d" 2>/dev/null)" || continue
      [[ "$m" =~ ^[0-7]+$ ]] && (( (8#$m & 8#022) == 0 )) || continue
    fi
    printf '%s\n' "$d"
  done
}

# cb_state_pick NAME: the file NAME of another process in the state folders (cb_state_dirs),
# the newest by mtime in whole seconds where several hold it, a tie going to the newer folder
# name (#356; busFile in the OpenCode and pi plugins keeps the same rule); fails without one.
cb_state_pick() {
  local d f t best="" at=-1
  while IFS= read -r d; do
    f="$d/$1"
    [[ -f "$f" ]] || continue
    t="$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f" 2>/dev/null)" || continue
    [[ "$t" =~ ^[0-9]+$ ]] || continue
    if (( t > at )); then best="$f" at="$t"; fi
  done < <(cb_state_dirs)
  [[ -n "$best" ]] || return 1
  printf '%s' "$best"
}

# The session file of THIS session: CB_AGENT_SESSION_FILE when set, else one
# named after the bot. There is deliberately no shared default — a single
# host-wide file let one session overwrite another's, and a later `stop` then
# removed whichever bot happened to be in it. Without either variable there is
# no session to name, and that is an error, never a guess.
#
# Lives under the state dir rather than /tmp: a corral sandbox has no /tmp but a
# writable $HOME, and CORRAL_SESSION_ID is only visible to host hooks — the bot
# name is the one key every side knows.
cb_session_file() {
  local f="${CB_AGENT_SESSION_FILE:-}"
  if [[ -z "$f" ]]; then
    if [[ -z "${MM_REG_BOT_NAME:-}" ]]; then
      echo "no session: set CB_AGENT_SESSION_FILE or MM_REG_BOT_NAME" >&2
      return 1
    fi
    f="$(cb_state_dir)" || { echo "no session: the state folder is not this user's own directory" >&2; return 1; }
    f="$f/session-${MM_REG_BOT_NAME}.env"
  fi
  if [[ "$f" == ~* ]]; then
    f="${f/#\~/$HOME}"
  fi
  printf '%s' "$f"
}

cb_team() {
  printf '%s' "${CB_MM_TEAM:-agents}"
}

cb_channel() {
  printf '%s' "${CB_MM_CHANNEL:-agents}"
}

# CB_MM_PROJECT_CHANNEL as a list (ADR-002, RT-6.22), one name per line: the
# comma-separated entries without blanks or a leading ~, empty and repeated
# ones dropped, as client.channel_list reads them. The first is the home, the
# others are guest channels. Splits on ASCII only, so any locale (CI's C too)
# reads the same names.
cb_project_channels() {
  local raw="${CB_MM_PROJECT_CHANNEL:-}" entry seen=","
  local -a parts=()
  [[ -n "$raw" ]] || return 0
  IFS=, read -r -a parts <<<"$raw"
  for entry in "${parts[@]+"${parts[@]}"}"; do
    entry="${entry//[[:space:]]/}"
    entry="${entry#\~}"
    [[ -n "$entry" && "$seen" != *",${entry},"* ]] || continue
    seen+="${entry},"
    printf '%s\n' "$entry"
  done
}

# The agent's home (ADR-002): the first CB_MM_PROJECT_CHANNEL entry, else CB_MM_CHANNEL.
cb_home_channel() {
  local first
  first="$(cb_project_channels | head -n 1)"
  printf '%s' "${first:-$(cb_channel)}"
}

# curl with "Authorization: Bearer <token>" read from stdin (-H @-), never in
# its argv, where `ps` shows it to every user of the machine. The other
# arguments are curl's; a body goes in them (-d), stdin is the header's.
#   cb_curl_auth "$tok" -fsS "$url"
cb_curl_auth() {
  local tok="$1"
  shift
  printf 'Authorization: Bearer %s\n' "$tok" | curl -H @- "$@"
}


# Mattermost API v4 call with the bot token.
# Sets CB_MM_API_STATUS and CB_MM_API_BODY instead of failing, so a caller can tell
# "404 = does not exist" from a real error. Returns non-zero only when the
# request could not be made at all.
#   cb_api GET /api/v4/teams/name/bgl
#   [[ "$CB_MM_API_STATUS" == 200 ]] || ...
cb_api() {
  local method="$1" path="$2" payload="${3:-}"
  local chat tok resp
  chat="$(cb_chat_url)" || return $?
  tok="$(cb_bot_token)" || return $?
  # Status is appended on its own line rather than written to a temp file:
  # no writable TMPDIR is needed, which matters inside a sandbox.
  local args=(-sS -w $'\n%{http_code}' -X "$method")
  if [[ -n "$payload" ]]; then
    args+=(-H "Content-Type: application/json" -d "$payload")
  fi
  resp="$(cb_curl_auth "$tok" "${args[@]}" "${chat}${path}" || true)"
  CB_MM_API_STATUS="${resp##*$'\n'}"
  CB_MM_API_BODY="${resp%$'\n'*}"
  [[ "$CB_MM_API_STATUS" =~ ^[0-9]{3}$ ]] || return 1
}

# Print the id of the work channel: the argument (an id or a channel name in
# CB_MM_TEAM) when given, else the home (the first CB_MM_PROJECT_CHANNEL entry,
# RT-6.22), else the default channel.
# Prefers resolved ids from the environment and asks the API only for names.
# One home (ADR-002, #258): CB_MM_PROJECT_CHANNEL_ID counts only while it is the
# home's. With a home name set it is checked by one read; an id whose channel
# has another name is passed over for the name (said on stderr). Fail-open: a
# read that does not go through keeps the id.
# shellcheck disable=SC2120  # the argument comes from other scripts (stats)
cb_work_channel_id() {
  local arg="${1:-}" id="" name="" team_id home seen
  if [[ -n "$arg" ]]; then
    # Mattermost ids are 26 lowercase alphanumerics; anything else is a name.
    if [[ "$arg" =~ ^[a-z0-9]{26}$ ]]; then id="$arg"; else name="$arg"; fi
  elif [[ -n "${CB_MM_PROJECT_CHANNEL_ID:-}" ]]; then
    id="$CB_MM_PROJECT_CHANNEL_ID"
    home="$(cb_project_channels | head -n 1 | tr '[:upper:]' '[:lower:]')"
    if [[ -n "$home" && "$id" =~ ^[a-z0-9]{26}$ ]] \
        && cb_api GET "/api/v4/channels/${id}" 2>/dev/null && [[ "$CB_MM_API_STATUS" == 200 ]]; then
      seen="$(jq -r '.name // empty' <<<"$CB_MM_API_BODY" 2>/dev/null || true)"
      if [[ -n "$seen" && "$seen" != "$home" ]]; then
        echo "CB_MM_PROJECT_CHANNEL_ID is ~${seen}, not ~${home}: the home is resolved by its name" >&2
        id="" name="$home"
      fi
    fi
  elif [[ -n "$(cb_project_channels)" ]]; then
    name="$(cb_home_channel)"
  elif [[ -n "${CB_MM_CHANNEL_ID:-}" ]]; then
    id="$CB_MM_CHANNEL_ID"
  else
    name="$(cb_channel)"
  fi
  if [[ -n "$id" ]]; then
    printf '%s' "$id"
    return 0
  fi

  team_id="${CB_MM_TEAM_ID:-}"
  if [[ -z "$team_id" ]]; then
    cb_api GET "/api/v4/teams/name/$(cb_team)" || return 1
    if [[ "$CB_MM_API_STATUS" != "200" ]]; then
      echo "could not resolve team '$(cb_team)': HTTP ${CB_MM_API_STATUS}" >&2
      return 1
    fi
    team_id="$(jq -r '.id' <<<"$CB_MM_API_BODY")"
  fi
  cb_api GET "/api/v4/teams/${team_id}/channels/name/${name}" || return 1
  if [[ "$CB_MM_API_STATUS" != "200" ]]; then
    echo "could not resolve channel '${name}': HTTP ${CB_MM_API_STATUS}" >&2
    return 1
  fi
  jq -r '.id' <<<"$CB_MM_API_BODY"
}

# The registrar's bot username prefix (its BOT_USERNAME_PREFIX, arc42 §7.1):
# MM_AGENT_PREFIX when set, else CB_MM_BOT_USERNAME minus the name it was registered
# with (MM_REG_BOT_NAME), else "agent-". Must match agent_prefix() in
# mcp/.../session_file.py.
cb_agent_prefix() {
  local user="${CB_MM_BOT_USERNAME:-}" name="${MM_REG_BOT_NAME:-}"
  if [[ -n "${MM_AGENT_PREFIX:-}" ]]; then
    printf '%s' "$MM_AGENT_PREFIX"
  elif [[ -n "$name" && "$user" == *"$name" && ${#user} -gt ${#name} ]]; then
    printf '%s' "${user%"$name"}"
  else
    printf 'agent-'
  fi
}

# cb_kv FILE KEY...: the value of the last line KEY=value of any of the KEYs
# (the spellings of one key); nothing when it has none, or is no regular file.
# FILE - is stdin. A file the bus wrote: the last line wins whichever spelling
# it has, so a downgraded writer's later old key counts, and keys that differ
# never refuse (#169; config.value in mcp/.../config.py reads alike).
cb_kv() {
  local f="$1" text k line got=""
  shift
  if [[ "$f" == - ]]; then
    text="$(cat)"
  else
    [[ -f "$f" ]] || return 0
    text="$(<"$f")" || return 0
  fi
  while IFS= read -r line; do
    for k in "$@"; do
      [[ "$line" == "$k="* ]] && { got="${line#*=}"; break; }
    done
  done <<<"$text"
  printf '%s' "$got"
}

# Load whitelisted KEY=VALUE lines from a session file into the environment.
# A key is read under its new name or its old one, the last line of either
# spelling winning as in cb_kv (#169: the file may come from either version, a
# file the bus wrote), and exported under its new name only.
cb_load_env_file() {
  local f="$1" line key val new old
  [[ -f "$f" ]] || return 1
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^# || -z "$line" ]] && continue
    key="${line%%=*}" val="${line#*=}"
    case "$key" in
      CB_MM_CHAT_URL|CB_MM_BOT_USERNAME|CB_MM_BOT_USER_ID|CB_MM_BOT_TOKEN|CB_MM_TEAM|CB_MM_CHANNEL|CB_MM_PROJECT_CHANNEL)
        new="$key" old="MM_${key#CB_MM_}" ;;
      MM_CHAT_URL|MATTERMOST_URL) new=CB_MM_CHAT_URL old=MM_CHAT_URL ;;
      MM_BOT_TOKEN|MATTERMOST_TOKEN) new=CB_MM_BOT_TOKEN old=MM_BOT_TOKEN ;;
      MM_BOT_USERNAME|MM_BOT_USER_ID|MM_TEAM|MM_CHANNEL|MM_PROJECT_CHANNEL) new="CB_${key}" old="$key" ;;
      MM_REG_BOT_NAME|MM_AGENT_PREFIX|MM_BOT_ATTESTATION)
        export "$key=$val"; continue ;;
      *) continue ;;
    esac
    case "$new" in
      CB_MM_CHAT_URL) cb_env_set "$new" "$old" MATTERMOST_URL "$val" ;;
      CB_MM_BOT_TOKEN) cb_env_set "$new" "$old" MATTERMOST_TOKEN "$val" ;;
      *) cb_env_set "$new" "$old" "$val" ;;
    esac
  done <"$f"
}

cb_load_session_file() {
  local f
  f="$(cb_session_file)" || return 1
  cb_load_env_file "$f"
}

# The endpoint file of this session's MCP server (RT-6.17 step 2,
# mcp/.../session_file.py keyed_path and workspace(); the keys must match):
#   1. CLAUDE_CODE_SESSION_ID set (Claude Code: server, hooks and every command
#      the agent starts have it): endpoint-sid-<sha1(id)>.env, no fallback — a
#      workspace-keyed file may belong to another session (RT-6.10).
#   2. Else the workspace from CLAUDE_PROJECT_DIR, CURSOR_PROJECT_DIR or
#      CB_WORKSPACE, the first one set, resolved: endpoint-<sha1(dir)>.env of
#      exactly that directory, no walk.
#   3. Else walk up from the real path of $PWD (OpenCode's and Cursor's shells
#      start in the workspace, the agent may cd deeper) and take the closest,
#      but never above the nearest git top (a directory with a .git directory
#      or file: a checkout or worktree): a repository nested in another
#      workspace, or a worktree under a checkout, is its own workspace.
# A workspace named by a variable is taken exactly. The walk can still reach an
# outer workspace's server from a directory that is in no repository of its
# own below it (RT-6.17 step 2). The file is the hook API's endpoint file.
# A workspace's file is this shell's only when the session it serves (CB_TIE,
# #469) is the workspace or this shell's own OpenCode or pi session
# (cb_bus_tie_ok): another session in the same checkout is refused, never
# spoken for. --any-tie skips that check, for cb_bus_explain's reason only.
cb_bus_file() {
  local prefix=endpoint dir key f sid v any=""
  [[ "${1:-}" == --any-tie ]] && any=1
  sid="${CLAUDE_CODE_SESSION_ID:-}"
  sid="${sid//[[:space:]]/}"
  # In every state folder, the newest file where several hold it (cb_state_pick, #356).
  if [[ -n "$sid" ]]; then
    key="$(printf '%s' "$sid" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16)"
    [[ -n "$key" ]] || return 1
    f="$(cb_state_pick "${prefix}-sid-${key}.env")" || return 1
    printf '%s' "$f"
    return 0
  fi
  for v in CLAUDE_PROJECT_DIR CURSOR_PROJECT_DIR CB_WORKSPACE; do
    [[ -n "${!v:-}" ]] || continue
    dir="$(cd "${!v}" 2>/dev/null && pwd -P)" || return 1
    key="$(printf '%s' "$dir" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16)"
    [[ -n "$key" ]] || return 1
    f="$(cb_state_pick "${prefix}-${key}.env")" || return 1
    [[ -n "$any" ]] || cb_bus_tie_ok "$f" || return 1
    printf '%s' "$f"
    return 0
  done
  dir="$(pwd -P 2>/dev/null)" || return 1
  while :; do
    key="$(printf '%s' "$dir" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16)"
    if [[ -n "$key" ]] && f="$(cb_state_pick "${prefix}-${key}.env")"; then
      [[ -n "$any" ]] || cb_bus_tie_ok "$f" || return 1
      printf '%s' "$f"
      return 0
    fi
    [[ "$dir" == "/" || -e "$dir/.git" ]] && return 1
    dir="$(dirname "$dir")"
  done
}

# This shell's harness session as the server writes it (CB_TIE,
# session_file.session_tie and tie): `opencode:` or `pi:` and the first 16 hex
# of sha1 of OPENCODE_SESSION_ID or PI_SESSION_ID, the first one set; empty
# without one. CLAUDE_CODE_SESSION_ID needs none: it keys its own file.
cb_shell_tie() {
  local pair var v
  for pair in opencode:OPENCODE_SESSION_ID pi:PI_SESSION_ID; do
    var="${pair#*:}"
    v="${!var:-}"
    v="${v//[[:space:]]/}"
    [[ -n "$v" ]] || continue
    printf '%s:%s' "${pair%%:*}" "$(printf '%s' "$v" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16)"
    return 0
  done
}

# Whether the workspace-keyed endpoint file $1 is this shell's (#469, RT-6.17
# step 2): its server serves the workspace (`workspace:`), or names no session
# (a server before 0.108.0), or the session it serves is this shell's own. A
# server of a harness session (`claude:`, `opencode:`, `pi:`) another shell in
# the same checkout found refuses it: that shell would speak as another agent.
cb_bus_tie_ok() {
  local tie
  tie="$(cb_kv "$1" CB_TIE)"
  case "$tie" in
    "" | workspace:*) return 0 ;;
  esac
  [[ "$tie" == "$(cb_shell_tie)" ]]
}

# cb_remote_login <line>: the text for the model when a bus login waits in a Claude Code cloud
# session (#670, RT-6.34 step 4): there the person sees only the agent's replies, never a
# hook's systemMessage, so the model is handed the line to show. Prints nothing (status 1)
# outside a cloud session (CLAUDE_CODE_REMOTE=true) or without a line: there the person
# sees the line itself and the model never gets it (#622).
cb_remote_login() {
  [[ "${CLAUDE_CODE_REMOTE:-}" == true && -n "${1:-}" ]] || return 1
  printf '%s\n%s' "Your human's bus login waits. In this cloud session they see only your replies, not this hook's line: show them the line below in your reply, as it is, and never on the bus (no post, file or tool argument carries it)." "$1"
}

# cb_background_report: the counts of the background work a Stop or SubagentStop input lists
# (Claude Code's background_tasks, #664, RT-6.6 step 14), posted to this session's server as
# {"subagents":n,"jobs":m}: a task of type subagent counts as a subagent, any other (shell,
# monitor, workflow, …) as a job, one that says it ended not at all, each count at most 99.
# Numbers only: no description, command or prompt leaves the hook. Nothing without jq, without
# the list (its registry not reachable), or with input jq cannot read. Never fails.
cb_background_report() {
  command -v jq >/dev/null 2>&1 || return 0
  local body
  body="$(jq -c 'if (.background_tasks | type) == "array" then
      [.background_tasks[] | objects
        | select((.status // "running" | tostring | ascii_downcase)
                 | test("^(completed|done|failed|killed|stopped|cancelled|canceled|error)$") | not)] as $t
      | {subagents: ([$t[] | select(.type == "subagent")] | length | if . > 99 then 99 else . end),
         jobs: ([$t[] | select(.type != "subagent")] | length | if . > 99 then 99 else . end)}
    else empty end' <<<"${CB_HOOK_INPUT:-}" 2>/dev/null)" || return 0
  [[ -n "$body" ]] || return 0
  # Informative only: 1 s of its own (not CB_BUS_MAX_TIME's 3 s), so a slow server never
  # holds a turn's end for it; CB_BUS_DEADLINE still bounds it.
  CB_BUS_MAX_TIME=1 cb_bus POST /v1/background "$body" >/dev/null 2>&1 || true
  return 0
}

# For hooks: read the hook's JSON input once into CB_HOOK_INPUT and take the
# session id from it when the environment has none, so the endpoint lookup
# (cb_bus_file) keys on this session even then.
cb_read_hook_input() {
  CB_HOOK_INPUT="$(cat 2>/dev/null || true)"
  if [[ -z "${CLAUDE_CODE_SESSION_ID:-}" ]] && command -v jq >/dev/null 2>&1; then
    local sid
    sid="$(jq -r '.session_id // empty' <<<"$CB_HOOK_INPUT" 2>/dev/null || true)"
    [[ -n "$sid" ]] && export CLAUDE_CODE_SESSION_ID="$sid"
  fi
  return 0
}

# The MCP server's hook API (RT-6.17, mcp/.../hookapi.py): the turn hooks and
# the scripts an agent runs (listen, post, poll, status) ask it instead of
# Mattermost and hold no token.
#   cb_bus GET /v1/me                       → CB_BUS_STATUS, CB_BUS_BODY
#   cb_bus POST /v1/presence '{"state":"idle"}'
#   CB_BUS_UPLOAD=chart.png cb_bus POST '/v1/files?name=chart.png'   # the file as the body
# Endpoint and key come from the file the server writes (cb_bus_file), read on
# every call: a restarted server has a new port and key. Only without that file,
# or with one that names neither, from CB_BUS_ENDPOINT / CB_BUS_KEY: since the
# plan B cutover only an old corral host hook sets them, and they name a dead
# endpoint (#610, RT-6.17). CB_BUS_FROM says which (the file, env, or empty:
# none found). The key goes to curl on stdin, never in its
# argv. Succeeds only on HTTP 200; no endpoint, no server or a timeout fail,
# and a hook fails open. Each call takes at most CB_BUS_MAX_TIME (whole
# seconds, default 3), and none runs past CB_BUS_DEADLINE (epoch seconds)
# when a hook set one for its whole run.
cb_bus() {
  local method="$1" path="$2" payload="${3:-}" ep="" key="" f k v resp oep="" okey="" sid
  CB_BUS_STATUS="" CB_BUS_BODY="" CB_BUS_FROM="" cb_bus_session_refused=""
  # The session's file first (#610): it names the server that runs now.
  if f="$(cb_bus_file)"; then
    CB_BUS_FROM="$f"
    # A file there but not readable: something is wrong with it, so no fallback to the
    # environment (as busTarget in the plugins); the call finds no server.
    [[ -r "$f" ]] || return 1
    while IFS='=' read -r k v; do
      # The new keys first, the old ones from a server before 0.103.0 (#169).
      case "$k" in
        CB_BUS_ENDPOINT) ep="$v" ;; CB_BUS_KEY) key="$v" ;;
        MM_BUS_ENDPOINT) oep="$v" ;; MM_BUS_KEY) okey="$v" ;;
      esac
    done <"$f"
    ep="${ep:-$oep}" key="${key:-$okey}"
  fi
  if [[ -z "$ep" || -z "$key" ]]; then
    [[ -n "${CB_BUS_ENDPOINT:-}" && -n "${CB_BUS_KEY:-}" ]] || return 1
    ep="$CB_BUS_ENDPOINT" key="$CB_BUS_KEY" CB_BUS_FROM=env
  fi
  local max="${CB_BUS_MAX_TIME:-3}" left
  [[ "$max" =~ ^[1-9][0-9]*$ ]] || max=3
  if [[ "${CB_BUS_DEADLINE:-}" =~ ^[0-9]+$ ]]; then
    left=$((CB_BUS_DEADLINE - $(date +%s)))
    (( left > 0 )) || return 1
    (( left < max )) && max="$left"
  fi
  local args=(-sS --max-time "$max" -w $'\n%{http_code}' -X "$method")
  # The OpenCode session this shell is of, when it has one: a server that serves an
  # OpenCode session refuses a call that names none or another (#469, RT-6.18 step 6).
  sid="${OPENCODE_SESSION_ID:-}"
  sid="${sid//[[:space:]]/}"
  [[ "$sid" =~ ^[A-Za-z0-9_.-]{1,128}$ ]] && args+=(-H "X-Bus-Client-Session: $sid")
  if [[ -n "${CB_BUS_UPLOAD:-}" ]]; then
    # A file's bytes as the body (POST /v1/files, RT-6.33): curl reads it here,
    # in the sandbox, with the agent's own rights; the server opens no path.
    args+=(-H "Content-Type: application/octet-stream" -H "Expect:" --data-binary "@${CB_BUS_UPLOAD}")
  elif [[ -n "$payload" ]]; then
    args+=(-H "Content-Type: application/json" --data-raw "$payload")
  fi
  resp="$(cb_curl_auth "$key" "${args[@]}" "${ep%/}${path}" 2>/dev/null)" || return 1
  CB_BUS_STATUS="${resp##*$'\n'}"
  CB_BUS_BODY="${resp%$'\n'*}"
  # Refused as another session's caller (#469): no server of this session answered,
  # which every script reports as such (exit 3), not as a refused request.
  if [[ "$CB_BUS_STATUS" == 403 && "$(jq -r '.client_session // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)" == refused ]]; then
    cb_bus_session_refused=1 CB_BUS_STATUS=""
    return 1
  fi
  [[ "$CB_BUS_STATUS" == 200 ]]
}

# Why the last cb_bus call failed, for a person or agent reading stderr. The
# scripts an agent runs by hand have no other way onto the bus: no token.
cb_bus_explain() {
  local how="start the MCP server of this session: Claude Code, Cursor and OpenCode start it from their MCP config (adapters/, arc42 §7.2); the shell finds it by the session id, CLAUDE_PROJECT_DIR / CURSOR_PROJECT_DIR / CB_WORKSPACE, else from the workspace directory (RT-6.17)"
  local other
  if [[ -n "${cb_bus_session_refused:-}" ]]; then
    echo "mm-bus: this MCP server serves an OpenCode session this shell does not name (OPENCODE_SESSION_ID unset here, or another); use the bus tools of your session (RT-6.17)" >&2
  elif [[ -z "${CB_BUS_FROM:-}" ]] && other="$(cb_bus_file --any-tie 2>/dev/null)"; then
    # #469: the workspace's server serves another session (cb_bus_tie_ok).
    echo "mm-bus: this workspace's MCP server belongs to another session ($(cb_kv "$other" CB_TIE | cut -d: -f1)); use the bus tools of your session (RT-6.17)" >&2
  elif [[ -z "${CB_BUS_FROM:-}" ]]; then
    echo "mm-bus: no MCP server of this session found — ${how}" >&2
  elif [[ -z "${CB_BUS_STATUS:-}" || "${CB_BUS_STATUS}" == 000 ]]; then
    echo "mm-bus: the MCP server of this session does not answer (${CB_BUS_FROM}) — ${how}" >&2
  elif [[ "$CB_BUS_STATUS" == 401 ]]; then
    echo "mm-bus: the MCP server refused the key (${CB_BUS_FROM}): a stale file or another server — restart the MCP server of this session" >&2
  elif [[ "$CB_BUS_STATUS" == 503 ]]; then
    # The server says why when it knows (no_bot, plan B piece 14c-2b), else the old advice.
    local why
    why="$(jq -r '.no_bot // empty | strings' <<<"${CB_BUS_BODY:-}" 2>/dev/null)" || why=""
    if [[ -n "$why" ]]; then
      echo "mm-bus: no bus session: ${why}" >&2
    else
      echo "mm-bus: no bot yet: register with the MCP tool session_start first" >&2
    fi
  else
    echo "mm-bus: the MCP server answered HTTP ${CB_BUS_STATUS}: $(jq -r '.error // empty' <<<"${CB_BUS_BODY:-}" 2>/dev/null)" >&2
  fi
}

# A keyless corral session (RT-6.18): the MCP server runs on the host, the
# sandbox has its endpoints and no token. The server's state files are not
# here; what the hooks need of them comes through the hook API.
cb_bus_keyless() {
  [[ -n "${CB_BUS_MCP_ENDPOINT:-}" ]]
}

# This session's bot id without asking anyone: CB_MM_BOT_USER_ID from the
# environment, else the one the MCP server put into its endpoint file. For the
# local steps that must not wait on the server (the prompt hook stopping the
# listener and clearing the turn state, RT-6.17 error handling). Exports it.
cb_bus_uid() {
  local uid="${CB_MM_BOT_USER_ID:-}" f
  if ! [[ "$uid" =~ ^[a-z0-9]{26}$ ]]; then
    f="$(cb_bus_file)" || return 1
    uid="$(cb_kv "$f" CB_MM_BOT_USER_ID MM_BOT_USER_ID)"
    [[ "$uid" =~ ^[a-z0-9]{26}$ ]] || return 1
  fi
  cb_env_set CB_MM_BOT_USER_ID MM_BOT_USER_ID "$uid"
}

# Who this session's bot is, from the hook API: exports CB_MM_BOT_USER_ID and
# CB_MM_BOT_USERNAME (the per-bot state files key on them), sets cb_bus_me_id (the
# session's own id: the bot id, or the NATS name of a session without a bot),
# CB_BUS_PROJECT (1 in a project channel), CB_CROWN_UNTIL (epoch, 0 without the
# crown) and CB_BUS_CHANNEL (1 once the agent confirmed the channel check,
# RT-6.12). A session without a Mattermost bot (plan B piece 14c-2b) answers
# with its NATS name: a state key (cb_state_key_re), never exported as
# CB_MM_BOT_USER_ID, which cb_bus_uid and the status line take for a bot id.
# Fails without jq or a bus session: the hook then exits 0 and stays quiet (RT-6.4).
# shellcheck disable=SC2034  # cb_bus_me_id, CB_BUS_PROJECT, CB_CROWN_UNTIL are read by the callers
cb_bus_me() {
  local uid name project crown channel
  command -v jq >/dev/null 2>&1 || return 1
  cb_bus GET /v1/me || return 1
  { read -r uid; read -r name; read -r project; read -r crown; read -r channel; } < <(jq -r '
    (.user_id // ""), (.username // ""), (if .project then 1 else 0 end), (.crown_until // 0),
    (if .channel then 1 else 0 end)' <<<"$CB_BUS_BODY" 2>/dev/null)
  [[ "${uid:-}" =~ $cb_state_key_re ]] || return 1
  cb_bus_me_id="$uid"
  [[ "$uid" =~ ^[a-z0-9]{26}$ ]] && cb_env_set CB_MM_BOT_USER_ID MM_BOT_USER_ID "$uid"
  cb_env_set CB_MM_BOT_USERNAME MM_BOT_USERNAME "${name:-}"
  # The kept state's key when it is not the bot id (RT-6.2 step 9): for cb_state_key. A
  # variable of this process only, never one inherited from the environment. Without a
  # bot the NATS name is the key.
  cb_state_key_me="$(jq -r '.state_key // ""' <<<"$CB_BUS_BODY" 2>/dev/null)" || cb_state_key_me=""
  [[ -n "$cb_state_key_me" || "$uid" =~ ^[a-z0-9]{26}$ ]] || cb_state_key_me="$uid"
  CB_BUS_PROJECT="${project:-0}"
  CB_BUS_CHANNEL="${channel:-0}"
  CB_CROWN_UNTIL="${crown:-0}"
  [[ "$CB_CROWN_UNTIL" =~ ^[0-9]+$ ]] || CB_CROWN_UNTIL=0
  return 0
}

# The key of this session's kept state (RT-6.2 step 9, plan B piece 14c-1): the NATS
# name once the MCP server keys its state by it (plan B piece 2 on), as its endpoint
# file says (CB_STATE_KEY, only while that server runs: cb_pid_gone), else its /v1/me answer (state_key, kept by cb_bus_me in
# cb_state_key_me; an inherited CB_STATE_KEY variable is never read);
# else the bot id, $1 or CB_MM_BOT_USER_ID. Fails without a key. The one place the
# scripts take a per-bot state file's key from (tests/hooks/test_state_key_shell.py):
# with the switch off it is the bot id, as before.
cb_state_key_me=""
# The two forms a state key takes, as session_file.key_ok checks them: a bot id
# (26 [a-z0-9]) or a NATS name (25 lower-case base32). The key names files, so
# nothing looser: no capitals, no dot, slash, underscore or dash.
cb_state_key_re='^([a-z0-9]{26}|[a-z2-7]{25})$'
# Whether the process $1 is surely gone: no pid, or the system says there is no such
# process. One this shell may not signal (a sandbox, EPERM) counts as running.
cb_pid_gone() {
  [[ "${1:-}" =~ ^[0-9]+$ ]] || return 0
  kill -0 "$1" 2>/dev/null && return 1
  [[ "$(LC_ALL=C kill -0 "$1" 2>&1)" == *"No such process"* ]]
}
cb_state_key() {
  local key="" f
  if f="$(cb_bus_file 2>/dev/null)" && ! cb_pid_gone "$(cb_kv "$f" CB_BUS_PID)"; then
    key="$(cb_kv "$f" CB_STATE_KEY)"
  fi
  [[ -n "$key" ]] || key="${cb_state_key_me:-}"
  [[ "$key" =~ $cb_state_key_re ]] || key="${1:-${CB_MM_BOT_USER_ID:-}}"
  [[ "$key" =~ $cb_state_key_re ]] || return 1
  printf '%s' "$key"
}

# The agent's readable name as the login service's record states it (#413, RT-6.41
# step 3): read from the session's endpoint file, "" without one. Never a key of
# anything — the status line shows it beside the NATS name.
cb_agent_alias() {
  local f
  if f="$(cb_bus_file 2>/dev/null)" && ! cb_pid_gone "$(cb_kv "$f" CB_BUS_PID)"; then
    cb_kv "$f" MM_AGENT_ALIAS CB_AGENT_ALIAS
  fi
}

# Per-turn state of the Stop hook (which checks already ran, the listen window),
# keyed on the session's state key (cb_state_key) so concurrent sessions never
# share one. The UserPromptSubmit hook removes it: every new turn starts from
# scratch. Fails when no key is known — the Stop hook then falls back to its
# stateless behaviour.
cb_turn_state_file() {
  cb_bot_state_file turn
}

# Local state of the presence lease (RT-6.6, kept by the MCP server's lease.py),
# keyed like the turn state (cb_state_key): presence-<key>.env (last state and
# label reported) and coord-<key>.env (crown lease, pending take, yield after a
# release); listen-, update- and channel- alike. $2 is a key, a bot id or a
# NATS name; without it, the session's (cb_state_key).
cb_bot_state_file() {
  local kind="$1" uid="${2:-}"
  [[ -n "$uid" ]] || uid="$(cb_state_key)" || return 1
  # A bot id, or a NATS name (the key of the kept state since plan B piece 2b, RT-6.2):
  # cb_state_key_re. No capitals (two names that differ in case would share a file on
  # macOS), no dot, no slash.
  [[ "$uid" =~ $cb_state_key_re ]] || return 1
  local d
  d="$(cb_state_dir)" || return 1
  printf '%s' "$d/${kind}-${uid}.env"
}

# How long a custom status lives without renewal (CB_LEASE_SEC, default 900 s).
cb_lease_sec() {
  local s="${CB_LEASE_SEC:-900}"
  [[ "$s" =~ ^[0-9]+$ && "$s" -gt 0 ]] || s=900
  printf '%s' "$s"
}

# Overhead counters (RT-6.9): one JSON line per event in stats-<uid>.jsonl,
#   cb_stat KIND [key=value …]     e.g. cb_stat wake reason=digest
# Counted by hooks, listener and MCP server, which publishes the parts on NATS, never
# to the chat (#542); CB_MM_STATS_CHANNEL=off counts nothing.
# In a keyless corral session the server's state dir is on the host (RT-6.18):
# the counter goes to its hook API instead (POST /v1/stat, at most 1 s).
# Never fails, never prints: a counter must not disturb a session.
cb_stats_off() { [[ "${CB_MM_STATS_CHANNEL:-agents-stats}" =~ ^(off|none|0|false)$ ]]; }
# A text's length in Unicode code points, as Python's len and the plugins count it
# (RT-6.9: an inject's `chars`), whatever the locale: bash's ${#s} counts bytes
# under C/POSIX. jq, which cb_stat needs anyway; without it nothing is counted.
cb_chars() { jq -nr --arg s "$1" '$s | length' 2>/dev/null || echo 0; }
cb_stat() {
  local kind="$1" f kv
  shift || true
  cb_stats_off && return 0
  f="$(cb_state_key)" || return 0
  kv="$(cb_state_dir)" || return 0
  f="$kv/stats-${f}.jsonl"
  command -v jq >/dev/null 2>&1 || return 0
  kv="$(printf '%s\n' "$@" | jq -cRn --arg k "$kind" --argjson t "$(date +%s)" '
    [inputs | select(contains("=")) | capture("^(?<k>[^=]+)=(?<v>.*)$")
     | {(.k): (.v | tonumber? // .)}] | add // {} | {k: $k, t: $t} + .' 2>/dev/null)" || return 0
  if cb_bus_keyless; then
    CB_BUS_MAX_TIME=1 cb_bus POST /v1/stat "$kv" >/dev/null 2>&1 || true
    return 0
  fi
  cb_state_mkdir "$(dirname "$f")" || return 0
  printf '%s\n' "$kv" >>"$f" 2>/dev/null || true
  return 0
}

# Newest version of the ai-agent-bus Claude Code plugin installed on
# this machine: the host's own Claude config and every corral private home.
# For a version notice only (arc42 §7.1): a sandbox can write the corral homes,
# and by default ~/.claude too, so nothing read here may decide which code runs
# on the host. Hence a bare version (digits and dots, an optional suffix;
# anything else is dropped), never an install path.
# Every read is of a regular file, bounded in size and time (cb_read_file), and
# all of them together stop after a few seconds: a FIFO or a long list there
# must not stall a session's start.
cb_newest_plugin_version() {
  local f d v deadline=$((SECONDS + 5))
  for f in "$HOME/.claude/plugins/installed_plugins.json" \
           "$HOME"/.cache/corral/home-*/.claude/plugins/installed_plugins.json; do
    (( SECONDS < deadline )) || break
    # The plugin is named by the registry key, "<plugin>@<marketplace>", not by
    # its directory: a checkout in /src/bus or a worktree called ci-robustness
    # counts as much as one called choirbus. Only that name since 0.113.0 (#356):
    # ai-agent-bus and mattermost-ai-agent-bus were matched until 0.112.0. A path
    # substring guessed at this and also caught other plugins whose directory
    # happened to contain the name.
    cb_read_file "$f" 1048576 | jq -r '
      (.plugins // {}) | objects | to_entries
      | map(select(.key | test("^choirbus(@|$)")))
      | .[].value | .. | objects | select(has("installPath")) | .installPath
      | select(type == "string")' 2>/dev/null || true
  done | head -n 64 | while read -r d; do
    (( SECONDS < deadline )) || break
    v="$(cb_tree_version "$d")"
    if [[ "$v" =~ ^[0-9]+(\.[0-9]+)*([-+][0-9A-Za-z.]+)?$ ]]; then printf '%s\n' "$v"; fi
  done | sort -V -r | sed -n 1p | grep .
}

# Is version $2 newer than version $1?
cb_version_newer() {
  [[ "$1" != "?" && "$2" != "?" && "$1" != "$2" ]] || return 1
  [[ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -1)" == "$2" ]]
}

# A newer installed plugin than the tree these scripts run from: prints its
# version, else fails. A running session keeps the plugin it started with, so a
# plugin update applies only after a restart (quit, then `claude --resume <id>`).
cb_newer_plugin() {
  local have want
  have="$(cb_tree_version "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)")"
  want="$(cb_newest_plugin_version)" || return 1
  cb_version_newer "$have" "$want" || return 1
  printf '%s' "$want"
}

# Version of an ai-agent-bus tree (checkout, plugin or host copy).
cb_tree_version() {
  local v
  v="$(cb_read_file "$1/.claude-plugin/plugin.json" | jq -r '.version // "?"' 2>/dev/null)" || v=""
  printf '%s\n' "${v:-?}"
}

# Epoch seconds → RFC 3339 UTC / local HH:MM, on GNU and BSD date alike.
cb_epoch_rfc3339() {
  date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -r "$1" +%Y-%m-%dT%H:%M:%SZ
}
cb_epoch_hhmm() {
  date -d "@$1" +%H:%M 2>/dev/null || date -r "$1" +%H:%M
}

# Claude Code was started with the MCP server as a channel (RT-6.12): the
# server pushes bus messages into the session, so no listener is needed. The
# server finds that out itself; it counts once the agent confirmed the server's
# check (channel-<uid>.env). CB_CHANNEL_PUSH=0 turns it off. In a keyless
# session that file is on the host: /v1/me says (CB_BUS_CHANNEL, RT-6.18).
cb_channel_push() {
  case "$(printf '%s' "${CB_CHANNEL_PUSH:-}" | tr '[:upper:]' '[:lower:]')" in
    0 | false | no | off) return 1 ;;
  esac
  local f
  if cb_bus_keyless; then
    [[ -n "${CB_BUS_CHANNEL:-}" ]] || cb_bus_me || return 1
    [[ "${CB_BUS_CHANNEL:-0}" == 1 ]]
    return
  fi
  f="$(cb_bot_state_file channel "$(cb_state_key "${1:-}")")" && [[ -f "$f" ]]
}

# --- a bot kept for `claude --continue` (RT-6.10) ------------------------------
# The MCP server's exit handler keeps the bot of a Claude session that may be
# resumed: its session file stays in the state dir, marked
# CB_SERVER_ENDED=<epoch s>, CB_KEPT_WORKDIR=<key of the real workdir> and
# CB_KEPT_CLAUDE_SID=<key of the Claude session id>, and its state directory
# hosted/<session>/ stays with it. Only keys (sha1, 16 hex digits): the workdir
# and the session id are never used as paths.

# The grace period of a kept bot: CB_SESSION_KEEP_SEC, default 24 h.
cb_keep_sec() {
  local k="${CB_SESSION_KEEP_SEC:-86400}"
  [[ "$k" =~ ^[0-9]+$ ]] || k=86400
  printf '%s' "$k"
}

# Unregister the bot of a session file with the file's own token, which the
# registrar always accepts for it; when the registrar refuses that token and
# Mattermost does too, the bot is gone already (cb_token_gone). Either way the
# file goes, and with it the
# session's host state directory (hosted/<file name>/). Returns 0 unregistered,
# 2 gone already, 1 failed (the reason on stdout). The file is loaded in a
# subshell, so one bot's values never reach the next. Needs BIN.
cb_unregister_session_file() {
  local f="$1" name="$2" err rc=0 d
  # shellcheck disable=SC2030,SC2031
  err="$( (
      cb_env_set CB_AGENT_SESSION_FILE MM_AGENT_SESSION_FILE "$f"
      cb_load_session_file >/dev/null 2>&1 || exit 1
      export -n CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN
      cb_unregister_with cb_with_token "$name" && exit 0
      if cb_token_gone "$MM_UNREG_HTTP"; then exit 2; fi
      printf '%s' "$MM_UNREG_WHY"
      exit 1
     ) )" || rc=$?
  if [[ "$rc" -ne 0 && "$rc" -ne 2 ]]; then
    printf '%s' "${err:-no reason given}"
    return 1
  fi
  rm -f "$f"
  d="$(dirname "$f")/hosted/$(basename "$f" .env)"
  if [[ -d "$d" && ! -L "$d" ]]; then rm -rf "$d"; fi
  return "$rc"
}

# A claim whose start died (.<session>.env.taken-<pid>, RT-6.18 step 10)
# goes back under its name, a kept session again: reaped in time, never lost.
cb_restore_claims() {
  local dir="$1" f pid orig uid
  for f in "$dir"/.*.env.taken-*; do
    [[ -f "$f" && ! -L "$f" ]] || continue
    pid="${f##*.taken-}"
    [[ "$pid" =~ ^[0-9]+$ ]] || continue
    ! kill -0 "$pid" 2>/dev/null || continue
    # It got as far as this session's file: the bot is in use, the claim is
    # only a copy and must never be reaped as kept.
    uid="$(cb_kv "$f" CB_MM_BOT_USER_ID MM_BOT_USER_ID)"
    if [[ "$uid" =~ ^[a-z0-9]{26}$ ]] && grep -Eqx "(CB_)?MM_BOT_USER_ID=${uid}" "$dir"/*.env 2>/dev/null; then
      rm -f "$f"
      continue
    fi
    orig="${f%.taken-*}"
    orig="${dir}/${orig##*/.}"
    if [[ ! -e "$orig" ]]; then mv "$f" "$orig" 2>/dev/null || true; fi
  done
}

