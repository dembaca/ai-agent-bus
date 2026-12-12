"""Every stage of a session start that fails says so to the person, with the next step (#825):
the name check (RT-6.20 step 1), the console's settings (RT-6.48), the login (RT-6.34), the NATS
bus and the home's grant (RT-6.10 step 8, RT-6.50). Shown in bus_info's `for_person`, in the
session-start notes and by /choirbus:join; the same refusal three times in 5 minutes stops the login."""

from __future__ import annotations

import json
import logging
import os
import stat
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_homestate import ClosedHome
from test_nats_port import ME, make
from test_planb_piece14 import Bus, _clean, _port  # noqa: F401 — _clean is autouse there

from choirbus import config, dnsfp, entry, hostsettings, hookapi, keystore, login, pins, startstage

URL = "https://console.example.org"


def _file() -> Path:
    return startstage.path()


def _rows() -> list[dict[str, Any]]:
    return json.loads(_file().read_text())


# --- the module ------------------------------------------------------------------------------

def test_the_file_holds_exactly_six_keys_mode_0600_and_nothing_else() -> None:
    startstage.report("settings", "the lookup failed", "restart the session", key="k")
    row = _rows()[0]
    assert set(row) == {"stage", "why", "step", "at", "count", "key"}
    assert stat.S_IMODE(os.stat(_file()).st_mode) == 0o600
    assert row["stage"] == "settings" and row["count"] == 1


def test_a_text_is_one_line_cut_at_300_and_report_takes_no_object() -> None:
    startstage.report("login", "a\x1b[31m\nb" + " x" * 200, "go\x00on")
    row = _rows()[0]
    assert "\x1b" not in row["why"] and "\n" not in row["why"] and len(row["why"]) == 300
    assert row["step"] == "goon"
    with pytest.raises(ValueError):
        startstage.report("bogus", "x", "y")
    startstage.report("nats", {"token": "eyJabc"}, ["secret"])  # type: ignore[arg-type]
    row = [r for r in _rows() if r["stage"] == "nats"][0]
    assert row["why"] == "" and row["step"] == "" and "eyJ" not in _file().read_text()


def test_the_line_and_the_note_are_one_plain_sentence() -> None:
    assert startstage.line() == "" and startstage.note() == ""
    startstage.report("name", "two names differ", "remove one")
    startstage.report("login", "none set", "join a console")
    assert startstage.line() == ("Choirbus start: name: two names differ. Next: remove one. | "
                                 "Choirbus start: login: none set. Next: join a console.")
    assert startstage.note() == startstage.line()
    assert [e["stage"] for e in startstage.current()] == ["name", "login"]


def test_a_success_removes_the_entry_and_the_file_when_none_is_left() -> None:
    startstage.report("nats", "down", "restart")
    startstage.clear("nats")
    assert startstage.current() == [] and not _file().exists()


def test_a_write_that_fails_is_never_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", "/proc/none/x")
    startstage.report("nats", "down", "restart")
    assert startstage.line().endswith("Next: restart.")


# --- the stop --------------------------------------------------------------------------------

def test_three_same_refusals_within_5_minutes_stop_and_a_change_or_success_resets(
        monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(3):
        monkeypatch.setattr(startstage, "_entries", {})  # a new process each time
        startstage.report("settings", "mismatch", "ask your operator")
    assert startstage.refusals("settings", "mismatch") == 3
    assert startstage.stopped("settings") == (
        f"stopped after 3 refused starts in 5 minutes; after fixing: restart the session "
        f"(or delete {_file()})")
    monkeypatch.setattr(startstage, "_entries", {})
    startstage.report("settings", "another text", "ask your operator")  # a changed setting: a new key
    assert startstage.stopped("settings") == "" and startstage.refusals("settings", "mismatch") == 0
    startstage.clear("settings")
    assert startstage.refusals("settings", "another text") == 0


def test_an_entry_older_than_300_s_counts_for_nothing() -> None:
    old = int(time.time()) - 301
    _file().parent.mkdir(parents=True)
    _file().write_text(json.dumps([{"stage": "login", "why": "w", "step": "s", "at": old, "count": 5, "key": ""}]))
    assert startstage.stopped("login") == "" and startstage.refusals("login", "w") == 0
    startstage.report("login", "w", "s")
    assert _rows()[0]["count"] == 1


def test_the_login_does_not_start_after_a_stop(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("CB_LOGIN_ISSUER", "https://id.example.org/realms/bus")
    monkeypatch.setenv("CB_LOGIN_CLIENT_ID", "agent-bus")
    _file().parent.mkdir(parents=True)
    _file().write_text(json.dumps([{"stage": "settings", "why": "w", "step": "s", "at": int(time.time()),
                                    "count": 3, "key": startstage.inputs_key()}]))
    monkeypatch.setattr(login, "_current", None)
    with caplog.at_level(logging.WARNING):
        assert login.start(lambda: None) is None  # type: ignore[arg-type, return-value]
    assert "stopped after 3 refused starts" in caplog.text


# --- one test per stage ----------------------------------------------------------------------

def test_name_an_env_conflict_writes_the_file_and_still_exits_1(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.20 step 1. The refusal line is the report: the stage logs nothing of its own, so
    the start prints exactly one line on stderr (#856, smoke row 11)."""
    monkeypatch.setattr(pins, "check", lambda: "")

    def refuse() -> None:
        raise config.EnvConflict("A and B are set to different values; set only B")

    monkeypatch.setattr(config, "check", refuse)
    with pytest.raises(SystemExit) as exc:
        entry.main([])
    assert exc.value.code == 1
    row = _rows()[0]
    assert row["stage"] == "name" and "set only B" in row["why"] and "restart the session" in row["step"]
    assert not [r for r in caplog.records if "start stage name" in r.getMessage()]


class _Resolver:
    def __init__(self, *answers: Any) -> None:
        self.answers, self.calls = list(answers), 0

    def __call__(self, name: str, timeout: float) -> list[bytes]:
        self.calls += 1
        answer = self.answers[min(self.calls, len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _silent() -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)
    return httpx.MockTransport(handle)


def test_settings_a_failed_lookup_is_tried_3_times_and_never_names_the_fingerprint_setting(tmp_path: Path) -> None:
    """RT-6.48 step 10."""
    resolve = _Resolver(dnsfp.LookupFailed("no answer within 3 s"))
    state = hostsettings.start({"CB_SETTINGS_URL": URL}, store=keystore.HostFile(tmp_path / "s"),
                               transport=_silent(), resolve=resolve)
    assert resolve.calls == 3 and state.reason
    row = _rows()[0]
    assert row["stage"] == "settings" and row["why"] == state.reason[:300]
    assert row["step"] == hostsettings.LOOKUP_STEP and "CB_SETTINGS_FINGERPRINT" not in row["step"]


def test_settings_a_lookup_that_answers_on_the_2nd_try_is_not_tried_again(tmp_path: Path) -> None:
    """RT-6.48 step 10: even a record that says 'no record' is an answer."""
    resolve = _Resolver(dnsfp.LookupFailed("x"), dnsfp.NoRecord())
    hostsettings.start({"CB_SETTINGS_URL": URL}, store=keystore.HostFile(tmp_path / "s"),
                       transport=_silent(), resolve=resolve)
    assert resolve.calls == 2
    assert _rows()[0]["step"] == hostsettings.HOW[:300]  # cut at 300; a real "no record": the existing text


def test_settings_no_reason_clears_the_stage(tmp_path: Path) -> None:
    """RT-6.48 step 8."""
    startstage.report("settings", "old", "old")
    hostsettings.start({}, store=keystore.HostFile(tmp_path / "s"))
    assert startstage.current() == [] and not _file().exists()


def test_login_both_unset_warns_and_reports(caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.34."""
    with caplog.at_level(logging.WARNING):
        assert login.settings_from_env() is None
    assert "login is off: CB_LOGIN_ISSUER and CB_LOGIN_CLIENT_ID are not set" in caplog.text
    row = _rows()[0]
    assert row["stage"] == "login" and "/choirbus:join" in row["step"]


def test_login_one_without_the_other_reports_its_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CB_LOGIN_ISSUER", "https://id.example.org/realms/bus")
    assert login.settings_from_env() is None
    assert "must both be set" in _rows()[0]["why"]


async def test_nats_a_final_start_failure_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38."""
    from choirbus import nats_port
    from choirbus.natsbus import NameMismatch
    from test_nats_port import FakeLogin

    class Wrong:
        def __init__(self, *a: Any, **kw: Any) -> None:
            self.name, self.connected, self.synced = ME, True, True

        def link_bot(self, bot_id: str, username: str = "") -> None: ...

        async def start(self) -> None:
            raise NameMismatch("the credential's agent name is not the computed one")

        async def stop(self) -> None: ...

    monkeypatch.setattr(nats_port, "NatsBus", Wrong)
    port, _, _ = make(bus=False)
    with pytest.raises(NameMismatch):
        await port.start(FakeLogin(), owner="alice")
    row = _rows()[0]
    assert row["stage"] == "nats" and "NameMismatch" in row["why"]
    assert row["step"] == "check the bus URL and your network, then restart the session"


def test_home_the_own_home_not_granted_reports_reason_and_step() -> None:
    """RT-6.10 step 8."""
    bus = Bus()
    bus.granted = {"guest": "g" * 26, "lobby": "l" * 26}
    port, _, _ = _port(bus)
    assert [(u["channel"], u["own"]) for u in port.ungranted()] == [("home", True)]
    port.check_homes()
    row = _rows()[0]
    assert row["stage"] == "home" and row["why"].startswith("~home was not granted")
    assert "Homes page" in row["step"] and "CB_MM_PROJECT_CHANNEL" in row["step"]
    assert port.failure is not None and port.home_refused() == row["why"]  # final: no second look needed


async def test_home_the_own_home_not_granted_keeps_the_session_off_the_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.10 step 8: on_bus False and `reason` in bus_info, a tool call refused with the reason,
    nothing sent over Mattermost instead."""
    from choirbus import compose, server
    from choirbus.nats_port import NatsPortError

    bus = Bus()
    bus.granted = {"guest": "g" * 26, "lobby": "l" * 26}
    port, _, _ = _port(bus)
    monkeypatch.setattr(compose, "nats_port_of", lambda client: port)
    out = server._own_home_reason(object())  # type: ignore[arg-type]
    assert out["on_bus"] is False and out["reason"].startswith("~home was not granted")
    with pytest.raises(NatsPortError, match="~home was not granted"):
        await port.post("hello", channel_id="x")


async def test_home_the_grant_is_checked_when_the_record_is_read_without_a_bus_info_call() -> None:
    """RT-6.10 step 8: the start itself runs the check once the channel record is read, so the
    own home not granted shows in the start line and refuses posts before any bus_info call."""
    from choirbus.nats_port import NatsPortError

    async def wait_channel_ids(timeout: float) -> dict[str, str]:
        return dict(bus.granted)

    bus = Bus()
    bus.granted = {"guest": "g" * 26, "lobby": "l" * 26}
    bus.wait_channel_ids = wait_channel_ids  # type: ignore[attr-defined]
    port, _, _ = _port(bus)
    await port._check_homes_when_read(bus)
    assert "~home was not granted" in startstage.line()
    with pytest.raises(NatsPortError, match="~home was not granted"):
        await port.post("hello", channel_id="x")


def test_home_a_guest_not_granted_keeps_the_session_on_the_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    from choirbus import compose, server

    bus = Bus()
    bus.granted = {"home": "h" * 26, "lobby": "l" * 26}
    port, _, _ = _port(bus)
    monkeypatch.setattr(compose, "nats_port_of", lambda client: port)
    assert server._own_home_reason(object()) == {}  # type: ignore[arg-type]
    assert port.failure is None and "~guest was not granted" in startstage.line()
    bus.granted = {c: c * 3 for c in ("home", "guest", "lobby")}
    port._ungranted_told = None
    port.check_homes()
    assert startstage.current() == []


def test_home_a_guest_not_granted_is_named_and_the_session_goes_on() -> None:
    """RT-6.10 step 8, RT-6.22."""
    bus = Bus()
    bus.granted = {"home": "h" * 26, "lobby": "l" * 26}
    port, _, _ = _port(bus)
    assert [(u["channel"], u["own"]) for u in port.ungranted()] == [("guest", False)]
    port.check_homes()
    assert "~guest was not granted" in startstage.line() and "keeps running" in startstage.line()


def test_home_a_closed_home_and_an_unread_record_are_not_ungranted() -> None:
    """RT-6.50 step 8."""
    bus = Bus()
    bus.granted = {"guest": "g" * 26, "lobby": "l" * 26}
    bus.closed_homes = lambda: (ClosedHome("home", "halted", "admin", "", 0),)  # type: ignore[attr-defined]
    port, _, _ = _port(bus)
    assert port.ungranted() == []
    bus.granted = None
    port.check_homes()
    assert startstage.current() == []


# --- where it is shown -----------------------------------------------------------------------

def test_the_start_notes_hold_the_line() -> None:
    startstage.report("login", "no login is set up", "join a console")
    assert startstage.line() in hookapi.start_notes()


def test_bus_info_has_for_person_first(monkeypatch: pytest.MonkeyPatch) -> None:
    from choirbus import server

    startstage.report("login", "no login is set up", "join a console")
    assert list(server._person_line()) == ["for_person"]
    assert server._person_line()["for_person"].startswith("Choirbus start: login:")
    startstage.clear("login")
    assert server._person_line() == {}


# --- the stop sticks only while the inputs stay ----------------------------------------------

def _refuse_three_times(monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(3):
        monkeypatch.setattr(startstage, "_entries", {})  # a new process each time
        startstage.report("settings", "the lookup failed", "ask your operator")


async def test_a_stop_ends_when_a_setting_changes_and_is_told(monkeypatch: pytest.MonkeyPatch,
                                                                caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.34, #825: the real login.start stops after 3 refusals, tells it in this process,
    and tries again once an input is another."""
    monkeypatch.setenv("CB_LOGIN_ISSUER", "https://id.example.org/realms/bus")
    monkeypatch.setenv("CB_LOGIN_CLIENT_ID", "agent-bus")
    _refuse_three_times(monkeypatch)
    assert _rows()[0]["count"] == 3 and _rows()[0]["key"] == startstage.inputs_key()
    monkeypatch.setattr(startstage, "_entries", {})
    monkeypatch.setattr(login, "_current", None)
    with caplog.at_level(logging.WARNING):
        assert login.start(lambda: None) is None  # type: ignore[arg-type, return-value]
    row = _rows()[0]
    assert row["count"] == 3  # the stop's own entry is no counted row
    assert "login not started: stopped after 3 refused starts" in startstage.line()
    assert startstage.note() == startstage.line() and startstage.line() in hookapi.start_notes()
    ran: list[object] = []

    async def run(self: object) -> None:
        ran.append(self)

    monkeypatch.setattr(login.Login, "run", run)
    monkeypatch.setenv("CB_LOGIN_ISSUER", "https://id2.example.org/realms/bus")  # a changed input
    try:
        task = login.start(lambda: None)  # type: ignore[arg-type, return-value]
        assert task is not None
        await task
        assert len(ran) == 1
    finally:
        login.stop()


async def test_bus_info_carries_the_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    from choirbus import server

    startstage.note_stop("login", "login not started: stopped after 3 refused starts in 5 minutes; "
                                  "after fixing: restart the session (or delete x)")
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_get_client", lambda: (_ for _ in ()).throw(RuntimeError("no bus")))
    out = json.loads(await server.bus_info())
    assert "login not started: stopped after 3 refused starts" in out["for_person"]


async def test_login_again_clears_every_stop() -> None:
    """RT-6.34 step 10: /choirbus:join again lifts a stop (the rows stay)."""
    for _ in range(3):
        startstage._entries.clear()
        startstage.report("settings", "mismatch", "ask")
    assert startstage.stopped("settings")
    startstage.note_stop("login", "login not started: stopped")
    status, _ = await hookapi.login_again(None, {}, {})  # type: ignore[arg-type]
    assert status == 503 and startstage.stopped("settings") == ""
    assert _rows()[0]["stage"] == "settings" and _rows()[0]["count"] == 0
    assert "stopped" not in startstage.line()


# --- one file per session ---------------------------------------------------------------------

def test_two_sessions_do_not_see_clear_or_count_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "one")
    first = _file()
    startstage.report("login", "from one", "x")
    startstage.report("nats", "down", "x")
    monkeypatch.setattr(startstage, "_entries", {})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "two")
    assert _file() != first and startstage.refusals("login", "from one") == 0
    startstage.report("login", "from two", "y")
    startstage.clear("nats")  # not two's row: one's nats row stays
    assert [r["why"] for r in _rows()] == ["from two"]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "one")
    assert sorted(r["stage"] for r in json.loads(first.read_text())) == ["login", "nats"]
    assert first.name.startswith("start-stage-sid-") and len(first.stem) == len("start-stage-sid-") + 16


def test_without_a_session_id_the_file_is_keyed_on_the_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import hashlib

    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    key = hashlib.sha1(os.path.realpath(tmp_path).encode()).hexdigest()[:16]
    assert _file().name == f"start-stage-{key}.json"


def test_one_stage_clearing_keeps_the_other_rows() -> None:
    startstage.report("login", "a", "x")
    startstage.report("nats", "b", "x")
    startstage._entries.clear()  # another process's view
    startstage.clear("login")
    assert [r["stage"] for r in _rows()] == ["nats"]


# --- secrets stay out ------------------------------------------------------------------------

@pytest.mark.parametrize("secret, text", [
    ("ABCD-EFGH", "the device code: ABCD-EFGH was refused"),
    ("user_code=WXYZ-1234", "went to https://kc.example/device?user_code=WXYZ-1234#frag"),
    ("code=123456", "the redirect https://x.example/y?code=123456 failed"),
    ("eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl", "the answer eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl was not valid"),
    ("secret: hunter2", "client secret: hunter2 rejected"),
    ("A" * 40, "key " + "A" * 40 + " seen"),
])
def test_secrets_never_reach_the_file_or_the_line(secret: str, text: str) -> None:
    needles = [secret, secret.split("=")[-1], secret.split(": ")[-1]]
    startstage.report("login", text, text)
    body = _file().read_text() + startstage.line()
    for needle in needles:
        assert needle not in body
    assert startstage.sanitise("see https://x/y?code=1#f now") == "see https://x/y now"
