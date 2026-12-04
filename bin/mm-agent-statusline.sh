#!/usr/bin/env bash
# The name before the rename to Choirbus (#356), kept so that permission rules and status-line
# commands naming this path keep working (until 0.113.0, proposed): bin/choirbus-statusline.sh.
exec "$(dirname "$0")/choirbus-statusline.sh" "$@"
