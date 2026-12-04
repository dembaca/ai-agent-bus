#!/usr/bin/env bash
# Spike #532, questions 1 and 4: do Vibe's own hooks run (no opt-in flag), also under -p,
# and does a post_agent deny force another turn carrying our reason? Runs inside the
# container (`./run.sh cmd bash /repo/dev/vibe/probe-hooks.sh`), in a scratch project of its
# own: never reads ~/.vibe. One short headless run, bounded by --max-turns and --max-price.
set -euo pipefail

proj="$(mktemp -d /tmp/probe.XXXXXX)"
mkdir -p "$proj/.vibe" "$proj/log"
hook="$proj/.vibe/hook.sh"
cat >"$hook" <<'EOF'
#!/usr/bin/env bash
# Logs the payload's keys (and the event's own fields, never a transcript) per event.
kind="$1"; log="$(dirname "$0")/../log"
payload="$(cat)"
n=$(find "$log" -name "$kind.*.json" | wc -l | tr -d ' ')
printf '%s\n' "$payload" | jq -c '{hook_event_name, agent_name, source, turn_id,
  keys: keys, prompt: (.prompt // null | tostring | .[0:80]),
  response_text: (.response_text // null | tostring | .[0:120])}' >"$log/$kind.$n.json"
env | grep -E '^(VIBE|PLUGIN|SESSION)' | cut -d= -f1 | sort >"$log/$kind.$n.env" || true
if [[ "$kind" == post_agent && "$n" == 0 ]]; then
  # the turn-end drain: one deny with what the bus has waiting, as our Stop hook does
  jq -nc --arg r "${PROBE_REASON:-BUS-DRAIN: one message is waiting on the bus: reply with the single word DRAINED.}" \
    '{decision: "deny", reason: $r}'
fi
EOF
chmod +x "$hook"
cat >"$proj/.vibe/hooks.toml" <<EOF
[[hooks]]
name = "probe-session-start"
type = "session_start"
command = "$hook session_start"

[[hooks]]
name = "probe-pre-agent"
type = "pre_agent"
command = "$hook pre_agent"

[[hooks]]
name = "probe-post-agent"
type = "post_agent"
match = "main"
command = "$hook post_agent"

[[hooks]]
name = "probe-session-end"
type = "session_end"
command = "$hook session_end"
EOF

# what the basic level's AGENTS.md would say about the turn-end hook (PROBE_AGENTS)
[[ -n "${PROBE_AGENTS:-}" ]] && printf '%s\n' "$PROBE_AGENTS" >"$proj/AGENTS.md"
cd "$proj"
set +e
vibe --trust --workdir "$proj" --max-turns 4 --max-price 0.05 --disabled-tools bash --output json \
  -p "${PROBE_PROMPT:-Reply with the single word HELLO and nothing else.}" >"$proj/out.json" 2>"$proj/stderr.txt"
echo "vibe exit: $?"
set -e
echo "--- messages (role: first 160 characters):"
jq -r 'if type == "array" then .[] else (.messages // .)[]? end
  | "\(.role // .type // (keys | join(","))): \((.content // .text // .reason // .message // "") | tostring | .[0:200])"' "$proj/out.json" 2>/dev/null \
  || { echo "(not a message list; top-level keys:)"; jq -r 'keys? // type' "$proj/out.json"; }
echo "--- hooks that ran (file per run):"
ls "$proj/log"
for f in "$proj"/log/*.json; do echo "$(basename "$f"): $(cat "$f")"; done
for f in "$proj"/log/*.env; do echo "$(basename "$f"): $(tr '\n' ' ' <"$f")"; done
echo "--- stderr (last lines):"
tail -n 15 "$proj/stderr.txt"
