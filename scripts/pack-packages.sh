#!/usr/bin/env bash
# Lays out the OpenCode plugin and the pi extension as packages for one release
# (ADR-015, the addition of 2026-12-03, point 3; RT-6.20 step 1, RT-6.27 step 1):
#
#   scripts/pack-packages.sh <commit> <version> <out dir> <repository>
#
# <repository> is the GitHub repository the commit is fetched from, <owner>/<name>
# (the workflow passes ${{ github.repository }}, never a name written here: the
# repository will be renamed). It must be one of the commit's own start.py's
# REPOSITORIES, compared exactly, so a fork's workflow fails here, not at a start.
#
# <out dir>/opencode and <out dir>/pi each get the commit's own files of the
# plugin or extension (git archive, never the working tree), the bus skill, the
# LICENSE, start.py (scripts/package-start.py), build-info.json ({"commit",
# "version", "repository"}), pins.txt (the MCP server's dependencies at that commit's uv.lock,
# with hashes) and build-pins.txt (what their builds need, with hashes). In package
# mode the plugin and the extension run start.py, which makes an environment of its
# own per commit from those pins (the owner's decision of 2026-12-03, bus ask
# n1:ai-agent-bus-dev:8036); nothing else writes build-info.json and nothing
# commits it. Each packed package.json gets the version, the repository npm's
# provenance and trusted publishing compare ({"type": "git", "url":
# "git+https://github.com/<repository>.git", "directory": "opencode"|"pi"}) and loses
# "private", which the checkout's copy keeps so that `npm publish` there refuses.
#
# The publishing workflow (plan row 11) calls this from a verified, signed tag;
# publishing is not done here. Needs git, tar, python3 and uv, and the network
# (PyPI) for the build pins.
set -euo pipefail

die() {
  echo "pack-packages: $*" >&2
  exit 2
}

[[ $# -eq 4 ]] || die "usage: scripts/pack-packages.sh <commit> <version> <out dir> <repository>"
commit=$1
version=$2
out=$3
repository=$4
[[ $commit =~ ^[0-9a-f]{40}$ ]] || die "the commit is not 40 lower-case hex digits"
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "the version is not x.y.z"

repo=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
git -C "$repo" cat-file -e "${commit}^{commit}" 2>/dev/null || die "no commit $commit in $repo"
tagged=$(git -C "$repo" show "${commit}:.claude-plugin/plugin.json" |
  sed -n 's/^ *"version": *"\([0-9.]*\)".*/\1/p' | head -n 1)
[[ $tagged == "$version" ]] || die "the commit's .claude-plugin/plugin.json says ${tagged:-no version}, not $version"
# The repositories the commit's own start.py accepts (its REPOSITORIES, read, not run).
allowed=$(git -C "$repo" show "${commit}:scripts/package-start.py" 2>/dev/null | python3 -I -c '
import ast, sys
for node in ast.parse(sys.stdin.read()).body:
    if isinstance(node, ast.Assign) and [getattr(t, "id", "") for t in node.targets] == ["REPOSITORIES"]:
        print(" ".join(ast.literal_eval(node.value)))
') || allowed=""
[[ -n $allowed ]] || die "the commit's scripts/package-start.py names no REPOSITORIES"
known=false
for one in $allowed; do [[ $repository == "$one" ]] && known=true; done
$known || die "the repository ${repository:0:120} is not one of: $allowed"

[[ -L $out ]] && die "$out is a symbolic link: name the directory itself"
parent=$(cd "$(dirname "$out")" 2>/dev/null && pwd -P) || die "the parent of $out does not exist"
out="$parent/$(basename "$out")"
checkout=$(cd "$repo" && pwd -P)
inside() { case "$1/" in "$checkout/"*) return 0 ;; esac; return 1; }
inside "$out" && die "$out lies in the checkout: build-info.json is never committed"
if [[ -e $out ]]; then
  [[ -d $out && -z $(ls -A "$out") ]] || die "$out exists and is not an empty directory"
fi
mkdir -p "$out"
# Resolved again once it exists: no link on the way leads into the checkout.
out=$(cd "$out" && pwd -P)
inside "$out" && die "$out lies in the checkout: build-info.json is never committed"

work=$(mktemp -d "${TMPDIR:-/tmp}/pack-packages.XXXXXX")
trap 'rm -rf "$work"' EXIT
git -C "$repo" archive --format=tar "$commit" opencode pi skills/choirbus LICENSE \
  scripts/package-start.py scripts/build-requires.py \
  mcp/pyproject.toml mcp/uv.lock mcp/README.md | tar -x -C "$work"

# The pins: the commit's uv.lock exported with its hashes (no dev group, not the
# project), installed with --require-hashes.
uv export --quiet --no-config --locked --no-dev --no-emit-project --no-header \
  --directory "$work/mcp" --output-file "$work/pins.txt"
grep -q -- '--hash=sha256:' "$work/pins.txt" || die "the export of $commit's uv.lock holds no hashed pin"

# The build pins: the project's build backend and the build needs of each dependency
# the lock has only as an sdist, resolved as of the commit's date (reproducible for a
# commit) with hashes, installed with --require-build-hashes.
when=$(git -C "$repo" show -s --format=%cI "$commit")
python3 -I "$work/scripts/build-requires.py" "$work/mcp/pyproject.toml" "$work/mcp/uv.lock" "$work/pins.txt" |
  uv pip compile --quiet --no-config - --universal --python-version 3.11 --exclude-newer "$when" \
    --generate-hashes --no-header --no-annotate --output-file "$work/build-pins.txt"
grep -q -- '--hash=sha256:' "$work/build-pins.txt" || die "the build pins of $commit hold no hashed pin"

lay_out() { # <package dir> <files of the commit's package directory…>
  local dir=$1 from
  shift
  mkdir -p "$out/$dir/skills"
  for from in "$@"; do
    cp -R "$work/$dir/$from" "$out/$dir/$from"
  done
  cp -R "$work/skills/choirbus" "$out/$dir/skills/choirbus"
  cp "$work/LICENSE" "$out/$dir/LICENSE"
  cp "$work/pins.txt" "$out/$dir/pins.txt"
  cp "$work/build-pins.txt" "$out/$dir/build-pins.txt"
  cp "$work/scripts/package-start.py" "$out/$dir/start.py"
  printf '{"commit": "%s", "version": "%s", "repository": "%s"}\n' "$commit" "$version" "$repository" \
    >"$out/$dir/build-info.json"
  # The packed package.json only: the version, the repository, no "private".
  python3 -I - "$out/$dir/package.json" "$version" "$repository" "$dir" <<'PY'
import json, os, sys
path, version, repository, directory = sys.argv[1:]
with open(path, encoding="utf-8") as f:
    data = json.load(f)
data = {"name": data["name"], "version": version,
        **{k: v for k, v in data.items() if k not in ("name", "version", "private", "repository")},
        "repository": {"type": "git", "url": f"git+https://github.com/{repository}.git", "directory": directory}}
with open(path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
# Every entry of the package's `files` is laid out: npm pack does not fail on a missing one, so
# a new file left off the lay_out line below would ship a package without it (#622's tui.ts).
root = os.path.dirname(path)
missing = [f for f in data.get("files", []) if not os.path.exists(os.path.join(root, f))]
if missing:
    sys.exit(f"pack-packages: {directory}: package.json's files names {', '.join(missing)}, "
             "which the lay_out line does not copy")
PY
}
lay_out opencode server.ts tui.ts plugin package.json README.md
lay_out pi choirbus.ts package.json README.md

echo "pack-packages: $out/opencode and $out/pi at $commit ($version, $repository)"
