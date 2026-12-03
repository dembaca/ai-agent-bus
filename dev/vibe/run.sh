#!/usr/bin/env bash
# Spike #532: Mistral Vibe CLI in a container (README.md here).
#   ./run.sh login   the owner's one-time Mistral login, kept in the volume
#   ./run.sh key     the same with a Mistral API key typed in (hidden), when the browser sign-in cannot open
#   ./run.sh shell   a shell with the repo (read-only), the bus MCP server configured and
#                    the dev stack's ports forwarded; then run vibe in it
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
  -e BUS_HOST=host.docker.internal -e TERM="${TERM:-xterm-256color}"
  -v "$VOLUME:/home/vibe/.vibe")

case "${1:-}" in
  build) build ;;
  login)
    docker image inspect "$IMAGE" >/dev/null 2>&1 || build
    docker run "${common[@]}" "$IMAGE" vibe --setup ;;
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
  *) echo "usage: $0 build|login|key|shell" >&2; exit 2 ;;
esac
