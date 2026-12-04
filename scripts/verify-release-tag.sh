#!/usr/bin/env bash
# Verifies a release tag before anything is published from it (ADR-015, the addition
# of 2026-12-03, point 3: "published only by a workflow from a verified, signed tag";
# RT-6.20 and RT-6.27 step 1; RISK-42):
#
#   scripts/verify-release-tag.sh <tag> <signers file> [<main ref>]
#
# Run inside the repository's checkout. The tag must be:
#   - named exactly v<x.y.z>, without leading zeros, at most six digits a number (the
#     console's pin rule, PIN_TAG_RE in mcp/src/mattermost_ai_agent_bus/served.py);
#   - an annotated tag object under refs/tags/<tag> whose own name is <tag> and which
#     points at a commit directly;
#   - SSH-signed, and `git verify-tag` passes against the keys of <signers file> only:
#     the release keys in authorized_keys form (`<type> <base64> [comment]`, one per
#     line, ssh-ed25519 or sk-ssh-ed25519@openssh.com, no options), the form of the
#     console's CB_CONSOLE_RELEASE_SIGNERS_FILE. The file comes from the repository's
#     settings, never from the tagged tree: one inside the checkout is refused;
#   - on a commit whose .claude-plugin/plugin.json names that version;
#   - on a commit that is an ancestor of <main ref>, a full ref name (default
#     refs/remotes/origin/main; a short name such as origin/main would resolve a tag or
#     branch of that name first): a release is tagged on its merge into main.
#
# No configuration chooses how it verifies: the system and global git configuration
# and every GIT_CONFIG_* variable are left out, replace objects and grafts are off,
# and the verify call fixes the program (ssh-keygen), the format, the signers file and
# an empty revocation list on its command line, which outranks a repository's own
# configuration.
#
# Prints the tag's 40-hex commit on stdout and exits 0; otherwise one reason on stderr
# and exit 1 (2 for a usage error). It checks the tag; it cannot vouch for itself: the
# workflow runs this file from the tagged commit, so the guard against a tag pushed by
# someone else is GitHub's tag ruleset and the publish environment's reviewer.
set -euo pipefail

for name in $(compgen -e); do
  case $name in GIT_CONFIG_KEY_* | GIT_CONFIG_VALUE_*) unset "$name" ;; esac
done
unset GIT_CONFIG GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT GIT_CONFIG_SYSTEM
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null

refuse() {
  echo "verify-release-tag: $*" >&2
  exit 1
}

[[ $# -eq 2 || $# -eq 3 ]] || {
  echo "verify-release-tag: usage: scripts/verify-release-tag.sh <tag> <signers file> [<main ref>]" >&2
  exit 2
}
tag=$1
signers=$2
main=${3:-refs/remotes/origin/main}

[[ $tag =~ ^v(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$ ]] ||
  refuse "the tag ${tag:0:80} is not v<x.y.z> (no leading zeros, no suffix)"
version=${tag#v}
[[ $main == refs/* ]] || refuse "the main ref ${main:0:80} is not a full ref name (refs/…)"

top=$(git rev-parse --show-toplevel 2>/dev/null) || refuse "not inside a git checkout"
top=$(cd "$top" && pwd -P)

# The signers: a file outside the checkout, in the console's form.
[[ -f $signers && -r $signers ]] || refuse "the signers file ${signers:0:200} is not a readable file"
sdir=$(cd "$(dirname "$signers")" && pwd -P)
case "$sdir/" in "$top/"*) refuse "the signers file lies in the checkout: the release keys come from the repository's settings, never from the tree" ;; esac
work=$(mktemp -d "${TMPDIR:-/tmp}/verify-release-tag.XXXXXX")
trap 'rm -rf "$work"' EXIT
allowed="$work/allowed_signers"
: >"$allowed"
n=0
keys=0
while IFS= read -r line || [[ -n $line ]]; do
  n=$((n + 1))
  line=${line%$'\r'}   # a line ending CRLF (a value pasted from another system)
  read -r -a f <<<"$line" || true
  [[ ${#f[@]} -eq 0 || ${f[0]} == \#* ]] && continue
  if [[ ${f[0]} != ssh-ed25519 && ${f[0]} != sk-ssh-ed25519@openssh.com ]] || [[ ${#f[@]} -lt 2 ]] ||
    ! [[ ${f[1]} =~ ^[A-Za-z0-9+/]+={0,2}$ ]]; then
    refuse "signers line $n: not '<type> <base64> [comment]' with type ssh-ed25519 or sk-ssh-ed25519@openssh.com (options are refused)"
  fi
  keys=$((keys + 1))
  ((keys <= 16)) || refuse "the signers file holds more than 16 keys"
  printf 'release %s %s\n' "${f[0]}" "${f[1]}" >>"$allowed"
done <"$signers"
((keys > 0)) || refuse "the signers file holds no key"

# The tag: an annotated object under refs/tags, named as its ref, on a commit.
ref="refs/tags/$tag"
git rev-parse -q --verify "$ref" >/dev/null || refuse "no tag $tag"
[[ $(git cat-file -t "$ref") == tag ]] || refuse "$tag is a lightweight tag: a release tag is an annotated, signed tag object"
git cat-file tag "$ref" >"$work/tag"
header() { sed -n "1,/^\$/s/^$1 //p" "$work/tag" | head -n 1; }
[[ $(header tag) == "$tag" ]] || refuse "the tag object is named $(header tag | cut -c1-80), not $tag: a tag is never renamed"
[[ $(header type) == commit ]] || refuse "$tag does not point at a commit"
grep -qx -- '-----BEGIN SSH SIGNATURE-----' "$work/tag" || refuse "$tag carries no SSH signature"

if ! git -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen -c gpg.ssh.revocationFile=/dev/null \
  -c "gpg.ssh.allowedSignersFile=$allowed" verify-tag "$ref" >"$work/out" 2>&1; then
  echo "verify-release-tag: git verify-tag says:" >&2
  sed 's/^/  /' "$work/out" | head -n 5 >&2
  refuse "the signature of $tag does not verify against the release keys given"
fi
grep -q '^Good "git" signature for release with ' "$work/out" ||
  refuse "the signature of $tag is not by one of the release keys given"

commit=$(git rev-parse --verify "$ref^{commit}")
[[ $commit =~ ^[0-9a-f]{40}$ ]] || refuse "the commit of $tag is not 40 hex digits"

have=$(git show "$commit:.claude-plugin/plugin.json" 2>/dev/null |
  python3 -I -c 'import json, sys
try:
    v = json.load(sys.stdin).get("version")
except Exception:
    v = None
print(v if isinstance(v, str) else "")') || have=""
[[ $have == "$version" ]] ||
  refuse "the commit's .claude-plugin/plugin.json says ${have:-no version}, not $version"

git rev-parse -q --verify "$main^{commit}" >/dev/null || refuse "no $main to check the commit against"
git merge-base --is-ancestor "$commit" "$main" ||
  refuse "$tag's commit $commit is not on $main: a release is tagged on its merge into main"

echo "$commit"
