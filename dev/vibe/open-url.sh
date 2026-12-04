#!/usr/bin/env bash
# Spike #532: Vibe's sign-in calls this as $BROWSER instead of a browser, which the
# container lacks. The sign-in waits by polling Mistral, not on a local callback, so any
# browser may open the link: this hands it to run.sh on the host, which opens it there.
set -euo pipefail
url="${1:-}"
[[ "$url" == https://* ]] || exit 1
printf '%s\n' "$url" > /login-url/url
