"""The MCP server started from a harness's package, without a checkout (RT-6.20 step 1,
RT-6.27 step 1; ADR-015, the addition of 2026-12-03, point 3): its version from the
installed package, the skill only from its own package, the commit the package names
(`CB_RUNNING_COMMIT`, informing only), and the check of its dependencies against the
commit's uv.lock at the start."""
from __future__ import annotations

import importlib.metadata
import logging
import re
import tomllib
from pathlib import Path

import pytest

from mattermost_ai_agent_bus import entry, hostsettings, release, server, served

MCP = Path(__file__).resolve().parents[1]
SRC = MCP / "src" / "mattermost_ai_agent_bus"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def test_rt_6_20_the_version_without_a_checkout_is_the_installed_package_s(tmp_path, monkeypatch):
    """RT-6.20 and RT-6.27 step 1: no `.claude-plugin/plugin.json` beside the server
    (the package's uvx install): the version is the installed distribution's."""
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
    with uvx from git in the build PR, #464)."""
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

[[package]]
name = "httpx"
version = "0.28.1"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "Typing_Extensions"
version = "4.16.0"
source = { registry = "https://pypi.org/simple" }
"""


def test_rt_6_20_installed_versions_are_compared_with_the_lock():
    """RT-6.20 and RT-6.27 step 1: uvx applies the package's constraints (exact
    versions) but no hashes, so the server checks what it got."""
    assert release.pins_differ(LOCK, {"httpx": "0.28.1", "typing-extensions": "4.16.0",
                                      "mattermost-ai-agent-bus": "9.9.9"}) == []
    assert release.pins_differ(LOCK, {"httpx": "0.29.0", "typing_extensions": "4.16.0"}) == [
        "httpx 0.29.0 (lock: 0.28.1)"]


def test_rt_6_20_a_distribution_the_lock_does_not_name_refuses():
    """A constraint binds only a package that is asked for: a dependency that came in
    another way (a new transitive one, an extra index's, a pins file with a line
    removed) is refused at the start as well, since the commit's lock names every
    package the server may run with (fcae45's read of #557)."""
    assert release.pins_differ(LOCK, {"httpx": "0.28.1", "typing-extensions": "4.16.0",
                                      "smuggled": "1.0"}) == ["smuggled 1.0 (not in the lock)"]
    # a pins file with httpx's line removed: uvx resolves it freely; the lock still names it
    assert release.pins_differ(LOCK, {"httpx": "0.29.0", "typing-extensions": "4.16.0"}) == [
        "httpx 0.29.0 (lock: 0.28.1)"]


def test_rt_6_20_a_start_with_other_dependencies_is_refused(tmp_path, monkeypatch):
    assert release.check_pins(tmp_path / "missing.lock") == ""  # a checkout: no lock in the package
    assert release.check_pins() == ""  # this checkout's package directory holds none
    lock = tmp_path / "uv.lock"

    class Dist:
        def __init__(self, name: str, version: str) -> None:
            self.metadata = {"Name": name}
            self.version = version
    installed = [Dist("httpx", "0.28.1"), Dist("typing_extensions", "4.16.0"),
                 Dist("mattermost-ai-agent-bus", "0.110.0")]
    monkeypatch.setattr(release.importlib.metadata, "distributions", lambda: iter(installed))
    lock.write_text(LOCK)
    assert release.check_pins(lock) == ""
    lock.write_text(LOCK.replace("0.28.1", "0.0.1"))
    why = release.check_pins(lock)
    assert why.startswith("installed dependencies differ from this release's uv.lock: httpx ")
    assert "(lock: 0.0.1)" in why and "pins were not applied" in why
    lock.write_text("[[package]\n")
    assert "uv.lock is not readable" in release.check_pins(lock)
    lock.write_bytes(b"\xff\xfe")
    assert "uv.lock is not readable" in release.check_pins(lock)


def test_rt_6_20_the_entry_point_refuses_the_start_with_the_reason(monkeypatch, capsys):
    monkeypatch.setattr(release, "check_pins", lambda: "installed dependencies differ: httpx")
    monkeypatch.setattr(entry, "serve", lambda: pytest.fail("the server must not start"))
    with pytest.raises(SystemExit) as stop:
        entry.main([])
    assert stop.value.code == 1
    assert "ai-agent-bus: installed dependencies differ: httpx" in capsys.readouterr().err
