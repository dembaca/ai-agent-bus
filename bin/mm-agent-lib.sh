#!/usr/bin/env bash
# The name before the rename to Choirbus (#356), kept so that permission rules and status-line
# commands naming this path keep working (until 0.113.0, proposed): bin/choirbus-lib.sh.
# shellcheck shell=bash
# shellcheck source=choirbus-lib.sh
source "${BASH_SOURCE[0]%/*}/choirbus-lib.sh"
# The library's functions under their old prefix too, for scripts of their own that source this
# path and call mm_* (corral helpers, people's scripts; until 0.113.0, proposed): each mm_<name>
# calls cb_<name>.
while IFS= read -r f; do
  eval "mm_${f#cb_}() { ${f} \"\$@\"; }"
done < <(compgen -A function cb_)
unset f
