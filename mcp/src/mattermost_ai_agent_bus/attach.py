"""Files an agent attaches to its posts (RT-6.33, ADR-012).

The bytes an agent sends come from the server's outbox (ADR-012's outbox,
the owner's decision of 2026-12-02): the shell sends them to the hook API
(`POST /v1/files`, read by curl with the agent's own rights), the `attach`
tool carries a small text in its argument, and its `path` argument takes a
**plain file name** in the outbox (`.mm-outbox/<session>.<random>/` below
the workspace, `outbox.py`), into which the agent's own shell copies the
file — never a path the agent names. The server reads only what the
agent's own shell put there: with corral the sandbox bounds what can be
attached; without corral the reach is that of the agent's shell, the same
as `mm-agent-post.sh --file` today — a read deny rule or an ignore file
does not bind `cp`, so no text may say it does. The credential scan is
the only guard on content. The deny list is a best-effort backstop: the
server's own files —
the state directory, the login store and its locks, wherever the
environment puts them (`XDG_STATE_HOME`, `HOME`) — are checked by
identity, entries and subdirectories alike, and never attached; a text
file is scanned for credentials and refused by line number.

Before anything goes to Mattermost the bytes are checked here: the type by
its magic bytes, never by the name (PNG, JPEG, GIF, WebP, PDF; a text type
only as valid UTF-8 without NUL), the name's extension must say the same
type, and the name is cut to a plain base name. SVG is refused (it can carry
script). The upload is remembered for this server, in memory: a post takes
only ids this server uploaded, not used yet, within PENDING_SEC, at most
POST_MAX per post, in the post's channel.
"""

from __future__ import annotations

import os
import re
import time
import unicodedata
from pathlib import Path
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:
    from .port import ChatPort

# The most one file may hold (the hook API refuses a longer body before it
# reads it); Mattermost's own MaxFileSize may be lower and refuses then.
FILE_MAX = 10 * 1024 * 1024
# The most the attach tool's text may hold, in UTF-8 bytes: it costs tokens.
TEXT_MAX = 100 * 1024
# A file name is cut to this many characters, its extension kept.
NAME_MAX = 100
# An upload a post may take this long; an older one is forgotten.
PENDING_SEC = 3600
# Files per post (Mattermost's own limit) and uploads remembered at once.
POST_MAX = 10
PENDING_MAX = 50

# Extension -> the type the bytes must have.
TYPES = {"png": "png", "jpg": "jpeg", "jpeg": "jpeg", "gif": "gif", "webp": "webp", "pdf": "pdf",
         "txt": "text", "md": "text", "csv": "text", "tsv": "text", "json": "text",
         "log": "text", "yaml": "text", "yml": "text"}
_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF87a", "gif"),
          (b"GIF89a", "gif"), (b"%PDF-", "pdf"))
_ID = re.compile(r"[a-z0-9]{26}")


class NotAllowed(ValueError):
    """The file may not go out; the text says why, for the agent."""


def sniff(data: bytes) -> str:
    """The type by the bytes: png, jpeg, gif, webp, pdf, text (valid UTF-8
    without NUL), or '' (none of these)."""
    for magic, kind in _MAGIC:
        if data.startswith(magic):
            return kind
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if b"\x00" in data:
        return ""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    return "text"


def clean_name(name: str) -> str:
    """A plain base name: no directory, no control or format characters,
    at most NAME_MAX characters with the extension kept; NotAllowed when
    nothing usable is left."""
    base = re.split(r"[/\\]", name)[-1]
    base = "".join(ch for ch in base if unicodedata.category(ch)[0] not in "CZ" or ch == " ").strip()
    stem, dot, ext = base.rpartition(".")
    if not dot or not stem.strip(" .") or not ext:
        raise NotAllowed(f"file name {name[:40]!r}: a name with an extension, e.g. chart.png")
    if len(base) > NAME_MAX:
        base = stem[:NAME_MAX - len(ext) - 1].rstrip() + "." + ext
    return base


def check(name: str, data: bytes) -> tuple[str, str]:
    """(clean name, type) of a file that may go out, else NotAllowed."""
    clean = clean_name(name)
    ext = clean.rpartition(".")[2].lower()
    if not data:
        raise NotAllowed("the file is empty")
    if len(data) > FILE_MAX:
        raise NotAllowed(f"the file is over {FILE_MAX // 2**20} MB")
    if ext == "svg":
        raise NotAllowed("SVG is refused: it can carry script; render it as PNG")
    want = TYPES.get(ext)
    if want is None:
        raise NotAllowed(f".{ext} is not allowed: {', '.join(sorted(TYPES))}")
    got = sniff(data)
    if got != want:
        what = f"a {got} file" if got else "no allowed type (binary, or not UTF-8)"
        raise NotAllowed(f"{clean} is named .{ext} but its bytes are {what}")
    return clean, want


@dataclass(frozen=True)
class Upload:
    """A file this server uploaded and no post has taken yet."""

    file_id: str
    name: str
    channel_id: str
    size: int
    at: float


_pending: dict[str, Upload] = {}


# The deny list of `read_file` (#474, ADR-012 amendment): the server's own
# files, wherever the environment puts them (XDG_STATE_HOME, HOME) — the
# state directory (session files, endpoint keys, per-bot files), the login
# store (the refresh token, the nkey seed, its locks) and the key store's
# overflow. Resolved before it is compared, so an env override counts too.
def _denied_dirs() -> list[Path]:
    from . import session_file
    from . import keystore

    dirs = [session_file.state_dir()]
    try:
        dirs.append(keystore.store_directory())
    except Exception:  # noqa: BLE001 — unreadable: deny nothing less
        pass
    try:
        from . import login

        store = login.default_store()
        for attr in ("directory", "overflow"):
            d = getattr(store, attr, None)
            if isinstance(d, (str, Path)):
                dirs.append(Path(d))
    except Exception:  # noqa: BLE001 — the store's own choice may fail early
        pass
    return [d.resolve() for d in dirs if d]


# A private key block: PEM or OPENSSH (the server's error-line detector has
# no need of it; a file's content does — #508's review, point 6).
# A private or PGP key block and an NKey seed (#508's third read, 3).
_KEY_BLOCK = re.compile(r"-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----")
_NKEY_SEED = re.compile(r"^SU[A-Za-z0-9]{54}")
# Credentials a word need not name: a JWT, an AWS key id, a GitHub token,
# a Slack token, a bearer, an `sk-` key, a `.netrc` line.
# The JWT with a left boundary (the crown's delta read, 1): without it the
# pattern restarts at every `ey` and 10 MiB of 4 KiB lines costs a minute.
_JWT = re.compile(r"(?<![A-Za-z0-9_-])ey[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_AWS_KEY = re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}")
_GH_TOKEN = re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{20,}")
_SLACK = re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}"
                      r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9][A-Za-z0-9-]{19,}")
_BEARER = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/-]{16,}")
# A .netrc line on its own is exactly two tokens (fcae45's read: a plain
# sentence beginning with one of the words is no credential); inline, the
# machine/account/macdef/default context carries the password word.
_NETRC = re.compile(r"(?i)^\s*(?:password|login)\s+\S+\s*$"
                     r"|^\s*(?:machine|account|macdef|default)\b.*\b(?:password|login)\s+\S")
# The word half of the server's own detector (`_SECRETISH`), tuned to
# `key=value` shapes for a file's content (#508's third read, 3): prose
# that merely names a concept ("the design of the page") passes; a line
# that assigns one does not, and a JSON key is an assignment too.
_ASSIGNED = re.compile(r"(?i)(?:token|secret|secret_key|refresh_token|password|passwd|"
                      r"pwd|credential|authorization|api_key|apikey|access_key|"
                      r"private_key|client_secret|mm_auth|enrollment)\s*[:=]\s*[\x21-\x7e]"
                      r"|\"(?:password|secret|token|refresh_token|credential|api_key|"
                      r"client_secret|access_key|secret_key)\"\s*:\s*\"")
# A userinfo URL (a password in a URL), anchored on `://` alone with a
# bounded run: the crown's delta read measured the case-insensitive scheme
# match restarting at every character — 85 s for 10 MiB of plain lines —
# where this form is one pass, and `://` catches the upper-case
# HTTPS://user:pw@ exactly as the lower-case one (1).
_USERINFO = re.compile(r"://[^\s/@]{1,256}@")
# Each line is scanned at this many bytes: a longer line is refused as
# unscannable rather than passed or ground the scan to a halt (2).
_SCAN_LINE_MAX = 4096


def _looks_secret(data: bytes) -> int | None:
    """The first line of a text file that holds what looks like a credential
    (#508's reviews, 3): a `key=value` shape (the server's own keyword list,
    tuned to assignments — prose like "the design of the page uses a token
    bucket" passes), a JSON key, a userinfo URL, a private or PGP key block,
    an NKey seed, a bare JWT, an AWS key id, a GitHub token, a Slack token,
    a bearer, a `.netrc` line; each line is scanned at `SCAN_LINE_MAX` bytes
    and a longer line is refused as unscannable, never passed. Binary types
    are not scanned: only their magic bytes decide them (check). The refusal
    names the line, never the content."""
    if sniff(data) != "text":
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if text.startswith("\ufeff"):
        text = text[1:]  # a BOM is an editor's mark, never a credential's shield
    for no, line in enumerate(text.splitlines(), start=1):
        if len(line.encode("utf-8", "ignore")) > _SCAN_LINE_MAX:
            return no  # too long to scan: refused, never passed
        if _secret_in_line(line):
            return no
    return None


def _secret_in_line(line: str) -> bool:
    """Whether one scanned line holds what looks like a credential (the
    pattern half of _looks_secret, split for the ratchet's gate)."""
    return bool(_ASSIGNED.search(line) or _KEY_BLOCK.search(line) or _JWT.search(line)
                or _AWS_KEY.search(line) or _GH_TOKEN.search(line)
                or _SLACK.search(line) or _BEARER.search(line)
                or _NETRC.match(line) or _NKEY_SEED.match(line)
                or _USERINFO.search(line))


def _denied_identities(d: Path, depth: int = 0) -> "Iterator[os.stat_result]":
    """The stat of every entry of a denied dir and, bounded, of its
    subdirectories (#508's review, low: the identity check covers them
    too; the state dir is flat today, so the walk is cheap and bounded)."""
    try:
        entries = list(os.scandir(d))
    except OSError:
        return
    for e in entries:
        try:
            yield os.stat(e.path, follow_symlinks=False)
        except OSError:
            continue
        if e.is_dir(follow_symlinks=False) and depth < 2:
            yield from _denied_identities(Path(e.path), depth + 1)


async def read_file(session: str, name: str) -> tuple[str, bytes, str]:
    """A file the agent names by `name` in this server's outbox (#474,
    ADR-012's outbox): (base name, bytes, the outbox's path) of a regular
    file within FILE_MAX, else NotAllowed with the reason. The whole read
    runs in a thread, so a hung mount or a slow disk stalls no tool.

    The outbox is the boundary (`outbox.hold`): a fresh directory per
    server start, opened by its own descriptor, a plain file name only,
    `O_NOFOLLOW` relative to that descriptor, `st_nlink == 1`, within the
    outbox's bounds (nothing is attached while it holds more than
    `outbox.FILES_MAX` files or `outbox.BYTES_MAX` bytes). The deny list
    holds the server's own files — the state directory, the login store,
    the key store's overflow, wherever the environment puts them — and is
    checked **by identity** (each denied dir's entries' device and inode
    against the opened file's), so neither a case variant of a path (APFS)
    nor a hardlink reaches around it, best effort. A text file that holds
    what looks like a credential is refused by line number. The file is
    removed after the read and after every refusal (the invalid name
    never): nothing lingers."""
    from . import outbox

    import anyio

    def _checked_data(fd: int, what: str) -> bytes:
        """The opened file's bytes, after the identity backstop, the link
        hurdle and the size read (#521's boundary read, M3/L1)."""
        st = os.fstat(fd)
        # the identity backstop first, so a hardlink of the server's own
        # state is named as such and not only as a file with other names
        for d in _denied_dirs():
            for est in _denied_identities(d):
                if (est.st_dev, est.st_ino) == (st.st_dev, st.st_ino):
                    raise NotAllowed(f"{what} is the bus's own "
                                     "state and is refused")
        if st.st_nlink != 1:
            raise NotAllowed(f"{what} has other names in the file "
                             "system and is refused")
        data = b""
        while len(data) <= FILE_MAX:
            chunk = os.read(fd, FILE_MAX + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > FILE_MAX:
            raise NotAllowed(f"the file is over {FILE_MAX // 2**20} MB")
        return data

    def _read() -> tuple[bytes, str]:
        # the whole read — the hold, the bounds, the open, the scan and the
        # removal — runs in the thread (L1: a huge outbox stalls no tool),
        # and every refusal removes the named file (M3): nothing lingers.
        try:
            box = outbox.hold(session)
        except outbox.NotAllowed as exc:
            raise NotAllowed(str(exc)) from exc
        try:
            files, total = outbox.bounds(box.fd)
            if files > outbox.FILES_MAX:
                raise NotAllowed(f"the outbox holds {files} files and attaches nothing "
                                 f"over {outbox.FILES_MAX}: empty it")
            if total > outbox.BYTES_MAX:
                raise NotAllowed(f"the outbox holds {total // 2**20} MB and attaches nothing "
                                 f"over {outbox.BYTES_MAX // 2**20} MB: empty it")
            fd = outbox.open_file(box, name)
            try:
                data = _checked_data(fd, f"{name[:40]!r}")
                line = _looks_secret(data)
                if line is not None:
                    raise NotAllowed(f"the file's line {line} looks like a credential")
                return data, str(box.path)
            finally:
                os.close(fd)
        except outbox.NotAllowed:
            raise  # the wrapper below names it; the finally has removed it
        except OSError as exc:  # a race, or a permission the sandbox denies
            raise NotAllowed(f"{name[:60]!r} could not be read: {type(exc).__name__}") from exc
        finally:
            # the file is removed after the read and after every refusal
            # (M3): nothing lingers. An invalid name is never unlinked.
            outbox.remove(box, name)

    try:
        data, where = await anyio.to_thread.run_sync(_read)
    except outbox.NotAllowed as exc:  # hold's refusal, or the open's
        raise NotAllowed(str(exc)) from exc
    return name, data, where


def _prune(now: float) -> None:
    for fid in [f for f, u in _pending.items() if now - u.at > PENDING_SEC]:
        del _pending[fid]
    while len(_pending) > PENDING_MAX:
        del _pending[next(iter(_pending))]  # the oldest first


async def upload(client: ChatPort, name: str, data: bytes, channel_id: str) -> dict[str, Any]:
    """Check the file, upload it to the channel and remember it (RT-6.33
    steps 2 to 4): {file_id, name, type, size, channel}. NotAllowed before
    anything is sent; Mattermost's refusal (too large, no permission) raises
    as the adapter raises it."""
    clean, kind = check(name, data)
    info = await client.upload_file(channel_id, clean, data)
    now = time.time()
    _pending[info.id] = Upload(info.id, info.name or clean, channel_id, info.size or len(data), now)
    _prune(now)
    return {"file_id": info.id, "name": info.name or clean, "type": kind,
            "size": info.size or len(data), "channel": channel_id}


def take(ids: list[str], channel_id: str = "") -> tuple[list[Upload], str]:
    """The uploads a post may carry, taken from the store, and '' — or [] and
    why not, nothing taken: more than POST_MAX, an id this server did not
    upload, one used already or older than PENDING_SEC, or one in another
    channel than `channel_id` (the post's; '' skips that check). give_back()
    returns them when the post fails."""
    ids = list(dict.fromkeys(i.strip() for i in ids if i.strip()))
    if len(ids) > POST_MAX:
        return [], f"files: at most {POST_MAX} per post"
    _prune(time.time())
    for fid in ids:
        up = _pending.get(fid)
        if not _ID.fullmatch(fid) or up is None:
            return [], (f"file {fid[:30]}: not an upload of this session waiting for a post "
                        f"(used, older than {PENDING_SEC // 60} min, more than {PENDING_MAX} "
                        "uploads since, or never uploaded here); upload it again")
        if channel_id and up.channel_id != channel_id:
            return [], (f"file {fid} was uploaded to channel {up.channel_id}, the post goes to "
                        f"{channel_id}: upload it again with channel {channel_id}")
    return [_pending.pop(fid) for fid in ids], ""


def give_back(uploads: list[Upload]) -> None:
    """A post that failed leaves its files usable again."""
    for up in uploads:
        _pending.setdefault(up.file_id, up)
