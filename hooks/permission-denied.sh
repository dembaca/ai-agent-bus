#!/usr/bin/env bash
# PermissionDenied hook: Claude Code's auto mode refused a tool call (#650, RT-6.13 step 8).
#
# Tells this session's MCP server (RT-6.17) which tool, a one-line preview of what it was to
# do and the classifier's reason, each cut at 300 characters; the Stop hook then asks the
# agent once to tell its human over the bus. Exit code and stderr are ignored by Claude
# Code, and nothing is printed: no retry is asked for, and the preview and the reason are
# data from the model's own call, never put back into its context from here.
# Fails open in every direction: no jq, no server, no bus session, an error: exit 0.
set -uo pipefail

# shellcheck source=../cli/choirbus-lib.sh
CB_ENV_QUIET=1 CB_ENV_DEFER=1 source "$(cd "$(dirname "$0")/../cli" && pwd)/choirbus-lib.sh"
cb_read_hook_input
[[ -z "$CB_ENV_ERR" ]] || exit 0
command -v jq >/dev/null 2>&1 || exit 0
# The hook has 5 s (hooks.json); every call to the server fits in 4.
cb_env_set CB_BUS_DEADLINE MM_BUS_DEADLINE "$(( $(date +%s) + 4 ))"

body="$(jq -c '
  def clean($n): if type == "string" then gsub("[\u0000-\u001f\u007f]"; "") | .[0:$n] else "" end;
  def line($n): if type == "string" then gsub("[\r\n]+"; " ") | clean($n) else "" end;
  (.tool_name | clean(300)) as $tool
  | (.tool_input // {}) as $in
  | {tool: $tool,
     preview: (if $tool == "Bash" then ($in.command? | line(300))
               else ($in.file_path? // $in.path? // $in.url? // $in.pattern? // "" | line(300)) end),
     reason: (.reason | clean(300))}' <<<"$CB_HOOK_INPUT" 2>/dev/null)" || exit 0
[[ -n "$body" ]] || exit 0

cb_bus POST /v1/denied "$body" >/dev/null 2>&1 || true
exit 0
