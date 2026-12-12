"""Mandate for a role (RT-6.26, ADR-006): the registrar's signed record makes the holder of
that crown - a NATS name, plan B being the only plan (ADR-032) - give tasks in the home it is
set for. The markers on events, rows and bus_info, and what it never grants. The pinned-post
mandate of phase 1 no longer counts; this module's helpers (_Homes, _post, ...) serve the
other mandate tests too."""

import calendar
import json
import time
from typing import Any

import pytest

from choirbus import askroute, asks, attest, channel, gate, lease, mandate, server
from choirbus.client import post_of
from choirbus.model import Channel, ChannelUser
from choirbus.websocket_inbox import ClassifiedEvent

from fakes import BOT, WORK, FakeChat

HUB, GUEST = "g" * 26, "j" * 26
HUMAN, OTHER = "h" * 26, "o" * 26           # dembaca (trusted), a visitor
HOLDER, NEXT, FOREIGN = "k" * 26, "n" * 26, "f" * 26
MPOST, TPOST = "m" * 26, "t" * 26
MINE = "for @dembaca · trusts @dembaca · via agent-registrar"
DAY = mandate.DAY_MS
NOW = time.time()
NOW_MS = int(NOW * 1000)
NAMES = {HUMAN: "dembaca", OTHER: "visitor", BOT: "agent-me", HOLDER: "agent-hub",
         NEXT: "agent-next", FOREIGN: "agent-far"}
CHANNEL_NAMES = {WORK: "agents", HUB: "hub", GUEST: "proj-b"}


def _member(uid: str, home: str, emoji: str = "hammer_and_wrench", live: bool = True) -> ChannelUser:
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + (600 if live else -60)))
    return ChannelUser(uid, NAMES[uid], create_at=1, custom_status={
        "emoji": emoji, "text": lease.homed("coordinator" if emoji == "crown" else "working", home),
        "duration": "date_and_time", "expires_at": expires})


class _Homes(FakeChat):
    """Channels by id with their own members; HUB as the holder's home."""

    def __init__(self, **kw: Any) -> None:
        kw = {"uid": BOT, "username": "agent-me", "names": NAMES, "trusted": {HUMAN: "dembaca"},
              "agents": {BOT, HOLDER, NEXT, FOREIGN},
              "descriptions": {BOT: MINE, HOLDER: MINE, NEXT: MINE,
                               FOREIGN: "for @carol · trusts @carol · via agent-registrar"}} | kw
        super().__init__(**kw)
        self.channel_ids = {"hub": HUB, "proj-b": GUEST}
        self.presence = {u: "online" for u in NAMES}
        self.by_channel: dict[str, list[ChannelUser]] = {
            WORK: [_member(BOT, "agents"), _member(HOLDER, "hub", "crown")],
            HUB: [_member(HOLDER, "hub", "crown")]}
        self.pinned = [_mandate()]
        self.hub_readable = True

    async def get_channel(self, channel_id: str) -> Channel:
        return Channel(id=channel_id, name=CHANNEL_NAMES.get(channel_id, "x"),
                       type="D" if channel_id in self.dms else "O")

    async def channel_users(self, channel_id: str) -> list[ChannelUser]:
        if channel_id == HUB and not self.hub_readable:
            raise PermissionError("403 Forbidden")
        return list(self.by_channel.get(channel_id, []))

    def crown_to(self, uid: str | None) -> None:
        """The hub's crown moves to uid (None: it lapses)."""
        members = [_member(u, "hub", "crown" if u == uid else "hammer_and_wrench")
                   for u in (HOLDER, NEXT)]
        self.by_channel = {WORK: [_member(BOT, "agents"), *members], HUB: members}


def _mandate(text: str = "mandate: \U0001F451 of ~hub", *, pid: str = MPOST, user: str = HUMAN,
             at: int = NOW_MS - 60_000, edit: int = 0, **over: Any) -> dict[str, Any]:
    return {"id": pid, "user_id": user, "channel_id": WORK, "message": text,
            "create_at": at, "edit_at": edit, "is_pinned": True} | over


def _post(user: str, text: str = "TASK · fix login · @agent-me", *, pid: str = TPOST,
          root: str = "", cid: str = WORK, at: int = NOW_MS) -> Any:
    return post_of({"id": pid, "user_id": user, "channel_id": cid, "root_id": root,
                    "message": text, "create_at": at})


def _event(post: Any, kind: str = "watched_channel", **kw: Any) -> ClassifiedEvent:
    return ClassifiedEvent(kind=kind, post=post, **kw)


HOLDER_NAME = "agent-hub-aaaaaaaaaaaaaaaaaaaaaaaaa"   # the NATS name holding ~agents' crown
OTHER_NAME = "agent-next-bbbbbbbbbbbbbbbbbbbbbbbbb"
ME_NAME = "agent-me-ccccccccccccccccccccccccc"        # this session's NATS name
REC = f"registrar-{NOW_MS - 60_000}"                  # the record's mandate id


def _nats_post(user: str = HOLDER_NAME, text: str = "TASK · fix login · @agent-me", *,
               seq: int = 7, root: str = "", cid: str = WORK, at: int = NOW_MS) -> Any:
    return post_of({"id": f"n1:agents:{seq}", "user_id": user, "channel_id": cid,
                    "root_id": root, "message": text, "create_at": at})


@pytest.fixture
def chat(monkeypatch):
    """This home's signed mandate record names its own crown, held over NATS by HOLDER_NAME."""
    from test_ask_mode_signed import _key, _x
    from test_mandate_signed import record

    monkeypatch.setenv(attest.KEYS_ENV, _x(_key()))
    c = _Homes()
    c._agents |= {HOLDER_NAME, OTHER_NAME}
    c.descriptions |= {HOLDER_NAME: MINE, OTHER_NAME: MINE}
    c.mandate_records[WORK] = record(home=WORK)
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setattr(gate, "_coord", None)
    monkeypatch.setattr(lease, "crown_held", lambda uid: False)
    view = lease.CrownView(me=ME_NAME, holder=HOLDER_NAME)
    monkeypatch.setattr(lease, "nats_state", lambda: lease.NatsState("ok", view))
    return c


async def _items(*events: ClassifiedEvent) -> list[dict[str, Any]]:
    return await server._event_items(list(events))


# --- what it marks -------------------------------------------------------------

async def test_the_holders_task_is_mandated_on_the_event_the_push_and_the_row(chat):
    """RT-6.26 steps 2, 4, 5: the record makes the 👑's TASK in this home a task marked
    mandated, in wait_for_events and the push, and on its row; it stays from_agent, never
    from_trusted_human."""
    task = _nats_post()
    [item] = await _items(_event(task, "mention"))
    assert item["mandated"] == REC and item["mandated_by"] == "dembaca"
    assert item["from_agent"] is True and item["from_trusted_human"] is False
    meta = channel.notification(item)["meta"]
    assert meta["mandated"] == REC and meta["mandated_by"] == "dembaca"
    assert meta["from_trusted_human"] == "false"
    [row] = await server._tasks(chat, [task], NAMES)
    assert row["task"] == task.id and row["mandated"] == REC


async def test_a_reply_in_a_task_thread_is_mandated_too(chat):
    """RT-6.26 step 4: the holder's reply in a TASK's thread in the home (a
    priority, say); a reply in any other thread is not."""
    root = _post(HUMAN, "TASK · docs · @agent-me", pid="r" * 26, at=NOW_MS - 1000)
    plain = _post(HUMAN, "lunch?", pid="p" * 26, at=NOW_MS - 1000)
    chat.posts = [root, plain]
    a, b = await _items(_event(_nats_post(text="first this", seq=8, root=root.id)),
                        _event(_nats_post(text="and this", seq=9, root=plain.id)))
    assert a["mandated"] == REC and "mandated" not in b


async def test_rows_are_marked_in_the_home_also_with_scope_all(chat, monkeypatch):
    """RT-6.26 step 5: coordinator("tasks", scope="all") marks the home's
    rows; a guest channel's TASK by the same holder is that home's, unmarked."""
    async def channels(client):
        return [{"name": "agents", "id": WORK, "role": "home"},
                {"name": "proj-b", "id": GUEST, "role": "guest"}]

    async def after(since_ms, *, channel_id=None, max_pages=25):
        cid = channel_id or WORK
        return [_nats_post(seq=7 if cid == WORK else 8, cid=cid)]

    monkeypatch.setattr(server, "_own_channels", channels)
    monkeypatch.setattr(chat, "posts_after", after)
    out = json.loads(await server.coordinator("tasks", scope="all"))
    home, guest = out["channels"]
    assert home["tasks"][0]["mandated"] == REC
    assert "mandated" not in guest["tasks"][0]
    out = json.loads(await server.coordinator("tasks"))
    assert out["tasks"][0]["mandated"] == REC


async def test_a_dm_a_guest_channel_and_a_reaction_get_no_marker(chat):
    """RT-6.26 step 4: only posts in the receiving home; a DM, a post in
    another channel and a reaction carry nothing."""
    chat.dms = {"d" * 26}
    items = await _items(
        _event(_nats_post(seq=1, cid="d" * 26), "dm"),
        _event(_nats_post(seq=2, cid=GUEST), "mention", guest=True),
        _event(_nats_post(text=":+1:", seq=3, root="n1:agents:7"), "reaction",
               raw={"emoji": "+1", "ask": "n1:agents:7"}))
    assert all("mandated" not in i for i in items)


async def test_the_first_line_decides(chat):
    """RT-6.26 step 2: `mandate: 👑 of ~<home> [until <date>]`, any case, in
    backticks; further lines are a reason; anything else is none."""
    assert mandate.parse("Mandate: \U0001F451 of ~Hub") == ("hub", "")
    assert mandate.parse("`mandate: :crown: of ~hub until 2026-12-01`\nso agents get work") == (
        "hub", "2026-12-01")
    for text in ("please: mandate: \U0001F451 of ~hub", "mandate: \U0001F451 of hub", "mandate \U0001F451 of ~hub",
                 "reason first\nmandate: \U0001F451 of ~hub"):
        assert mandate.parse(text) is None


# --- lifetime ---------------------------------------------------------------------

def test_expiry_default_until_and_the_cap():
    """RT-6.26 step 3: 7 days by default; `until` (the start of that day,
    UTC) within 30 days of the post's time, never later; no date: none."""
    at = 1_800_000_000_000
    assert mandate.until_ms(at, "") == at + 7 * DAY
    day = time.strftime("%Y-%m-%d", time.gmtime(at / 1000 + 3 * 86400))
    start = calendar.timegm(time.strptime(day, "%Y-%m-%d")) * 1000
    assert mandate.until_ms(at, day) == start
    assert at + 2 * DAY < start <= at + 3 * DAY
    assert mandate.until_ms(at, "2099-01-01") == at + 30 * DAY
    assert mandate.until_ms(at, "2026-13-01") is None and mandate.until_ms(at, "soon") is None


async def test_the_row_is_judged_once_at_first_sight(chat):
    """RT-6.26 step 3: a task taken under a mandate stays marked when the
    mandate ends; a TASK posted before the mandate is not marked."""
    task = _nats_post()
    older = _nats_post(seq=8, at=NOW_MS - 120_000)
    [item] = await _items(_event(task))
    assert item["mandated"] == REC
    chat.mandate_records.clear()
    await mandate.refresh(chat, NOW + mandate.REFRESH_SEC)
    rows = await server._tasks(chat, [task, older], NAMES)
    assert [r.get("mandated") for r in rows] == [None, REC]


# --- what it never grants -----------------------------------------------------------

async def test_a_mandated_post_never_approves(chat):
    """RT-6.26 step 7, RT-6.11: the holder's 👍 on an ask and its APPROVE in
    the thread stay from_agent; the ask stays open, and the approval floor
    classifies a mandated merge as before (RT-6.25 step 1)."""
    ask = "n1:agents:5"
    asks.add(BOT, ask, "dembaca", title="Merge PR #12?")
    chat.posts = [_nats_post(text="TASK · merge PR #12 · @agent-me", seq=5, at=NOW_MS - 1000)]
    yes = _event(post_of({"id": f"{ask}:{HOLDER_NAME}:+1", "root_id": ask, "user_id": HOLDER_NAME,
                          "channel_id": WORK, "message": ":+1:", "create_at": NOW_MS}),
                 "reaction", raw={"emoji": "+1", "ask": ask})
    reply = _event(_nats_post(text="APPROVE: merge it", seq=6, root=ask))
    a, b = await _items(yes, reply)
    assert a["from_trusted_human"] is False and not server._ask_answer(yes, a)
    assert b["mandated"] == REC and b["from_trusted_human"] is False
    assert asks.is_open(BOT, ask)
    assert askroute.classify("question", "merge PR #12") == (askroute.APPROVAL, "merge")


async def test_bus_info_shows_the_mandate(chat, monkeypatch):
    """RT-6.26 step 6: role, by, until, holder, post, source; why when none holds."""
    class _Info(type(chat)):  # type: ignore[misc]
        trusted_source = "CB_TRUSTED_HUMANS"
        channel_name = "agents"

        async def username(self, uid):
            return self.names.get(uid, "")

    async def none(client):
        return []
    chat.__class__ = _Info
    monkeypatch.setattr(server, "_guest_names", none)
    monkeypatch.setattr(server, "_own_channels", none)
    monkeypatch.setattr(server, "_newer_installed", lambda: None)
    got = json.loads(await server.bus_info())["mandate"]
    assert got == {"role": "coordinator of ~agents", "by": "dembaca",
                   "until": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime((NOW_MS - 60_000 + 7 * DAY) / 1000)),
                   "holder": HOLDER_NAME, "post": REC, "source": "registrar"}
    mandate._fetched.clear()
    chat.mandate_records.clear()
    assert "none set in the console" in json.loads(await server.bus_info())["mandate"]["why"]
