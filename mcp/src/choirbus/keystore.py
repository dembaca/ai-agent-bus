"""Where the host's login keeps its secrets (RT-6.34, ADR-014 points 7 and 9).

A store holds three named values: the Keycloak refresh token, the login cooldown
beside it (`cooldown_entry`), and the nkey seed. `Ephemeral` keeps them in
memory only; `HostFile` keeps each in a file of its own, mode 0600, in a `login/`
directory (mode 0700). A file that is a symlink, not the user's own, or readable
by group or world is refused, never read. `MacKeychain` and `SecretTool` keep
them in the system keychain (macOS Keychain, libsecret), one generic password per
entry under the service `SERVICE`, account = the entry name.

`default()` picks the store the login uses (#154, decision 10). Under corral
always the 0600 file in the sandbox's own home. Else the choice of the host's
first start, kept in a marker beside the file store: the system keychain where
one answers a read (or, with nothing to read, a write) probe within
`PROBE_TIMEOUT`, else the 0600 file in the host's state directory. The marker
says "file" before the probe runs, so a probe that fails or hangs never runs
again there (one whose start was ended runs once more), and a second entry says
why the file (`info()`, for bus_info); on macOS no probe runs where no keychain
can answer (no default keychain, or `$HOME` not the user's own home). Every store
locks with flock on lock files in its 0700 directory, a keychain having no
locks, so sessions on one host renew one at a time. `migrate_from` moves the
entries of an earlier store into the chosen one.

Nothing here logs or raises a value: errors name the store entry, never its
content, and a value never travels in an argument vector, the environment or a
temporary file outside the store (a keychain gets it on the tool's stdin).
"""

from __future__ import annotations

import base64
import binascii
import copy
import fcntl
import hashlib
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, Self

from . import session_file

log = logging.getLogger(__name__)

NKEY_SEED = "nkey_seed"
# The keychain's service of every entry this release writes; the account is the entry name.
# The rename to Choirbus (#356) flipped it from "mm-agent-bus-login" in its second step.
SERVICE = "choirbus-login"
# Every service name of the login's entries, newest first (#356). A read looks under the one
# this release writes first, then under the others, so a release that writes the new one and
# one that writes the old one find each other's entries; reading the written one first leaves
# no shadow to plant under a name nothing writes yet. The old one is read until 0.113.0 (proposed).
SERVICES = ("choirbus-login", "mm-agent-bus-login")
# How long a keychain call may take: one that hangs (a locked keychain's dialog,
# a sandbox that denies the Mach lookup) is killed and counts as an error.
OP_TIMEOUT = 10.0
PROBE_TIMEOUT = 3.0
# How long `security default-keychain` may take before the choice (RT-6.34 step 8).
DEFAULT_KEYCHAIN_TIMEOUT = 2.0
_NAME_RE = re.compile(r"^[a-z_]{1,40}$")


def refresh_entry(issuer: str, client_id: str, human: str) -> str:
    """The entry of one refresh token: its name carries a hash of the issuer,
    the client and the human (letters only, as entry names are), so a token of
    another realm, client or person is never the one found."""
    raw = "\0".join((issuer.rstrip("/"), client_id, human.strip().casefold()))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    return "refresh_" + "".join(chr(ord("a") + int(c, 16)) for c in digest)


def cooldown_entry(issuer: str, client_id: str, human: str) -> str:
    """The entry of one person's login cooldown: after a failed approval no new
    device approval may start for a while, and a restart is a new process.

    It sits beside the refresh token rather than inside it, because the token
    entry is rewritten on every refresh and would lose the mark (login.py).
    """
    return "cool_" + refresh_entry(issuer, client_id, human)[len("refresh_"):]


class KeyStoreError(Exception):
    """A stored value that must not be read or written; the message names the
    entry and the reason, never a value."""


class KeyStore(Protocol):
    def load(self, name: str) -> str | None:
        """The value stored under `name`; None when there is none."""
        ...

    def save(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...

    def try_lock(self, name: str) -> object | None:
        """Take the lock of entry `name` without blocking: a handle, or None
        when another holder (process or object) has it."""
        ...

    def unlock(self, handle: object) -> None: ...


class Ephemeral:
    """In memory only: gone with the process (the nkey is new per process)."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._locked: set[str] = set()

    def try_lock(self, name: str) -> object | None:
        if name in self._locked:
            return None
        self._locked.add(name)
        return name

    def unlock(self, handle: object) -> None:
        self._locked.discard(str(handle))

    def load(self, name: str) -> str | None:
        return self._values.get(name)

    def save(self, name: str, value: str) -> None:
        self._values[name] = value

    def delete(self, name: str) -> None:
        self._values.pop(name, None)

    def __repr__(self) -> str:
        return f"Ephemeral(entries={sorted(self._values)})"


class HostFile:
    """One 0600 file per entry in a 0700 directory of the host's state."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory if directory is not None else session_file.host_state_dir() / "login"

    def __repr__(self) -> str:
        return f"HostFile({str(self.directory)!r})"

    def _path(self, name: str) -> Path:
        if not _NAME_RE.fullmatch(name):
            raise KeyStoreError("invalid store entry name")
        return self.directory / name

    def _check_dir(self, *, create: bool) -> bool:
        """The directory is ours, not a link, 0700. False when absent (and not created)."""
        d = self.directory
        if create:
            d.parent.mkdir(parents=True, exist_ok=True)
            try:
                session_file.judge_written(d.parent)  # before login/ is made in it (#356)
            except OSError as exc:
                raise KeyStoreError(exc.strerror or "the state folder is refused") from None
            try:
                os.mkdir(d, 0o700)
            except FileExistsError:
                pass
        try:
            st = os.lstat(d)
        except FileNotFoundError:
            return False
        if why := session_file.dir_problem(st, 0):  # a link, not a directory, another user's
            raise KeyStoreError(f"the login directory {why}")
        if st.st_mode & 0o077:
            if not create:
                raise KeyStoreError("the login directory is readable by group or world")
            os.chmod(d, 0o700)  # ours and created by an earlier version or umask: tighten it
        return True

    def load(self, name: str) -> str | None:
        path = self._path(name)
        if not self._check_dir(create=False):
            return None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError:  # ELOOP for a symlink, among others
            raise KeyStoreError(f"{name}: not readable (a symlink?)") from None
        try:
            if why := session_file.file_problem(os.fstat(fd)):  # the copy's rule too (#356)
                raise KeyStoreError(f"{name}: {why}")
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as fh:
                return fh.read(65536).strip() or None
        finally:
            os.close(fd)

    def save(self, name: str, value: str) -> None:
        path = self._path(name)
        if not value:
            raise KeyStoreError(f"{name}: an empty value is not stored")
        self._check_dir(create=True)
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=f".{name}.")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(value)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)  # a symlink in its place is replaced, never followed
            self._fsync_dir()
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _fsync_dir(self) -> None:
        fd = os.open(self.directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def delete(self, name: str) -> None:
        path = self._path(name)
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        self._fsync_dir()

    def try_lock(self, name: str) -> object | None:
        """flock on a lock file of its own per entry, so that processes of one
        OS user take turns at load, refresh and store. Never blocks."""
        path = self._path(name).with_name(f".{name}.lock")
        self._check_dir(create=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None  # another holder: the caller tries again
        except OSError:
            os.close(fd)
            raise  # no locking here at all (ENOLCK on NFS or SMB): the caller goes on without
        return fd

    def unlock(self, handle: object) -> None:
        if isinstance(handle, int):
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                os.close(handle)


# --- the system keychain ----------------------------------------------------


@dataclass(frozen=True)
class Ran:
    """What a keychain tool returned; its output may hold a value, so no repr."""
    code: int
    out: bytes = field(repr=False, default=b"")
    err: bytes = field(repr=False, default=b"")


Runner = Callable[[Sequence[str], "bytes | None", float], Ran]


def run(argv: Sequence[str], stdin: bytes | None, timeout: float) -> Ran:
    """Run a keychain tool: `stdin` is its whole input (never the MCP server's
    own stdin), killed after `timeout`. The error names the tool only and is
    raised outside the handler, so the timeout's partial output is in no
    exception's context."""
    tool = os.path.basename(argv[0])
    failure = ""
    try:
        p = subprocess.run(list(argv), input=stdin,
                           stdin=subprocess.DEVNULL if stdin is None else None,
                           capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        failure = "timed out"
    except OSError:
        failure = "cannot run"
    if failure:
        raise KeyStoreError(f"{tool}: {failure}")
    return Ran(p.returncode, p.stdout, p.stderr)


_SERVICE_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


class _Keychain:
    """The shared part: entry names, locks in a 0700 directory, the timeout."""

    DEFAULT_TOOL = ""

    def __init__(self, lock_dir: Path, tool: str | None = None, *, runner: Runner = run,
                 service: str = SERVICE, timeout: float = OP_TIMEOUT) -> None:
        if not _SERVICE_RE.fullmatch(service):
            raise KeyStoreError("invalid keychain service name")
        self._locks = HostFile(lock_dir)
        self.tool = tool or self.DEFAULT_TOOL
        self.service = service
        # Writes go to `service`; a read looks under it first, then under the other SERVICES
        # when `service` is the one this release writes (#356), else under `service` alone.
        self.read_services: tuple[str, ...] = (
            (service, *(s for s in SERVICES if s != service)) if service == SERVICE else (service,))
        self.timeout = timeout
        self._run = runner

    def __repr__(self) -> str:
        return f"{type(self).__name__}(service={self.service!r}, locks={str(self._locks.directory)!r})"

    def _under(self, service: str) -> Self:
        """This store, its items under `service` (the locks and the overflow shared)."""
        twin = copy.copy(self)
        twin.service = service
        twin.read_services = (service,)
        return twin

    def _readers(self) -> list[Self]:
        """The store under each service a read looks at, in that order."""
        return [self if s == self.service else self._under(s) for s in self.read_services]

    def _shadows(self) -> list[Self]:
        """The names newer than the one written (SERVICES), where this store reads more than
        one: a saved value removes its entry there, so no stale or planted value waits under a
        name a later release reads first. Never an older name, which a release still reads."""
        if self.service not in SERVICES or len(self.read_services) == 1:
            return []
        return [self._under(s) for s in SERVICES[:SERVICES.index(self.service)]]

    @staticmethod
    def _check(name: str) -> str:
        if not _NAME_RE.fullmatch(name):
            raise KeyStoreError("invalid store entry name")
        return name

    @staticmethod
    def _check_value(name: str, value: str) -> None:
        if not value:
            raise KeyStoreError(f"{name}: an empty value is not stored")

    def exists(self, name: str) -> bool:
        """Whether the keychain has entry `name`, without printing its value."""
        raise NotImplementedError

    def load(self, name: str) -> str | None:
        raise NotImplementedError

    def save(self, name: str, value: str) -> None:
        raise NotImplementedError

    def delete(self, name: str) -> None:
        raise NotImplementedError

    def try_lock(self, name: str) -> object | None:
        """flock on `<lock dir>/.<name>.lock`, the same file a HostFile of
        that directory takes, so every store of one host takes turns."""
        return self._locks.try_lock(name)

    def unlock(self, handle: object) -> None:
        self._locks.unlock(handle)


# errSecItemNotFound, as `security` exits with it
_MAC_NOT_FOUND = 44
# `security -i` reads lines into a buffer of its own; stay well below it.
_MAC_MAX_LINE = 4000


class MacKeychain(_Keychain):
    """The macOS Keychain through `/usr/bin/security`: generic passwords.

    A write goes as one command line on the stdin of `security -i`, never on
    its argv, and is read back: `security -i` does not report a failed
    command in its exit status. The value is stored base64-encoded, so any
    text survives the command line and the tool's printing of it.

    A value too long for one such line goes to a 0600 file in `overflow/` of
    the lock directory instead (a warning names the entry), and its keychain
    item is removed; a read looks there first. Refresh tokens and seeds fit.
    """

    DEFAULT_TOOL = "/usr/bin/security"

    def __init__(self, lock_dir: Path, tool: str | None = None, **kw: Any) -> None:
        super().__init__(lock_dir, tool, **kw)
        self._overflow = HostFile(lock_dir / "overflow")

    def _find(self, name: str, *extra: str) -> Ran:
        return self._run([self.tool, "find-generic-password", "-s", self.service,
                          "-a", self._check(name), *extra], None, self.timeout)

    def exists(self, name: str) -> bool:
        return any(store._exists_item(name) for store in self._readers())

    def _exists_item(self, name: str) -> bool:
        r = self._find(name)  # no -w: attributes only, never the value
        if r.code in (0, _MAC_NOT_FOUND):
            return r.code == 0
        raise KeyStoreError(f"{name}: keychain read failed (exit {r.code})")

    def load(self, name: str) -> str | None:
        self._check(name)
        long_value = self._overflow.load(name)
        if long_value is not None:
            return long_value
        for store in self._readers():
            if (value := store._load_item(name)) is not None:
                return value
        return None

    def _load_item(self, name: str) -> str | None:
        """The keychain item alone, past the overflow file."""
        r = self._find(name, "-w")
        if r.code == _MAC_NOT_FOUND:
            return None
        if r.code != 0:
            raise KeyStoreError(f"{name}: keychain read failed (exit {r.code})")
        try:
            return base64.b64decode(r.out.strip(), validate=True).decode("utf-8") or None
        except (binascii.Error, UnicodeDecodeError):
            raise KeyStoreError(f"{name}: not a value of this store") from None

    def _delete_item(self, name: str) -> None:
        r = self._run([self.tool, "delete-generic-password", "-s", self.service, "-a", name],
                      None, self.timeout)
        if r.code not in (0, _MAC_NOT_FOUND):
            raise KeyStoreError(f"{name}: keychain delete failed (exit {r.code})")

    def save(self, name: str, value: str) -> None:
        self._check(name)
        self._check_value(name, value)
        data = base64.b64encode(value.encode("utf-8")).decode("ascii")
        line = (f"add-generic-password -U -s {self.service} -a {name} -l {self.service} "
                f"-w {data}\n")
        if len(line) > _MAC_MAX_LINE:
            log.warning("key store: %s is too long for the keychain, kept in the 0600 file", name)
            self._overflow.save(name, value)
            for store in self._readers():
                store._delete_item(name)
            return
        r = self._run([self.tool, "-i"], line.encode("ascii"), self.timeout)
        if r.code != 0 or self._load_item(name) != value:
            raise KeyStoreError(f"{name}: keychain write failed")  # a long value kept stays
        self._overflow.delete(name)
        for store in self._shadows():
            _lift(name, store._delete_item)

    def delete(self, name: str) -> None:
        self._check(name)
        self._overflow.delete(name)
        for store in self._readers():
            store._delete_item(name)


def _lift(name: str, delete: Callable[[str], None]) -> None:
    """Remove a saved entry's older twin under a service read before the written one (#356).
    A failure leaves the save standing: a warning names the entry, never a value."""
    try:
        delete(name)
    except KeyStoreError as exc:
        log.warning("key store: %s saved, its entry under the newer service not removed (%s)", name, exc)


class SecretTool(_Keychain):
    """libsecret (GNOME Keyring, KWallet's Secret Service) through `secret-tool`,
    the value on its stdin. A missing item is exit 1 with nothing on stderr."""

    DEFAULT_TOOL = "/usr/bin/secret-tool"

    def _attrs(self, name: str) -> list[str]:
        return ["service", self.service, "account", self._check(name)]

    def _lookup(self, name: str) -> Ran | None:
        r = self._run([self.tool, "lookup", *self._attrs(name)], None, self.timeout)
        if r.code == 1 and not r.err.strip():
            return None
        if r.code != 0:
            raise KeyStoreError(f"{name}: secret service read failed (exit {r.code})")
        return r

    def exists(self, name: str) -> bool:
        # secret-tool has no lookup without the value: it reaches this pipe and is dropped
        return any(store._lookup(name) is not None for store in self._readers())

    def load(self, name: str) -> str | None:
        for store in self._readers():
            r = store._lookup(name)
            if r is None:
                continue
            try:
                value = r.out.decode("utf-8").strip() or None
            except UnicodeDecodeError:
                raise KeyStoreError(f"{name}: not a value of this store") from None
            if value is not None:
                return value
        return None

    def save(self, name: str, value: str) -> None:
        attrs = self._attrs(name)
        self._check_value(name, value)
        r = self._run([self.tool, "store", "--label", f"{self.service} {name}", *attrs],
                      value.encode("utf-8"), self.timeout)
        if r.code != 0:
            raise KeyStoreError(f"{name}: secret service write failed (exit {r.code})")
        for store in self._shadows():
            _lift(name, store._clear)

    def delete(self, name: str) -> None:
        for store in self._readers():
            store._clear(name)

    def _clear(self, name: str) -> None:
        r = self._run([self.tool, "clear", *self._attrs(name)], None, self.timeout)
        if r.code != 0 and not (r.code == 1 and not r.err.strip()):
            raise KeyStoreError(f"{name}: secret service delete failed (exit {r.code})")


# --- which store ------------------------------------------------------------

# The marker in store_directory() that keeps the choice of the first start, so
# a keychain that is locked or slow at one start does not split the sessions
# of a host between the file and the keychain.
BACKEND_ENTRY = "store_backend"
_KEYCHAIN, _FILE = "keychain", "file"
_SECRET_TOOL_PATHS = ("/usr/bin/secret-tool", "/usr/local/bin/secret-tool")


def under_corral(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return bool(env.get("CORRAL_SANDBOX", "").strip())


def store_directory(environ: Mapping[str, str] | None = None, folder: str | None = None) -> Path:
    """The 0700 directory of the file store and of every store's locks: under
    corral (`CORRAL_SANDBOX`) in the sandbox's own home, whose $HOME is the
    sandbox's private one; else `login/` in the host's one per-user state
    directory (`session_file.host_state_dir`, from the process environment).
    `folder`: the state folder's name, by default the one this release writes
    (session_file.STATE_DIR_NAME); carry_login names an older one."""
    env = os.environ if environ is None else environ
    name = folder or session_file.STATE_DIR_NAME
    if under_corral(env):
        home = env.get("HOME") or str(Path.home())
        return Path(home) / ".local" / "state" / name / "login"
    return session_file.state_base() / name / "login"


def carry_login(environ: Mapping[str, str] | None = None) -> list[str]:
    """Once the state folder's name changes (#356), copy the login store of each older
    folder into this release's, once (session_file.copy_dir_once: the source stays for a
    release that still reads it, only a newer source replaces a file); its long values
    (`overflow/`) too. Nothing while this release writes the oldest name, as it does until
    the rename flips session_file.STATE_DIR_NAME. Each entry's copy holds that entry's lock
    (_entry_lock), so a copy never overwrites a refresh written meanwhile. The entries copied."""
    new = store_directory(environ)
    locks = HostFile(new)

    def held(name: str) -> AbstractContextManager[bool]:  # one lock dir for both copies
        return _entry_lock(locks, name)

    done: list[str] = []
    for old in session_file.older_state_names():
        src = store_directory(environ, old)
        if not src.is_dir() or not _login_target(new):
            continue
        done += session_file.copy_dir_once(src, new, held)
        done += session_file.copy_dir_once(src / "overflow", new / "overflow", held)
    return done


@contextmanager
def _entry_lock(locks: HostFile, name: str) -> Iterator[bool]:
    """The lock load, refresh and store take for entry `name` (HostFile.try_lock, the file a
    keychain store of that directory locks too), held around its copy (#356). True when held,
    or where the file system has no locks (the store goes on without them too); False while
    another process holds it: that entry is left, and a refresh it writes is newer anyway."""
    try:
        handle = locks.try_lock(name)
    except (KeyStoreError, OSError):  # a file no entry name locks (the marker), or no locks here
        yield True
        return
    if handle is None:
        yield False
        return
    try:
        yield True
    finally:
        locks.unlock(handle)


def _login_target(new: Path) -> bool:
    """The target `login/` and its state folder exist (0700, made if missing), checked before
    anything is written: the state folder by the rule of the folder this release writes (this
    user's real directory, its group may write it: a shell's `mkdir -p` under umask 002 makes
    it 0775, session_file.written_dir_problem), judged before `login/` is made in it; `login/`
    itself this user's real directory that nobody else can write. A link there would take the
    refresh token behind it."""
    try:
        new.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not session_file.written_dir_problem(new.parent):
            new.mkdir(exist_ok=True, mode=0o700)
    except OSError:
        return False
    if not session_file.written_dir_problem(new.parent) and session_file.trusted_dir(new):
        return True
    log.warning("key store: %s is not this user's own directory: the older login store is not copied", new)
    return False


def _find_tool(name: str) -> str | None:
    """The system's own tool from fixed paths, never one from PATH."""
    paths = ("/usr/bin/security",) if name == "security" else _SECRET_TOOL_PATHS
    return next((p for p in paths if os.access(p, os.X_OK)), None)


def _usable(store: _Keychain) -> bool:
    """Read first: an existing nkey seed item (attributes only) says the
    keychain works. Without one, write, read and remove a worthless value
    under a name of this process's own, so two starts never race on it. Under the
    service it writes alone: the question is whether the keychain answers, not where
    an older entry lies (#356)."""
    store = store._under(store.service)
    try:
        if store.exists(NKEY_SEED):
            return True
        name = "probe_" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(16))
        marker = secrets.token_hex(8)
        store.save(name, marker)
        ok = store.load(name) == marker
        store.delete(name)
    except KeyStoreError as exc:
        log.info("key store: %s not usable (%s), using the 0600 file", store.tool, exc)
        return False
    return ok


@contextmanager
def _choice_lock(directory: Path) -> Iterator[None]:
    """One start at a time chooses (blocking: the other's probe is bounded by
    its timeouts); without flock on this file system, unlocked."""
    HostFile(directory)._check_dir(create=True)
    fd = os.open(directory / f".{BACKEND_ENTRY}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            pass
        yield
    finally:
        os.close(fd)


# Why the host's login uses the file, kept in WHY_ENTRY beside the marker (RT-6.34
# step 8). PROBE_INTERRUPTED is written before a probe and replaced by its outcome:
# found at a start, the start before ended during its probe, and the next one with
# a usable keychain probes once more (PROBE_RETRIED before it, so never twice).
WHY_ENTRY = "store_backend_why"
PROBE_INTERRUPTED = "probe interrupted"
PROBE_RETRIED = "probe interrupted twice"
PROBE_FAILED = "probe failed"
FOREIGN_HOME = "foreign home"
NO_DEFAULT_KEYCHAIN = "no default keychain"
NO_TOOL = "no keychain tool"
MARKER_NOT_REWRITTEN = "keychain answered, marker not rewritten"  # this process only, never on disk
# What a recorded reason may say; anything else read from WHY_ENTRY shows as "recorded",
# so neither bus_info nor the log ever echoes the file's content.
_KNOWN_WHY = frozenset({PROBE_INTERRUPTED, PROBE_RETRIED, PROBE_FAILED, NO_DEFAULT_KEYCHAIN, NO_TOOL})
_OK, _NONE, _UNKNOWN = "ok", "none", "unknown"


def _user_home() -> str:
    """The home directory the user database names for this user (not `$HOME`).
    `pwd` is POSIX only: imported here, so the module still loads on Windows."""
    import pwd
    return pwd.getpwuid(os.getuid()).pw_dir


def _foreign_home(environ: Mapping[str, str] | None, user_home: Callable[[], str]) -> bool:
    """`$HOME` is another directory than the user's own (a corral home,
    `~/.cache/corral/home-*`): macOS has no keychain search list there, and a probe's
    write makes it ask the person for a keychain in a dialog. One directory under two
    spellings (letter case, `/System/Volumes/Data/Users/…`) is the same home."""
    env = os.environ if environ is None else environ
    home = env.get("HOME", "")
    if not home:
        return False
    try:
        own = user_home()
    except (KeyError, OSError):
        return False
    return bool(own) and not _same_dir(Path(home), Path(own))


def _default_keychain(tool: str, runner: Runner) -> tuple[str, str]:
    """What `security default-keychain` says: _OK (it names one), _NONE (a clean answer
    that there is none) or _UNKNOWN (it timed out, could not run or failed otherwise),
    with a detail for the log."""
    try:
        r = runner([tool, "default-keychain"], None, DEFAULT_KEYCHAIN_TIMEOUT)
    except KeyStoreError as exc:
        return _UNKNOWN, str(exc)
    if r.code == 0:
        return (_OK, "") if b'"' in r.out else (_NONE, "")
    if b"could not be found" in r.out + r.err:
        return _NONE, ""
    return _UNKNOWN, f"exit {r.code}"


@dataclass(frozen=True)
class _Checks:
    """The checks before a probe; on Linux none (libsecret answers over the session
    bus, not from `$HOME`)."""
    foreign: Callable[[], bool] = lambda: False
    default_keychain: Callable[[], tuple[str, str]] = lambda: (_OK, "")


def choose(environ: Mapping[str, str] | None = None, *, platform: str = sys.platform,
           runner: Runner = run, find_tool: Callable[[str], str | None] = _find_tool,
           probe_timeout: float = PROBE_TIMEOUT,
           user_home: Callable[[], str] = _user_home) -> KeyStore:
    """The store alone of `_choose`."""
    return _choose(environ, platform=platform, runner=runner, find_tool=find_tool,
                   probe_timeout=probe_timeout, user_home=user_home)[0]


def _choose(environ: Mapping[str, str] | None = None, *, platform: str = sys.platform,
            runner: Runner = run, find_tool: Callable[[str], str | None] = _find_tool,
            probe_timeout: float = PROBE_TIMEOUT,
            user_home: Callable[[], str] = _user_home) -> tuple[KeyStore, str]:
    """The store and why it is the file ('' for a keychain), RT-6.34 step 8.

    Under corral the 0600 file in the sandbox's home, never a keychain (#154
    decision 10). Else what the marker in `store_directory()` recorded; at the first
    start the system keychain if it answers within `probe_timeout`, else the 0600
    file, and the marker records it with its reason (WHY_ENTRY). On macOS no probe
    runs where no keychain can answer: `$HOME` not the user's own, or
    `security default-keychain` naming none. The marker says "file" before any
    probe, so one that fails or times out never runs again in that directory; one
    whose process was ended is tried once more at a start whose checks pass. When
    the lock or the marker cannot be written, the 0600 file of that directory,
    unrecorded, with a warning and without a probe: never an exception."""
    directory = store_directory(environ)
    try:
        carry_login(environ)
    except OSError as exc:  # the copy is a convenience: a store that cannot take it starts empty
        log.warning("key store: the login store of the older state folder was not copied (%s)",
                    type(exc).__name__)
    files = HostFile(directory)
    if under_corral(environ):
        return files, "corral sandbox"
    candidate: _Keychain | None = None
    checks = _Checks()
    if platform == "darwin" and (tool := find_tool("security")):
        candidate = MacKeychain(directory, tool, runner=runner, timeout=probe_timeout)
        mac_tool = tool
        checks = _Checks(foreign=lambda: _foreign_home(environ, user_home),
                         default_keychain=lambda: _default_keychain(mac_tool, runner))
    elif platform.startswith("linux") and (tool := find_tool("secret-tool")):
        candidate = SecretTool(directory, tool, runner=runner, timeout=probe_timeout)
    store: KeyStore
    try:
        store, why = _choose_recorded(files, candidate, checks)
    except OSError as exc:
        log.warning("key store: the choice cannot be recorded (%s), using the 0600 file without it",
                    type(exc).__name__)
        store, why = files, "choice not recorded"
    except KeyStoreError as exc:
        # _check_dir: login/ is a link, not a directory, or another user's. The file
        # store refuses every read and write there too: fail closed, no probe.
        log.warning("key store: the login directory is unusable (%s): the login keeps nothing", exc)
        store, why = files, "login directory unusable"
    if store is files and candidate is not None:
        _warn_file_once(directory, why)
    return store, why


_file_warned = False


def _warn_file_once(directory: Path, why: str) -> None:
    global _file_warned
    if _file_warned:
        return
    _file_warned = True
    log.warning("key store: the login uses the 0600 file in %s although this host has a keychain "
                "tool (%s); entries an earlier start kept in the keychain are not read", directory,
                "chosen at an earlier start" if why == "recorded" else why)


def _load_quiet(files: HostFile, name: str) -> str | None:
    try:
        return files.load(name)
    except KeyStoreError as exc:
        log.warning("key store: %s refused (%s), choosing again", name, exc)
        return None


def _record(files: HostFile, backend: str, why: str) -> None:
    """The reason first: a start ended between the two writes leaves no marker, and
    the next one chooses again."""
    files.save(WHY_ENTRY, why)
    files.save(BACKEND_ENTRY, backend)


def _choose_recorded(files: HostFile, candidate: _Keychain | None,
                     checks: _Checks) -> tuple[KeyStore, str]:
    with _choice_lock(files.directory):
        recorded = _load_quiet(files, BACKEND_ENTRY)
        why = (_load_quiet(files, WHY_ENTRY) or "") if recorded else ""
        if recorded == _KEYCHAIN:
            if candidate is None:
                log.warning("key store: the keychain chosen earlier is gone, using the 0600 file")
                return files, "the keychain chosen earlier is gone"
            if checks.foreign():
                # A state directory shared by another $HOME: this process only, the host's
                # choice stays as it is.
                log.warning("key store: $HOME is not this user's own home, so this process uses "
                            "the 0600 file; the recorded keychain choice stays")
                return files, FOREIGN_HOME
            candidate.timeout = OP_TIMEOUT
            return candidate, ""
        if recorded == _FILE and why != PROBE_INTERRUPTED:
            return files, why if why in _KNOWN_WHY else "recorded"
        retry = recorded == _FILE  # the start before ended during its probe
        if candidate is None:
            _record(files, _FILE, NO_TOOL)
            return files, NO_TOOL
        if checks.foreign():
            # Nothing recorded: a state directory shared with the user's own $HOME is not
            # pinned to the file, and its one more probe after an ended start stays.
            return files, FOREIGN_HOME
        verdict, detail = checks.default_keychain()
        if verdict == _NONE:
            _record(files, _FILE, NO_DEFAULT_KEYCHAIN)
            log.info("key store: %s, using the 0600 file without a keychain probe", NO_DEFAULT_KEYCHAIN)
            return files, NO_DEFAULT_KEYCHAIN
        if verdict == _UNKNOWN:
            # Maybe passing: no write probe, nothing recorded from it; the read-only look
            # may still decide, else the next start tries again.
            log.info("key store: the default keychain is not known (%s), no write probe", detail)
            try:
                seeded = candidate._under(candidate.service).exists(NKEY_SEED)  # as _usable
            except KeyStoreError:
                seeded = False
            if seeded:
                candidate.timeout = OP_TIMEOUT
                files.save(BACKEND_ENTRY, _KEYCHAIN)
                _drop_why(files)
                return candidate, ""
            return files, f"default keychain not known ({detail}), nothing recorded"
        # The file first: a probe that fails or hangs leaves it, and one whose start is
        # ended (macOS showing a dialog) leaves PROBE_INTERRUPTED for one more try.
        _record(files, _FILE, PROBE_RETRIED if retry else PROBE_INTERRUPTED)
        if not _usable(candidate):
            _record(files, _FILE, PROBE_FAILED)
            return files, PROBE_FAILED
        candidate.timeout = OP_TIMEOUT
        try:
            files.save(BACKEND_ENTRY, _KEYCHAIN)
        except (OSError, KeyStoreError) as exc:
            # PROBE_INTERRUPTED again: the next start probes, finds the seed the login
            # keeps there by then with the read-only look, and records the keychain.
            log.warning("key store: the keychain answered but the choice was not rewritten (%s): "
                        "this process uses the keychain, the next start probes again",
                        type(exc).__name__)
            try:
                files.save(WHY_ENTRY, PROBE_INTERRUPTED)
            except (OSError, KeyStoreError):
                pass
            return candidate, MARKER_NOT_REWRITTEN
        _drop_why(files)
        return candidate, ""


def _drop_why(files: HostFile) -> None:
    try:
        files.delete(WHY_ENTRY)
    except (OSError, KeyStoreError):
        pass


_chosen: KeyStore | None = None
_chosen_info: dict[str, str] | None = None
_chosen_lock = threading.Lock()


def default() -> KeyStore:
    """The store the login keeps its refresh token, cooldown and nkey seed in:
    chosen on the first call of a process, the same store after."""
    global _chosen, _chosen_info
    with _chosen_lock:
        if _chosen is None:
            _chosen, why = _choose()
            _chosen_info = {"backend": _backend(_chosen), "why": why}
        return _chosen


def _backend(store: KeyStore) -> str:
    return "keychain" if isinstance(store, _Keychain) else "file" if isinstance(store, HostFile) else "memory"


def info() -> dict[str, str] | None:
    """For bus_info: the login's store (`keychain` or `file`) and why it is the file
    ('' for a keychain); None until the login chose one in this process."""
    return dict(_chosen_info) if _chosen_info is not None else None


def _unwrap(store: KeyStore) -> object:
    """The store behind a wrapper that chooses it late (one with `resolve()`)."""
    seen: object = store
    for _ in range(8):
        resolve = getattr(seen, "resolve", None)
        if not callable(resolve) or isinstance(seen, (HostFile, _Keychain, Ephemeral)):
            break
        seen = resolve()
    return seen


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:  # one of them not there (yet)
        return a.resolve() == b.resolve()


def _same_place(a: KeyStore, b: KeyStore) -> bool:
    x, y = _unwrap(a), _unwrap(b)
    if x is y:
        return True
    if isinstance(x, HostFile) and isinstance(y, HostFile):
        return _same_dir(x.directory, y.directory)
    return (isinstance(x, _Keychain) and isinstance(y, _Keychain) and type(x) is type(y)
            and x.service == y.service)


def migrate_from(old: KeyStore, new: KeyStore, names: Iterable[str]) -> list[str]:
    """Move entries once from `old` to `new`: an entry `new` lacks is copied,
    and every entry `new` then holds is removed from `old`. Each name under
    `new`'s lock; one whose lock another holder has is left for a later call.
    The names moved or cleared. Stores at the same place, also behind a
    wrapper with `resolve()`, are left alone: a move there would delete them."""
    if _same_place(old, new):
        return []
    moved: list[str] = []
    for name in names:
        try:
            handle = new.try_lock(name)
        except OSError:  # no locking on this file system: go on without
            handle = True
        if handle is None:
            continue
        try:
            value = old.load(name)
            if value is None:
                continue
            if new.load(name) is None:
                new.save(name, value)
            if new.load(name) is not None:
                old.delete(name)
                moved.append(name)
        finally:
            if handle is not True:
                new.unlock(handle)
    return moved
