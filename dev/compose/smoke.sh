#!/usr/bin/env bash
# The smoke test (docs/smoke-test.md, "Over NATS") against the local stack, as
# rows: smoke.py drives real MCP servers of this checkout (bot-less, over NATS),
# answers their device login as alice (approve.py) and posts as people through
# Mattermost's API. Each check prints PASS, FAIL or NOT RUN with the reason; any
# FAIL exits non-zero.
#
#   ./seed.sh --up && ./smoke.sh     # from nothing
#   ./smoke.sh                       # every row, on a running stack
#   ./smoke.sh 3 4                   # only these rows
#   SMOKE_DEBUG=1 ./smoke.sh 4       # also the events a wait saw instead
set -euo pipefail
cd "$(dirname "$0")"

PY=../../mcp/.venv/bin/python
[ -x "$PY" ] || uv sync --locked --directory ../../mcp
exec "$PY" smoke.py "$@"
