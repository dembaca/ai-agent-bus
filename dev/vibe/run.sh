#!/usr/bin/env bash
# Spike #532: Mistral Vibe CLI in a container (README.md here).
#   ./run.sh login   the owner's one-time Mistral login, kept in the volume
#   ./run.sh key     the same with a Mistral API key typed in (hidden), when the browser sign-in cannot open
#   ./run.sh shell   a shell with the repo (read-only), the bus MCP server configured and
#                    the dev stack's ports forwarded; then run vibe in it
#   ./run.sh cmd ... the same container without a terminal, running one command (an agent's
#                    non-interactive runs: `./run.sh cmd vibe -p "..." --max-turns 3`)
#   ./run.sh build   (re)build the image
# No credential passes through this script: the login is typed into Vibe by the owner and
# lands in the named volume only.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO="$(cd "$HERE/../.." && pwd -P)"
IMAGE="${VIBE_IMAGE:-vibe-532:dev}"
VOLUME="${VIBE_VOLUME:-vibe-532-home}"
CA="$REPO/dev/compose/secrets/ca.pem"

build() { docker build -f "$HERE/Dockerfile" -t "$IMAGE" "$REPO"; }

common=(--rm -it --add-host=host.docker.internal:host-gateway
  -e VIBE_STACK_HOST=host.docker.internal -e TERM="${TERM:-xterm-256color}"
  -v "$VOLUME:/home/vibe/.vibe")

case "${1:-}" in
  build) build ;;
  login)
    docker image inspect "$IMAGE" >/dev/null 2>&1 || build
    # The container has no browser: Vibe hands its sign-in link to open-url.sh, which drops it
    # in a shared directory; this watcher opens it in the host's browser (https only).
    drop="$(mktemp -d "${TMPDIR:-/tmp}/vibe-login.XXXXXX")"
    ( for _ in $(seq 600); do
        if [[ -s "$drop/url" ]]; then
          url="$(head -n1 "$drop/url")"
          if [[ "$url" == https://* ]]; then
            open "$url" 2>/dev/null || xdg-open "$url" 2>/dev/null || echo "open this: $url" >&2
          fi
          break
        fi
        sleep 1
      done ) &
    watcher=$!
    docker run "${common[@]}" -v "$drop:/login-url" -e BROWSER="/usr/local/bin/vibe-open-url %s" \
      "$IMAGE" vibe --setup || true
    kill "$watcher" 2>/dev/null || true
    rm -rf "$drop" ;;
  key)
    # The browser sign-in cannot open a browser from the container: the owner types a
    # Mistral API key instead (hidden input), stored as $VIBE_HOME/.env (0600), which Vibe reads.
    docker image inspect "$IMAGE" >/dev/null 2>&1 || build
    # shellcheck disable=SC2016  # expanded inside the container, not here
    docker run "${common[@]}" "$IMAGE" bash -c \
      'umask 077; read -rsp "Mistral API key (hidden): " k; echo
       [[ -n "$k" ]] || { echo "no key given" >&2; exit 1; }
       printf "MISTRAL_API_KEY=%s\n" "$k" > "$HOME/.vibe/.env"; echo "saved in the volume"' ;;
  shell)
    docker image inspect "$IMAGE" >/dev/null 2>&1 || build
    [[ -f "$CA" ]] || { echo "run.sh: no stack seeded ($CA missing): cd dev/compose && ./seed.sh --up" >&2; exit 2; }
    docker run "${common[@]}" -v "$REPO:/repo:ro" -v "$CA:/bus/ca.pem:ro" "$IMAGE" bash ;;
  cmd)
    shift
    docker image inspect "$IMAGE" >/dev/null 2>&1 || build
    [[ -f "$CA" ]] || { echo "run.sh: no stack seeded ($CA missing): cd dev/compose && ./seed.sh --up" >&2; exit 2; }
    # no -t: run from a script or an agent's shell; -i keeps stdin for a piped prompt
    # VIBE_NAME names the container, so a second shell can `docker exec` into a run in progress
    docker run --rm -i ${VIBE_NAME:+--name "$VIBE_NAME"} --add-host=host.docker.internal:host-gateway -e VIBE_STACK_HOST=host.docker.internal \
      -e TERM=dumb -v "$VOLUME:/home/vibe/.vibe" -v "$REPO:/repo:ro" -v "$CA:/bus/ca.pem:ro" \
      "$IMAGE" "$@" ;;
  *) echo "usage: $0 build|login|key|shell|cmd <command>" >&2; exit 2 ;;
esac
