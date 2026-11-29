#!/usr/bin/env bash
# corral preStart hook: register an ephemeral Mattermost bot for this session —
# or, for `claude --continue` / `--resume <id>`, take over the one postEnd kept
# — start the session's MCP server on the host and hand the sandbox its
# endpoints.
#
# Runs on the HOST, outside the sandbox. That is the whole point: MM_REG_SECRET
# and the bot token stay here (RT-6.18). The sandbox gets the bot's names, the
# channels and a per-session key for the host process, never a credential.
#
# stdout is reserved for corral's contribution interface — exactly one JSON
# object, or nothing. Every human-readable line goes to stderr.
#
# Spec: RT-6.1 and RT-6.18 in docs/arc42/06-runtime-view.md.
set -euo pipefail

# No credential in any process environment (arc42 §7.3): on macOS a sandbox can
# read the initial environment of every process of this user. One that arrived
# in ours stays visible in this process, but no child gets it: the token comes
# from the registration, the secret goes to helpers on an fd only.
unset CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN CDPATH
export -n MM_REG_SECRET 2>/dev/null || true

# --- what a sandbox can write (arc42 §7.1, §7.3) -------------------------------
# Every corral home, ~/.claude (the homes share it), the session's workdir and
# corral's temporary directories; a path that is not absolute or has a . or ..
# component counts as one, too. Compared without regard to case, as macOS
# volumes do: ~/.CLAUDE is ~/.claude there. Same as mm_sandbox_can_write in
# bin/mm-agent-lib.sh, inline: nothing of the tree is sourced before the check.
shopt -s nocasematch
sandbox_dirs=(/tmp/corral- /private/tmp/corral-)
for r in "$HOME/.cache/corral" "$HOME/.claude" "${CORRAL_WORKDIR:-}" "${TMPDIR:-}"; do
  [[ -n "$r" && ( "$r" != "${TMPDIR:-}" || "$r" == *corral* ) ]] || continue
  sandbox_dirs+=("${r%/}/")
  if real="$(cd -P "$r" 2>/dev/null && pwd -P)"; then sandbox_dirs+=("$real/"); fi
done
sandbox_can_write() {
  local d
  [[ "$1" == /* && "$1/" != */../* && "$1/" != */./* ]] || return 0
  for d in "${sandbox_dirs[@]}"; do [[ "$1/" == "$d"* ]] && return 0; done
  return 1
}
# Commands only from absolute PATH entries no sandbox can write, and from /:
# the workdir is the sandbox's (a `.` or relative entry would find its curl).
path_rest="${PATH:-}:" safe_path=""
while [[ -n "$path_rest" ]]; do
  e="${path_rest%%:*}" path_rest="${path_rest#*:}"
  sandbox_can_write "${e%/}" || safe_path="${safe_path:+$safe_path:}$e"
done
export PATH="${safe_path:-/usr/bin:/bin:/usr/sbin:/sbin}"
self="$0"
[[ "$self" == /* ]] || self="$PWD/$self"
START_DIR="$PWD"
cd /

log() { echo "mm-bus: $*" >&2; }

REGISTERED=0
HOST_STARTED=0  # 1 once the host process was launched (unregister_again)
# Fail closed: no bus for this session. The bot goes again (its session file
# stays only when that fails, for postEnd or the sweep to retry); the sandbox
# learns why (CB_BUS_UNAVAILABLE, the note) and gets nothing else.
no_bus() {
  local why="$1"
  log "no bus for this session, the token stays on the host: ${why}"
  if [[ "$REGISTERED" -eq 1 ]]; then
    mm_with_token "$BIN/mm-agent-status.sh" offline >/dev/null 2>&1 || true
    if unregister_again; then
      rm -f "$CB_AGENT_SESSION_FILE"
    else
      log "WARNING: could not unregister ${NAME} again: ${MM_UNREG_WHY}; postEnd retries"
    fi
  fi
  rm -f "${HOST_READY:-}"
  CB_BUS_UNAVAILABLE="$why" jq -nc \
    --arg note "The AI agent bus is off in this session: ${why}. The bot token stays on the host, so there is no bus here: do not register a bot or look for a token. Tell your human." \
    --arg status "no bus: ${why}" \
    '{corralContributionVersion: 1, env: {CB_BUS_UNAVAILABLE: env.CB_BUS_UNAVAILABLE, MM_BUS_UNAVAILABLE: env.CB_BUS_UNAVAILABLE},
      agentNotes: [$note], status: [$status]}'
  exit 0
}

# --- where this hook runs from (arc42 §7.1) ------------------------------------
# It runs on the host with the registration secret and starts the session's MCP
# server with the bot token, so nothing of its tree may be in a sandbox's reach.
# corral approves only this file by content; what it sources and starts is the
# tree around it. Checked here, inline, before anything of that tree is sourced
# or run: the path corral ran, every symlink on the way to this file, the real
# tree and the Python it would start (and its symlinks) must all lie outside
# every place a sandbox can write (sandbox_can_write above: the corral homes,
# ~/.claude with the plugin's marketplace clone and cache, the session's
# workdir, corral's temporary directories). A symlink in such a place could be
# pointed at another tree. Each step is checked as written (no `..`) and with
# its directory resolved, so neither `..` through a symlink nor a change of
# case gets past it.
seen=()
while :; do
  d="$(cd -P "$(dirname "$self")" 2>/dev/null && pwd -P)" || d=""
  seen+=("$self" "$d")
  [[ -L "$self" && "${#seen[@]}" -lt 80 ]] || break
  link="$(readlink "$self")"
  [[ "$link" == /* ]] || link="$(dirname "$self")/$link"
  self="$link"
done
ROOT="$(cd -P "$(dirname "$self")/../.." && pwd -P)"
BIN="$ROOT/bin"
HOST_PY="$ROOT/mcp/.venv/bin/python"
seen+=("$ROOT")
# The Python's symlinks may go through `..` (Homebrew's do): each by its
# resolved directory.
py="$HOST_PY" hops=0
while :; do
  if d="$(cd -P "$(dirname "$py")" 2>/dev/null && pwd -P)"; then seen+=("$d"); fi
  [[ -L "$py" && "$hops" -lt 40 ]] || break
  link="$(readlink "$py")"
  [[ "$link" == /* ]] || link="$(dirname "$py")/$link"
  py="$link" hops=$((hops + 1))
done
unsafe=""
for p in "${seen[@]}"; do
  if sandbox_can_write "$p"; then unsafe="${p:-$0}"; fi
done
shopt -u nocasematch
if [[ -n "$unsafe" ]]; then
  no_bus "the host hooks run from ${unsafe}, which a sandbox can change — install them from a reviewed clone with bin/mm-agent-host-install.sh and point corral's exec at ~/.local/share/mm-agent-bus/current.hooks/"
fi

# shellcheck source=../../bin/mm-agent-lib.sh
CB_ENV_DEFER=1 source "$BIN/mm-agent-lib.sh"
# Old and new names of one setting that differ, or an old name set without its
# new one (#169, no longer read since 0.106.0): no bus, and the reason names
# both (never a value).
[[ -z "$CB_ENV_ERR" ]] || no_bus "$CB_ENV_ERR"

# Unregister the bot this run registered: with its own token first, which the
# registrar always accepts for it, then with the registration secret; on
# failure MM_UNREG_WHY says why for each (no credential in it). Once the host
# process was started, it may have unregistered the bot first (its exit work on
# SIGTERM): then a token both the registrar and Mattermost refuse counts as
# done (mm_unregister_or_gone, RT-6.1 step 7). Logs what it did on success.
unregister_again() {
  local rc=0
  if [[ "$HOST_STARTED" -eq 1 ]]; then
    mm_unregister_or_gone "$NAME" || rc=$?
  else
    mm_unregister_bot "$NAME" || rc=$?
  fi
  case "$rc" in
    0) log "unregistered ${NAME} again" ;;
    2) log "${NAME} unregistered already (by its MCP server)" ;;
    *) return 1 ;;
  esac
}

# Version only: the installed plugins include the corral homes, which a sandbox
# writes, so the notice names no plugin path; the only path it names is this
# host copy's own installer ($ROOT, checked above), never the plugin's.
if command -v jq >/dev/null 2>&1 && want="$(mm_newest_plugin_version)" &&
   mm_version_newer "$(mm_tree_version "$ROOT")" "$want"; then
  log "host hooks are $(mm_tree_version "$ROOT"), plugin ${want} is installed (this host copy: $(mm_release_kind "$ROOT")) — install the signed release with the host copy's installer: $ROOT/bin/mm-agent-host-install.sh --release v<version> (RT-6.29)"
fi

# --- wanted at all? ----------------------------------------------------------
# Decided before the secret is read: a session that will not register has no
# business touching it.
if ! why="$(mm_registration_wanted)"; then
  log "no bot for this session: ${why}"
  exit 0
fi

# --- secret, gopass preferred ------------------------------------------------
# gopass: the secret then lives in no environment and no config file; here it
# is a variable this hook does not export (arc42 §7.3).
if [[ -n "${MM_REG_SECRET_GOPASS:-}" ]] && command -v gopass >/dev/null 2>&1; then
  if ! MM_REG_SECRET="$(gopass show -o "$MM_REG_SECRET_GOPASS" 2>/dev/null)" || [[ -z "$MM_REG_SECRET" ]]; then
    log "gopass could not read '$MM_REG_SECRET_GOPASS' — no bot for this session"
    exit 0
  fi
elif [[ -n "${MM_REG_SECRET:-}" ]]; then
  log "WARNING: MM_REG_SECRET comes from the login environment, where other corral sandboxes can read it (arc42 §7.3) — keep it in gopass and set MM_REG_SECRET_GOPASS instead"
else
  # No bus configured on this machine. Stay out of the way rather than failing
  # every corral run.
  exit 0
fi

if [[ -z "${CB_MM_CHAT_URL:-}" ]]; then
  log "CB_MM_CHAT_URL is not set — no bot for this session"
  exit 0
fi

# The session's MCP server runs from this tree, on the host (RT-6.18): without
# its Python environment there is nothing to keep the token, so no bot at all.
[[ -x "$HOST_PY" ]] ||
  no_bus "the MCP server has no Python environment on the host (${ROOT}/mcp/.venv) — rerun bin/mm-agent-host-install.sh (needs uv), then restart the session"

# A stale environment is no bus either (ADR-007 amendment step 3, RT-6.18 step 1):
# the host process runs from this copy's environment, whose package may be older
# than the copy (a `git pull` without the installer). The environment is an
# editable install, so the version of its distribution metadata (written when
# `uv sync` ran) is the one to compare, not the source tree's. The host process
# reads no installed_plugins.json, which a sandbox can write, so the copy is
# compared with its own environment. Only an older environment is stale;
# unreadable or no version: not checked.
env_ver="$(cd "$ROOT/mcp" && env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin LANG=C \
  "$HOST_PY" -I -c 'import importlib.metadata as m; print(m.version("mattermost-ai-agent-bus"))' </dev/null 2>/dev/null | head -n 1)" || env_ver=""
tree_ver="$(mm_tree_version "$ROOT")"
if [[ "$env_ver" =~ ^[0-9]+(\.[0-9]+)*$ && "$tree_ver" =~ ^[0-9]+(\.[0-9]+)*$ ]] && mm_version_newer "$env_ver" "$tree_ver"; then
  no_bus "stale: the Python environment of the host copy (${ROOT}/mcp/.venv) is ${env_ver}, the host copy is ${tree_ver} — rerun bin/mm-agent-host-install.sh, then restart the session"
fi

# --- identity ----------------------------------------------------------------
# Two names, two audiences:
#   NAME    the username without the registrar's prefix ("agent-" by default).
#           Must satisfy mm_validate_short_name: 3–32 chars, lowercase
#           alnum/hyphen, starting and ending alphanumeric. Shaped
#           host-project-session so a human can tell at a glance which machine
#           and checkout a bot belongs to.
#   DISPLAY free-form, this is what people actually read in the channel list.
slugify() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' \
    | sed -e 's/--*/-/g' -e 's/^-//' -e 's/-$//'
}

host_raw="$(hostname -s 2>/dev/null || hostname 2>/dev/null || echo host)"
HOST="$(slugify "${host_raw%%.*}")"
PROJECT_RAW="$(basename "${CORRAL_WORKDIR:-$START_DIR}")"
PROJECT="$(slugify "$PROJECT_RAW")"
SID="$(slugify "${CORRAL_SESSION_ID:-$$}")"
SID="${SID##*-}"            # the trailing segment is the distinctive part
SID="${SID:0:6}"

# Budget 24 chars so "agent-<name>" stays comfortably short in the UI: keep the
# session suffix whole (it is what makes the name unique) and trim the rest.
NAME="$(printf '%s-%s-%s' "${HOST:0:8}" "${PROJECT:0:9}" "${SID:-0}")"
NAME="$(slugify "$NAME")"
NAME="${NAME:0:24}"
while [[ "$NAME" == *- ]]; do NAME="${NAME%-}"; done   # must end alphanumeric
[[ ${#NAME} -ge 3 ]] || NAME="cc-session"

DISPLAY="Claude Code · ${PROJECT_RAW} @ ${host_raw%%.*}"

# One session file per corral session; the shared default would be clobbered by
# concurrent sessions.
# Host files are named by SESSION_KEY: corral's session id when it is a safe
# file name, else this hook's pid.
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/mm-agent-bus"
# The session files hold the bot's token, a kept one for up to a day after its
# session (RT-6.18 step 9): never in a directory a sandbox can change.
shopt -s nocasematch
if sandbox_can_write "$STATE_DIR"; then
  shopt -u nocasematch
  no_bus "the state directory ${STATE_DIR} is one a sandbox can change — set XDG_STATE_HOME to a directory outside the corral homes and workdirs"
fi
shopt -u nocasematch
mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"
# The newest release the host's release check verified (RT-6.30), from its
# state file in this directory; a notice only, nothing is installed.
# The installer only for a newer release: an older newest is no step to take.
if note="$(mm_release_notice "$(mm_tree_version "$ROOT")" "$STATE_DIR" 2>/dev/null)"; then
  if mm_release_newer "$(mm_tree_version "$ROOT")" "$STATE_DIR"; then
    log "${note}; this host copy: $(mm_tree_version "$ROOT"), $(mm_release_kind "$ROOT") — a human installs it with the host copy's installer: $ROOT/bin/mm-agent-host-install.sh --release v<version> (RT-6.30)"
  else
    log "${note}; this host copy: $(mm_tree_version "$ROOT"), $(mm_release_kind "$ROOT") (RT-6.30)"
  fi
fi
# What self-update does when this session ends (RT-6.32): only for a release
# of the host copy's layout, from release-auto.env and the hold beside releases/.
if [[ "$(basename "$(dirname "$ROOT")")" == releases ]] &&
   note="$(mm_release_auto_notice "$(mm_tree_version "$ROOT")" "$STATE_DIR" "$(dirname "$(dirname "$ROOT")")" 2>/dev/null)"; then
  log "${note} (RT-6.32)"
fi
SESSION_KEY="${CORRAL_SESSION_ID:-$$}"
[[ "$SESSION_KEY" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]] || SESSION_KEY="$$"
mm_env_set CB_AGENT_SESSION_FILE MM_AGENT_SESSION_FILE "${STATE_DIR}/${SESSION_KEY}.env"
# The host process's own state directory, chosen here: never one the sandbox
# names (RT-6.18 step 1).
HOSTED_DIR="${STATE_DIR}/hosted/${SESSION_KEY}"
mkdir -p "$STATE_DIR/hosted"
chmod 700 "$STATE_DIR/hosted"

# ps prints a start time with padding; one form for comparing.
proc_start() { ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' | sed -e 's/^ //' -e 's/ $//'; }

# A host process outlives its session only when corral was killed (no postEnd)
# and its own watchdog failed too. Stop it; its exit work unregisters the bot.
# Pid reuse: only a process that started when the one recorded did. Then the
# files of ended sessions: readiness files, logs after a day, state directories
# after an hour (their process removes them itself; these are a crash's). A
# kept session's (RT-6.18 step 9) has its session file, or a claim on it.
sweep_host_processes() {
  local f base hpid hstart cpid d
  shopt -s nullglob
  for f in "$STATE_DIR"/*.env; do
    [[ "$f" != "$CB_AGENT_SESSION_FILE" ]] || continue
    hpid="$(mm_kv "$f" CB_BUS_HOST_PID MM_BUS_HOST_PID)"
    [[ "$hpid" =~ ^[0-9]+$ ]] || continue
    cpid="$(mm_kv "$f" CB_SESSION_PID MM_SESSION_PID)"
    if [[ "$cpid" =~ ^[0-9]+$ ]] && kill -0 "$cpid" 2>/dev/null; then continue; fi
    hstart="$(mm_kv "$f" CB_BUS_HOST_START MM_BUS_HOST_START)"
    if [[ -n "$hstart" ]] && kill -0 "$hpid" 2>/dev/null && [[ "$(proc_start "$hpid")" == "$hstart" ]]; then
      kill -TERM "$hpid" 2>/dev/null && log "stopped the MCP server of ended session $(basename "$f" .env) (pid ${hpid})"
    fi
  done
  for f in "$STATE_DIR"/*.host.json "$STATE_DIR"/*.host.log; do
    base="${f%.host.*}"
    [[ -f "${base}.env" ]] && continue
    if [[ "$f" == *.json ]] || [[ -n "$(find "$f" -mmin +1440 2>/dev/null)" ]]; then rm -f "$f"; fi
  done
  for d in "$STATE_DIR"/hosted/*; do
    [[ -d "$d" && ! -L "$d" ]] || continue
    [[ -f "$STATE_DIR/$(basename "$d").env" ]] && continue
    compgen -G "$STATE_DIR/.$(basename "$d").env.taken-*" >/dev/null && continue
    [[ -n "$(find "$d" -maxdepth 0 -mmin +60 2>/dev/null)" ]] && rm -rf "$d"
  done
  # The release of a session that ended without postEnd (RT-6.28); a starting
  # one's has no session file yet, hence the hour.
  for f in "$STATE_DIR"/*.release; do
    [[ -f "${f%.release}.env" ]] && continue
    [[ -n "$(find "$f" -mmin +60 2>/dev/null)" ]] && rm -f "$f"
  done
  shopt -u nullglob
}

sweep_host_processes
# Kept bots past CB_SESSION_KEEP_SEC go, with their own token (RT-6.18 step 10).
mm_reap_kept "$STATE_DIR"

# --- the release this session runs (RT-6.28) ---------------------------------
# ROOT is the release current pointed at when corral started this hook. The
# host process runs from it until the session ends; corral's postEnd, the
# dispatcher (mm-hook-dispatch.sh), runs this release's stop hook, and the
# installer removes no release a session records. corral skips a postEnd hook
# whose file changed during the session: exec at current/… changes with every
# switch, the dispatcher does not.
if [[ -z "${CB_BUS_HOOK_DISPATCH:-}" && "$(basename "$(dirname "$ROOT")")" == releases ]]; then
  log "corral runs the host hooks from current/; point its exec at ~/.local/share/mm-agent-bus/current.hooks/mm-session-start.sh and mm-session-stop.sh, else a switch of current during a session makes corral skip its postEnd (RT-6.28)"
fi
unset CB_BUS_HOOK_DISPATCH MM_BUS_HOOK_DISPATCH
if ! { rel_tmp="$(umask 077 && mktemp "${STATE_DIR}/.${SESSION_KEY}.release.XXXXXX")" &&
       printf '%s\n' "$ROOT" >"$rel_tmp" && mv -f "$rel_tmp" "${STATE_DIR}/${SESSION_KEY}.release"; }; then
  log "WARNING: could not record this session's release; postEnd ends it with the current one; the installer then knows this session only by its session file and may remove its release"
fi

# --- take over a kept bot (RT-6.18 step 10) -----------------------------------
# A Claude Code start with --continue or --resume <id> takes over the bot
# postEnd kept (step 9) for this workdir: same name, threads, DMs and state
# directory, no registration. Which way corral started the agent only corral's
# own command line tells (mm_corral_resume); when it cannot be read, or names
# neither, the start registers a new bot as before — never by the workdir
# alone. Only an ended, kept file is a candidate, so a session that still runs
# never loses its bot. The claim is one rename: of two starts, the one that
# loses it registers. The token stays in this shell, unexported.
TAKEN="" KEPT_SID=""
take_over() {
  local how wkey cand old claim line key val tmp from
  [[ "${CORRAL_AGENT:-}" == claude ]] || return 1
  if ! how="$(mm_corral_resume "$PPID")"; then
    log "could not read corral's command line — registering a new bot (a resumed session gets one, too)"
    return 1
  fi
  [[ -n "$how" ]] || return 1
  wkey="$(mm_workdir_key "${CORRAL_WORKDIR:-}")" || return 1
  if [[ "$how" == continue ]]; then
    cand="$(mm_kept_candidate "$STATE_DIR" "$wkey" continue)" || {
      log "no bot kept in this workdir to continue with — registering a new one"; return 1; }
  else
    KEPT_SID="$(mm_key16 "${how#resume }")"
    cand="$(mm_kept_candidate "$STATE_DIR" "$wkey" resume "$KEPT_SID")" || {
      log "no bot kept for that session in this workdir — registering a new one"; return 1; }
  fi
  old="$(basename "$cand" .env)"
  claim="${STATE_DIR}/.${old}.env.taken-$$"
  if ! mv "$cand" "$claim" 2>/dev/null; then
    log "another start took the kept bot over first — registering a new one"
    return 1
  fi
  [[ "$how" != continue ]] || KEPT_SID="$(mm_kv "$claim" CB_KEPT_CLAUDE_SID MM_KEPT_CLAUDE_SID)"
  # The bot's identity only: channels and settings are this start's own.
  # Each key under its new name or its old one, the new one first (#169).
  CB_MM_BOT_TOKEN="$(mm_kv "$claim" CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN)"
  MM_BOT_ATTESTATION="$(mm_kv "$claim" MM_BOT_ATTESTATION)"
  MM_REG_BOT_NAME="$(mm_kv "$claim" MM_REG_BOT_NAME)"
  CB_MM_BOT_USERNAME="$(mm_kv "$claim" CB_MM_BOT_USERNAME MM_BOT_USERNAME)"
  CB_MM_BOT_USER_ID="$(mm_kv "$claim" CB_MM_BOT_USER_ID MM_BOT_USER_ID)"
  kept_prefix="$(mm_kv "$claim" MM_AGENT_PREFIX)"
  MM_BOT_TOKEN="$CB_MM_BOT_TOKEN"
  unset MATTERMOST_TOKEN
  export -n CB_MM_BOT_TOKEN MM_BOT_TOKEN
  if [[ -z "$CB_MM_BOT_TOKEN" || -z "$MM_REG_BOT_NAME" || ! "$CB_MM_BOT_USER_ID" =~ ^[a-z0-9]{26}$ ]]; then
    log "the kept bot's file is incomplete — registering a new bot"
    mv "$claim" "$cand" 2>/dev/null || true
    CB_MM_BOT_TOKEN="" KEPT_SID=""
    return 1
  fi
  # Its token still accepted? A 401 means the bot is gone; unreachable now
  # means most likely still good (as RT-6.10 step 5).
  if mm_api GET "/api/v4/users/me" && [[ "$CB_MM_API_STATUS" == 401 ]]; then
    log "the kept bot ${MM_REG_BOT_NAME} is gone (its token is rejected) — registering a new one"
    rm -f "$claim"
    from="${STATE_DIR}/hosted/${old}"
    if [[ -d "$from" && ! -L "$from" ]]; then rm -rf "$from"; fi
    CB_MM_BOT_TOKEN="" KEPT_SID=""
    return 1
  fi
  # Its state directory (asks, read watermark, crown lease, threads,
  # counters) becomes this session's: a real directory of this user only.
  from="${STATE_DIR}/hosted/${old}"
  if [[ -d "$from" && ! -L "$from" ]]; then
    if [[ -e "$HOSTED_DIR" || -L "$HOSTED_DIR" ]]; then rm -rf "$HOSTED_DIR"; fi
    mv "$from" "$HOSTED_DIR" 2>/dev/null ||
      log "WARNING: could not move the kept bot's state directory; it starts with an empty one"
  fi
  # This session's file, 0600, without the marks and the old session's
  # process; then the claim goes.
  if ! tmp="$(umask 077 && mktemp "${STATE_DIR}/.${SESSION_KEY}.env.XXXXXX")" ||
     ! grep -Ev '^(CB|MM)_(BUS_HOST_[A-Z_]*|SESSION_PID|SERVER_ENDED|KEPT_[A-Z_]*)=' "$claim" >"$tmp" ||
     ! mv -f "$tmp" "$CB_AGENT_SESSION_FILE"; then
    [[ -z "${tmp:-}" ]] || rm -f "$tmp"
    log "could not write the session file — leaving the kept bot as it was, registering a new one"
    mv "$claim" "$cand" 2>/dev/null || true
    CB_MM_BOT_TOKEN="" KEPT_SID=""
    return 1
  fi
  rm -f "$claim"
  [[ -z "$kept_prefix" ]] || MM_AGENT_PREFIX="$kept_prefix"
  mm_env_set CB_MM_BOT_USERNAME MM_BOT_USERNAME "$CB_MM_BOT_USERNAME"
  mm_env_set CB_MM_BOT_USER_ID MM_BOT_USER_ID "$CB_MM_BOT_USER_ID"
  export MM_REG_BOT_NAME MM_AGENT_PREFIX
  # The registrar's signed claim is no secret (RT-6.24): it goes to the host
  # process with the bus settings, as after a registration.
  if [[ -n "$MM_BOT_ATTESTATION" ]]; then export MM_BOT_ATTESTATION; else unset MM_BOT_ATTESTATION; fi
  NAME="$MM_REG_BOT_NAME"
  TAKEN="$CB_MM_BOT_USERNAME"
  log "taking over ${CB_MM_BOT_USERNAME}, kept for claude ${how%% *}"
}

# --- register ----------------------------------------------------------------
# Capture the lines from stdout; the script's own diagnostics are on stderr and
# pass through to corral's banner untouched. Every helper gets its credential
# on fd 3 (mm_with_secret, mm_with_token), never in its environment or argv
# (arc42 §7.3); the token comes back as a plain assignment, not exported.
# Only this registration's attestation reaches the host process (RT-6.24):
# the export lines carry one when the registrar sent it.
# Plan B piece 14a (RT-6.18 step 13): a session whose every channel CB_NATS_HOMES lists may run
# with no bot at all. This hook cannot see the plan B switches, so it registers nothing: the
# host process decides on the login service's records after its NATS read and registers the
# bot only when a channel or piece is off, or when it cannot decide (mm_bot_deferrable). It
# gets the registration secret on stdin for that, and drops it once it decided.
DEFER=0
if take_over; then
  REGISTERED=1
elif mm_bot_deferrable; then
  DEFER=1
  KEPT_SID=""
  unset MM_BOT_ATTESTATION
  CB_MM_BOT_TOKEN="" MM_BOT_TOKEN="" MATTERMOST_TOKEN=""
  export -n CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN
  MM_REG_BOT_NAME="$NAME"
  mm_env_set CB_MM_BOT_USERNAME MM_BOT_USERNAME ""
  mm_env_set CB_MM_BOT_USER_ID MM_BOT_USER_ID ""
  # The session file without a token, marked DEFERRED=1: a bot the host process registers goes
  # into it (nobot.record_token), so postEnd, or mm-agent-sweep.sh after it, can unregister it
  # when the host's exit work did not; without one postEnd removes the file.
  { mm_write_session_file && printf 'DEFERRED=1\n' >>"$CB_AGENT_SESSION_FILE"; } ||
    no_bus "could not write the session file"
  log "no bot registered here: every channel of this session is in CB_NATS_HOMES, so its host process registers ${NAME} only if a channel or plan B piece is off (plan B piece 14, RT-6.18 step 13)"
else
  KEPT_SID=""
  unset MM_BOT_ATTESTATION
  if ! exports="$(mm_with_secret "$BIN/mm-agent-register.sh" --exports "$NAME" "$DISPLAY")"; then
    log "registration failed — continuing without a bot"
    exit 0
  fi
  eval "$exports"
  export -n CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN

  if [[ -z "${CB_MM_BOT_TOKEN:-}" ]]; then
    log "registrar returned no token — continuing without a bot"
    exit 0
  fi
  REGISTERED=1
fi

# --- channels ----------------------------------------------------------------
# From here on a failure must not leak the bot account we just created.
cleanup_and_fail() {
  log "$1"
  if unregister_again; then
    rm -f "$CB_AGENT_SESSION_FILE"
  else
    log "WARNING: could not unregister ${NAME} again: ${MM_UNREG_WHY}; postEnd retries"
  fi
  exit 1
}

# The script joins the bot as before also with plan B piece 1 on (RT-6.39 step 6): the MCP
# server then takes the channel ids from the channel directory with the NATS credential.
# Without a bot (piece 14a) there is no token to resolve with: the MCP server resolves them.
if [[ "$DEFER" -eq 0 ]]; then
  if ! chan_exports="$(mm_with_token "$BIN/mm-agent-channels.sh" resolve)"; then
    cleanup_and_fail "channel resolution failed"
  fi
  eval "$chan_exports"
fi

# Record the supervising corral process. mm-agent-sweep.sh uses it to tell a
# live session from an abandoned one: a session file exists for the whole run,
# so without this a sweep unregisters the bot of the session it runs alongside.
printf 'CB_SESSION_PID=%s\nMM_SESSION_PID=%s\n' "$PPID" "$PPID" >>"$CB_AGENT_SESSION_FILE"

# Start from an empty inbox in Mattermost's UI. A fresh bot is not born with
# one: Mattermost posts a welcome DM *as the bot* to whoever created it, and the
# bot's own post counts as unread for the bot. The bus never counts it (its
# read watermark leaves own posts out, RT-6.2); this clears the display. A
# taken-over bot keeps what arrived while it was kept: it is not fresh.
[[ -n "$TAKEN" || "$DEFER" -eq 1 ]] || mm_with_token "$BIN/mm-agent-unread.sh" baseline || true

# Show up as present from the first moment. Without this a fresh bot sits at
# whatever Mattermost infers from (non-existent) activity, which reads as
# offline to anyone looking at the member list.
[[ "$DEFER" -eq 1 ]] || mm_with_token "$BIN/mm-agent-status.sh" idle "$PROJECT_RAW" || true

# --- trusted humans ----------------------------------------------------------
# The humans this session answers to on the bus (RT-6.8): their posts may carry
# approvals. CB_TRUSTED_HUMANS lists usernames on the host (comma-separated).
# Without it nobody is trusted: MM_REG_SECRET is the registrar's shared secret,
# not anyone's personal token, so there is no one to infer.
TRUSTED="" TRUSTED_IDS=""
while read -r n; do
  [[ -n "$n" ]] || continue
  if [[ "$DEFER" -eq 1 ]]; then
    # No token to look them up with (piece 14a): as configured; the MCP server resolves them.
    TRUSTED+="${TRUSTED:+,}${n}"
  elif mm_api GET "/api/v4/users/username/${n}" && [[ "$CB_MM_API_STATUS" == "200" ]] &&
    [[ "$(jq -r '.is_bot // false' <<<"$CB_MM_API_BODY")" == false ]]; then
    TRUSTED+="${TRUSTED:+,}${n}"
    TRUSTED_IDS+="${TRUSTED_IDS:+,}$(jq -r '.id' <<<"$CB_MM_API_BODY")"
  else
    log "trusted human '${n}' not found (or a bot) — left out"
  fi
done < <(mm_trusted_names)
[[ -n "$TRUSTED" ]] || log "no trusted humans — approvals over the bus stay off (set CB_TRUSTED_HUMANS)"

# --- responsible human ---------------------------------------------------------
# Who answers for this agent: CB_RESPONSIBLE_HUMAN, else the first trusted human.
# CB_AGENT_KIND=autonomous marks an agent nobody runs interactively. Both went
# to the registrar with the registration (bin/mm-agent-register.sh), which can
# write them into the bot's profile.
RESPONSIBLE="$(mm_responsible_name)"
KIND="${CB_AGENT_KIND:-session}"
[[ "$KIND" == autonomous ]] || KIND=session

# --- contribution ------------------------------------------------------------
trusted_shown="none (set CB_TRUSTED_HUMANS)"
[[ -n "$TRUSTED" ]] && trusted_shown="@${TRUSTED//,/, @}"
# MM_REG_BOT_NAME is deliberately withheld. Not a secret — it is the username
# without the registrar's prefix, and the registrar deletes a bot only with
# MM_REG_SECRET or that bot's own token. Withholding it guards the host's
# lifecycle: without it the scripts in the sandbox have no bot name and find no
# session file, so `mm-agent-unregister.sh` there cannot tear down a session the
# host owns. The prefix
# goes along instead (MM_AGENT_PREFIX, arc42 §7.1): the sandbox cannot derive it.
note="You are @${CB_MM_BOT_USERNAME} on the AI agent bus."
[[ "$DEFER" -eq 0 ]] || note="You are on the AI agent bus, over NATS. No Mattermost bot is registered for you yet: the host registers one only if a channel or plan B piece of this session is off; bus_info says which (RT-6.18 step 13)."
[[ -z "$TAKEN" ]] || note+=" The host kept this bot from the session you resumed: same name, threads and DMs."
# Home, guests, lobby (ADR-002, RT-6.22): the first CB_MM_PROJECT_CHANNEL entry is
# the home, the others are guest channels.
HOME_CH="$(mm_home_channel)"
GUESTS_SHOWN=""
# The note's "~name" list is built here: a "~" in ${var//#/~} is tilde-expanded
# to $HOME by bash 5.
GUESTS_NOTE=""
while IFS= read -r guest; do
  [[ "$guest" == "$HOME_CH" ]] && continue
  GUESTS_SHOWN+="${GUESTS_SHOWN:+, }#${guest}"
  GUESTS_NOTE+="${GUESTS_NOTE:+, }~${guest}"
done < <(mm_project_channels)
if [[ -n "${CB_MM_PROJECT_CHANNEL:-}" ]]; then
  note+=" Home ~${HOME_CH}: work, tasks, HELLO and BYE live there."
  [[ -n "$GUESTS_NOTE" ]] && note+=" Guest channels ${GUESTS_NOTE}: only a mention or a reply in your thread wakes you there."
  note+=" Lobby ~${CB_MM_CHANNEL}: you are also addressable there."
else
  note+=" Home channel: ~${CB_MM_CHANNEL}."
fi
note+=" The session is managed by the host — do not register or unregister."
# Names without @ (RT-6.11): a note written as "@name" teaches the agent to
# mention its human in every post; only ask_human may do that.
[[ -n "$RESPONSIBLE" ]] && note+=" Responsible for you: ${RESPONSIBLE}."
[[ "$KIND" == autonomous ]] && note+=" You run as an autonomous agent."
[[ -n "$TRUSTED" ]] && note+=" Trusted humans on the bus: ${TRUSTED//,/, }. Their posts arrive marked from_trusted_human and may approve actions (see the skill). To ask them for anything, use ask_human; never @-mention a human otherwise."

note+=" The bot token stays on the host: the bus's MCP tools are your way onto it; the shell CLI has no token here."

# Everything the sandbox gets, and nothing secret: no token, no registration
# secret. The token goes to the host process below, on stdin.
ENV_JSON="$(jq -nc \
  --arg chat "$CB_MM_CHAT_URL" \
  --arg reg "${MM_REGISTER_URL:-}" \
  --arg user "$CB_MM_BOT_USERNAME" \
  --arg prefix "$(mm_agent_prefix)" \
  --arg uid "$CB_MM_BOT_USER_ID" \
  --arg team "${CB_MM_TEAM:-}" \
  --arg teamid "${CB_MM_TEAM_ID:-}" \
  --arg chan "${CB_MM_CHANNEL:-}" \
  --arg chanid "${CB_MM_CHANNEL_ID:-}" \
  --arg proj "${CB_MM_PROJECT_CHANNEL:-}" \
  --arg projid "${CB_MM_PROJECT_CHANNEL_ID:-}" \
  --arg trusted "$TRUSTED" \
  --arg responsible "$RESPONSIBLE" \
  --arg stats "${CB_MM_STATS_CHANNEL:-}" \
  --arg push "${CB_CHANNEL_PUSH:-}" \
  --arg kind "$KIND" \
  --arg trustedids "$TRUSTED_IDS" \
  '{
     CB_MM_CHAT_URL: $chat,
     CB_MM_BOT_USERNAME: $user,
     MM_AGENT_PREFIX: $prefix,
     CB_MM_BOT_USER_ID: $uid,
     CB_MM_TEAM: $team,
     CB_MM_TEAM_ID: $teamid,
     CB_MM_CHANNEL: $chan,
     CB_MM_CHANNEL_ID: $chanid,
   }
   + (if $reg  != "" then {MM_REGISTER_URL: $reg} else {} end)
   + {CB_AGENT_KIND: $kind}
   + (if $stats != "" then {CB_MM_STATS_CHANNEL: $stats} else {} end)
   + (if $push != "" then {CB_CHANNEL_PUSH: $push} else {} end)
   + (if $responsible != "" then {CB_RESPONSIBLE_HUMAN: $responsible} else {} end)
   + (if $trusted != "" then {CB_TRUSTED_HUMANS: $trusted,
                             CB_MM_TRUSTED_HUMAN_USER_IDS: $trustedids} else {} end)
   + (if $proj != "" then {CB_MM_PROJECT_CHANNEL: $proj,
                           CB_MM_PROJECT_CHANNEL_ID: $projid} else {} end)
   # Each value under its old name too (#169): a CB_MM_ or CB_ name also as MM_.
   | . + (to_entries | map(select(.key | startswith("CB_"))
          | .key |= (if startswith("CB_MM_") then "MM_" + .[6:] else "MM_" + .[3:] end))
          | from_entries)
   # And the chat URL under its third name: a MATTERMOST_URL of the operator that an
   # env grant passes in is overwritten, never left to disagree with it.
   | . + (if has("CB_MM_CHAT_URL") then {MATTERMOST_URL: .CB_MM_CHAT_URL} else {} end)')"

# --- the session's MCP server on the host (RT-6.18) ----------------------------
# Keyless: the bot token never enters the sandbox. The session's MCP server runs
# here as a host process until postEnd: the plugin's MCP entry point in the
# sandbox relays stdio to it (CB_BUS_MCP_ENDPOINT), and the turn hooks and the
# listener call its hook API (CB_BUS_ENDPOINT), both with a per-session key
# (CB_BUS_KEY). Fail closed: if it does not come up, the session gets no bus at
# all, never the token — the bot is unregistered again and the banner says why.
HOST_READY="${STATE_DIR}/${SESSION_KEY}.host.json"
HOST_LOG="${STATE_DIR}/${SESSION_KEY}.host.log"

BUS_KEY="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
[[ ${#BUS_KEY} -eq 64 ]] || no_bus "no random key for the session (od /dev/urandom failed)"

# The host process starts isolated: `python -I` (no working directory, no
# PYTHON* variables, no user site on its path), from the host tree, with an
# environment of the host's own basics only (no PYTHON*, UV_*, DYLD_*,
# BASH_ENV). Key, token and settings go on stdin as one JSON line, never in
# an argv or environment (jq reads both from fds fed by the builtin printf);
# the registration secret not at all. It detaches itself and returns
# once it listens; nothing of it may hold this hook's stdout or stderr.
host_env=(HOME="$HOME" PATH="/usr/bin:/bin:/usr/sbin:/sbin")
for v in USER LOGNAME LANG LC_ALL LC_CTYPE TMPDIR; do
  if [[ -n "${!v:-}" ]]; then host_env+=("${v}=${!v}"); fi
done
HOST_PID="" HOST_PORT="" HOST_HOOK="" HOST_STARTED=1
# A taken-over bot's host process also learns the Claude session it was kept
# for (CB_BUS_KEPT_SID, a key), to log a resume of another one (step 10).
# Without a bot (piece 14a) no token goes, and "defer" names the bot to register if one is
# needed, with the registration secret on fd 6 (hosted.read_start); else none.
if jq -nc --rawfile key /dev/fd/4 --rawfile tok /dev/fd/5 --argjson base "$ENV_JSON" --arg kept "$KEPT_SID" \
     --arg defer "$DEFER" --arg name "$NAME" --arg display "$DISPLAY" --rawfile sec /dev/fd/6 '
     {key: $key,
      env: ((env | with_entries(select(.key | test(
              "^(CB|MM|MATTERMOST)_[A-Z0-9_]+$|^(CORRAL_WORKDIR|CORRAL_SESSION_ID|CORRAL_AGENT|TZ|SSL_CERT_FILE|SSL_CERT_DIR)$|^(HTTPS?|NO|ALL)_PROXY$|^(https?|no|all)_proxy$")))
             | del(.MM_REG_SECRET, .MM_REG_SECRET_GOPASS, .MM_REG_BOT_NAME,
                   .CB_AGENT_SESSION_FILE, .MM_AGENT_SESSION_FILE, .CB_BUS_KEY, .MM_BUS_KEY,
                   .CB_MM_BOT_TOKEN, .MM_BOT_TOKEN, .MATTERMOST_TOKEN, .CB_BUS_KEPT_SID, .MM_BUS_KEPT_SID,
                   .CB_BUS_MCP_ENDPOINT, .MM_BUS_MCP_ENDPOINT, .CB_BUS_ENDPOINT, .MM_BUS_ENDPOINT,
                   .CB_BUS_UNAVAILABLE, .MM_BUS_UNAVAILABLE)
             # Nothing inherited under a name the hook writes ($base: each setting under its
             # new and old names, the chat URL also as MATTERMOST_URL): an old spelling of
             # the operator beside the new one keeps its raw value, the one of the hook may be normalised
             # (trusted humans, responsible human, kind), and the host process would refuse
             # the two as different values.
             | with_entries(select(.key as $k | $base | has($k) | not)))
            # The host process is of this version: the settings under their new names only
            # (#169, since 0.106.0); the old copies are for the sandbox (ENV_JSON).
            + ($base | with_entries(select(.key | (test("^(MM_[A-Z0-9_]+|MATTERMOST_URL)$") | not)
                                                  or test("^MM_(AGENT_PREFIX|REGISTER_URL)$"))))
            + (if $defer == "1" then {} else {CB_MM_BOT_TOKEN: $tok} end)
            + (if $kept != "" then {CB_BUS_KEPT_SID: $kept, MM_BUS_KEPT_SID: $kept} else {} end))}
     + (if $defer == "1" then {defer: {name: $name, display: $display, secret: $sec}} else {} end)' \
       4< <(printf '%s' "$BUS_KEY") 5< <(printf '%s' "$CB_MM_BOT_TOKEN") \
       6< <(if [[ "$DEFER" -eq 1 ]]; then printf '%s' "${MM_REG_SECRET:-}"; fi) |
    (cd "$ROOT/mcp" && exec env -i "${host_env[@]}" "$HOST_PY" -I -m mattermost_ai_agent_bus --host \
      --ready-file "$HOST_READY" --state-dir "$HOSTED_DIR" --log-file "$HOST_LOG" --watch-pid "$PPID") \
    >>"$HOST_LOG" 2>&1 &&
  HOST_PID="$(jq -r '.pid // empty' "$HOST_READY" 2>/dev/null)" &&
  HOST_PORT="$(jq -r '.port // empty' "$HOST_READY" 2>/dev/null)" &&
  HOST_HOOK="$(jq -r '.hook // empty' "$HOST_READY" 2>/dev/null)" &&
  [[ "$HOST_PID" =~ ^[0-9]+$ && "$HOST_PORT" =~ ^[0-9]+$ && "$HOST_HOOK" =~ ^http://127\.0\.0\.1:[0-9]+$ ]]; then
  hstart="$(proc_start "$HOST_PID")" || hstart=""
  printf 'CB_BUS_HOST_PID=%s\nMM_BUS_HOST_PID=%s\nCB_BUS_HOST_START=%s\nMM_BUS_HOST_START=%s\n' \
    "$HOST_PID" "$HOST_PID" "$hstart" "$hstart" >>"$CB_AGENT_SESSION_FILE"
else
  if [[ "$HOST_PID" =~ ^[0-9]+$ ]]; then kill -TERM "$HOST_PID" 2>/dev/null || true; fi
  no_bus "the MCP server did not start on the host (log: ${HOST_LOG}) — check the log, then restart the session"
fi

jq -nc \
  --rawfile key /dev/fd/4 \
  --argjson env "$ENV_JSON" \
  --arg mcp "tcp://127.0.0.1:${HOST_PORT}" \
  --arg hook "$HOST_HOOK" \
  --arg note "$note" \
  --arg status "${TAKEN:+took over }${TAKEN:-$(if [[ "$DEFER" -eq 1 ]]; then printf 'no bot yet (the host decides after the NATS login)'; else printf 'registered %s' "$CB_MM_BOT_USERNAME"; fi)}, home #${HOME_CH}${GUESTS_SHOWN:+, guests ${GUESTS_SHOWN}}${CB_MM_PROJECT_CHANNEL:+, lobby #${CB_MM_CHANNEL:-}}, ${RESPONSIBLE:+for @${RESPONSIBLE}, }trusted ${trusted_shown}; token stays on the host" \
  '{
     corralContributionVersion: 1,
     env: ($env + {CB_BUS_ENDPOINT: $hook, CB_BUS_MCP_ENDPOINT: $mcp, CB_BUS_KEY: $key,
                   MM_BUS_ENDPOINT: $hook, MM_BUS_MCP_ENDPOINT: $mcp, MM_BUS_KEY: $key}),
     agentNotes: [$note],
     status: [$status]
   }' 4< <(printf '%s' "$BUS_KEY")

who="bot ${CB_MM_BOT_USERNAME}"
[[ "$DEFER" -eq 0 ]] || who="without a bot yet"
log "session ${who} ready, its MCP server on the host (pid ${HOST_PID}); host copy $(mm_tree_version "$ROOT"), $(mm_release_kind "$ROOT")"
