"""Owner attestation: the registrar's signed claim of whom a bot answers to
(RT-6.24, ADR-003).

On registration the registrar may answer with ``attestation``, a compact JWS:
three base64url segments without padding, header
``{"alg":"EdDSA","typ":"mm-agent-attestation+jwt","kid":…}``, an Ed25519
signature over ``<header>.<payload>``. The payload names the bot (``bot_id``,
``username``), its owner (``responsible``), its trusted humans (``trusted``,
``trusted_cut`` when the registrar cut the list), ``kind``, ``via``
(``enrollment``: the registrar checked the owner; ``secret``: only the
caller's claim) and ``iat`` / ``exp`` in unix seconds. The ``kid`` is the first
16 characters of base64url(sha256(raw public key)).

The keys are pinned in ``CB_RECORD_SIGNERS`` (``MM_REGISTRAR_KEYS`` before 0.113.0,
refused since 0.114.0, #671; base64url raw public keys,
comma-separated), never fetched at runtime: the operator reads the registrar's
at ``…/register/v1/keys`` by hand and compares them out of band. Without a
pinned key nothing here changes what the bus does.

``verify`` is strict: whatever is malformed gives no claim and a reason,
never an exception. ``check_own`` compares the session's own attestation with
its configuration (the environment stays authoritative for the own session);
``start`` checks and logs it; it is not written to the bot's account (a bot's
patch of its own user props is a 403, so no other agent's owner read found it
there, owners.attested), the HELLO card carries it.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import functools
import hashlib
import itertools
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import a2a
from . import config

if TYPE_CHECKING:
    from .port import ChatPort

log = logging.getLogger(__name__)
_T = TypeVar("_T")

ALG = "EdDSA"
TYP = "mm-agent-attestation+jwt"
# The registrar's signed ask mode of a home (RT-6.25 step 8, ADR-005 phase 2)
# and the modes such a record may name here.
MODE_TYP = "mm-agent-mode+jwt"
MODE_MODES = ("direct", "coordinator")
# The registrar's signed mandate of a home (RT-6.26 step 8, ADR-006 phase 2).
MANDATE_TYP = "mm-agent-mandate+jwt"
MANDATE_NOTE_MAX = 200
# The registrar's signed debug setting of a home (RT-6.31, ADR-010 phase 2).
DEBUG_TYP = "mm-agent-debug+jwt"
# The bridge's crown record of a bridged home (RT-6.26 step 10, RT-6.38 step 11; plan B gate 6
# PR 2c): the ordered candidates for its crown over NATS, signed by the same key as the home's
# other records, 120 s. Versioned: the first form, mm-agent-crown+jwt, named one holder and is
# refused as a wrong typ (#390 point 6).
CROWN_TYP = "mm-agent-crown2+jwt"
CROWN_LIFE_SEC = 120
CROWN_MAX_CANDIDATES = 16  # the bridge's presence.MaxCandidates and core.MaxCrownCandidates
# The signed release record (RT-6.30, ADR-011 phase 3), the bridge's since
# plan B: the release keys it offers and the version it names, a fixed
# v<x.y.z> or RELEASE_LATEST. Since 0.106.0 it feeds the release notice only;
# nothing updates itself from it.
RELEASE_TYP = "mm-agent-release+jwt"
RELEASE_LATEST = "latest"
RELEASE_SIGNERS_MAX = 16
# One release key line: an Ed25519 type, its base64, an optional comment.
RELEASE_KEY = re.compile(r"(ssh-ed25519|sk-ssh-ed25519@openssh\.com)[ \t]+([A-Za-z0-9+/]+={0,2})([ \t].*)?")
# A record's version, x.y.z, each number at most six digits: the notice
# compares versions as ints (release._key), and a signed record must not name a
# number int() refuses instead of giving no notice (RT-6.30).
_RELEASE_VERSION = re.compile(r"v(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})")
ENV = "MM_BOT_ATTESTATION"
KEYS_ENV = "CB_RECORD_SIGNERS"
# #671: the old name, no longer read since 0.114.0 (config.REMOVED_SINCE): set alone it refuses the start.
OLD_KEYS_ENV = "MM_REGISTRAR_KEYS"
# What keys_setting gives when the two names hold different values: no key, so every signed
# record path fails closed (configured, nothing pinned), never "unset", which would loosen them.
_CONFLICT = "\x00conflict"
ENROLLMENT, SECRET = "enrollment", "secret"
KINDS = ("session", "autonomous")
# Clock skew allowed between the registrar and this host, both ways: a claim
# counts until exp + SKEW_SEC and from iat - SKEW_SEC.
SKEW_SEC = 60
# Longer is no attestation.
MAX_LEN = 8192
_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")
_HANDLE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_ID = re.compile(r"[a-z0-9]{26}")  # a Mattermost id
_HOME_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")  # a home's name, lower case (natsbus.CHANNEL_RE)
# The crown record's candidates (#390 point 6) pass these two: they must stay equal to the
# bridge's presence nameRE and attestAnchorRE (services/bridge/internal/presence), or a record
# with a name or owner one side allows is refused whole; bridge-crown.jws carries the widest.
_NATS_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")  # an agent's NATS name (natsbus.AGENT_RE)
_ANCHOR = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")  # an owner anchor (natsbus.OWNER_RE)
# The setter of a mode, mandate or debug record (`set_by_id`): a Mattermost id, or since
# 0.115.0 a person over the bus by their anchor, `hu:<anchor>` (ADR-029: the console sets
# them, the bridge signs them from the directory). It only names the setter: a host follows
# the record only when it is one of its own trusted humans, in either form.
_SETTER_ID = re.compile(r"[a-z0-9]{26}|hu:[a-z0-9][a-z0-9._-]{0,63}")

# The status words bus_info shows (RT-6.24 step 2).
VALID, INVALID, UNVERIFIED, NONE = "valid", "invalid", "unverified", "none"


@dataclass(frozen=True)
class Claim:
    """A verified attestation: what the registrar signed, names lower case."""

    bot_id: str
    username: str
    responsible: str  # '' when the registrar named no owner
    trusted: tuple[str, ...]
    trusted_cut: int  # how many trusted names the registrar left out; 0: none
    kind: str
    via: str
    iat: int
    exp: int
    kid: str


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64url(text: str) -> bytes | None:
    if not _SEGMENT.fullmatch(text) or len(text) % 4 == 1:
        return None
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return None


def kid_of(raw: bytes) -> str:
    """The key id of a raw Ed25519 public key: base64url(sha256(key))[:16]."""
    return b64url(hashlib.sha256(raw).digest())[:16]


@functools.lru_cache(maxsize=4)
def _parse(value: str) -> tuple[Mapping[str, Ed25519PublicKey], int]:
    """The keys by kid and the number of entries that are no key."""
    out: dict[str, Ed25519PublicKey] = {}
    bad = 0
    if value == _CONFLICT:
        return MappingProxyType(out), 1
    for n, item in enumerate((i.strip() for i in value.split(",")), 1):
        if not item:
            continue
        raw = _unb64url(item)
        if raw is None or len(raw) != 32:
            log.warning("%s: entry %d is no base64url Ed25519 public key (32 bytes): ignored",
                        KEYS_ENV, n)
            bad += 1
            continue
        try:
            out[kid_of(raw)] = Ed25519PublicKey.from_public_bytes(raw)
        except ValueError:
            log.warning("%s: entry %d is no Ed25519 public key: ignored", KEYS_ENV, n)
            bad += 1
    return MappingProxyType(out), bad


def keys_setting(environ: Mapping[str, str] | None = None) -> str:
    """The pinned keys as set (#671): CB_RECORD_SIGNERS only; MM_REGISTRAR_KEYS is no
    longer read since 0.114.0 (config.REMOVED_SINCE). The old name set alone, or names that
    differ, give a value that pins no key and counts as configured, so nothing is verified
    and no signed path loosens (the start is refused for them anyway, config.check)."""
    try:
        return config.lookup(KEYS_ENV, environ) or ""
    except config.EnvConflict:
        return _CONFLICT


def _setting(value: str | None) -> str:
    return keys_setting() if value is None else value


def pinned(value: str | None = None) -> Mapping[str, Ed25519PublicKey]:
    """The pinned registrar keys by kid: CB_RECORD_SIGNERS (or `value`);
    entries that are no key are left out, with a warning."""
    return _parse(_setting(value))[0]


def configured(value: str | None = None) -> bool:
    """Whether CB_RECORD_SIGNERS (or `value`) names any entry, a key or not.
    A setting whose entries are all broken is pinned but not checkable: the
    signed-record paths ask this, never `pinned()`, so they fail closed, as
    with a pinned key that verifies nothing (RT-6.24 step 4)."""
    return any(i.strip() for i in _setting(value).split(","))


def keys_warning(value: str | None = None) -> str:
    """bus_info's warning about entries of CB_RECORD_SIGNERS that are no key;
    names the setting, never its value. '' when every entry is one."""
    text = _setting(value)
    if text == _CONFLICT:
        if value is None and not os.environ.get(KEYS_ENV):  # the old name alone (#671's end)
            return (f"{OLD_KEYS_ENV} is no longer read since 0.114.0: no signed record is "
                    f"verified; set {KEYS_ENV} instead")
        return (f"{KEYS_ENV} and {OLD_KEYS_ENV} are set to different values: no signed record is "
                f"verified; set only {KEYS_ENV}")
    keys, bad = _parse(text)
    if not bad:
        return ""
    if not keys:
        return (f"{KEYS_ENV} holds no valid key: no signed record (ask mode, mandate, "
                "debug, release, attestation) is verified; fix the setting")
    return (f"{KEYS_ENV}: 1 entry is no key and is ignored; fix the setting" if bad == 1
            else f"{KEYS_ENV}: {bad} entries are no key and are ignored; fix the setting")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k}")
        out[k] = v
    return out


def _json(segment: str) -> dict[str, Any] | None:
    raw = _unb64url(segment)
    if raw is None:
        return None
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def expires_in(token: str, now: float | None = None) -> float:
    """Seconds until a record's `exp`, read without checking it (a cache
    bound; verify decides whether it counts); 0 when it has none."""
    parts = token.split(".") if isinstance(token, str) else []
    payload = _json(parts[1]) if len(parts) == 3 else None
    exp = _int(payload.get("exp")) if payload else None
    return 0.0 if exp is None else exp - (time.time() if now is None else now)


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _handle(value: object) -> str | None:
    """A username as the registrar writes it, lower case; None when it is none."""
    if not isinstance(value, str):
        return None
    name = value.removeprefix("@")
    return name.lower() if _HANDLE.fullmatch(name) else None


def _claim(payload: Mapping[str, Any], kid: str) -> Claim | None:
    """The payload's claims, typed; None when one is missing or malformed."""
    bot_id, username = payload.get("bot_id"), payload.get("username")
    responsible = payload.get("responsible", "")
    trusted, cut = payload.get("trusted", []), payload.get("trusted_cut", 0)
    iat, exp = _int(payload.get("iat")), _int(payload.get("exp"))
    if not (isinstance(bot_id, str) and bot_id and isinstance(username, str) and username):
        return None
    owner = "" if responsible == "" else _handle(responsible)
    names = [_handle(t) for t in trusted] if isinstance(trusted, list) else [None]
    cut = _int(cut)
    if owner is None or None in names or cut is None or cut < 0 or iat is None or exp is None:
        return None
    if payload.get("kind") not in KINDS or payload.get("via") not in (ENROLLMENT, SECRET):
        return None
    if exp <= iat:
        return None
    return Claim(bot_id=bot_id, username=username, responsible=owner,
                 trusted=tuple(n for n in names if n), trusted_cut=cut,
                 kind=str(payload["kind"]), via=str(payload["via"]), iat=iat, exp=exp, kid=kid)


def verify(token: object, keys: Mapping[str, Ed25519PublicKey], *, bot_id: str, username: str,
           now: float | None = None) -> tuple[Claim | None, str]:
    """The attestation's claim when it is sound: a pinned key signed it,
    EdDSA and the attestation type, not expired, issued not later than now
    (both with SKEW_SEC of clock skew), and for this bot (`bot_id`,
    `username`). Else (None, why). Never raises."""
    try:
        return _verify(token, keys, bot_id=bot_id, username=username,
                       now=time.time() if now is None else now)
    except Exception as exc:  # noqa: BLE001 — strict: malformed is invalid, never an error
        log.debug("attestation not verified: %s", type(exc).__name__)
        return None, "malformed"


def _verify(token: object, keys: Mapping[str, Ed25519PublicKey], *, bot_id: str, username: str,
            now: float) -> tuple[Claim | None, str]:
    claim, why = _verify_jws(token, keys, typ=TYP, now=now,
                             parse=lambda payload, kid: _claim(payload, kid) or "bad claims")
    if claim is None:
        return None, why
    if claim.bot_id != bot_id:
        return None, "bot_id mismatch"
    if claim.username != username:
        return None, "username mismatch"
    return claim, ""


def _verify_jws(token: object, keys: Mapping[str, Ed25519PublicKey], *, typ: str, now: float,
                parse: Callable[[Mapping[str, Any], str], _T | str]) -> tuple[_T | None, str]:
    """The checks every registrar-signed compact JWS of type `typ` gets: its
    shape, the header (EdDSA, `typ`, no `crit`, a pinned kid), the Ed25519
    signature, a JSON payload without duplicate keys whose iat and exp are
    ints with exp > iat, `parse` (the typed claims, or why not), and iat/exp
    against now with SKEW_SEC. (claims, '') or (None, why)."""
    if not keys:
        return None, "no pinned key"
    if not isinstance(token, str) or not token or len(token) > MAX_LEN:
        return None, "malformed"
    parts = token.split(".")
    if len(parts) != 3 or not all(_SEGMENT.fullmatch(p) for p in parts):
        return None, "malformed"
    header = _json(parts[0])
    if header is None:
        return None, "malformed"
    if header.get("alg") != ALG:
        return None, "wrong alg"
    if header.get("typ") != typ:
        return None, "wrong typ"
    if "crit" in header:
        return None, "unknown critical header"
    kid = header.get("kid")
    key = keys.get(kid) if isinstance(kid, str) else None
    if key is None or not isinstance(kid, str):
        return None, "key not pinned"
    signature = _unb64url(parts[2])
    if signature is None or len(signature) != 64:
        return None, "malformed"
    try:
        key.verify(signature, f"{parts[0]}.{parts[1]}".encode("ascii"))
    except InvalidSignature:
        return None, "bad signature"
    payload = _json(parts[1])
    if payload is None:
        return None, "bad claims"
    iat, exp = _int(payload.get("iat")), _int(payload.get("exp"))
    if iat is None or exp is None or exp <= iat:
        return None, "bad claims"
    claims = parse(payload, kid)
    if isinstance(claims, str):
        return None, claims
    if exp + SKEW_SEC <= now:
        return None, "expired"
    if iat - SKEW_SEC > now:
        return None, "issued in the future"
    return claims, ""


# --- the ask mode of a home (RT-6.25 step 8, ADR-005 phase 2) ------------------

@dataclass(frozen=True)
class ModeRecord:
    """A verified ask-mode record: the mode a human set for a home (in the console
    since 0.115.0, ADR-029; earlier the registrar's `/agent-ask-mode`), and who set it
    (name lower case; `set_by_id` a Mattermost id or `hu:<anchor>`)."""

    channel_id: str
    mode: str
    set_by: str
    set_by_id: str
    set_at_ms: int  # when the human set it, unix ms
    iat: int
    exp: int
    kid: str


def _mode_record(payload: Mapping[str, Any], kid: str) -> ModeRecord | str:
    """The record's claims, typed; why not when one is missing or malformed."""
    channel_id, set_by_id = payload.get("channel_id"), payload.get("set_by_id")
    mode, set_by = payload.get("mode"), _handle(payload.get("set_by"))
    set_at = _int(payload.get("set_at_ms"))
    if not (isinstance(channel_id, str) and _ID.fullmatch(channel_id)
            and isinstance(set_by_id, str) and _SETTER_ID.fullmatch(set_by_id)
            and isinstance(mode, str) and set_by is not None and set_at is not None and set_at > 0):
        return "bad claims"
    if mode not in MODE_MODES:
        return "unsupported mode"
    return ModeRecord(channel_id=channel_id, mode=mode, set_by=set_by, set_by_id=set_by_id,
                      set_at_ms=set_at, iat=payload["iat"], exp=payload["exp"], kid=kid)


def verify_mode(token: object, keys: Mapping[str, Ed25519PublicKey], *, channel_id: str,
                now: float | None = None) -> tuple[ModeRecord | None, str]:
    """The registrar's ask-mode record for the home `channel_id` when it is
    sound (RT-6.25 step 8): a pinned key signed it, EdDSA and the mode type
    (an attestation is refused here, a record by verify), not expired, issued
    not later than now (both with SKEW_SEC), for this home, and a mode the bus
    has (`delegated` is not built). Else (None, why). Never raises."""
    try:
        record, why = _verify_jws(token, keys, typ=MODE_TYP,
                                  now=time.time() if now is None else now, parse=_mode_record)
    except Exception as exc:  # noqa: BLE001 — strict: malformed is invalid, never an error
        log.debug("ask mode record not verified: %s", type(exc).__name__)
        return None, "malformed"
    if record is not None and record.channel_id != channel_id:
        return None, "channel_id mismatch"
    return record, why


# --- the mandate of a home (RT-6.26 step 8, ADR-006 phase 2) -------------------

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class MandateRecord:
    """A verified mandate record: what a human set for the home `channel_id` (in
    the console since 0.115.0, earlier `/agent-mandate`): the coordinator of the channel
    `home` (a channel id) gives tasks and priorities for them there. `until`
    is `YYYY-MM-DD` or empty, `note` free text."""

    channel_id: str
    home: str
    set_by: str
    set_by_id: str
    set_at_ms: int  # when the human set it, unix ms
    until: str
    note: str
    iat: int
    exp: int
    kid: str
    home_name: str = ""  # the home's name, lower case (the bridge's records since gate 6 PR 2c); '' in older ones


def _mandate_record(payload: Mapping[str, Any], kid: str) -> MandateRecord | str:
    """The record's claims, typed; why not when one is missing or malformed."""
    channel_id, home = payload.get("channel_id"), payload.get("home")
    set_by_id, set_by = payload.get("set_by_id"), _handle(payload.get("set_by"))
    set_at, until, note = _int(payload.get("set_at_ms")), payload.get("until", ""), payload.get("note", "")
    home_name = payload.get("home_name", "")
    if not (isinstance(home_name, str) and (not home_name or _HOME_NAME.fullmatch(home_name))):
        return "bad claims"
    if not (isinstance(channel_id, str) and _ID.fullmatch(channel_id)
            and isinstance(home, str) and _ID.fullmatch(home)
            and isinstance(set_by_id, str) and _SETTER_ID.fullmatch(set_by_id)
            and set_by is not None and set_at is not None and set_at > 0
            and isinstance(until, str) and (not until or _DAY.fullmatch(until))
            and isinstance(note, str) and len(note) <= MANDATE_NOTE_MAX):
        return "bad claims"
    return MandateRecord(channel_id=channel_id, home=home, set_by=set_by,
                         set_by_id=set_by_id, set_at_ms=set_at, until=until, note=note,
                         iat=payload["iat"], exp=payload["exp"], kid=kid, home_name=home_name)


def verify_mandate(token: object, keys: Mapping[str, Ed25519PublicKey], *, channel_id: str,
                   now: float | None = None) -> tuple[MandateRecord | None, str]:
    """The registrar's mandate record for the home `channel_id` when it is
    sound (RT-6.26 step 8): a pinned key signed it, EdDSA and the mandate type
    (a mode record or an attestation is refused here), not expired, issued not
    later than now (both with SKEW_SEC), for this home. Else (None, why). Never
    raises."""
    try:
        record, why = _verify_jws(token, keys, typ=MANDATE_TYP,
                                  now=time.time() if now is None else now,
                                  parse=_mandate_record)
    except Exception as exc:  # noqa: BLE001 — strict: malformed is invalid, never an error
        log.debug("mandate record not verified: %s", type(exc).__name__)
        return None, "malformed"
    if record is not None and record.channel_id != channel_id:
        return None, "channel_id mismatch"
    return record, why


# --- the crown of a bridged home (RT-6.26 step 10, RT-6.38; plan B gate 6 PR 2c) -----

@dataclass(frozen=True)
class CrownCandidate:
    """One candidate of a crown record: its NATS name, its owner anchor ('' when the bridge
    found none provable: never a peer) and its latest claim time (when it claimed, not since
    when it holds)."""

    name: str
    owner: str
    since_ms: int


@dataclass(frozen=True)
class CrownRecord:
    """A verified crown record: the bridge's word on who may hold the crown of the home
    `channel_id` (`home`, its name, lower case) over NATS: the qualified claimants in the
    RT-6.38 order (claim time, stream sequence, name), at most CROWN_MAX_CANDIDATES,
    `truncated` when more qualified; none: nobody. The bridge applies no owner rule: the
    reader applies the home's own (lease.standing) with its own trust (mandate._record_holder)."""

    channel_id: str
    home: str
    candidates: tuple[CrownCandidate, ...]
    truncated: bool
    iat: int
    exp: int
    kid: str


def _crown_candidate(value: object) -> CrownCandidate | None:
    if not isinstance(value, dict) or set(value) != {"name", "owner", "since_ms"}:
        return None
    name, owner, since = value["name"], value["owner"], _int(value["since_ms"])
    if not (isinstance(name, str) and _NATS_NAME.fullmatch(name) and isinstance(owner, str)
            and (not owner or _ANCHOR.fullmatch(owner)) and since is not None and since > 0):
        return None
    return CrownCandidate(name=name, owner=owner, since_ms=since)


def _crown_record(payload: Mapping[str, Any], kid: str) -> CrownRecord | str:
    """The record's claims, typed; why not when one is missing or malformed: `candidates` a
    list of at most CROWN_MAX_CANDIDATES objects of exactly `name` (a NATS name), `owner` (an
    anchor or '') and `since_ms` (> 0), no name twice, ordered by since_ms (non-decreasing);
    `truncated` a bool. A record that claims to live longer than CROWN_LIFE_SEC is refused
    too."""
    channel_id, home = payload.get("channel_id"), payload.get("home")
    raw, truncated = payload.get("candidates"), payload.get("truncated")
    if not (isinstance(channel_id, str) and _ID.fullmatch(channel_id)
            and isinstance(home, str) and _HOME_NAME.fullmatch(home)
            and isinstance(raw, list) and len(raw) <= CROWN_MAX_CANDIDATES
            and isinstance(truncated, bool)
            and payload["exp"] - payload["iat"] <= CROWN_LIFE_SEC):
        return "bad claims"
    candidates = tuple(_crown_candidate(c) for c in raw)
    if any(c is None for c in candidates):
        return "bad claims"
    got = [c for c in candidates if c is not None]
    if (len({c.name for c in got}) != len(got)
            or any(a.since_ms > b.since_ms for a, b in itertools.pairwise(got))):
        return "bad claims"
    return CrownRecord(channel_id=channel_id, home=home, candidates=tuple(got),
                       truncated=truncated, iat=payload["iat"], exp=payload["exp"], kid=kid)


def verify_crown(token: object, keys: Mapping[str, Ed25519PublicKey], *, channel_id: str,
                 now: float | None = None) -> tuple[CrownRecord | None, str]:
    """The bridge's crown record for the home `channel_id` when it is sound
    (RT-6.26 step 10): a pinned key signed it, EdDSA and the crown type (a mandate
    or mode record is refused here), not expired, issued not later than now (both
    with SKEW_SEC), for this home. Else (None, why). Never raises."""
    try:
        record, why = _verify_jws(token, keys, typ=CROWN_TYP,
                                  now=time.time() if now is None else now,
                                  parse=_crown_record)
    except Exception as exc:  # noqa: BLE001 — strict: malformed is invalid, never an error
        log.debug("crown record not verified: %s", type(exc).__name__)
        return None, "malformed"
    if record is not None and record.channel_id != channel_id:
        return None, "channel_id mismatch"
    return record, why


# --- the debug setting of a home (RT-6.31, ADR-010 phase 2) ------------------------

@dataclass(frozen=True)
class DebugRecord:
    """A verified debug record: the categories a human switched on for a home
    (in the console since 0.115.0, earlier `/agent-debug`), in canonical order, until when, and
    who set them (name lower case)."""

    channel_id: str
    categories: tuple[str, ...]
    set_by: str
    set_by_id: str
    set_at_ms: int
    until_ms: int  # the setting's end, unix ms; exp is the signature's freshness
    iat: int
    exp: int
    kid: str


def _debug_record(payload: Mapping[str, Any], kid: str) -> DebugRecord | str:
    """The record's claims, typed; why not when one is missing or malformed.
    The categories are checked here, not left to the registrar: a non-empty
    list of distinct known names (`full` is the registrar's word, never a claim)."""
    channel_id, set_by_id = payload.get("channel_id"), payload.get("set_by_id")
    set_by, cats = _handle(payload.get("set_by")), payload.get("categories")
    set_at, until = _int(payload.get("set_at_ms")), _int(payload.get("until_ms"))
    if not (isinstance(channel_id, str) and _ID.fullmatch(channel_id)
            and isinstance(set_by_id, str) and _SETTER_ID.fullmatch(set_by_id)
            and set_by is not None and set_at is not None and set_at > 0
            and until is not None and until > 0):
        return "bad claims"
    if (not isinstance(cats, list) or not cats or not all(isinstance(c, str) for c in cats)
            or len(set(cats)) != len(cats) or not set(cats) <= set(a2a.DEBUG_CATEGORIES)):
        return "bad categories"
    return DebugRecord(channel_id=channel_id,
                       categories=tuple(c for c in a2a.DEBUG_CATEGORIES if c in cats),
                       set_by=set_by, set_by_id=set_by_id, set_at_ms=set_at, until_ms=until,
                       iat=payload["iat"], exp=payload["exp"], kid=kid)


def verify_debug(token: object, keys: Mapping[str, Ed25519PublicKey], *, channel_id: str,
                 now: float | None = None) -> tuple[DebugRecord | None, str]:
    """The registrar's debug record for the home `channel_id` when it is sound
    (RT-6.31 step 2): a pinned key signed it, EdDSA and the debug type (a mode
    or mandate record is refused here), not expired, issued not later than now,
    for this home, and its setting not ended (`until_ms`), each with SKEW_SEC.
    Else (None, why). Never raises."""
    now = time.time() if now is None else now
    try:
        record, why = _verify_jws(token, keys, typ=DEBUG_TYP, now=now, parse=_debug_record)
    except Exception as exc:  # noqa: BLE001 — strict: malformed is invalid, never an error
        log.debug("debug record not verified: %s", type(exc).__name__)
        return None, "malformed"
    if record is not None and record.channel_id != channel_id:
        return None, "channel_id mismatch"
    if record is not None and record.until_ms + SKEW_SEC * 1000 <= now * 1000:
        return None, "ended"
    return record, why


# --- the release record (RT-6.30, ADR-011 phase 3) ------------------------------

@dataclass(frozen=True)
class ReleaseRecord:
    """A verified release record: the release keys the registrar offers
    (`<type> <base64>` each, in its order), the version it names (x.y.z,
    RELEASE_LATEST, or '' for keys only) and, when the record carries them for
    the release notice (plan B piece 14b), its `Needs:` lines, the versions it
    withdraws and the versions it marks Breaking (x.y.z without the v)."""

    signers: tuple[str, ...]
    version: str  # x.y.z without the v, 'latest', or ''
    set_at_ms: int
    iat: int
    exp: int
    kid: str
    needs: tuple[str, ...] = ()
    withdrawn: tuple[str, ...] = ()
    breaking: tuple[str, ...] = ()


def release_key(line: object) -> str | None:
    """`<type> <base64>` of one release key line when it is one: the shape of
    RELEASE_KEY, and a base64 that decodes to an SSH key blob of
    that type, re-encoded in standard base64 so one key has one spelling. None
    otherwise. `set_at_ms` of the record is the registrar's start time and keys
    nothing here."""
    if not isinstance(line, str) or len(line) > 1024 or any(c < " " and c != "\t" for c in line):
        return None
    m = RELEASE_KEY.fullmatch(line.strip())
    if m is None:
        return None
    try:
        blob = base64.b64decode(m[2], validate=True)
    except (binascii.Error, ValueError):
        return None
    name = m[1].encode()
    if blob[:4] != len(name).to_bytes(4, "big") or blob[4:4 + len(name)] != name:
        return None
    return f"{m[1]} {base64.b64encode(blob).decode('ascii')}"  # canonical: one spelling per key


def _release_versions(value: object) -> tuple[str, ...] | None:
    """A list of `v<x.y.z>` names, distinct, as x.y.z; None when it is not."""
    if not isinstance(value, list) or len(value) > RELEASE_SIGNERS_MAX * 2:
        return None
    out: list[str] = []
    for item in value:
        m = _RELEASE_VERSION.fullmatch(item) if isinstance(item, str) else None
        if m is None:
            return None
        out.append(f"{m[1]}.{m[2]}.{m[3]}")
    return tuple(out) if len(set(out)) == len(out) else None


def _release_needs(value: object) -> tuple[str, ...] | None:
    """A list of `Needs:` texts as the record carries them, distinct and at
    most 120 printable characters each; the grammar is checked where the notice
    is built (release.needs_ok), so a record with a bad line gives no notice."""
    if not isinstance(value, list) or len(value) > RELEASE_SIGNERS_MAX * 2:
        return None
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not 0 < len(item) <= 120 or not item.isprintable():
            return None
        out.append(item)
    return tuple(out) if len(set(out)) == len(out) else None


def _release_record(payload: Mapping[str, Any], kid: str) -> ReleaseRecord | str:
    """The record's claims, typed; why not when one is missing or malformed:
    a non-empty list of distinct release keys, an optional `v<x.y.z>` or
    `latest` (that lowercase word exactly, RT-6.30 step 2), and the optional
    notice claims of plan B piece 14b (`needs`, `withdrawn`, `breaking`), each
    strict when present."""
    signers, version, set_at = payload.get("signers"), payload.get("version"), _int(payload.get("set_at_ms"))
    if set_at is None or set_at <= 0:
        return "bad claims"
    if not isinstance(signers, list) or not 0 < len(signers) <= RELEASE_SIGNERS_MAX:
        return "bad signers"
    keys = [release_key(s) for s in signers]
    if any(k is None for k in keys) or len(set(keys)) != len(keys):
        return "bad signers"
    if version is not None and not (isinstance(version, str) and (
            version == RELEASE_LATEST or _RELEASE_VERSION.fullmatch(version))):
        return "bad version"
    needs = _release_needs(payload.get("needs", []))
    if needs is None:
        return "bad needs"
    withdrawn = _release_versions(payload.get("withdrawn", []))
    if withdrawn is None:
        return "bad withdrawn"
    breaking = _release_versions(payload.get("breaking", []))
    if breaking is None:
        return "bad breaking"
    named = RELEASE_LATEST if version == RELEASE_LATEST else (version or "")[1:]
    return ReleaseRecord(signers=tuple(k for k in keys if k), version=named,
                         set_at_ms=set_at, iat=payload["iat"], exp=payload["exp"], kid=kid,
                         needs=needs, withdrawn=withdrawn, breaking=breaking)


def verify_release(token: object, keys: Mapping[str, Ed25519PublicKey],
                   now: float | None = None) -> tuple[ReleaseRecord | None, str]:
    """The registrar's release record when it is sound (RT-6.30 step 2): a
    pinned key signed it, EdDSA and the release type (any other record is
    refused here), not expired and issued not later than now with SKEW_SEC,
    and its claims in shape. Else (None, why). Never raises."""
    now = time.time() if now is None else now
    try:
        return _verify_jws(token, keys, typ=RELEASE_TYP, now=now, parse=_release_record)
    except Exception as exc:  # noqa: BLE001 — strict: malformed is invalid, never an error
        log.debug("release record not verified: %s", type(exc).__name__)
        return None, "malformed"


def _unverified_payload(token: str) -> dict[str, Any] | None:
    """The payload as it is, unchecked: only to tell whether an attestation
    that cannot be verified here names this bot at all."""
    parts = token.split(".") if len(token) <= MAX_LEN else []
    return _json(parts[1]) if len(parts) == 3 and all(_SEGMENT.fullmatch(p) for p in parts) else None


# --- the own session (RT-6.24 steps 1–2) ---------------------------------------

@dataclass(frozen=True)
class Own:
    """What this session's own attestation is worth, and what to warn about."""

    status: str  # VALID, INVALID, UNVERIFIED or NONE
    reason: str = ""
    claim: Claim | None = None
    warnings: tuple[str, ...] = ()
    publish: bool = False  # worth carrying on the HELLO card

    @property
    def label(self) -> str:
        """`valid`, `invalid (<reason>)`, `unverified (no pinned key)` or `none`."""
        return f"{self.status} ({self.reason})" if self.reason else self.status


def own_config(environ: Mapping[str, str] | None = None) -> tuple[str, list[str], str]:
    """What this session sent to the registrar (client._registration_fields):
    the responsible human, the trusted names and the kind."""
    env = os.environ if environ is None else environ

    def get(name: str) -> str:
        return config.env(name, environ=env)

    trusted = [n.strip().lstrip("@") for n in
               (get("CB_TRUSTED_HUMANS") or get("CB_OWNER")).split(",") if n.strip()]
    responsible = get("CB_RESPONSIBLE_HUMAN").strip().lstrip("@") or (
        trusted[0] if trusted else "")
    kind = "autonomous" if get("CB_AGENT_KIND") == "autonomous" else "session"
    return responsible, trusted, kind


def secret_warning(bot: str, owner: str) -> str:
    """The own bot's attestation says `via: secret` (RT-6.24 step 2)."""
    return (f"@{bot} was registered with the shared secret (attestation via secret): its owner "
            f"{'@' + owner if owner else '(none)'} is only claimed: other agents count it only "
            f"where Mattermost's native owner agrees, else they treat @{bot} as foreign; for a "
            f"bound bot put an enrollment token (/agent-token create) into MM_REG_SECRET")


def _compare(bot: str, claim: Claim, environ: Mapping[str, str] | None) -> list[str]:
    """The own claim against the session's configuration: '' where they agree."""
    responsible, trusted, kind = own_config(environ)
    out = []
    if claim.responsible != responsible.lower():
        out.append(f"the attestation of @{bot} names {'@' + claim.responsible if claim.responsible else 'no one'} "
                   f"as responsible, this session {'@' + responsible if responsible else 'no one'}: "
                   f"other agents judge @{bot} by the attestation (ADR-001); this session keeps "
                   f"CB_RESPONSIBLE_HUMAN")
    mine = {n.lower() for n in trusted}
    extra = sorted(set(claim.trusted) - mine)
    missing = [n for n in trusted if n.lower() not in claim.trusted]
    if extra:
        out.append(f"the attestation of @{bot} trusts {', '.join('@' + n for n in extra)}, "
                   f"whom this session does not trust")
    if claim.trusted_cut:
        out.append(f"the attestation of @{bot} lists only part of its trusted names "
                   f"(+{claim.trusted_cut} cut): other owners' agents treat @{bot} as foreign")
    elif missing:
        out.append(f"the attestation of @{bot} lacks {len(missing)} of {len(trusted)} trusted "
                   f"names ({', '.join(missing)}), but this session trusts all of them")
    if claim.kind != kind:
        out.append(f"the attestation of @{bot} says kind {claim.kind}, this session {kind}")
    if claim.via == SECRET:
        out.append(secret_warning(bot, claim.responsible))
    return out


def check_own(token: str, *, bot_id: str, username: str,
              keys: Mapping[str, Ed25519PublicKey] | None = None,
              environ: Mapping[str, str] | None = None, now: float | None = None) -> Own:
    """This session's attestation (MM_BOT_ATTESTATION) against the pinned
    keys, its own bot and its configuration. The configuration stays
    authoritative here: a difference is only a warning (issue #83)."""
    if not token:
        return Own(NONE)
    # A setting with entries but no valid key verifies nothing: invalid, not unverified.
    broken = keys is None and configured()
    keys = pinned() if keys is None else keys
    if not keys and not broken:
        payload = _unverified_payload(token)
        mine = (payload is not None and payload.get("bot_id") == bot_id
                and payload.get("username") == username)
        return Own(UNVERIFIED, "no pinned key", publish=mine)
    claim, why = verify(token, keys, bot_id=bot_id, username=username, now=now)
    if claim is None:
        return Own(INVALID, why, warnings=(
            f"the attestation of @{username} is invalid ({why}): agents with pinned keys "
            f"judge @{username} by its profile; check {KEYS_ENV} and the registrar",))
    return Own(VALID, claim=claim, warnings=tuple(_compare(username, claim, environ)), publish=True)


_started: set[tuple[str, str]] = set()


async def start(client: ChatPort) -> Own:
    """At session start (RT-6.24 steps 1–2): check the own attestation and log
    what differs. It is not written onto the bot's account: Mattermost refuses
    a bot's patch of its own user props with a 403 (measured 2026-11-05), so
    the only carrier left is the HELLO card (a2a). Once per bot and
    attestation; never raises."""
    token = os.environ.get(ENV, "")
    if not token or not client.token:
        return Own(NONE)
    try:
        me = await client.get_me()
        own = check_own(token, bot_id=me.id, username=me.username)
        key = (me.id, hashlib.sha256(token.encode()).hexdigest())
        if key in _started:
            return own
        for w in own.warnings:
            log.warning("own attestation: %s", w)
        log.info("own attestation: %s", own.label)
        _started.add(key)
        return own
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — the bus works without it
        log.warning("own attestation not checked: %s", exc)
        return Own(NONE)
