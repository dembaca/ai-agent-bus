"""Ask routing modes (RT-6.25 in docs/arc42/06-runtime-view.md; ADR-005 phases 1, 2).

Two classes of ask. A *question* is content: approach A or B, what first, who
does X. An *approval* is an action with effect. ask_human takes the class the
agent declares (`kind`, default approval) and makes it an approval whenever
its decision, answers or need's questions name an action with effect (FLOOR,
the one list of them; all of need without a decision, `decided`): the floor
decides, never the agent, and unclear stays approval.

Two modes per home. `direct`: every ask goes to its human (RT-6.11).
`coordinator`: a question of an agent that does not hold its home's crown goes
to the home's 👑; approvals, the 👑's own asks and every ask in `direct` go to
the human. Routing is not authority: the 👑's answer is from_agent, never
from_trusted_human, so it approves nothing (ADR-001).

The default is CB_ASK_ROUTE. A trusted human switches a home with a top-level
post there whose first line is `ask-mode coordinator` or `ask-mode direct`
(command). Each server that sees it keeps it in askmode-<uid>.env, 0600:

    MODE=<direct|coordinator>
    SOURCE=post            (a file without it is post)
    POST=<the switching post's id>
    AT=<its create_at, epoch ms>
    HOME=<the home's channel id>
    SET_BY=<the human's name>
    CONFIRMED=1            (once the 👑's server confirmed it)

Without that file for its home a server reads the home's newest READ_POSTS
posts once for the newest switch; nothing there, the default. The 👑's server
acknowledges a switch once in its thread; a holder that took the crown after
the switch does so on the heartbeat.

With the registrar's keys pinned (CB_RECORD_SIGNERS, ADR-005 phase 2, step 8)
only the signed record sets the mode: since 0.115.0 the home's owner sets it in the
console (the Homes page, ADR-029), earlier a human typed `/agent-ask-mode
direct|coordinator` in the home; every server reads
`<registrar>/register/v1/modes/<home>` at its first mode() and then every
REFRESH_SEC on the heartbeat, verifies it (attest.verify_mode) and keeps it
when it is newer (SOURCE=registrar, AT=set_at_ms) and set by one of its
trusted humans. A switching post then changes nothing.

A question to the 👑 that neither it nor a trusted human answered within
CB_ASK_ROUTE_WAIT_MIN minutes (default 15) is asked of the human by the asking
agent's server, once (tick, from the reminders' heartbeat and under their lock,
remind.tick). The post itself is the server's (fallback): it builds an ask card.
Sooner, CB_ACK_WAIT_SEC after it, when the 👑 set no receipt (ADR-007 step 5,
receipt.missing): neither 👀 nor ⏳ from a holder with the marker, or no 👀 from
one that turned silent.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from . import a2a, asks, attest, lease, life, owners, receipt, release, session_file, stats
from . import config
from .model import Mark, Post

if TYPE_CHECKING:
    from .port import ChatPort

log = logging.getLogger(__name__)

QUESTION, APPROVAL = "question", "approval"
CROWN = a2a.symbol(Mark.CROWN)
NO_CROWN = f"no {CROWN} reachable in your home: asked the human at once"
KINDS = (QUESTION, APPROVAL)
DIRECT, COORDINATOR = "direct", "coordinator"
MODES = (DIRECT, COORDINATOR)
ENV = "CB_ASK_ROUTE"
WAIT_ENV = "CB_ASK_ROUTE_WAIT_MIN"
WAIT_MIN = 15
# The server's own event when it asked the human instead of the 👑 (step 6).
KIND = "ask_route"
# The server's own fyi when it posted a queued ask (RT-6.11 step 2).
POSTED = "ask_posted"
# How far back a server looks for the newest switch without a stored one.
READ_POSTS = 200
ENV_SOURCE = "env"

# --- the floor: actions with effect (step 1) -------------------------------------------
# The plural nouns "tags" and "pushes" name things, not actions, and do not lift; every
# other form does. One list, tested in test_ask_route.py. A hit makes an ask an approval whatever
# the agent declared; a word that only looks like one leans to approval too.
# External writes: a forge or tracker changed, or a message sent outside the bus.
# "the open PRs" or "write tests for the PR" name none.
_FORGE_VERBS = (r"(?:(?:re)?open(?:s|ed|ing)?\s+(?:a|an|the|new|up|it)\b|creat\w*"
                r"|fil(?:e|ed|ing)\b|rais\w*|submit\w*|clos(?:e|es|ed|ing)\b|comment\w*"
                r"|post(?:s|ed|ing)?\b|edit\w*|updat\w*|label\w*)")
_FORGE = (r"(?:issues?|PRs?|pull[ -]requests?|merge[ -]requests?|MRs?|tickets?|jira|github"
          r"|gitlab)")
_SEND_VERBS = (r"(?:send\w*|sent|post(?:s|ed|ing)?|writ\w*|repl(?:y|ies|ied)|notif\w*"
               r"|e-?mail\w*|messag\w*)")
_OUTSIDE = (r"(?:slack|teams|e-?mails?|mails?|customers?|upstream|external\w*"
            r"|mailing[ -]lists?)")
FLOOR: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("merge", re.compile(r"\bmerg(?:e|es|ed|ing)\b", re.I)),
    ("deploy", re.compile(r"\b(?:deploy\w*|roll(?:s|ed|ing)?[ -]?out|ausroll\w*)\b", re.I)),
    ("release", re.compile(r"\b(?:releas(?:e|es|ed|ing)|tag(?:ged|ging)?|publish\w*"
                           r"|veröffentlich\w*)\b", re.I)),
    ("install", re.compile(r"\b(?:(?:un|re)?install\w*|installier\w*)\b", re.I)),
    ("delete", re.compile(r"\b(?:delet\w*|remov\w*|destroy\w*|wip(?:e|es|ed|ing)\b|purg\w*"
                          r"|lösch\w*|entfern\w*)|\brm\s+-", re.I)),
    ("push", re.compile(r"\bpush(?:ed|ing)?\b", re.I)),
    ("external write", re.compile(rf"\b{_FORGE_VERBS}[^.?!\n]{{0,40}}?\b{_FORGE}\b", re.I)),
    ("external write", re.compile(rf"\b{_SEND_VERBS}\b[^.?!\n]{{0,40}}?\b{_OUTSIDE}\b", re.I)),
    ("spending", re.compile(r"\b(?:spen[dt]\w*|pa(?:y|ys|ying|id|yment\w*)\b|purchas\w*"
                            r"|buy\w*|bought|subscri\w*|invoic\w*|bezahl\w*|kauf\w*)"
                            r"|[$€£]\s?\d|\d\s?(?:[€$£]|(?:EUR|USD|CHF)\b)", re.I)),
)


def floor(*texts: str) -> str | None:
    """The first action with effect the texts name (FLOOR), None for none."""
    text = " ".join(t for t in texts if t)
    return next((name for name, rx in FLOOR if rx.search(text)), None)


def decided(need: str, decision: str, answers: list[str],
            asked: str = "") -> tuple[str, ...]:
    """What the floor reads (step 1, RT-6.11): what a human's answer picks and
    reacts to. The decision, the answers and `asked`, the need's questions
    (server._asked: its sentences ending in ?, without code, quotes and URLs);
    all of need without a decision, when it is the question itself. Its other
    sentences beside a decision are the situation, like context: they may tell
    what is merged, released or installed."""
    if not decision.strip():
        return (need, " ".join(answers))
    return (decision, asked, " ".join(answers))


def classify(declared: str, *texts: str) -> tuple[str, str | None]:
    """The ask's class and, when the server overrode a declared question, the
    action that did (step 1). A kind other than the two is an approval."""
    kind = (declared or APPROVAL).strip().lower()
    if kind not in KINDS:
        return APPROVAL, None
    if kind == QUESTION and (named := floor(*texts)):
        return APPROVAL, named
    return kind, None


# --- the mode (step 2) -----------------------------------------------------------------

_warned: set[str] = set()


def env_mode() -> str:
    """CB_ASK_ROUTE: direct or coordinator; unset or anything else is direct,
    the latter logged once."""
    raw = config.env(ENV).strip().lower()
    if raw in MODES:
        return raw
    if raw and raw not in _warned:
        _warned.add(raw)
        log.warning("%s=%r is no ask mode (direct, coordinator): direct", ENV, raw)
    return DIRECT


def wait_sec() -> int:
    """How long a question waits for the 👑 before the human is asked
    (CB_ASK_ROUTE_WAIT_MIN, default 15 min, at least 1)."""
    raw = config.env(WAIT_ENV).strip()
    return (max(1, int(raw)) if raw.isdigit() else WAIT_MIN) * 60


_COMMAND = re.compile(r"`?ask-mode\s+(direct|coordinator)`?[.!]?", re.I)


def command(message: str) -> str | None:
    """The mode a post's first line sets: `ask-mode coordinator` or
    `ask-mode direct`, any case, in backticks too; None for anything else."""
    first = (message or "").strip().split("\n", 1)[0].strip()
    m = _COMMAND.fullmatch(first)
    return m[1].lower() if m else None


POST_SOURCE, REGISTRAR = "post", "registrar"
# How often a server reads the registrar's record of its home again (step 8),
# on the reminders' heartbeat; the first mode() of a process reads it at once.
REFRESH_SEC = 120


def _path(uid: str) -> Path | None:
    key = session_file.state_key(uid)
    return session_file.state_dir() / f"askmode-{key}.env" if session_file.key_ok(key) else None


def signed() -> bool:
    """Whether the registrar's keys are pinned (CB_RECORD_SIGNERS): then only
    its signed record sets a home's mode (step 8), else a trusted human's post
    (step 2)."""
    return attest.configured()


def stored(uid: str, home: str, *, source: str | None = None) -> dict[str, str] | None:
    """What is kept for this home: MODE, SOURCE (post or registrar; a file
    without it is post), AT, HOME, POST or SET_BY, CONFIRMED once the 👑's
    server confirmed it; None without one, or with `source` one from another."""
    path = _path(uid)
    try:
        lines = path.read_text().splitlines() if path else []
    except OSError:
        return None
    got = {k: v for k, sep, v in (line.partition("=") for line in lines) if sep}
    if got.get("HOME") != home or got.get("MODE") not in MODES or not got.get("AT", "").isdigit():
        return None
    got.setdefault("SOURCE", POST_SOURCE)
    return got if source is None or got["SOURCE"] == source else None


def _current(uid: str, home: str) -> dict[str, str] | None:
    """The kept mode that counts: the registrar's record with keys pinned,
    else a switching post."""
    return stored(uid, home, source=REGISTRAR if signed() else POST_SOURCE)


def _signer(origin: str) -> str:
    """Who signed a kept record: the bridge when it was read from CB_RECORDS_URL
    (FROM=bridge, plan B gate 6), else the registrar."""
    return "the bridge" if origin == "bridge" else "the registrar"


def _write(uid: str, fields: dict[str, str]) -> bool:
    path = _path(uid)
    if path is None:
        return False
    try:
        session_file.write_private(path, "".join(f"{k}={v}\n" for k, v in fields.items() if v))
    except OSError as exc:
        log.info("ask mode not kept: %s", exc)
        return False
    return True


def _store(uid: str, home: str, post: Post, mode: str, who: str) -> bool:
    """Keep the switch when it is newer than the one kept; whether it was."""
    old = stored(uid, home, source=POST_SOURCE)
    if old is not None and int(old["AT"]) >= post.create_at:
        return False
    if not _write(uid, {"MODE": mode, "SOURCE": POST_SOURCE, "POST": post.id,
                        "AT": str(post.create_at), "HOME": home, "SET_BY": who}):
        return False
    log.info("ask mode %s from post %s", mode, post.id)
    return True


async def _switches(client: ChatPort, post: Post, home: str) -> tuple[str, str] | None:
    """The mode the post switches its home to and the human's name: a
    top-level post in the home, by a trusted human (by the account, as for
    from_trusted_human, RT-6.8), never a webhook's or an agent's, with the
    command; None otherwise."""
    mode = command(post.message)
    if (mode is None or post.channel_id != home or post.root_id or post.type
            or post.from_webhook or post.delete_at or not post.user_id):
        return None
    trusted = await client.trusted_humans()
    if post.user_id not in trusted:
        return None
    if post.user_id in await client.agents({post.user_id}):
        return None
    return mode, trusted[post.user_id]


_ACK = {
    COORDINATOR: (f"ask-mode coordinator, set by {{who}}: the agents here ask the {CROWN} their "
                  "questions first; approvals still go to a human, never to an agent. A "
                  "question unanswered for {wait} min goes to its human."),
    DIRECT: "ask-mode direct, set by {who}: every ask goes to its human again.",
}
# Step 8: the confirmation of a registrar's record names its source.
_SIGNED = "{who} in the console (signed by {signer})"
_HINT = ("With the registrar's keys pinned, the home's owner sets the mode `{mode}` in the console "
         "(the Homes page), signed by {signer}, so this post changes nothing.")


async def _reply_once(client: ChatPort, post_id: str, text: str, uid: str,
                      thread_posts: tuple[Post, ...] | None = None) -> None:
    """The 👑's one reply in a switch's thread; none when the thread has one
    already (another holder, a restart)."""
    posts = (await client.thread(post_id)).posts if thread_posts is None else thread_posts
    if any(p.kind == a2a.ASK_MODE for p in posts):
        return
    text = lease.with_crown(text, uid, here=await lease.crown_here(client, uid, root_id=post_id))
    stats.record("post", chars=len(text), w="other")  # RT-6.9: the 👑's acknowledgement, the server's own
    await client.post(text, root_id=post_id, props=a2a.props(kind=a2a.ASK_MODE))


async def _acknowledge(client: ChatPort, post_id: str, mode: str, uid: str, who: str = "") -> None:
    """The 👑's one reply in the switch's thread (step 2)."""
    posts = (await client.thread(post_id)).posts
    if not who:  # kept before 0.68.0, without SET_BY
        root = next((p for p in posts if p.id == post_id), None)
        if root is not None and root.user_id:
            who = (await client.usernames({root.user_id})).get(root.user_id, "")
    text = _ACK[mode].format(who=who or "a trusted human", wait=wait_sec() // 60)
    await _reply_once(client, post_id, text, uid, posts)


async def _confirm(client: ChatPort, uid: str, home: str) -> None:
    """The 👑's server confirms the kept mode once (steps 2, 8): a switching
    post in its thread, a registrar's record top-level in the home. None when
    one is there already (another holder, a restart); either way it is marked
    CONFIRMED. Also for a switch kept while no server held the crown."""
    got = _current(uid, home)
    if got is None or got.get("CONFIRMED"):
        return
    mode = got["MODE"]
    if got["SOURCE"] == REGISTRAR:
        since = int(got["AT"]) - attest.SKEW_SEC * 1000
        head = f"ask-mode {mode},"
        posts = await client.channel_posts(home, per_page=READ_POSTS)
        if not any(p.kind == a2a.ASK_MODE and not p.root_id and p.create_at >= since
                   and head in p.message for p in posts):
            who = _SIGNED.format(who=got.get("SET_BY") or "a trusted human",
                                  signer=_signer(got.get("FROM", "")))
            text = _ACK[mode].format(who=who, wait=wait_sec() // 60)
            text = lease.with_crown(text, uid, here=await lease.crown_here(client, uid, home))
            stats.record("post", chars=len(text), w="other")  # RT-6.9: the server's own post
            await client.post(text, channel_id=home, props=a2a.props(kind=a2a.ASK_MODE))
    elif got.get("POST"):
        await _acknowledge(client, got["POST"], mode, uid, got.get("SET_BY", ""))
    _write(uid, {**got, "CONFIRMED": "1"})


async def observe(client: ChatPort, post: Post, uid: str) -> bool:
    """A post the inbox sees, live or in its backfill: True when it is a
    switch by a trusted human in the home, which goes to no agent's model.
    Kept when newer than the kept one; the 👑's server acknowledges it then.
    With the registrar's keys pinned it switches nothing: the 👑's server
    answers it once with how the mode is set (step 8). Fails open: False on
    any error, and the post goes on as any post."""
    if command(post.message) is None:
        return False
    try:
        home = await lease.home_id(client)  # crown_held below: this home's crown only (#258)
        found = await _switches(client, post, home)
        if found is None:
            return False
        mode, who = found
        if signed():
            if lease.crown_held(uid):  # the crown of this home only (ADR-002, #258)
                await _reply_once(client, post.id, _HINT.format(mode=mode, signer=release.records_signer()), uid)
            return True
        if _store(uid, home, post, mode, who) and lease.crown_held(uid):
            await _confirm(client, uid, home)
            await lease.header_tick(client, uid)  # RT-6.6 step 7: the header shows it
        return True
    except Exception as exc:  # noqa: BLE001 — fail open
        log.info("ask mode post %s not read: %s", post.id or None, exc)
        return False


# --- the registrar's signed record (step 8, ADR-005 phase 2) ---------------------------

_fetched: dict[str, float] = {}  # home -> when this process last asked the registrar
_noted: set[tuple[str, ...]] = set()  # refused or ignored records, logged once
# home -> why the last read gave no record to go by: not read, refused, or set by someone who
# is not a trusted human here; '' after a read that answered (a record, or none set) (#728)
_unread: dict[str, str] = {}


def _note(key: tuple[str, ...], msg: str, *args: object) -> None:
    if key not in _noted:
        _noted.add(key)
        log.info(msg, *args)


async def refresh(client: ChatPort, uid: str, home: str, now: float | None = None) -> bool:
    """Step 8: read the registrar's record of the home, verify it against the
    pinned keys and keep it when it is newer than the kept one and set by a
    trusted human of this session (by id: authority from trust, ADR-001); the
    👑's server confirms a record it newly kept. Whether it kept one. Never
    raises: what is kept holds, and the next cadence tries again."""
    _fetched[home] = time.time() if now is None else now
    # Where this read goes (plan B gate 6), kept with what it gives: FROM=bridge.
    origin = "bridge" if release.records_configured() else ""
    signer = release.records_signer()
    try:
        token = await client.ask_mode_record(home)
    except Exception as exc:  # noqa: BLE001 — the kept one holds
        log.info("ask mode: %s's record not read: %s", signer, exc)
        _unread[home] = f"{signer}'s record not read ({type(exc).__name__})"  # no text: the model reads it
        return False
    _unread[home] = ""
    if token is None:
        return False  # none set there: the kept one holds (`direct` is the reset)
    try:
        record, why = attest.verify_mode(token, attest.pinned(), channel_id=home)
        if record is None:
            _note((home, why), "ask mode: %s's record for %s refused: %s", signer, home, why)
            _unread[home] = f"{signer}'s record refused: {why}"
            return False
        if record.set_by_id not in await client.trusted_humans():
            _note((home, record.set_by_id, str(record.set_at_ms)),
                  "ask mode %s by %s ignored: not a trusted human of this session", record.mode,
                  record.set_by)
            _unread[home] = (f"{signer}'s record ({record.mode}) was set by {record.set_by}, "
                             "not a trusted human of this session")
            return False
        old = stored(uid, home, source=REGISTRAR)
        if old is not None and int(old["AT"]) >= record.set_at_ms:
            return False
        if not _write(uid, {"MODE": record.mode, "SOURCE": REGISTRAR, "AT": str(record.set_at_ms),
                            "HOME": home, "SET_BY": record.set_by, "SET_BY_ID": record.set_by_id,
                            "FROM": origin}):
            return False
        log.info("ask mode %s from %s, set by %s", record.mode, _signer(origin), record.set_by)
        if lease.crown_held(uid):
            await _confirm(client, uid, home)
        return True
    except Exception as exc:  # noqa: BLE001 — the kept one holds
        log.info("ask mode: %s's record not kept: %s", signer, exc)
        _unread[home] = f"{signer}'s record not kept: {type(exc).__name__}"
        return False


async def _heartbeat(client: ChatPort, uid: str, now: float) -> None:
    """On the reminders' heartbeat: read the registrar's record again every
    REFRESH_SEC (keys pinned), and the 👑's server confirms a kept mode no one
    confirmed yet (one kept while no server held the crown). Never raises."""
    try:
        home = await lease.home_id(client)
        last = _fetched.get(home)
        if signed() and (last is None or now - last >= REFRESH_SEC):
            await refresh(client, uid, home, now)
        if lease.crown_held(uid):
            await _confirm(client, uid, home)
    except Exception as exc:  # noqa: BLE001 — the next heartbeat tries again
        log.info("ask mode: not refreshed: %s", exc)


_looked: set[str] = set()  # homes this process read for a switch


async def _mode(client: ChatPort, uid: str, *, reread: bool = False) -> tuple[str, str, str]:
    try:
        home = await client.work_channel_id()
    except Exception as exc:  # noqa: BLE001 — the default
        log.info("ask mode: no home: %s", exc)
        return env_mode(), ENV_SOURCE, ""
    if signed():  # step 8: the registrar's record only, read once here, then on the heartbeat
        if home not in _fetched:
            await refresh(client, uid, home)
        got = stored(uid, home, source=REGISTRAR)
        return ((got["MODE"], REGISTRAR, got.get("SET_BY", "")) if got
                else (env_mode(), ENV_SOURCE, ""))
    if reread or (stored(uid, home, source=POST_SOURCE) is None and home not in _looked):
        try:
            posts = await client.channel_posts(home, per_page=READ_POSTS)
            _looked.add(home)
            for p in sorted(posts, key=lambda q: q.create_at, reverse=True):
                if (found := await _switches(client, p, home)) is not None:
                    _store(uid, home, p, *found)
                    break
        except Exception as exc:  # noqa: BLE001 — what is kept, else the default
            log.info("ask mode: home not read: %s", exc)
    got = stored(uid, home, source=POST_SOURCE)
    return (got["MODE"], got.get("POST") or ENV_SOURCE, "") if got else (env_mode(), ENV_SOURCE, "")


def known(uid: str, home: str) -> bool:
    """Whether this session knows the home's mode as the signed records say it (#728): always
    without pinned keys; with them, when it keeps a signed record, or its last read answered
    that none is set while this host's CB_ASK_ROUTE is `direct` too (the reset: what the
    records' silence means). Not before the first read, nor after one that was not read, was
    refused or was set by someone not trusted here, nor with nothing set and CB_ASK_ROUTE
    `coordinator` (step 8: that host's own default, not the home's mode): then as 👑 it
    writes no bus part into the header (RT-6.6 step 7)."""
    if not signed() or stored(uid, home, source=REGISTRAR) is not None:
        return True
    return home in _fetched and not _unread.get(home) and env_mode() == DIRECT


def _unknown_why(uid: str, home: str) -> str:
    """Why known() is False, for bus_info; '' when it is True."""
    if known(uid, home):
        return ""
    if home not in _fetched:
        return "the signed record is not read yet"
    return _unread.get(home) or (f"{release.records_signer()} has no mode set for this home; "
                                 f"{ENV}={env_mode()} is this host's own default")


async def mode(client: ChatPort, uid: str, *, reread: bool = False) -> tuple[str, str]:
    """The home's ask mode and its source: "registrar" (keys pinned, step 8),
    the switching post's id, or "env". Keys pinned: the registrar's record
    only, read at the first call and then on the heartbeat. Else, without a
    kept switch, the home is read once (READ_POSTS, newest first); reread
    reads it again (an ask while the inbox saw nothing live). An error leaves
    what is kept, else the default."""
    found, source, _ = await _mode(client, uid, reread=reread)
    return found, source


async def info(client: ChatPort, uid: str) -> dict[str, object]:
    """bus_info's ask_mode: mode, source, set_by for the registrar's record,
    and whether the mode is signed; `from: bridge` when that record was read
    from CB_RECORDS_URL (plan B gate 6; `source` stays "registrar")."""
    found, source, who = await _mode(client, uid)
    kept = None
    home = ""
    try:
        home = await client.work_channel_id()
    except Exception:  # noqa: BLE001 — no home now: no `from`, no `unread`
        home = ""
    if source == REGISTRAR and home:
        kept = stored(uid, home, source=REGISTRAR)
    bridge = kept is not None and kept.get("FROM") == "bridge"
    # #728: keys pinned and no signed record to go by: say why, and that the mode shown is only
    # this host's default, which a 👑 does not write into the header.
    why = _unknown_why(uid, home) if signed() and source != REGISTRAR and home else ""
    return {"mode": found, "source": source, **({"set_by": who} if who else {}),
            "signed": source == REGISTRAR, **({"from": "bridge"} if bridge else {}),
            **({"unread": why, "warning": "the signed ask mode record was not taken; this is the "
                                          "host's default, not the home's mode"} if why else {})}


async def _peer_holder(client: ChatPort, holder: str) -> bool:
    """The 👑 is a peer of this session (ADR-001, owners.peer). A bot that is
    not found, not readable or not bound is none."""
    try:
        bot = (await client.bots_named({holder})).get(holder.lower())
        return bot is not None and await owners.peer(client, bot.id)
    except Exception as exc:  # noqa: BLE001 — unsure: no peer
        log.info("ask route: %s not shown to be a peer: %s", holder, exc)
        return False


async def coordinator(client: ChatPort, username: str) -> tuple[str, str]:
    """The home's 👑 to ask a question (RT-6.25 step 3), as coordinator("who") finds
    it, and why not: a live 👑 among the agents of the home that is a peer of
    this session. ('', note) for none, for the asking agent itself, for a 👑
    that is no peer (foreign, unbound, not readable, owner split off: a
    question never goes to one) or when the roster cannot be read (step 5:
    the human)."""
    try:
        holder = await lease.coordinator_of(client, await client.work_channel_id())
    except Exception as exc:  # noqa: BLE001 — unsure: the human
        log.info("ask route: no roster: %s", exc)
        return "", NO_CROWN
    if not holder or holder.lower() == username.lower():
        return "", NO_CROWN
    if not await _peer_holder(client, holder):
        log.info("ask route: the home's crown holder %s is no peer: the human", holder)
        return "", f"the home's {CROWN} {holder} is not a peer of this session: asked the human at once"
    return holder, ""


# --- no answer in time (step 6) --------------------------------------------------------

# Set by server.py: ask the human instead (the ask card is the server's), close
# the question, tell the agent; returns the new ask's id.
fallback: Callable[[ChatPort, str, str, str], Awaitable[str]] | None = None


async def _answered(client: ChatPort, uid: str, pid: str, coord: str) -> bool:
    """A reply in the question's thread after it by the 👑 or a trusted human,
    or a yes/no reaction by either; or the question gone. The 👑 counts only
    while it is a peer of this session (ADR-001): a crown that moved to a
    foreign agent since the question closes nothing."""
    posts = (await client.thread(pid)).posts
    ask = next((p for p in posts if p.id == pid), None)
    if ask is None or ask.delete_at:
        return True
    reactions = await client.reactions(pid)
    trusted = await client.trusted_humans()
    names = await client.usernames(({p.user_id for p in posts} | {r.user_id for r in reactions})
                                   - {"", uid})

    crown = bool(coord) and await _peer_holder(client, coord)

    def by(user: str) -> bool:
        return user in trusted or (crown and names.get(user, "").lower() == coord.lower())

    if any(asks.is_answer(r.emoji_name) and by(r.user_id) for r in reactions):
        return True
    return any(p.id != pid and p.create_at > ask.create_at and not p.delete_at and by(p.user_id)
               for p in posts)


# Questions whose 👑 receipt was looked at (ADR-007 step 5): whether it was missing.
_receipt_looked: dict[str, bool] = {}


async def _no_receipt(client: ChatPort, pid: str, at: float, coord: str, now: float) -> bool:
    """ADR-007 step 5 (RT-6.25 step 6): CB_ACK_WAIT_SEC after the question, once,
    the 👑's receipts on it: neither 👀 nor ⏳ from a holder that sets them, or
    no 👀 from one that turned silent, and the human is asked now instead of
    after CB_ASK_ROUTE_WAIT_MIN (receipt.missing). A holder without the marker
    (an older plugin) and a read that fails: the long wait, as before."""
    if not coord or at + life.ack_wait_sec() > now:
        return False
    if pid not in _receipt_looked:
        try:
            _receipt_looked[pid] = await receipt.missing(client, pid, coord)
        except Exception as exc:  # noqa: BLE001 — unsure: the long wait
            log.info("question %s: the receipt not read: %s", pid, exc)
            _receipt_looked[pid] = False
        if _receipt_looked[pid]:
            log.info("question %s: no receipt from %s: the human now (ADR-007 step 5)", pid, coord)
    return _receipt_looked[pid]


async def tick(client: ChatPort, uid: str, now: float | None = None) -> float | None:
    """The questions to the 👑 whose wait is over: settled ones are marked,
    the others asked of the human (fallback). Seconds until the next is due,
    None for none. Never raises: a failed one is tried at the next tick.
    First the mode's heartbeat: the registrar's record read again, a kept
    mode confirmed by the 👑's server (steps 2, 8)."""
    now = now or time.time()
    await _heartbeat(client, uid, now)
    wait, nxt = wait_sec(), None
    questions = asks.questions_open(uid)
    for pid in set(_receipt_looked) - {q[0] for q in questions}:
        del _receipt_looked[pid]  # settled or passed on: no longer looked at
    for pid, at, coord, human in questions:
        due = at + wait
        if due > now and not await _no_receipt(client, pid, at, coord, now):
            soon = at + life.ack_wait_sec()
            if coord and pid not in _receipt_looked and soon > now:
                due = soon  # the look for the 👑's receipt comes first
            nxt = due - now if nxt is None else min(nxt, due - now)
            continue
        try:
            if await _answered(client, uid, pid, coord):
                asks.question_settled(uid, pid)
                continue
            if fallback is None or asks.open_to(uid, human):
                continue  # one ask at a time: after the open one is settled
            await fallback(client, pid, human, coord)
        except Exception as exc:  # noqa: BLE001 — the next tick tries again
            log.info("question %s not passed on: %s", pid, exc)
    return nxt
