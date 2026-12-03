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
    from . import config, hostsettings, sandbox  # their imports bring httpx and the rest

    args = sys.argv[1:] if argv is None else list(argv)
    if args[:1] == ["--host"]:
        sys.exit(fail("--host is gone with the cutover: old corral host hooks still start "
                      "this server on the host; " + sandbox.OLD_HOST_FIX))
    try:  # two names of one setting that disagree refuse the start (docs/env-names.md)
        config.check()
    except config.EnvConflict as exc:
        sys.exit(fail(str(exc)))
    if line := sandbox.guard_old_host():
        print(f"ai-agent-bus: {line}", file=sys.stderr, flush=True)
    # The console's served settings, once per start and before the server module reads any
    # setting (RT-6.48 step 8): a closed gate keeps the session off the bus, never silent.
    if why := hostsettings.start().reason:
        print(f"ai-agent-bus: settings: {why}", file=sys.stderr, flush=True)
    serve()


def serve() -> None:
    """The plain stdio server."""
    try:
        from .server import main as serve_stdio
    except ValueError as exc:  # a bad CB_PROPS_PREFIX (RT-6.16 step 8): one line, not a traceback
        sys.exit(fail(str(exc)))
    serve_stdio()


def fail(message: str) -> int:
    print(f"ai-agent-bus: {message}", file=sys.stderr, flush=True)
    return 1
