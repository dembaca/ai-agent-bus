#!/usr/bin/env bash
# SessionStart hook (matcher "compact"): the conversation was just compacted.
#
# Compaction keeps a summary and drops the details. The agent's own sign-offs
# on the bus (IDLE/BYE handoffs, RT-6.2 step 2) say what is done, what is open,
# the branch or PR and the next step, so hand them back right away, with the
# bus skill the compaction dropped. The MCP server words it, the same text the
# OpenCode plugin and the pi extension hand back (GET /v1/handoff): for Claude
# Code, whose additionalContext over 10,000 characters goes to a file, the line
# that reloads the skill instead of the skill itself.
# Spec: RT-6.7 in docs/arc42/06-runtime-view.md.
#
# Reads only the agent's own posts and the skill (or the line to reload it),
# through the MCP server (RT-6.17). Fails
# open: no server, no bus session, no jq, an API error — exit 0 without
# output, and the session goes on as without the hook.
set -uo pipefail

# shellcheck source=../bin/choirbus-lib.sh
CB_ENV_QUIET=1 CB_ENV_DEFER=1 source "$(cd "$(dirname "$0")/../bin" && pwd)/choirbus-lib.sh"
cb_read_hook_input            # drains the payload; only its session id is used
[[ -z "$CB_ENV_ERR" ]] || exit 0   # names that differ or an old one alone (#169): logged, the hook stays out

# The hook has 10 s (hooks.json); its two calls to the server share 8.
cb_env_set CB_BUS_DEADLINE MM_BUS_DEADLINE "$(( $(date +%s) + 8 ))"
cb_bus_me || exit 0           # the bot's id, for the stats line
cb_bus GET '/v1/handoff?runtime=claude-code' || exit 0

context="$(jq -r '.context // empty | strings' <<<"$CB_BUS_BODY" 2>/dev/null)" || exit 0
[[ -n "$context" ]] || exit 0

cb_stat compact chars="${#context}"
jq -nc --arg c "$context" '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $c}}'
exit 0
