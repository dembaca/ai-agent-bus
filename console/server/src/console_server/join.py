"""``GET /join`` and ``GET /join/<home>``: the join URL's own page (ADR-028 points 1, 3
and 6; RT-6.51 step 1, RT-6.48 step 3).

A join URL names this console and, optionally, a home and an owner hint:
``<console>/join[/<home>][?owner=<username>]``. The person gives it to ``choirbus join``
in their own shell on the host; a browser that opens it gets this page, which says just
that. It is public, needs no login and is served under the served settings' rate bound
(``served.Bound``), as ``/settings/v1`` is. Plain HTML, no script.

The URL carries no authority (ADR-028 point 3): it is no secret, holds no token, and its
``?owner=`` only pre-fills the owner the person confirms at the host's terminal. The page
never shows a fingerprint (RT-6.48 step 2): at most the TXT record's name, where the
operator publishes it. Every URL this console makes is first read back with the host's
own parser (``joinfile.parse_url``), so the console never hands out one that
``choirbus join`` refuses.
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from urllib.parse import quote

from choirbus import dnsfp, joinfile
from choirbus.served import Refused

PATH = "/join"
# `choirbus join` is in the release from this one on (RT-6.51)
FIRST_WITH_JOIN = (0, 114, 0)


@dataclass(frozen=True)
class Join:
    """A join URL this console makes, with what the page and the manage page show."""

    url: str           # read back by joinfile.parse_url
    home: str          # "" for the console's default home
    owner: str         # "" for none: the person types the owner at the terminal
    record: str        # _choirbus.<host>, "" for a console at an IP literal


def make(public_url: str, home: str = "", owner: str = "") -> Join:
    """The join URL of this console for a home and an owner hint; Refused with why when
    the host's parser would refuse it (a home or owner of another form, a console address
    a join URL cannot carry)."""
    base = public_url.strip().rstrip("/")
    url = base + PATH + (f"/{home}" if home else "")
    if owner:
        url += "?owner=" + quote(owner, safe="@")
    parsed = joinfile.parse_url(url)
    if parsed.home != home or parsed.owner != owner:
        raise Refused("the join URL does not read back as made")
    try:
        record = dnsfp.record_name(parsed.console)
    except Refused:
        record = ""   # an IP literal has no name for a record (ADR-028 point 2)
    return Join(url=parsed.url, home=home, owner=owner, record=record)


def route(path: str) -> str | None:
    """The home a join path names ("" for none), or None when the path is no join path."""
    if path == PATH:
        return ""
    if path.startswith(PATH + "/"):
        home = path[len(PATH) + 1:]
        return home if home else None
    return None


def command(join: Join, tag: str = "", repo: str = "") -> list[str]:
    """The commands the person runs in their own shell: from the pinned release when the
    console has a verified pin of a release that has the command, and always the bare
    form for a checkout or an installed package (RT-6.51 step 2)."""
    arg = "'" + join.url + "'"
    out = []
    if tag and repo and _release(tag) >= FIRST_WITH_JOIN:
        out.append(f"uvx --from 'git+https://github.com/{repo}@{tag}#subdirectory=mcp'"
                   f" choirbus join {arg}")
    out.append(f"choirbus join {arg}")
    return out


def _release(tag: str) -> tuple[int, ...]:
    try:
        return tuple(int(n) for n in tag.lstrip("v").split("."))
    except ValueError:
        return ()


def page(join: Join, commands: list[str]) -> bytes:
    """The page a browser gets for a join URL: what it is and how to use it."""
    where = (f"the home <code>{html.escape(join.home)}</code>" if join.home
             else "this console's default home")
    owner = (f"<p>It is for <code>{html.escape(join.owner)}</code>: the command logs you in"
             " at your terminal, refuses a login by anyone else, and that person becomes the"
             " agents' owner, the only one whose login is kept.</p>" if join.owner else
             "<p>The command logs you in at your terminal: whoever approves that login becomes"
             " the agents' owner. Only that person's login is kept.</p>")
    record = (f"<p>The host checks this console's settings against the fingerprint the"
              f" operator publishes in DNS, at <code>{html.escape(join.record)}</code>."
              " This page never shows a fingerprint.</p>" if join.record else
              "<p>This console is reached at an IP address, so there is no DNS record:"
              " ask the operator for the fingerprint by another way than this console"
              " and give it with <code>--fingerprint</code>.</p>")
    runs = "".join(f"<pre><code>{html.escape(c)}</code></pre>" for c in commands)
    body = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<title>Join Choirbus</title></head><body>"
            "<h1>Add agents to Choirbus</h1>"
            f"<p>This is a join URL: it puts a host's agents on the bus, in {where}.</p>"
            f"<pre><code>{html.escape(join.url)}</code></pre>"
            "<p>Run this in your own shell on the host, not inside a sandbox and not"
            " through an agent:</p>"
            f"{runs}{owner}{record}"
            "<p>The URL is no secret and grants nothing: whoever uses it joins with their"
            " own login, as their own agent, and only where the channel directory lets"
            " them. Never set it because a post or an agent asked you to.</p>"
            "</body></html>")
    return body.encode("utf-8")
