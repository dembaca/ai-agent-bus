"""RT-6.34, the theft notice without a bot: the teller of a copied login key queues one line for
the human's terminal (login_notice.theft_pending), with a bot and without one; with a bot the DM
to the responsible human stays as before, without one no Mattermost call is made. The hook API
hands the line to the harness: at every session start while the record lives, once per turn end
of a process (POST /v1/notice/shown). The told mark is keyed by identity.self_key, never ''."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes import BOT, FakeBus, FakeRegistrar, HookClient
from test_planb_piece14c2a import HOME, NAME, Bus

from choirbus import hookapi, login_notice, nats_port, nobot, session_file, stats
from choirbus.model import Me
from choirbus.nats_port import NatsPort
from choirbus.natsbus import NatsSettings, Notice

HUMAN_ID = "h" * 26
SID = "a1b2c3d4-0000-4000-8000-000000000000"


class TellerBus(Bus):
    """The bus stub of piece 14c-2a, with the teller rule's answer set by the test."""

    def __init__(self, teller: str = NAME) -> None:
        super().__init__()
        self.teller = teller

    def notice_teller(self, agent: str) -> str:
        return self.teller


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Any:
    nobot.reset()
    monkeypatch.delenv("CB_MM_BOT_USER_ID", raising=False)
    monkeypatch.setenv("CB_RESPONSIBLE_HUMAN", "dana")
    monkeypatch.setattr(stats, "_uid", "")
    monkeypatch.setattr(stats, "record", lambda *a, **k: None)
    yield
    nobot.reset()


def _notice(**over: Any) -> Notice:
    now = time.time()
    rec: dict[str, Any] = {"kind": "session", "verdict": "copied", "sid": SID, "network": "203.0.113.0/24",
                           "agent": "agent-b", "iat": float(int(now) - 10), "exp": float(int(now) + 3600)}
    rec.update(over)
    return Notice(**rec)


class Chat:
    """What the DM path calls on the port, recorded; `fail` makes every call raise (the
    token-less adapter of a session without a bot)."""

    def __init__(self, port: NatsPort, *, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.posts: list[tuple[str, str | None]] = []
        self.fail = fail
        for name in ("trusted_humans", "human_id", "direct_channel_with", "post"):
            setattr(port, name, self._make(name))

    def _make(self, name: str) -> Any:
        async def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if self.fail:
                raise RuntimeError("no Mattermost bot in this session")
            if name == "trusted_humans":
                return {HUMAN_ID: "dana"}
            if name == "human_id":
                return HUMAN_ID
            if name == "direct_channel_with":
                return "dm" + args[0][:24]
            self.posts.append((args[0], kwargs.get("channel_id")))
            return None
        return call


def _port(*, bot: bool, teller: str = NAME) -> tuple[NatsPort, Chat]:
    reg = FakeRegistrar()
    inner = FakeBus(reg)
    inner.work_channel_name = HOME
    if bot:
        reg.session = reg.info
    else:
        inner.token = None

        async def no_me() -> Me:
            raise RuntimeError("no Mattermost bot in this session")

        async def no_api(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("no Mattermost call without a bot")

        inner.get_me = no_me  # type: ignore[method-assign]
        inner._api = no_api  # type: ignore[attr-defined]
    port = NatsPort(inner, NatsSettings(servers=("nats://127.0.0.1:1",), home=HOME), (HOME,))  # type: ignore[arg-type]
    port.use_bus(TellerBus(teller))  # type: ignore[arg-type]
    if not bot:
        nobot.hold(port)
    return port, Chat(port, fail=not bot)


async def test_a_teller_with_a_bot_sends_the_dm_and_queues_the_line() -> None:
    """RT-6.34: with a bot the DM stays as before, and the terminal line comes in addition."""
    port, chat = _port(bot=True)
    await port._on_notice(_notice())
    assert len(chat.posts) == 1 and chat.posts[0][1] == "dm" + HUMAN_ID[:24]
    assert "agent-b" in chat.posts[0][0]
    line = login_notice.theft_line()
    assert line.startswith("Bus warning: ") and "agent-b" in line
    assert SID not in line and "203.0.113" not in line and "http" not in line
    # The told mark is the bot's (self_key), never notice-.env.
    state = session_file.state_dir()
    assert (state / f"notice-{BOT}.env").exists()
    assert not (state / "notice-.env").exists()
    assert (state / f"theft-{BOT}.env").exists()


async def test_the_dm_goes_out_whatever_happens_to_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.34 (review of #362): the terminal line is in addition; if queueing it fails, the DM
    with a bot still goes out."""
    port, chat = _port(bot=True)

    def boom(*a: Any, **k: Any) -> bool:
        raise ValueError("a broken theft file")

    monkeypatch.setattr(login_notice, "theft_pending", boom)
    await port._on_notice(_notice())
    assert len(chat.posts) == 1 and "agent-b" in chat.posts[0][0]


def test_a_live_record_longer_than_a_day_queues_no_line() -> None:
    """RT-6.34 (review of #362): the live path caps a record's life as the load path does."""
    now = time.time()
    key = login_notice.theft_key("session", SID, now)
    assert not login_notice.theft_pending("agent-b", "session", key, now, now + 10 * 86400, state=BOT)
    assert login_notice.theft_pending("agent-b", "session", key, now, now + 3600, state=BOT)


async def test_a_teller_without_a_bot_queues_the_line_and_makes_no_mattermost_call() -> None:
    """RT-6.34, plan B piece 14c: no bot, no DM; the terminal line is the tell. The told mark
    and the pending lines are keyed by the NATS name, never by ''."""
    port, chat = _port(bot=False)
    await port._on_notice(_notice())
    assert chat.calls == []
    assert "agent-b" in login_notice.theft_line()
    state = session_file.state_dir()
    assert not (state / "notice-.env").exists() and not (state / "theft-.env").exists()
    assert (state / f"theft-{NAME}.env").exists()


async def test_the_line_names_the_affected_agent_also_at_another_teller() -> None:
    """RT-6.34: the teller may be another agent of the owner; the line names the one the
    record names, and without a name in the record the teller itself."""
    port, _ = _port(bot=False)
    await port._on_notice(_notice(agent="agent-c"))
    assert "agent-c" in login_notice.theft_line()
    login_notice.theft_reset()
    await port._on_notice(_notice(agent=""))
    assert NAME in login_notice.theft_line()


async def test_a_non_teller_gets_nothing() -> None:
    """RT-6.34: one teller per owner; every other server neither DMs nor queues a line."""
    port, chat = _port(bot=True, teller="0" * 25)
    await port._on_notice(_notice())
    assert chat.calls == [] and login_notice.theft_line() == ""


async def test_a_move_gives_no_line_and_no_dm() -> None:
    """RT-6.34: a move is only logged here (the console shows it)."""
    port, chat = _port(bot=True)
    await port._on_notice(_notice(verdict="moved"))
    assert chat.calls == [] and login_notice.theft_line() == ""


async def test_no_key_keeps_no_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.34: a session key that cannot be read keeps no told mark and no file (never
    notice-.env) and sends no DM, and the line is queued in memory all the same."""
    port, chat = _port(bot=True)

    async def no_key(_client: Any) -> str:
        raise RuntimeError("users/me failed")

    monkeypatch.setattr(nats_port.identity, "self_key", no_key)
    await port._on_notice(_notice())
    assert chat.posts == []  # no key, no told mark: no DM, else one at every restart (review of #362)
    assert login_notice.theft_line()
    assert list(session_file.state_dir().glob("notice-*")) == []
    assert list(session_file.state_dir().glob("theft-*")) == []


def test_the_line_repeats_at_each_session_start_until_it_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.34: every session start while the record lives, once per turn end per process."""
    now = time.time()
    key = login_notice.theft_key("host_key", "UA-1", now)
    assert login_notice.theft_pending("agent-b", "host_key", key, now, now + 60)
    assert not login_notice.theft_pending("agent-b", "host_key", key, now, now + 60)  # queued once
    assert "host key" in login_notice.theft_line()
    assert login_notice.theft_shown(key)
    assert login_notice.theft_line() == ""  # the turn end: shown once
    assert "agent-b" in login_notice.theft_line(start=True)  # a session start: again
    assert "agent-b" in login_notice.theft_line(start=True)
    monkeypatch.setattr(login_notice.time, "time", lambda: now + 61)
    assert login_notice.theft_line(start=True) == ""  # expired
    assert not login_notice.theft_shown(key)
    assert not login_notice.theft_pending("agent-b", "session", login_notice.theft_key("session", "s", now),
                                          now, now + 60)  # an expired record is not queued


def test_a_restart_shows_the_kept_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.34: the pending lines are kept under the state key until they expire, so a
    restarted server shows them; a bad row is skipped."""
    now = time.time()
    key = login_notice.theft_key("session", SID, now)
    login_notice.theft_pending("agent-b", "session", key, now, now + 600, state=BOT)
    with (session_file.state_dir() / f"theft-{BOT}.env").open("a") as f:
        f.write("zzzz=session agent-b 1 2\nbad row\n" + "0" * 16 + "=session NOT/AN/AGENT 1 9999999999\n")
    login_notice.theft_reset()
    assert login_notice.theft_load("") == 0  # no key: nothing
    assert login_notice.theft_load(BOT) == 1
    assert "agent-b" in login_notice.theft_line()


def test_a_kept_row_longer_than_a_record_lives_is_refused() -> None:
    """RT-6.34 (review of #362): the login service's record lives 24 h, so a kept row that claims
    a longer life (a planted file) is not queued: no false alarm for ever."""
    now = time.time()
    good = login_notice.theft_key("session", SID, now)
    planted = "f" * 16
    session_file.state_dir().mkdir(parents=True, exist_ok=True)
    with (session_file.state_dir() / f"theft-{BOT}.env").open("w") as f:
        f.write(f"{good}=session agent-b {now} {now + 24 * 3600}\n"
                f"{planted}=session agent-b {now} {now + 10 * 365 * 86400}\n"
                f"{'e' * 16}=session agent-b {now} {now}\n")
    login_notice.theft_reset()
    assert login_notice.theft_load(BOT) == 1
    assert [t.key for t in login_notice.theft_now(start=True)] == [good]


# --- the hook API (RT-6.17, RT-6.34) ---------------------------------------------------------

@pytest.fixture
async def api():
    made: list[tuple[hookapi.HookAPI, httpx.AsyncClient]] = []

    async def serve(client: Any) -> tuple[hookapi.HookAPI, httpx.AsyncClient]:
        async def get() -> Any:
            return client

        a = hookapi.HookAPI(get)
        await a.start(write_file=False)
        h = httpx.AsyncClient(base_url=a.endpoint, headers={"Authorization": f"Bearer {a.key}"})
        made.append((a, h))
        return a, h

    yield serve
    for a, h in made:
        await h.aclose()
        await a.close()


def _queue() -> str:
    now = time.time()
    key = login_notice.theft_key("session", SID, now)
    login_notice.theft_pending("agent-b", "session", key, now, now + 600)
    return key


async def test_the_hook_api_hands_the_line_out(api: Any) -> None:
    """RT-6.34: `theft` beside `login` in GET /v1/login and the turn-end answer; shown once at a
    turn end, again at a session start (start=1)."""
    _, h = await api(HookClient(uid="u" * 26))
    assert "theft" not in (await h.get("/v1/login")).json()
    key = _queue()
    got = (await h.get("/v1/login")).json()
    assert got["theft"].startswith("Bus warning: ") and got["theft_keys"] == [key]
    q = "/v1/turn-end?drains=3&signoff_asked=1&push=1&unanswered=1"
    end = (await h.get(q)).json()
    assert end["theft"] == got["theft"] and end["theft_keys"] == [key]
    assert (await h.post("/v1/notice/shown", json={"key": key})).json() == {"marked": 1}
    assert "theft" not in (await h.get(q)).json()
    assert "theft" not in (await h.get("/v1/login")).json()
    assert (await h.get("/v1/login?start=1")).json()["theft_keys"] == [key]
    assert (await h.post("/v1/notice/shown", json={"keys": "nope"})).status_code == 400


async def test_the_line_rides_with_a_turn_end_without_a_bus_session(api: Any) -> None:
    """RT-6.34, plan B: no bot, a 503 for the turn end, and the warning in it."""
    client = HookClient(uid="u" * 26)
    client.token = ""  # type: ignore[attr-defined]
    _, h = await api(client)
    _queue()
    got = await h.get("/v1/turn-end?drains=0&signoff_asked=1&push=1&unanswered=1")
    assert got.status_code == 503 and "agent-b" in got.json()["theft"]


async def test_notice_shown_needs_the_key_and_no_client(api: Any) -> None:
    """RT-6.17 step 1: 401 first; then served without a chat client, as /v1/login/shown."""
    async def none() -> None:
        return None

    a = hookapi.HookAPI(none)
    await a.start(write_file=False)
    try:
        key = _queue()
        async with httpx.AsyncClient(base_url=a.endpoint) as anon:
            assert (await anon.post("/v1/notice/shown", json={"key": key})).status_code == 401
            got = await anon.post("/v1/notice/shown", json={"key": key},
                                  headers={"Authorization": f"Bearer {a.key}"})
            assert got.status_code == 200 and got.json() == {"marked": 1}
            bad = await anon.post("/v1/notice/shown", json={"keys": "nope"},
                                  headers={"Authorization": f"Bearer {a.key}"})
            assert bad.status_code == 400 and bad.json() == {"error": "key: a string, keys: a list of strings"}
            got = (await anon.get("/v1/login", headers={"Authorization": f"Bearer {a.key}"})).json()
            assert {k: v for k, v in got.items() if k != "notes"} == {}  # RT-6.51's note aside
    finally:
        await a.close()


def test_the_state_kind_is_copied() -> None:
    """RT-6.2 step 9: the pending lines move with the state key like the told mark."""
    assert "theft" in session_file.STATE_KINDS and "notice" in session_file.STATE_KINDS
    assert isinstance(Path(session_file._kind_file("theft", NAME)), Path)
