"""The bridge's records across host versions (#566): what a bridge writes, read by
today's host and by the hosts of 0.108.0 and 0.109.0 with their own readers.

The plain-JSON fixtures in ``testdata/bridge_records/`` are what the Go writers
emit (each writer's package compares them, ``-update-bridge-records`` rewrites
them); the signed records ``testdata/bridge-*.jws`` are #151's
(``services/bridge/internal/commands``). Each row runs one record through one
host's reader: today's code, and the tags' own code loaded from git
(older_hosts.py; without the tags PROVEN stands in, and CI fails once a reader
or a fixture changed since the last proof). Every record is read by every host,
with one documented exception: the bot record under the readable name.
"""

from __future__ import annotations

import json
from types import ModuleType
from typing import Any

import pytest
from older_hosts import (
    OLDER_HOSTS,
    SRC,
    TESTDATA,
    check_proven,
    file_digest,
    older,
    reader_digest,
)

from choirbus import attest, natsbus, planb
from choirbus import requests as bus_requests

RECORDS = TESTDATA / "bridge_records"
HOSTS = ("today", *OLDER_HOSTS)
TODAY = {"natsbus": natsbus, "requests": bus_requests, "attest": attest, "planb": planb}
# The readers a host runs on the records; each one's digest covers it and every
# module-level name it reaches (older_hosts.reader_digest).
READERS = {
    "natsbus": ("decode_bot_record", "decode_bridge_signal_pieces", "decode_person", "decode_relay",
                "decode_goal"),
    "requests": ("_decode_answer",),
    "attest": ("pinned", "verify_mode", "verify_mandate", "verify_debug", "verify_crown"),
}
JWS = ("bridge-crown.jws", "bridge-debug.jws", "bridge-mandate.jws", "bridge-mode.jws")
PROVEN = {
    "natsbus.py decode_bot_record+decode_bridge_signal_pieces+decode_person+decode_relay+decode_goal":
        "3c3578b4bb408919d42489ec68f8fc64f855937e99e04b695fd87f5ede054090",
    "requests.py _decode_answer":
        # #352: natsbus's presence card gained `hello` and `capabilities`, which the walk reaches
        # from here; the older readers pass with the tags, so only the digest moves. #831: planb.py
        # (reached the same way) has every piece on (ADR-032 point 1), and natsbus gained the reserved
        # names `identity` and `anchor` (#842) and reads the anchor record (#831, B2a); the tags pass again
        "406bb2850e730d3f605de8eb92cc281558657954d6897025f45940da2f815261",
    "attest.py pinned+verify_mode+verify_mandate+verify_debug+verify_crown":
        "58ff7b0c1d2665a391284cfe5a5f17ddde10a2b8a53bbae878ef91c064919062",
    "bridge_records/bot_record_gone.json":
        "6bd11c86d76fec0752f3ebad5def8b15e1291237492596c6f61bf4bcef234694",
    "bridge_records/bot_record_hash.json":
        "e4af3c086a3720450083068ddd3703dc939f167923245a6da71ec0772c7d7330",
    "bridge_records/bot_record_readable.json":
        "bb9d1fa75eac33310067b987f8036017f58bc4d9a8863157101f60c6ccec5f3c",
    "bridge_records/bridge_signal.json":
        "bbe4ca75d32e3e6e467e839738dcdc9584cf23c22acc4e82991253d282427924",
    "bridge_records/bridge_signal_prefix_pieces.json":
        "2fa69463fa881dc98d5c4e8d802fd414017c5cf2dc30fdf3c22a0ea988117421",
    "bridge_records/dm_relay.json":
        "b5a0a05931705f281646c49e16def4a1cf33754e4130d756cb119c81cace32b7",
    "bridge_records/goal_record.json":
        "b13bcd08329ad449dbb7589c88bfaeec94a92012b26b7069ca8c66d844fed368",
    "bridge_records/person_post.json":
        "6059db395e977061ebca4dc40cfc0289b0ecbf554c0d447a9f5eb7d445f14acb",
    "bridge_records/person_reaction.json":
        "d3cf4ca7ab59ed4a843b9538a595ee4f07378dd9c7f985f3fadb10d6b6b032af",
    "bridge_records/request_answer.json":
        "6be097053ee55454ef0ad8c9463d4bf7cda5c346017395541bf7fd3abdec51d6",
    "bridge_records/request_answer_error.json":
        "1cfe70f09fa52ad862e7276d36e4a26e8de88fa5f26c8b356c8fd2e8777f5f15",
    "bridge-crown.jws":
        "54a076e9e67102d7e9231845d282e0be6205f22e1d80827c1263eeb82e4cab05",
    "bridge-debug.jws":
        "b397bbb449ad0afd791e5f1948926c9a369358f916ec0fcbf8b488db142a8f92",
    "bridge-mandate.jws":
        "146b49c19ce2189911515d6b787655cd37a7f53e25911510988e8871f5367af1",
    "bridge-mode.jws":
        "a86f2b401edbc9dc97c0858b9672304ee54d5b95253857728f3ff7a5e2676369",
}
TEST = "tests/test_bridge_records_older_hosts.py"

# The fixtures' made-up names and fixed clock (the Go tests' own).
AGENT = "q7k2m9x4p3r5t6v2w3y4z5a6b"
BOT = "bot0000000000000000000000a"
OWNER_ACCOUNT = "acc0000000000000000000000a"
NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
EXP = NOW + 180
# test_bridge_records.py's key and ids for the signed records.
PUBLIC = "A6EHv_POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg"
CHANNEL = "c0000000000000000000000000"
HOME = "c1111111111111111111111111"


def _digests() -> dict[str, str]:
    """The readers' scoped digests and each fixture's whole one, as they are now."""
    out = {f"{mod}.py {'+'.join(names)}": reader_digest(SRC, mod, names) for mod, names in READERS.items()}
    out.update({f"bridge_records/{p.name}": file_digest(p) for p in sorted(RECORDS.glob("*.json"))})
    out.update({name: file_digest(TESTDATA / name) for name in JWS})
    return out


def _readers(host: str, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, ModuleType], bool]:
    """The host's modules, and whether they are a tag's own code."""
    if host == "today":
        return dict(TODAY), False
    return older(host, TODAY, PROVEN, _digests, monkeypatch, TEST)


def _raw(name: str) -> bytes:
    return (RECORDS / name).read_bytes().strip()


def _obj(name: str) -> Any:
    return json.loads(_raw(name))


# --- the bot record (RT-6.44 step 3) --------------------------------------------------

@pytest.mark.parametrize("host", HOSTS)
def test_every_host_reads_the_bot_record_under_the_hash_name(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bot under `<prefix><NATS name>`, as every bridge before #413 made it."""
    mods, from_tag = _readers(host, monkeypatch)
    rec = mods["natsbus"].decode_bot_record(_raw("bot_record_hash.json"), AGENT)
    assert (rec.agent, rec.bot, rec.username, rec.owner_account, rec.exp) == (
        AGENT, BOT, "ab-" + AGENT, OWNER_ACCOUNT, float(EXP))
    check_proven(from_tag, _digests, PROVEN)


@pytest.mark.parametrize("host", HOSTS)
def test_the_readable_bot_record_is_refused_by_0_108_and_read_since_0_109(
        host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """#566: the bot under its readable name `<prefix><owner>-<short>` (#413), as a
    bridge makes it from 0.109.0 on. 0.109.0 and today check only the username's
    shape and read it. 0.108.0 requires `username` to be the prefix plus the agent's
    NATS name and refuses the record: "username is not a prefix plus the agent".

    That refusal is the documented, expected outcome (the `Needs:` line of 0.110.0's
    CHANGELOG entry: hosts on 0.109.0 before such a bridge); if 0.108.0's reader ever
    reads it, this row fails. What a 0.108.0 host loses with it: no link from the bot
    to the agent, so the agent's posts carry no `shown_as`, and `@<prefix><name>` and a
    DM to that name do not resolve. What it keeps: the owner is still read from the
    attest record, and the agent's posts still count. An `owner: unknown` post is not
    this: it comes from a dropped NATS link or an unreadable owner record."""
    mods, from_tag = _readers(host, monkeypatch)
    nb = mods["natsbus"]
    if host == "v0.108.0":
        if from_tag:
            with pytest.raises(nb.MessageError, match="^username is not a prefix plus the agent$"):
                nb.decode_bot_record(_raw("bot_record_readable.json"), AGENT)
        # without the tags, PROVEN stands for the last run that showed the refusal:
        # the tag's reader is fixed, and the fixture is unchanged since
    else:
        rec = nb.decode_bot_record(_raw("bot_record_readable.json"), AGENT)
        assert (rec.agent, rec.bot, rec.username, rec.owner_account, rec.exp) == (
            AGENT, BOT, "ab-alice-q7k2", OWNER_ACCOUNT, float(EXP))
    check_proven(from_tag, _digests, PROVEN)


@pytest.mark.parametrize("host", HOSTS)
def test_every_host_reads_the_record_of_a_bot_that_is_gone(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    mods, from_tag = _readers(host, monkeypatch)
    rec = mods["natsbus"].decode_bot_record(_raw("bot_record_gone.json"), AGENT)
    assert (rec.agent, rec.bot, rec.username, rec.owner_account, rec.exp) == (AGENT, None, None, None, float(EXP))
    check_proven(from_tag, _digests, PROVEN)


# --- the bridge's signal (RT-6.42 step 7) --------------------------------------------

@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("name, prefix, pieces", [
    ("bridge_signal.json", "", frozenset({6, 7})),
    ("bridge_signal_prefix_pieces.json", "ab-", frozenset({6, 7})),
])
def test_every_host_reads_the_bridge_signal(host: str, name: str, prefix: str, pieces: frozenset[int],
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `bot_prefix` and with it (the agents' own bots); `pieces` 6 and 7 are
    always named since ADR-032."""
    mods, from_tag = _readers(host, monkeypatch)
    assert mods["natsbus"].decode_bridge_signal_pieces(_raw(name), "home") == (float(EXP), prefix, pieces)
    check_proven(from_tag, _digests, PROVEN)


# --- a person's post and reaction (RT-6.42 step 2) ------------------------------------

@pytest.mark.parametrize("host", HOSTS)
def test_every_host_reads_a_person_s_post_and_reaction(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A permission prompt's answer is the same body (permission/poll.go writes it
    with EncodePost and EncodeReaction), so these rows cover it too."""
    mods, from_tag = _readers(host, monkeypatch)
    post = mods["natsbus"].decode_person(_raw("person_post.json"))
    assert (post.kind, post.mm, post.name, post.text, post.mm_root, post.root, post.file_count, post.files,
            post.cut) == ("post", "pst0000000000000000000000a", "alice", "Ship it once the rows are green.",
                          "pst0000000000000000000000r", 41, 2, (), False)
    reaction = mods["natsbus"].decode_person(_raw("person_reaction.json"))
    assert (reaction.kind, reaction.mm, reaction.name, reaction.emoji, reaction.ref) == (
        "reaction", "pst0000000000000000000000r", "alice", "white_check_mark", 41)
    check_proven(from_tag, _digests, PROVEN)


# --- the relayed DM (RT-6.47 step 4) --------------------------------------------------

@pytest.mark.parametrize("host", HOSTS)
def test_every_host_reads_the_relayed_dm(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    mods, from_tag = _readers(host, monkeypatch)
    ev = mods["natsbus"].decode_relay(_raw("dm_relay.json"), BOT, "dm", 7, float(NOW))
    assert (ev.where, ev.bot, ev.name, ev.description, ev.post, ev.text, ev.files, ev.at, ev.cut, ev.stream_seq,
            ev.owner, ev.owner_anchor) == (
        "dm", BOT, "carol-helper", "Answers review questions", "pst0000000000000000000000c",
        "Looks good to me.", 1, NOW * 1000, False, 7, "carol", "carol.x")
    check_proven(from_tag, _digests, PROVEN)


# --- the goal record (RT-6.46) ----------------------------------------------------------

@pytest.mark.parametrize("host", HOSTS)
def test_every_host_reads_the_goal_record(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    mods, from_tag = _readers(host, monkeypatch)
    rec = mods["natsbus"].decode_goal(_raw("goal_record.json"))
    assert rec == _obj("goal_record.json")
    assert (rec["home"], rec["by"], rec["at"]) == ("home", AGENT, "2027-01-15T08:00:00Z")
    assert [g["id"] for g in rec["goals"]] == ["release-0-110"]
    check_proven(from_tag, _digests, PROVEN)


# --- a request's answer (RT-6.42 step 11) ---------------------------------------------

@pytest.mark.parametrize("host", HOSTS)
def test_every_host_reads_the_request_answers(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A result, and an error with its code."""
    mods, from_tag = _readers(host, monkeypatch)
    rq = mods["requests"]
    answer = rq._decode_answer(_raw("request_answer.json"), "abcdef0123456789", "history")
    assert answer == _obj("request_answer.json")
    assert answer["result"] == {"messages": [{"id": "pst0000000000000000000000a", "text": "Ship it."}]}
    with pytest.raises(rq.RequestError) as err:
        rq._decode_answer(_raw("request_answer_error.json"), "abcdef0123456789", "history")
    assert (str(err.value), err.value.code) == ("history: not this channel", "not_this_channel")
    check_proven(from_tag, _digests, PROVEN)


# --- the signed records (#151 step 3) -----------------------------------------------------

def _jws(name: str) -> str:
    return (TESTDATA / name).read_text(encoding="ascii").strip()


@pytest.mark.parametrize("host", HOSTS)
def test_the_signed_settings_are_read_since_0_115_and_the_crown_by_every_host(
        host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mode, mandate, debug and crown records test_bridge_records.py checks in
    full, verified by each host's own `attest.verify_*`.

    Since 0.115.0 the bridge signs the mode, mandate and debug records from the
    settings a home's owner made in the console (ADR-029), naming the setter as a
    person over the bus, `set_by_id` `hu:<anchor>`. Today's host reads them; 0.108.0
    and 0.109.0 take `set_by_id` for a Mattermost id only and refuse them as "bad
    claims". That refusal is the documented, expected outcome (0.115.0's `Needs:`
    line: hosts on 0.115.0 for the console's settings); if an older reader ever reads
    them, this row fails. What such a host loses: the console's settings, so its
    sessions ask directly, follow no mandate and show no debug notes, as with no
    record at all. The crown record names no setter, and every host reads it."""
    mods, from_tag = _readers(host, monkeypatch)
    at = mods["attest"]
    keys = at.pinned(PUBLIC)
    mode = at.verify_mode(_jws("bridge-mode.jws"), keys, channel_id=CHANNEL, now=NOW)
    mandate = at.verify_mandate(_jws("bridge-mandate.jws"), keys, channel_id=CHANNEL, now=NOW)
    debug = at.verify_debug(_jws("bridge-debug.jws"), keys, channel_id=CHANNEL, now=NOW)
    if host == "today":
        rec, why = mode
        assert why == "" and rec is not None and (rec.mode, rec.set_by_id) == ("coordinator", "hu:dembaca")
        rec, why = mandate
        assert why == "" and rec is not None and (rec.home, rec.until, rec.note) == (HOME, "2027-01-20", "ship it")
        rec, why = debug
        assert why == "" and rec is not None and rec.categories == ("wake", "props")
    elif from_tag:
        assert mode == mandate == debug == (None, "bad claims")
    # without the tags, PROVEN stands for the last run that showed the refusal
    rec, why = at.verify_crown(_jws("bridge-crown.jws"), keys, channel_id=HOME, now=NOW)
    assert why == "" and rec is not None
    assert [c.name for c in rec.candidates][:2] == ["agent-x", "agent-a"] and rec.candidates[0].owner == "carol"
    check_proven(from_tag, _digests, PROVEN)
