#!/usr/bin/env bash
# Lays out the OpenCode plugin and the pi extension as packages for one release
# (ADR-015, the addition of 2026-12-03, point 3; RT-6.20 step 1, RT-6.27 step 1):
#
#   scripts/pack-packages.sh <commit> <version> <out dir>
#
# <out dir>/opencode and <out dir>/pi each get the commit's own files of the
# plugin or extension (git archive, never the working tree), the bus skill, the
# LICENSE, build-info.json ({"commit", "version"}) and pins.txt, the MCP server's
# dependencies at that commit's uv.lock. In package mode the plugin and the
# extension start the server with uvx from the repository at that commit with
# those pins; nothing else writes build-info.json and nothing commits it.
#
# The publishing workflow (plan row 11) calls this from a verified, signed tag;
# publishing is not done here. Needs git, tar and uv.
set -euo pipefail

die() {
  echo "pack-packages: $*" >&2
  exit 2
}

[[ $# -eq 3 ]] || die "usage: scripts/pack-packages.sh <commit> <version> <out dir>"
commit=$1
version=$2
out=$3
[[ $commit =~ ^[0-9a-f]{40}$ ]] || die "the commit is not 40 lower-case hex digits"
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "the version is not x.y.z"

repo=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
git -C "$repo" cat-file -e "${commit}^{commit}" 2>/dev/null || die "no commit $commit in $repo"
tagged=$(git -C "$repo" show "${commit}:.claude-plugin/plugin.json" |
  sed -n 's/^ *"version": *"\([0-9.]*\)".*/\1/p' | head -n 1)
[[ $tagged == "$version" ]] || die "the commit's .claude-plugin/plugin.json says ${tagged:-no version}, not $version"

parent=$(cd "$(dirname "$out")" 2>/dev/null && pwd -P) || die "the parent of $out does not exist"
out="$parent/$(basename "$out")"
case "$out/" in
  "$(cd "$repo" && pwd -P)/"*) die "$out lies in the checkout: build-info.json is never committed" ;;
esac
if [[ -e $out ]]; then
  [[ -d $out && -z $(ls -A "$out") ]] || die "$out exists and is not an empty directory"
fi
mkdir -p "$out"

work=$(mktemp -d "${TMPDIR:-/tmp}/pack-packages.XXXXXX")
trap 'rm -rf "$work"' EXIT
git -C "$repo" archive --format=tar "$commit" opencode pi skills/ai-agent-bus LICENSE \
  mcp/pyproject.toml mcp/uv.lock mcp/README.md | tar -x -C "$work"

# The pins: exact versions from the commit's uv.lock, a constraints file for uvx.
# uvx checks no hashes (#464, measured with uv 0.13.4), so they carry none; the one
# place to change when the owner decides otherwise (bus ask n1:ai-agent-bus-dev:7933).
pins_export() {
  uv export --quiet --frozen --no-dev --no-emit-project --no-header --no-hashes \
    --directory "$work/mcp" --output-file "$1"
}
pins_export "$work/pins.txt"
grep -q '^[A-Za-z0-9]' "$work/pins.txt" || die "the export of $commit's uv.lock holds no pin"

lay_out() { # <package dir> <files of the commit's package directory…>
  local dir=$1 from
  shift
  mkdir -p "$out/$dir/skills"
  for from in "$@"; do
    cp -R "$work/$dir/$from" "$out/$dir/$from"
  done
  cp -R "$work/skills/ai-agent-bus" "$out/$dir/skills/ai-agent-bus"
  cp "$work/LICENSE" "$out/$dir/LICENSE"
  cp "$work/pins.txt" "$out/$dir/pins.txt"
  printf '{"commit": "%s", "version": "%s"}\n' "$commit" "$version" >"$out/$dir/build-info.json"
}
lay_out opencode server.ts plugin package.json README.md
lay_out pi mattermost-agent-bus.ts package.json README.md

echo "pack-packages: $out/opencode and $out/pi at $commit ($version)"
