"""The plugin's MCP entry point: the console script and ``python -m``.

Every harness starts the bus here, with and without corral: the plain stdio
server (server.py), which holds the NATS login itself (RT-6.34). The host
process and the relay of the keyless corral session are gone with the cutover
(plan B piece 14d); what the old host hooks still put into the environment
earns one line and is not used (sandbox.guard_old_host, RT-6.18 step 15).
"""

from __future__ import annotations

import sys

# The standard library only, imported and run before every other module of the package:
# a dependency the package's pins did not bring never runs a line first (RT-6.20 step 1).
from . import pins


def main(argv: list[str] | None = None) -> None:
    """The plain stdio server; ``--host`` (the old preStart's host process) is refused."""
    # Installed from a harness's package: the dependencies at this commit's lock, or no
    # start (RT-6.20 and RT-6.27 step 1; a checkout's `uv run --locked` holds them already).
    if why := pins.check():
        sys.exit(fail(why))
    from . import bushost, config, hostjoin, hostsettings, sandbox  # their imports bring httpx and the rest

    args = sys.argv[1:] if argv is None else list(argv)
    if args[:1] == ["--host"]:
        sys.exit(fail("--host is gone with the cutover: old corral host hooks still start "
                      "this server on the host; " + sandbox.OLD_HOST_FIX))
    try:  # two names of one setting that disagree refuse the start (docs/env-names.md)
        config.check()
    except config.EnvConflict as exc:
        sys.exit(fail(str(exc)))
    if line := sandbox.guard_old_host():
        print(f"choirbus: {line}", file=sys.stderr, flush=True)
    try:  # CB_HOST is a bare host name or the start is refused (RT-6.49 step 1)
        bushost.start()
    except bushost.Refused as exc:
        sys.exit(fail(str(exc)))
    # The console's served settings, once per start and before the server module reads any
    # setting (RT-6.48 step 8): a closed gate keeps the session off the bus, never silent.
    # The join URL and its owner (RT-6.51): from the person's join file, else CB_JOIN_URL;
    # before the console's settings, which follow the console it names.
    joined = hostjoin.start()
    for line in (*joined.notices, *([joined.unreadable] if joined.unreadable else [])):
        print(f"choirbus: join: {line}", file=sys.stderr, flush=True)
    settings = hostsettings.start()
    if settings.reason:
        print(f"choirbus: settings: {settings.reason}", file=sys.stderr, flush=True)
    for line in settings.notices:  # tls-only, a hand-set fingerprint beside a record (ADR-028)
        print(f"choirbus: settings: {line}", file=sys.stderr, flush=True)
    # Then CB_HOST fills the bus's addresses still unset: hand, console, host (RT-6.49 step 2).
    bushost.fill(console=hostsettings.console_source(), served=hostsettings.served_source())
    serve()


def serve() -> None:
    """The plain stdio server."""
    try:
        from .server import main as serve_stdio
    except ValueError as exc:  # a bad CB_PROPS_PREFIX (RT-6.16 step 8): one line, not a traceback
        sys.exit(fail(str(exc)))
    serve_stdio()


def fail(message: str) -> int:
    print(f"choirbus: {message}", file=sys.stderr, flush=True)
    return 1
