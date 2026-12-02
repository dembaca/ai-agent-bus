"""Files an agent attaches to its posts (RT-6.33, ADR-012).

The bytes an agent sends come from a confined path: the shell sends them
to the hook API (`POST /v1/files`, read by curl with the agent's own
rights), the `attach` tool carries a small text in its argument, and,
since the plan B cutover removed the host side (RT-6.18 step 15, #474),
the `attach` tool also reads a **path** the agent names — confined to the
workspace and the temp directory (the harness's own permission rules bound
the agent, never a server, so the confinement is the boundary, with and
without corral; ADR-012 amendment, drafted) and opened through a
per-component `O_NOFOLLOW` walk from an allowed root, so a parent swapped
for a symlink cannot hand the read a file outside them. The deny list is
best effort: the server's own files — the state directory, the login
store and its locks, wherever the environment puts them (`XDG_STATE_HOME`,
`HOME`) — are checked by identity, entries and subdirectories alike, and
never attached; a text file is scanned for credentials and refused by line
number. The confinement bounds where a file may come from; it does not
decide whether its content is safe to post.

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


# Where a path may come from (#508's review, the high): the workspace (the
# one the server keys on — CLAUDE_PROJECT_DIR / CB_WORKSPACE / the client's
# roots / the cwd) and the temp directory, with and without corral: the
# harness's own permission rules bound the agent, never a server, so without
# them a path could reach a file the agent may not read (a key, a config
# outside the workspace). The confinement is the boundary.
def _allowed_dirs() -> list[Path]:
    import os as _os
    import tempfile

    from . import session_file

    dirs = [Path(session_file.workspace()[0])]
    # only the environment's own temp dir: without TMPDIR a shared /tmp is
    # not the agent's, and Python's fallback to the cwd is never allowed
    if _os.environ.get("TMPDIR") or _os.environ.get("TEMP") or _os.environ.get("TMP"):
        dirs.append(Path(tempfile.gettempdir()))
    return [d.resolve() for d in dirs if d]


def _under(path: Path, directory: Path) -> bool:
    """Whether `path` lies inside `directory`, by whole components (never a
    string prefix, so /state is not under /state-2)."""
    return directory == path or directory in path.parents


# A private key block: PEM or OPENSSH (the server's error-line detector has
# no need of it; a file's content does — #508's review, point 6).
# A private or PGP key block and an NKey seed (#508's third read, 3).
_KEY_BLOCK = re.compile(r"-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----")
_NKEY_SEED = re.compile(r"^SU[A-Za-z0-9]{54}")
# Credentials a word need not name: a JWT, an AWS key id, a GitHub token,
# a Slack token, a bearer, an `sk-` key, a `.netrc` line.
_JWT = re.compile(r"ey[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_AWS_KEY = re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}")
_GH_TOKEN = re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{20,}")
_SLACK = re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9]{20,}")
_BEARER = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/-]{16,}")
_NETRC = re.compile(r"(?i)^(?:password|login)\s+\S")
# The word half of the server's own detector (`_SECRETISH`), tuned to
# `key=value` shapes for a file's content (#508's third read, 3): prose
# that merely names a concept ("the design of the page") passes; a line
# that assigns one does not, and a JSON key is an assignment too.
_ASSIGNED = re.compile(r"(?i)(?:token|secret|password|passwd|pwd|credential|"
                      r"authorization|api_key|apikey|access_key|private_key|"
                      r"client_secret|mm_auth|enrollment)\s*[:=]\s*[\x21-\x7e]"
                      r"|\"(?:password|secret|token|credential|api_key|"
                      r"client_secret|access_key)\"\s*:\s*\"")
# A userinfo URL (the server's detector has the same; a password in a URL),
# anchored on the scheme so a long lowercase line costs one pass (2).
_USERINFO = re.compile(r"[a-z][a-z0-9+.-]*://[^\s/@]+@")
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
    for no, line in enumerate(text.splitlines(), start=1):
        if len(line.encode("utf-8", "ignore")) > _SCAN_LINE_MAX:
            return no  # too long to scan: refused, never passed
        if (_ASSIGNED.search(line) or _KEY_BLOCK.search(line) or _JWT.search(line)
                or _AWS_KEY.search(line) or _GH_TOKEN.search(line)
                or _SLACK.search(line) or _BEARER.search(line)
                or _NETRC.match(line) or _NKEY_SEED.match(line)
                or _USERINFO.search(line)):
            return no
    return None


def _open_root(d: Path) -> int | None:
    """An allowed root opened for the walk (#508's third read, the root):
    opened `O_DIRECTORY|O_NOFOLLOW` at its resolved name, and its identity
    — `(st_dev, st_ino)` — compared with the resolved name's stat. A root
    replaced by a symlink (TMPDIR or CB_WORKSPACE pointing at `~/.ssh`) is
    refused: the open raises ELOOP, or the identity differs, and None comes
    back. The walk starts from this fd, so the root cannot be swapped under
    it either."""
    try:
        st = os.stat(d, follow_symlinks=False)
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            os.close(fd)
            return None  # the root changed between the stat and the open
        return fd
    except OSError:
        os.close(fd)
        return None


def _open_confined(resolved: Path, allowed: list[Path]) -> int | None:
    """Open the resolved file through a per-component walk with `O_NOFOLLOW`
    from an allowed root (#508's review, the race): the root itself is
    opened `O_DIRECTORY|O_NOFOLLOW` and pinned by identity (`_open_root`),
    and every component below it is opened relative to its parent's dir_fd
    and refuses to be a symlink, so a parent — the root included — swapped
    between the resolve and the open cannot hand the read a file outside the
    allowed roots; it raises ELOOP or ENOENT instead. None when the resolved
    path lies in no allowed root, or the root is not what it resolved to
    (the caller refuses)."""
    for d in allowed:
        try:
            rel = resolved.relative_to(d)
        except ValueError:
            continue
        parts = list(rel.parts)
        if not parts:
            return None  # the root itself is no file
        dirfd = _open_root(d)
        if dirfd is None:
            return None
        try:
            for part in parts[:-1]:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                              | os.O_CLOEXEC, dir_fd=dirfd)
                os.close(dirfd)
                dirfd = nxt
            return os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
                           | os.O_CLOEXEC, dir_fd=dirfd)
        finally:
            os.close(dirfd)
    return None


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


async def read_file(path: str) -> tuple[str, bytes]:
    """A file the agent names by `path`, read by this server inside its own
    sandbox (#474, ADR-012 amendment): (base name, bytes) of a regular file
    within FILE_MAX, else NotAllowed with the reason. The whole read runs in
    a thread, so a hung mount or a slow disk stalls no tool (#508's review).

    The confinement is the boundary: the resolved path must lie in the
    workspace or the temp directory, under corral as well. The deny list
    holds the server's own files — the state directory, the login store,
    the key store's overflow, wherever the environment puts them — and is
    checked **by identity** (each denied dir's entries' device and inode
    against the opened file's), so neither a case variant of a path (APFS)
    nor a hardlink reaches around it. The file is opened with O_NONBLOCK
    and O_NOFOLLOW on the resolved name, and fstat — a regular file within
    FILE_MAX — decides before a byte is read, so the check-then-open race
    closes too. A text file that holds what looks like a credential is
    refused by line number."""
    raw = Path(path).expanduser()
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:  # does not exist, or a loop of symlinks
        raise NotAllowed(f"path {path[:60]!r} does not name a file: {type(exc).__name__}") from exc
    if not resolved.is_file():
        raise NotAllowed(f"path {path[:60]!r} is no regular file")
    allowed = _allowed_dirs()
    from . import session_file

    if any(session_file.too_broad(str(d)) for d in allowed):
        # the confinement is the boundary: a workspace of / or the home
        # directory is no workspace, and a path would reach everything
        raise NotAllowed("no workspace to confine a path to; set CB_WORKSPACE")
    if not any(_under(resolved, d) for d in allowed):
        raise NotAllowed(f"path {path[:60]!r} lies outside the workspace "
                         "and the temp directory")
    denied = _denied_dirs()
    for d in denied:
        if _under(resolved, d):
            raise NotAllowed(f"path {path[:60]!r} is the bus's own state and is refused")
    import anyio

    def _open_and_check() -> tuple[bytes, str]:
        import stat as stat_mod

        # the per-component walk opens exactly the resolved path or fails;
        # a parent swapped for a symlink since the resolve raises here
        fd = _open_confined(resolved, allowed)
        if fd is None:
            raise NotAllowed(f"path {path[:60]!r} lies outside the workspace "
                             "and the temp directory")
        try:
            st = os.fstat(fd)
            if not stat_mod.S_ISREG(st.st_mode):
                raise NotAllowed(f"path {path[:60]!r} is no regular file")
            if st.st_size > FILE_MAX:
                raise NotAllowed(f"the file is over {FILE_MAX // 2**20} MB")
            # identity, best effort: a file of a denied dir (or its subdirs,
            # bounded) with the opened device and inode is the same file —
            # a case variant, a hardlink
            for d in denied:
                for est in _denied_identities(d):
                    if (est.st_dev, est.st_ino) == (st.st_dev, st.st_ino):
                        raise NotAllowed(f"path {path[:60]!r} is the bus's own "
                                         "state and is refused")
            data = os.read(fd, FILE_MAX + 1)
            if len(data) > FILE_MAX:
                raise NotAllowed(f"the file is over {FILE_MAX // 2**20} MB")
            line = _looks_secret(data)
            if line is not None:
                raise NotAllowed(f"the file's line {line} looks like a credential")
            return data, str(resolved)
        finally:
            os.close(fd)

    try:
        data, real = await anyio.to_thread.run_sync(_open_and_check)  # the walk opened exactly this
    except NotAllowed:
        raise
    except OSError as exc:  # a race, or a permission the sandbox denies
        raise NotAllowed(f"path {path[:60]!r} could not be read: {type(exc).__name__}") from exc
    return os.path.basename(real), data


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
