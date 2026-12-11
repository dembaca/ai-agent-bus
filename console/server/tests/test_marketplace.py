"""``GET /marketplace.json``: Claude Code's marketplace from the verified pin
(ADR-015, the addition of 2026-12-06; RT-6.48 steps 15 to 17)."""
from __future__ import annotations

import ast
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from console_server import app, auth, config, marketplace
from console_server.app import Console
from console_server.pin import Pin
from test_http import get
from test_served import FIX, REAL_COMMIT, ask, find, no_cors, pinned, started

REPO = "dembaca/ai-agent-bus"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
ROOT = Path(__file__).resolve().parents[3]


def with_repo(settings: config.Settings, name: str = "choirbus") -> config.Settings:
    return dataclasses.replace(settings, marketplace_repo=REPO, marketplace_name=name)


def verified(monkeypatch: pytest.MonkeyPatch, tag: str = "v0.111.0") -> Pin:
    """The pin check stood in by one verified pin (no real tag of v0.111.0
    exists yet); the console holds the object load returns."""
    held = Pin("verified", tag, COMMIT)
    monkeypatch.setattr(app.pin, "load", lambda *a: held)
    return held


def plain() -> config.Settings:
    return config.Settings(public_url="http://127.0.0.1:8747", login_off=True)


# --- the body -----------------------------------------------------------------------

def test_the_catalog_names_the_pins_tag_and_commit_and_no_version() -> None:
    body = marketplace.catalog("choirbus", REPO, Pin("verified", "v0.111.0", COMMIT))
    assert body.endswith(b"\n")
    data = json.loads(body.decode("utf-8"))
    assert data == {
        "name": "choirbus", "owner": {"name": "choirbus"},
        "description": "Choirbus, pinned to v0.111.0 by this installation's console",
        "plugins": [{"name": "choirbus",
                     "source": {"source": "github", "repo": REPO, "ref": "v0.111.0",
                                "sha": COMMIT},
                     "description": "Choirbus: coordinate coding agents over a bus"}]}
    assert list(data) == ["name", "owner", "description", "plugins"]
    assert list(data["plugins"][0]["source"]) == ["source", "repo", "ref", "sha"]
    assert b'"version"' not in body


@pytest.mark.parametrize("tag,status", [
    ("v0.111.0", 200), ("v0.112.0", 200), ("v1.0.0", 200), ("v0.111.10", 200),
    ("v0.110.0", 503), ("v0.110.99", 503), ("v0.99.0", 503),
])
def test_the_bound_compares_the_numbers(tag: str, status: int) -> None:
    got = marketplace.answer("choirbus", REPO, Pin("verified", tag, COMMIT))
    assert got is not None and got.status == status


@pytest.mark.parametrize("status", ["no pin", "unsigned", "bad signature", "unknown signer",
                                    "commit mismatch", "tag mismatch"])
def test_an_unverified_pin_is_no_catalog(status: str) -> None:
    got = marketplace.answer("choirbus", REPO, Pin(status))
    assert got is not None and got.status == 503
    assert got.body == b"marketplace: pin not verified\n" and b"sha" not in got.body


def test_no_repository_no_marketplace() -> None:
    assert marketplace.answer("choirbus", "", Pin("verified", "v0.111.0", COMMIT)) is None


# --- over HTTP ----------------------------------------------------------------------

async def test_served_from_the_one_pin_both_paths_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    held = verified(monkeypatch)
    c = await started(with_repo(plain(), "team-bus"))
    try:
        assert c.pin is held
        _s, _h, settings_body = await get(c, "/settings/v1")
        status, headers, body = await get(c, "/marketplace.json")
        assert status == 200 and headers["content-type"] == "application/json"
        source = json.loads(body)["plugins"][0]["source"]
        assert json.loads(settings_body)["pin"] == {"tag": source["ref"], "commit": source["sha"]}
        assert (source["ref"], source["sha"]) == (held.tag, held.commit)
        assert json.loads(body)["name"] == "team-bus"
        assert headers["cache-control"] == "no-store" and no_cors(headers)
        for name, value in (("x-content-type-options", "nosniff"),
                            ("referrer-policy", "no-referrer")):
            assert headers[name] == value
        assert "content-security-policy" in headers
        health = (await get(c, "/healthz"))[2]
        assert health == b"ok\npin: verified\nmarketplace: served"
    finally:
        await c.stop()


@pytest.mark.parametrize("settings,body,line", [
    (pinned(signers="k1.pub"), b"marketplace: pin not verified\n",
     "pin: not verified: unknown signer\nmarketplace: not served: pin not verified"),
    (plain(), b"marketplace: pin not verified\n",
     "pin: no pin\nmarketplace: not served: pin not verified"),
    # the real v0.109.0 tag verifies, but its plugin was not yet named choirbus
    (pinned(), b"marketplace: pin before v0.111.0\n",
     "pin: verified\nmarketplace: not served: pin before v0.111.0"),
])
async def test_no_catalog_without_a_verified_pin_from_v0_111_0(
        settings: config.Settings, body: bytes, line: str) -> None:
    c = await started(with_repo(settings))
    try:
        status, headers, got = await get(c, "/marketplace.json")
        assert (status, got) == (503, body)
        assert headers["content-type"] == "text/plain; charset=utf-8"
        assert headers["cache-control"] == "no-store" and no_cors(headers)
        assert str(FIX) not in got.decode() and REAL_COMMIT not in got.decode()
        assert (await get(c, "/healthz"))[2].decode() == "ok\n" + line
    finally:
        await c.stop()


async def test_a_pin_before_v0_111_0_is_refused_also_when_given(
        monkeypatch: pytest.MonkeyPatch) -> None:
    verified(monkeypatch, "v0.110.0")
    c = await started(with_repo(plain()))
    try:
        status, _h, body = await get(c, "/marketplace.json")
        assert (status, body) == (503, b"marketplace: pin before v0.111.0\n")
    finally:
        await c.stop()


async def test_without_a_repository_not_found_and_off(monkeypatch: pytest.MonkeyPatch) -> None:
    verified(monkeypatch)
    c = await started(plain())
    try:
        status, _h, body = await get(c, "/marketplace.json")
        assert (status, body) == (404, b"not found")
        assert (await get(c, "/healthz"))[2] == b"ok\npin: verified\nmarketplace: off"
    finally:
        await c.stop()


async def test_one_rate_bound_for_both_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    verified(monkeypatch)
    c = await started(with_repo(plain()))
    try:
        c.bound.global_per_min = 2
        assert (await ask(c, "/settings/v1"))[0] == 200
        assert (await ask(c, "/settings/v1"))[0] == 200
        status, headers, body = await ask(c, "/marketplace.json")
        assert status == 429 and headers["retry-after"] == "30"
        assert headers["cache-control"] == "no-store" and no_cors(headers)
        assert json.loads(body) == {"error": "too many requests"}
    finally:
        await c.stop()


async def test_no_cors_header_for_a_cross_site_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    verified(monkeypatch)
    c = await started(with_repo(plain()))
    try:
        status, headers, _b = await ask(c, "/marketplace.json", "Origin: https://evil.example\r\n")
        assert status == 200 and no_cors(headers)
    finally:
        await c.stop()


async def test_public_while_the_login_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    verified(monkeypatch)
    settings = dataclasses.replace(
        with_repo(plain()), login_off=False, issuer="http://127.0.0.1:8747/kc",
        client_id="console", operator_group="operators", nats_url="")
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")

    async def fake_discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=fake_discover)
    try:
        assert (await get(c, "/marketplace.json"))[0] == 200
        assert (await get(c, "/marketplace.json?x=1"))[0] == 200
        assert (await get(c, "/marketplace.json", method="POST"))[0] == 405
    finally:
        await c.stop()


# --- the settings ---------------------------------------------------------------------

def test_the_defaults_serve_no_marketplace(monkeypatch: pytest.MonkeyPatch) -> None:
    s = find(monkeypatch)
    assert (s.marketplace_repo, s.marketplace_name) == ("", "choirbus")


def test_the_allow_listed_repository_and_a_name(monkeypatch: pytest.MonkeyPatch) -> None:
    s = find(monkeypatch, CB_CONSOLE_MARKETPLACE_REPO=REPO, CB_CONSOLE_MARKETPLACE_NAME="Team.bus_1")
    assert (s.marketplace_repo, s.marketplace_name) == (REPO, "Team.bus_1")


def test_the_renamed_repository_is_on_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    s = find(monkeypatch, CB_CONSOLE_MARKETPLACE_REPO="dembaca/choirbus")
    assert s.marketplace_repo == "dembaca/choirbus"


@pytest.mark.parametrize("repo", ["Dembaca/choirbus", "dembaca/choirbus.git", "Dembaca/ai-agent-bus",
                                  "github.com/dembaca/ai-agent-bus",
                                  "https://github.com/dembaca/ai-agent-bus",
                                  "dembaca/ai-agent-bus.git", "dembaca/ai-agent-bus/",
                                  "other/ai-agent-bus"])
def test_any_other_repository_stops_the_start(monkeypatch: pytest.MonkeyPatch, repo: str) -> None:
    with pytest.raises(config.ConfigError, match="CB_CONSOLE_MARKETPLACE_REPO"):
        find(monkeypatch, CB_CONSOLE_MARKETPLACE_REPO=repo)


@pytest.mark.parametrize("name", [
    "-bus", ".bus", "_bus", "team bus", "team/bus", "bus!", "a..b", "a" * 65,
    "claudeai-bus", "ClaudeAI-bus", "claude-plugins-official", "Agent-Skills", "inline",
    "claude-plugin-test", "claude-official-bus", "Official_Anthropic", "my-anthropic.official",
    "official-claude-plugins",
])
def test_a_name_claude_code_refuses_stops_the_start(monkeypatch: pytest.MonkeyPatch,
                                                    name: str) -> None:
    with pytest.raises(config.ConfigError, match="CB_CONSOLE_MARKETPLACE_NAME"):
        find(monkeypatch, CB_CONSOLE_MARKETPLACE_NAME=name)


@pytest.mark.parametrize("name", ["a", "A1", "a" * 64, "my.bus-2_x", "claudeai", "inline2"])
def test_names_in_claude_codes_rule_pass(name: str) -> None:
    assert config.marketplace_name_ok(name)


def test_every_reserved_name_is_refused() -> None:
    assert len(config.MARKETPLACE_RESERVED) == 24
    assert not any(config.marketplace_name_ok(n) for n in config.MARKETPLACE_RESERVED)


def _repositories_of_package_start() -> Any:
    tree = ast.parse((ROOT / "scripts" / "package-start.py").read_text())
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "REPOSITORIES"):
            return ast.literal_eval(node.value)
    raise AssertionError("scripts/package-start.py assigns no REPOSITORIES")


def test_the_allow_list_is_the_packages_list() -> None:
    assert config.MARKETPLACE_REPOSITORIES == _repositories_of_package_start()


async def test_add_agent_names_the_pinned_release_and_this_consoles_marketplace(monkeypatch: pytest.MonkeyPatch) -> None:
    """#799: /v1/me's join (`_join_info`) gives the drawer the verified tag, the marketplace's
    address and its name, where the console serves one."""
    verified(monkeypatch)
    c = await started(dataclasses.replace(with_repo(plain(), "team-bus"), public_url="https://console.example"))
    try:
        info = c._join_info("pat")
        assert info is not None
        assert info["release"] == "v0.111.0" and info["marketplace_name"] == "team-bus"
        assert info["marketplace"] == "https://console.example/marketplace.json"
    finally:
        await c.stop()
