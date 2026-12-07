"""Plan B gate 6 PR 2b (#244, docs/plan-b-piece-14.md section 3; RT-6.26 step 10): in a home
where records only hold - plan B pieces 4 and 5 on - only the signed mandate record counts,
no pinned post is read (no `pinned_posts` call), without pinned keys there is no mandate,
and the holder is the NATS name that holds the home's own crown: its posts over NATS are
marked `mandated`, a post by another name is not. A mandate for another home's crown has
no holder here without CB_RECORDS_URL (the bridge's crown record: test_planb_gate6_crown.py). With the switches off,
everything is as before, the pinned-post read included."""

import pytest

from choirbus import attest, gate, lease, mandate, planb, server
from choirbus.client import post_of
from choirbus.model import ChannelUser

from fakes import BOT, WORK
from test_ask_mode_signed import _key, _x
from test_mandate import HOLDER, HUB, MINE, MPOST, NOW, NOW_MS, _event, _Homes, _items, _post
from test_mandate_signed import record

HOLDER_NAME = "agent-hub-aaaaaaaaaaaaaaaaaaaaaaaaa"   # the NATS name holding ~agents' crown
OTHER_NAME = "agent-next-bbbbbbbbbbbbbbbbbbbbbbbbb"


def _nats_post(user: str, seq: int = 7, text: str = "TASK · fix login · @agent-me"):
    return post_of({"id": f"n1:agents:{seq}", "user_id": user, "channel_id": WORK, "root_id": "",
                    "message": text, "create_at": NOW_MS})


def _chat(monkeypatch, *, keys: bool = True, own: bool = True) -> _Homes:
    if keys:
        monkeypatch.setenv(attest.KEYS_ENV, _x(_key()))
    else:
        monkeypatch.delenv(attest.KEYS_ENV, raising=False)
    c = _Homes()
    c._agents |= {HOLDER_NAME, OTHER_NAME}
    c.descriptions |= {HOLDER_NAME: MINE, OTHER_NAME: MINE}
    c.mandate_records[WORK] = record(home=WORK if own else HUB)
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setattr(gate, "_coord", None)
    monkeypatch.setattr(lease, "crown_held", lambda uid: False)
    view = lease.CrownView(me="agent-me-ccccccccccccccccccccccccc", holder=HOLDER_NAME)
    monkeypatch.setattr(lease, "nats_state", lambda: lease.NatsState("ok", view))
    return c


@pytest.fixture
def records_only(monkeypatch):
    monkeypatch.setenv(planb.TEST_ENV, "4,5")


async def test_records_only_reads_the_signed_record_and_no_pinned_post(monkeypatch, records_only):
    """RT-6.26 step 10: the record is the mandate (its home named by the session's own name,
    no channel read), and the pinned posts are never read."""
    c = _chat(monkeypatch)
    assert mandate.records_only(c)
    m, why = await mandate.current(c, NOW)
    assert why == "" and m is not None
    assert (m.source, m.home, m.home_id, m.post) == ("registrar", "agents", WORK,
                                                     f"registrar-{NOW_MS - 60_000}")
    assert c.pinned_reads == 0 and c.fetched_mandates == [WORK]


async def test_records_only_without_pinned_keys_has_no_mandate(monkeypatch, records_only):
    """RT-6.26 step 10: no keys, no mandate - neither a pinned post nor a record is read."""
    c = _chat(monkeypatch, keys=False)
    m, why = await mandate.current(c, NOW)
    assert m is None and why == mandate.NO_KEYS
    assert c.pinned_reads == 0 and c.fetched_mandates == []
    [item] = await _items(_event(_nats_post(HOLDER_NAME), "mention"))
    assert "mandated" not in item
    assert c.pinned_reads == 0


async def test_records_only_a_nats_post_by_the_holders_name_is_mandated(monkeypatch, records_only):
    """RT-6.26 step 10: the holder is the NATS name holding the home's crown (RT-6.38); its
    TASK over NATS is mandated, another name's is not, nor a Mattermost post by the bot that
    held the crown before."""
    c = _chat(monkeypatch)
    mine, other = _nats_post(HOLDER_NAME, 7), _nats_post(OTHER_NAME, 8)
    items = await _items(_event(mine, "mention"), _event(other, "mention"),
                         _event(_post(HOLDER), "mention"))
    assert [i.get("mandated") for i in items] == [f"registrar-{NOW_MS - 60_000}", None, None]
    assert items[0]["mandated_by"] == "dembaca"
    info = await mandate.info(c, NOW)
    assert info["holder"] == HOLDER_NAME and "why" not in info
    assert c.pinned_reads == 0


async def test_records_only_a_foreign_nats_holder_is_never_mandated(monkeypatch, records_only):
    c = _chat(monkeypatch)
    c.descriptions[HOLDER_NAME] = "for @carol · trusts @carol · via agent-registrar"
    [item] = await _items(_event(_nats_post(HOLDER_NAME), "mention"))
    assert "mandated" not in item
    assert (await mandate.info(c, NOW))["holder"] is None


async def test_records_only_another_homes_crown_resolves_no_holder(monkeypatch, records_only):
    """RT-6.26 step 10: without CB_RECORDS_URL a mandate for ~hub's crown names no holder
    (only the bridge's crown record would, gate 6 PR 2c: test_planb_gate6_crown.py), so it
    mandates nothing - and no channel is read for the home's name."""
    c = _chat(monkeypatch, own=False)
    m, _ = await mandate.current(c, NOW)
    assert m is not None and m.home_id == HUB and m.home == HUB
    assert await mandate.holder(c, m) == ("", mandate.OTHER_HOME.format(home=HUB))
    [item] = await _items(_event(_nats_post(HOLDER_NAME), "mention"))
    assert "mandated" not in item
    info = await mandate.info(c, NOW)
    assert info["holder"] is None and "CB_RECORDS_URL" in info["why"]


async def test_a_pinned_post_read_before_the_switches_counts_nothing_after(monkeypatch):
    """RT-6.26 step 10: a pinned-post mandate kept from before records only held is none
    from the moment they hold, not only from the next read."""
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    c = _chat(monkeypatch, keys=False)
    m, _ = await mandate.current(c, NOW)
    assert m is not None and m.post == MPOST
    monkeypatch.setenv(planb.TEST_ENV, "4,5")
    assert await mandate.current(c, NOW) == (None, mandate.NO_KEYS)
    assert c.pinned_reads == 1


async def test_records_only_needs_both_pieces(monkeypatch):
    """Piece 4 alone, or piece 5 alone, is the old path: the pinned posts are read."""
    for pieces in ("4", "5"):
        monkeypatch.setenv(planb.TEST_ENV, pieces)
        for kept in (mandate._reads, mandate._fetched, mandate._judged, mandate._noted):
            kept.clear()
        c = _chat(monkeypatch, keys=False)
        assert not mandate.records_only(c)
        m, _ = await mandate.current(c, NOW)
        assert m is not None and m.post == MPOST and c.pinned_reads == 1


async def test_switches_off_the_old_path_holds(monkeypatch):
    """With the switches off nothing differs: without keys the pinned post is read and its
    holder's bot is mandated; a NATS post is never mandated (RT-6.36 step 5); with keys the
    record's home is named by its channel."""
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    c = _chat(monkeypatch, keys=False)
    m, _ = await mandate.current(c, NOW)
    assert m is not None and (m.source, m.post, m.home) == ("post", MPOST, "hub")
    assert c.pinned_reads == 1 and c.fetched_mandates == []
    items = await _items(_event(_post(HOLDER), "mention"),
                         _event(_nats_post(HOLDER_NAME), "mention"))
    assert [i.get("mandated") for i in items] == [MPOST, None]
    c.bots = {"agent-hub": ChannelUser(HOLDER, "agent-hub")}
    assert (await mandate.info(c, NOW))["holder"] == "agent-hub"


# --- negative cases, the holder's own bot id, the switches not known (review of #379) -----

ME_NAME = "agent-me-ccccccccccccccccccccccccc"   # this session's NATS name (the view's `me`)
REC = f"registrar-{NOW_MS - 60_000}"


def _view(monkeypatch, state: lease.NatsState) -> None:
    monkeypatch.setattr(lease, "nats_state", lambda: state)


@pytest.mark.parametrize("state", [lease.NatsState("unknown", None, "not synced"),
                                   lease.NatsState("down", None, "no login"),
                                   lease.NatsState("ok", lease.CrownView(me=ME_NAME, holder="")),
                                   # #618: a taker a release named, its take not landed yet
                                   lease.NatsState("ok", lease.CrownView(me=ME_NAME, holder=HOLDER_NAME,
                                                                         awaited=HOLDER_NAME))])
async def test_records_only_no_crown_view_or_no_holder_mandates_nothing(monkeypatch, records_only,
                                                                          state):
    """RT-6.26 step 10, error table: the crown over NATS not known (not synced, down) or held
    by nobody: no holder, nothing mandated, bus_info says why. Nor while a release's taker is
    awaited (#618): it holds the view, not yet the crown, so its TASK is an ordinary request."""
    c = _chat(monkeypatch)
    _view(monkeypatch, state)
    [item] = await _items(_event(_nats_post(HOLDER_NAME), "mention"))
    assert "mandated" not in item
    info = await mandate.info(c, NOW)
    assert info["holder"] is None and info["why"]


async def test_records_only_the_holders_bot_id_on_a_nats_post_is_not_the_holder(monkeypatch,
                                                                                 records_only):
    """RT-6.26 step 10: another session holds the crown; an `n1:` post carrying a bot id (the
    holder's or this session's own) is not the holder's, nor is a Mattermost-id post whose
    author field is the holder's NATS name."""
    c = _chat(monkeypatch)
    c.bot_id = BOT  # the composed client's bot id (client.Client.bot_id)
    by_bot = _nats_post(HOLDER, 7)
    by_own_bot = _nats_post(c.bot_id, 8)
    mm_by_name = _post(HOLDER_NAME, pid="q" * 26)
    out = await mandate.judge(c, [by_bot, by_own_bot, mm_by_name], NOW)
    assert out == {}


async def test_records_only_the_holders_post_off_the_home_or_out_of_time_is_not_mandated(
        monkeypatch, records_only):
    """RT-6.26 steps 4 and 10: the holder's NATS post flagged guest or lobby is not judged; one
    in another channel, or before the mandate was set, carries nothing."""
    c = _chat(monkeypatch)
    guest, lobby = _nats_post(HOLDER_NAME, 7), _nats_post(HOLDER_NAME, 8)
    items = await _items(_event(guest, "mention", guest=True), _event(lobby, "mention", lobby=True))
    assert [i.get("mandated") for i in items] == [None, None]
    elsewhere = post_of({"id": "n1:proj-b:9", "user_id": HOLDER_NAME, "channel_id": "j" * 26,
                         "root_id": "", "message": "TASK · x · @agent-me", "create_at": NOW_MS})
    early = post_of({"id": "n1:agents:10", "user_id": HOLDER_NAME, "channel_id": WORK,
                     "root_id": "", "message": "TASK · x · @agent-me",
                     "create_at": NOW_MS - 120_000})
    assert await mandate.judge(c, [elsewhere, early], NOW) == {}


@pytest.mark.parametrize("bad", ["other key", "another channel"])
async def test_records_only_a_record_that_does_not_verify_mandates_nothing(monkeypatch,
                                                                            records_only, bad):
    """RT-6.26 steps 8 and 10: a record signed by no pinned key, or for another channel, is no
    mandate under records only either, and no pinned post stands in."""
    c = _chat(monkeypatch)
    if bad == "other key":
        monkeypatch.setenv(attest.KEYS_ENV, _x(_key(seed=b"\x02" * 32)))
    else:
        c.mandate_records[WORK] = record(channel=HUB, home=WORK)
    m, _ = await mandate.current(c, NOW)
    assert m is None
    [item] = await _items(_event(_nats_post(HOLDER_NAME), "mention"))
    assert "mandated" not in item
    assert c.pinned_reads == 0


async def test_records_only_this_sessions_own_nats_post_by_its_bot_id(monkeypatch, records_only):
    """RT-6.26 step 10: this session holds the crown itself; its own posts over NATS carry its
    bot's id (nats_port._uid), which then counts as the holder's - on the rows (task_marks)."""
    c = _chat(monkeypatch)
    c.bot_id = BOT  # the composed client's bot id (client.Client.bot_id)
    c._agents |= {ME_NAME}
    c.descriptions |= {ME_NAME: MINE}
    _view(monkeypatch, lease.NatsState("ok", lease.CrownView(me=ME_NAME, holder=ME_NAME)))
    own = _nats_post(c.bot_id, 7)
    assert c.bot_id and await mandate.task_marks(c, [own], now=NOW) == {own.id: REC}
    # Not the holder: the same id counts nothing.
    mandate._judged.clear()
    _view(monkeypatch, lease.NatsState("ok", lease.CrownView(me=ME_NAME, holder=HOLDER_NAME)))
    assert await mandate.task_marks(c, [own], now=NOW) == {}


async def test_records_only_a_switch_read_that_raises(monkeypatch, records_only):
    """RT-6.26 step 10: the home's name not readable: with no switch source attached the old
    path (off), with one attached not known."""
    c = _chat(monkeypatch)

    class _Raises(type(c)):  # type: ignore[misc]
        @property
        def work_channel_name(self) -> str:
            raise RuntimeError("no home yet")

    c.__class__ = _Raises
    monkeypatch.setattr(planb, "_source", None)
    assert mandate.switches(c) is False and not mandate.records_only(c)
    monkeypatch.setattr(planb, "_source", lambda _ch: frozenset({4, 5}))
    monkeypatch.setattr(planb, "_known", lambda: True)
    assert mandate.switches(c) is None and not mandate.records_only(c)


class _Source:
    """A switch source as a NatsBus attaches it: pieces, synced, the held record."""

    def __init__(self) -> None:
        self.synced = False
        self.pieces: frozenset[int] = frozenset({4, 5})
        self.record: frozenset[int] = frozenset({4, 5})

    def attach(self, monkeypatch) -> None:
        monkeypatch.setattr(planb, "_source", lambda _ch: self.pieces)
        monkeypatch.setattr(planb, "_known", lambda: self.synced)
        monkeypatch.setattr(planb, "_held", lambda _ch: self.record)


@pytest.mark.parametrize("keys", [True, False])
async def test_switches_not_known_give_no_mandate_and_no_mattermost_call(monkeypatch, keys):
    """RT-6.26 step 10: a switch source is attached and has not read the records yet: no
    mandate, no pinned_posts, no get_channel, no record fetched, nothing kept as read; once
    they are known the next read reads afresh. A record gone stale that named both pieces is
    not known either."""
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    c = _chat(monkeypatch, keys=keys)
    channels: list[str] = []
    real = c.get_channel

    async def _get_channel(cid: str):
        channels.append(cid)
        return await real(cid)

    monkeypatch.setattr(c, "get_channel", _get_channel)
    src = _Source()
    src.attach(monkeypatch)
    assert mandate.switches(c) is None
    assert await mandate.current(c, NOW) == (None, mandate.NOT_KNOWN)
    assert not await mandate.refresh(c, NOW)
    await mandate.tick(c, now=NOW)
    assert (await mandate.info(c, NOW)) == {"why": mandate.NOT_KNOWN}
    assert await mandate.judge(c, [_nats_post(HOLDER_NAME)], NOW) == {}
    assert (c.pinned_reads, c.fetched_mandates, channels) == (0, [], [])
    assert WORK not in mandate._fetched and WORK not in mandate._reads
    src.synced = True  # known: records only, read afresh at once
    mandate._judged.clear()
    m, why = await mandate.current(c, NOW)
    if keys:
        assert why == "" and m is not None and m.post == REC
        assert await mandate.judge(c, [_nats_post(HOLDER_NAME, 9)], NOW) == {"n1:agents:9": (REC, "dembaca")}
    else:
        assert (m, why) == (None, mandate.NO_KEYS)
    assert c.pinned_reads == 0 and channels == []
    src.pieces = frozenset()  # the record went stale: on reads off, the held record names both
    assert mandate.switches(c) is None
    assert await mandate.current(c, NOW) == (None, mandate.NOT_KNOWN)
    src.record = frozenset()  # switched off for real: the old path
    assert mandate.switches(c) is False


async def test_no_switch_source_keeps_the_old_path(monkeypatch):
    """No source attached (a session not over NATS): every switch is off for good, never not
    known; the pinned post is read as before."""
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    monkeypatch.setattr(planb, "_source", None)
    monkeypatch.setattr(planb, "_known", None)
    c = _chat(monkeypatch, keys=False)
    assert mandate.switches(c) is False
    m, _ = await mandate.current(c, NOW)
    assert m is not None and m.post == MPOST and c.pinned_reads == 1


# --- second round (review of #379): a NATS session without its bus, held, the peer by name ----

GUEST_ID = "j" * 26


def _nats_session(monkeypatch, c) -> None:
    """The client has a NATS port (a home configured over NATS), whatever its bus does."""
    from choirbus import compose

    monkeypatch.setattr(compose, "nats_port_of", lambda client: object() if client is c else None)


@pytest.mark.parametrize("keys", [True, False])
async def test_a_nats_session_without_its_bus_gives_no_mandate(monkeypatch, keys):
    """RT-6.26 step 10: a client with a NATS port whose bus attached no source (not started, the
    login waited for, failed, stopped) or has not synced: not known - no mandate, no Mattermost
    call; once the bus reads the records, the read is made afresh."""
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    c = _chat(monkeypatch, keys=keys)
    _nats_session(monkeypatch, c)
    monkeypatch.setattr(planb, "_source", None)
    monkeypatch.setattr(planb, "_known", None)
    assert mandate.switches(c) is None
    assert await mandate.current(c, NOW) == (None, mandate.NOT_KNOWN)
    assert await mandate.judge(c, [_nats_post(HOLDER_NAME), _post(HOLDER)], NOW) == {}
    assert (c.pinned_reads, c.fetched_mandates) == (0, [])
    src = _Source()
    src.attach(monkeypatch)
    assert mandate.switches(c) is None  # attached, not synced
    src.synced = True
    assert mandate.switches(c) is True
    m, why = await mandate.current(c, NOW)
    assert (m is not None) if keys else (why == mandate.NO_KEYS)
    assert c.pinned_reads == 0


@pytest.mark.parametrize(("pieces", "want"), [("4", None), ("5", None), ("4,5", True)])
async def test_the_test_switch_stands_in_only_for_both_pieces(monkeypatch, pieces, want):
    """#385, RT-6.26 step 10: CB_PLANB_TEST stands in for the switch records only when it names
    every asked piece; a NATS session without its bus and a partial list stays not known."""
    monkeypatch.setenv(planb.TEST_ENV, pieces)
    c = _chat(monkeypatch)
    _nats_session(monkeypatch, c)
    monkeypatch.setattr(planb, "_source", None)
    monkeypatch.setattr(planb, "_known", None)
    assert planb.forced(mandate.PIECES) is (want is True)
    assert mandate.switches(c) is want


async def test_a_plain_mattermost_session_keeps_the_old_path(monkeypatch):
    """No NATS port and no source: the old path, the pinned post read as before."""
    from choirbus import compose

    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    monkeypatch.setattr(planb, "_source", None)
    c = _chat(monkeypatch, keys=False)
    assert compose.nats_port_of(c) is None
    assert mandate.switches(c) is False
    m, _ = await mandate.current(c, NOW)
    assert m is not None and m.post == MPOST and c.pinned_reads == 1


async def test_held_keeps_a_guest_unjudged_while_the_switches_are_not_known(monkeypatch):
    """RT-6.26 steps 9 and 10: a guest read earlier is not dropped as `no mandate` while the
    switches are not known: it is unsure, so the caller keeps its state."""
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    c = _chat(monkeypatch)
    c.guests = {GUEST_ID}
    c.mandate_records[GUEST_ID] = record(channel=GUEST_ID, home=WORK)
    src = _Source()
    src.pieces = src.record = frozenset()
    src.synced = True
    src.attach(monkeypatch)
    assert (await mandate.held(c, NOW))[0] == [{"id": GUEST_ID, "name": "proj-b"}]
    src.synced = False
    assert await mandate.held(c, NOW + mandate.REFRESH_SEC) == ([], {GUEST_ID})


async def test_records_only_own_bot_id_judged_by_the_holders_name_not_the_bot(monkeypatch,
                                                                              records_only):
    """RT-6.26 step 10: on the own-bot-id path the peer check is by the holder's NATS name: a
    name not shown to be a peer mandates nothing, though its bot id would pass."""
    c = _chat(monkeypatch)
    c.bot_id = BOT
    c._agents |= {ME_NAME}
    c.descriptions |= {ME_NAME: "for @carol · trusts @carol · via agent-registrar"}
    _view(monkeypatch, lease.NatsState("ok", lease.CrownView(me=ME_NAME, holder=ME_NAME)))
    assert await mandate.task_marks(c, [_nats_post(BOT, 7)], now=NOW) == {}
