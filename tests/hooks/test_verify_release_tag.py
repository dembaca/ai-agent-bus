"""scripts/verify-release-tag.sh: the publishing workflow's check of a release tag before it
packs and publishes the OpenCode plugin and the pi extension (RT-6.20 and RT-6.27 step 1;
ADR-015, the addition of 2026-12-03, point 3; RISK-42). Ephemeral SSH keys and a
throw-away repository under $TMPDIR; no tag in the real repository.

Run where the other script tests run: uv run --directory mcp pytest ../tests/hooks
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "verify-release-tag.sh"
SK = "sk-ssh-ed25519" + chr(64) + "openssh.com"  # a security key's type

pytestmark = pytest.mark.skipif(not shutil.which("git") or not shutil.which("ssh-keygen"),
                                reason="needs git and ssh-keygen")

# The user's own git configuration never takes part (a signing program, a signers file).
ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


class Repo:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.dir = base / "repo"
        for name in ("release", "other"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(base / name)],
                           check=True, env=ENV)
        self.signers = base / "signers"
        self.signers.write_text("# the release keys\n\n" + (base / "release.pub").read_text())
        self.git("init", "-q", "-b", "main", str(self.dir), cwd=base)
        self.commit("1.2.3")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", *args], cwd=cwd or self.dir, check=True, capture_output=True, text=True,
                              env=ENV).stdout.strip()

    def commit(self, version: str, extra: dict[str, str] | None = None) -> str:
        (self.dir / ".claude-plugin").mkdir(exist_ok=True)
        (self.dir / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "x", "version": version}))
        for path, text in (extra or {}).items():
            (self.dir / path).parent.mkdir(parents=True, exist_ok=True)
            (self.dir / path).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", version)
        return self.git("rev-parse", "HEAD")

    def sign(self, tag: str, key: str = "release", at: str = "HEAD") -> None:
        self.git("-c", "gpg.format=ssh", "-c", f"user.signingkey={self.base / key}", "tag", "-s", tag, "-m", tag, at)

    def verify(self, tag: str, signers: Path | None = None, *more: str,
               env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(SCRIPT), tag, str(signers or self.signers), *more], cwd=self.dir,
                              capture_output=True, text=True, env=env or ENV)


@pytest.fixture
def repo() -> Iterator[Repo]:
    base = Path(tempfile.mkdtemp(prefix="verify-tag-"))  # outside the checkout
    try:
        yield Repo(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def refused(got: subprocess.CompletedProcess[str], why: str) -> None:
    assert got.returncode == 1, (got.returncode, got.stdout, got.stderr)
    assert got.stdout == "", "a refusal prints no commit"
    assert why in got.stderr, got.stderr


def test_rt_6_20_a_signed_tag_on_main_naming_its_version_passes(repo: Repo) -> None:
    repo.sign("v1.2.3")
    got = repo.verify("v1.2.3")
    assert got.returncode == 0, got.stderr
    assert got.stdout == repo.git("rev-parse", "HEAD") + "\n"
    # a security key's type is taken too, and a comment; the main ref can be named
    repo.signers.write_text(SK + " " + "A" * 68 + " yubikey\n"
                            + (repo.base / "release.pub").read_text())
    assert repo.verify("v1.2.3", None, "refs/remotes/origin/main").returncode == 0
    # a signers file with CRLF line ends (a value pasted from another system) is taken
    repo.signers.write_text((repo.base / "release.pub").read_text().replace("\n", "\r\n"), newline="")
    assert b"\r\n" in repo.signers.read_bytes()
    assert repo.verify("v1.2.3").returncode == 0, repo.verify("v1.2.3").stderr


def test_rt_6_20_names_that_are_not_v_x_y_z_are_refused_before_any_git_call(repo: Repo) -> None:
    for name in ("v1.2.3-rc1", "v01.2.3", "v1.02.3", "1.2.3", "v1.2", "v1.2.3.4", "v1234567.0.0", "V1.2.3",
                 "v1.2.3 ", "refs/tags/v1.2.3", ""):
        refused(repo.verify(name), "is not v<x.y.z> (no leading zeros, no suffix)")


def test_rt_6_20_unsigned_lightweight_and_missing_tags_are_refused(repo: Repo) -> None:
    refused(repo.verify("v1.2.3"), "no tag v1.2.3")
    repo.git("tag", "v1.2.3")
    refused(repo.verify("v1.2.3"), "v1.2.3 is a lightweight tag")
    repo.git("tag", "-d", "v1.2.3")
    repo.git("tag", "-a", "v1.2.3", "-m", "v1.2.3")
    refused(repo.verify("v1.2.3"), "v1.2.3 carries no SSH signature")


def test_rt_6_20_a_tag_signed_by_another_key_is_refused(repo: Repo) -> None:
    repo.sign("v1.2.3", key="other")
    got = repo.verify("v1.2.3")
    refused(got, "the signature of v1.2.3 does not verify against the release keys given")
    assert "No principal matched" in got.stderr


def test_rt_6_20_a_signers_file_planted_in_the_tagged_tree_is_never_used(repo: Repo) -> None:
    """The tagged tree brings the other key as signers of its own; the script reads only
    the file it is given, and refuses one that lies in the checkout."""
    other = (repo.base / "other.pub").read_text()
    repo.commit("1.2.3", {"release-signers": other, ".github/allowed_signers": f"release {other}"})
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    repo.sign("v1.2.3", key="other")
    refused(repo.verify("v1.2.3"), "does not verify against the release keys given")
    refused(repo.verify("v1.2.3", repo.dir / "release-signers"), "the signers file lies in the checkout")
    refused(repo.verify("v1.2.3", repo.dir / ".github" / "allowed_signers"), "the signers file lies in the checkout")


def test_rt_6_20_a_signers_file_not_in_the_console_s_form_is_refused(repo: Repo) -> None:
    repo.sign("v1.2.3")
    key = (repo.base / "release.pub").read_text()
    for text, why in (("", "holds no key"), ("# none\n\n", "holds no key"),
                      (f"release {key}", "signers line 1: not '<type> <base64> [comment]'"),
                      (f'namespaces="git" {key}', "options are refused"),
                      ("ssh-rsa AAAAB3NzaC1yc2E= x\n", "signers line 1"),
                      ("ssh-ed25519\n", "signers line 1"),
                      (f"{key}ssh-ed25519 not*base64\n", "signers line 2"),
                      (key * 17, "more than 16 keys")):
        repo.signers.write_text(text)
        refused(repo.verify("v1.2.3"), why)
    refused(repo.verify("v1.2.3", repo.base / "missing"), "is not a readable file")


def test_rt_6_20_a_renamed_tag_and_a_tag_on_another_version_are_refused(repo: Repo) -> None:
    # signed as v1.2.4 on a commit whose plugin.json says 1.2.3
    repo.sign("v1.2.4")
    refused(repo.verify("v1.2.4"), "the commit's .claude-plugin/plugin.json says 1.2.3, not 1.2.4")
    # a signed v1.2.3 object put under another tag's name
    repo.sign("v1.2.3")
    obj = repo.git("rev-parse", "refs/tags/v1.2.3")
    repo.git("update-ref", "refs/tags/v1.2.5", obj)
    refused(repo.verify("v1.2.5"), "the tag object is named v1.2.3, not v1.2.5: a tag is never renamed")


def test_rt_6_20_a_tag_off_main_is_refused(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "side")
    repo.commit("1.2.3", {"side.txt": "not merged"})
    repo.sign("v1.2.3")
    refused(repo.verify("v1.2.3"), "is not on refs/remotes/origin/main: a release is tagged on its merge into main")
    refused(repo.verify("v1.2.3", None, "refs/remotes/origin/nothing"), "no refs/remotes/origin/nothing")
    # once merged into main, the same tag passes
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--ff-only", "side")
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert repo.verify("v1.2.3").returncode == 0


def test_rt_6_20_usage(repo: Repo) -> None:
    got = subprocess.run(["bash", str(SCRIPT), "v1.2.3"], cwd=repo.dir, capture_output=True, text=True, env=ENV)
    assert got.returncode == 2 and "usage" in got.stderr


def test_rt_6_20_a_tag_or_branch_named_origin_main_does_not_put_a_tag_on_main(repo: Repo) -> None:
    """The cross-review of PR #570: git resolves the short name origin/main through
    refs/tags/ and refs/heads/ before refs/remotes/, and a full clone brings such a tag
    along. The script checks against the full ref only and refuses a short main ref."""
    repo.git("checkout", "-q", "-b", "side")
    side = repo.commit("1.2.3", {"side.txt": "not merged"})
    repo.sign("v1.2.3")
    repo.git("tag", "origin/main", side)
    repo.git("branch", "origin/main", side)
    # the trap: the short name now means the side commit
    assert subprocess.run(["git", "merge-base", "--is-ancestor", side, "origin/main"], cwd=repo.dir,
                          env=ENV, capture_output=True).returncode == 0
    refused(repo.verify("v1.2.3"), "is not on refs/remotes/origin/main")
    refused(repo.verify("v1.2.3", None, "origin/main"), "the main ref origin/main is not a full ref name")
    refused(repo.verify("v1.2.3", None, "main"), "is not a full ref name")


FAKE_PROGRAM = """#!/bin/sh
echo 'Good "git" signature for release with ED25519 key SHA256:fake'
exit 0
"""


def test_rt_6_20_no_configuration_swaps_the_verifying_program(repo: Repo) -> None:
    """The cross-review of PR #570: a gpg.ssh.program that always says yes, from the
    repository's own configuration or from GIT_CONFIG_* variables, does not make a tag
    signed by another key pass."""
    repo.sign("v1.2.3", key="other")
    fake = repo.base / "fake-ssh-keygen"
    fake.write_text(FAKE_PROGRAM)
    fake.chmod(0o755)
    allowed = repo.base / "allowed"
    allowed.write_text("release " + (repo.base / "release.pub").read_text())
    plain = ["git", "-c", f"gpg.ssh.allowedSignersFile={allowed}", "verify-tag", "v1.2.3"]
    by_count = {**ENV, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "gpg.ssh.program", "GIT_CONFIG_VALUE_0": str(fake)}
    by_params = {**ENV, "GIT_CONFIG_PARAMETERS": f"'gpg.ssh.program'='{fake}'"}
    for env in (by_count, by_params):
        # the trap: plain git believes the fake
        assert subprocess.run(plain, cwd=repo.dir, env=env, capture_output=True).returncode == 0
        refused(repo.verify("v1.2.3", env=env), "does not verify against the release keys given")
    repo.git("config", "gpg.ssh.program", str(fake))
    assert subprocess.run(plain, cwd=repo.dir, env=ENV, capture_output=True).returncode == 0
    refused(repo.verify("v1.2.3"), "does not verify against the release keys given")
    # a global configuration file is not read either
    glob = repo.base / "gitconfig"
    glob.write_text(f"[gpg \"ssh\"]\n\tprogram = {fake}\n")
    repo.git("config", "--unset", "gpg.ssh.program")
    refused(repo.verify("v1.2.3", env={**ENV, "GIT_CONFIG_GLOBAL": str(glob)}), "does not verify")
    # the good tag still passes under the same environments
    repo.git("tag", "-d", "v1.2.3")
    repo.sign("v1.2.3")
    for env in (by_count, by_params, {**ENV, "GIT_CONFIG_GLOBAL": str(glob)}):
        assert repo.verify("v1.2.3", env=env).returncode == 0
