"""The host's settings as the harness passes them: environment variables,
a plugin manifest's unexpanded ``${VAR}`` read as unset. client.py
re-exports env.

From 0.103.0 the bus's own names carry the ``CB_`` prefix (docs/env-names.md,
issue #169); since 0.106.0 (the removal release) the old names are no longer
read. Every renamed setting is read through this module: the new name; an old
name set without it refuses the start (``EnvRefused``: "<OLD> is no longer read
since 0.106.0; set <NEW> instead"), so a protection is never lost without a
word; two of its names set to different values refuse too (``EnvConflict``),
and an old name beside an equal new one passes with one warning per process
that the old name can go. Refusals name the names, never a value. Empty counts
as set; an unexpanded placeholder counts as unset. A value the bus writes for
itself (INTERNAL) is still read under its old name, without a word: no person
set it. A file the bus wrote is read by ``value``: the last line of either
spelling wins, never a refusal. ``RENAMED`` stays as the list of the refused
old names. A setting renamed later may get a grace release (GRACE: its old name
still read for one release, with a notice, refused from GRACE_UNTIL on); GRACE is empty
now: ``MM_REGISTRAR_KEYS`` became ``CB_RECORD_SIGNERS`` in 0.113.0 (#671) and is refused
since 0.114.0 (REMOVED_SINCE) like every other old name. The registrar's
other names (``MM_REG_*``, ``MM_REGISTER_URL``, ``MM_AGENT_PREFIX``,
``MM_BOT_ATTESTATION``) are not renamed and read as they are.
"""

from __future__ import annotations

import difflib
import logging
import os
import re
from collections.abc import Mapping, MutableMapping

from . import __version__

log = logging.getLogger(__name__)

# The person's join command that needs uv and git: the plugin puts no `choirbus` on the PATH
# (ADR-028, RT-6.51).
JOIN_LINE = f"uvx --from 'git+https://github.com/dembaca/choirbus@v{__version__}#subdirectory=mcp' choirbus join"

_PLACEHOLDER_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")

# New name -> its old names, in the order they are named (docs/env-names.md,
# the tables "The MCP server and the plugin", "Hooks and scripts" and "Keys in
# the session files").
RENAMED: dict[str, tuple[str, ...]] = {
    # The MCP server and the plugin.
    "CB_ACK_WAIT_SEC": ("MM_ACK_WAIT_SEC",),
    "CB_AGENT_KIND": ("MM_AGENT_KIND",),
    "CB_ASK_REMIND_SEC": ("MM_ASK_REMIND_SEC",),
    "CB_ASK_ROUTE": ("MM_ASK_ROUTE",),
    "CB_ASK_ROUTE_WAIT_MIN": ("MM_ASK_ROUTE_WAIT_MIN",),
    "CB_MM_BOT_TOKEN": ("MM_BOT_TOKEN", "MATTERMOST_TOKEN"),
    "CB_MM_BOT_USER_ID": ("MM_BOT_USER_ID",),
    "CB_MM_BOT_USERNAME": ("MM_BOT_USERNAME",),
    "CB_MM_BRIDGE_BOT": ("MM_BRIDGE_BOT",),
    "CB_BUS_ENDPOINT": ("MM_BUS_ENDPOINT",),
    "CB_BUS_KEPT_SID": ("MM_BUS_KEPT_SID",),
    "CB_BUS_KEY": ("MM_BUS_KEY",),
    "CB_BUS_MCP_ENDPOINT": ("MM_BUS_MCP_ENDPOINT",),
    "CB_BUS_UNAVAILABLE": ("MM_BUS_UNAVAILABLE",),
    "CB_MM_CHANNEL": ("MM_CHANNEL",),
    "CB_MM_CHANNEL_ID": ("MM_CHANNEL_ID",),
    "CB_CHANNEL_PUSH": ("MM_CHANNEL_PUSH",),
    "CB_MM_CHAT_URL": ("MM_CHAT_URL", "MATTERMOST_URL"),
    "CB_CROWN_BEAT_SEC": ("MM_CROWN_BEAT_SEC",),
    "CB_CROWN_LEASE_SEC": ("MM_CROWN_LEASE_SEC",),
    "CB_HEARTBEAT_SEC": ("MM_HEARTBEAT_SEC",),
    "CB_LEASE_SEC": ("MM_LEASE_SEC",),
    "CB_LISTEN_COORD_SEC": ("MM_LISTEN_COORD_SEC",),
    "CB_LISTEN_DIGEST_SEC": ("MM_LISTEN_DIGEST_SEC",),
    "CB_LISTEN_SEC": ("MM_LISTEN_SEC",),
    "CB_LOGIN_CLIENT_ID": ("MM_LOGIN_CLIENT_ID",),
    "CB_LOGIN_ISSUER": ("MM_LOGIN_ISSUER",),
    "CB_LOGIN_NKEY": ("MM_LOGIN_NKEY",),
    "CB_NATS_CA_FILE": ("MM_NATS_CA_FILE",),
    "CB_NATS_HOMES": ("MM_NATS_HOMES",),
    "CB_NATS_MEMORY": ("MM_NATS_MEMORY",),
    "CB_NATS_URL": ("MM_NATS_URL",),
    "CB_OWNER": ("MM_OWNER",),
    "CB_MM_OWNER_USER_ID": ("MM_OWNER_USER_ID",),
    "CB_MM_PROJECT_CHANNEL": ("MM_PROJECT_CHANNEL",),
    "CB_MM_PROJECT_CHANNEL_ID": ("MM_PROJECT_CHANNEL_ID",),
    "CB_PROPS_PREFIX": ("MM_PROPS_PREFIX",),
    "CB_REMIND_MAX_SEC": ("MM_REMIND_MAX_SEC",),
    "CB_RESPONSIBLE_HUMAN": ("MM_RESPONSIBLE_HUMAN",),
    "CB_SESSION_KEEP_SEC": ("MM_SESSION_KEEP_SEC",),
    "CB_STALL_SEC": ("MM_STALL_SEC",),
    "CB_MM_STATS_CHANNEL": ("MM_STATS_CHANNEL",),
    "CB_MM_TEAM": ("MM_TEAM",),
    "CB_MM_TRUSTED_HUMAN_USER_IDS": ("MM_TRUSTED_HUMAN_USER_IDS",),
    "CB_TRUSTED_HUMANS": ("MM_TRUSTED_HUMANS",),
    "CB_MM_TYPING_SEC": ("MM_TYPING_SEC",),
    "CB_WORKSPACE": ("MM_WORKSPACE",),
    "CB_RELEASE_SIGNERS": ("MM_RELEASE_SIGNERS",),
    "CB_RELEASE_URL": ("MM_RELEASE_URL",),
    # Plan B piece 14b: new, no old spelling (ADR-014, the owner's decision of
    # 2026-11-27; docs/env-names.md, "Goes with the registrar"). Unset: off.
    "CB_RECORDS_URL": (),
    # Release 0.110.0, the settings a console serves (ADR-015, the addition of
    # 2026-12-03; RT-6.48 steps 8 onward): new, no old spelling. Unset: as before.
    "CB_SETTINGS_URL": (),
    "CB_SETTINGS_FINGERPRINT": (),
    # Release 0.112.0, the host's addresses from one name (#653); removed in 0.114.0
    # (ADR-028): still known, so set it refuses the start (REMOVED), never a typo warning.
    "CB_HOST": (),
    # Release 0.114.0, joining with one URL (ADR-028, RT-6.51): new, no old spelling. Read
    # only where the person's join file is missing; set by the person, never by an agent.
    "CB_JOIN_URL": (),
    # Release 0.110.0, set by an OpenCode or pi package (RT-6.20 and RT-6.27 step 1):
    # the commit it started this server from; informs only. New, no old spelling.
    "CB_RUNNING_COMMIT": (),
    # Hooks and scripts (the ones this package reads or passes on).
    "CB_AGENT_SESSION_FILE": ("MM_AGENT_SESSION_FILE",),
    "CB_MM_BOT_TOKEN_FD": ("MM_BOT_TOKEN_FD",),
    "CB_BUS_DEADLINE": ("MM_BUS_DEADLINE",),
    "CB_BUS_HOOK_DISPATCH": ("MM_BUS_HOOK_DISPATCH",),
    "CB_BUS_HOST_DIR": ("MM_BUS_HOST_DIR",),
    "CB_BUS_MAX_TIME": ("MM_BUS_MAX_TIME",),
    "CB_BUS_UPLOAD": ("MM_BUS_UPLOAD",),
    "CB_LISTEN_POLL_SEC": ("MM_LISTEN_POLL_SEC",),
    "CB_MM_TEAM_ID": ("MM_TEAM_ID",),
    # Keys in the session files.
    "CB_BUS_CLIENT": ("MM_BUS_CLIENT",),
    "CB_BUS_HOST_PID": ("MM_BUS_HOST_PID",),
    "CB_BUS_HOST_START": ("MM_BUS_HOST_START",),
    "CB_BUS_PID": ("MM_BUS_PID",),
    "CB_CLAUDE_SID": ("MM_CLAUDE_SID",),
    "CB_KEPT_CLAUDE_SID": ("MM_KEPT_CLAUDE_SID",),
    "CB_KEPT_WORKDIR": ("MM_KEPT_WORKDIR",),
    "CB_SERVER_ENDED": ("MM_SERVER_ENDED",),
    "CB_SESSION_PID": ("MM_SESSION_PID",),
    # Renamed later (0.113.0, #671); its old name refused since 0.114.0 (REMOVED_SINCE).
    "CB_RECORD_SIGNERS": ("MM_REGISTRAR_KEYS",),
}
# Old name -> new name.
NEW_NAME: dict[str, str] = {old: new for new, olds in RENAMED.items() for old in olds}

# Since 0.106.0 an old name of these is refused (EnvRefused), never read, except
# for INTERNAL (docs/env-names.md, "After the fallbacks go: refuse, never ignore")
# and GRACE.

# Settings renamed after 0.106.0 (docs/env-names.md, "Renamed with a grace release"): the
# old name set alone is still read, with a notice once per process that names the release
# that refuses it (GRACE_UNTIL); names that differ refuse as for every renamed setting.
# Empty since 0.114.0: the one grace release (#671) is over. CB_ENV_GRACE in
# cli/choirbus-lib.sh is the same set; a test holds both to it.
GRACE: frozenset[str] = frozenset()
GRACE_UNTIL = "0.114.0"
# New name -> the release from which its old name is refused, where that is not REMOVED_IN
# (the end of a grace release). cb_env_removed_since in cli/choirbus-lib.sh is the same map.
REMOVED_SINCE: dict[str, str] = {"CB_RECORD_SIGNERS": "0.114.0"}

# Values the bus sets for itself (docs/env-names.md, "Values the bus writes for
# itself"): an older writer of the bus may still hand them over under the old
# name only, which no person set: read quietly, never refused. Names that
# differ still refuse.
INTERNAL = frozenset({
    "CB_BUS_ENDPOINT", "CB_BUS_KEPT_SID", "CB_BUS_KEY", "CB_BUS_MCP_ENDPOINT", "CB_BUS_UNAVAILABLE",
    "CB_CHANNEL_PUSH", "CB_MM_BOT_TOKEN_FD", "CB_BUS_DEADLINE", "CB_BUS_UPLOAD",
    "CB_BUS_CLIENT", "CB_BUS_HOST_PID", "CB_BUS_HOST_START", "CB_BUS_PID", "CB_CLAUDE_SID",
    "CB_KEPT_CLAUDE_SID", "CB_KEPT_WORKDIR", "CB_SERVER_ENDED", "CB_SESSION_PID", "CB_BUS_HOOK_DISPATCH",
})

# CB_ names that are no setting of this server but belong to something else in the
# same environment (docs/env-names.md: the other services' tables, the hooks' and
# scripts' own variables, the tests): never reported as unknown. tests/hooks/
# test_env_names.py pins that every name that page lists is known here or by prefix.
OTHER_PREFIXES = ("CB_AUTH_", "CB_AUTHD_", "CB_BRIDGE_", "CB_CONSOLE_", "CB_TEST_", "CB_TESTRIG_", "CB_MM_TEST_",
                  "CB_ENV_", "CB_BUS_")
OTHER = frozenset({
    "CB_AGENT_BUS_ROOT", "CB_NATS_SERVER", "CB_PLANB_TEST", "CB_SESSION_NONCE", "CB_COPIED_FROM", "CB_STATE_KEY",
    "CB_AGENT_ALIAS",  # #413: the endpoint file's readable name, written under both names
    "CB_AGENT_PROJECT",  # #413 (ADR-018): the hello's project word, the human's way out
    "CB_TIE", "CB_TAKEN_BY", "CB_TAKING", "CB_MOVING", "CB_APPENDING", "CB_APPENDED", "CB_ANSWER",
    "CB_AUTO_FILE", "CB_AUTO_LOG", "CB_CREDS_FROM_FD", "CB_CROWN", "CB_CROWN_UNTIL",
    "CB_HOLD_FILE",
    "CB_HOOK_INPUT", "CB_INBOX", "CB_LISTENING", "CB_MM_API_BODY", "CB_MM_API_STATUS",
    "CB_SIGNOFF", "CB_UPDATE",
})


def known(name: str) -> bool:
    """`name` is a setting of the bus (or something else in the project's table)."""
    return (name in RENAMED or name in INTERNAL or name in OTHER
            or name.startswith(OTHER_PREFIXES))


UNKNOWN_CAP = 10
_PLAIN_NAME_RE = re.compile(r"[A-Z0-9_]{1,64}")


def unknown_names(environ: Mapping[str, str] | None = None) -> list[str]:
    """One line per `CB_` name in the environment that nothing knows (#261): a typo or a
    wrong prefix would otherwise leave its setting silently unread. With the closest known
    name, the `CB_MM_` prefix swap first. Names only, never a value. Only names of the
    form `[A-Z0-9_]{1,64}` are reported, at most UNKNOWN_CAP of them (#269); the odd ones and
    the rest are counted in a last line, "and N more"."""
    found = sorted(n for n in (os.environ if environ is None else environ)
                   if n.startswith("CB_") and not known(n))
    plain = [n for n in found if _PLAIN_NAME_RE.fullmatch(n)]
    names = plain[:UNKNOWN_CAP]
    more = len(found) - len(names)
    pool = sorted(RENAMED)
    out = []
    for name in names:
        swap = ("CB_" + name[len("CB_MM_"):]) if name.startswith("CB_MM_") else "CB_MM_" + name[len("CB_"):]
        near = [swap] if swap in RENAMED else difflib.get_close_matches(name, pool, n=1, cutoff=0.8)
        hint = f" (did you mean {near[0]}?)" if near else ""
        out.append(f"unknown setting {name}{hint}")
    if more:
        out.append(f"and {more} more unknown CB_ settings")
    return out


# The release that stopped reading the old names (docs/env-names.md).
REMOVED_IN = "0.106.0"

# Settings removed without a new name of their own (docs/env-names.md, "After the fallbacks
# go: refuse, never ignore"): set, they refuse the start with this line, which names what
# replaces them. Names only, never a value.
REMOVED: dict[str, str] = {
    "CB_HOST": ("CB_HOST is removed since 0.114.0 (RT-6.49): run the join line `/choirbus:join` shows "
                "or set CB_JOIN_URL, and the NATS address comes from the console or by hand "
                "(ADR-028)"),
}

# Old names whose "can go" warning this process has logged (once each).
_warned: set[str] = set()


class EnvConflict(RuntimeError):
    """A setting's names refuse the start: two of them hold different values,
    or (EnvRefused) an old name is set without its new one.

    The message names the names, never a value: some of them are secrets.
    """


class EnvRefused(EnvConflict):
    """An old name is set without its new name (no longer read since 0.106.0, or since the
    release config.REMOVED_SINCE names), or a removed setting is set (config.REMOVED).

    Ignoring it would drop the setting without a word, for some a protection
    (the release signers, the trusted humans, the pinned CA), so the start is
    refused instead (docs/env-names.md, "After the fallbacks go").
    """


def spellings(name: str) -> tuple[str, ...]:
    """Every name of one setting, the new one first; any of its names will do."""
    new = NEW_NAME.get(name, name)
    return (new, *RENAMED.get(new, ()))


def _given(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name)
    if value is None or _PLACEHOLDER_RE.match(value):
        return None
    return value


def keyless_sandbox(environ: Mapping[str, str] | None = None) -> bool:
    """An old corral host hook wrote the settings here (CB_BUS_MCP_ENDPOINT, or
    MM_BUS_MCP_ENDPOINT from an older one): an old name there is the hook's
    doing, no operator's. A hook of 0.103.0 to 0.105.0 writes each setting under
    both names, equal: no "can go" warning for those. A hook before 0.103.0
    writes the old names only: they are refused like anywhere, and the reason
    says the hook wrote them (the guard names the hooks, sandbox.guard_old_host,
    RT-6.18 step 15)."""
    env = os.environ if environ is None else environ
    return any(_given(env, n) is not None for n in ("CB_BUS_MCP_ENDPOINT", "MM_BUS_MCP_ENDPOINT"))


# The old names an old corral host hook writes into a keyless sandbox: the CB_ keys of
# ENV_JSON in adapters/corral/10-mm-session-start.sh under their old spellings, all a
# hook before 0.103.0 wrote. That hook is deleted (plan B piece 14d, #406) but stays on
# hosts that installed it, so the set is pinned as it was. Only for these does a refusal
# there say the hook wrote it; any other old name came from elsewhere (an env grant).
# CB_ENV_HOOK_WRITTEN in cli/choirbus-lib.sh is the same set; a test holds both to it.
HOOK_WRITTEN = frozenset({
    "MM_CHAT_URL", "MATTERMOST_URL", "MM_BOT_USERNAME", "MM_BOT_USER_ID", "MM_TEAM",
    "MM_TEAM_ID", "MM_CHANNEL", "MM_CHANNEL_ID", "MM_AGENT_KIND", "MM_STATS_CHANNEL",
    "MM_CHANNEL_PUSH", "MM_RESPONSIBLE_HUMAN", "MM_TRUSTED_HUMANS", "MM_TRUSTED_HUMAN_USER_IDS", "MM_PROJECT_CHANNEL",
    "MM_PROJECT_CHANNEL_ID",
})


# New names nothing on a host reads any more (the host installer went in 0.106.0): their old
# names set alone still refuse, but the refusal says to remove them, not to set the new name.
# CB_ENV_UNREAD in cli/choirbus-lib.sh is the same set; a test holds both to it.
UNREAD = frozenset({"CB_RELEASE_SIGNERS", "CB_RELEASE_URL"})


def refusal(old: str, new: str, environ: Mapping[str, str] | None = None) -> str:
    """The reason an old name set alone refuses the start (names only)."""
    since = REMOVED_SINCE.get(new, REMOVED_IN)
    why = (f"{old} is no longer read since {since}, and nothing on a host replaces it: remove it" if new in UNREAD
           else f"{old} is no longer read since {since}; set {new} instead")
    if old in HOOK_WRITTEN and keyless_sandbox(environ):
        why += (" (an old corral host hook wrote it here, from a release before 0.103.0: remove"
                " the mm-bus entries under preStart and postEnd in ~/.config/corral/config.yml)")
    return why


def lookup(name: str, environ: Mapping[str, str] | None = None, *, quiet: bool = False) -> str | None:
    """The setting's value, or None when none of its names is set.

    Only the new name is read. Empty counts as set; a value that is exactly an
    unexpanded ``${VAR}`` counts as unset. Raises EnvConflict when two of its
    names that are set differ, and EnvRefused when an old name is set without
    the new one. An old name equal to the new one logs once that it can go.
    An INTERNAL value is still read under its old name, quietly. ``quiet``: the
    mapping is not an operator's environment but one the bus wrote, so an old
    name there is read as it is and logs nothing.
    """
    env = os.environ if environ is None else environ
    names = spellings(name)
    new = names[0]
    found = [(n, v) for n in names if (v := _given(env, n)) is not None]
    if not found:
        return None
    if len({v for _, v in found}) > 1:
        listed = ", ".join(n for n, _ in found)
        raise EnvConflict(f"{listed} are set to different values; set only {new}")
    first, value = found[0]
    if first != new:
        return _old_alone(first, new, value, env, quiet)
    if quiet or new in INTERNAL or keyless_sandbox(env):
        return value
    for old, _ in found[1:]:
        _warn_once(old, (f"{old} is read only until {GRACE_UNTIL} and holds the same value as {new}: remove {old}"
                         if new in GRACE else
                         f"{old} is no longer read since {REMOVED_SINCE.get(new, REMOVED_IN)}"
                         f" and holds the same value as {new}: remove {old}"))
    return value


def _old_alone(old: str, new: str, value: str, env: Mapping[str, str], quiet: bool) -> str:
    """lookup for an old name set without its new one: read quietly (a file of the bus's own,
    INTERNAL), read with a notice (GRACE, #671), else refused (EnvRefused)."""
    if quiet or new in INTERNAL:
        return value
    if new in GRACE:
        _warn_once(old, f"{old} is read only until {GRACE_UNTIL}, which refuses it: set {new} instead")
        return value
    raise EnvRefused(refusal(old, new, env))


def _warn_once(old: str, text: str) -> None:
    """One warning per old name and process (names only, never a value)."""
    if old not in _warned:
        _warned.add(old)
        log.warning("%s", text)


def env(name: str, default: str = "", environ: Mapping[str, str] | None = None) -> str:
    """Read a setting, treating an unexpanded ``${VAR}`` and an empty value as unset.

    A plugin manifest declares env as ``"CB_MM_PROJECT_CHANNEL": "${CB_MM_PROJECT_CHANNEL}"``.
    When the variable is not set in the environment, the placeholder can arrive
    verbatim — and a literal "${CB_MM_PROJECT_CHANNEL}" is not a channel name.
    A renamed setting is read by its new name only; an old one set alone
    refuses (lookup, EnvRefused).
    """
    got = lookup(name, environ)
    return got if got else default


def value(data: Mapping[str, str], name: str, default: str = "") -> str:
    """A key of one of the bus's own files (session, endpoint), quietly.

    The last line of either spelling wins and keys that differ never refuse:
    a file is the bus's own record, and a downgraded writer appends under the
    old key after the new one. ``data`` keeps the file's order, each key at its
    last line (session_file.parse); cli/choirbus-lib.sh's cb_kv reads alike.
    """
    names = spellings(name)
    got = None
    for k, v in data.items():
        if k in names:
            got = v
    return got if got else default


def both(name: str, value: str) -> dict[str, str]:
    """A value the bus writes for itself, under every name of its setting."""
    return {n: value for n in spellings(name)}


def put(name: str, value: str, environ: MutableMapping[str, str] | None = None) -> None:
    """Set a value the bus sets for itself (or its children) under its new name,
    and remove its old ones: since 0.106.0 a child of this version reads the new
    name only, and an old one left beside it would be a disagreement."""
    env = os.environ if environ is None else environ
    drop(name, env)
    env[spellings(name)[0]] = value


def drop(name: str, environ: MutableMapping[str, str] | None = None) -> None:
    """Remove every name of a setting."""
    env = os.environ if environ is None else environ
    for n in spellings(name):
        env.pop(n, None)


def check(environ: Mapping[str, str] | None = None) -> None:
    """Refuse the start on any renamed setting whose names disagree or whose
    old name is set without its new one (since 0.106.0, or REMOVED_SINCE's release), and
    on any removed setting that is set (REMOVED: CB_HOST since 0.114.0).

    Raises EnvConflict (EnvRefused when every reason is an old name set alone)
    naming each such setting's names (no values); logs once for each old name
    that is set beside an equal new one that it can go.
    """
    errors: list[EnvConflict] = []
    env = os.environ if environ is None else environ
    errors += [EnvRefused(why) for name, why in REMOVED.items() if _given(env, name) is not None]
    for new in RENAMED:
        try:
            lookup(new, environ)
        except EnvConflict as exc:
            errors.append(exc)
    if errors:
        kind = EnvRefused if all(isinstance(e, EnvRefused) for e in errors) else EnvConflict
        raise kind("; ".join(str(e) for e in errors))
