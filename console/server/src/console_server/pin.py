"""The version pin and its signature check (ADR-015, the addition of 2026-12-03,
point 4 and decided point 2; RT-6.48 step 5).

The administrator pins the release the installation is meant to run: a tag and
its commit (``CB_CONSOLE_PIN_TAG``, ``CB_CONSOLE_PIN_COMMIT``), with the tag
object itself as evidence (``CB_CONSOLE_PIN_TAG_FILE``, the bytes of
``git cat-file tag v<x.y.z>``) and the release keys that may sign it
(``CB_CONSOLE_RELEASE_SIGNERS_FILE``, authorized_keys form). The console checks
it once, at its start, as ``git verify-tag`` would with those keys as its
allowed signers, in Python: the image has no git and no ssh-keygen.

What counts, in this order:

1. the object carries exactly one SSH signature block, at its end, with nothing
   after the block's end line (none: ``unsigned``; anything else wrong with the
   block: ``bad signature``);
2. the block is an SSHSIG of version 1 over the object without the block, in
   the namespace ``git``, hashed with sha256 or sha512, by an ``ssh-ed25519``
   key or a security-key Ed25519 key (``sk-ssh-ed25519``), and the signature
   verifies (else ``bad signature``). For a security key the signed data is
   sha256(application) || flags || counter || sha256(the SSHSIG data), as
   OpenSSH has it. The flags are under the signature and no rule is applied to
   them: ``ssh-keygen -Y verify``, which ``git verify-tag`` runs, accepts a
   signature without the user-presence flag and knows no ``no-touch-required``
   in an allowed-signers file (it refuses the line as an unknown option), so
   neither does this check;
3. the key is one of the release keys (``unknown signer``; also when the keys
   are not set, the file cannot be read, holds no key, or holds a line that is
   not ``<type> <base64> [comment]``: options are refused, none is implemented);
4. the object names the pinned commit as a commit (``commit mismatch``) and the
   pinned tag (``tag mismatch``).

The reason is one of these fixed words, served and shown in the health answer;
the detail goes to the log only. Nothing here falls back to an earlier pin: a
pin that does not verify is not served (ADR-015, point 4).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import re
import struct
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from mattermost_ai_agent_bus import served

log = logging.getLogger("console")

VERIFIED = "verified"
UNSIGNED = "unsigned"
BAD_SIGNATURE = "bad signature"
UNSUPPORTED_KEY = "unsupported key"
UNKNOWN_SIGNER = "unknown signer"
COMMIT_MISMATCH = "commit mismatch"
TAG_MISMATCH = "tag mismatch"
NO_PIN = "no pin"
# the only words a served pin_status or the health answer ever holds
REASONS = (UNSIGNED, BAD_SIGNATURE, UNSUPPORTED_KEY, UNKNOWN_SIGNER, COMMIT_MISMATCH,
           TAG_MISMATCH, NO_PIN)
assert REASONS == served.PIN_REASONS, "one list of reasons on both sides"

ED25519 = "ssh-ed25519"
SK_ED25519 = "sk-ssh-ed25519@" + "openssh.com"
KEY_TYPES = (ED25519, SK_ED25519)
NAMESPACE = b"git"
HASHES = {b"sha256": hashlib.sha256, b"sha512": hashlib.sha512}
BEGIN = b"-----BEGIN SSH SIGNATURE-----\n"
END = b"-----END SSH SIGNATURE-----\n"
TAG_MAX = 64 * 1024          # a tag object; a release's is under 1 KiB
SIGNERS_MAX = 64 * 1024      # the signers file
MAX_SIGNERS = 16             # as the bridge's release signers
# one form for the pin on both sides: the hosts' reader refuses anything else
TAG_RE = served.PIN_TAG_RE
COMMIT_RE = served.PIN_COMMIT_RE
_B64_LINE = re.compile(rb"[A-Za-z0-9+/=]+")


class PinError(Exception):
    """The pin does not verify: ``status`` is one of REASONS, ``detail`` is for
    the log only."""

    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class Pin:
    """The pin as served: tag and commit when verified, else the reason."""

    status: str
    tag: str = ""
    commit: str = ""

    @property
    def verified(self) -> bool:
        return self.status == VERIFIED

    def as_json(self) -> dict[str, Any]:
        if self.verified:
            return {"pin": {"tag": self.tag, "commit": self.commit}}
        return {"pin": None, "pin_status": self.status}

    def health(self) -> str:
        """The health answer's line."""
        if self.verified:
            return "pin: verified"
        if self.status == NO_PIN:
            return "pin: no pin"
        return f"pin: not verified: {self.status}"


# --- the SSH wire form ---------------------------------------------------------------

class _Wire:
    """A cursor over SSH wire data; any shortfall is a bad signature."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.at = 0

    def take(self, n: int) -> bytes:
        if n < 0 or self.at + n > len(self.data):
            raise PinError(BAD_SIGNATURE, "truncated SSH wire data")
        out = self.data[self.at:self.at + n]
        self.at += n
        return out

    def u32(self) -> int:
        value: int = struct.unpack(">I", self.take(4))[0]
        return value

    def string(self) -> bytes:
        return self.take(self.u32())

    def byte(self) -> int:
        return self.take(1)[0]

    def end(self, what: str) -> None:
        if self.at != len(self.data):
            raise PinError(BAD_SIGNATURE, f"{what}: trailing bytes")


def _s(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


@dataclass(frozen=True)
class Key:
    """An Ed25519 key as SSH carries it: its type, the 32 raw bytes and, for a
    security key, its application. ``blob`` is the exact wire form, compared
    whole against the release keys."""

    type: str
    raw: bytes
    application: bytes
    blob: bytes


def parse_key(blob: bytes, refuse: str = BAD_SIGNATURE, other_type: str = "") -> Key:
    """One public key blob; anything but the two Ed25519 types is refused, as
    ``other_type`` when given (a signature by an RSA or ECDSA key reads
    ``unsupported key``), else as ``refuse``."""
    w = _Wire(blob)
    try:
        kind = w.string().decode("ascii")
        if kind not in KEY_TYPES:
            raise PinError(other_type or refuse,
                           f"key type {kind[:40]!r} is not {ED25519} or {SK_ED25519}")
        raw = w.string()
        application = w.string() if kind == SK_ED25519 else b""
        w.end("public key")
    except UnicodeDecodeError:
        raise PinError(refuse, "key type is not ASCII") from None
    except PinError as exc:
        raise PinError(exc.status if exc.status == other_type else refuse, exc.detail) from None
    if len(raw) != 32:
        raise PinError(refuse, "an Ed25519 key holds 32 bytes")
    return Key(kind, raw, application, blob)


# --- the signers file -------------------------------------------------------------

def parse_signers(text: str) -> tuple[Key, ...]:
    """The release keys, authorized_keys form like the bridge's release signers:
    one ``<type> <base64> [comment]`` per line, ``#`` lines and blank lines
    skipped. A line with options (anything before the type) is refused, as is a
    broken key, a key listed twice, more than MAX_SIGNERS keys, or none."""
    keys: list[Key] = []
    for n, line in enumerate(text.split("\n"), 1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        if fields[0] not in KEY_TYPES or len(fields) < 2:
            raise PinError(UNKNOWN_SIGNER, f"signers line {n}: not '<type> <base64> [comment]'"
                           f" with type {ED25519} or {SK_ED25519} (options are refused)")
        try:
            blob = base64.b64decode(fields[1], validate=True)
        except (binascii.Error, ValueError):
            raise PinError(UNKNOWN_SIGNER, f"signers line {n}: key data is not base64") from None
        key = parse_key(blob, UNKNOWN_SIGNER)
        if key.type != fields[0]:
            raise PinError(UNKNOWN_SIGNER, f"signers line {n}: the key is no {fields[0]}")
        if any(k.blob == key.blob for k in keys):
            raise PinError(UNKNOWN_SIGNER, f"signers line {n}: listed twice")
        keys.append(key)
        if len(keys) > MAX_SIGNERS:
            raise PinError(UNKNOWN_SIGNER, f"more than {MAX_SIGNERS} keys")
    if not keys:
        raise PinError(UNKNOWN_SIGNER, "the signers file holds no key")
    return tuple(keys)


# --- the tag object ------------------------------------------------------------------

def split_tag(raw: bytes) -> tuple[bytes, bytes]:
    """The signed payload and the signature's base64, as git splits a tag: the
    payload ends where the line ``-----BEGIN SSH SIGNATURE-----`` starts. The
    block must be the object's last bytes, end with its end line and stand
    alone: no second block and no other armour line in the payload."""
    start = raw.find(b"\n" + BEGIN)
    if start < 0:
        if raw.startswith(BEGIN):
            raise PinError(BAD_SIGNATURE, "a signature with no tag object before it")
        raise PinError(UNSIGNED, "the tag object carries no SSH signature")
    payload, block = raw[:start + 1], raw[start + 1:]
    if b"\n-----BEGIN " in payload or payload.startswith(b"-----BEGIN "):
        raise PinError(BAD_SIGNATURE, "another signature block in the payload")
    if not block.endswith(END):
        raise PinError(BAD_SIGNATURE, "the signature block does not end with its end line"
                       " (trailing bytes or truncated)")
    lines = block[len(BEGIN):-len(END)].split(b"\n")
    if lines[-1] != b"" or any(not _B64_LINE.fullmatch(line) for line in lines[:-1]):
        raise PinError(BAD_SIGNATURE, "the signature block holds a line that is not base64")
    try:
        sshsig = base64.b64decode(b"".join(lines), validate=True)
    except (binascii.Error, ValueError):
        raise PinError(BAD_SIGNATURE, "the signature block is not base64") from None
    return payload, sshsig


@dataclass(frozen=True)
class Sshsig:
    key: Key
    namespace: bytes
    hash_alg: bytes
    signature: bytes


def parse_sshsig(blob: bytes) -> Sshsig:
    """PROTOCOL.sshsig: magic, version 1, key, namespace, reserved (ignored, as
    ssh-keygen ignores it), hash algorithm, signature; nothing after."""
    w = _Wire(blob)
    if w.take(6) != b"SSHSIG" or w.u32() != 1:
        raise PinError(BAD_SIGNATURE, "not an SSHSIG of version 1")
    key = parse_key(w.string(), other_type=UNSUPPORTED_KEY)
    namespace = w.string()
    w.string()                                   # reserved
    hash_alg = w.string()
    signature = w.string()
    w.end("SSHSIG")
    if namespace != NAMESPACE:
        raise PinError(BAD_SIGNATURE, "the signature's namespace is not git")
    if hash_alg not in HASHES:
        raise PinError(BAD_SIGNATURE, "hash algorithm is not sha256 or sha512")
    return Sshsig(key, namespace, hash_alg, signature)


def signed_data(sig: Sshsig, payload: bytes) -> bytes:
    """What the key signed: the SSHSIG preamble over the payload's hash, with an
    empty reserved field (sshsig.c builds it so, whatever the blob carries)."""
    digest = HASHES[sig.hash_alg](payload).digest()
    return b"SSHSIG" + _s(sig.namespace) + _s(b"") + _s(sig.hash_alg) + _s(digest)


def verify_signature(sig: Sshsig, payload: bytes) -> None:
    """The cryptographic check of one SSHSIG over ``payload``."""
    w = _Wire(sig.signature)
    kind = w.string()
    raw = w.string()
    message = signed_data(sig, payload)
    if sig.key.type == SK_ED25519:
        flags = w.byte()
        counter = w.u32()
        message = (hashlib.sha256(sig.key.application).digest() + bytes([flags])
                   + struct.pack(">I", counter) + hashlib.sha256(message).digest())
    w.end("signature")
    if kind != sig.key.type.encode() or len(raw) != 64:
        raise PinError(BAD_SIGNATURE, "the signature's type is not its key's")
    try:
        Ed25519PublicKey.from_public_bytes(sig.key.raw).verify(raw, message)
    except InvalidSignature:
        raise PinError(BAD_SIGNATURE, "the signature does not verify") from None


def header(payload: bytes) -> dict[bytes, bytes]:
    """The tag object's header lines up to the blank line, each name once."""
    fields: dict[bytes, bytes] = {}
    for line in payload.split(b"\n"):
        if not line:
            break
        name, _, value = line.partition(b" ")
        fields[name] = value if name not in fields else b"\0twice"
    return fields


def check_object(payload: bytes, tag: str, commit: str) -> None:
    """The verified object names the pinned commit, as a commit, and the
    pinned tag; a line missing or given twice is a mismatch."""
    fields = header(payload)
    if fields.get(b"object") != commit.encode() or fields.get(b"type") != b"commit":
        raise PinError(COMMIT_MISMATCH, "the tag object does not name the pinned commit as a commit")
    if fields.get(b"tag") != tag.encode():
        raise PinError(TAG_MISMATCH, "the tag object names another tag than the pinned one")


def verify(raw: bytes, signers_text: str, tag: str, commit: str) -> Pin:
    """The whole check over the tag object's bytes; raises PinError."""
    if len(raw) > TAG_MAX:
        raise PinError(BAD_SIGNATURE, f"the tag object is over {TAG_MAX} bytes")
    payload, blob = split_tag(raw)
    sig = parse_sshsig(blob)
    verify_signature(sig, payload)
    keys = parse_signers(signers_text)
    if not any(k.blob == sig.key.blob for k in keys):
        raise PinError(UNKNOWN_SIGNER, "the signing key is not one of the release keys")
    check_object(payload, tag, commit)
    return Pin(VERIFIED, tag, commit)


def _read(path: str, limit: int, status: str, what: str) -> bytes:
    if not path:
        raise PinError(status, f"{what} is not set")
    try:
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except OSError as exc:
        raise PinError(status, f"{what} cannot be read ({type(exc).__name__})") from None
    if len(data) > limit:
        raise PinError(status, f"{what} is over {limit} bytes")
    return data


def load(tag: str, commit: str, tag_file: str, signers_file: str) -> Pin:
    """The pin from the settings, checked once (at the console's start). Never
    raises: a pin that does not verify is a Pin with its reason, the detail in
    the log. No pin set: ``no pin``."""
    if not tag and not commit:
        return Pin(NO_PIN)
    try:
        raw = _read(tag_file, TAG_MAX, UNSIGNED, "CB_CONSOLE_PIN_TAG_FILE")
        try:
            signers = _read(signers_file, SIGNERS_MAX, UNKNOWN_SIGNER,
                            "CB_CONSOLE_RELEASE_SIGNERS_FILE").decode("utf-8")
        except UnicodeDecodeError:
            raise PinError(UNKNOWN_SIGNER, "the signers file is not UTF-8") from None
        pin = verify(raw, signers, tag, commit)
    except PinError as exc:
        log.warning("console: the pin %s is not verified: %s (%s)", tag, exc.status, exc.detail)
        return Pin(exc.status)
    except Exception as exc:  # noqa: BLE001 - fail closed: an unforeseen fault serves no pin
        log.warning("console: the pin %s is not verified: %s (%s)", tag, BAD_SIGNATURE,
                    type(exc).__name__)
        return Pin(BAD_SIGNATURE)
    log.info("console: the pin %s at %s is verified", tag, commit)
    return pin
