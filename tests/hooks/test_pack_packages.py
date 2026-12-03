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
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "pack-packages.sh"

pytestmark = pytest.mark.skipif(not shutil.which("uv") or not shutil.which("git"), reason="needs uv and git")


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


def test_rt_6_20_the_packages_carry_the_commit_s_files_build_info_and_pins(outside: Path, head) -> None:
    commit, version = head
    out = outside / "out with blank"
    got = pack(commit, version, str(out))
    assert got.returncode == 0, got.stderr
    for pkg, files in (("opencode", ["server.ts", "plugin/mattermost-agent-bus.ts", "plugin/usage.ts", "package.json"]),
                       ("pi", ["mattermost-agent-bus.ts", "package.json"])):
        d = out / pkg
        for f in [*files, "README.md", "LICENSE", "skills/ai-agent-bus/SKILL.md", "skills/ai-agent-bus/coordinator.md"]:
            assert (d / f).is_file(), f"{pkg}/{f}"
        # the commit's own files, not the working tree's
        assert (d / files[0]).read_text() == git("show", f"{commit}:{pkg}/{files[0]}")
        assert not (d / "test").exists() and not (d / "bin").exists()  # the bin/ scripts need a checkout
        assert json.loads((d / "build-info.json").read_text()) == {"commit": commit, "version": version}
        pins = (d / "pins.txt").read_text()
        lines = [line for line in pins.splitlines() if re.match(r"^[A-Za-z0-9]", line)]
        assert lines and all(re.match(r"^[A-Za-z0-9._-]+==[^ ]+( ; .*)?$", line) for line in lines), pins
        assert "--hash" not in pins and not [line for line in lines if line.startswith("mattermost-ai-agent-bus")]
        assert "nats-py==2.16.0" in lines
    # the plugin and the extension accept what the script wrote, a path with a blank too
    if shutil.which("node"):
        probe = ("import { readPackage as a } from %s; import { readPackage as b } from %s;"
                 "const x = a(process.argv[1]), y = b(process.argv[2]);"
                 "console.log(JSON.stringify([x.commit, y.commit, typeof x, typeof y]))") % (
            json.dumps(str(ROOT / "opencode" / "plugin" / "mattermost-agent-bus.ts")),
            json.dumps(str(ROOT / "pi" / "mattermost-agent-bus.ts")))
        ran = subprocess.run(["node", "--input-type=module", "-e", probe, str(out / "opencode"), str(out / "pi")],
                             capture_output=True, text=True)
        assert ran.returncode == 0, ran.stderr
        assert json.loads(ran.stdout) == [commit, commit, "object", "object"]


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
        got = pack(*args, str(outside / "a"))
        assert got.returncode == 2 and why in got.stderr, (args, got.stderr)
        assert not (outside / "a").exists()
    full = outside / "full"
    full.mkdir()
    (full / "x").write_text("")
    got = pack(commit, version, str(full))
    assert got.returncode == 2 and "is not an empty directory" in got.stderr
    inside = ROOT / "pack-test-out"
    got = pack(commit, version, str(inside))
    assert got.returncode == 2 and "lies in the checkout: build-info.json is never committed" in got.stderr
    assert not inside.exists()
    assert pack(commit, version).returncode == 2


def test_rt_6_20_no_build_info_or_pins_in_the_tree() -> None:
    """Nothing commits a package build: build-info.json switches a checkout into package mode."""
    tracked = git("ls-files").split("\n")
    assert not [p for p in tracked if p.endswith(("build-info.json", "/pins.txt"))]
    ignored = (ROOT / ".gitignore").read_text()
    for p in ("opencode/build-info.json", "opencode/pins.txt", "pi/build-info.json", "pi/pins.txt"):
        assert p in ignored
