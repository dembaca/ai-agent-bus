#!/usr/bin/env bash
# SubagentStop hook (#664, RT-6.6 step 14): a subagent finished. Its input carries the session's
# background_tasks, so the presence card's count of background work (subagents and jobs) is
# brought up to date between two turns. Posts numbers only (cb_background_report), never blocks
# and never prints: it fails open in every direction, like the other turn hooks.
set -uo pipefail
# shellcheck source=../cli/choirbus-lib.sh
CB_ENV_QUIET=1 CB_ENV_DEFER=1 source "$(cd "$(dirname "$0")/../cli" && pwd)/choirbus-lib.sh"
cb_read_hook_input
[[ -z "$CB_ENV_ERR" ]] || exit 0
cb_env_set CB_BUS_DEADLINE MM_BUS_DEADLINE "$(( $(date +%s) + 3 ))"
cb_background_report
exit 0
