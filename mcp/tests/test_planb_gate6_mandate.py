"""Plan B gate 6 PR 2b (#244, docs/plan-b-piece-14.md section 3; RT-6.26 step 10): in a home
where records only hold - plan B pieces 4 and 5 on - only the signed mandate record counts,
no pinned post is read (no `pinned_posts` call), without pinned keys there is no mandate,
and the holder is the NATS name that holds the home's own crown: its posts over NATS are
marked `mandated`, a post by another name is not. A mandate for another home's crown has
no holder until the bridge signs crown records (gate 6 PR 2c). With the switches off,
everything is as before, the pinned-post read included."""

import pytest

from mattermost_ai_agent_bus import attest, gate, lease, mandate, planb, server
from mattermost_ai_agent_bus.client import post_of
from mattermost_ai_agent_bus.model import ChannelUser

from fakes import WORK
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
    """RT-6.26 step 10: a mandate for ~hub's crown names no holder until gate 6 PR 2c, so it
    mandates nothing - and no channel is read for the home's name."""
    c = _chat(monkeypatch, own=False)
    m, _ = await mandate.current(c, NOW)
    assert m is not None and m.home_id == HUB and m.home == HUB
    assert await mandate.holder(c, m) == ("", mandate.OTHER_HOME.format(home=HUB))
    [item] = await _items(_event(_nats_post(HOLDER_NAME), "mention"))
    assert "mandated" not in item
    info = await mandate.info(c, NOW)
    assert info["holder"] is None and "gate 6 PR 2c" in info["why"]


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
