"""The MCP server started from a harness's package, without a checkout (RT-6.20 step 1,
RT-6.27 step 1; ADR-015, the addition of 2026-12-03, point 3): its version from the
installed package, the skill only from its own package, the commit the package names
(`CB_RUNNING_COMMIT`, informing only), and the check of its dependencies against the
commit's uv.lock at the start."""
from __future__ import annotations

import importlib.metadata
import logging
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from mattermost_ai_agent_bus import entry, hostsettings, pins, release, server, served

MCP = Path(__file__).resolve().parents[1]
SRC = MCP / "src" / "mattermost_ai_agent_bus"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def test_rt_6_20_the_version_without_a_checkout_is_the_installed_package_s(tmp_path, monkeypatch):
    """RT-6.20 and RT-6.27 step 1: no `.claude-plugin/plugin.json` beside the server
    (the package's own environment): the version is the installed distribution's."""
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(importlib.metadata, "version",
                        lambda name: "0.110.0" if name == release.DIST else "0")
    assert release._plugin_version() == "0.110.0"
    monkeypatch.setattr(server, "__file__", str(tmp_path / "a" / "b" / "c" / "server.py"))
    assert server._plugin_version() == "0.110.0"
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "not a version")
    assert release._plugin_version() == ""
    assert server._plugin_version() == "unknown"

    def missing(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(importlib.metadata, "version", missing)
    assert release.dist_version() == ""


def test_rt_6_20_a_checkout_s_version_is_still_its_plugin_json():
    plugin = (MCP.parent / ".claude-plugin" / "plugin.json").read_text()
    assert f'"version": "{release.VERSION}"' in plugin


def test_rt_6_20_the_skill_comes_from_the_own_package_else_the_tree(tmp_path, monkeypatch):
    """RT-6.20 and RT-6.27 step 1: the wheel's copy first, the checkout's beside it
    otherwise; a checkout's package directory holds none."""
    assert not (SRC / "skills").exists(), "a checkout's package carries no skill copy"
    assert release.SKILL_FILE == MCP.parent / "skills" / "ai-agent-bus" / "SKILL.md"
    packaged = tmp_path / "pkg" / "skills" / "ai-agent-bus" / "SKILL.md"
    monkeypatch.setattr(release, "PACKAGED_SKILL", packaged)
    assert release._skill_file() == MCP.parent / "skills" / "ai-agent-bus" / "SKILL.md"
    packaged.parent.mkdir(parents=True)
    packaged.write_text("the package's skill")
    assert release._skill_file() == packaged


def test_rt_6_20_no_environment_variable_names_the_skill(tmp_path, monkeypatch):
    """RT-6.20 step 1: a path an agent can name would hand it its own instructions, so
    the skill's place is never read from the environment."""
    planted = tmp_path / "SKILL.md"
    planted.write_text("planted")
    for name in ("CB_SKILL_FILE", "MM_SKILL_FILE", "CB_SKILL", "CB_SKILL_DIR", "CB_AGENT_BUS_ROOT"):
        monkeypatch.setenv(name, str(planted))
    assert release._skill_file() != planted
    for path in SRC.glob("*.py"):
        text = path.read_text()
        assert not re.search(r"environ[^\n]*SKILL|SKILL[A-Z_]*\s*=\s*[^\n]*environ", text), path.name
        assert "CB_SKILL" not in text, path.name


def test_rt_6_20_the_wheel_carries_the_skill_and_the_lock():
    """RT-6.20 step 1: mcp/pyproject.toml puts both into the package (checked for real
    with a real install from git in the build PR, #464)."""
    wheel = tomllib.loads((MCP / "pyproject.toml").read_text())["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["force-include"] == {
        "../skills/ai-agent-bus/SKILL.md": "mattermost_ai_agent_bus/skills/ai-agent-bus/SKILL.md",
        "uv.lock": "mattermost_ai_agent_bus/uv.lock"}
    assert release.PACKAGED_SKILL.relative_to(release.PACKAGE_DIR) == Path("skills/ai-agent-bus/SKILL.md")
    assert release.PACKAGED_LOCK.relative_to(release.PACKAGE_DIR) == Path("uv.lock")


def test_rt_6_20_the_running_commit_is_40_lower_case_hex_or_nothing(caplog):
    """RT-6.20 and RT-6.27 step 1: CB_RUNNING_COMMIT, set by the package, informs only;
    another form is ignored with a log line."""
    assert release.running_commit({release.COMMIT_ENV: COMMIT}) == COMMIT
    assert release.running_commit({}) == ""
    for bad in (COMMIT[:39], COMMIT.upper(), COMMIT[:20] + " " + COMMIT[21:], "--from x",
                COMMIT + "0", " " + COMMIT):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=release.__name__):
            assert release.running_commit({release.COMMIT_ENV: bad}) == ""
        assert "CB_RUNNING_COMMIT ignored" in caplog.text, bad


def test_rt_6_48_the_pin_compares_tag_and_commit_when_the_package_names_its_commit():
    """RT-6.48 step 13 with a package: the commit too; still informing only."""
    tag = f"v{release.VERSION}"
    same = served.Answer({}, tag, COMMIT, "")
    env = {release.COMMIT_ENV: COMMIT}
    assert hostsettings._pin(same, env) == {
        "tag": tag, "commit": COMMIT, "running": tag, "running_commit": COMMIT,
        "compared": "tag and commit", "differs": False}
    other = served.Answer({}, tag, "f" * 40, "")
    assert hostsettings._pin(other, env)["differs"] is True
    assert hostsettings._pin(other, {})["compared"] == "tag"  # a checkout: the tag only
    assert hostsettings._pin(other, {release.COMMIT_ENV: "F" * 40})["compared"] == "tag"
    none = served.Answer({}, "", "", "no pin")
    assert hostsettings._pin(none, env) == {"status": "no pin", "running": tag, "running_commit": COMMIT}


LOCK = """version = 1
requires-python = ">=3.11"

[[package]]
name = "mattermost-ai-agent-bus"
version = "0.110.0"
source = { editable = "." }
dependencies = [
    { name = "httpx" },
    { name = "mcp" },
    { name = "pywin32", marker = "sys_platform == 'win32'" },
]

[package.metadata.requires-dev]
dev = [{ name = "pytest" }]

[[package]]
name = "httpx"
version = "0.28.1"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "Typing_Extensions", marker = "python_full_version < '3.99'" }]

[[package]]
name = "Typing_Extensions"
version = "4.16.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "mcp"
version = "2.3.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "pyjwt", extra = ["crypto"] }, { name = "odd", marker = "weird_var == 'x'" }]

[[package]]
name = "pyjwt"
version = "2.15.1"
source = { registry = "https://pypi.org/simple" }

[package.optional-dependencies]
crypto = [{ name = "cryptography" }]

[[package]]
name = "cryptography"
version = "50.0.2"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pywin32"
version = "312"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "odd"
version = "1"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pytest"
version = "9.0.0"
source = { registry = "https://pypi.org/simple" }
"""
DATA = tomllib.loads(LOCK)
MAC = {"sys_platform": "darwin", "python_full_version": "3.13.1", "python_version": "3.13",
       "implementation_name": "cpython", "platform_python_implementation": "CPython", "os_name": "posix"}
FULL = {"httpx": "0.28.1", "typing-extensions": "4.16.0", "mcp": "2.3.0", "pyjwt": "2.15.1",
        "cryptography": "50.0.2", "mattermost-ai-agent-bus": "9.9.9"}
VCS = {"url": "https://github.com/dembaca/ai-agent-bus", "subdirectory": "mcp",
       "vcs_info": {"vcs": "git", "commit_id": COMMIT, "requested_revision": COMMIT}}


def test_rt_6_20_what_a_no_dev_install_needs_here_follows_markers_and_extras():
    """RT-6.20 step 1: the project's dependencies (never its dev group), transitively,
    each edge whose marker holds here or that has none, with the extras an edge names;
    an edge whose marker the check cannot decide is not required."""
    assert pins.required(DATA, MAC) == {"httpx", "typing-extensions", "mcp", "pyjwt", "cryptography"}
    assert "pywin32" in pins.required(DATA, MAC | {"sys_platform": "win32"})
    assert "typing-extensions" not in pins.required(DATA, MAC | {"python_full_version": "3.99.0"})


def test_rt_6_20_the_markers_of_this_lock_are_decided():
    for text, want in (("sys_platform != 'emscripten'", True), ("sys_platform == 'win32'", False),
                       ("python_full_version >= '3.12' and sys_platform == 'emscripten'", False),
                       ("python_full_version < '3.12' or (python_full_version >= '3.12' and "
                        "python_full_version < '3.14' and sys_platform != 'emscripten')", True),
                       ("python_full_version == '3.13.*'", True), ("python_full_version == '3.14.*'", False),
                       ("implementation_name != 'PyPy' and platform_python_implementation != 'PyPy'", True),
                       ("'darwin' == sys_platform", True), ("python_version < '3.13'", False)):
        assert pins.marker(text, MAC) is want, text
    for odd in ("extra == 'x'", "weird_var == 'x'", "sys_platform ~= 'x'", "sys_platform ==", "(sys_platform == 'x'",
                "python_version in '3.11 3.12'", "'3.13' in python_full_version", "python_version not in '3.11'",
                "python_version === '3.13'"):
        with pytest.raises(pins.Undecided):
            pins.marker(odd, MAC)
    # every marker of the shipped lock is decided on this interpreter
    lock = tomllib.loads((MCP / "uv.lock").read_text())
    for pkg in lock["package"]:
        for edge in pkg.get("dependencies", []):
            if "marker" in edge:
                pins.marker(edge["marker"], pins.marker_env())


def test_rt_6_20_installed_versions_are_compared_with_the_lock():
    """RT-6.20 and RT-6.27 step 1: the second line behind the hashes of the package's
    own environment: what is installed is what the commit's lock names."""
    assert pins.differ(DATA, FULL, MAC) == []
    assert pins.differ(DATA, FULL | {"httpx": "0.29.0"}, MAC) == ["httpx 0.29.0 (lock: 0.28.1)"]


def test_rt_6_20_a_distribution_the_lock_does_not_name_refuses():
    """A dependency that came in another way is refused at the start as well, since the
    commit's lock names every package the server may run with (fcae45's read of #557)."""
    assert pins.differ(DATA, FULL | {"smuggled": "1.0"}, MAC) == ["smuggled 1.0 (not in the lock)"]


def test_rt_6_20_a_required_distribution_that_is_missing_refuses():
    """The coordinator's read of #557, point 2: what a no-dev install needs here and is not
    installed; the dev group, another platform's and an undecided edge are not needed."""
    less = {k: v for k, v in FULL.items() if k != "cryptography"}
    assert pins.differ(DATA, less, MAC) == ["cryptography (missing)"]
    assert pins.differ(DATA, {"mattermost-ai-agent-bus": "1"}, MAC) == [
        "cryptography (missing)", "httpx (missing)", "mcp (missing)", "pyjwt (missing)", "typing-extensions (missing)"]


def test_rt_6_20_package_mode_is_an_install_that_is_not_editable():
    """A checkout's `uv run --locked` installs the project editable; anything else is a
    package; without an install at all, only a package's commit says so."""
    assert pins.from_package({}, {"url": "file:///x/mcp", "dir_info": {"editable": True}}) is False
    assert pins.from_package({pins.COMMIT_ENV: COMMIT}, {"dir_info": {"editable": True}}) is False
    assert pins.from_package({}, VCS) is True
    assert pins.from_package({}, {}) is True  # installed from a wheel, no direct_url.json
    assert pins.from_package({}, None) is False
    assert pins.from_package({pins.COMMIT_ENV: COMMIT}, None) is True
    # this test run's own install is the checkout's, editable
    assert pins.from_package({}, pins.direct_url()) is False


class Dist:
    def __init__(self, name: str, version: str) -> None:
        self.metadata = {"Name": name}
        self.version = version


def test_rt_6_20_a_start_with_other_dependencies_is_refused(tmp_path, monkeypatch):
    lock = tmp_path / "uv.lock"
    assert pins.check({}, lock, {"dir_info": {"editable": True}}) == ""  # a checkout: not checked
    assert pins.check() == ""  # this test run: the checkout's editable install
    # package mode without the wheel's uv.lock refuses
    assert pins.check({}, lock, VCS).startswith("this server was installed as a package without its uv.lock")
    monkeypatch.setattr(pins, "marker_env", lambda: MAC)
    monkeypatch.setattr(pins.importlib.metadata, "distributions",
                        lambda: iter([Dist(n, v) for n, v in FULL.items()]))
    lock.write_text(LOCK)
    assert pins.check({}, lock, VCS) == ""
    assert pins.check({pins.COMMIT_ENV: COMMIT}, lock, VCS) == ""
    lock.write_text(LOCK.replace("0.28.1", "0.0.1"))
    why = pins.check({}, lock, VCS)
    assert why.startswith("installed dependencies differ from this release's uv.lock: httpx ")
    assert "(lock: 0.0.1)" in why and "pins were not applied" in why
    lock.write_text("[[package]\n")
    assert "uv.lock is not readable" in pins.check({}, lock, VCS)
    lock.write_bytes(b"\xff\xfe")
    assert "uv.lock is not readable" in pins.check({}, lock, VCS)


def test_rt_6_20_the_package_s_commit_must_be_the_installed_one(tmp_path, monkeypatch):
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK)
    monkeypatch.setattr(pins, "marker_env", lambda: MAC)
    monkeypatch.setattr(pins.importlib.metadata, "distributions",
                        lambda: iter([Dist(n, v) for n, v in FULL.items()]))
    why = pins.check({pins.COMMIT_ENV: "f" * 40}, lock, VCS)
    assert why == f"the package names commit {'f' * 12}, the installed server is {COMMIT[:12]}: reinstall the package"
    # the coordinator's read (n1:ai-agent-bus-dev:8098, point 5): a commit named, none known
    for info in ({}, {"url": "file:///x.whl", "archive_info": {}}, None):
        why = pins.check({pins.COMMIT_ENV: COMMIT}, lock, info)
        assert why.startswith(f"the package names commit {COMMIT[:12]}, but the installed server's commit is not known"), info


def test_rt_6_20_a_versioned_in_marker_is_undecided_not_an_unreadable_lock(tmp_path, monkeypatch):
    """`python_version in '…'` is not decided here: its edge is not required, and the
    check never calls the lock unreadable for it (read of #557, point 6)."""
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK.replace("marker = \"python_full_version < '3.99'\"", "marker = \"python_version in '3.11 3.12'\""))
    monkeypatch.setattr(pins, "marker_env", lambda: MAC)
    monkeypatch.setattr(pins.importlib.metadata, "distributions",
                        lambda: iter([Dist(n, v) for n, v in FULL.items() if n != "typing-extensions"]))
    assert "python_version in '3.11 3.12'" in lock.read_text()
    assert pins.check({}, lock, VCS) == ""


def test_rt_6_20_the_check_runs_before_any_third_party_import():
    """The coordinator's read of #557, point 2: pins.py is the standard library only, and
    entry imports nothing else before the check. What the interpreter itself loaded before
    the probe's first import (a `sitecustomize`, as Homebrew's Python has, #568) is taken as
    the baseline: only what importing entry and pins adds counts. Its limit: a module such a
    `sitecustomize` already loaded (httpx, say) is not seen if entry imports it too; CI's
    Python has no `sitecustomize`, so the guard there stays whole."""
    probe = ("import sys\n"
             "def third():\n"
             "    mods = {m.split('.')[0] for m in sys.modules}\n"
             "    return {m for m in mods if m not in sys.stdlib_module_names and not m.startswith('_')}\n"
             "before = third()\n"
             "import mattermost_ai_agent_bus.entry, mattermost_ai_agent_bus.pins\n"
             "print(sorted(third() - before - {'mattermost_ai_agent_bus'}))\n")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]", out
    source = (SRC / "entry.py").read_text()
    assert source.index("pins.check()") < source.index("from . import config, hostsettings, sandbox")


def test_rt_6_20_the_entry_point_refuses_the_start_with_the_reason_first(monkeypatch, capsys):
    from mattermost_ai_agent_bus import config
    monkeypatch.setattr(pins, "check", lambda: "installed dependencies differ: httpx")
    monkeypatch.setattr(config, "check", lambda: pytest.fail("the check comes first"))
    monkeypatch.setattr(entry, "serve", lambda: pytest.fail("the server must not start"))
    with pytest.raises(SystemExit) as stop:
        entry.main([])
    assert stop.value.code == 1
    assert "ai-agent-bus: installed dependencies differ: httpx" in capsys.readouterr().err
