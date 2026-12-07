"""ask_human: one easy-to-spot post per ask, and reactions as answers (RT-6.11).
Also what no other post of an agent may do: notify a person, or everyone."""

import json
import time

import pytest

from choirbus import a2a, asks, channel, server
from choirbus.client import post_of
from choirbus.model import Reaction
from choirbus.nats_port import NatsPortError
from choirbus.websocket_inbox import ClassifiedEvent, WebSocketInbox

from fakes import FakeChat, FakeEvents, read_frames

BOT = "b" * 26
HUMAN = "h" * 26
ASK = "a" * 26


class _Client(FakeChat):
    """FakeChat, plus the adapter's add_reaction the tools call."""

    def __init__(self):
        super().__init__(uid=BOT, username="agent-vtpm-hogan-1", trusted={HUMAN: "dembaca"},
                         names={HUMAN: "dembaca"}, channel="proj-vtpm", post_id=ASK)
        self.reacted = []

    async def add_reaction(self, post_id, emoji):
        self.reacted.append((post_id, emoji))


def title_of(posted):
    return posted["props"]["attachments"][0]["title"]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for v in ("CB_RESPONSIBLE_HUMAN", "CB_AGENT_KIND"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(server.lease, "crown_held", lambda uid: False)


@pytest.mark.asyncio
async def test_ask_is_one_post_with_the_mention_and_a_callout(monkeypatch):
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(
        need="Go to install 02dadca on hogan", where="#50, hogan", blocking=True,
        answers=["go", "not now"]))
    post = c.posted[0]
    assert post["message"] == "\U0001F64B @dembaca"
    assert title_of(post) == "Go to install 02dadca on hogan"
    assert post["root_id"] is None  # stands on its own
    box = post["props"]["attachments"][0]
    fields = {f["title"]: f["value"] for f in box["fields"]}
    # RT-6.11 step 1: the field titles start with a capital letter.
    assert fields == {"From": "@agent-vtpm-hogan-1", "Blocking": "yes",
                      "Where": "#50, hogan",
                      "Answer": "\U0001F44D = go · \U0001F44E = not now · or reply in this thread"}
    assert box["color"] == "#d24b4e"
    assert out["ask"] == ASK and asks.open_asks(BOT) == [ASK]


@pytest.mark.asyncio
async def test_the_question_is_the_cards_title(monkeypatch):
    """RT-6.11 step 1: the text holds the mark and the mention, the card's title the question."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need="Merge #61?")
    assert c.posted[0]["message"] == "\U0001F64B @dembaca"
    assert title_of(c.posted[0]) == "Merge #61?"


@pytest.mark.asyncio
async def test_where_is_left_out_when_not_given(monkeypatch):
    """RT-6.11 step 1: a Where field stands only when where was given."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need="Merge #61?")
    c.post_id = "o" * 26
    await server.resolve_ask(ASK)
    await server.ask_human(need="Merge #62?", where="#62, hogan")
    fields = [{f["title"]: f["value"] for f in p["props"]["attachments"][0]["fields"]}
              for p in c.posted if p["props"].get("attachments")]
    assert "Where" not in fields[0] and fields[1]["Where"] == "#62, hogan"


@pytest.mark.asyncio
async def test_resolve_puts_a_check_mark_and_closes_the_ask(monkeypatch):
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    asks.add(BOT, ASK)
    out = json.loads(await server.resolve_ask(ASK, note="installed, thanks"))
    assert c.reacted == [(ASK, "white_check_mark")] and out["was_open"] is True
    assert asks.open_asks(BOT) == []
    assert c.posted[0]["root_id"] == ASK


def _inbox(client):
    inbox = WebSocketInbox(client=client, watched_channel_ids={"c1"}, source=FakeEvents())
    inbox._bot_user_id, inbox._bot_username = BOT, "agent-vtpm-hogan-1"
    return inbox


def _reaction_event(emoji, post_id=ASK, user=HUMAN, at=1):
    return {"event": "reaction_added", "broadcast": {"channel_id": "c1"},
            "data": {"reaction": json.dumps({"user_id": user, "post_id": post_id,
                                             "emoji_name": emoji, "create_at": at})}}


@pytest.mark.asyncio
async def test_a_thumbs_up_on_an_open_ask_reaches_the_agent_once(monkeypatch):
    """RT-6.11: a reaction raised no counter and reached nobody."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    inbox = _inbox(c)
    monkeypatch.setattr(server, "_get_inbox", lambda: inbox)
    asks.add(BOT, ASK)
    await read_frames(inbox, _reaction_event("+1"))
    await read_frames(inbox, _reaction_event("+1"))  # duplicate
    await read_frames(inbox, _reaction_event("+1", post_id="o" * 26))  # not an ask
    await read_frames(inbox, _reaction_event("+1", user=BOT))  # own
    items = json.loads(await server.wait_for_events(timeout_sec=1))
    assert len(items) == 1
    item = items[0]
    assert item["kind"] == "reaction" and item["answer"] == "yes" and item["ask"] == ASK
    assert item["from_trusted_human"] is True and item["trusted_human"] == "dembaca"
    assert asks.was_seen(BOT, asks.seen_key(ASK, HUMAN, "+1"))


@pytest.mark.asyncio
async def test_reactions_given_while_nobody_listened_are_backfilled():
    c = _Client()
    c.reacts = {ASK: [Reaction(user_id=HUMAN, post_id=ASK, emoji_name="-1")]}
    inbox = _inbox(c)
    asks.add(BOT, ASK)
    await inbox._backfill()
    events = await inbox.wait_for_events(timeout_sec=1)
    assert [(e.kind, e.raw["emoji"]) for e in events] == [("reaction", "-1")]
    assert asks.answer_of("-1") == "no" and asks.answer_of("eyes") is None


class _NamingClient(_Client):
    """Knows which usernames are people."""

    PEOPLE = {"dembaca", "kollegin"}

    async def humans_among(self, names):
        return {n for n in names if n.lower() in self.PEOPLE}


@pytest.mark.asyncio
async def test_posts_never_mention_a_human(monkeypatch):
    """RT-6.11: only ask_human notifies a person; elsewhere a name stays a name."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.reply_in_thread(
        "r1".ljust(26, "0"), "@dembaca gave the coordination to @agent-mac-1; APPROVE from @Dembaca "
              "in thread, @kollegin too. @channel heads-up, mail a@b.de, `@dembaca` in code"))
    msg = c.posted[0]["message"]
    assert msg == ("dembaca gave the coordination to @agent-mac-1; APPROVE from Dembaca "
                   "in thread, kollegin too. channel heads-up, mail a@b.de, `@dembaca` in code")
    assert out["unmentioned"] == ["Dembaca", "dembaca", "kollegin", "channel"]
    assert "ask_human" in out["hint"] and 'to="all"' in out["hint"]


EVERYONE = "@channel heads-up, @Here too, and @all. @@all, `@channel` in code, a@all.example, @all-hands"
PLAIN = "channel heads-up, Here too, and all. all, `@channel` in code, a@all.example, all-hands"


@pytest.mark.asyncio
async def test_posts_never_notify_everyone(monkeypatch):
    """RT-6.11 step 1: @channel, @here and @all become plain words in post_message,
    reply_in_thread and the note of resolve_ask, as a person's name does; the
    result says why and names the way to wake the agents."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.post_message(EVERYONE))
    assert c.posted[0]["message"] == PLAIN
    assert out["unmentioned"] == ["all", "channel", "here"]
    assert 'to="all"' in out["hint"] and "ask_human" not in out["hint"]
    await server.reply_in_thread("r1".ljust(26, "0"), EVERYONE)
    await server.resolve_ask(ASK, note=EVERYONE)
    assert [p["message"] for p in c.posted[1:]] == [PLAIN, PLAIN]


@pytest.mark.asyncio
async def test_everyone_is_rewritten_when_the_name_lookup_fails(monkeypatch):
    """RT-6.11 error handling: a failed lookup leaves names as written (fail
    open) but never lets @channel through."""
    class Down(_NamingClient):
        async def humans_among(self, names):
            raise RuntimeError("HTTP 500")

    c = Down()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.post_message("@dembaca and @channel")
    assert c.posted[0]["message"] == "@dembaca and channel"


@pytest.mark.asyncio
async def test_an_ask_never_notifies_everyone(monkeypatch):
    """RT-6.11 step 1: the ask mentions its human only; @channel in any field
    of it is written plain, and the result says so."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(
        need="Merge #61 @channel?", context="@here is waiting", recommendation="yes",
        decision="Merge @all", where="PR @channel", answers=["go", "@all"]))
    text = json.dumps([c.posted[0]["message"], c.posted[0]["props"]])
    for word in ("@channel", "@here", "@all"):
        assert word not in text
    assert c.posted[0]["message"] == "\U0001F64B @dembaca"
    assert title_of(c.posted[0]) == "Merge #61 channel?"
    assert out["unmentioned"] == ["all", "channel", "here"]


@pytest.mark.asyncio
async def test_an_ask_never_mentions_another_person(monkeypatch):
    """RT-6.11 step 1: ask_human treats a person's @-mention in its fields as
    post_message does: plain, listed in unmentioned; an agent keeps its @, and
    only the mention the server writes for the asked human notifies."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(
        need="Merge #61 as @kollegin said?", context="@Dembaca wrote it, @agent-mac-1 reviewed",
        recommendation="yes", decision="Merge it, tell @kollegin",
        where="PR of @kollegin", answers=["go", "no, ask @dembaca"], kind="question"))
    post = c.posted[0]
    assert post["message"] == "\U0001F64B @dembaca"
    assert title_of(post) == "Merge #61 as kollegin said?"
    fields = _fields(post)
    assert fields["Context"] == "Dembaca wrote it, @agent-mac-1 reviewed"
    assert fields["Decision"] == "Merge it, tell kollegin"
    assert fields["Where"] == "PR of kollegin"
    assert "no, ask dembaca" in fields["Answer"]
    assert "@kollegin" not in json.dumps(post) and "@Dembaca" not in json.dumps(post)
    assert out["answers"] == ["go", "no, ask dembaca"]
    assert out["unmentioned"] == ["Dembaca", "dembaca", "kollegin"]
    assert "mentions the one human it asks" in out["hint"]


@pytest.mark.asyncio
async def test_code_keeps_its_mentions_as_written(monkeypatch):
    """RT-6.11 step 1: Mattermost takes no mention from code, so a code block
    or span keeps its @ in an ask (its block still whole in Context, #213) and
    in post_message alike; the prose around it is still cleaned."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    block = "```\ngit log --author=@kollegin @channel\n```"
    out = json.loads(await server.ask_human(
        need=f"Run this? It lists `git log --author=@dembaca` too.\n{block}",
        context="as @kollegin said"))
    await server.post_message(f"{block}\n`@kollegin` and @kollegin")
    assert title_of(c.posted[0]) == "Run this?"
    assert _fields(c.posted[0])["Context"] == (
        f"It lists `git log --author=@dembaca` too.\n{block}\n\nas kollegin said")
    assert out["unmentioned"] == ["kollegin"]
    assert c.posted[1]["message"] == f"{block}\n`@kollegin` and kollegin"


@pytest.mark.asyncio
@pytest.mark.parametrize("text,plain,removed", [
    ("ping @dembaca.anything", "ping dembaca.anything", ["dembaca"]),
    ("ping @dembaca-x", "ping dembaca-x", ["dembaca"]),
    ("ping @dembaca_x", "ping dembaca_x", ["dembaca"]),
    ("as _@dembaca_ said", "as _dembaca_ said", ["dembaca"]),
    ("hey @all_x", "hey all_x", ["all"]),
    ("hey _@all_", "hey _all_", ["all"]),
    ("@channel: now", "channel: now", ["channel"]),
    ("ping @agent-mac-1.", "ping @agent-mac-1.", []),
    ("mail a@dembaca.de", "mail a@dembaca.de", []),
])
async def test_a_mention_mattermost_would_read_is_found(monkeypatch, text, plain, removed):
    """RT-6.11: Mattermost cuts a name before a trailing . - _ until a user or
    @channel/@here/@all matches, and a mention in italics notifies too: such a
    name of a person or of everyone turns plain; an agent's stays."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.post_message(text))
    assert c.posted[0]["message"] == plain
    assert out.get("unmentioned", []) == removed


@pytest.mark.asyncio
async def test_a_person_with_an_agent_prefix_is_still_a_person(monkeypatch):
    """RT-6.11: the agent prefix proves nothing; the lookup (is_bot) decides."""
    class Smith(_NamingClient):
        PEOPLE = {"dembaca", "agent-smith"}

    c = Smith()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.post_message("@agent-smith and @agent-mac-1"))
    assert c.posted[0]["message"] == "agent-smith and @agent-mac-1"
    assert out["unmentioned"] == ["agent-smith"]


@pytest.mark.asyncio
@pytest.mark.parametrize("human", ["channel", "@All", "here_x", "two words", "@@dembaca"])
async def test_the_asked_human_is_one_person(monkeypatch, human):
    """RT-6.11: human names one person; @channel/@here/@all or no username at all
    is refused, nothing is posted."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(need="Merge #61?", human=human))
    assert c.posted == [] and "not one person" in json.dumps(out)


@pytest.mark.asyncio
async def test_an_own_post_counts_in_the_thread_record_at_once(monkeypatch):
    """RT-6.6 step 5, RT-6.2 step 4 (#223): post_message and reply_in_thread
    hand the agent's new post to gate.saw, so a thread record already read
    counts the agent as a poster without reading the thread again."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    seen = []
    monkeypatch.setattr(server.gate, "saw", seen.append)
    root = "r1".ljust(26, "0")
    await server.reply_in_thread(root, "on it")
    await server.post_message("and the docs", root_id=root)
    assert len(seen) == 2 and all(p.message.endswith(("on it", "and the docs")) for p in seen)


@pytest.mark.asyncio
async def test_to_all_wakes_every_agent_through_the_props(monkeypatch):
    """RT-6.11 step 1: to="all" writes props.a2a.to (with the kind a first word
    gives); the text needs no @channel. Anything else for a reply is refused."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.post_message("main is red, hold merges", to="all"))
    await server.post_message("IDLE · done: x", to="All")
    await server.reply_in_thread("r1".ljust(26, "0"), "freeze lifted", to="all")
    assert [p["props"] for p in c.posted] == [
        {"a2a": {"v": 1, "to": "all"}},
        {"a2a": {"v": 1, "kind": "idle", "intent": "fyi", "to": "all"}},
        {"a2a": {"v": 1, "to": "all"}}]
    assert "unmentioned" not in out
    await server.post_message("anyone seen #46?")
    assert c.posted[-1]["props"] is None
    assert "to must be" in json.loads(await server.reply_in_thread("r1".ljust(26, "0"), "hi", to="agent-x"))["refused"]


@pytest.mark.asyncio
async def test_a_post_without_human_mentions_is_untouched(monkeypatch):
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.post_message("@agent-cursor-1 please HANDOVER, then release"))
    assert c.posted[0]["message"] == "@agent-cursor-1 please HANDOVER, then release"
    assert "unmentioned" not in out and "unasked" not in out


@pytest.mark.asyncio
async def test_naming_a_human_without_an_ask_gets_a_hint(monkeypatch):
    """RT-6.11: "merge waits on dembaca" reaches nobody; the result says to ask."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.reply_in_thread("r1".ljust(26, "0"), "review ok · merge: Dembaca decides"))
    assert c.posted[0]["message"] == "review ok · merge: Dembaca decides"  # posted all the same
    assert out["unasked"] == ["dembaca"] and "call ask_human now" in out["hint"]
    out = json.loads(await server.post_message("IDLE · open: go from dembaca for #190"))
    assert out["unasked"] == ["dembaca"]


@pytest.mark.asyncio
async def test_a_question_to_the_crown_counts_as_an_ask_to_its_human(monkeypatch):
    """RT-6.11 step 3 with RT-6.25: an open question to the 👑 falls back to
    its human, so naming them while it waits draws no `unasked`; settled, it
    counts no more."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    asks.add(BOT, ASK, "agent-coord", question="dembaca")
    assert "unasked" not in json.loads(await server.post_message("merge waits on dembaca"))
    asks.question_settled(BOT, ASK)
    assert json.loads(await server.post_message("merge waits on dembaca"))["unasked"] == ["dembaca"]


@pytest.mark.asyncio
async def test_no_hint_with_an_open_ask_or_without_the_name(monkeypatch):
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    for text in (
        "merged #190",
        "branch dembaca-x, file a.dembaca, mail dembaca@x.de",
        "see https://github.com/dembaca/x/issues/69",
        "[#69](https://github.com/dembaca/x/issues/69)",
        "fixed dembaca/x#12",
        "branch dembaca/feature",
    ):
        assert "unasked" not in json.loads(await server.post_message(text))
    asks.add(BOT, ASK, "dembaca")
    assert "unasked" not in json.loads(await server.post_message("merge waits on dembaca, ask " + ASK))


@pytest.mark.asyncio
async def test_blocked_and_waiting_on_a_human_without_an_ask_warn(monkeypatch):
    """RT-6.11 step 3: a BLOCKED or WAITING that waits on a human in text only warns."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    for word in ("BLOCKED", "WAITING", "IDLE", "RESULT"):
        out = json.loads(await server.post_message(f"{word} · decision from dembaca"))
        assert "warning" in out and word in out["warning"], word
    assert "warning" not in json.loads(await server.post_message("ACK · dembaca knows"))


@pytest.mark.asyncio
async def test_an_answered_ask_no_longer_counts_as_open(monkeypatch):
    """RT-6.11 step 3: a new decision after an answer needs a new ask."""
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    asks.add(BOT, ASK, "dembaca")
    assert "unasked" not in json.loads(await server.post_message("BLOCKED · decision from dembaca"))
    asks.answered(BOT, ASK)  # records the human's answer (not under test: the call is the setup)
    out = json.loads(await server.post_message("BLOCKED · next decision from dembaca"))
    assert out["unasked"] == ["dembaca"] and "warning" in out
    assert asks.open_to(BOT, "dembaca") == [ASK]  # open_to keeps its meaning


@pytest.mark.asyncio
async def test_hint_when_the_name_stands_next_to_a_link(monkeypatch):
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    res = json.loads(await server.post_message("waits on dembaca: https://github.com/dembaca/x/pull/1"))
    assert "unasked" in res


@pytest.mark.asyncio
async def test_ask_human_still_mentions(monkeypatch):
    c = _NamingClient()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need="Merge #61")
    assert c.posted[0]["message"] == "\U0001F64B @dembaca"


@pytest.mark.asyncio
async def test_humans_among_asks_once_and_skips_bots():
    import httpx

    from choirbus.client import MattermostAdapter
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json=[{"username": "dembaca", "is_bot": False},
                                         {"username": "helper-bot", "is_bot": True}])

    c = MattermostAdapter(base_url="https://mm.example", token="t")
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await c.humans_among({"dembaca", "helper-bot", "nobody"}) == {"dembaca"}
    assert await c.humans_among({"Dembaca"}) == {"Dembaca"}
    assert calls == [["dembaca", "helper-bot", "nobody"]]  # second call from cache


@pytest.mark.asyncio
async def test_a_multiline_context_keeps_its_lines(monkeypatch):
    """RT-6.11 step 1: paragraphs, lists and markdown reach the card; @channel is still cleaned."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(
        need="Install 02dadca on hogan? It is reviewed.",
        context="Situation:\n\n\n\n- lab 3.2 passed\n- hogan needs the package\n\n**Risk:** @channel low  \n",
        recommendation="Yes.\nThen watch the flood test.")
    fields = {f["title"]: f["value"] for f in c.posted[0]["props"]["attachments"][0]["fields"]}
    assert fields["Context"] == ("It is reviewed.\n\nSituation:\n\n- lab 3.2 passed\n"
                                 "- hogan needs the package\n\n**Risk:** channel low")
    assert fields["Recommendation"] == "Yes.\nThen watch the flood test."
    assert c.posted[0]["message"].count("\n") == 0


@pytest.mark.asyncio
async def test_a_decision_comes_with_context_recommendation_and_wording(monkeypatch):
    """RT-6.11: the human answers in a word because the ask explains itself."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(
        need="Install 02dadca on hogan?",
        context="#50 throttles guest requests; lab 3.2 passed, the hogan part needs the package.",
        recommendation="Yes: the change is reviewed and the flood test is ready.",
        decision="Install 02dadca on hogan now; VM 399 stays up.")
    fields = [(f["title"], f["value"]) for f in c.posted[0]["props"]["attachments"][0]["fields"]]
    titles = [t for t, _ in fields]
    assert titles == ["From", "Blocking", "Context", "Recommendation", "Decision", "Answer"]
    assert dict(fields)["Decision"] == "Install 02dadca on hogan now; VM 399 stays up."
    assert dict(fields)["Answer"].startswith("\U0001F44D = yes to the decision")


@pytest.mark.asyncio
async def test_only_the_first_sentence_is_the_title(monkeypatch):
    """RT-6.11: an explanation written into need goes to context, not into the bold title."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(
        need="**Merge #62** `reload` (new VMs within 5 s). Ready now: review passed.",
        context="Open only 1.1.")
    assert title_of(c.posted[0]) == "Merge #62 `reload` (new VMs within 5 s)."
    fields = dict((f["title"], f["value"]) for f in c.posted[0]["props"]["attachments"][0]["fields"])
    assert fields["Context"] == "Ready now: review passed.\n\nOpen only 1.1."


_BLOCK = "```bash\ncd ~/mm-bus. && git pull\n\n\nuv run pytest -q   # **all** of it\n```"


def _fields(post):
    return {f["title"]: f["value"] for f in post["props"]["attachments"][0]["fields"]}


@pytest.mark.asyncio
async def test_a_code_block_in_need_reaches_the_card_whole(monkeypatch):
    """RT-6.11 step 1: the title is the first sentence before the block; the block goes
    to Context with its line breaks, never cut at a sentence end, joined or unbolded."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(
        need=f"Run these on hogan? They pull and test.\n{_BLOCK}\nThen tell me the result.",
        context="Hogan only.")
    post = c.posted[0]
    assert post["message"] == "\U0001F64B @dembaca"
    assert title_of(post) == "Run these on hogan?"
    assert _fields(post)["Context"] == (
        f"They pull and test.\n{_BLOCK}\nThen tell me the result.\n\nHogan only.")


@pytest.mark.asyncio
async def test_a_need_that_opens_with_a_code_block_keeps_it(monkeypatch):
    """RT-6.11 step 1: the title is the first sentence outside a block; the block stays
    in front of the rest."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need=f"{_BLOCK}\nMay I run this on hogan? It takes a minute.")
    post = c.posted[0]
    assert title_of(post) == "May I run this on hogan?"
    assert _fields(post)["Context"] == f"{_BLOCK}\n\nIt takes a minute."


@pytest.mark.asyncio
async def test_a_code_block_in_the_decision_keeps_its_lines(monkeypatch):
    """RT-6.11 step 1: blank lines are folded outside a block only."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need="Install 0.86.1 on hogan?",
                           decision=f"Run on hogan:\n\n\n{_BLOCK}\n\n\nthen restart.")
    assert _fields(c.posted[0])["Decision"] == f"Run on hogan:\n\n{_BLOCK}\n\nthen restart."


@pytest.mark.asyncio
async def test_a_code_span_at_a_line_start_opens_no_block(monkeypatch):
    """RT-6.11 step 1: a backtick fence's info string holds no backtick (CommonMark)."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need="```uv run pytest``` on hogan? It takes a minute.")
    assert title_of(c.posted[0]) == "```uv run pytest``` on hogan?"
    assert _fields(c.posted[0])["Context"] == "It takes a minute."


@pytest.mark.asyncio
async def test_a_need_of_nothing_but_code_titles_its_first_line(monkeypatch):
    """RT-6.11 step 1: the block's first line is the title, the whole block the context."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need="```bash\nuv run pytest -q\nuv run mypy\n```")
    assert title_of(c.posted[0]) == "uv run pytest -q"
    assert _fields(c.posted[0])["Context"] == "```bash\nuv run pytest -q\nuv run mypy\n```"


@pytest.mark.asyncio
async def test_an_unclosed_block_in_need_is_closed_before_the_context(monkeypatch):
    """RT-6.11 step 1: the context after need's open block is not code."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need="Run this on hogan?\n```bash\nuv run pytest -q",
                           context="Hogan only.")
    assert title_of(c.posted[0]) == "Run this on hogan?"
    assert _fields(c.posted[0])["Context"] == "```bash\nuv run pytest -q\n```\n\nHogan only."


@pytest.mark.asyncio
async def test_one_open_ask_per_human_at_a_time(monkeypatch):
    """RT-6.11 step 2: several questions at once are asked one after the other."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    first = json.loads(await server.ask_human(need="Merge #61?"))
    second = json.loads(await server.ask_human(need="Archive #60?"))
    assert len(c.posted) == 1 and second["posted"] is False
    assert second["queued"] is True and second["position"] == 1 and second["behind"] == first["ask"]
    c.post_id = "o" * 26
    other = json.loads(await server.ask_human(need="Hand on hogan?", human="kollegin"))
    assert other["ask"] and len(c.posted) == 2  # another human: own queue
    await server.resolve_ask(first["ask"])
    assert len(c.posted) == 3 and title_of(c.posted[2]) == "Archive #60?"


@pytest.mark.asyncio
async def test_one_question_per_ask(monkeypatch):
    """RT-6.11 step 1: a list of questions in one ask is refused, so the human
    answers them one after the other."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(
        need="Three open points",
        context="1. Merge #62 now? 2. Keep VM 399? 3. Who reviews #63?"))
    assert out["posted"] is False and "one question per ask" in out["hint"]
    assert c.posted == []
    await server.ask_human(need="Merge #62 now?", context="Review passed; CI is green.")
    assert len(c.posted) == 1


def test_only_a_question_mark_that_ends_a_sentence_counts():
    """RT-6.11 step 1: two real questions still count two; a quoted example,
    a URL's query string and a code span hold no question of the ask's own."""
    q = server._questions
    assert q("Merge #62 now? Keep VM 399?") == 2
    assert q("1. Merge #62 now? 2. Keep VM 399? 3. Who reviews #63?") == 3
    assert q('The link reads "\U0001F64B Merge PR #1?" now. Keep it?') == 1
    assert q("„Merge PR #1?“ und «Deploy?» stehen dort. Passt das?") == 1
    assert q("Isn't the headline 'Merge PR #1?' too short? Don't you think so") == 1
    assert q("The log is at https://ci.example/run?id=7&x=y. Rerun it?") == 1
    assert q("CI failed at https://ci.example/run?id=7? Rerun it?") == 2  # its own ? ends a sentence
    assert q("`git log --format=%s?` shows it. Push now?") == 1
    assert q("```\nwhy?\n```\nRun it?") == 1
    assert q("(Merge now?) Or wait?") == 2


@pytest.mark.asyncio
async def test_a_quoted_question_is_no_second_question(monkeypatch):
    """RT-6.11 step 1: an ask whose context quotes an example headline, a link
    with a query string or a code span with "?" is posted."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(
        need="Shorten the ask link line?",
        context='It reads "\U0001F64B Merge PR #1?" now (https://mm.example/pl/x?a=b, `ask?`).'))
    assert out["ask"] and len(c.posted) == 1


@pytest.mark.asyncio
async def test_an_answer_more_than_24_hours_after_the_ask_comes_expired(monkeypatch):
    """RT-6.11 step 5: a yes approves only within 24 h of the ask; a later
    reaction or reply reaches the agent marked expired, a timely one does not."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    inbox = _inbox(c)
    monkeypatch.setattr(server, "_get_inbox", lambda: inbox)
    now, fresh = time.time(), "f" * 26
    asks._write(BOT, {ASK: now - asks.APPROVAL_SEC - 60, fresh: now - 60}, set(),
                {ASK: "dembaca", fresh: "kollegin"})
    ms = int(now * 1000)
    await read_frames(inbox, _reaction_event("+1", at=ms))
    await read_frames(inbox, _reaction_event("+1", post_id=fresh, at=ms))
    await inbox._queue.put(ClassifiedEvent(kind="watched_channel", post=post_of({
        "id": "r" * 26, "root_id": ASK, "user_id": HUMAN, "channel_id": "c1",
        "create_at": ms, "message": "yes"})))
    # Someone not trusted approves nothing anyway: no flag on that late post.
    await inbox._queue.put(ClassifiedEvent(kind="watched_channel", post=post_of({
        "id": "s" * 26, "root_id": ASK, "user_id": "o" * 26, "channel_id": "c1",
        "create_at": ms, "message": "looks good"})))
    items = json.loads(await server.wait_for_events(timeout_sec=1))
    got = {(i["kind"], i["post"]["id"]): i.get("expired", False) for i in items}
    assert got == {("reaction", asks.seen_key(ASK, HUMAN, "+1")): True,
                   ("reaction", asks.seen_key(fresh, HUMAN, "+1")): False,
                   ("watched_channel", "r" * 26): True, ("watched_channel", "s" * 26): False}
    late = next(i for i in items if i["kind"] == "reaction" and i["ask"] == ASK)
    assert late["answer"] == "yes" and late["from_trusted_human"] is True  # what was meant
    assert channel.notification(late)["meta"]["expired"] == "true"
    out = json.loads(await server.ask_human(need="Merge #61?"))
    assert out["posted"] is False and "more than 24 h old" in out["hint"]


@pytest.mark.asyncio
async def test_an_ask_from_a_thread_stands_on_its_own_and_is_linked_there(monkeypatch):
    """RT-6.11 step 1/2: with root_id the ask is still a top-level post, its
    thread its own; the given thread gets a link to it without the mention, so
    the human is notified once. A later post in that thread answers nothing."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    task, day = "t" * 26, asks.APPROVAL_SEC
    out = json.loads(await server.ask_human(need="Merge #61?", root_id=task))
    ask, link = c.posted
    assert ask["root_id"] is None and ask["message"] == "\U0001F64B @dembaca"
    assert title_of(ask) == "Merge #61?"
    # A pointer, not an ask (RT-6.19): its own kind keeps it out of the open asks.
    # Humans read it as the ask's headline, linked (RT-6.15 step 2): asks-<uid>.env keeps it.
    assert link == {"message": f"🙋 ask {ASK}", "channel_id": None, "root_id": task,
                    "props": {"a2a": {"v": a2a.V, "kind": a2a.ASK_LINK}}}
    assert asks.titles(BOT) == {ASK: "Merge #61?"}
    assert out["ask"] == ASK and out["linked_in"] == task
    assert asks.expired(BOT, ASK, time.time() + day, thread=True)
    assert not asks.expired(BOT, task, time.time() + day, thread=True)  # no ask lives there
    assert asks.open_to(BOT, "dembaca") == [ASK]


@pytest.mark.asyncio
async def test_a_root_outside_the_home_keeps_the_ask_and_reports_the_link(monkeypatch):
    """#429 point 1: a root the port refuses (a NATS post of another channel) must not turn a
    posted ask into an error: the ask stands, only the link is skipped and said so."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    real_post = c.post

    async def post(message, **kw):
        if kw.get("root_id"):
            raise NatsPortError("a reply's root is a post of ~other, not of ~home: nothing sent")
        return await real_post(message, **kw)

    monkeypatch.setattr(c, "post", post)
    task = "t" * 26
    out = json.loads(await server.ask_human(need="Merge #61?", root_id=task))
    assert out["ask"] == ASK  # the ask is out; no `posted` field on a posted ask
    assert "nothing sent" in out["link_refused"]  # the link alone
    assert out["hint"] == ("the ask is posted top-level; the link into "
                           f"{task} was skipped: a reply's root is a post of ~other, not of "
                           "~home: nothing sent")  # #441's review: the error's own reason
    assert len(c.posted) == 1  # the ask alone: no link went out
    assert asks.open_to(BOT, "dembaca") == [ASK]


@pytest.mark.asyncio
async def test_a_reply_in_a_thread_with_several_asks(monkeypatch):
    """RT-6.11 step 5: in a thread that holds several asks (recorded before
    0.56.0), a reply counts as late only when every ask of this bot in it is."""
    task, fresh, day = "t" * 26, "f" * 26, asks.APPROVAL_SEC
    asks.add(BOT, ASK, "dembaca", task)
    assert not asks.expired(BOT, task, thread=True)
    assert asks.expired(BOT, task, time.time() + day, thread=True)
    assert not asks.expired(BOT, task, time.time() + day)  # no ask by that id
    asks.add(BOT, fresh, "kollegin", task)
    assert not asks.expired(BOT, task, time.time() + day - 30, thread=True)
    assert asks.open_to(BOT, "dembaca") == [ASK] and asks.open_to(BOT, "kollegin") == [fresh]


def test_asks_written_before_the_thread_was_recorded_still_read():
    asks._path(BOT).parent.mkdir(parents=True, exist_ok=True)
    asks._path(BOT).write_text(f"ASK={ASK} {int(time.time())} dembaca\n")
    assert asks.open_to(BOT, "dembaca") == [ASK] and not asks.expired(BOT, ASK)


class _AskedClient(_NamingClient):
    """Remembers which names it was asked about."""

    asked: set = set()

    async def humans_among(self, names):
        self.asked = set(names)
        return await super().humans_among(names)


@pytest.mark.asyncio
async def test_agents_stay_mentioned_with_any_registrar_prefix(monkeypatch):
    """RT-6.11, arc42 §7.1: with prefix bot- a bot-… agent keeps its mention,
    being no person by the lookup; a human's name still turns plain."""
    monkeypatch.setenv("MM_AGENT_PREFIX", "bot-")
    c = _AskedClient()
    out, humans = await server._unmention(c, "@bot-mac-1 please review, @dembaca FYI")
    assert out == "@bot-mac-1 please review, dembaca FYI" and humans == ["dembaca"]
    assert {"bot-mac-1", "dembaca"} <= c.asked


def _answers():
    """The `answer` events the stats hold (RT-6.9)."""
    from choirbus import stats
    f = stats._path()
    lines = f.read_text().splitlines() if f and f.exists() else []
    return [json.loads(x) for x in lines if '"k": "answer"' in x]


@pytest.fixture
def stats_state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("CB_MM_BOT_USER_ID", BOT)
    monkeypatch.delenv("CB_MM_STATS_CHANNEL", raising=False)


@pytest.mark.asyncio
async def test_the_wait_for_an_ask_ends_at_the_first_trusted_answer(monkeypatch, stats_state):
    """RT-6.9: the wait is the answer's server time minus the ask's; only the
    first answer by a trusted human counts, whichever way it comes: a remark
    emoji, an untrusted human, a second reaction, a reply, or a restarted server
    changes nothing; an expired answer counts with its full wait."""
    from choirbus import stats
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    inbox = _inbox(c)
    monkeypatch.setattr(server, "_get_inbox", lambda: inbox)
    await server.ask_human(need="Merge #62 now?", context="CI is green.")
    asked = asks._read(BOT)[0][ASK]
    later = int((asked + 90) * 1000)
    await read_frames(inbox, _reaction_event("eyes", at=later))          # a remark
    await read_frames(inbox, _reaction_event("+1", user="o" * 26, at=later))  # not trusted
    await read_frames(inbox, _reaction_event("+1", at=later))
    await read_frames(inbox, _reaction_event("-1", at=later + 60_000))   # second answer
    await inbox._queue.put(ClassifiedEvent(kind="watched_channel", post=post_of({
        "id": "r" * 26, "root_id": ASK, "user_id": HUMAN, "channel_id": "c1",
        "create_at": later + 120_000, "message": "yes, as said"})))
    assert len(json.loads(await server.wait_for_events(timeout_sec=1))) == 5
    assert [(a["id"], a["wait"]) for a in _answers()] == [(ASK, 90)]
    # The file remembers: a server that starts afresh counts the ask no more.
    assert asks.answered(BOT, ASK, asked + 500) is None
    s = stats.summary("0.36.0")
    assert (s["asks"], s["asks_answered"], s["ask_wait_sec"], s["asks_open"]) == (1, 1, 90, 0)


def test_an_answer_in_the_thread_counts_for_an_ask_in_a_thread_and_a_late_one_too(stats_state):
    """RT-6.9: the same matching as expired (RT-6.11); a permission prompt is no ask."""
    task, prompt = "t" * 26, "p" * 26
    asks.add(BOT, ASK, "dembaca", task)
    asks.add(BOT, prompt)                               # a relayed permission prompt (RT-6.13)
    day = asks.APPROVAL_SEC
    assert asks.answered(BOT, prompt) is None
    assert asks.answered(BOT, "z" * 26) is None
    pid, wait = asks.answered(BOT, task, time.time() + day + 60, thread=True)
    assert pid == ASK and day + 59 <= wait <= day + 61  # late: still an answer
    assert asks.answered(BOT, task, time.time(), thread=True) is None
    assert asks.is_open(BOT, ASK) and asks.open_to(BOT, "dembaca") == [ASK]


def test_old_ask_lines_still_parse_and_the_marker_goes_with_the_ask(stats_state):
    asks._path(BOT).parent.mkdir(parents=True, exist_ok=True)
    asks._path(BOT).write_text(f"ASK={ASK} {int(time.time()) - 30}\nASK={'f' * 26} {int(time.time())} kollegin\n")
    assert asks.answered(BOT, ASK) is None              # no human in the line: no ask_human ask
    assert asks.answered(BOT, "f" * 26)[0] == "f" * 26
    assert f"ANSWERED={'f' * 26}" in asks._path(BOT).read_text()
    asks.resolve(BOT, "f" * 26)
    assert "ANSWERED" not in asks._path(BOT).read_text()


class _Refuse(_Client):
    async def direct_channel_with_bot(self, name):
        raise AssertionError("refused before any lookup")


@pytest.mark.asyncio
@pytest.mark.parametrize("call,kinds", [
    (lambda: server.reply_in_thread(ASK, "PR #85 · x", kind="PR"), True),
    (lambda: server.post_message("on it", kind="PR"), True),
    (lambda: server.reply_in_thread(ASK, "DONE · x", kind="ACK"), True),
    (lambda: server.post_message("DONE · x", kind="ACK"), True),
    (lambda: server.reply_in_thread(ASK, "x", to="agent-other"), False),
    (lambda: server.announce("p", "t", "m", role="boss"), False),
    (lambda: server.coordinator("bogus"), False),
])
async def test_refused_input_is_a_result_and_posts_nothing(monkeypatch, call, kinds):
    """RT-6.14 step 2: a refusal is the tool's result with the reason, not an error."""
    c = _Refuse()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await call())
    assert out["posted"] is False and out["refused"]
    assert ("kinds" in out) is kinds
    if kinds:
        assert out["kinds"] == list(server.a2a.WORDS) and "PR" not in out["kinds"]
    assert c.posted == []


@pytest.mark.asyncio
async def test_ask_without_a_human_is_refused_as_a_result(monkeypatch):
    c = _Refuse()
    monkeypatch.setattr(server, "_get_client", lambda: c)

    async def nobody(client):
        return "", set()
    monkeypatch.setattr(server, "_responsible_and_trusted", nobody)
    out = json.loads(await server.ask_human(need="Go?"))
    assert out["posted"] is False and "no human to ask" in out["refused"]
    assert c.posted == []


def test_asks_go_on_the_bus_even_when_asked_in_the_terminal():
    """RT-6.11: a question for a human always goes out as ask_human, also when
    the agent asked in its own terminal or UI: the human may not watch it, the
    bus is where they see what waits. SKILL.md and the instructions say so."""
    from pathlib import Path

    from choirbus import server

    skill = Path(server.__file__).resolve().parents[3] / "skills" / "choirbus" / "SKILL.md"
    assert "even when you also asked in your terminal\nor UI" in skill.read_text()
    assert "even when you also asked in your terminal or UI" in server._instructions()


@pytest.mark.asyncio
async def test_every_alternative_has_its_own_emoji(monkeypatch):
    """RT-6.11 step 1: go / no-go are 👍 / 👎, three or four alternatives the
    keycaps, none given 👍 yes · 👎 no; no emoji stands twice."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.ask_human(need="Which order?", kind="question", answers=["A", "B", "C"])
    answer = {f["title"]: f["value"] for f in c.posted[0]["props"]["attachments"][0]["fields"]}["Answer"]
    assert answer == "1\uFE0F\u20E3 = A · 2\uFE0F\u20E3 = B · 3\uFE0F\u20E3 = C · or reply in this thread"
    assert asks.answer_line([], False) == "\U0001F44D = yes · \U0001F44E = no · or reply in this thread"
    assert asks.answer_line([], True).startswith("\U0001F44D = yes to the decision · \U0001F44E = no")
    assert asks.answer_line(["go", "no-go"], False).startswith("\U0001F44D = go · \U0001F44E = no-go")


@pytest.mark.asyncio
async def test_answers_are_plain_texts_and_the_server_gives_the_emojis(monkeypatch):
    """RT-6.11 step 1: a list of plain texts; an emoji the agent put first is
    stripped (never given twice), a `/` inside a text stays, the cleaned list
    comes back."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(
        need="Siehst du 5h und 7d?", kind="question",
        answers=["\U0001F44D = ja, 5h/7d sind sichtbar", "\U0001F44E nein, keine Limits"]))
    answer = {f["title"]: f["value"] for f in c.posted[0]["props"]["attachments"][0]["fields"]}["Answer"]
    assert answer == "\U0001F44D = ja, 5h/7d sind sichtbar · \U0001F44E = nein, keine Limits · or reply in this thread"
    assert out["answers"] == ["ja, 5h/7d sind sichtbar", "nein, keine Limits"]
    assert asks.answers_of(BOT, ASK) == out["answers"]
    assert asks.clean_answer("2\uFE0F\u20E3: B / C") == "B / C" and asks.clean_answer("\u2705 - go") == "go"
    assert asks.clean_answer("1 thing") == "1 thing"  # a digit alone is no mark
    for mark in ("\U0001F44D\U0001F3FD", "\u2714\uFE0F", "\u2611\uFE0F", "\u2705", "\u274C", "\U0001F44E\U0001F3FF", "4\uFE0F\u20E3"):
        assert asks.clean_answer(f"{mark} = text") == "text"
    assert asks.normalize_answers("go / no-go") == []  # an ask queued before 0.71.15: free text


@pytest.mark.asyncio
async def test_a_list_of_one_or_five_answers_is_refused(monkeypatch):
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    for bad in (["only one"], list("abcde")):
        out = json.loads(await server.ask_human(need="Which?", kind="question", answers=bad))
        assert out["posted"] is False and "two to four" in out["hint"]
    assert not c.posted


@pytest.mark.asyncio
async def test_an_answer_of_nothing_but_a_mark_is_refused_not_dropped(monkeypatch):
    """RT-6.11 step 1: `["👍", "👎"]` is no go / no-go with texts, and must not turn
    into a plain yes / no; `["👍 go", "👎"]` is not a lone answer either."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    for bad in (["\U0001F44D", "\U0001F44E"], ["\U0001F44D go", "\U0001F44E"], ["go", "  "]):
        out = json.loads(await server.ask_human(need="Which?", kind="question", answers=bad))
        assert out["posted"] is False and "empty" in out["hint"]
    assert not c.posted


@pytest.mark.asyncio
async def test_a_reaction_names_its_answer_as_chosen(monkeypatch):
    """RT-6.11: `choice: n` is always answers[n - 1]; 👍 is the first, 👎 the second."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    inbox = _inbox(c)
    monkeypatch.setattr(server, "_get_inbox", lambda: inbox)
    await server.ask_human(need="Which order?", kind="question", answers=["A", "B", "C"])
    await read_frames(inbox, _reaction_event("two"))
    item = json.loads(await server.wait_for_events(timeout_sec=1))[0]
    assert item["choice"] == 2 and item["chosen"] == "B"
    asks.resolve(BOT, ASK)
    c.posted.clear()
    await server.ask_human(need="Merge?", decision="Merge it", answers=["go", "wait"])
    await read_frames(inbox, _reaction_event("-1", at=2))
    item = json.loads(await server.wait_for_events(timeout_sec=1))[0]
    assert item["answer"] == "no" and item["chosen"] == "wait" and "choice" not in item
    asks.resolve(BOT, ASK)
    await server.ask_human(need="Merge again?", decision="Merge it", answers=["go", "wait"])
    await read_frames(inbox, _reaction_event("white_check_mark", at=3))
    assert json.loads(await server.wait_for_events(timeout_sec=1))[0]["chosen"] == "go"
    asks.resolve(BOT, ASK)
    await server.ask_human(need="Merge once more?", decision="Merge it", answers=["go", "wait"])
    await read_frames(inbox, _reaction_event("x", at=4))
    assert json.loads(await server.wait_for_events(timeout_sec=1))[0]["chosen"] == "wait"
    old = "q" * 26
    asks.add(BOT, old)  # an ask from before 0.71.15: no ANSWERS=, so nothing is named
    await read_frames(inbox, _reaction_event("+1", post_id=old, at=5))
    item = json.loads(await server.wait_for_events(timeout_sec=1))[0]
    assert item["answer"] == "yes" and "chosen" not in item


@pytest.mark.asyncio
async def test_an_expired_ask_keeps_no_chosen_word(monkeypatch):
    """RT-6.11: an answer after 24 h approves nothing, so the record names no chosen word."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    inbox = _inbox(c)
    monkeypatch.setattr(server, "_get_inbox", lambda: inbox)
    await server.ask_human(need="Merge?", decision="Merge it", answers=["go", "wait"])
    late = int((time.time() + 25 * 3600) * 1000)
    await read_frames(inbox, _reaction_event("white_check_mark", at=late))
    item = json.loads(await server.wait_for_events(timeout_sec=1))[0]
    assert item["expired"] is True
    assert next(r for r in asks.records(BOT) if r[0] == ASK)[6]["chosen"] == ""


@pytest.mark.asyncio
async def test_an_approval_has_two_alternatives_only(monkeypatch):
    """RT-6.11 step 1: three alternatives naming an action with effect: nothing is posted."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(
        need="Merge PR 12?", decision="Merge PR 12", answers=["1\uFE0F\u20E3 merge", "wait", "close"]))
    assert out["posted"] is False and "go / no-go" in out["hint"] and not c.posted


def test_a_keycap_picks_an_alternative_and_answers_the_ask():
    """RT-6.11: `two` is the second alternative, an answer; a remark emoji is none."""
    assert [asks.choice_of(e) for e in ("one", "four", "+1", "tada")] == [1, 4, None, None]
    assert asks.is_answer("three") and asks.is_answer("-1") and not asks.is_answer("tada")


@pytest.mark.asyncio
@pytest.mark.parametrize("over", ["characters", "bytes"])
async def test_an_ask_too_long_for_its_full_card_is_refused(monkeypatch, over):
    """#667 part 2: an ask's texts together hold at most 16 000 characters (the bridge's
    MaxCard), its full card at most 20 480 bytes (the ASKCARDS message bound): CJK text of
    three bytes a character passes the first and not the second. Refused before anything is
    posted or queued, with a hint to link the details."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    context = "x" * 16_001 if over == "characters" else "字" * 7_000
    out = json.loads(await server.ask_human(need="Go to merge #118?", context=context, answers=["go", "no-go"]))
    assert out["posted"] is False and "link the details" in out["hint"] and c.posted == []
    assert asks.open_asks(BOT) == [] and asks.queued(BOT) == []
    ok = json.loads(await server.ask_human(need="Go to merge #118?", context="x" * 15_000, answers=["go", "no-go"]))
    assert ok["ask"] == ASK  # within both bounds: posted


def test_the_asks_file_keeps_a_part_of_16000_characters_in_utf8() -> None:
    """#667 part 2: CARD_PART_MAX is the full card's bound, and the CARD line is UTF-8 before
    base64 (not \\u escapes), so a long part in CJK stays small; it reads back whole."""
    long = "字" * 16_000
    asks.add(BOT, "n1:home:5", "dembaca", "n1:home:5", title="t", card={"context": long})
    (rec,) = [r for r in asks.records(BOT) if r[0] == "n1:home:5"]
    assert rec[-1]["context"] == long
    line = next(ln for ln in asks._path(BOT).read_text().splitlines() if ln.startswith("CARD=n1:home:5"))
    assert len(line) < 70_000  # escaped it would be some 128 000 characters


@pytest.mark.asyncio
async def test_padding_counts_so_the_file_never_cuts_what_the_card_shows(monkeypatch):
    """Review of #667 part 2: the 16 000 count the texts as written, before spaces collapse, so
    a decision padded with spaces past the bound is refused, never kept cut in the asks file
    (whose card, uncut by its own rule, would then approve less than the chat showed)."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    padded = "Delete branch feat/x" + " " * 16_000 + "and also delete main"
    out = json.loads(await server.ask_human(need="Go?", decision=padded, answers=["go", "no-go"]))
    assert out["posted"] is False and c.posted == []


@pytest.mark.asyncio
async def test_an_answer_over_its_bound_is_refused(monkeypatch):
    """Review of #667 part 2: the card keeps answers by the record's rule (at most 120 each), so
    a longer answer would show cut and be approved so: refused before posting."""
    c = _Client()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.ask_human(need="Which?", kind="question",
                                            answers=["A: keep it " + "x" * 120 + " and drop prod", "B", "C"]))
    assert out["posted"] is False and "over 120 characters" in out["hint"] and c.posted == []
