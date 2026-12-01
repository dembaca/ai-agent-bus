"""Whether this process runs inside a corral sandbox, why nothing
self-registers there (RT-6.18), and the guard against the old host side.
client.py re-exports the first two."""

from __future__ import annotations

import os
from collections.abc import MutableMapping

from . import config
from .config import env

# RT-6.18, RT-6.10: what marks a sandbox corral set up. A bot registered from
# inside would put a token into the sandbox; a session there holds none (it runs
# over NATS, with the login the server holds itself, RT-6.34). CORRAL_SANDBOX is
# corral's own; the other two are what the host hooks of a release before the
# cutover still set. Not CORRAL_SESSION_ID: corral's host hooks have it as well.
# Defense in depth only: an agent that clears them gets past it; the real
# boundary is a sandbox that cannot read the registration secret. Read
# through config.env, which still takes the old MM_ name of each: values the
# bus writes for itself (config.INTERNAL), no setting a person could lose.
SANDBOX_MARKERS = ("CORRAL_SANDBOX", "CB_BUS_MCP_ENDPOINT", "CB_BUS_ENDPOINT")


def corral_sandbox() -> str:
    """The first marker of a corral sandbox that is set; '' outside one."""
    return next((m for m in SANDBOX_MARKERS if env(m).strip()), "")


def sandbox_refusal(marker: str) -> str:
    """Why nothing self-registers inside a corral sandbox (RT-6.18)."""
    return (f"self-registration refused: this runs inside a corral sandbox ({marker} is set), "
            "where no bot is registered from inside: this session needs one, or is not decided "
            "yet (RT-6.18). Tell your human.")


# The cutover (plan B piece 14d, RT-6.18 step 15): corral's host hooks of an older release
# still set these in the sandbox. The relay's endpoint and the host's "bus off" reason
# always; a bot token only inside a sandbox (outside one it is a bot made by hand, README).
OLD_HOST_ENV = ("CB_BUS_MCP_ENDPOINT", "CB_BUS_UNAVAILABLE")
OLD_HOST_FIX = ("remove the mm-bus entries under preStart and postEnd in "
                "~/.config/corral/config.yml (adapters/corral.md)")
OLD_HOST_LINE = ("old corral host hooks are still active ({names} set: the host side of a "
                 "release before the cutover); this server takes neither the relay nor a token "
                 "from them and serves as without corral: " + OLD_HOST_FIX)
# A token alone inside a sandbox may be one handed in by hand, not an old hook's.
TOKEN_LINE = ("a bot token is in this corral sandbox (CB_MM_BOT_TOKEN set: from old corral host "
              "hooks or handed in by hand); this server drops it and serves as without corral: "
              "give the sandbox no token, and if old hooks set it, " + OLD_HOST_FIX)
_old_host = ""


def _set(name: str, environ: MutableMapping[str, str]) -> bool:
    try:
        return bool((config.lookup(name, environ, quiet=True) or "").strip())
    except config.EnvConflict:
        return True  # both names set, and they differ: set all the same


def guard_old_host(environ: MutableMapping[str, str] | None = None) -> str:
    """Called once at the start (entry.py): the one line when the old host side's settings
    are in this environment, else ''. The inherited bot token is dropped from the
    environment, so no part of this server uses it. The relay's endpoint still marks the
    sandbox (SANDBOX_MARKERS) and keeps the old names in it from deprecation warnings
    (config.keyless_sandbox); nothing else reads either setting."""
    global _old_host
    environ = os.environ if environ is None else environ
    names = [n for n in OLD_HOST_ENV if _set(n, environ)]
    # Every sandbox marker (corral_sandbox's), CB_BUS_ENDPOINT too: a token inside is dropped.
    if _set("CB_MM_BOT_TOKEN", environ) and (names or any(_set(m, environ) for m in SANDBOX_MARKERS)):
        names.append("CB_MM_BOT_TOKEN")
        config.drop("CB_MM_BOT_TOKEN", environ)
    _old_host = (TOKEN_LINE if names == ["CB_MM_BOT_TOKEN"]
                 else OLD_HOST_LINE.format(names=", ".join(names)) if names else "")
    return _old_host


def old_host_warning() -> str:
    """The guard's line for bus_info's warnings; '' when it found nothing."""
    return _old_host
