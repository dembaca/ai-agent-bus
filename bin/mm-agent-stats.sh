#!/usr/bin/env bash
# Coordination overhead per plugin version (RT-6.9), from the STATS lines that
# every session posts to CB_MM_STATS_CHANNEL: one per day of session time and one
# at its end (since 0.91.0; before, only at the end).
#
#   mm-agent-stats.sh report [channel]   # default: CB_MM_STATS_CHANNEL, else agents-stats
#   mm-agent-stats.sh report --json      # the aggregated numbers as JSON
#
# Columns: sessions (a session's daily parts count once), hours on the bus,
# turns the plugin caused per hour (prompts the bus started — pushes, listener
# wake-ups — + rounds the Stop hook forced), their share of all turns (every
# prompt plus the forced rounds), bus data put into the context per turn (tool
# results + compaction handoff), characters posted per session, the fixed text
# in every turn (instructions, tool docs; before 0.55.0 the skill too) and the
# skill, read per load. Characters, not tokens: roughly 4 per token.
# Claude Code sessions since 0.32.0 add a token table from their transcripts:
# requests per hour, those the bus caused, the fixed text per request, sessions
# that loaded the skill (since 0.55.0), the bus's tokens per hour and the bus
# and coordination share of all (a request the bus caused counts whole, a
# peer's task included), in input-token equivalents. Lines from servers that
# count the bus traffic add a table of it by category: bus overhead (sign-on
# and sign-off posts, the server's own posts and events, envelopes, empty
# polls, hook texts) and coordination (task words, asks, replies, messages
# from agents and humans), exact counts in items and characters. Claude Code
# lines with the token split add tokens by category, an estimate: task work, bus
# overhead and coordination as shares of the exact totals, in input-token
# equivalents and raw tokens.
# A session reads the same as JSON with the MCP tool stats_report, no token.
# Since 0.36.0, per version and coding harness (the MCP client: claude-code,
# cursor, opencode, codex, …), a Turns table (turns per human prompt, mean and
# longest turn, the share of turn time the bus started on its own, turn time per
# human input) and an Asks table (asks per hour, share answered by a trusted
# human, mean and longest wait, asks open at the session's end, the share of
# time spent waiting for answers). Since 0.91.0 a Settled table per version and
# role (what agents settled without a human: bus turns only agents woke,
# questions the coordinator answered, tasks closed between agents, human posts
# and answers per agent-day), a Saved waiting table (answers on the bus while
# the terminal was idle, the time until the human was back there: a proxy for
# reaction time) and a Roles table per part (coordinator: the crown more than
# half of it). Missing data shows "-".
# Read-only; needs a bot token (or, in a home over NATS with plan B's piece 13 on, this
# session's MCP server, RT-6.43 step 7) and reads at most the last 2000 posts.
set -euo pipefail

LIB="$(cd "$(dirname "$0")" && pwd)/mm-agent-lib.sh"
# shellcheck source=mm-agent-lib.sh
source "$LIB"

CMD="${1:-}" CHANNEL="" JSON=0 CHANNEL_GIVEN=0
[[ "$CMD" == report ]] || { sed -n '2,32p' "$0"; exit 2; }
shift
for a in "$@"; do
  case "$a" in
    --json) JSON=1 ;;
    *) CHANNEL="$a" CHANNEL_GIVEN=1 ;;
  esac
done
CHANNEL="${CHANNEL:-${CB_MM_STATS_CHANNEL:-agents-stats}}"
CHANNEL="${CHANNEL#\~}"
[[ "$CHANNEL" =~ ^(off|none|0|false)$ ]] && { echo "stats are off (CB_MM_STATS_CHANNEL=$CHANNEL); pass a channel" >&2; exit 2; }

lines="[]"
# Over NATS (plan B piece 13, RT-6.43 step 7) the shell holds no token: with none, ask this
# session's MCP server, which reads the channel named by CB_MM_STATS_CHANNEL (a channel
# argument does not apply). Without a server, or with the piece off, the old path below.
bus_ok=0
if [[ -z "${CB_MM_BOT_TOKEN:-}" ]]; then
  if [[ "${CHANNEL_GIVEN:-0}" == 0 ]]; then
    mm_bus GET /v1/stats-lines && bus_ok=1
  else
    mm_bus GET "/v1/stats-lines?limit=1" || true  # only to learn a 410: a channel argument reads Mattermost
  fi
  # A session without a bot (410): the report is on the console's stats page; no Mattermost
  # fallback (RT-6.43 step 7).
  if [[ "${CB_BUS_STATUS:-}" == 410 ]]; then
    jq -r '.error // "the report is on the console stats page"' <<<"$CB_BUS_BODY" >&2
    exit 1
  fi
fi
if (( bus_ok )); then
  lines="$(jq -c '.lines // []' <<<"$CB_BUS_BODY")"
else
  CID="$(mm_work_channel_id "$CHANNEL")" || exit 1
  # A non-member cannot read a channel; joining a public one is harmless.
  if [[ -n "${CB_MM_BOT_USER_ID:-}" ]]; then
    mm_api POST "/api/v4/channels/${CID}/members" "{\"user_id\":\"${CB_MM_BOT_USER_ID}\"}" >/dev/null || true
  fi

  lines="[]"
  for page in 0 1 2 3 4 5 6 7 8 9; do
    mm_api GET "/api/v4/channels/${CID}/posts?per_page=200&page=${page}" || break
    [[ "$CB_MM_API_STATUS" == "200" ]] || { echo "could not read ~${CHANNEL}: HTTP ${CB_MM_API_STATUS}" >&2; exit 1; }
    got="$(jq -c '[.posts // {} | .[] | .message | select(startswith("STATS "))
                   | ltrimstr("STATS ") | (try fromjson catch empty) | select(type == "object")]' <<<"$CB_MM_API_BODY")"
    lines="$(jq -c --argjson a "$lines" --argjson b "$got" -n '$a + $b')"
    [[ "$(jq '.order | length' <<<"$CB_MM_API_BODY")" -eq 200 ]] || break
  done

fi

report="$(jq -c '
  def sum(f): map(f) | add // 0;
  # Distinct sessions: the parts of one session share its random sid (since
  # 0.91.0); an older line is a session of its own.
  def sessions: map(._s) | unique | length;
  def hours: sum(.min) / 60 * 10 | round / 10;
  # Input-token equivalents: what a token type costs against an uncached input token.
  def eq(t): (t["in"] // 0) + (t.read // 0) * 0.1 + (t.w5m // 0) * 1.25
             + (t.w1h // 0) * 2 + (t.out // 0) * 5;
  def pct(a; b): if b > 0 then (a * 100 / b | round) else null end;
  # Turns and asks of the sessions of one harness (since 0.36.0); null without the
  # fields, so a harness without turn hooks shows a dash, never a zero.
  def turns_of: map(select(.turns_timed != null)) | if length == 0 then null else {
      sessions: sessions,
      turns: sum(.turns),
      human_prompts: sum(.turns - (.bus_turns // 0)),
      timed: sum(.turns_timed),
      sec: sum(.turn_sec // 0),
      max_sec: (map(.turn_max_sec // 0) | max),
      bus_turns: sum(.bus_turns // 0),
      bus_timed: sum(.bus_turns_timed // 0),
      bus_sec: sum(.bus_turn_sec // 0),
      bus_max_sec: (map(.bus_turn_max_sec // 0) | max),
      answered: sum(.asks_answered // 0)
    } | . + {
      turns_per_prompt: (if .human_prompts > 0 then (.turns / .human_prompts * 10 | round / 10) else null end),
      mean_sec: (if .timed > 0 then (.sec / .timed | round) else null end),
      bus_mean_sec: (if .bus_timed > 0 then (.bus_sec / .bus_timed | round) else null end),
      bus_share_pct: pct(.bus_sec; .sec),
      sec_per_input: (if .human_prompts + .answered > 0 then (.sec / (.human_prompts + .answered) | round) else null end)
    } end;
  def asks_of: map(select(.asks != null)) | if length == 0 then null else {
      sessions: sessions,
      hours: (sum(.min) / 60),
      asks: sum(.asks),
      answered: sum(.asks_answered // 0),
      wait_sec: sum(.ask_wait_sec // 0),
      max_wait_sec: (map(.ask_wait_max_sec // 0) | max),
      open: sum(.asks_open // 0),
      open_sec: sum(.ask_open_sec // 0),
      open_max_sec: (map(.ask_open_max_sec // 0) | max)
    } | . + {
      asks_per_h: (if .hours > 0 then (.asks / .hours * 10 | round / 10) else null end),
      answered_pct: pct(.answered; .asks),
      mean_wait_sec: (if .answered > 0 then (.wait_sec / .answered | round) else null end),
      waiting_pct: (if .hours > 0 then ((.wait_sec + .open_sec) * 100 / (.hours * 3600) | round) else null end)
    } | .hours |= (. * 10 | round / 10) end;
  # Saved waiting (since 0.91.0, harnesses with turn hooks): answers on the bus
  # while the terminal was idle, and the time until the human was back there.
  def saved_of: map(select(.asks_idle != null)) | if length == 0 then null else {
      sessions: sessions,
      answered: sum(.asks_answered // 0),
      idle: sum(.asks_idle // 0),
      saved_n: sum(.saved_n // 0),
      saved_sec: sum(.saved_sec // 0),
      saved_max_sec: (map(.saved_max_sec // 0) | max),
      saved_open_n: sum(.saved_open_n // 0),
      saved_open_sec: sum(.saved_open_sec // 0)
    } | . + {
      idle_pct: pct(.idle; .answered),
      mean_saved_sec: (if .saved_n > 0 then (.saved_sec / .saved_n | round) else null end)
    } end;
  # Settled without a human (since 0.91.0): the bus'"'"'s turns only agents woke
  # (with turn hooks), questions the coordinator answered, tasks closed with no
  # human in the thread, human posts and answers per agent-day (minutes / 1440).
  def tenth(a; b): if b > 0 then (a / b * 10 | round / 10) else null end;
  def settled_of: map(select(.asks_crown != null)) | if length == 0 then null else
    (map(select(.bus_turns_agent != null))) as $hooked | {
      sessions: sessions,
      parts: length,
      days: (sum(.min) / 1440),
      bus_turns_agent: (if ($hooked | length) > 0 then ($hooked | sum(.bus_turns_agent)) else null end),
      bus_turns_human: (if ($hooked | length) > 0 then ($hooked | sum(.bus_turns_human)) else null end),
      asks_crown: sum(.asks_crown // 0),
      asks_crown_answered: sum(.asks_crown_answered // 0),
      asks_human: sum(.asks_human // 0),
      tasks_agent_only: sum(.tasks_agent_only // 0),
      tasks_with_human: sum(.tasks_with_human // 0),
      human_posts_trusted: sum(.human_posts_trusted // 0),
      human_posts_other: sum(.human_posts_other // 0),
      human_answers: sum(.human_answers // 0)
    } | . + {
      agent_turns_pct: (if .bus_turns_agent == null then null
                        else pct(.bus_turns_agent; .bus_turns_agent + .bus_turns_human) end),
      crown_answered_pct: pct(.asks_crown_answered; .asks_crown + .asks_human),
      tasks_agent_pct: pct(.tasks_agent_only; .tasks_agent_only + .tasks_with_human),
      human_posts_per_day: tenth(.human_posts_trusted + .human_posts_other; .days),
      human_answers_per_day: tenth(.human_answers; .days)
    } | .days |= (. * 10 | round / 10) end;
  def per_h(x; h): if h > 0 then (x / h | round) else null end;
  # The measure by cause: lines with tok.bus only (a tok from plugin usage events has the split only).
  def tok_of: map(select(.tok.bus != null)) | if length == 0 then null else {
      sessions: sessions,
      hours: (sum(.min) / 60),
      req: sum(.tok.req),
      bus_req: sum(.tok.bus_req),
      fixed: (sum(.tok.fixed) / length | round),
      skill_loaded: (map(select((.tok.skill // 0) > 0) | ._s) | unique | length),
      all: sum(eq(.tok.all)),
      bus: sum(eq(.tok.bus))
    } | . + {
      req_per_h: per_h(.req; .hours),
      bus_req_per_h: (if .hours > 0 then (.bus_req / .hours * 10 | round / 10) else null end),
      bus_per_h: per_h(.bus; .hours),
      all_per_h: per_h(.all; .hours),
      bus_share_pct: (if .all > 0 then (.bus * 1000 / .all | round / 10) else null end)
    } end;
  # The bus traffic by category (lines from servers that count it, stats.py
  # _traffic_of): own posts by word, messages handed in by author class,
  # polls, hook texts, each [n, chars]
  # summed per key; HELLO, IDLE, BYE, the server'"'"'s own posts and events, the
  # envelope (characters only), empty polls (items only, at most a line'"'"'s polls)
  # and every hook text but a woken post'"'"'s (wake) are bus overhead, the rest
  # coordination. null when no line has the counts.
  def sumpairs($k): [.[] | (.[$k] // {}) | to_entries[]] | group_by(.key)
    | map({key: .[0].key, value: [(map(.value[0]) | add), (map(.value[1]) | add)]}) | from_entries;
  def traffic_of: length as $of
    | map(select(.post_words != null or .inbound != null or .polls != null or .inject != null))
    | if length == 0 then null else
      sumpairs("post_words") as $p | sumpairs("inbound") as $i | sumpairs("inject") as $j
      | sum((.polls // [0, 0])[0]) as $calls | sum((.polls // [0, 0]) | [.[1], .[0]] | min) as $empty
      | ($p | to_entries | map(select(.key | IN("HELLO", "IDLE", "BYE", "other")) | .value)
         + [$i.event // empty]
         + ($j | to_entries | map(select(.key | IN("start", "check", "digest", "drain", "signoff",
                                                   "listen", "idle", "compact", "other")) | .value))) as $o
      | ($p | to_entries | map(select(.key | IN("TASK", "DELEGATE", "ACK", "PROGRESS", "BLOCKED",
                                                 "WAITING", "RESULT", "DONE", "NO", "CANCEL", "HANDOVER",
                                                 "ASSIGNMENTS", "ask", "plain")) | .value)
         + [$i.agent // empty, $i.human // empty, $j.wake // empty]) as $c
      | [($o | map(.[0]) | add // 0) + $empty, ($o | map(.[1]) | add // 0) + ($i.envelope // [0, 0])[1]] as $ovh
      | [($c | map(.[0]) | add // 0), ($c | map(.[1]) | add // 0)] as $coord
      | {lines: length, of: $of, posts: $p, inbound: $i, inject: $j, polls: $calls,
         empty_polls: $empty, empty_polls_pct: pct($empty; $calls), overhead: $ovh,
         coordination: $coord, overhead_chars_pct: pct($ovh[1]; $ovh[1] + $coord[1])} end;
  # The tokens by category (stats.py _split_of), an estimate: lines of method 1
  # (tok.m) only; per token type, overhead held to the total, coordination to the
  # rest, task work the remainder; raw tokens and input-token equivalents, with
  # each category'"'"'s share. null when no line has the split.
  def split_of: length as $of | ["in", "read", "w5m", "w1h", "out"] as $keys
    | map(select((.tok | type) == "object" and .tok.m == 1))
    | if length == 0 then null else
      [.[] | .tok as $t | $keys | map(. as $k
        | (($t.all // {})[$k] // 0) as $a
        | ([([(($t.ovh // {})[$k] // 0), 0] | max), $a] | min) as $o
        | ([([(($t.coord // {})[$k] // 0), 0] | max), $a - $o] | min) as $c
        | {key: $k, value: [$a - $o - $c, $o, $c]}) | from_entries] as $per
      | ({task: 0, overhead: 1, coordination: 2}
         | map_values(. as $i | [$keys[] as $k | {key: $k, value: ($per | map(.[$k][$i]) | add)}]
                                | from_entries)) as $types
      | ($types | map_values(.["in"] + .read + .w5m + .w1h + .out)) as $raw
      | ($types | map_values(eq(.))) as $eq
      | ($raw.task + $raw.overhead + $raw.coordination) as $rall
      | ($eq.task + $eq.overhead + $eq.coordination) as $eall
      | {estimated: true, method: 1, lines: length, of: $of,
         harnesses: (map(.rt // "other" | tostring) | unique),
         req: sum(.tok.req), req_ovh: sum(.tok.req_ovh), req_coord: sum(.tok.req_coord),
         raw: $raw, eq: ($eq | map_values(round)),
         raw_pct: ($raw | map_values(pct(.; $rall))), eq_pct: ($eq | map_values(pct(.; $eall))),
         types: $types} end;
  # A part is the coordinator'"'"'s when it held the crown more than half its time,
  # else a worker'"'"'s; unknown before 0.91.0 (no crown_sec).
  def role: if .crown_sec == null then "unknown"
    elif .crown_sec * 2 > (.min // 0) * 60 then "coordinator" else "worker" end;
  to_entries | map(.value + {_s: (.value.sid // "#\(.key)")})
  | group_by(.v) | map(tok_of as $tok
| {
    version: .[0].v,
    sessions: sessions,
    parts: length,
    hours: hours,
    # `turns` counts every prompt, those the bus started (a push, a listener that
    # ended) included; the rounds the Stop hook forced are not prompts. Before
    # 0.36.0 (no bus_turns) the listener'"'"'s wake-ups stand in for the bus'"'"'s
    # turns, pushes uncounted.
    turns: sum(.turns),
    forced: sum((.blocks // {}) | add // 0),
    plugin_turns: sum((.bus_turns // ((.wakes // {}) | add // 0)) + ((.blocks // {}) | add // 0)),
    bus_chars: sum(((.tools // {}) | map(.[1]) | add // 0) + ((.compact // [0, 0])[1])),
    post_chars: sum((.posts // [0, 0])[1]),
    # Since 0.55.0 static is the per-turn text only, the skill a field of its own.
    static: (map(.static) | max),
    skill: (map(.skill) | max),
    tok: $tok,
    traffic: traffic_of,
    split: split_of,
    settled: settled_of,
    saved: saved_of,
    harness: (group_by(.rt // "other") | map({
      harness: (.[0].rt // "other"), sessions: sessions, turns: turns_of, asks: asks_of, saved: saved_of
    })),
    roles: (group_by(role) | map({
      role: (.[0] | role), parts: length, sessions: sessions, hours: hours,
      tok: tok_of, split: split_of, turns: turns_of, asks: asks_of, settled: settled_of
    }))
  } | . + {
    plugin_turns_per_h: (if .hours > 0 then (.plugin_turns / .hours * 10 | round / 10) else null end),
    all_turns: (.turns + .forced)
  } | . + {
    plugin_share_pct: (if .all_turns > 0 then (.plugin_turns * 100 / .all_turns | round) else null end),
    bus_chars_per_turn: (if .all_turns > 0 then (.bus_chars / .all_turns | round) else null end),
    post_chars_per_session: (.post_chars / .sessions | round)
  }) | sort_by(.version | split(".") | map(tonumber? // 0))' <<<"$lines")"

if [[ "$JSON" -eq 1 ]]; then
  printf '%s\n' "$report"
  exit 0
fi
[[ "$(jq length <<<"$report")" -gt 0 ]] || { echo "no STATS posts in ~${CHANNEL} yet"; exit 0; }
{
  printf 'version\tsessions\thours\tplugin turns/h\tshare of turns\tbus chars/turn\tposted chars/session\tfixed chars/turn\tskill chars/load\n'
  jq -r '.[] | [.version, .sessions, .hours, (.plugin_turns_per_h // "-"),
                ((.plugin_share_pct // "-") | tostring + "%"), (.bus_chars_per_turn // "-"),
                .post_chars_per_session, (.static // "-"), (.skill // "-")] | @tsv' <<<"$report"
} | column -t -s $'\t'
# Settled without a human (since 0.91.0), per version and role (per part): of
# the turns the bus started, the share only agents' posts woke; of all
# questions (to the coordinator and to humans), the share the coordinator
# answered; of the tasks this agent closed (DONE on an agent's TASK), the share
# with no human post in the thread; human posts and answers per agent-day.
if [[ "$(jq '[.[] | .roles[] | select(.settled)] | length' <<<"$report")" -gt 0 ]]; then
  echo
  {
    printf 'version\trole\tparts\tagent days\tturns woken by agents\tquestions answered by coordinator\ttasks closed between agents\thuman posts/day\tanswers/day\n'
    jq -r 'def pct(x): if x == null then "-" else "\(x)%" end; def dash(x): if x == null then "-" else x end;
      .[] | .version as $v | .roles[] | select(.settled) | .settled as $s
      | [$v, .role, $s.parts, $s.days, pct($s.agent_turns_pct), pct($s.crown_answered_pct),
         pct($s.tasks_agent_pct), dash($s.human_posts_per_day), dash($s.human_answers_per_day)] | @tsv' <<<"$report"
  } | column -t -s $'\t'
fi
# Tokens from the transcript (Claude Code sessions since 0.32.0), in input-token
# equivalents: cache read 0.1, cache write 1.25 (5 min) / 2 (1 h), output 5.
if [[ "$(jq '[.[] | select(.tok)] | length' <<<"$report")" -gt 0 ]]; then
  echo
  {
    printf 'version\tsessions\thours\trequests/h\tbus requests/h\tfixed tok/request\tskill loaded\tbus tok/h\tall tok/h\tbus and coordination share\n'
    jq -r '.[] | select(.tok) | .version as $v | .tok | [$v, .sessions, (.hours * 10 | round / 10),
                  (.req_per_h // "-"), (.bus_req_per_h // "-"), .fixed,
                  "\(.skill_loaded)/\(.sessions)", (.bus_per_h // "-"),
                  (.all_per_h // "-"), ((.bus_share_pct // "-") | tostring + "%")] | @tsv' <<<"$report"
  } | column -t -s $'\t'
fi
# Bus traffic by category (lines from servers that count it), exact counts per
# version: own posts, messages handed in, empty polls and hook texts as bus overhead (what exists
# only because of the bus) or coordination (what any medium between agents
# would carry), items and characters; the share of the characters that is
# overhead, the share of empty polls, and from how many of the version's lines.
if [[ "$(jq '[.[] | select(.traffic)] | length' <<<"$report")" -gt 0 ]]; then
  echo
  {
    printf 'version\tlines\toverhead items\toverhead chars\tcoordination items\tcoordination chars\toverhead share\tempty polls\n'
    jq -r 'def pct(x): if x == null then "-" else "\(x)%" end;
      .[] | .version as $v | .traffic as $t
      | if $t == null then [$v, "-", "-", "-", "-", "-", "-", "-"]
        else [$v, "\($t.lines)/\($t.of)", $t.overhead[0], $t.overhead[1], $t.coordination[0],
              $t.coordination[1], pct($t.overhead_chars_pct), pct($t.empty_polls_pct)] end | @tsv' <<<"$report"
  } | column -t -s $'\t'
fi
# Tokens by category (Claude Code lines with the split), an estimate per version:
# the shares of task work, bus overhead and coordination in input-token
# equivalents and in raw tokens, the requests whose new input was the bus'"'"'s only,
# and from how many of the version'"'"'s lines. The totals are exact; the split
# is by content at 4 characters per token, text and thinking output by what
# drove the request (a convention).
if [[ "$(jq '[.[] | select(.split)] | length' <<<"$report")" -gt 0 ]]; then
  echo
  echo "tokens by category (estimated)"
  {
    printf 'version\tlines\ttask\toverhead\tcoordination\ttask raw\toverhead raw\tcoordination raw\toverhead requests\tcoordination requests\n'
    jq -r 'def pct(x): if x == null then "-" else "\(x)%" end;
      .[] | .version as $v | .split as $s
      | if $s == null then [$v, "-", "-", "-", "-", "-", "-", "-", "-", "-"]
        else [$v, "\($s.lines)/\($s.of)", pct($s.eq_pct.task), pct($s.eq_pct.overhead),
              pct($s.eq_pct.coordination), pct($s.raw_pct.task), pct($s.raw_pct.overhead),
              pct($s.raw_pct.coordination), $s.req_ovh, $s.req_coord] end | @tsv' <<<"$report"
  } | column -t -s $'\t'
fi
# Turns and asks (since 0.36.0), one row per version and harness. A turn runs
# from the prompt, or the wake-up, to the Stop that ends it; a wait on a permission
# prompt or a human is part of it. Only harnesses with turn hooks (Claude Code
# today) send turn data: the others show "-". A wait for an ask is the time to the
# first answer by a trusted human; the waiting share adds the age of asks still
# open at the end (asks to different humans at once count twice). Seconds as
# 45s, 12 min, 1:30 h.
FMT='def fmt(s): if s == null then "-" elif s < 60 then "\(s)s"
  elif (s / 60 | round) < 60 then "\(s / 60 | round) min"
  else (s / 60 | round) as $m
    | "\($m / 60 | floor):\($m % 60 | tostring | if length < 2 then "0" + . else . end) h" end;
  def dash(x): if x == null then "-" else x end;
  def pct(x): if x == null then "-" else "\(x)%" end;'
echo
{
  printf 'version\tharness\tsessions\tturns/prompt\tmean turn\tlongest turn\tbus time\twork/input\n'
  jq -r "$FMT"'.[] | .version as $v | .harness[] | .harness as $h | .turns as $t
    | if $t == null then [$v, $h, "-", "-", "-", "-", "-", "-"]
      else [$v, $h, $t.sessions, dash($t.turns_per_prompt), fmt($t.mean_sec), fmt($t.max_sec),
            pct($t.bus_share_pct), fmt($t.sec_per_input)] end | @tsv' <<<"$report"
} | column -t -s $'\t'
echo
{
  printf 'version\tharness\tsessions\tasks/h\tanswered\tmean wait\tlongest wait\topen at end\twaiting\n'
  jq -r "$FMT"'.[] | .version as $v | .harness[] | .harness as $h | .asks as $a
    | if $a == null then [$v, $h, "-", "-", "-", "-", "-", "-", "-"]
      else [$v, $h, $a.sessions, dash($a.asks_per_h), pct($a.answered_pct), fmt($a.mean_wait_sec),
            fmt(if $a.answered > 0 then $a.max_wait_sec else null end), $a.open,
            pct($a.waiting_pct)] end | @tsv' <<<"$report"
} | column -t -s $'\t'
# Saved waiting (since 0.91.0, harnesses with turn hooks): of the asks a trusted
# human answered on the bus, the share answered while the terminal was idle (no
# human prompt since the ask), and for those the time from the answer to the
# human's next prompt in the terminal: back (count, mean, longest), or still
# away when the session ended (count, their time so far: a lower bound).
if [[ "$(jq '[.[] | .harness[] | select(.saved)] | length' <<<"$report")" -gt 0 ]]; then
  echo
  {
    printf 'version\tharness\tsessions\tanswered on bus\tterminal idle\tback\tmean saved\tlongest saved\tstill away\taway at least\n'
    jq -r "$FMT"'.[] | .version as $v | .harness[] | select(.saved) | .harness as $h | .saved as $s
      | [$v, $h, $s.sessions, $s.answered, pct($s.idle_pct), $s.saved_n, fmt($s.mean_saved_sec),
         fmt(if $s.saved_n > 0 then $s.saved_max_sec else null end), $s.saved_open_n,
         fmt(if $s.saved_open_n > 0 then $s.saved_open_sec else null end)] | @tsv' <<<"$report"
  } | column -t -s $'\t'
fi
# Overhead by role (since 0.91.0), per part (a day or the rest at the end): one
# that held the crown more than half its time is the coordinator's, else a
# worker's; older lines are unknown. Sessions: distinct ones with such parts.
if [[ "$(jq '[.[] | .roles[] | select(.role != "unknown")] | length' <<<"$report")" -gt 0 ]]; then
  echo
  {
    printf 'version\trole\tparts\tsessions\thours\tbus tok share\tbus time\tturns/prompt\tasks/h\twaiting\n'
    jq -r "$FMT"'.[] | .version as $v | .roles[]
      | [$v, .role, .parts, .sessions, .hours, pct(.tok.bus_share_pct), pct(.turns.bus_share_pct),
         dash(.turns.turns_per_prompt), dash(.asks.asks_per_h), pct(.asks.waiting_pct)] | @tsv' <<<"$report"
  } | column -t -s $'\t'
fi
