"""``choirbus join <url> [--fingerprint <hash>|tls-only]``: the person's command at the host's
terminal that sets the join URL (ADR-028 point 4; RT-6.51).

It runs in the person's own shell, outside any sandbox, never through the agent: inside a
corral sandbox it refuses. It checks the URL's form (no fragment: a fingerprint never comes
with the URL), shows the console's address and the home, fetches the console's settings and
compares them with the fingerprint, then logs in itself (joinlogin, ADR-028's amendment of
2026-12-11): the link and the code go to this terminal only, and whoever approves is the
agents' owner; a URL's ``?owner=`` only narrows, a login by anyone else is refused. It takes
its yes from the controlling terminal (``/dev/tty``): never from a pipe, a harness's
permission prompt or a bus answer. It writes the join file (the owner, the login's ``sub`` and
issuer) and, unless the person gives ``--fingerprint tls-only``, the mark "fingerprint
required" to ``~/.config/choirbus/`` (joinfile), outside what the agent can write; under
corral the person grants that directory read-only. It keeps no token: the login's refresh
token is revoked at the end. A running session reads the file at its next start.

Run it from a checkout of the release tag (``uv run --directory mcp choirbus join <url>``)
or from the tag directly (``uvx --from 'git+https://github.com/dembaca/choirbus@v<x.y.z>
#subdirectory=mcp' choirbus join <url>``), not from a plugin tree an agent can write.
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, BinaryIO, TextIO, cast

from . import dnsfp, hostsettings, joinfile, joinlogin, login, login_notice, served

YES = "yes"


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="choirbus",
        description="Choirbus on this host: commands a person runs in their own shell, never an "
                    "agent.")
    sub = ap.add_subparsers(dest="command", required=True)
    join = sub.add_parser(
        "join", help="set the join URL your console's manage page gave you",
        description="Set this host's join URL (ADR-028): the console it follows, the home and "
                    "the agents' owner: whoever approves the login this command starts here. "
                    "Your yes is read from this terminal only.")
    join.add_argument("url", help="https://<console>/join[/<home>][?owner=<username>]")
    join.add_argument("--fingerprint", default="",
                      help="the settings' fingerprint your operator handed you, where they publish "
                           "no TXT record (two, comma-separated, during a change), or tls-only "
                           "if your operator chose TLS only; never one the console or an agent shows")
    return ap


def _fingerprint(text: str) -> str:
    """The --fingerprint value as CB_SETTINGS_FINGERPRINT takes it; Refused otherwise."""
    if not text.strip():
        return ""
    if hostsettings.hand_tls_only(text):
        return hostsettings.TLS_ONLY
    return ",".join(hostsettings.given_fingerprints(text))


def _ask(tty: TextIO, question: str) -> str:
    tty.write(question)
    tty.flush()
    line = tty.readline()
    if not line:
        raise EOFError
    return line.strip()


def _source(url: joinfile.JoinURL, fingerprint: str) -> str:
    """Where the session will take the fingerprint from, in words."""
    if fingerprint == hostsettings.TLS_ONLY:
        return "none: tls-only, by your choice; this host follows the console without a fingerprint"
    if fingerprint:
        return "the one you give here (--fingerprint), which comes before any TXT record"
    try:
        return f"the TXT record {dnsfp.record_name(url.console)}, which your operator publishes"
    except served.Refused:
        return "none: an IP literal has no TXT record, give --fingerprint"


@dataclass(frozen=True)
class World:
    """What the command reaches beyond the terminal; tests hand in their own."""

    console: Any = None                       # the console's transport (served.fetch)
    resolve: dnsfp.Resolve | None = None      # the TXT lookup
    keycloak: Any = None                      # Keycloak's transport (joinlogin.client)
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.monotonic
    browser: Callable[[str], bool] = login_notice.open_browser


def _shown(url: joinfile.JoinURL, fingerprint: str) -> str:
    return (f"Console:     {served.shown(url.console)}\n"
            f"Settings:    {served.shown(served.settings_url(url.console))}\n"
            f"Home:        {url.home or 'none given: the console default home'}\n"
            f"Fingerprint: {_source(url, fingerprint)}\n\n"
            "Your agents here take their login, NATS address and record keys from this console.\n"
            "The owner is the person who approves the login below. Only their login is kept.\n")


def _login(url: joinfile.JoinURL, fingerprint: str, tty: TextIO, world: World,
           http: Any) -> tuple[joinlogin.TerminalLogin, joinlogin.Who]:
    """The console's checked settings, then the join's own login (ADR-028's amendment of
    2026-12-11). served.Refused or login.LoginError, with the reason."""
    answer = hostsettings.checked(url.console, fingerprint, os.environ, transport=world.console,
                                  resolve=world.resolve)
    flow = joinlogin.TerminalLogin(joinlogin.settings_of(answer.settings), tty, http,
                                   sleep=world.sleep, now=world.now, browser=world.browser)
    try:
        return flow, flow.run()
    except BaseException:
        flow.revoke()
        raise


def _owner(url: joinfile.JoinURL, who: joinlogin.Who) -> str:
    """The approver as the owner; served.Refused when the URL names another person."""
    owner = joinfile.owner_name(who.owner)
    if url.owner and url.owner.casefold() != owner.casefold():
        raise served.Refused(f"this URL is for {url.owner}, but {owner} approved the login: "
                             "nothing written. Log in as the person the URL names, or use a URL "
                             "from your own Homes page")
    return owner


def _write(url: joinfile.JoinURL, fingerprint: str, who: joinlogin.Who, owner: str,
           out: TextIO) -> int:
    mark = fingerprint != hostsettings.TLS_ONLY
    try:
        path = joinfile.write(joinfile.record(url, owner, fingerprint, who.sub, who.issuer), mark=mark)
    except OSError as exc:
        written = " (the mark was written)" if mark and joinfile.mark_path().exists() else ""
        out.write(f"choirbus join: the join file was not written ({exc.strerror or exc}){written}\n")
        return 1
    out.write(f"Written: {path}" + (f" and {joinfile.MARK}" if mark else "") + "\n"
              "Under corral, grant the directory read-only in ~/.config/corral/config.yml:\n"
              "  providers:\n    paths:\n      ro:\n        - ~/.config/choirbus\n"
              "A session reads it at its next start; bus_info's settings.join shows it.\n")
    return 0


def _confirmed(url: joinfile.JoinURL, owner: str, tty: TextIO) -> bool:
    tty.write(f"\nLogged in as {owner} · console {served.shown(url.console)} · home "
              f"{url.home or 'the console default home'}\nJoin URL: {served.shown(url.url)}\n")
    return _ask(tty, f"Write this, with {owner} as the owner, to {joinfile.file_path()}? "
                     f"Type {YES}: ") == YES


def run(argv: Sequence[str] | None, tty: TextIO, out: TextIO, world: World | None = None) -> int:
    args = parser().parse_args(argv)
    world = world or World()
    if os.environ.get("CORRAL_SANDBOX", "").strip():
        out.write("choirbus join: run it in your own shell on the host, never inside the sandbox "
                  "(ADR-028 point 4)\n")
        return 2
    try:
        url = joinfile.parse_url(args.url)
        fingerprint = _fingerprint(args.fingerprint)
    except served.Refused as exc:
        out.write(f"choirbus join: {exc}\n")
        return 2
    tty.write(_shown(url, fingerprint))
    with joinlogin.client(world.keycloak) as http:
        try:
            flow, who = _login(url, fingerprint, tty, world, http)
        except (served.Refused, login.LoginError) as exc:
            out.write(f"choirbus join: {exc}; nothing written\n")
            return 1
        try:
            owner = _owner(url, who)
            if not _confirmed(url, owner, tty):
                out.write("choirbus join: not confirmed; nothing written\n")
                return 1
            return _write(url, fingerprint, who, owner, out)
        except served.Refused as exc:
            out.write(f"choirbus join: {exc}\n")
            return 1
        except EOFError:
            out.write("choirbus join: no answer from the terminal; nothing written\n")
            return 2
        finally:
            out.write("The join's login is revoked: a session asks for one more approval at its "
                      "first start, checked against the owner.\n" if flow.revoke() else
                      "The join's login could not be revoked in Keycloak; it is kept nowhere "
                      "here.\n")


def terminal(path: str = "/dev/tty") -> TextIO:
    """The controlling terminal, to read and write: one descriptor read, a duplicate written,
    each unbuffered beneath one text layer. Not ``open(path, "r+")``: that is a
    BufferedRandom, which needs a file it can seek, and a terminal on Linux is none, so the
    command refused on every Linux host (found walking the join path, #634)."""
    fd = os.open(path, os.O_RDWR)
    try:
        reader = io.FileIO(fd, "r")
    except OSError:
        os.close(fd)
        raise
    try:
        writer = io.FileIO(os.dup(fd), "w")
    except OSError:
        reader.close()
        raise
    pair = cast(BinaryIO, io.BufferedRWPair(reader, writer))  # typeshed wants a name on the buffer
    return io.TextIOWrapper(pair, encoding="utf-8", line_buffering=True)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        tty = terminal()
    except OSError:
        print("choirbus: it needs your terminal (/dev/tty): its yes is never read from a pipe, "
              "a harness or the bus", file=sys.stderr)
        return 2
    with tty:
        return run(argv, tty, sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
