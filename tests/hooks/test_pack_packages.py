"""scripts/pack-packages.sh: the OpenCode plugin and the pi extension laid out as
packages for one commit (RT-6.20 step 1, RT-6.27 step 1; ADR-015, the addition of
2026-12-03, point 3). The package's build-info.json and pins.txt come only from here;
the plugin and the extension read them (opencode/test, pi/test).

Run where the other script tests run: uv run --directory mcp pytest ../tests/hooks
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "pack-packages.sh"
# The repository the workflow passes (github.repository); the one start.py's REPOSITORIES holds.
REPOSITORY = "dembaca/ai-agent-bus"

pytestmark = pytest.mark.skipif(not shutil.which("uv") or not shutil.which("git"), reason="needs uv and git")


def _online() -> bool:
    try:
        socket.create_connection(("pypi.org", 443), timeout=3).close()
        return True
    except OSError:
        return False


# The build pins are resolved on PyPI and read the lock's sdist-only packages from there.
needs_pypi = pytest.mark.skipif(not _online(), reason="needs PyPI for the build pins")


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def pack(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=os.environ.copy())


@pytest.fixture
def outside() -> Iterator[Path]:
    """A directory outside the checkout (pytest's own may lie in it, as in a sandbox)."""
    d = Path(tempfile.mkdtemp(prefix="pack-test-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(scope="module")
def head() -> tuple[str, str]:
    commit = git("rev-parse", "HEAD").strip()
    version = json.loads(git("show", f"{commit}:.claude-plugin/plugin.json"))["version"]
    return commit, version


@needs_pypi
# The repository's name before and after its rename (#356): both are on start.py's list.
@pytest.mark.parametrize("repository", ["dembaca/ai-agent-bus", "dembaca/choirbus"])
def test_rt_6_20_the_packages_carry_the_commit_s_files_build_info_and_pins(outside: Path, head,
                                                                          repository: str) -> None:
    commit, version = head
    out = outside / "out with blank"
    got = pack(commit, version, str(out), repository)
    assert got.returncode == 0, got.stderr
    for pkg, files in (("opencode", ["server.ts", "plugin/choirbus.ts", "plugin/usage.ts", "package.json"]),
                       ("pi", ["choirbus.ts", "package.json"])):
        d = out / pkg
        for f in [*files, "README.md", "LICENSE", "skills/choirbus/SKILL.md", "skills/choirbus/coordinator.md",
                  "start.py", "build-pins.txt"]:
            assert (d / f).is_file(), f"{pkg}/{f}"
        assert (d / "start.py").read_text() == git("show", f"{commit}:scripts/package-start.py")
        # the commit's own files, not the working tree's
        assert (d / files[0]).read_text() == git("show", f"{commit}:{pkg}/{files[0]}")
        assert not (d / "test").exists() and not (d / "bin").exists()  # the bin/ scripts need a checkout
        assert json.loads((d / "build-info.json").read_text()) == {"commit": commit, "version": version,
                                                                   "repository": repository}
        # the packed package.json (plan row 11): publishable, with the version and the repository npm's
        # provenance compares; the checkout's own copy stays private and without a version
        manifest = json.loads((d / "package.json").read_text())
        source = json.loads(git("show", f"{commit}:{pkg}/package.json"))
        assert source["private"] is True and "version" not in source
        assert manifest["name"] == source["name"] == f"@choirbus/{pkg}"
        assert manifest["version"] == version and "private" not in manifest
        assert manifest["repository"] == {"type": "git", "url": f"git+https://github.com/{repository}.git",
                                          "directory": pkg}
        assert manifest["publishConfig"] == {"access": "public"}
        assert {k: v for k, v in manifest.items() if k not in ("version", "repository")} == \
            {k: v for k, v in source.items() if k != "private"}
        # every file the package needs is in its `files` list (README, LICENSE, package.json always are)
        listed = manifest["files"]
        for f in ["start.py", "build-info.json", "pins.txt", "build-pins.txt", "skills/"]:
            assert f in listed, (pkg, f)
        # every pin with its hashes (the owner's decision of 2026-12-03: an own environment with hashes)
        pins = (d / "pins.txt").read_text()
        blocks = re.findall(r"^([A-Za-z0-9._-]+)==([^ \\]+)[^\n]*\\\n((?:    --hash=sha256:[0-9a-f]{64}[ \\]*\n)+)",
                            pins, re.M)
        names = [b[0] for b in blocks]
        assert len(names) == len(re.findall(r"^[A-Za-z0-9]", pins, re.M)), "a pin without a hash"
        assert "nats-py" in names and "choirbus" not in names
        build = (d / "build-pins.txt").read_text()
        built = re.findall(r"^([A-Za-z0-9._-]+)==", build, re.M)
        assert "hatchling" in built and "setuptools" in built, build  # the project's backend, nkeys's
        assert build.count("--hash=sha256:") >= len(built)
    # the plugin and the extension accept what the script wrote, a path with a blank too
    if shutil.which("node"):
        probe = ("import { readPackage as a } from %s; import { readPackage as b } from %s;"
                 "const x = a(process.argv[1]), y = b(process.argv[2]);"
                 "console.log(JSON.stringify([x.commit, y.commit, typeof x, typeof y]))") % (
            json.dumps(str(ROOT / "opencode" / "plugin" / "choirbus.ts")),
            json.dumps(str(ROOT / "pi" / "choirbus.ts")))
        ran = subprocess.run(["node", "--input-type=module", "-e", probe, str(out / "opencode"), str(out / "pi")],
                             capture_output=True, text=True)
        assert ran.returncode == 0, ran.stderr
        assert json.loads(ran.stdout) == [commit, commit, "object", "object"]


def test_rt_6_20_the_script_refuses_a_repository_off_start_py_s_list(outside: Path, head) -> None:
    """Plan row 11: the workflow passes github.repository; anything but an entry of the
    commit's own start.py REPOSITORIES fails here, before anything is laid out."""
    commit, version = head
    for bad in ("someone/ai-agent-bus", "someone/choirbus", "dembaca/ai-agent-bus.git", "dembaca/ai-agent-bus/x",
                "Dembaca/ai-agent-bus", "", "dembaca/../ai-agent-bus", "dembaca//ai-agent-bus",
                "x@dembaca/ai-agent-bus", "https://github.com/dembaca/ai-agent-bus", "dembaca/ai-agent-bus.",
                "dembaca/ai-agent-bus dembaca/ai-agent-bus", "dembaca/ai-agent-bus\n", "*"):
        got = pack(commit, version, str(outside / "a"), bad)
        assert got.returncode == 2, (bad, got.stderr)
        assert "is not one of: dembaca/ai-agent-bus" in got.stderr, (bad, got.stderr)
        assert not (outside / "a").exists()
    # a commit before the list (its start.py names none) is refused too; a shallow clone may lack it
    if subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", "fe003392^{commit}"]).returncode != 0:
        return
    old = git("rev-parse", "fe003392^{commit}").strip()
    old_version = json.loads(git("show", f"{old}:.claude-plugin/plugin.json"))["version"]
    got = pack(old, old_version, str(outside / "a"), REPOSITORY)
    assert got.returncode == 2 and "names no REPOSITORIES" in got.stderr, got.stderr


@needs_pypi
def test_rt_6_20_the_script_refuses_a_commit_version_or_place_it_cannot_vouch_for(outside: Path, head) -> None:
    commit, version = head
    for args, why in (
        ([commit[:39], version], "the commit is not 40 lower-case hex digits"),
        ([commit.upper(), version], "the commit is not 40 lower-case hex digits"),
        (["--from x", version], "the commit is not 40 lower-case hex digits"),
        ([commit, "1.2"], "the version is not x.y.z"),
        ([commit, "9.9.9"], f"plugin.json says {version}, not 9.9.9"),
        (["f" * 40, version], "no commit"),
    ):
        got = pack(*args, str(outside / "a"), REPOSITORY)
        assert got.returncode == 2 and why in got.stderr, (args, got.stderr)
        assert not (outside / "a").exists()
    full = outside / "full"
    full.mkdir()
    (full / "x").write_text("")
    got = pack(commit, version, str(full), REPOSITORY)
    assert got.returncode == 2 and "is not an empty directory" in got.stderr
    inside = ROOT / "pack-test-out"
    got = pack(commit, version, str(inside), REPOSITORY)
    assert got.returncode == 2 and "lies in the checkout: build-info.json is never committed" in got.stderr
    assert not inside.exists()
    # an out dir that is a link (into the checkout or anywhere) is refused, also an empty one
    link = outside / "link"
    link.symlink_to(ROOT / "opencode")
    got = pack(commit, version, str(link), REPOSITORY)
    assert got.returncode == 2 and "is a symbolic link" in got.stderr
    # a link on the way into the checkout: refused once the directory is resolved
    (outside / "via").symlink_to(ROOT)
    got = pack(commit, version, str(outside / "via" / "pack-test-out2"), REPOSITORY)
    assert got.returncode == 2 and "lies in the checkout" in got.stderr
    assert not (ROOT / "pack-test-out2").exists()
    assert pack(commit, version).returncode == 2
    assert pack(commit, version, str(outside / "b")).returncode == 2  # no repository: usage


def test_rt_6_20_no_build_info_or_pins_in_the_tree() -> None:
    """Nothing commits a package build, and nothing hides one: a planted build-info.json in a
    checkout shows in `git status` (the plugin and the extension ignore it there anyway: a
    checkout is never a package)."""
    tracked = git("ls-files").split("\n")
    assert not [p for p in tracked if p.endswith(("build-info.json", "/pins.txt", "/build-pins.txt"))]
    ignored = (ROOT / ".gitignore").read_text()
    assert "build-info.json" not in ignored and "pins.txt" not in ignored
