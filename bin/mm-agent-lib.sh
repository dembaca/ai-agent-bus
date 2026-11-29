#!/usr/bin/env bash
# Shared helpers for mm-agent-*.sh (source this file; do not exec).
# shellcheck shell=bash

# shellcheck source=mm-agent-symbols.sh
# Pure bash: the hardened callers run it with no command from the workdir (dirname, cd).
source "${BASH_SOURCE[0]%/*}/mm-agent-symbols.sh"

# --- environment names: CB_ only, an old MM_ name refused (#169) ---------------
# The reading rule of docs/env-names.md since 0.106.0, the twin of lookup() in
# mcp/.../config.py. mm_env NEW OLD [OLD2]: only NEW is read; empty counts as
# set (${VAR+set}), a value that is exactly ${NAME} (a manifest's unexpanded
# placeholder) counts as unset and is dropped. An old name set without NEW
# refuses: "<OLD> is no longer read since 0.106.0; set <NEW> instead" goes to
# CB_ENV_ERR and the return is 2, since ignoring it would drop the setting
# without a word, for some a protection. Names that are set to different values
# refuse alike (CB_ENV_ERR names them, never a value). An old name beside an
# equal NEW logs once per process that it can go (not in a keyless sandbox:
# mm_env_keyless). A value in CB_ENV_INTERNAL is still read under its old name,
# quietly, and copied to NEW. Warnings go to stderr, or with CB_ENV_QUIET=1 (a
# hook that must stay quiet) to env-names.log in the state directory.
CB_ENV_ERR="" CB_ENV_WARNED=" "
# Values the bus writes for itself (config.INTERNAL in mcp/.../config.py, the
# same set; a test compares them): no person sets them, so an old name there
# (an older writer of the bus) is still read, without a word.
CB_ENV_INTERNAL=" CB_BUS_ENDPOINT CB_BUS_KEPT_SID CB_BUS_KEY CB_BUS_MCP_ENDPOINT CB_BUS_UNAVAILABLE
 CB_CHANNEL_PUSH CB_MM_BOT_TOKEN_FD CB_BUS_DEADLINE CB_BUS_UPLOAD CB_REL_GIT_DIR
 CB_REL_TMP CB_BUS_CLIENT CB_BUS_HOST_PID CB_BUS_HOST_START CB_BUS_PID CB_CLAUDE_SID
 CB_KEPT_CLAUDE_SID CB_KEPT_WORKDIR CB_SERVER_ENDED CB_SESSION_PID CB_BUS_HOOK_DISPATCH "
CB_ENV_INTERNAL="${CB_ENV_INTERNAL//$'\n'/ }"
# The old names an old corral host hook writes into a keyless sandbox (config.HOOK_WRITTEN,
# the same set, pinned since the hook is deleted; a test holds both to one list): only
# their refusal there says the hook wrote it.
CB_ENV_HOOK_WRITTEN=" MM_CHAT_URL MATTERMOST_URL MM_BOT_USERNAME MM_BOT_USER_ID MM_TEAM MM_TEAM_ID
 MM_CHANNEL MM_CHANNEL_ID MM_AGENT_KIND MM_STATS_CHANNEL MM_CHANNEL_PUSH MM_RESPONSIBLE_HUMAN
 MM_TRUSTED_HUMANS MM_TRUSTED_HUMAN_USER_IDS MM_PROJECT_CHANNEL MM_PROJECT_CHANNEL_ID "
CB_ENV_HOOK_WRITTEN="${CB_ENV_HOOK_WRITTEN//$'\n'/ }"
mm_env_warn() {
  local f
  if [[ "${CB_ENV_QUIET:-}" == 1 ]]; then
    f="${XDG_STATE_HOME:-$HOME/.local/state}/mm-agent-bus"
    { mkdir -p "$f" && printf '%s %s: %s\n' "$(date -u +%FT%TZ)" "${0##*/}" "$1" >>"$f/env-names.log"; } 2>/dev/null || true
  else
    printf 'mm-bus: %s\n' "$1" >&2
  fi
}
# A keyless sandbox: the host hook started the session's MCP server and wrote
# the settings here (config.keyless_sandbox). A hook of 0.103.0 to 0.105.0 writes
# both names, equal: no "can go" warning. One before 0.103.0 writes the old names
# only: refused like anywhere, and the reason says the host's hook wrote them.
mm_env_keyless() {
  local n
  for n in CB_BUS_MCP_ENDPOINT MM_BUS_MCP_ENDPOINT; do
    [[ -n "${!n+set}" && ! "${!n}" =~ ^\$\{[A-Za-z_][A-Za-z0-9_]*\}$ ]] && return 0
  done
  return 1
}
mm_env() {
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
    [[ -n "$also" && "$CB_ENV_INTERNAL" != *" $new "* ]] && ! mm_env_keyless || return 0
    for n in $also; do
      [[ "$CB_ENV_WARNED" != *" $n "* ]] || continue
      CB_ENV_WARNED+="$n "
      mm_env_warn "${n} is no longer read since 0.106.0 and holds the same value as ${new}: remove ${n}"
    done
    return 0
  fi
  if [[ "$CB_ENV_INTERNAL" != *" $new "* ]]; then
    CB_ENV_ERR+="${CB_ENV_ERR:+; }${from} is no longer read since 0.106.0; set ${new} instead"
    if [[ "$CB_ENV_HOOK_WRITTEN" == *" $from "* ]] && mm_env_keyless; then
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

# mm_env_set NEW OLD... VALUE: a value the bus sets for its children, exported
# under NEW only (#169, since 0.106.0 its children read nothing else); the old
# names go, so none inherited is left to disagree with it.
mm_env_set() {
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
  "CB_LISTEN_POLL_SEC MM_LISTEN_POLL_SEC" "CB_MM_TEAM_ID MM_TEAM_ID" "CB_REL_GIT_DIR MM_REL_GIT_DIR"
  "CB_REL_TMP MM_REL_TMP" "CB_BUS_HOOK_DISPATCH MM_BUS_HOOK_DISPATCH" "CB_NATS_HOMES MM_NATS_HOMES"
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
  "CB_MM_TYPING_SEC MM_TYPING_SEC"
)
# mm_env_all: mm_env for each of them; 2 when any refuses (CB_ENV_ERR says which).
mm_env_all() {
  local p rc=0
  for p in "${CB_ENV_NAMES[@]}"; do
    # shellcheck disable=SC2086 # the names of one setting, split on purpose
    mm_env $p || rc=2
  done
  # A quiet hook decides itself what to do, but the log says why.
  [[ "$rc" -eq 0 || "${CB_ENV_QUIET:-}" != 1 ]] || mm_env_warn "refused: ${CB_ENV_ERR}"
  return "$rc"
}

mm_chat_url() {
  local url="${CB_MM_CHAT_URL:-}"
  if [[ -z "$url" ]]; then
    echo "CB_MM_CHAT_URL is required" >&2
    return 2
  fi
  printf '%s' "${url%/}"
}

mm_register_url() {
  local chat reg
  chat="$(mm_chat_url)" || return $?
  reg="${MM_REGISTER_URL:-${chat}/register/v1/agents}"
  printf '%s' "${reg%/}"
}

mm_bot_token() {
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
# MM_REG_SECRET_FD=3 and the value on that fd (mm_with_token, mm_with_secret);
# sourcing this file reads it into a shell variable that is not exported, so
# nothing this script starts sees it. Without the *_FD variables (an operator's
# shell: sweep, stats) the environment is used as before. An agent's shell has
# neither: its scripts ask the session's MCP server (mm_bus, RT-6.17).
mm_creds_from_fds() {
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
    CB_CREDS_FROM_FD=1
  fi
  return 0
}
mm_creds_from_fds
# The names, once: a script exits on names that differ; a hook that set
# CB_ENV_DEFER=1 before sourcing this file decides itself (CB_ENV_ERR).
if ! mm_env_all && [[ "${CB_ENV_DEFER:-}" != 1 ]]; then
  mm_env_warn "refused: ${CB_ENV_ERR}"
  exit 2
fi

# Run a command with the bot token / the registration secret on fd 3 only: the
# value goes through a pipe from the shell's builtin printf, never through an
# environment or an argv (arc42 §7.3). The caller must not export it.
#   mm_with_token "$BIN/mm-agent-status.sh" offline
mm_with_token() { CB_MM_BOT_TOKEN_FD=3 MM_BOT_TOKEN_FD=3 "$@" 3< <(printf '%s\n' "${CB_MM_BOT_TOKEN:-}"); }
mm_with_secret() { MM_REG_SECRET_FD=3 "$@" 3< <(printf '%s\n' "${MM_REG_SECRET:-}"); }

# Unregister bot NAME as the corral host hooks do: with its own token first,
# which the registrar always accepts for it, then with the registration secret;
# the helper's output is dropped. On failure MM_UNREG_WHY says why, for a log:
# "token: <reason>; secret: <reason>", each the helper's stderr on one line,
# printable, cut to 160, with the token and the secret blanked.
# MM_UNREG_TOKEN_HTTP is the registrar's status for the token attempt ("" for
# none or no answer).
#   mm_unregister_bot "$NAME" || log "could not unregister ${NAME}: ${MM_UNREG_WHY}"
mm_unregister_bot() {
  local name="$1" tok="no token" sec="no secret"
  MM_UNREG_WHY="" MM_UNREG_TOKEN_HTTP=""
  if [[ -n "${CB_MM_BOT_TOKEN:-}" ]]; then
    mm_unregister_with mm_with_token "$name" && return 0
    tok="$MM_UNREG_WHY" MM_UNREG_TOKEN_HTTP="$MM_UNREG_HTTP"
  fi
  if [[ -n "${MM_REG_SECRET:-}" ]]; then
    mm_unregister_with mm_with_secret "$name" && return 0
    sec="$MM_UNREG_WHY"
  fi
  MM_UNREG_WHY="token: ${tok}; secret: ${sec}"
  return 1
}
# As mm_unregister_bot, for a bot whose MCP server may have unregistered it
# first (its exit work, RT-6.18 step 7): returns 0 unregistered, 2 gone already
# (mm_token_gone), 1 failed (MM_UNREG_WHY says why).
#   mm_unregister_or_gone "$NAME" || rc=$?
mm_unregister_or_gone() {
  mm_unregister_bot "$1" && return 0
  if mm_token_gone "$MM_UNREG_TOKEN_HTTP"; then return 2; fi
  return 1
}
# The bot of this shell's token is gone already (RT-6.1 step 7): the
# registrar refused that token (HTTP status $1: 401, or 404) and Mattermost
# does too (401 on /users/me). A registrar that fails (5xx) or does not answer,
# and any other answer of Mattermost, prove nothing. mm_api runs in a
# subshell, so MM_API_* stay as they were.
mm_token_gone() {
  [[ "$1" == 401 || "$1" == 404 ]] || return 1
  [[ -n "${CB_MM_BOT_TOKEN:-}" ]] || return 1
  [[ "$( (mm_api GET "/api/v4/users/me" >/dev/null 2>&1 || exit 0; printf '%s' "$CB_MM_API_STATUS") )" == 401 ]]
}
# One unregister through the helper; on failure MM_UNREG_WHY (as above) and
# MM_UNREG_HTTP, the status the helper reports ("" for none).
mm_unregister_with() {
  local out v
  MM_UNREG_WHY="" MM_UNREG_HTTP=""
  out="$("$1" "${BASH_SOURCE[0]%/*}/mm-agent-unregister.sh" "$2" 2>&1 >/dev/null)" && return 0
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
mm_sandbox_can_write() {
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
mm_safe_path() {
  local rest="${PATH:-}:" e out=""
  while [[ -n "$rest" ]]; do
    e="${rest%%:*}" rest="${rest#*:}"
    mm_sandbox_can_write "${e%/}" || out="${out:+$out:}$e"
  done
  PATH="${out:-/usr/bin:/bin:/usr/sbin:/sbin}"
  export PATH
}

# Print a regular file, at most $2 bytes (default 64 KiB), giving up after one
# second: for files a sandbox may have replaced with a FIFO or a device, which
# would block a host hook (arc42 §7.1).
mm_read_file() {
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

mm_state_dir() {
  printf '%s' "${XDG_STATE_HOME:-$HOME/.local/state}/mm-agent-bus"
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
mm_session_file() {
  local f="${CB_AGENT_SESSION_FILE:-}"
  if [[ -z "$f" ]]; then
    if [[ -z "${MM_REG_BOT_NAME:-}" ]]; then
      echo "no session: set CB_AGENT_SESSION_FILE or MM_REG_BOT_NAME" >&2
      return 1
    fi
    f="$(mm_state_dir)/session-${MM_REG_BOT_NAME}.env"
  fi
  if [[ "$f" == ~* ]]; then
    f="${f/#\~/$HOME}"
  fi
  printf '%s' "$f"
}

mm_team() {
  printf '%s' "${CB_MM_TEAM:-agents}"
}

mm_channel() {
  printf '%s' "${CB_MM_CHANNEL:-agents}"
}

# CB_MM_PROJECT_CHANNEL as a list (ADR-002, RT-6.22), one name per line: the
# comma-separated entries without blanks or a leading ~, empty and repeated
# ones dropped, as client.channel_list reads them. The first is the home, the
# others are guest channels. Splits on ASCII only, so any locale (CI's C too)
# reads the same names.
mm_project_channels() {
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
mm_home_channel() {
  local first
  first="$(mm_project_channels | head -n 1)"
  printf '%s' "${first:-$(mm_channel)}"
}

# Plan B piece 14a (RT-6.18 step 13): may this session run with no Mattermost bot at all?
# Only when CB_NATS_HOMES lists every channel of it, the home, each guest and the lobby, as
# compose.nats_homes_from_env reads it (comma or space separated, a leading ~ dropped, any
# case). A pre-filter of the host's own settings, never the decision: the host process then
# reads the login service's records and registers the bot when a channel or piece is off.
mm_bot_deferrable() {
  local listed=" " n ch
  local -a parts=()
  IFS=$', \t\n' read -r -a parts <<<"${CB_NATS_HOMES:-}"
  for n in "${parts[@]+"${parts[@]}"}"; do
    n="${n#\~}"
    [[ -n "$n" ]] && listed+="$(printf '%s' "$n" | tr '[:upper:]' '[:lower:]') "
  done
  [[ "$listed" != " " ]] || return 1
  while IFS= read -r ch; do
    [[ -n "$ch" ]] || continue
    ch="$(printf '%s' "${ch#\~}" | tr '[:upper:]' '[:lower:]')"
    [[ "$listed" == *" ${ch} "* ]] || return 1
  done < <(mm_project_channels; mm_channel; echo)
  return 0
}

# Should a session hook register a bot for this session on its own?
# Always when CB_MM_PROJECT_CHANNEL is set: a session working in a project channel
# takes part in the coordination, so registering is not optional there.
# Without one only when MM_REGISTER=always — a quick question to the agent would
# otherwise just add a bot, a HELLO and a sign-off to the default channel.
# Prints the reason when it says no. Explicit registration (the MCP server's
# session_start) is not affected.
mm_registration_wanted() {
  [[ -n "${CB_MM_PROJECT_CHANNEL:-}" ]] && return 0
  [[ "${MM_REGISTER:-}" == "always" ]] && return 0
  echo "no CB_MM_PROJECT_CHANNEL set (MM_REGISTER=always registers anyway)"
  return 1
}

mm_require_reg_secret() {
  if [[ -z "${MM_REG_SECRET:-}" ]]; then
    echo "MM_REG_SECRET is required" >&2
    return 2
  fi
}

# curl with "Authorization: Bearer <token>" read from stdin (-H @-), never in
# its argv, where `ps` shows it to every user of the machine. The other
# arguments are curl's; a body goes in them (-d), stdin is the header's.
#   mm_curl_auth "$tok" -fsS "$url"
mm_curl_auth() {
  local tok="$1"
  shift
  printf 'Authorization: Bearer %s\n' "$tok" | curl -H @- "$@"
}

# POST a JSON body with the bearer token; a success answer goes to stdout.
# On an HTTP error (>= 400) nothing goes to stdout: stderr gets one line,
# "<label>: HTTP <code>: <reason>" (label: the 4th argument), and the return
# code is 22 as curl's -f has it. The reason is the registrar's own plain text
# or its JSON .message/.error, printable characters, cut to 200. A success body
# is never printed or kept (it holds a bot token, arc42 §7.3); an error body
# only when it does not hold the bearer token (a proxy echoing headers).
#   RESP="$(mm_json_post "$url" "$secret" "$json" "register failed")"
mm_json_post() {
  local url="$1" tok="$2" body="$3" label="${4:-request failed}"
  local resp code out why
  resp="$(mm_curl_auth "$tok" -sS -w $'\n%{http_code}' -X POST "$url" \
    -H "Content-Type: application/json" \
    -d "$body")" || return $?
  code="${resp##*$'\n'}"
  out="${resp%$'\n'*}"
  [[ "$code" =~ ^[0-9]{3}$ ]] || { echo "$label: no HTTP status in the answer" >&2; return 1; }
  if [[ "$code" -lt 400 ]]; then
    printf '%s' "$out"
    return 0
  fi
  why="$(printf '%s' "$out" | jq -r '(.message // .error // empty) | tostring' 2>/dev/null || true)"
  [[ -n "$why" ]] || why="$out"
  if [[ -n "$tok" && ( "$out" == *"$tok"* || "$why" == *"$tok"* ) ]]; then
    echo "$label: HTTP $code (the answer is not shown: it holds the secret)" >&2
    return 22
  fi
  why="$(printf '%s' "$why" | head -c 200 | tr -cd '[:print:]')" || why=""
  echo "$label: HTTP $code${why:+: $why}" >&2
  return 22
}

# Mattermost API v4 call with the bot token.
# Sets CB_MM_API_STATUS and CB_MM_API_BODY instead of failing, so a caller can tell
# "404 = does not exist" from a real error. Returns non-zero only when the
# request could not be made at all.
#   mm_api GET /api/v4/teams/name/bgl
#   [[ "$CB_MM_API_STATUS" == 200 ]] || ...
mm_api() {
  local method="$1" path="$2" payload="${3:-}"
  local chat tok resp
  chat="$(mm_chat_url)" || return $?
  tok="$(mm_bot_token)" || return $?
  # Status is appended on its own line rather than written to a temp file:
  # no writable TMPDIR is needed, which matters inside a sandbox.
  local args=(-sS -w $'\n%{http_code}' -X "$method")
  if [[ -n "$payload" ]]; then
    args+=(-H "Content-Type: application/json" -d "$payload")
  fi
  resp="$(mm_curl_auth "$tok" "${args[@]}" "${chat}${path}" || true)"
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
mm_work_channel_id() {
  local arg="${1:-}" id="" name="" team_id home seen
  if [[ -n "$arg" ]]; then
    # Mattermost ids are 26 lowercase alphanumerics; anything else is a name.
    if [[ "$arg" =~ ^[a-z0-9]{26}$ ]]; then id="$arg"; else name="$arg"; fi
  elif [[ -n "${CB_MM_PROJECT_CHANNEL_ID:-}" ]]; then
    id="$CB_MM_PROJECT_CHANNEL_ID"
    home="$(mm_project_channels | head -n 1 | tr '[:upper:]' '[:lower:]')"
    if [[ -n "$home" && "$id" =~ ^[a-z0-9]{26}$ ]] \
        && mm_api GET "/api/v4/channels/${id}" 2>/dev/null && [[ "$CB_MM_API_STATUS" == 200 ]]; then
      seen="$(jq -r '.name // empty' <<<"$CB_MM_API_BODY" 2>/dev/null || true)"
      if [[ -n "$seen" && "$seen" != "$home" ]]; then
        echo "CB_MM_PROJECT_CHANNEL_ID is ~${seen}, not ~${home}: the home is resolved by its name" >&2
        id="" name="$home"
      fi
    fi
  elif [[ -n "$(mm_project_channels)" ]]; then
    name="$(mm_home_channel)"
  elif [[ -n "${CB_MM_CHANNEL_ID:-}" ]]; then
    id="$CB_MM_CHANNEL_ID"
  else
    name="$(mm_channel)"
  fi
  if [[ -n "$id" ]]; then
    printf '%s' "$id"
    return 0
  fi

  team_id="${CB_MM_TEAM_ID:-}"
  if [[ -z "$team_id" ]]; then
    mm_api GET "/api/v4/teams/name/$(mm_team)" || return 1
    if [[ "$CB_MM_API_STATUS" != "200" ]]; then
      echo "could not resolve team '$(mm_team)': HTTP ${CB_MM_API_STATUS}" >&2
      return 1
    fi
    team_id="$(jq -r '.id' <<<"$CB_MM_API_BODY")"
  fi
  mm_api GET "/api/v4/teams/${team_id}/channels/name/${name}" || return 1
  if [[ "$CB_MM_API_STATUS" != "200" ]]; then
    echo "could not resolve channel '${name}': HTTP ${CB_MM_API_STATUS}" >&2
    return 1
  fi
  jq -r '.id' <<<"$CB_MM_API_BODY"
}

mm_validate_short_name() {
  local name="$1"
  if ! [[ "$name" =~ ^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$ ]]; then
    echo "short-name must be lowercase alphanumeric/hyphen" >&2
    return 2
  fi
  if [[ ${#name} -lt 3 || ${#name} -gt 32 ]]; then
    echo "short-name length must be 3–32" >&2
    return 2
  fi
}

# The registrar's bot username prefix (its BOT_USERNAME_PREFIX, arc42 §7.1):
# MM_AGENT_PREFIX when set, else CB_MM_BOT_USERNAME minus the name it was registered
# with (MM_REG_BOT_NAME), else "agent-". Must match agent_prefix() in
# mcp/.../session_file.py.
mm_agent_prefix() {
  local user="${CB_MM_BOT_USERNAME:-}" name="${MM_REG_BOT_NAME:-}"
  if [[ -n "${MM_AGENT_PREFIX:-}" ]]; then
    printf '%s' "$MM_AGENT_PREFIX"
  elif [[ -n "$name" && "$user" == *"$name" && ${#user} -gt ${#name} ]]; then
    printf '%s' "${user%"$name"}"
  else
    printf 'agent-'
  fi
}

# mm_kv FILE KEY...: the value of the last line KEY=value of any of the KEYs
# (the spellings of one key); nothing when it has none, or is no regular file.
# FILE - is stdin. A file the bus wrote: the last line wins whichever spelling
# it has, so a downgraded writer's later old key counts, and keys that differ
# never refuse (#169; config.value in mcp/.../config.py reads alike).
mm_kv() {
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
# spelling winning as in mm_kv (#169: the file may come from either version, a
# file the bus wrote), and exported under its new name only.
mm_load_env_file() {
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
      CB_MM_CHAT_URL) mm_env_set "$new" "$old" MATTERMOST_URL "$val" ;;
      CB_MM_BOT_TOKEN) mm_env_set "$new" "$old" MATTERMOST_TOKEN "$val" ;;
      *) mm_env_set "$new" "$old" "$val" ;;
    esac
  done <"$f"
}

mm_load_session_file() {
  local f
  f="$(mm_session_file)" || return 1
  mm_load_env_file "$f"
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
mm_bus_file() {
  local prefix=endpoint dir state key f sid v
  state="${XDG_STATE_HOME:-$HOME/.local/state}/mm-agent-bus"
  sid="${CLAUDE_CODE_SESSION_ID:-}"
  sid="${sid//[[:space:]]/}"
  if [[ -n "$sid" ]]; then
    key="$(printf '%s' "$sid" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16)"
    f="${state}/${prefix}-sid-${key}.env"
    [[ -n "$key" && -f "$f" ]] || return 1
    printf '%s' "$f"
    return 0
  fi
  for v in CLAUDE_PROJECT_DIR CURSOR_PROJECT_DIR CB_WORKSPACE; do
    [[ -n "${!v:-}" ]] || continue
    dir="$(cd "${!v}" 2>/dev/null && pwd -P)" || return 1
    key="$(printf '%s' "$dir" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16)"
    f="${state}/${prefix}-${key}.env"
    [[ -n "$key" && -f "$f" ]] || return 1
    printf '%s' "$f"
    return 0
  done
  dir="$(pwd -P 2>/dev/null)" || return 1
  while :; do
    key="$(printf '%s' "$dir" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16)"
    f="${state}/${prefix}-${key}.env"
    if [[ -n "$key" && -f "$f" ]]; then
      printf '%s' "$f"
      return 0
    fi
    [[ "$dir" == "/" || -e "$dir/.git" ]] && return 1
    dir="$(dirname "$dir")"
  done
}

# For hooks: read the hook's JSON input once into CB_HOOK_INPUT and take the
# session id from it when the environment has none, so the endpoint lookup
# (mm_bus_file) keys on this session even then.
mm_read_hook_input() {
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
#   mm_bus GET /v1/me                       → CB_BUS_STATUS, CB_BUS_BODY
#   mm_bus POST /v1/presence '{"state":"idle"}'
#   CB_BUS_UPLOAD=chart.png mm_bus POST '/v1/files?name=chart.png'   # the file as the body
# Endpoint and key come from CB_BUS_ENDPOINT / CB_BUS_KEY (a corral session),
# else from the file the server writes (mm_bus_file), read on every call: a
# restarted server has a new port and key. CB_BUS_FROM says which (env, the
# file, or empty: none found). The key goes to curl on stdin, never in its
# argv. Succeeds only on HTTP 200; no endpoint, no server or a timeout fail,
# and a hook fails open. Each call takes at most CB_BUS_MAX_TIME (whole
# seconds, default 3), and none runs past CB_BUS_DEADLINE (epoch seconds)
# when a hook set one for its whole run.
mm_bus() {
  local method="$1" path="$2" payload="${3:-}" ep="${CB_BUS_ENDPOINT:-}" key="${CB_BUS_KEY:-}" f k v resp oep="" okey=""
  CB_BUS_STATUS="" CB_BUS_BODY="" CB_BUS_FROM=env
  if [[ -z "$ep" || -z "$key" ]]; then
    CB_BUS_FROM=""
    f="$(mm_bus_file)" || return 1
    CB_BUS_FROM="$f"
    while IFS='=' read -r k v; do
      # The new keys first, the old ones from a server before 0.103.0 (#169).
      case "$k" in
        CB_BUS_ENDPOINT) ep="$v" ;; CB_BUS_KEY) key="$v" ;;
        MM_BUS_ENDPOINT) oep="$v" ;; MM_BUS_KEY) okey="$v" ;;
      esac
    done <"$f"
    ep="${ep:-$oep}" key="${key:-$okey}"
    [[ -n "$ep" && -n "$key" ]] || return 1
  fi
  local max="${CB_BUS_MAX_TIME:-3}" left
  [[ "$max" =~ ^[1-9][0-9]*$ ]] || max=3
  if [[ "${CB_BUS_DEADLINE:-}" =~ ^[0-9]+$ ]]; then
    left=$((CB_BUS_DEADLINE - $(date +%s)))
    (( left > 0 )) || return 1
    (( left < max )) && max="$left"
  fi
  local args=(-sS --max-time "$max" -w $'\n%{http_code}' -X "$method")
  if [[ -n "${CB_BUS_UPLOAD:-}" ]]; then
    # A file's bytes as the body (POST /v1/files, RT-6.33): curl reads it here,
    # in the sandbox, with the agent's own rights; the server opens no path.
    args+=(-H "Content-Type: application/octet-stream" -H "Expect:" --data-binary "@${CB_BUS_UPLOAD}")
  elif [[ -n "$payload" ]]; then
    args+=(-H "Content-Type: application/json" --data-raw "$payload")
  fi
  resp="$(mm_curl_auth "$key" "${args[@]}" "${ep%/}${path}" 2>/dev/null)" || return 1
  CB_BUS_STATUS="${resp##*$'\n'}"
  CB_BUS_BODY="${resp%$'\n'*}"
  [[ "$CB_BUS_STATUS" == 200 ]]
}

# Why the last mm_bus call failed, for a person or agent reading stderr. The
# scripts an agent runs by hand have no other way onto the bus: no token.
mm_bus_explain() {
  local how="start the MCP server of this session: Claude Code, Cursor and OpenCode start it from their MCP config (adapters/, arc42 §7.2); the shell finds it by the session id, CLAUDE_PROJECT_DIR / CURSOR_PROJECT_DIR / CB_WORKSPACE, else from the workspace directory (RT-6.17)"
  if [[ -z "${CB_BUS_FROM:-}" ]]; then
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
mm_bus_keyless() {
  [[ -n "${CB_BUS_MCP_ENDPOINT:-}" ]]
}

# This session's bot id without asking anyone: CB_MM_BOT_USER_ID from the
# environment, else the one the MCP server put into its endpoint file. For the
# local steps that must not wait on the server (the prompt hook stopping the
# listener and clearing the turn state, RT-6.17 error handling). Exports it.
mm_bus_uid() {
  local uid="${CB_MM_BOT_USER_ID:-}" f
  if ! [[ "$uid" =~ ^[a-z0-9]{26}$ ]]; then
    f="$(mm_bus_file)" || return 1
    uid="$(mm_kv "$f" CB_MM_BOT_USER_ID MM_BOT_USER_ID)"
    [[ "$uid" =~ ^[a-z0-9]{26}$ ]] || return 1
  fi
  mm_env_set CB_MM_BOT_USER_ID MM_BOT_USER_ID "$uid"
}

# Who this session's bot is, from the hook API: exports CB_MM_BOT_USER_ID and
# CB_MM_BOT_USERNAME (the per-bot state files key on them), sets mm_bus_me_id (the
# session's own id: the bot id, or the NATS name of a session without a bot),
# CB_BUS_PROJECT (1 in a project channel), CB_CROWN_UNTIL (epoch, 0 without the
# crown) and CB_BUS_CHANNEL (1 once the agent confirmed the channel check,
# RT-6.12). A session without a Mattermost bot (plan B piece 14c-2b) answers
# with its NATS name: a state key (mm_state_key_re), never exported as
# CB_MM_BOT_USER_ID, which mm_bus_uid and the status line take for a bot id.
# Fails without jq or a bus session: the hook then exits 0 and stays quiet (RT-6.4).
# shellcheck disable=SC2034  # mm_bus_me_id, CB_BUS_PROJECT, CB_CROWN_UNTIL are read by the callers
mm_bus_me() {
  local uid name project crown channel
  command -v jq >/dev/null 2>&1 || return 1
  mm_bus GET /v1/me || return 1
  { read -r uid; read -r name; read -r project; read -r crown; read -r channel; } < <(jq -r '
    (.user_id // ""), (.username // ""), (if .project then 1 else 0 end), (.crown_until // 0),
    (if .channel then 1 else 0 end)' <<<"$CB_BUS_BODY" 2>/dev/null)
  [[ "${uid:-}" =~ $mm_state_key_re ]] || return 1
  mm_bus_me_id="$uid"
  [[ "$uid" =~ ^[a-z0-9]{26}$ ]] && mm_env_set CB_MM_BOT_USER_ID MM_BOT_USER_ID "$uid"
  mm_env_set CB_MM_BOT_USERNAME MM_BOT_USERNAME "${name:-}"
  # The kept state's key when it is not the bot id (RT-6.2 step 9): for mm_state_key. A
  # variable of this process only, never one inherited from the environment. Without a
  # bot the NATS name is the key.
  mm_state_key_me="$(jq -r '.state_key // ""' <<<"$CB_BUS_BODY" 2>/dev/null)" || mm_state_key_me=""
  [[ -n "$mm_state_key_me" || "$uid" =~ ^[a-z0-9]{26}$ ]] || mm_state_key_me="$uid"
  CB_BUS_PROJECT="${project:-0}"
  CB_BUS_CHANNEL="${channel:-0}"
  CB_CROWN_UNTIL="${crown:-0}"
  [[ "$CB_CROWN_UNTIL" =~ ^[0-9]+$ ]] || CB_CROWN_UNTIL=0
  return 0
}

# The key of this session's kept state (RT-6.2 step 9, plan B piece 14c-1): the NATS
# name once the MCP server keys its state by it (plan B piece 2 on), as its endpoint
# file says (CB_STATE_KEY, only while that server runs: mm_pid_gone), else its /v1/me answer (state_key, kept by mm_bus_me in
# mm_state_key_me; an inherited CB_STATE_KEY variable is never read);
# else the bot id, $1 or CB_MM_BOT_USER_ID. Fails without a key. The one place the
# scripts take a per-bot state file's key from (tests/hooks/test_state_key_shell.py):
# with the switch off it is the bot id, as before.
mm_state_key_me=""
# The two forms a state key takes, as session_file.key_ok checks them: a bot id
# (26 [a-z0-9]) or a NATS name (25 lower-case base32). The key names files, so
# nothing looser: no capitals, no dot, slash, underscore or dash.
mm_state_key_re='^([a-z0-9]{26}|[a-z2-7]{25})$'
# Whether the process $1 is surely gone: no pid, or the system says there is no such
# process. One this shell may not signal (a sandbox, EPERM) counts as running.
mm_pid_gone() {
  [[ "${1:-}" =~ ^[0-9]+$ ]] || return 0
  kill -0 "$1" 2>/dev/null && return 1
  [[ "$(LC_ALL=C kill -0 "$1" 2>&1)" == *"No such process"* ]]
}
mm_state_key() {
  local key="" f
  if f="$(mm_bus_file 2>/dev/null)" && ! mm_pid_gone "$(mm_kv "$f" CB_BUS_PID)"; then
    key="$(mm_kv "$f" CB_STATE_KEY)"
  fi
  [[ -n "$key" ]] || key="${mm_state_key_me:-}"
  [[ "$key" =~ $mm_state_key_re ]] || key="${1:-${CB_MM_BOT_USER_ID:-}}"
  [[ "$key" =~ $mm_state_key_re ]] || return 1
  printf '%s' "$key"
}

# Per-turn state of the Stop hook (which checks already ran, the listen window),
# keyed on the session's state key (mm_state_key) so concurrent sessions never
# share one. The UserPromptSubmit hook removes it: every new turn starts from
# scratch. Fails when no key is known — the Stop hook then falls back to its
# stateless behaviour.
mm_turn_state_file() {
  mm_bot_state_file turn
}

# Local state of the presence lease (RT-6.6, kept by the MCP server's lease.py),
# keyed like the turn state (mm_state_key): presence-<key>.env (last state and
# label reported) and coord-<key>.env (crown lease, pending take, yield after a
# release); listen-, update- and channel- alike. $2 is a key, a bot id or a
# NATS name; without it, the session's (mm_state_key).
mm_bot_state_file() {
  local kind="$1" uid="${2:-}"
  [[ -n "$uid" ]] || uid="$(mm_state_key)" || return 1
  # A bot id, or a NATS name (the key of the kept state since plan B piece 2b, RT-6.2):
  # mm_state_key_re. No capitals (two names that differ in case would share a file on
  # macOS), no dot, no slash.
  [[ "$uid" =~ $mm_state_key_re ]] || return 1
  printf '%s' "$(mm_state_dir)/${kind}-${uid}.env"
}

# How long a custom status lives without renewal (CB_LEASE_SEC, default 900 s).
mm_lease_sec() {
  local s="${CB_LEASE_SEC:-900}"
  [[ "$s" =~ ^[0-9]+$ && "$s" -gt 0 ]] || s=900
  printf '%s' "$s"
}

# Overhead counters (RT-6.9): one JSON line per event in stats-<uid>.jsonl,
#   mm_stat KIND [key=value …]     e.g. mm_stat wake reason=digest
# Counted by hooks, listener and MCP server, posted once at session end to
# CB_MM_STATS_CHANNEL (default agents-stats); CB_MM_STATS_CHANNEL=off counts nothing.
# In a keyless corral session the server's state dir is on the host (RT-6.18):
# the counter goes to its hook API instead (POST /v1/stat, at most 1 s).
# Never fails, never prints: a counter must not disturb a session.
mm_stats_off() { [[ "${CB_MM_STATS_CHANNEL:-agents-stats}" =~ ^(off|none|0|false)$ ]]; }
# A text's length in Unicode code points, as Python's len and the plugins count it
# (RT-6.9: an inject's `chars`), whatever the locale: bash's ${#s} counts bytes
# under C/POSIX. jq, which mm_stat needs anyway; without it nothing is counted.
mm_chars() { jq -nr --arg s "$1" '$s | length' 2>/dev/null || echo 0; }
mm_stat() {
  local kind="$1" f kv
  shift || true
  mm_stats_off && return 0
  f="$(mm_state_key)" || return 0
  f="$(mm_state_dir)/stats-${f}.jsonl"
  command -v jq >/dev/null 2>&1 || return 0
  kv="$(printf '%s\n' "$@" | jq -cRn --arg k "$kind" --argjson t "$(date +%s)" '
    [inputs | select(contains("=")) | capture("^(?<k>[^=]+)=(?<v>.*)$")
     | {(.k): (.v | tonumber? // .)}] | add // {} | {k: $k, t: $t} + .' 2>/dev/null)" || return 0
  if mm_bus_keyless; then
    CB_BUS_MAX_TIME=1 mm_bus POST /v1/stat "$kv" >/dev/null 2>&1 || true
    return 0
  fi
  mkdir -p "$(dirname "$f")" 2>/dev/null || return 0
  printf '%s\n' "$kv" >>"$f" 2>/dev/null || true
  return 0
}

# Trusted humans as configured (RT-6.8): CB_TRUSTED_HUMANS, comma-separated,
# "@" and spaces dropped; CB_OWNER (one name) until 0.17-era configs are gone.
# Prints one username per line.
mm_trusted_names() {
  local n
  IFS=',' read -ra _names <<<"${CB_TRUSTED_HUMANS:-${CB_OWNER:-}}"
  for n in "${_names[@]}"; do
    n="${n//[[:space:]]/}"; n="${n#@}"
    [[ -n "$n" ]] && printf '%s\n' "$n"
  done
  return 0
}

# After a registration (RT-6.8): does the profile the registrar wrote carry every
# trusted name sent? It may write only part of the list (it caps it, and keeps
# human accounts only), while the bus trusts all of it. Reads the description
# from the bot's own user object (bot_description), else /bots/<id>; when
# neither is readable there is nothing to compare and it stays silent. Warns on
# stderr, never fails. Same as mcp/.../profile.py. Also warns when the bot is
# unbound (registered with the shared secret): no owner split (RT-6.16 step 1).
# mm_warn_profile_trusted <bot user id> <bot username> <name>...
mm_warn_profile_trusted() {
  local uid="$1" bot="$2" n desc="" got=0 listed missing=""
  shift 2
  if mm_api GET "/api/v4/users/${uid}" && [[ "$CB_MM_API_STATUS" == "200" ]] &&
    jq -e 'has("bot_description")' >/dev/null 2>&1 <<<"$CB_MM_API_BODY"; then
    desc="$(jq -r '.bot_description // ""' <<<"$CB_MM_API_BODY")" got=1
  elif mm_api GET "/api/v4/bots/${uid}" && [[ "$CB_MM_API_STATUS" == "200" ]] &&
    jq -e 'has("description")' >/dev/null 2>&1 <<<"$CB_MM_API_BODY"; then
    desc="$(jq -r '.description // ""' <<<"$CB_MM_API_BODY")" got=1
  fi
  [[ "$got" -eq 1 ]] || return 0
  case " · ${desc} · " in
    *" · unbound · "*)
      echo "mm-bus: WARNING: @${bot} is unbound (registered with the shared secret): no owner split, and other owners' agents treat it as foreign; for a bound bot put an enrollment token (/agent-token create) into MM_REG_SECRET" >&2 ;;
  esac
  [[ $# -gt 0 ]] || return 0
  listed="$(sed -n 's/.*trusts @\([^·]*\).*/\1/p' <<<"$desc" | tr 'A-Z ' 'a-z,' | sed 's/,@/,/g')"
  for n in "$@"; do
    [[ ",${listed//,,/,}," == *",$(tr 'A-Z' 'a-z' <<<"$n"),"* ]] || missing+="${missing:+, }$n"
  done
  [[ -z "$missing" ]] ||
    echo "mm-bus: WARNING: the profile of @${bot} lacks some of the $# trusted names (${missing}), but the bus trusts all of them: the registrar likely writes only part of the list (its maxTrusted), human accounts only" >&2
  return 0
}

# Who answers for the agent: CB_RESPONSIBLE_HUMAN, else the first trusted human.
mm_responsible_name() {
  local r="${CB_RESPONSIBLE_HUMAN:-}"
  r="${r//[[:space:]]/}"; r="${r#@}"
  [[ -n "$r" ]] || r="$(mm_trusted_names | head -1)"
  printf '%s' "$r"
}

# Newest version of the ai-agent-bus Claude Code plugin installed on
# this machine: the host's own Claude config and every corral private home.
# For a version notice only (arc42 §7.1): a sandbox can write the corral homes,
# and by default ~/.claude too, so nothing read here may decide which code runs
# on the host. Hence a bare version (digits and dots, an optional suffix;
# anything else is dropped), never an install path.
# Every read is of a regular file, bounded in size and time (mm_read_file), and
# all of them together stop after a few seconds: a FIFO or a long list there
# must not stall a session's start.
mm_newest_plugin_version() {
  local f d v deadline=$((SECONDS + 5))
  for f in "$HOME/.claude/plugins/installed_plugins.json" \
           "$HOME"/.cache/corral/home-*/.claude/plugins/installed_plugins.json; do
    (( SECONDS < deadline )) || break
    # The plugin is named by the registry key, "<plugin>@<marketplace>", not by
    # its directory: a checkout in /src/bus or a worktree called ci-robustness
    # counts as much as one called ai-agent-bus. The name before 0.96.0 is
    # matched too, so an install of the old plugin is still seen. A path
    # substring guessed at this and also caught other plugins whose directory
    # happened to contain the name.
    mm_read_file "$f" 1048576 | jq -r '
      (.plugins // {}) | objects | to_entries
      | map(select(.key | test("^(mattermost-)?ai-agent-bus(@|$)")))
      | .[].value | .. | objects | select(has("installPath")) | .installPath
      | select(type == "string")' 2>/dev/null || true
  done | head -n 64 | while read -r d; do
    (( SECONDS < deadline )) || break
    v="$(mm_tree_version "$d")"
    if [[ "$v" =~ ^[0-9]+(\.[0-9]+)*([-+][0-9A-Za-z.]+)?$ ]]; then printf '%s\n' "$v"; fi
  done | sort -V -r | sed -n 1p | grep .
}

# Is version $2 newer than version $1?
mm_version_newer() {
  [[ "$1" != "?" && "$2" != "?" && "$1" != "$2" ]] || return 1
  [[ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -1)" == "$2" ]]
}

# A newer installed plugin than the tree these scripts run from: prints its
# version, else fails. A running session keeps the plugin it started with, so a
# plugin update applies only after a restart (quit, then `claude --resume <id>`).
mm_newer_plugin() {
  local have want
  have="$(mm_tree_version "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)")"
  want="$(mm_newest_plugin_version)" || return 1
  mm_version_newer "$have" "$want" || return 1
  printf '%s' "$want"
}

# Version of an ai-agent-bus tree (checkout, plugin or host copy).
mm_tree_version() {
  local v
  v="$(mm_read_file "$1/.claude-plugin/plugin.json" | jq -r '.version // "?"' 2>/dev/null)" || v=""
  printf '%s\n' "${v:-?}"
}

# What kind of host copy a release tree is (ADR-011, RT-6.29): "signed release
# v<x.y.z>" when the installer marked it SOURCE=signed after verifying its tag,
# "release v<x.y.z> (signature not checked)" for SOURCE=release (installed
# without CB_RELEASE_SIGNERS), else "unsigned" (from a clone, or from before
# 0.81.0). For notices only.
mm_release_kind() {
  local s tag
  s="$(mm_read_file "$1/SOURCE" 4096)" || s=""
  tag="$(sed -n 's/^TAG=//p' <<<"$s" | head -n1)"
  if [[ ! "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    printf 'unsigned\n'
  elif [[ $'\n'"$s"$'\n' == *$'\n'SOURCE=signed$'\n'* ]]; then
    printf 'signed release %s\n' "$tag"
  elif [[ $'\n'"$s"$'\n' == *$'\n'SOURCE=release$'\n'* ]]; then
    printf 'release %s (signature not checked)\n' "$tag"
  else
    printf 'unsigned\n'
  fi
}

# --- release tags (ADR-011, RT-6.29, RT-6.30) -----------------------------------
# Shared by the installer (--release) and the release check: the pinned keys,
# the repository, the tools, git's clean environment and the checks of a tag.
# On a failure each sets CB_REL_ERR (a message that echoes no argument) and
# returns 1.

# The pinned keys (decisions (3) and (4) of 2026-11-12) → CB_REL_ENFORCE (1
# with keys: the check is opt-in), CB_REL_ALLOWED, an allowed-signers file's
# text (Ed25519 keys under one fixed principal, mm-release, namespaces="git"),
# CB_REL_KEYS (one `<type> <base64>` per line, the keys in use), CB_REL_PINNED
# (the same of release-signers, "" without it), CB_REL_FROM (env, file or
# none) and CB_REL_FROM_TEXT (CB_RELEASE_SIGNERS or the file's path).
# $1 is the host copy's layout directory (CB_BUS_HOST_DIR's parent, beside
# releases/ and src.git), never the state directory: XDG_STATE_HOME comes from
# the operator's environment, which a workdir's .envrc can redirect. The
# source: CB_RELEASE_SIGNERS when it is set, else $1/release-signers, which
# only a --release run with keys writes, else none. Set but holding no key is a
# mistake, not opt-out. The file, when it exists, is checked in every mode: a
# symlink, no regular file, in a directory a sandbox can write or that is not
# the user's own or others can write, not the user's own or writable by
# others, too large, without a key or with anything but keys is refused, never
# skipped. CB_RELEASE_SIGNERS with keys other than the pinned ones (rotation
# included) is refused unless CB_REL_REPLACE=1 (--replace-signers).
# shellcheck disable=SC2034 # read by the installer and the release check
CB_SIGNERS_FILE=release-signers CB_SIGNERS_MAX=16384 CB_WITHDRAWN_FILE=release-withdrawn.env
# Key lines of $2 → CB_REL_PARSED (`<type> <base64>` per line); $1 names the source.
mm_release_parse_keys() {
  local line
  CB_REL_PARSED=""
  while IFS= read -r line; do
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -n "$line" && "$line" != \#* ]] || continue
    if [[ ! "$line" =~ ^(ssh-ed25519|sk-ssh-ed25519@openssh\.com)[[:space:]]+([A-Za-z0-9+/]+={0,2})([[:space:]].*)?$ ]]; then
      CB_REL_ERR="$1 has a line that is no Ed25519 public key (ssh-ed25519 AAAA…); refused"
      return 1
    fi
    CB_REL_PARSED+="${BASH_REMATCH[1]} ${BASH_REMATCH[2]}"$'\n'
  done <<<"$2"
}
# Whether $1 (a resolved path) is this user's own and writable by no one else.
mm_own_path() {
  [[ -O "$1" && -z "$(find "$1" -maxdepth 0 \( -perm -020 -o -perm -002 \) 2>/dev/null)" ]]
}
# shellcheck disable=SC2034 # MM_REL_* are read by the caller
mm_release_signers() {
  local dir="${1:-}" f real text="" k
  CB_REL_ENFORCE=0 CB_REL_ALLOWED="" CB_REL_KEYS="" CB_REL_PINNED="" CB_REL_ERR="" CB_REL_FROM=none CB_REL_FROM_TEXT=""
  f="${dir%/}/$CB_SIGNERS_FILE"
  if [[ -n "$dir" && ( -e "$f" || -L "$f" ) ]]; then
    real="$(cd -P "$dir" 2>/dev/null && pwd -P)" || real=""
    if [[ -L "$f" ]]; then
      CB_REL_ERR="$f is a symlink; refused (look at it, then remove it)"
    elif [[ ! -f "$f" ]]; then
      CB_REL_ERR="$f is no regular file; refused"
    elif [[ -z "$real" ]] || mm_sandbox_can_write "$dir" || mm_sandbox_can_write "$real"; then
      CB_REL_ERR="$f lies where a corral sandbox can write; refused"
    elif ! mm_own_path "$real"; then
      CB_REL_ERR="$real, the directory of $CB_SIGNERS_FILE, is not this user's own or others can write it; refused"
    elif ! mm_own_path "$f"; then
      CB_REL_ERR="$f is not this user's own or others can write it; refused"
    elif (( $(wc -c <"$f") > CB_SIGNERS_MAX )) || ! text="$(mm_read_file "$f" "$CB_SIGNERS_MAX")"; then
      CB_REL_ERR="$f is larger than $CB_SIGNERS_MAX bytes or cannot be read; refused"
    fi
    [[ -z "$CB_REL_ERR" ]] || return 1
    mm_release_parse_keys "$f" "$text" || return 1
    CB_REL_PINNED="$CB_REL_PARSED"
    if [[ -z "$CB_REL_PINNED" ]]; then
      CB_REL_ERR="$f holds no public key; refused (remove it with mm-agent-host-install.sh --forget-signers)"
      return 1
    fi
  fi
  if [[ -n "${CB_RELEASE_SIGNERS+set}" ]]; then
    CB_REL_FROM=env CB_REL_FROM_TEXT=CB_RELEASE_SIGNERS
    mm_release_parse_keys CB_RELEASE_SIGNERS "${CB_RELEASE_SIGNERS//;/$'\n'}" || return 1
    CB_REL_KEYS="$CB_REL_PARSED"
    if [[ -z "$CB_REL_KEYS" ]]; then
      CB_REL_ERR="CB_RELEASE_SIGNERS is set but holds no public key (unset it to install without a signature check); nothing changed"
      return 1
    fi
    if [[ -n "$CB_REL_PINNED" && "${CB_REL_REPLACE:-0}" -ne 1 &&
          "$(sort -u <<<"$CB_REL_KEYS")" != "$(sort -u <<<"$CB_REL_PINNED")" ]]; then
      CB_REL_ERR="the keys pinned in $f differ from CB_RELEASE_SIGNERS: mm-agent-host-install.sh --forget-signers first, or --release with --replace-signers; nothing changed"
      return 1
    fi
  elif [[ -n "$CB_REL_PINNED" ]]; then
    CB_REL_FROM=file CB_REL_FROM_TEXT="$f" CB_REL_KEYS="$CB_REL_PINNED"
  else
    return 0
  fi
  CB_REL_ENFORCE=1
  while IFS= read -r k; do
    [[ -z "$k" ]] || CB_REL_ALLOWED+="mm-release namespaces=\"git\" $k"$'\n'
  done <<<"$CB_REL_KEYS"
}

# mm_release_withdrawn <x.y.z> <file>: prints the version whose CHANGELOG
# withdrew x.y.z (NEWEST) and succeeds when <file> lists it as WITHDRAWN. The
# installer reads the copy the release check writes beside releases/
# (release-withdrawn.env, RT-6.30 step 4), not release.env in the state
# directory, which XDG_STATE_HOME could move. A missing, symlinked or
# malformed file withdraws nothing. No network (decision (5) of 2026-11-12).
mm_release_withdrawn() {
  local want="$1" file="$2" text k v newest="" hit=0
  [[ "$want" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
  [[ -f "$file" && ! -L "$file" ]] || return 1
  text="$(mm_read_file "$file" 65536)" || return 1
  while IFS='=' read -r k v; do
    case "$k" in
      NEWEST) [[ "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && newest="$v" ;;
      WITHDRAWN) [[ "$v" == "$want" ]] && hit=1 ;;
    esac
  done <<<"$text"
  if [[ "$hit" -eq 0 || -z "$newest" ]] || ! mm_version_newer "$want" "$newest"; then return 1; fi
  printf '%s\n' "$newest"
}

# mm_release_latest <file>: the newest TAG that <file> (release-withdrawn.env,
# RT-6.30 step 4) lists and does not list as WITHDRAWN: what `latest` in the
# registrar's record stands for (RT-6.32 step 4). The TAG lines are the tags
# the release check listed and tried, whether they passed its check or not:
# the installer's signature check decides, and a newest tag that fails it is
# a refusal, never a reason to take an older one. Fails when there is none (no
# file, a symlink, a file from a check before 0.87.0, every tag withdrawn).
mm_release_latest() {
  local file="$1" text k v tags="" gone="" t
  [[ -f "$file" && ! -L "$file" ]] || return 1
  text="$(mm_read_file "$file" 65536)" || return 1
  while IFS='=' read -r k v; do
    [[ "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || continue
    case "$k" in
      TAG) tags+="$v"$'\n' ;;
      WITHDRAWN) gone+="$v"$'\n' ;;
    esac
  done <<<"$text"
  while IFS= read -r t; do
    [[ -n "$t" ]] || continue
    if ! grep -qxF "$t" <<<"$gone"; then printf '%s\n' "$t"; return 0; fi
  done < <(printf '%s' "$tags" | sort -t. -k1,1nr -k2,2nr -k3,3nr)
  return 1
}

# mm_release_target <named> <file>: the TARGET of release-auto.env for the
# version the registrar's record names: x.y.z as it is; for `latest`,
# `latest (v<x.y.z>)` with mm_release_latest's tag, or `latest` while none is
# known (RT-6.32 steps 4 and 6).
mm_release_target() {
  local t
  if [[ "$1" != latest ]]; then printf '%s\n' "$1"
  elif t="$(mm_release_latest "$2")"; then printf 'latest (v%s)\n' "$t"
  else printf 'latest\n'; fi
}

# CB_RELEASE_URL (default the GitHub repository) → CB_REL_URL: a plain https
# URL (no user, query or space), or an absolute local path (a mirror, the
# tests) out of every sandbox's reach.
mm_release_url() {
  local u
  CB_REL_URL="${CB_RELEASE_URL:-https://github.com/dembaca/ai-agent-bus.git}" CB_REL_ERR=""
  case "$CB_REL_URL" in
    https://*)
      [[ "$CB_REL_URL" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~%+-]+)+/?$ ]] && return 0
      CB_REL_ERR="CB_RELEASE_URL is no plain https URL (no user, query or space); refused" ;;
    /* | file:///*)
      if ! u="$(cd -P "${CB_REL_URL#file://}" 2>/dev/null && pwd -P)"; then
        CB_REL_ERR="CB_RELEASE_URL: no such directory: ${CB_REL_URL#file://}"
      elif mm_sandbox_can_write "$u"; then
        CB_REL_ERR="CB_RELEASE_URL $u can be changed from inside a corral sandbox; refused"
      else
        CB_REL_URL="$u"
        return 0
      fi ;;
    *) CB_REL_ERR="CB_RELEASE_URL must be an https:// URL or an absolute path; refused" ;;
  esac
  return 1
}

# With keys (CB_REL_ENFORCE=1): git 2.34 or newer and an ssh-keygen with
# -Y find-principals (OpenSSH 8.2 or newer) verify an SSH signature.
mm_release_tools() {
  local gv
  CB_REL_ERR=""
  [[ "${CB_REL_ENFORCE:-0}" -eq 1 ]] || return 0
  if ! command -v ssh-keygen >/dev/null 2>&1; then
    CB_REL_ERR="ssh-keygen is required to verify the release's signature"
    return 1
  fi
  case "$(LC_ALL=C ssh-keygen -Y find-principals -f /dev/null -s /dev/null 2>&1 || true)" in
    *[Uu]nsupported* | *"illegal option"* | *"unknown option"* | *"invalid option"*)
      CB_REL_ERR="this ssh-keygen cannot verify SSH signatures (-Y find-principals, OpenSSH 8.2 or newer); nothing changed"
      return 1 ;;
  esac
  gv="$(git --version | sed -n 's/^git version \([0-9]*\.[0-9]*\).*/\1/p')"
  if [[ -z "$gv" ]] || mm_version_newer "$gv.0" "2.34.0"; then
    CB_REL_ERR="git 2.34 or newer is required to verify SSH signatures"
    return 1
  fi
}

# git on the bare repository CB_REL_GIT_DIR (src.git beside releases/), its
# temporary files in CB_REL_TMP, a directory only the host sees: no system or
# global config, attributes file, fsmonitor, hook, credential helper or
# replace refs, LC_ALL=C (its messages are matched), only the https and file
# protocols, no HTTP redirect, a transfer slower than 1 byte/s for 60 s given up
# (RT-6.32: the end hook waits for it), every received object checked (RT-6.29 step 2).
mm_rgit() {
  LC_ALL=C TMPDIR="$CB_REL_TMP" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 \
    GIT_NO_REPLACE_OBJECTS=1 \
    git --no-optional-locks -c core.attributesFile=/dev/null -c core.fsmonitor=false \
    -c core.hooksPath=/dev/null -c gc.auto=0 -c maintenance.auto=false \
    -c protocol.allow=never -c protocol.https.allow=always -c protocol.file.allow=always \
    -c http.followRedirects=false -c http.lowSpeedLimit=1 -c http.lowSpeedTime=60 \
    -c credential.helper= -c transfer.fsckObjects=true --git-dir="$CB_REL_GIT_DIR" "$@"
}

# mm_release_tag <tag> <tag object id>: RT-6.29 steps 4–5 on a fetched tag. An
# annotated tag in both modes; with keys (CB_REL_ENFORCE=1, CB_REL_ALLOWED) an
# SSH signature, no PGP or X.509 one, that `git verify-tag` accepts for the one
# principal mm-release; its own name the one asked for; it tags a commit. Sets
# CB_REL_SIGNER (the key's SHA256 fingerprint, with keys) and CB_REL_COMMIT.
# shellcheck disable=SC2034 # MM_REL_* are read by the caller
mm_release_tag() {
  local tag="$1" id="$2" tobj vout vrc=0 hdr tname ttype obj
  CB_REL_SIGNER="" CB_REL_COMMIT="" CB_REL_ERR=""
  if [[ "$(mm_rgit cat-file -t "$id" 2>/dev/null)" != tag ]]; then
    CB_REL_ERR="$tag is a lightweight tag (no tag object, so no signature): not a release"
    return 1
  fi
  tobj="$(mm_rgit cat-file tag "$id")" || { CB_REL_ERR="$tag cannot be read"; return 1; }
  if [[ "$CB_REL_ENFORCE" -eq 1 ]]; then
    case "$tobj" in
      *"-----BEGIN PGP SIGNATURE-----"* | *"-----BEGIN SIGNED MESSAGE-----"*)
        CB_REL_ERR="$tag carries a signature that is not an SSH signature (PGP or X.509)"
        return 1 ;;
      *"-----BEGIN SSH SIGNATURE-----"*) ;;
      *) CB_REL_ERR="$tag carries no signature: not a signed release"; return 1 ;;
    esac
    printf '%s' "$CB_REL_ALLOWED" >"$CB_REL_TMP/allowed_signers"
    vout="$(mm_rgit -c gpg.format=ssh -c gpg.ssh.allowedSignersFile="$CB_REL_TMP/allowed_signers" \
              -c gpg.ssh.program=ssh-keygen verify-tag "$id" 2>&1)" || vrc=$?
    if [[ "$vout" == *"no signature found"* ]]; then
      CB_REL_ERR="$tag carries no signature: not a signed release"
      return 1
    fi
    # SSH signatures: verify-tag's exit code with allowedSignersFile set, and
    # the one principal written above, nothing else.
    CB_REL_SIGNER="$(sed -n 's/^Good "git" signature for mm-release with [A-Z0-9-]* key \(SHA256:[A-Za-z0-9+/]*\)$/\1/p' <<<"$vout" | head -n1)"
    if [[ "$vrc" -ne 0 || -z "$CB_REL_SIGNER" ]]; then
      CB_REL_SIGNER=""
      if [[ "$vout" == *"No principal matched"* ]]; then
        CB_REL_ERR="$tag is signed by a key not pinned in ${CB_REL_FROM_TEXT:-CB_RELEASE_SIGNERS} ($(grep -o 'SHA256:[A-Za-z0-9+/]*' <<<"$vout" | head -n1 || true))"
        return 1
      fi
      CB_REL_ERR="$tag does not verify against ${CB_REL_FROM_TEXT:-CB_RELEASE_SIGNERS}:"$'\n'"$(tail -n 3 <<<"$vout" | tr -cd '[:print:]\n')"
      return 1
    fi
  fi
  hdr="$(sed '/^$/q' <<<"$tobj")"
  tname="$(sed -n 's/^tag //p' <<<"$hdr" | head -n1)"
  ttype="$(sed -n 's/^type //p' <<<"$hdr" | head -n1)"
  obj="$(sed -n 's/^object //p' <<<"$hdr" | head -n1)"
  if [[ "$tname" != "$tag" ]]; then
    CB_REL_ERR="the tag $tag is a tag object named $(tr -cd '[:alnum:]._-' <<<"$tname" | cut -c1-40): a ref pointed at another release"
    return 1
  fi
  if [[ "$ttype" != commit || ! "$obj" =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]]; then
    CB_REL_ERR="$tag does not tag a commit"
    return 1
  fi
  CB_REL_COMMIT="$obj"
}

# The Needs: line of a CHANGELOG entry (ADR-011 point 3, RT-6.30) says what a
# release needs first, and it reaches every agent's context: only variable
# names (CB_* or MM_*), versions (x.y.z) and lowercase words of at most 15 letters,
# each with an optional `,` or `.`, one space between, at most 120 characters.
# The same text as NEEDS_PATTERN in mcp/src/…/release.py, which
# scripts/doc-check.py reads; a test compares the two.
CB_NEEDS_RE='^((CB|MM)_[A-Z0-9_]+|[0-9]+\.[0-9]+\.[0-9]+|[a-z]{1,15})[,.]?( ((CB|MM)_[A-Z0-9_]+|[0-9]+\.[0-9]+\.[0-9]+|[a-z]{1,15})[,.]?)*$'
mm_release_needs_ok() {
  [[ -n "$1" && ${#1} -le 120 && "$1" =~ $CB_NEEDS_RE ]]
}

# mm_release_notice <version> [state dir]: one line about the newest release
# the host's release check verified (RT-6.30), for a host copy or server of
# <version>, from release.env in the state directory (default mm_state_dir),
# which only that check writes; fails when there is nothing to say (no check
# yet, nothing newer, nothing withdrawn). Every field is checked again here.
# The same text as release.py's line(), which bus_info and the turn-end banner use.
mm_release_notice() {
  local have="$1" dir="${2:-$(mm_state_dir)}" text k v ver rest newest="" verified="" step
  local breaking=0 needs="" withdrawn=0 out="" checked="" when=""
  [[ "$have" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
  newest="$(mm_release_newest "$dir")" || return 1
  text="$(mm_read_file "$dir/release.env" 65536)" || return 1
  while IFS='=' read -r k v; do
    case "$k" in
      VERIFIED) [[ "$v" == yes || "$v" == no ]] && verified="$v" ;;
      CHECKED_AT) [[ "$v" =~ ^[1-9][0-9]{0,9}$ ]] && checked="$v" ;;
    esac
  done <<<"$text"
  [[ -n "$newest" && -n "$verified" ]] || return 1
  while IFS='=' read -r k v; do
    ver="${v%% *}" rest="${v#* }"
    [[ "$ver" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || continue
    case "$k" in
      ENTRY)
        if mm_version_newer "$have" "$ver" && ! mm_version_newer "$newest" "$ver" && [[ "$rest" == breaking ]]; then
          breaking=1
        fi ;;
      NEEDS)
        if mm_version_newer "$have" "$ver" && ! mm_version_newer "$newest" "$ver" && [[ "$v" == *" "* ]] &&
           mm_release_needs_ok "$rest" && [[ "; $needs; " != *"; $rest; "* ]]; then
          needs="${needs:+$needs; }$rest"
        fi ;;
      WITHDRAWN) [[ "$v" == "$have" ]] && withdrawn=1 ;;
    esac
  done <<<"$text"
  if [[ "$withdrawn" -eq 1 ]]; then
    out="this host's ${have} is withdrawn (CHANGELOG of v${newest})"
  fi
  if mm_version_newer "$have" "$newest"; then
    if [[ "${newest%%.*}" != "${have%%.*}" ]]; then step="major"
    elif [[ "$(cut -d. -f2 <<<"$newest")" != "$(cut -d. -f2 <<<"$have")" ]]; then step="minor"
    else step="patch"; fi
    [[ "$breaking" -eq 0 ]] || step+=", Breaking"
    [[ -z "$needs" ]] || step+="; needs: $needs"
    if [[ "$verified" == yes ]]; then step+="; signature checked"; else step+="; signature not checked"; fi
    out="${out:+$out; }release v${newest} is out (${step})"
  elif mm_version_newer "$newest" "$have"; then
    # Never a step back: the check may just not have run since this version.
    [[ -z "$checked" ]] || when="$(mm_epoch_utc_short "$checked")" || when=""
    out="${out:+$out; }the release check${when:+ of $when} found v${newest} as newest, older than ${have}: not run since, or the repository is frozen or rewound"
  fi
  [[ -n "$out" ]] || return 1
  printf '%s\n' "$out"
}

# mm_release_newer <version> [state dir]: the host's release check found a
# release newer than <version> (RT-6.30), so a notice may name the installer
# for it; an older newest is never one to install.
mm_release_newer() {
  local newest
  newest="$(mm_release_newest "${2:-$(mm_state_dir)}")" && mm_version_newer "$1" "$newest"
}

# mm_release_newest <state dir>: NEWEST of release.env, the last valid line,
# read as mm_release_notice reads it.
mm_release_newest() {
  local k v newest="" text
  [[ -f "$1/release.env" && ! -L "$1/release.env" ]] || return 1
  text="$(mm_read_file "$1/release.env" 65536)" || return 1
  while IFS='=' read -r k v; do
    [[ "$k" == NEWEST && "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && newest="$v"
  done <<<"$text"
  [[ -n "$newest" ]] && printf '%s\n' "$newest"
}

# --- self-update between sessions (ADR-011 phase 3, RT-6.32) --------------------
# The registrar may offer the release keys and name the version hosts update
# themselves to, in a record signed with its key. Beside releases/ (the layout
# directory, out of XDG_STATE_HOME's reach, like release-signers):
# release-hold, which stops self-updates (--hold, --unhold). In the host state
# directory, for the notice only: release-auto.env (what the registrar named
# when last read, the keys' state, the last decision) and release-auto.log
# (one line per decision).
# shellcheck disable=SC2034 # read by the installer and the release check
CB_HOLD_FILE=release-hold CB_AUTO_FILE=release-auto.env CB_AUTO_LOG=release-auto.log

# Whether self-updates are held on the host copy in layout directory $1:
# anything named release-hold there counts, a symlink too (fail safe).
mm_release_held() {
  [[ -e "$1/$CB_HOLD_FILE" || -L "$1/$CB_HOLD_FILE" ]]
}

# mm_bounded <seconds> <command…>: run the command, its stdout and stderr as
# they are, and stop it after <seconds>: TERM to it and its children (the
# installer's EXIT trap then removes its lock and half-made release). No
# watchdog process is left behind. Its exit status, 124 when stopped.
mm_bounded() {
  local max="$1" pid end rc=0
  shift
  "$@" &
  pid=$!
  end=$((SECONDS + max))
  while kill -0 "$pid" 2>/dev/null; do
    if (( SECONDS >= end )); then
      pkill -TERM -P "$pid" 2>/dev/null || true
      kill -TERM "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
      return 124
    fi
    sleep 0.2
  done
  wait "$pid" 2>/dev/null || rc=$?
  return "$rc"
}

# mm_install_lock_live <lock dir>: whether the installer's lock (.install.lock
# beside releases/) belongs to a running installer: the pid it holds lives, or
# it holds none yet and is younger than ten minutes (an installer between its
# mkdir and writing the pid, or one from before 0.86.0). A lock whose
# installer is gone is stale (RT-6.28, RT-6.32).
mm_install_lock_live() {
  local pid
  [[ -d "$1" ]] || return 1
  pid="$(mm_read_file "$1/pid" 64 2>/dev/null | tr -cd '0-9')" || pid=""
  if [[ -n "$pid" ]]; then
    kill -0 "$pid" 2>/dev/null
  else
    [[ -z "$(find "$1" -maxdepth 0 -mmin +10 2>/dev/null)" ]]
  fi
}

# mm_registrar_release <python>: the registrar's release record, read and
# verified by the host copy's own Python (mattermost_ai_agent_bus.selfupdate,
# attest.verify_release) with MM_REGISTRAR_KEYS, from /, with an environment
# of PATH, HOME, LC_ALL, the registrar's keys and URLs and TLS and proxy settings only, stopped after
# 30 s. Its output is checked again here: MM_RR_STATUS (ok, none, failed,
# nokeys), MM_RR_WHY, MM_RR_KID, MM_RR_VERSION (x.y.z, latest or ""), MM_RR_KEYS (one
# `<type> <base64>` per line, by mm_release_parse_keys). Never fails.
# shellcheck disable=SC2034 # MM_RR_* are read by the caller
mm_registrar_release() {
  local py="$1" out="" line k v st="" keys="" bad=0
  local -a e
  MM_RR_STATUS=failed MM_RR_WHY="" MM_RR_KID="" MM_RR_VERSION="" MM_RR_KEYS=""
  if [[ -z "${MM_REGISTRAR_KEYS:-}" ]]; then
    MM_RR_STATUS=nokeys MM_RR_WHY="no registrar keys pinned (MM_REGISTRAR_KEYS): nothing taken from the registrar"
    return 0
  fi
  if [[ ! -x "$py" || -d "$py" ]]; then
    MM_RR_WHY="no Python environment in the host copy ($py)"
    return 0
  fi
  e=(HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin LC_ALL=C MM_REGISTRAR_KEYS="$MM_REGISTRAR_KEYS")
  for k in MM_REGISTER_URL CB_MM_CHAT_URL SSL_CERT_FILE SSL_CERT_DIR HTTPS_PROXY https_proxy NO_PROXY no_proxy; do
    if [[ -n "${!k:-}" ]]; then e+=("$k=${!k}"); fi
  done
  out="$(cd / && mm_bounded 30 env -i "${e[@]}" "$py" -I -m mattermost_ai_agent_bus.selfupdate \
           </dev/null 2>/dev/null | head -c 16384)" || out=""
  while IFS= read -r line; do
    k="${line%%=*}" v="${line#*=}"
    [[ "$line" == *=* ]] || continue
    case "$k" in
      STATUS) [[ -z "$st" && "$v" =~ ^(ok|none|failed|nokeys)$ ]] && st="$v" ;;
      WHY) MM_RR_WHY="$(tr -cd '[:print:]' <<<"$v" | cut -c1-200)" ;;
      KID) if [[ "$v" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then MM_RR_KID="$v"; fi ;;
      VERSION) if [[ ( "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ || "$v" == latest ) && -z "$MM_RR_VERSION" ]]; then MM_RR_VERSION="$v"; else bad=1; fi ;;
      SIGNER) keys+="$v"$'\n' ;;
    esac
  done <<<"$out"
  case "$st" in
    "") MM_RR_STATUS=failed MM_RR_WHY="the registrar's release record was not read (no answer from the host copy's Python)"; return 0 ;;
    ok) ;;
    *) MM_RR_STATUS="$st" MM_RR_VERSION=""; return 0 ;;
  esac
  if [[ "$bad" -eq 1 ]] || ! mm_release_parse_keys "the registrar's release record" "$keys" || [[ -z "$CB_REL_PARSED" ]]; then
    MM_RR_STATUS=failed MM_RR_VERSION="" MM_RR_WHY="the registrar's release record has a line out of its form; refused"
    return 0
  fi
  MM_RR_STATUS=ok MM_RR_KEYS="$CB_REL_PARSED"
}

# After mm_release_signers and an `ok` mm_registrar_release: how the keys the
# registrar offers relate to the host's: `none` (no pin yet: they would be
# pinned), `match` (the same set) or `mismatch` (refused: a person changes keys
# on the host, --replace-signers). Compared as sets of keys, by type and the
# decoded key (ssh-keygen's fingerprint), so another spelling of the same key
# (padding, order, a comment) is the same key; without ssh-keygen by text.
mm_release_key_ids() {
  local n ids
  n="$(grep -c . <<<"$1")"
  if ids="$(grep . <<<"$1" | ssh-keygen -l -f /dev/stdin 2>/dev/null | awk '{print $2, $NF}')" &&
     [[ "$(grep -c . <<<"$ids")" -eq "$n" ]]; then
    sort -u <<<"$ids"
  else
    sort -u <<<"$1"
  fi
}
mm_release_keystate() {
  if [[ "${CB_REL_FROM:-none}" == none ]]; then
    printf 'none\n'
  elif [[ "$(mm_release_key_ids "$MM_RR_KEYS")" == "$(mm_release_key_ids "$CB_REL_KEYS")" ]]; then
    printf 'match\n'
  else
    printf 'mismatch\n'
  fi
}

# mm_auto_state <state dir> KEY=value…: merge into release-auto.env (0600, one
# rename); the values are words, versions and epochs only (TARGET also
# `latest (v<x.y.z>)`, mm_release_target). For the notice.
mm_auto_state() {
  local dir="$1" f line k kv keep="" new="" tmp
  shift
  f="$dir/$CB_AUTO_FILE"
  [[ -d "$dir" && ! -L "$dir" && ! -L "$f" ]] || return 0
  for kv in "$@"; do new+="$kv"$'\n'; done
  if [[ -f "$f" ]]; then
    while IFS= read -r line; do
      k="${line%%=*}"
      [[ "$line" == *=* && "$k" =~ ^[A-Z_]+$ && $'\n'"$new" != *$'\n'"$k="* ]] || continue
      keep+="$line"$'\n'
    done < <(mm_read_file "$f" 4096 || true)
  fi
  tmp="$dir/.$CB_AUTO_FILE.$$"
  { (umask 077 && printf '%s%s' "$keep" "$new" >"$tmp") && mv -f "$tmp" "$f"; } 2>/dev/null || rm -f "$tmp"
}

# mm_auto_log <state dir> <text>: one line per self-update decision in
# release-auto.log, the newest 200 kept.
mm_auto_log() {
  local dir="$1" f tmp text
  f="$dir/$CB_AUTO_LOG"
  [[ -d "$dir" && ! -L "$dir" && ! -L "$f" ]] || return 0
  text="$(head -n1 <<<"$2" | tr -cd '[:print:]' | cut -c1-400)"
  tmp="$dir/.$CB_AUTO_LOG.$$"
  { { tail -n 199 "$f" 2>/dev/null || true; printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$text"; } >"$tmp" &&
    chmod 600 "$tmp" && mv -f "$tmp" "$f"; } 2>/dev/null || rm -f "$tmp"
}

# mm_release_auto_notice <version> <state dir> <layout dir>: what self-update
# will do for a host copy session of <version>, in plain words (RT-6.32); fails
# when there is nothing to say. The same text as release.py's auto_line().
mm_release_auto_notice() {
  local have="$1" dir="$2" layout="$3" text k v target="" shown="" keys="" out=""
  local latest_re='^latest \(v([0-9]+\.[0-9]+\.[0-9]+)\)$'
  [[ "$have" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
  if [[ -f "$dir/$CB_AUTO_FILE" && ! -L "$dir/$CB_AUTO_FILE" ]] && text="$(mm_read_file "$dir/$CB_AUTO_FILE" 4096)"; then
    while IFS='=' read -r k v; do
      case "$k" in
        TARGET)
          # `latest` alone: no tag known yet, nothing to say.
          if [[ "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then target="$v" shown="v$v"
          elif [[ "$v" =~ $latest_re ]]; then target="${BASH_REMATCH[1]}" shown="$v"
          elif [[ "$v" == latest ]]; then target="" shown=""; fi ;;
        KEYS) [[ "$v" =~ ^(none|match|mismatch|bad)$ ]] && keys="$v" ;;
      esac
    done <<<"$text"
  fi
  if mm_release_held "$layout"; then
    out="self-update held on this host (mm-agent-host-install.sh --unhold lifts it)"
  elif [[ "$keys" == mismatch ]]; then
    out="the registrar names a release key this host doesn't trust: no self-update"
  elif [[ "$keys" == bad ]]; then
    out="the release keys on this host can't be used (see release-auto.log): no self-update"
  elif [[ -n "$target" ]] && mm_version_newer "$have" "$target"; then
    out="updates itself to ${shown} when this session ends"
  fi
  [[ -n "$out" ]] || return 1
  printf '%s\n' "$out"
}

# Epoch seconds → RFC 3339 UTC / local HH:MM, on GNU and BSD date alike.
mm_epoch_rfc3339() {
  date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -r "$1" +%Y-%m-%dT%H:%M:%SZ
}
mm_epoch_utc_short() {
  date -u -d "@$1" '+%Y-%m-%d %H:%MZ' 2>/dev/null || date -u -r "$1" '+%Y-%m-%d %H:%MZ'
}
mm_epoch_hhmm() {
  date -d "@$1" +%H:%M 2>/dev/null || date -r "$1" +%H:%M
}

# Claude Code was started with the MCP server as a channel (RT-6.12): the
# server pushes bus messages into the session, so no listener is needed. The
# server finds that out itself; it counts once the agent confirmed the server's
# check (channel-<uid>.env). CB_CHANNEL_PUSH=0 turns it off. In a keyless
# session that file is on the host: /v1/me says (CB_BUS_CHANNEL, RT-6.18).
mm_channel_push() {
  case "$(printf '%s' "${CB_CHANNEL_PUSH:-}" | tr '[:upper:]' '[:lower:]')" in
    0 | false | no | off) return 1 ;;
  esac
  local f
  if mm_bus_keyless; then
    [[ -n "${CB_BUS_CHANNEL:-}" ]] || mm_bus_me || return 1
    [[ "${CB_BUS_CHANNEL:-0}" == 1 ]]
    return
  fi
  f="$(mm_bot_state_file channel "$(mm_state_key "${1:-}")")" && [[ -f "$f" ]]
}

# Lines for eval. With credentials from an fd (the corral host hooks) the token
# lines are plain assignments: the caller keeps the token in a variable that
# no process it starts inherits (arc42 §7.3). For the shell CLI they export.
mm_emit_session_exports() {
  local x=export n v
  [[ "${CB_CREDS_FROM_FD:-0}" != 1 ]] || x=""
  # Each value under its new name only, the old names unset (#169, since 0.106.0).
  printf 'unset MM_CHAT_URL MATTERMOST_URL MM_BOT_USERNAME MM_BOT_USER_ID MM_BOT_TOKEN MATTERMOST_TOKEN MM_AGENT_SESSION_FILE\n'
  printf 'export CB_MM_CHAT_URL=%q\n' "${CB_MM_CHAT_URL:-}"
  printf 'export MM_REG_BOT_NAME=%q\n' "${MM_REG_BOT_NAME:-}"
  for n in USERNAME USER_ID; do
    v="CB_MM_BOT_${n}"
    printf 'export CB_MM_BOT_%s=%q\n' "$n" "${!v:-}"
  done
  printf 'export MM_AGENT_PREFIX=%q\n' "$(mm_agent_prefix)"
  printf '%sCB_MM_BOT_TOKEN=%q\n' "${x:+$x }" "${CB_MM_BOT_TOKEN:-}"
  v="$(mm_session_file)"
  printf 'export CB_AGENT_SESSION_FILE=%q\n' "$v"
  # The registrar's signed owner claim (RT-6.24), only when it sent one.
  [[ -z "${MM_BOT_ATTESTATION:-}" ]] || printf 'export MM_BOT_ATTESTATION=%q\n' "$MM_BOT_ATTESTATION"
}

# A registrar attestation has the shape of a compact JWS: three base64url
# segments, at most 8192 characters (RT-6.24; the MCP server checks the rest).
mm_attestation_shape() {
  [[ ${#1} -le 8192 && "$1" =~ ^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$ ]]
}

mm_write_session_file() {
  local f
  f="$(mm_session_file)" || return 1
  umask 077
  mkdir -p "$(dirname "$f")"
  cat >"$f" <<EOF
# ephemeral session — do not commit
CB_MM_CHAT_URL=${CB_MM_CHAT_URL:-}
MM_CHAT_URL=${CB_MM_CHAT_URL:-}
MM_REG_BOT_NAME=${MM_REG_BOT_NAME:-}
CB_MM_BOT_USERNAME=${CB_MM_BOT_USERNAME:-}
MM_BOT_USERNAME=${CB_MM_BOT_USERNAME:-}
MM_AGENT_PREFIX=$(mm_agent_prefix)
CB_MM_BOT_USER_ID=${CB_MM_BOT_USER_ID:-}
MM_BOT_USER_ID=${CB_MM_BOT_USER_ID:-}
${MM_BOT_ATTESTATION:+MM_BOT_ATTESTATION=${MM_BOT_ATTESTATION}}
CB_MM_BOT_TOKEN=${CB_MM_BOT_TOKEN:-}
MM_BOT_TOKEN=${CB_MM_BOT_TOKEN:-}
MATTERMOST_URL=${CB_MM_CHAT_URL:-}
MATTERMOST_TOKEN=${CB_MM_BOT_TOKEN:-}
CB_MM_TEAM=${CB_MM_TEAM:-}
MM_TEAM=${CB_MM_TEAM:-}
CB_MM_CHANNEL=${CB_MM_CHANNEL:-}
MM_CHANNEL=${CB_MM_CHANNEL:-}
${CB_MM_PROJECT_CHANNEL:+CB_MM_PROJECT_CHANNEL=${CB_MM_PROJECT_CHANNEL}}
${CB_MM_PROJECT_CHANNEL:+MM_PROJECT_CHANNEL=${CB_MM_PROJECT_CHANNEL}}
EOF
}

# --- corral sessions kept for `claude --continue` (RT-6.18 steps 9–10) ---------
# postEnd keeps the bot of a Claude session that may be resumed: its session
# file stays in the host state dir, marked CB_SERVER_ENDED=<epoch s>,
# CB_KEPT_WORKDIR=<key of the real workdir> and CB_KEPT_CLAUDE_SID=<key of the
# Claude session id>, and its state directory hosted/<session>/ stays with it.
# Only keys (sha1, 16 hex digits): the workdir and the session id are never
# used as paths on the host.

# The grace period of a kept bot: CB_SESSION_KEEP_SEC, default 24 h.
mm_keep_sec() {
  local k="${CB_SESSION_KEEP_SEC:-86400}"
  [[ "$k" =~ ^[0-9]+$ ]] || k=86400
  printf '%s' "$k"
}

# sha1 of a string, the first 16 hex digits (session_file.py keys the same way).
mm_key16() { printf '%s' "$1" | { sha1sum 2>/dev/null || shasum; } | cut -c1-16; }

# The key of a workdir: its real path, else the path as given.
mm_workdir_key() {
  local real
  [[ -n "${1:-}" ]] || return 1
  real="$(cd -P "$1" 2>/dev/null && pwd -P)" || real="$1"
  mm_key16 "$real"
}

# When a kept corral session ended (epoch s). Only a file with both marks is
# one; anything else fails.
mm_kept_ended() {
  local ended
  [[ -f "$1" && ! -L "$1" ]] || return 1
  ended="$(mm_kv "$1" CB_SERVER_ENDED MM_SERVER_ENDED)"
  [[ "$ended" =~ ^[0-9]+$ ]] && grep -Eq '^(CB|MM)_KEPT_WORKDIR=[0-9a-f]{16}$' "$1" || return 1
  printf '%s' "$ended"
}

# How corral started the agent, best effort (RT-6.18 step 10): corral's own
# command line (its pid is the hook's parent), the words after its first
# `--`, which corral passes to the agent. Prints `continue` (-c, --continue)
# or `resume <id>` (-r <id>, --resume <id>, --resume=<id>); nothing for a
# plain start, the resume picker (no id), --fork-session, or more than one of
# them. Fails when the command line cannot be read. corral does not document
# its command line for hooks; a CORRAL_AGENT_ARGS of its own would replace this.
mm_corral_resume() {
  local line t mode="" id="" after=0 want=0 n=0 idre='^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'
  local -a words
  [[ "${1:-}" =~ ^[0-9]+$ ]] || return 1
  line="$(ps -ww -o args= -p "$1" 2>/dev/null)" && [[ -n "$line" ]] || return 1
  read -r -a words <<<"$line"
  for t in "${words[@]}"; do
    if (( ! after )); then
      [[ "$t" != -- ]] || after=1
      continue
    fi
    if (( want )); then
      want=0
      [[ "$t" =~ $idre ]] || return 0      # --resume without an id: the picker
      mode=resume id="$t" n=$((n + 1))
      continue
    fi
    case "$t" in
      -c|--continue) mode=continue n=$((n + 1)) ;;
      -r|--resume) want=1 ;;
      --resume=*)
        t="${t#--resume=}"
        [[ "$t" =~ $idre ]] || return 0
        mode=resume id="$t" n=$((n + 1)) ;;
      --fork-session) return 0 ;;
    esac
  done
  (( ! want && n == 1 )) || return 0
  if [[ "$mode" == resume ]]; then printf 'resume %s' "$id"; else printf 'continue'; fi
}

# The kept session a start may take over (RT-6.18 step 10), of this workdir
# (key $2): with `continue` the one that ended last, with `resume` the one
# kept for that Claude session (key $4). Prints its file.
mm_kept_candidate() {
  local dir="$1" wkey="$2" mode="$3" skey="${4:-}" f ended best="" best_at=-1
  for f in "$dir"/*.env; do
    ended="$(mm_kept_ended "$f")" || continue
    [[ "$(mm_kv "$f" CB_KEPT_WORKDIR MM_KEPT_WORKDIR)" == "$wkey" ]] || continue
    if [[ "$mode" == resume ]]; then
      [[ -n "$skey" && "$(mm_kv "$f" CB_KEPT_CLAUDE_SID MM_KEPT_CLAUDE_SID)" == "$skey" ]] || continue
    fi
    if (( ended > best_at )); then best="$f" best_at="$ended"; fi
  done
  [[ -n "$best" ]] || return 1
  printf '%s' "$best"
}

# Unregister the bot of a session file with the file's own token, which the
# registrar always accepts for it; when the registrar refuses that token and
# Mattermost does too, the bot is gone already (mm_token_gone). Either way the
# file goes, and with it the
# session's host state directory (hosted/<file name>/). Returns 0 unregistered,
# 2 gone already, 1 failed (the reason on stdout). The file is loaded in a
# subshell, so one bot's values never reach the next. Needs BIN.
mm_unregister_session_file() {
  local f="$1" name="$2" err rc=0 d
  # shellcheck disable=SC2030,SC2031
  err="$( (
      mm_env_set CB_AGENT_SESSION_FILE MM_AGENT_SESSION_FILE "$f"
      mm_load_session_file >/dev/null 2>&1 || exit 1
      export -n CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN
      mm_unregister_with mm_with_token "$name" && exit 0
      if mm_token_gone "$MM_UNREG_HTTP"; then exit 2; fi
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
mm_restore_claims() {
  local dir="$1" f pid orig uid
  for f in "$dir"/.*.env.taken-*; do
    [[ -f "$f" && ! -L "$f" ]] || continue
    pid="${f##*.taken-}"
    [[ "$pid" =~ ^[0-9]+$ ]] || continue
    ! kill -0 "$pid" 2>/dev/null || continue
    # It got as far as this session's file: the bot is in use, the claim is
    # only a copy and must never be reaped as kept.
    uid="$(mm_kv "$f" CB_MM_BOT_USER_ID MM_BOT_USER_ID)"
    if [[ "$uid" =~ ^[a-z0-9]{26}$ ]] && grep -Eqx "(CB_)?MM_BOT_USER_ID=${uid}" "$dir"/*.env 2>/dev/null; then
      rm -f "$f"
      continue
    fi
    orig="${f%.taken-*}"
    orig="${dir}/${orig##*/.}"
    if [[ ! -e "$orig" ]]; then mv "$f" "$orig" 2>/dev/null || true; fi
  done
}

# Reap what kept corral sessions left in a state dir (RT-6.18 step 10): claims
# of dead starts go back (mm_restore_claims); a kept bot whose grace period is
# over is unregistered with its own token, its file and state directory
# removed. Notes on stderr. mm-agent-sweep.sh does the same per file.
mm_reap_kept() {
  local dir="$1" keep now f ended name why rc
  keep="$(mm_keep_sec)"
  now="$(date +%s)"
  mm_restore_claims "$dir"
  for f in "$dir"/*.env; do
    ended="$(mm_kept_ended "$f")" || continue
    (( now - ended >= keep )) || continue
    name="$(sed -n 's/^MM_REG_BOT_NAME=//p' "$f" | head -n1)"
    [[ -n "$name" ]] || continue
    rc=0
    why="$(mm_unregister_session_file "$f" "$name")" || rc=$?
    case "$rc" in
      0) echo "mm-bus: unregistered ${name}, kept for claude --continue since $(( (now - ended) / 3600 )) h" >&2 ;;
      2) echo "mm-bus: ${name}, kept for claude --continue, is gone already; removed its file" >&2 ;;
      *) echo "mm-bus: WARNING: could not unregister ${name}, kept past its grace period: ${why}" >&2 ;;
    esac
  done
}
