"""The release notice (RT-6.30 in docs/arc42/06-runtime-view.md).

One source: with `CB_RECORDS_URL` set (plan B piece 14b, ADR-014), the bridge
serves the release record, `GET <address>/register/v1/release`, a compact JWS
verified fail-closed against the pinned keys (`attest.verify_release`). Any
doubt is no notice. Unset, there is none: the host's release check and its
release.env went with the host side (plan B piece 14d). What reaches the agent
is a version, the step (major, minor, patch), `Breaking`, the `Needs:` lines in
their grammar and that the record's signature was checked; never free text.

Nothing here installs anything: a human installs a release through the
harness's marketplace, never the agent.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import ipaddress
import json
import logging
import os
import re
import ssl
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import attest, config

log = logging.getLogger(__name__)

# The tree this server runs from: a checkout, the plugin, or releases/<name>/
# of an older host copy.
ROOT = Path(__file__).resolve().parents[3]
# This package's own directory: src/mattermost_ai_agent_bus/ in a checkout, the
# installed package when a harness's package starts the server with uvx from the
# release's commit (ADR-015 point 3, RT-6.20 and RT-6.27 step 1). The wheel carries the
# skill and the commit's uv.lock (mcp/pyproject.toml, force-include); a checkout's
# package directory carries neither.
PACKAGE_DIR = Path(__file__).resolve().parent
DIST = "mattermost-ai-agent-bus"
PACKAGED_SKILL = PACKAGE_DIR / "skills" / "ai-agent-bus" / "SKILL.md"
PACKAGED_LOCK = PACKAGE_DIR / "uv.lock"


def _skill_file() -> Path:
    """The bus skill: the copy in this server's own installed package, else the tree's
    beside it (a checkout, the plugin). Never a path from the environment: a path an
    agent can name would hand it its own instructions."""
    return PACKAGED_SKILL if PACKAGED_SKILL.is_file() else ROOT / "skills" / "ai-agent-bus" / "SKILL.md"


# The bus skill (optional in a host copy): the handoff after a compaction (RT-6.7)
# and the overhead counts (RT-6.9) read it.
SKILL_FILE = _skill_file()
# The commit a harness's package started this server from (RT-6.20 and RT-6.27 step 1):
# set by the package, never by a person; it informs only (bus_info's pin, RT-6.48 step 13).
COMMIT_ENV = "CB_RUNNING_COMMIT"
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
# Plan B piece 14b (ADR-014): the bridge's address for the signed records. Unset
# is no release notice. Later the setting serves the other signed records too;
# only the release record is read here yet.
RECORDS_ENV = "CB_RECORDS_URL"
# TODO(ADR-014 answer 4): MM_REGISTRAR_KEYS keeps its name until the decision
# release names its CB_ spelling (docs/env-names.md, "Goes with the registrar").
RECORD_PATH = "/register/v1/release"
RECORD_EVERY = 600.0      # the record is signed fresh per read; look again every ten minutes
RECORD_HOUR = 3600        # a record's whole validity (services/bridge/internal/release)
# What a human does with the record's version: the harness's marketplace, never
# the agent.
RECORD_NOTE = "a human installs a release through the harness's marketplace; never you"
_VER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# The bridge's address: scheme, host (IPv6 in brackets) and a plain path, no
# credentials, query or fragment.
_HTTP_URL = re.compile(r"^(https?)://([A-Za-z0-9.:\[\]-]+)(/[A-Za-z0-9._~%+-]*)*$")

# The Needs: grammar (ADR-011 point 3, CLAUDE.md "Releasing"): `CB_*` and
# `MM_*` names (the old ones while their fallbacks and the registrar's names
# last, docs/env-names.md "The Needs: rule"), versions x.y.z and lowercase words of at most 15 letters, each with an
# optional `,` or `.`, one space between, at most NEEDS_MAX characters.
# scripts/doc-check.py reads the pattern and the limit from here.
NEEDS_PATTERN = r"^((CB|MM)_[A-Z0-9_]+|[0-9]+\.[0-9]+\.[0-9]+|[a-z]{1,15})[,.]?( ((CB|MM)_[A-Z0-9_]+|[0-9]+\.[0-9]+\.[0-9]+|[a-z]{1,15})[,.]?)*$"
NEEDS_MAX = 120
_NEEDS = re.compile(NEEDS_PATTERN)
def needs_ok(text: str) -> bool:
    """A `Needs:` line's text in its grammar (RT-6.30)."""
    return 0 < len(text) <= NEEDS_MAX and _NEEDS.fullmatch(text) is not None


def _key(v: str) -> tuple[int, int, int]:
    m = _VER.match(v)
    return (int(m[1]), int(m[2]), int(m[3])) if m else (0, 0, 0)


def _plugin_version() -> str:
    try:
        v = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())["version"]
    except (OSError, ValueError, KeyError, TypeError):
        return dist_version()
    return v if isinstance(v, str) and _VER.match(v) else ""


def dist_version() -> str:
    """The installed package's version, for a server without a checkout's
    `.claude-plugin/plugin.json` (a harness's package, ADR-015 point 3); '' when none."""
    try:
        v = importlib.metadata.version(DIST)
    except importlib.metadata.PackageNotFoundError:
        return ""
    return v if _VER.match(v) else ""


VERSION = _plugin_version()


def running_commit(env: Mapping[str, str] | None = None) -> str:
    """The commit a harness's package started this server from (`CB_RUNNING_COMMIT`),
    exactly 40 lower-case hex digits; anything else is ignored with a log line. It
    informs only: bus_info's pin compares it (RT-6.48 step 13)."""
    value = (os.environ if env is None else env).get(COMMIT_ENV, "")
    if value and not _COMMIT.fullmatch(value):
        log.warning("%s ignored: not 40 lower-case hex digits", COMMIT_ENV)
        return ""
    return value


def _lock_versions(text: str) -> dict[str, set[str]]:
    """The versions uv.lock names per package (normalised name), the project's own left out."""
    data = tomllib.loads(text)
    out: dict[str, set[str]] = {}
    for pkg in data.get("package", []):
        source = pkg.get("source", {})
        if not isinstance(source, dict) or "editable" in source or "virtual" in source:
            continue
        name, version = pkg.get("name"), pkg.get("version")
        if isinstance(name, str) and isinstance(version, str):
            out.setdefault(_norm(name), set()).add(version)
    return out


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pins_differ(lock_text: str, installed: Mapping[str, str]) -> list[str]:
    """Each installed distribution the lock does not allow: `name have (lock: want)` for a
    version the lock does not name, `name have (not in the lock)` for a distribution it
    does not name at all. The lock at the commit names every package the server may run
    with, so a dependency that came in another way (a constraint does not bind a package
    nobody asked for) refuses the start too; the project itself is left out."""
    want = _lock_versions(lock_text)
    out = []
    for name, have in sorted(installed.items()):
        key = _norm(name)
        if key == _norm(DIST):
            continue
        if key not in want:
            out.append(f"{name} {have} (not in the lock)")
        elif have not in want[key]:
            out.append(f"{name} {have} (lock: {', '.join(sorted(want[key]))})")
    return out


def check_pins(lock: Path | None = None) -> str:
    """The start's check of a server installed from a harness's package (RT-6.20 and
    RT-6.27 step 1): every installed dependency at a version this commit's uv.lock names,
    since `uvx` takes the package's constraints (exact versions) but no hashes. The
    reason to refuse the start, '' when they match or the server runs from a checkout
    (no lock in its package: `uv run --locked` holds it to the lock)."""
    lock = PACKAGED_LOCK if lock is None else lock
    try:
        text = lock.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        return f"the package's uv.lock is not readable ({exc}): reinstall the package"
    try:
        installed = {str(d.metadata["Name"]): d.version for d in importlib.metadata.distributions()
                     if d.metadata["Name"]}
        differ = pins_differ(text, installed)
    except (tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        return f"the package's uv.lock is not readable ({exc}): reinstall the package"
    if not differ:
        return ""
    return ("installed dependencies differ from this release's uv.lock: " + "; ".join(differ[:5])
            + (f" and {len(differ) - 5} more" if len(differ) > 5 else "")
            + ": the package's pins were not applied (adapters/opencode.md, adapters/pi.md)")


def running(root: Path | None = None) -> str:
    """What kind of tree this server runs (RT-6.30): "unsigned" for a host copy
    (a tree under `releases/`, from an installer before 0.106.0), else "plugin"
    (the harness's plugin tree, a checkout). Never "signed": the tree's SOURCE
    file is not read, since an agent in the sandbox can write it, and nothing on
    a host checks a release's signature any more."""
    root = root or ROOT
    return "unsigned" if root.parent.name == "releases" else "plugin"


def source_label(root: Path | None = None) -> str:
    return running(root)


# The roster's version (ADR-011 point 6): one segment of the status text,
# `v0.83.0 unsigned` or `v0.83.0 plugin`; older servers also wrote a bare
# `v0.83.0` (their SOURCE file's "signed") and `v0.83.0 unchecked`. Older
# readers skip a segment they do not know (usage.from_status, home_of, the
# status word). lease.status_text cuts it before the label.
_SEGMENT = re.compile(r"^v(\d+\.\d+\.\d+)(?: (unchecked|unsigned|plugin))?$")


def segment() -> str:
    """The status segment of this server's version; '' when it has none."""
    return f"v{VERSION} {running()}" if VERSION else ""


def from_status(text: str) -> dict[str, str]:
    """The version an agent's status text names: {version, source}, source
    "unchecked", "unsigned" or "plugin"; a bare version (an older server's claim
    of a signed release, which nothing can check) reads as "unsigned". {} when it
    names none."""
    for piece in str(text).split(" · "):
        m = _SEGMENT.match(piece.strip())
        if m:
            return {"version": m[1], "source": m[2] or "unsigned"}
    return {}


@dataclass
class State:
    """The bridge's last verified record, `expires_at` its exp."""
    newest: str
    verified: bool
    checked_at: int = 0
    breaking: set[str] = field(default_factory=set)
    needs: list[tuple[str, str]] = field(default_factory=list)
    withdrawn: set[str] = field(default_factory=set)
    expires_at: int = 0    # the record's exp (unix seconds)


def _between(st: State, have: str) -> tuple[bool, list[str]]:
    """Breaking and the Needs: lines of the entries after `have` up to the
    newest release: an update from `have` needs what each of them needs."""
    lo, hi = _key(have), _key(st.newest)
    breaking = any(lo < _key(v) <= hi for v in st.breaking)
    needs = list(dict.fromkeys(t for v, t in st.needs if lo < _key(v) <= hi))
    return breaking, needs


def _step(have: str, newest: str) -> str:
    a, b = _key(have), _key(newest)
    return "major" if a[0] != b[0] else "minor" if a[1] != b[1] else "patch"


def older(st: State, have: str | None = None) -> bool:
    """The newest release the record names is older than this server's version
    (RT-6.30 step 6): never one to install."""
    have = VERSION if have is None else have
    return bool(_VER.match(have)) and _key(st.newest) < _key(have)


def _release_parts(st: State, have: str) -> list[str]:
    parts: list[str] = []
    if have in st.withdrawn:
        parts.append(f"this host's {have} is withdrawn (the release record of v{st.newest})")
    if _key(st.newest) > _key(have):
        breaking, needs = _between(st, have)
        what = _step(have, st.newest)
        if breaking:
            what += ", Breaking"
        if needs:
            what += "; needs: " + "; ".join(needs)
        what += "; record signed"
        parts.append(f"release v{st.newest} is out ({what})")
    elif _key(st.newest) < _key(have):
        # Never a step back: the check may just not have run since this version.
        when = f" of {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(st.checked_at))}" if st.checked_at else ""
        parts.append(f"the release record{when} names v{st.newest} as newest, older than "
                     f"{have}: the record is stale, or this host runs a build it does not know")
    return parts


_noted: set[str] = set()


def _note_record_once(msg: str) -> None:
    if msg not in _noted:
        _noted.add(msg)
        log.info("release record: %s (RT-6.30)", msg)


# --- the release record the bridge serves (RT-6.30, plan B piece 14b) -----------------


# The read itself: no token, no redirect, bounded in size and time.
NONE_ERROR = "no release set"
RECORD_MAX = 8192
TIMEOUT = 5.0


class Failed(Exception):
    """The record could not be read: why."""


def network(url: str, environ: Mapping[str, str]) -> tuple[str | None, ssl.SSLContext | bool]:
    """The proxy and the certificate check for `url`, taken from these
    variables only (httpx reads no environment and no ~/.netrc here): an
    https URL goes through HTTPS_PROXY / https_proxy unless NO_PROXY /
    no_proxy names its host (`*`, the host, or a domain it ends in);
    SSL_CERT_FILE / SSL_CERT_DIR replace the default trust store."""
    proxy = None
    if url.startswith("https://"):
        proxy = environ.get("HTTPS_PROXY") or environ.get("https_proxy") or None
        host = (urlsplit(url).hostname or "").lower()
        for entry in (environ.get("NO_PROXY") or environ.get("no_proxy") or "").split(","):
            e = entry.strip().lower().lstrip(".")
            if e and (e == "*" or host == e or host.endswith("." + e)):
                proxy = None
    cafile, capath = environ.get("SSL_CERT_FILE") or None, environ.get("SSL_CERT_DIR") or None
    verify: ssl.SSLContext | bool = (ssl.create_default_context(cafile=cafile, capath=capath)
                                     if cafile or capath else True)
    return proxy, verify


def fetch(url: str, timeout: float | None = None, transport: httpx.BaseTransport | None = None,
          environ: Mapping[str, str] | None = None) -> str | None:
    """The record's JWS; None for the registrar's own `no release set`. No
    Authorization header, no redirect, at most RECORD_MAX bytes, proxy and
    trust store only as network() takes them. A dripping body ends here: the
    loop that reads the body checks a deadline of `timeout` from the start
    (TIMEOUT unless given), so it ends too, not only under refresh_record's
    wait_for. Connect, TLS and headers stay bounded per phase, as httpx sets
    them. Raises Failed for anything else."""
    timeout = TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + timeout
    body = bytearray()
    try:
        proxy, verify = network(url, {} if environ is None else environ)
    except (OSError, ValueError) as exc:
        raise Failed(f"bad SSL_CERT_FILE or SSL_CERT_DIR ({type(exc).__name__})") from None
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False, transport=transport, trust_env=False,
                          proxy=proxy, verify=verify) as http, \
                http.stream("GET", url, headers={"Accept": "application/json"}) as resp:
            for chunk in resp.iter_bytes():
                if time.monotonic() > deadline:
                    raise Failed(f"not read within {timeout:g} s")
                body += chunk
                if len(body) > RECORD_MAX:
                    raise Failed(f"answer over {RECORD_MAX} bytes")
            status = resp.status_code
    except httpx.HTTPError as exc:
        raise Failed(f"not read ({type(exc).__name__})") from None
    try:
        data = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        data = None
    if status == 404:
        if data == {"error": NONE_ERROR}:
            return None
        raise Failed("no release endpoint there (a 404 without `no release set`)")
    if status != 200:
        raise Failed(f"HTTP {status}")
    record = data.get("record") if isinstance(data, dict) else None
    if not isinstance(record, str) or not record:
        raise Failed("the answer holds no record")
    return record


class RecordFailed(Exception):
    """The bridge's release record could not be read or verified: why."""


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def records_configured(environ: Mapping[str, str] | None = None) -> bool:
    """CB_RECORDS_URL is set: the bridge's record is the notice's only source."""
    return bool(config.env(RECORDS_ENV, environ=environ).strip())


def records_signer(environ: Mapping[str, str] | None = None) -> str:
    """Who signs the home's records the server reads (ask mode, mandate, debug),
    for its texts: "the bridge" with CB_RECORDS_URL set (plan B gate 6: they are
    read from the bridge's address), else "the registrar"."""
    return "the bridge" if records_configured(environ) else "the registrar"


def records_url(environ: Mapping[str, str] | None = None) -> str | None:
    """Where the bridge serves the release record; None when the setting is
    unset, is not https (http only to a loopback host: the record carries no
    token, but a forged one must not come over a network someone can rewrite),
    or carries credentials, a query or a fragment. The setting may be the
    bridge's base address, `…/register/v1` or the registrar's `…/agents`; a
    full `…/release` is taken as it is."""
    value = config.env(RECORDS_ENV, environ=environ).strip()
    if not value or _HTTP_URL.fullmatch(value) is None:
        return None
    parts = urlsplit(value)
    if parts.scheme == "http" and not _loopback(parts.hostname or ""):
        return None
    root, path = value.rstrip("/"), parts.path.rstrip("/")
    if path.endswith("/release"):
        return root
    if path.endswith("/agents"):
        root, path = root[: -len("/agents")], path[: -len("/agents")]
    if not path.endswith("/register/v1"):
        root += "/register/v1"
    return root + "/release"


def record_state(url: str | None = None, *, environ: Mapping[str, str] | None = None,
                 now: float | None = None, transport: Any = None) -> State:
    """The release record read and verified, or RecordFailed: a 200 with a
    record, the pinned keys (`MM_REGISTRAR_KEYS`; TODO: its new `CB_` name is
    open, ADR-014 answer 4), the bridge's kid and Ed25519 signature through
    attest.verify_release, an hour's validity, and a version `x.y.z` (not
    `latest`, not keys only). The `Needs:` lines are checked again in their
    grammar. Any doubt is no state, never a partly trusted one."""
    env = os.environ if environ is None else environ
    url = records_url(env) if url is None else url
    if url is None:
        raise RecordFailed(f"{RECORDS_ENV} is not an https address (http only on loopback), "
                           "or carries credentials, a query or a fragment")
    keys = attest.pinned(env.get(attest.KEYS_ENV, ""))
    if not keys:
        raise RecordFailed(f"no pinned key ({attest.KEYS_ENV})")
    try:
        token = fetch(url, transport=transport, environ=env)
    except Failed as exc:
        raise RecordFailed(str(exc)) from None
    if token is None:
        raise RecordFailed("the bridge names no release (no release set)")
    record, why = attest.verify_release(token, keys, now=time.time() if now is None else now)
    if record is None:
        raise RecordFailed(f"refused: {why}")
    if not 0 < record.exp - record.iat <= RECORD_HOUR:
        raise RecordFailed(f"validity {record.exp - record.iat} s, not within the hour")
    if record.version == attest.RELEASE_LATEST:
        raise RecordFailed("names latest, not a version")
    if not _VER.match(record.version):
        raise RecordFailed("names no version")
    for text in record.needs:
        if not needs_ok(text):
            raise RecordFailed("a Needs: line outside its grammar")
    newest = record.version
    return State(newest=newest, verified=True, checked_at=record.iat,
                 breaking=set(record.breaking),
                 needs=[(newest, text) for text in record.needs],
                 withdrawn={v for v in record.withdrawn if _key(v) < _key(newest)},
                 expires_at=record.exp)


# The last read: (monotonic time, state or None, why). The server's loop fills it
# (check_loop); `bus_info` and the turn-end banner only read it, so neither
# waits on the network.
_record_cache: tuple[float, State | None, str] | None = None


def clear_record_cache() -> None:
    """Forget the last record read (tests, and a setting that changed)."""
    global _record_cache
    _record_cache = None


def cached_record(now: float | None = None) -> tuple[State | None, str]:
    """The last verified record and why there is none; a record past its exp
    counts as none (its hour bounds a copy, not only the read)."""
    if _record_cache is None:
        return None, "not read yet"
    _, state, why = _record_cache
    if state is not None and state.expires_at and (time.time() if now is None else now) >= state.expires_at:
        return None, "the record's hour passed"
    return state, why


async def refresh_record(*, environ: Mapping[str, str] | None = None, now: float | None = None,
                         transport: Any = None) -> tuple[State | None, str]:
    """Read the record once and cache it; a failure is cached as none, said once
    in the log. The
    whole read is bounded by `TIMEOUT`, not only each phase of it: a
    dripping answer holds no notice for longer. A record older than the one
    cached (a stale copy behind a load balancer) does not replace it: the
    newest `iat` read wins."""
    global _record_cache
    env = os.environ if environ is None else environ
    try:
        state = await asyncio.wait_for(
            asyncio.to_thread(record_state, records_url(env), environ=env,
                              now=now, transport=transport),
            TIMEOUT)
    except TimeoutError:
        state, why = None, f"not read within {TIMEOUT:g} s"
    except RecordFailed as exc:
        state, why = None, str(exc)
    except Exception as exc:  # noqa: BLE001 — an unreadable record is no notice
        state, why = None, f"not read ({type(exc).__name__})"
    else:
        why = ""
        kept, _ = cached_record()
        if (kept is not None and kept.checked_at and state is not None
                and state.checked_at < kept.checked_at):
            state = kept
    if state is None:
        _note_record_once(f"not read: {why}; no release notice")
    _record_cache = (time.monotonic(), state, why)
    return state, why


def record_notice(have: str | None = None, state: State | None = None, why: str = "") -> dict[str, Any]:
    """bus_info's `release` (RT-6.30, plan B piece 14b): this version, the
    record's newest and whether it is read, the step, `Breaking`, the `Needs:`
    lines, `withdrawn` and `older`, the line, the note that a human installs it,
    and `record` ("read", else why not)."""
    have = VERSION if have is None else have
    if not _VER.match(have):
        return {}
    out: dict[str, Any] = {"this": {"version": have, "source": source_label()}}
    if state is None:
        out["record"] = f"not read: {why}" if why else "not read"
        return out
    out["record"] = "read"
    out["newest"] = state.newest
    out["record_signature"] = "checked"
    if state.checked_at:
        out["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(state.checked_at))
    if _key(state.newest) > _key(have):
        breaking, needs = _between(state, have)
        out["step"] = _step(have, state.newest)
        out["breaking"] = breaking
        if needs:
            out["needs"] = needs
    if have in state.withdrawn:
        out["withdrawn"] = True
    if older(state, have):
        out["older"] = True
    text = record_line(have, state)
    if text:
        out["notice"] = text
        out["note"] = RECORD_NOTE
    return out


def record_line(have: str | None = None, state: State | None = None) -> str:
    """The turn-end banner's line from the bridge's record (RT-6.2 step 8,
    RT-6.30); '' when there is nothing to say. The plugin takes the
    marketplace's version."""
    have = VERSION if have is None else have
    if state is None or not _VER.match(have):
        return ""
    return "; ".join(_release_parts(state, have))


def info(have: str | None = None) -> dict[str, Any]:
    """bus_info's `release`: the bridge's record when CB_RECORDS_URL is set,
    else this version and that there is no source (RT-6.30)."""
    if not records_configured():
        have = VERSION if have is None else have
        if not _VER.match(have):
            return {}
        return {"this": {"version": have, "source": source_label()},
                "record": f"off: {RECORDS_ENV} is not set, so no release notice"}
    state, why = cached_record()
    return record_notice(have, state, why)


async def check_loop() -> None:
    """Started with the server: with CB_RECORDS_URL set, the bridge's record read
    at once and every RECORD_EVERY (RT-6.30, plan B piece 14b); else nothing. Nothing
    either while the served settings keep the session off the bus (RT-6.48 step 11)."""
    from . import hostsettings

    if hostsettings.gate() or not records_configured():
        return
    while True:
        try:
            await refresh_record()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a notice, never in the way
            log.debug("release record: %s", exc)
        await asyncio.sleep(RECORD_EVERY)
