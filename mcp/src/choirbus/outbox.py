"""The server's outbox: the one directory an attached file may come from.

`attach(path=…)` reads no path the agent names (#474, ADR-012's outbox, the
owner's decision of 2026-12-02): the agent's own shell copies the file into
a directory this server makes for the session, and the tool takes a plain
file name in it. The server reads only what the agent's own shell put
there: with corral the sandbox bounds what can be attached; without
corral the reach is that of the agent's shell, the same as
`choirbus-post.sh --file` today — a read deny rule or an ignore file
does not bind `cp`, so no text may say it does. The credential scan is
the only guard on content. Nothing may promise more.

The directory is never adopted (the plan read, #508 review): a fresh
`<workspace>/.choirbus-outbox/<session>.<random>/` per server start, made with
`mkdirat` relative to a workspace descriptor, opened
`O_DIRECTORY|O_NOFOLLOW` and proven a directory of this uid and empty
before anything is read from it, with a `.gitignore` holding `*` so no
copied file is picked up by a `git add -A` (kept out of it, not
uncommittable: a `git clean -fdx` removes the directory, and the next
read makes a fresh one). The parent `.choirbus-outbox/` gets one of its own
when the server makes it (#648), so a stale sibling never shows as
untracked either; the server writes into no ignore file of the workspace's
own. Before 0.113.0 the parent was `.mm-outbox/`: an old one is left as it
is, never read, swept or adopted. Stale siblings of the same session are emptied
at the next start — plain files of this uid only, anything else stays. A
directory that exists and is not the server's is refused, never adopted.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import secrets
import stat as stat_mod
import threading
import time
from pathlib import Path

from . import session_file

# The most one file may hold, as attach.FILE_MAX: the read bound and the
# upload bound are the same, or a file would read and then not go out.
FILE_MAX = 10 * 1024 * 1024
# The outbox sits under the workspace, its name fixed so the agent's shell
# can be told where to copy (#474).
DIR_NAME = ".choirbus-outbox"  # #648: `.mm-outbox` before 0.113.0, left alone
# The marker the server writes into every outbox it makes: the first line
# of the ignore file. A directory without it is not adopted.
_MARKER = b"# choirbus outbox: server-owned, do not edit\n"
# What the ignore file holds besides the marker: everything, so no copied
# file is picked up by a git add -A (RT-6.33 step 1).
_IGNORE = b"*\n"
# The outbox's bounds, a refusal rule (the plan read): while it holds
# more than this many files (the marker not counted) or this many bytes,
# nothing is attached from it.
FILES_MAX = 10
BYTES_MAX = 50 * 1024 * 1024
# A sibling younger than this is left alone by the sweep (M4): a second
# start of the same session may have just made it and hold its lock.
FRESH_SEC = 60

_held: "Outbox | None" = None
_make_lock = threading.Lock()


class NotAllowed(ValueError):
    """The outbox cannot be used; the text says why, for the agent."""


class Outbox:
    """The server's held outbox directory: its descriptor and its path, the
    path what the agent's shell is told to copy into, and the descriptor of
    its marker ignore file, flocked for this server's life so a second
    server of the same session name leaves it alone (a stale sibling is
    emptied only when its ignore file is free)."""

    def __init__(self, fd: int, path: Path, lock_fd: int) -> None:
        self.fd = fd
        self.path = path
        self.lock_fd = lock_fd


def _clean_key(session: str) -> str:
    """A session's name as a directory part of the outbox: the first 12
    hex characters of SHA-256 of the lower-cased name, so no name is a
    prefix of another's (M4 of the boundary read: `sess` and `sess.2` must
    never share a sweep) and no long name is truncated into another's."""
    return hashlib.sha256(session.lower().encode()).hexdigest()[:12]


def name_ok(name: str) -> bool:
    """A plain file name of the outbox: not empty, no separator, no parent,
    and no dot-name — the marker ignore file is the server's, and a name
    that must not be unlinked is refused before anything opens."""
    if not name or "/" in name or name in (".", "..") or name.startswith(".") or "\x00" in name:
        return False
    try:
        name.encode("utf-8")  # a lone surrogate is no plain name (L: raw errors)
    except UnicodeEncodeError:
        return False
    return True


def _marker_fd(rootfd: int, key: str) -> tuple[int, str, int] | None:
    """A fresh `<session>.<random>` directory below `rootfd`, proven a
    directory of this uid and **empty**, with the marker ignore file written
    and flocked into it alone — the never-adopt rule: only a directory this
    just made and holds is read. Returns (fd, name, the ignore file's fd,
    held locked); None when the workspace refuses."""
    for _ in range(8):  # a taken name costs a new random part, nothing else
        name = f"{key}.{secrets.token_hex(4)}"  # 8 hex: _sibling's exact form
        try:
            os.mkdir(name, 0o700, dir_fd=rootfd)
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                return None
            continue
        fd = _open_dir(rootfd, name)
        if fd is None:
            continue
        if not _plain_empty(fd):
            os.close(fd)
            continue
        try:
            ign = os.open(".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL
                          | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        except OSError:
            os.close(fd)
            continue
        try:
            os.write(ign, _MARKER + _IGNORE)
            fcntl.flock(ign, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(ign)
            os.close(fd)
            continue
        return fd, name, ign
    return None


def _root_ignore(rootfd: int) -> None:
    """The parent's own ignore file (#648): `*`, so nothing below `.choirbus-outbox/`
    shows as untracked, a stale sibling's leftovers neither. Made only where none is
    (`O_EXCL`, never followed, never rewritten); one that is there, or cannot be
    made, is left as it is, and the outbox works without it (each session directory
    has its own)."""
    try:
        fd = os.open(".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=rootfd)
    except OSError:
        return
    try:
        os.write(fd, _MARKER + _IGNORE)
    except OSError:
        pass
    finally:
        os.close(fd)


def _sibling(name: str, key: str) -> bool:
    """The exact form of this session's outbox directories (M4):
    `<key>.<8 hex>`, nothing else — a prefix match would also take another
    session whose name extends this one's."""
    part = name.split(".")
    return (len(part) == 2 and part[0] == key
            and len(part[1]) == 8 and all(c in "0123456789abcdef" for c in part[1]))


def _open_dir(dirfd: int, name: str) -> int | None:
    """`name` below `dirfd` opened as a directory without following a
    symlink (ELOOP on one), None when it refuses."""
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                       dir_fd=dirfd)
    except OSError:
        return None


def _plain_empty(fd: int) -> bool:
    """The opened directory is this uid's and holds nothing (never adopt)."""
    try:
        st = os.fstat(fd)
        return (stat_mod.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()
                and st.st_mode & 0o077 == 0 and not os.listdir(fd))
    except OSError:
        return False


def _stale(rootfd: int, key: str, mine: str) -> None:
    """Empty the stale siblings of this session at the start (the plan
    read): a directory that opens without following and belongs to this uid
    loses its plain files and is removed; anything else — a symlink,
    another owner's — stays, and so does what cannot be emptied: it costs
    space, never reach."""
    try:
        names = os.listdir(rootfd)
    except OSError:
        return
    for name in names:
        if name == mine or not _sibling(name, key):
            continue
        try:
            if os.stat(name, dir_fd=rootfd, follow_symlinks=False).st_mtime > time.time() - FRESH_SEC:
                continue  # just made (a second start racing this one): left alone
        except OSError:
            continue
        fd = _open_dir(rootfd, name)
        if fd is None:
            continue
        try:
            if _live_elsewhere(fd):
                continue  # a second server of this session still runs
            if os.fstat(fd).st_uid != os.geteuid():
                continue
            _plain_sweep(fd)
            try:
                os.rmdir(name, dir_fd=rootfd)
            except OSError:
                pass  # not empty after all (raced, or held): stays
        finally:
            os.close(fd)


def _live_elsewhere(fd: int) -> bool:
    """The sibling's marker ignore file is flocked: another live server of
    the same session name holds it, and its files are not this start's to
    empty (fcae45's point 4)."""
    try:
        ign = os.open(".gitignore", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    except OSError:
        return False  # no marker (never made one, or replaced): not ours, swept
    try:
        fcntl.flock(ign, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(ign, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        os.close(ign)


def _plain_sweep(fd: int) -> None:
    """Unlink the plain files below the opened descriptor, directories and
    what refuses left in place."""
    try:
        entries = os.listdir(fd)
    except OSError:
        return
    for entry in entries:
        try:
            if stat_mod.S_ISDIR(os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode):
                continue
        except OSError:
            continue
        try:
            os.unlink(entry, dir_fd=fd)
        except OSError:
            pass


def hold(session: str) -> Outbox:
    """This server's outbox for `session`, made on the first use (the plan
    read): a fresh one per server start, kept for the process's life, made
    anew when its directory was removed meanwhile (`git clean -fdx`).
    Raises NotAllowed when the workspace or the outbox cannot be made or
    opened — `path` is then off for this server; a session never fails over
    it."""
    global _held
    with _make_lock:
        if _held is not None and _held_still_there(_held):
            return _held
        if _held is not None:
            for fd in (_held.fd, _held.lock_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass
            _held = None
        box = _make(session)
        _held = box  # None marks "off" only within this call; a later one retries
        return box


def _held_still_there(box: Outbox) -> bool:
    """The held outbox is still a directory of the file system (a
    `git clean -fdx` removed it when it is not): `st_nlink == 0` says so on
    Linux, and its name gone says so everywhere. A name that now holds
    something else leaves the held descriptor reading its own files only
    (fail closed), never a fresh directory's."""
    try:
        st = os.fstat(box.fd)
    except OSError:
        return False
    if not stat_mod.S_ISDIR(st.st_mode) or st.st_nlink == 0:
        return False
    try:
        st = os.stat(box.path, follow_symlinks=False)
    except OSError:
        return False
    held = os.fstat(box.fd)
    return (st.st_dev, st.st_ino) == (held.st_dev, held.st_ino)  # L3: a recreated path is not ours


def _make(session: str) -> Outbox:
    ws = Path(session_file.workspace()[0]).resolve()
    if session_file.too_broad(str(ws)):
        raise NotAllowed("no workspace to hold the outbox in; set CB_WORKSPACE")
    key = _clean_key(session)
    try:
        wsfd = os.open(ws, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise NotAllowed(f"the workspace {ws} cannot be opened; path is off: "
                         f"{type(exc).__name__}") from exc
    try:
        try:
            os.mkdir(DIR_NAME, 0o700, dir_fd=wsfd)
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                raise NotAllowed(f"the outbox cannot be made below {ws}: "
                                 f"{type(exc).__name__}") from exc
        rootfd = _open_dir(wsfd, DIR_NAME)
        if rootfd is None:
            raise NotAllowed(f"{ws / DIR_NAME} is no plain directory of the workspace "
                             "(a symlink?); path is off")
        _root_ignore(rootfd)
        try:
            made = _marker_fd(rootfd, key)
            if made is None:
                raise NotAllowed(f"the outbox cannot be made below {ws / DIR_NAME}; "
                                 "path is off")
            fd, name, lock_fd = made
            try:
                _stale(rootfd, key, name)
            except OSError:
                pass
            return Outbox(fd, ws / DIR_NAME / name, lock_fd)
        finally:
            os.close(rootfd)
    finally:
        os.close(wsfd)


def bounds(fd: int) -> tuple[int, int]:
    """(files, bytes) the outbox holds, the marker not counted — the refusal
    rule is the caller's: while it holds more than FILES_MAX files or
    BYTES_MAX bytes, nothing is attached from it. The walk stops at
    FILES_MAX + 1 files: a huge outbox costs no full listing (L4)."""
    files, total = 0, 0
    try:
        it = os.scandir(fd)
    except OSError:
        return FILES_MAX + 1, BYTES_MAX + 1  # unreadable: the bound refuses
    with it:
        for entry in it:
            if entry.name == ".gitignore":
                continue
            files += 1
            if files > FILES_MAX:
                return files, total  # already over: the reason is the count
            try:
                total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                pass  # unreadable still counts as a file
    return files, max(total, 0)


def open_file(box: Outbox, name: str) -> int:
    """The outbox's `name` opened for reading (the plan read): a plain name
    only, `O_NONBLOCK|O_NOFOLLOW` relative to the held descriptor, a regular
    file within FILE_MAX. The `st_nlink == 1` hurdle is the caller's, after
    its identity backstop. NotAllowed when any of it fails; the descriptor
    is the caller's to close."""
    if not name_ok(name):
        raise NotAllowed(f"{name[:40]!r} is no plain file name in the outbox "
                         f"{box.path}: copy the file there, name only")
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                     dir_fd=box.fd)
    except OSError as exc:
        raise NotAllowed(f"{name[:40]!r} is not in the outbox {box.path} "
                         f"(copy it there first): {type(exc).__name__}") from exc
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            raise NotAllowed(f"{name[:40]!r} is no regular file")
        if st.st_size > FILE_MAX:
            raise NotAllowed(f"the file is over {FILE_MAX // 2**20} MB")
        return fd
    except NotAllowed:
        os.close(fd)
        raise
    except OSError:
        os.close(fd)
        raise NotAllowed(f"{name[:40]!r} could not be opened") from None


def remove(box: Outbox, name: str) -> None:
    """The outbox's `name` gone after the upload or the refusal (the plan
    read): nothing lingers. An invalid name is never unlinked; a missing
    one is already gone."""
    if not name_ok(name):
        return
    try:
        os.unlink(name, dir_fd=box.fd)
    except OSError:
        pass
