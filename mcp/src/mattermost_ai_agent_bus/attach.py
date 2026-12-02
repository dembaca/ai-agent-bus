"""Files an agent attaches to its posts (RT-6.33, ADR-012).

The bytes an agent sends always come from inside the sandbox: the shell sends
them to the hook API (`POST /v1/files`, read by curl with the agent's own
rights), or the `attach` tool carries a small text in its argument — and,
since the plan B cutover removed the host side (RT-6.18 step 15, #474), the
`attach` tool also reads a **path** the agent names: the server is a child
of the harness inside the same sandbox (under corral) or the same process
user (without it), so it never reads more than the agent itself; the old
rule against opening agent-named paths held a host process outside the
sandbox, and none exists (ADR-012 amendment, drafted). What the rule keeps
is the deny list: the server's own files — the state directory, the login
store and its locks, wherever the environment puts them (`XDG_STATE_HOME`,
`HOME`) — are never attached, so no session file, endpoint key or login
credential leaves through a post. Symlinks are resolved first, so a link
that names a denied file stays denied (`read_file`).

Before anything goes to Mattermost the bytes are checked here: the type by
its magic bytes, never by the name (PNG, JPEG, GIF, WebP, PDF; a text type
only as valid UTF-8 without NUL), the name's extension must say the same
type, and the name is cut to a plain base name. SVG is refused (it can carry
script). The upload is remembered for this server, in memory: a post takes
only ids this server uploaded, not used yet, within PENDING_SEC, at most
POST_MAX per post, in the post's channel.
"""

from __future__ import annotations

import re
import time
import unicodedata
from pathlib import Path
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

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


def _under(path: Path, directory: Path) -> bool:
    """Whether `path` lies inside `directory`, by whole components (never a
    string prefix, so /state is not under /state-2)."""
    return directory == path or directory in path.parents


def read_file(path: str) -> tuple[str, bytes]:
    """A file the agent names by `path`, read by this server inside its own
    sandbox (#474, ADR-012 amendment): (base name, bytes) of a regular file
    within FILE_MAX, else NotAllowed with the reason.

    The deny list: the state directory, the login store and the key store's
    overflow — the server's own session files, endpoint keys and login
    credentials never leave through a post, whatever the environment names.
    Symlinks are resolved first, so a link that names a denied file stays
    denied; a link to a file beside them is fine, since the file it names is
    what is read. A path that is no regular file (a directory, a device, a
    fifo, a socket) is refused; so is one that does not exist.
    """
    raw = Path(path).expanduser()
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:  # does not exist, or a loop of symlinks
        raise NotAllowed(f"path {path[:60]!r} does not name a file: {type(exc).__name__}") from exc
    if not resolved.is_file():
        raise NotAllowed(f"path {path[:60]!r} is no regular file")
    for d in _denied_dirs():
        if _under(resolved, d):
            raise NotAllowed(f"path {path[:60]!r} lies in the bus's own state; "
                             "copy the file out of it first")
    try:
        data = resolved.read_bytes()
    except OSError as exc:  # a race, or a permission the sandbox denies
        raise NotAllowed(f"path {path[:60]!r} could not be read: {type(exc).__name__}") from exc
    if len(data) > FILE_MAX:
        raise NotAllowed(f"the file is over {FILE_MAX // 2**20} MB")
    return resolved.name, data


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
