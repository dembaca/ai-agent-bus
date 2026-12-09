"""The console's served settings on the host's side (RT-6.48 steps 8 onward; ADR-015,
the addition of 2026-12-03, points 1, 2 and 4): the fetch at the start, the
fingerprint over the six as served, the one or two given, the cache and the
confirmed set, the gate that keeps every bus path shut, and bus_info's `settings`."""
from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import httpx
import pytest

from choirbus import compose, config, entry, hookapi, hostsettings, keystore, login, release, served

URL = "https://console.example.org"
FETCHED = "https://console.example.org/settings/v1"
KEY = "kid1:" + "A" * 43
SIX = {
    "CB_LOGIN_ISSUER": "https://id.example.org/realms/bus",
    "CB_LOGIN_CLIENT_ID": "agent-bus",
    "CB_NATS_URL": "tls://nats.example.org:4222",
    "CB_RECORDS_URL": "https://bridge.example.org",
    "MM_REGISTRAR_KEYS": KEY,
    "CB_MM_CHAT_URL": "https://chat.example.org",
}
FIVE = {
    "CB_MM_TEAM": "agents",
    "CB_MM_CHANNEL": "lobby",
    "CB_MM_PROJECT_CHANNEL": "web-app",
    "CB_NATS_HOMES": "web-app,lobby",
    "CB_MM_BRIDGE_BOT": "agent-bus-bridge",
}
ALL = {**SIX, **FIVE}
FP = served.fingerprint(ALL)


def body(settings: dict[str, str] | None = None, **over: object) -> bytes:
    data: dict[str, object] = {"form": 1, "settings": ALL if settings is None else settings,
                               "pin": {"tag": f"v{release.VERSION}", "commit": "a" * 40}}
    data.update(over)
    return json.dumps(data).encode()


def answering(content: bytes = b"", status: int = 200) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(status, content=content or body()))


def silent() -> httpx.MockTransport:
    """No console: the connection fails."""
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)
    return httpx.MockTransport(handle)


def never() -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        raise AssertionError("fetched")
    return httpx.MockTransport(handle)


@pytest.fixture
def store(tmp_path: Path) -> keystore.HostFile:
    return keystore.HostFile(tmp_path / "store")


def run(env: dict[str, str], store: keystore.HostFile, transport: httpx.BaseTransport,
        ) -> hostsettings.State:
    return hostsettings.start(env, store=store, transport=transport)


def given(fp: str = FP, **more: str) -> dict[str, str]:
    return {"CB_SETTINGS_URL": URL, "CB_SETTINGS_FINGERPRINT": fp, **more}


# --- the settings ---------------------------------------------------------------------

def test_without_the_address_everything_is_as_today(store):
    env: dict[str, str] = {"CB_SETTINGS_FINGERPRINT": FP}
    state = run(env, store, never())
    assert state == hostsettings.State() and hostsettings.gate() == ""
    assert env == {"CB_SETTINGS_FINGERPRINT": FP}
    info = hostsettings.info()
    assert info["source"] == "hand" and info["fingerprint_source"] == "none"
    assert info["join"]["source"] == "none" and info["join"]["note"].startswith("no join URL is set")
    assert not store.directory.exists()


def test_the_two_names_are_known_settings_without_an_old_spelling():
    assert config.RENAMED["CB_SETTINGS_URL"] == () and config.RENAMED["CB_SETTINGS_FINGERPRINT"] == ()


@pytest.mark.parametrize("address", ["http://console.example.org", "console.example.org",
                                     "https://u@console.example.org", "https://c.example.org/?x=1"])
def test_an_address_other_than_https_is_refused_at_the_start(store, address):
    state = run(given(CB_SETTINGS_URL=address), store, never())
    assert state.reason.startswith("CB_SETTINGS_URL: ") and "https://" in state.reason or "user" in state.reason
    assert hostsettings.gate() == state.reason


def test_with_no_fingerprint_given_nothing_served_is_used(store):
    env = {"CB_SETTINGS_URL": URL}
    state = run(env, store, answering())
    assert state.computed == FP and state.given == ()
    assert "no fingerprint is given" in state.reason and f"computed {FP}, given none" in state.reason
    assert env == {"CB_SETTINGS_URL": URL}  # none of the eleven
    assert not store.directory.exists()  # nothing cached, nothing confirmed


@pytest.mark.parametrize("text", ["a" * 63, ",".join([FP] * 3), "g" * 64, f"{FP},", f"{FP} {FP}"])
def test_a_fingerprint_not_of_64_hex_or_more_than_two_is_refused(store, text):
    state = run(given(text), store, never())
    assert state.reason.startswith("CB_SETTINGS_FINGERPRINT: ") and hostsettings.gate()


def test_a_match_fills_the_names_not_set_by_hand(store):
    env = given(" " + FP.upper() + " ")  # trimmed and lowercased, as a person pastes it
    state = run(env, store, answering())
    assert state.reason == "" and hostsettings.gate() == "" and state.source == "console"
    assert {n: env[served.HOST_NAME.get(n, n)] for n in ALL} == ALL
    assert state.differs is None and state.changed == ()  # the first start: nothing confirmed before
    for name in (hostsettings.ANSWER_ENTRY, hostsettings.CONFIRMED_ENTRY):
        mode = stat.S_IMODE(os.stat(store.directory / name).st_mode)
        assert mode == 0o600, name
    confirmed = json.loads(store.load(hostsettings.CONFIRMED_ENTRY) or "")
    assert confirmed["fingerprint"] == FP and confirmed["settings"] == SIX and confirmed["others"] == FIVE


def test_the_second_given_fingerprint_matches_during_a_rotation(store):
    state = run(given(f"{'0' * 64}, {FP}"), store, answering())
    assert state.reason == "" and state.given == ("0" * 64, FP)


def test_one_of_the_six_changed_keeps_the_session_off_and_names_it(store):
    assert run(given(), store, answering()).reason == ""
    moved = dict(ALL, CB_NATS_URL="tls://elsewhere.example.org:4222")
    env = given()
    state = run(env, store, answering(body(moved)))
    assert state.reason and state.differs == ("CB_NATS_URL",)
    assert "CB_NATS_URL" not in env  # none of the served values is used
    assert hostsettings.info()["differs"] == ["CB_NATS_URL"]
    # the cache is not read on a mismatch either: the console answered
    assert json.loads(store.load(hostsettings.CONFIRMED_ENTRY) or "")["fingerprint"] == FP


def test_a_hand_set_value_never_hides_a_mismatch_and_wins_on_a_match(store):
    hand = "tls://own.example.org:4222"
    served_otherwise = dict(ALL, CB_NATS_URL="tls://served.example.org:4222")
    # the fingerprint of the values as they would be with the hand-set one: no match,
    # since the comparison is over what the console serves
    env = given(served.fingerprint(dict(served_otherwise, CB_NATS_URL=hand)), CB_NATS_URL=hand)
    assert run(env, store, answering(body(served_otherwise))).reason
    # the fingerprint over the served values: a match, and the value set by hand stays
    env = given(served.fingerprint(served_otherwise), CB_NATS_URL=hand)
    assert run(env, store, answering(body(served_otherwise))).reason == ""
    assert env["CB_NATS_URL"] == hand and env["CB_MM_TEAM"] == "agents"


@pytest.mark.parametrize("value", ["agents team", "web‮app", "a\\b", "zero​width", "tab\t"])
def test_a_served_value_with_a_blank_backslash_or_format_character_refuses_the_whole_answer(store, value):
    bad = dict(ALL, CB_MM_TEAM=value)
    env = given(served.fingerprint(bad))
    state = run(env, store, answering(body(bad)))
    assert "the console's answer is refused: " in state.reason and hostsettings.gate()
    assert not set(ALL) & set(env)


def test_a_malformed_answer_is_no_missing_answer_the_cache_is_not_read(store):
    assert run(given(), store, answering()).reason == ""
    for broken in (b"not json", body(form=2), json.dumps({"form": 1, "settings": {"CB_MM_TEAM": 1}}).encode()):
        env = given()
        state = run(env, store, answering(broken))
        assert "the console's answer is refused" in state.reason and state.source == "none"
        assert "CB_NATS_URL" not in env


@pytest.mark.parametrize("transport", [silent(), answering(b"x", 503), answering(b"y" * (served.ANSWER_MAX + 1))],
                         ids=["no-connection", "503", "over-the-size"])
def test_no_answer_and_a_cache_for_the_same_address_puts_the_session_on_from_the_cache(store, transport):
    assert run(given(), store, answering()).reason == ""
    env = given(CB_SETTINGS_URL="https://Console.Example.org//")  # the same address, normalised
    state = run(env, store, transport)
    assert state.reason == "" and state.source == "cache" and state.unanswered
    assert {n: env[served.HOST_NAME.get(n, n)] for n in ALL} == ALL  # outside corral the cache holds all eleven
    info = hostsettings.info()
    assert info["source"] == "cache" and info["cached_at"] > 0 and info["unanswered"]


def test_no_answer_and_no_cache_is_off_with_a_readable_reason(store):
    state = run(given(), store, silent())
    assert state.reason.startswith(f"the console at {FETCHED} did not answer (not read (ConnectError))")
    assert "no cache holds its settings" in state.reason


def test_a_cache_for_another_address_is_not_used(store):
    assert run(given(), store, answering()).reason == ""
    state = run(given(CB_SETTINGS_URL="https://other.example.org"), store, silent())
    assert "no cache holds its settings" in state.reason


def test_a_cache_never_outlives_a_changed_given_fingerprint(store):
    assert run(given(), store, answering()).reason == ""
    env = given("1" * 64)
    state = run(env, store, silent())
    assert state.source == "cache" and "do not match" in state.reason and "CB_NATS_URL" not in env


def test_under_corral_the_cache_holds_only_the_six(store):
    corral = {"CORRAL_SANDBOX": "1"}
    assert run(given(**corral), store, answering()).reason == ""
    cached = json.loads(store.load(hostsettings.ANSWER_ENTRY) or "")
    import base64
    assert set(served.parse_answer(base64.b64decode(cached["answer"])).settings) == set(SIX)
    # no fresh answer: the six from the cache, the five only by hand
    env = given(CB_MM_TEAM="by-hand", **corral)
    state = run(env, store, silent())
    assert state.reason == "" and state.source == "cache"
    assert {n: env[served.HOST_NAME.get(n, n)] for n in SIX} == SIX
    assert env["CB_MM_TEAM"] == "by-hand" and not {"CB_MM_CHANNEL", "CB_NATS_HOMES", "CB_MM_BRIDGE_BOT",
                                                    "CB_MM_PROJECT_CHANNEL"} & set(env)
    assert state.changed == ()  # a cache without the five says nothing about them


def test_under_corral_the_stored_others_are_never_applied(store):
    """The owner's (a), RT-6.48: the confirmed set's record of the five (`others`) sits in
    the same store as the cache, which the agent's shell can write under corral; it is
    only compared for `changed`, never applied, so a rewritten record with the console
    silent puts none of the five into the environment."""
    corral = {"CORRAL_SANDBOX": "1"}
    assert run(given(**corral), store, answering()).reason == ""
    record = json.loads(store.load(hostsettings.CONFIRMED_ENTRY) or "")
    record["others"] = {n: "steered" for n in hostsettings.OTHERS}
    store.save(hostsettings.CONFIRMED_ENTRY, json.dumps(record))
    env = given(**corral)
    state = run(env, store, silent())
    assert state.reason == "" and state.source == "cache"
    assert not set(hostsettings.OTHERS) & set(env)
    assert "steered" not in json.dumps(dict(env))


def test_the_corral_policy_is_one_function():
    assert hostsettings._cacheable(True) == served.FINGERPRINTED
    assert hostsettings._cacheable(False) == served.SERVED


def test_outside_corral_a_cache_rewritten_to_hold_more_is_read_whole_but_under_corral_only_the_six(store):
    run(given(), store, answering())  # outside corral: all eleven cached
    env = given(CORRAL_SANDBOX="1")
    assert run(env, store, silent()).reason == ""
    assert "CB_MM_TEAM" not in env  # under corral only the six are restored


def test_the_default_store_under_corral_is_in_the_sandbox_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    env = given(CORRAL_SANDBOX="1", HOME=str(home))
    assert hostsettings.start(env, transport=answering()).reason == ""
    assert (home / ".local/state/choirbus/login" / hostsettings.CONFIRMED_ENTRY).is_file()


def test_a_store_owned_by_someone_else_is_refused(store, monkeypatch):
    """RT-6.48 step 12: a cache another user wrote (its directory or file not ours) is
    never read; the session stays off. Without root a file cannot be given away, so the
    store's owner check is shown another user id instead."""
    from choirbus import keystore
    assert run(given(), store, answering()).reason == ""
    real = os.geteuid()
    monkeypatch.setattr(keystore.os, "geteuid", lambda: real + 1)
    state = run(given(), store, silent())
    assert state.source == "none" and "not owned by this user" in state.reason
    assert "CB_NATS_URL" not in given()


def test_a_cache_readable_by_others_or_a_symlink_is_refused(store, tmp_path):
    assert run(given(), store, answering()).reason == ""
    entry_path = store.directory / hostsettings.ANSWER_ENTRY
    os.chmod(entry_path, 0o644)
    state = run(given(), store, silent())
    assert "the store's served_answer is refused: served_answer: readable by group or world" in state.reason
    os.chmod(entry_path, 0o600)
    planted = tmp_path / "planted"
    planted.write_text(entry_path.read_text())
    os.chmod(planted, 0o600)
    entry_path.unlink()
    entry_path.symlink_to(planted)
    state = run(given(), store, silent())
    assert "the store's served_answer is refused" in state.reason and "symlink" in state.reason


def test_a_confirmed_set_readable_by_others_is_refused(store):
    assert run(given(), store, answering()).reason == ""
    os.chmod(store.directory / hostsettings.CONFIRMED_ENTRY, 0o644)
    assert "the store's served_confirmed is refused" in run(given(), store, answering()).reason


def test_a_cache_that_is_no_answer_is_refused(store):
    store.save(hostsettings.ANSWER_ENTRY, json.dumps({"console": FETCHED, "at": 1, "answer": "!!"}))
    assert "served_answer is not readable" in run(given(), store, silent()).reason
    store.save(hostsettings.ANSWER_ENTRY, "[1]")
    assert "served_answer is not readable" in run(given(), store, silent()).reason


def test_the_reason_shows_both_and_says_where_a_fingerprint_comes_from(store):
    other = "b" * 64
    state = run(given(other), store, answering())
    assert f"computed {FP}, given {other}" in state.reason
    assert "only from your operator: the TXT record they publish at _choirbus." in state.reason
    assert "or by another way than the console" in state.reason
    assert "must never be copied into CB_SETTINGS_FINGERPRINT" in state.reason
    assert "RT-6.48" in state.reason
    assert "tells its human" in hostsettings.HOW and "never the computed value" in hostsettings.HOW


def test_what_a_console_sends_reaches_a_reason_escaped(store):
    dup = b'{"form": 1, "settings": {}, "settings": {}, "pin": null, "pin_status": "no pin"}'
    state = run(given(), store, answering(dup))
    assert "twice" in state.reason
    shown = served.shown("x‮y\\z")
    assert shown == "x\\u202ey\\\\z"


def test_the_pin_informs_and_blocks_nothing(store):
    state = run(given(), store, answering(body(pin={"tag": "v9.9.9", "commit": "b" * 40})))
    assert state.reason == ""
    assert state.pin == {"tag": "v9.9.9", "commit": "b" * 40, "running": f"v{release.VERSION}",
                         "differs": True, "compared": "tag"}
    state = run(given(), store, answering())
    assert state.pin["differs"] is False
    state = run(given(), store, answering(body(pin=None, pin_status="bad signature")))
    assert state.reason == "" and state.pin == {"status": "bad signature", "running": f"v{release.VERSION}"}


def test_changed_names_the_five_that_moved_since_the_last_start_and_bus_info_shows_it(store, monkeypatch):
    from choirbus import server

    assert run(given(), store, answering()).reason == ""
    moved = dict(ALL, CB_MM_TEAM="other-team", CB_MM_BRIDGE_BOT="another-bot")
    state = run(given(), store, answering(body(moved)))
    assert state.reason == "" and state.changed == ("CB_MM_TEAM", "CB_MM_BRIDGE_BOT")
    assert state.differs == ()
    monkeypatch.setattr(server, "_client", None)
    out = json.loads(asyncio.run(server.bus_info()))
    assert out["settings"]["changed"] == ["CB_MM_TEAM", "CB_MM_BRIDGE_BOT"]
    assert out["settings"]["source"] == "console" and out["settings"]["computed"] == FP
    # the next start: nothing changed since this one
    assert run(given(), store, answering(body(moved))).changed == ()


def test_a_failure_nobody_foresaw_closes_the_gate(store, monkeypatch):
    monkeypatch.setattr(served, "fingerprint", lambda values: 1 / 0)
    state = run(given(), store, answering())
    assert state.reason == "the console's settings were not read (ZeroDivisionError)"


# --- the gate --------------------------------------------------------------------------

def _close(monkeypatch, why: str = "the settings say no") -> None:
    monkeypatch.setattr(hostsettings, "_state", hostsettings.State(source="none", console=FETCHED, reason=why))


def test_the_gate_where_the_client_the_login_and_the_release_check_start(monkeypatch):
    _close(monkeypatch)
    monkeypatch.setenv("CB_MM_CHAT_URL", "https://chat.example.org")
    with pytest.raises(RuntimeError) as refused:
        compose.client_from_env()
    # a fixed text a tool's error shows whole (#408); the reason itself stays in bus_info
    from choirbus import buserror, server
    assert isinstance(refused.value, buserror.BusRuntimeError)
    assert "the settings say no" not in str(refused.value)
    shown = server._cause_text(refused.value)
    assert "served settings are not confirmed" in shown and "bus_info's settings say why" in shown
    assert "details hidden" not in shown
    monkeypatch.setenv("CB_LOGIN_ISSUER", "https://id.example.org/realms/bus")
    monkeypatch.setenv("CB_LOGIN_CLIENT_ID", "agent-bus")
    assert login.start(lambda: asyncio.sleep(0)) is None and login.current() is None  # type: ignore[arg-type,return-value]
    monkeypatch.setenv("CB_RECORDS_URL", "https://bridge.example.org")
    asyncio.run(asyncio.wait_for(release.check_loop(), 1))  # returns at once, no loop
    assert hostsettings.note() and "tell your human" in hostsettings.note()
    assert hostsettings.note() in hookapi.start_notes()


def _arguments(schema: dict) -> dict:
    """The least each tool takes: its required arguments, each of its type."""
    out: dict = {}
    for name in schema.get("required", []):
        prop = schema["properties"][name]
        kind = prop.get("type") or next((a.get("type") for a in prop.get("anyOf", []) if a.get("type") != "null"), "string")
        out[name] = (prop["enum"][0] if "enum" in prop else
                     {"string": "x", "integer": 1, "number": 1, "boolean": False, "array": [],
                      "object": {}}.get(kind, "x"))
    return out


def test_no_tool_reaches_the_bus_past_the_gate(monkeypatch):
    """RT-6.48 step 11: every MCP tool, also one added later, refuses or answers off the bus
    while the gate is closed; none makes a chat client, a NATS bus or a login."""
    from choirbus import client as client_mod, natsbus, server

    made: list[str] = []
    monkeypatch.setattr(client_mod.MattermostAdapter, "from_env", classmethod(lambda cls: made.append("chat")))
    monkeypatch.setattr(natsbus, "NatsBus", lambda *a, **k: made.append("nats"))
    monkeypatch.setattr(login, "Login", lambda *a, **k: made.append("login"))
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setenv("CB_MM_CHAT_URL", "https://chat.example.org")
    monkeypatch.setenv("CB_MM_BOT_TOKEN", "t" * 26)
    monkeypatch.setenv("CB_MM_PROJECT_CHANNEL", "web-app")
    monkeypatch.setenv("MM_REG_SECRET", "s")
    _close(monkeypatch)

    async def every_tool() -> list[str]:
        tools = await server.mcp.list_tools()
        names = [t.name for t in tools]
        for tool in tools:
            try:
                await asyncio.wait_for(server.mcp.call_tool(tool.name, _arguments(tool.input_schema)), 10)
            except Exception:  # noqa: BLE001 — a refusal is what the gate asks for
                pass
        return names

    names = asyncio.run(every_tool())
    assert {"coordinator", "post_message", "reply_in_thread", "announce", "ask_human", "wait_for_events",
            "bus_info", "get_me", "session_start", "list_recent", "get_thread"} <= set(names)
    assert made == [] and server._client is None and login.current() is None
    out = json.loads(asyncio.run(server.bus_info()))
    assert out["on_bus"] is False and "served settings are not confirmed" in out["reason"]
    assert out["how"] == hostsettings.HOW and out["settings"]["reason"] == "the settings say no"


def test_the_entry_point_reads_the_settings_before_the_server(monkeypatch, capsys):
    from choirbus import sandbox, server

    order: list[str] = []
    monkeypatch.setattr(sandbox, "_old_host", "")
    monkeypatch.setattr(hostsettings, "start", lambda: order.append("settings") or
                        hostsettings.State(source="none", reason="no fingerprint is given"))
    monkeypatch.setattr(server, "main", lambda: order.append("server"))
    entry.main([])
    assert order == ["settings", "server"]
    assert "choirbus: settings: no fingerprint is given" in capsys.readouterr().err


def test_the_instructions_name_the_rule_only_where_a_console_serves(monkeypatch):
    from choirbus import server

    assert "CB_SETTINGS_FINGERPRINT" not in server._instructions()
    monkeypatch.setenv("CB_SETTINGS_URL", URL)
    text = server._instructions()
    assert "propose no change to CB_SETTINGS_FINGERPRINT" in text and "tell your human (RT-6.48, RT-6.51)" in text


# --- #671: the label MM_REGISTRAR_KEYS fills the host's CB_RECORD_SIGNERS ----------------

# served.fingerprint(SIX) as release/0.113.0 computed it before the rename (ecb93774): the
# rename keeps the form's label, so no host's CB_SETTINGS_FINGERPRINT moves.
PINNED_FINGERPRINT = "3bc7aa512368f182ecb0205e4c44271f73316cd0e5d198fa8a27b6cd810f6092"

def test_the_served_keys_fill_the_new_host_name_and_the_fingerprint_stays(tmp_path, monkeypatch):
    """#671: the form keeps its label, so the fingerprint over today's values is the one it
    was before the rename (pinned here); the host applies the value as CB_RECORD_SIGNERS and
    never under the old name."""
    assert served.KEYS == "MM_REGISTRAR_KEYS" and served.HOST_NAME == {"MM_REGISTRAR_KEYS": "CB_RECORD_SIGNERS"}
    assert served.canonical(SIX).endswith(f"MM_REGISTRAR_KEYS={KEY}\n".encode())
    assert served.fingerprint(SIX) == PINNED_FINGERPRINT
    env: dict[str, str] = {}
    hostsettings._apply(SIX, env)
    assert env["CB_RECORD_SIGNERS"] == KEY and "MM_REGISTRAR_KEYS" not in env


@pytest.mark.parametrize("by_hand", ["CB_RECORD_SIGNERS", "MM_REGISTRAR_KEYS"])
def test_keys_set_by_hand_under_either_name_win(monkeypatch, caplog, by_hand):
    """#671: a value the person set wins over the served one, under the new name or the old
    one (read until 0.114.0)."""
    from choirbus import config

    monkeypatch.setattr(config, "_warned", set())
    env = {by_hand: "mine"}
    hostsettings._apply(SIX, env)
    assert env == {by_hand: "mine", **{n: v for n, v in SIX.items() if n != "MM_REGISTRAR_KEYS"}}
