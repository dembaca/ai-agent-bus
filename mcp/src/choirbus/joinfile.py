"""The host's own join settings and the mark "fingerprint required" (ADR-028 points 1, 2
and 4; RT-6.51).

They lie in the host's settings directory, ``~/.config/choirbus/``, outside what the agent
can write: the person's command at the host's terminal writes them (``choirbus join``,
joincmd), never the agent, no tool, hook route or post. The home is the one the user
database names (``pwd``), not ``$HOME``: under corral ``$HOME`` is the sandbox's own, so the
command in the person's shell and the MCP server in the sandbox name the same directory,
which the person grants read-only there (``providers.paths.ro``).

- ``join.json``: the join URL, the owner (since 0.116.0 whoever approved the join's own login,
  with its ``sub`` and issuer; before, the name the person typed), and a fingerprint set by
  hand (``--fingerprint``), if any.
- ``join.fingerprint-required``, the mark: with it, a ``tls-only`` from DNS is refused
  (dnsfp, hostsettings), so a forged record cannot switch the comparison off on a host
  joined with a fingerprint required. Anything at its path counts, a link or a directory
  too; a directory this process may not read counts as a mark that cannot be ruled out.

The join URL: ``https://<console address>/join[/<home>][?owner=<username>]``. The console's
address is everything before ``/join`` (scheme, host, port and any path prefix); the home is
one segment; ``?owner=`` only pre-fills the owner at the terminal and decides nothing. No
user, no fragment (a fingerprint never comes with the URL), no other query.
"""
from __future__ import annotations

import errno
import json
import os
import pwd
import re
import secrets
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, parse_qsl, urlsplit

from .served import Refused

DIR_PARTS = (".config", "choirbus")
FILE = "join.json"
MARK = "join.fingerprint-required"
ENV = "CB_JOIN_URL"
FORM = 1
FILE_MAX = 4096
LOGIN_MAX = 512  # a sub or issuer in the file, at most
# a home's name, as the channel directory and NATS take it (natsbus.CHANNEL_RE)
HOME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# a login's username as the trusted list and the login's check compare it: no blank, comma
# or other mark, no leading @ (the trusted list strips one)
OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,254}")
_SEGMENT = re.compile(r"[A-Za-z0-9._~-]+")
# the console's host as the person reads it and as it is fetched, the same: ASCII labels of
# letters, digits and hyphens (an internationalised name in its xn-- form), or an IP literal
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})*|\[[0-9A-Fa-f:.]+\]")


def _home() -> str:
    """The home the user database names for this process's user (not $HOME)."""
    return pwd.getpwuid(os.getuid()).pw_dir


def directory() -> Path:
    """The host's settings directory; NoHome when the user database names none."""
    try:
        home = _home()
    except KeyError:
        raise NoHome("the user database names no home for this user") from None
    return Path(home, *DIR_PARTS)


class NoHome(OSError):
    """The user database names no home (a container's uid without a passwd entry). Never a
    FileNotFoundError: a mark that cannot be looked for is not an absent one (the
    cross-review of #733)."""


def mark_path() -> Path:
    return directory() / MARK


def file_path() -> Path:
    return directory() / FILE


def _errname(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, type(exc).__name__)


def fingerprint_required(environ: Mapping[str, str] | None = None) -> str:
    """'' when the mark is surely absent; else why a fingerprint is required: the mark is
    there, or whether it is there cannot be read (fail closed). Under corral the directory
    itself must be visible: a sandbox that hides a path it was not granted may answer "no
    such file", so only a granted directory without the mark rules it out."""
    from .keystore import under_corral  # the one corral check

    try:
        path = mark_path()
    except OSError as exc:  # no home: the mark cannot be ruled out
        return f"whether the mark {MARK} is there cannot be read ({exc})"
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        if under_corral(environ) and not _visible(path.parent):
            return (f"whether the mark {MARK} is there cannot be read under corral without the "
                    f"read-only grant of ~/.config/choirbus ({type(exc).__name__})")
        return ""
    except OSError as exc:
        return f"whether the mark {MARK} is there cannot be read ({_errname(exc)})"
    return f"the mark {path} says this host was joined with a fingerprint required"


def _exists(path: Path) -> bool:
    try:
        os.lstat(path)
    except OSError:
        return False
    return True


def _visible(folder: Path) -> bool:
    try:
        return os.path.isdir(folder)
    except OSError:
        return False


# --- the join URL ---------------------------------------------------------------------------

@dataclass(frozen=True)
class JoinURL:
    """A join URL as read: the console's address before /join, the home, the owner hint."""

    url: str          # as given, trimmed
    console: str      # https://<host lowercased>[:<port>][/<prefix>]
    home: str = ""
    owner: str = ""   # ?owner=: pre-fills the expected owner at the terminal, decides nothing


def owner_name(text: str) -> str:
    """A username as the person types or the URL gives it; Refused when it is none."""
    name = text.strip()
    if not OWNER_RE.fullmatch(name):
        raise Refused("the owner is a login username: letters, digits, dot, underscore, "
                      "hyphen or @, starting with a letter or digit")
    return name


def _path(path: str) -> tuple[str, str]:
    """(the path prefix before /join, the home) or Refused."""
    segments = path.split("/")[1:] if path.startswith("/") else []
    if segments and segments[-1] == "join":
        prefix, home = segments[:-1], ""
    elif len(segments) >= 2 and segments[-2] == "join" and segments[-1]:
        prefix, home = segments[:-2], segments[-1]
        if not HOME_RE.fullmatch(home):
            raise Refused("the home after /join is a home's name: lower-case letters, digits, "
                          "hyphen and underscore, at most 64")
    else:
        raise Refused("the path ends in /join or /join/<home>")
    if not all(_SEGMENT.fullmatch(s) and s not in (".", "..") for s in prefix):
        raise Refused("the console's path before /join holds an empty or odd segment")
    return "".join(f"/{s}" for s in prefix), home


def _text(raw: str) -> str:
    """The URL's text: trimmed, no fragment, ASCII and printable only."""
    text = raw.strip()
    if "#" in text:
        raise Refused("a join URL carries no fragment: a fingerprint never comes with it")
    if any(c.isspace() or c == "\\" or not c.isprintable() for c in text):
        raise Refused("a join URL holds no blank, backslash or control character")
    if not text.isascii():
        # what the person reads must be what is fetched: a look-alike letter or a full-width
        # dot would show one console and fetch another (the build's cross-review)
        raise Refused("a join URL is ASCII: an internationalised host name in its xn-- form")
    return text


def _netloc(parts: SplitResult) -> str:
    """The host and port as fetched: https, a host name or IP literal, no user, no empty port."""
    if parts.scheme != "https" or not parts.hostname:
        raise Refused("a join URL is https:// with a host")
    if "@" in parts.netloc:
        raise Refused("a join URL takes no user")
    host = parts.netloc.rsplit(":", 1)[0] if not parts.netloc.endswith("]") else parts.netloc
    if not _HOST.fullmatch(host) or parts.netloc.endswith(":"):
        raise Refused("a join URL's host is a name of letters, digits, dots and hyphens, or an "
                      "IP literal, with no trailing dot and no empty port")
    return parts.netloc.lower()


def _owner_hint(query: str) -> str:
    """?owner=<username> alone, or nothing."""
    if not query:
        return ""
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise Refused("a join URL's query is ?owner=<username> alone") from None
    if [k for k, _ in pairs] != ["owner"]:
        raise Refused("a join URL's query is ?owner=<username> alone")
    return owner_name(pairs[0][1])


def parse_url(raw: str) -> JoinURL:
    """A join URL, or Refused with why (never its value)."""
    text = _text(raw)
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError:
        raise Refused("a join URL is a URL: https://<console>/join[/<home>]") from None
    netloc = _netloc(parts)
    if "%" in parts.path:
        raise Refused("a join URL's path takes no percent sign")
    prefix, home = _path(parts.path)
    return JoinURL(text, f"https://{netloc}{prefix}", home, _owner_hint(parts.query))


# --- the join file --------------------------------------------------------------------------

@dataclass(frozen=True)
class Recorded:
    """The join file as the command wrote it."""

    url: JoinURL
    owner: str          # who approved the join's login (before 0.116.0: typed at the terminal)
    fingerprint: str    # '' or as CB_SETTINGS_FINGERPRINT takes it: one, two or tls-only
    path: Path
    sub: str = ""       # the login's subject, where its token carried one
    issuer: str = ""    # the login's issuer; '' in a file from before 0.116.0 (owner typed)


class Unreadable(Exception):
    """The file's place cannot be looked at (no grant under corral): why."""


def _check_dir(folder: Path) -> None:
    """The directory is this user's and nobody else may write it (a writer could replace the
    file); it may be a link, as dotfile managers make them."""
    info = os.stat(folder)
    if info.st_uid != os.getuid():
        raise Refused(f"{folder} is not this user's")
    if info.st_mode & 0o022:
        raise Refused(f"{folder} is writable by group or others")


def read() -> Recorded | None:
    """The join file; None when there is none. Unreadable when its place cannot be looked
    at; Refused for a file that is not this user's alone, a link, or not of its form."""
    from .keystore import under_corral  # the one corral check

    try:
        path = file_path()
    except OSError as exc:  # no home in the user database: its place is not known
        raise Unreadable(str(exc)) from None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except (FileNotFoundError, NotADirectoryError):
        # under corral a path the sandbox was not granted may read as "no such file"
        if under_corral() and not _visible(path.parent):
            raise Unreadable("its directory is not visible") from None
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Refused(f"{FILE} is a link: the command writes a plain file") from None
        if _exists(path):  # the file is there but not this process's to read
            raise Refused(f"{FILE} cannot be opened ({_errname(exc)}): it is not this user's "
                          f"alone; run the join line `/choirbus:join` shows (`/choirbus-join` in OpenCode and pi) again") from None
        raise Unreadable(_errname(exc)) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused(f"{FILE} is no plain file")
        if info.st_uid != os.getuid():
            raise Refused(f"{FILE} is not this user's")
        if info.st_mode & 0o022:
            raise Refused(f"{FILE} is writable by group or others")
        _check_dir(path.parent)
        raw = os.read(fd, FILE_MAX + 1)
    finally:
        os.close(fd)
    if len(raw) > FILE_MAX:
        raise Refused(f"{FILE} is over {FILE_MAX} bytes")
    return _decode(raw, path)


def _plain(value: str) -> bool:
    """A sub or issuer the file may hold: printable ASCII without a blank, at most LOGIN_MAX."""
    return len(value) <= LOGIN_MAX and all(c.isascii() and c.isprintable() and not c.isspace()
                                           for c in value)


def _decode(raw: bytes, path: Path) -> Recorded:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        data = None
    if not isinstance(data, dict) or data.get("form") != FORM or isinstance(data.get("form"), bool):
        raise Refused(f"{FILE} is not of form {FORM}: run the join line `/choirbus:join` shows (`/choirbus-join` in OpenCode and pi) again")
    url, owner, fp = data.get("url"), data.get("owner"), data.get("fingerprint", "")
    sub, issuer = data.get("sub", ""), data.get("issuer", "")
    if not (isinstance(url, str) and isinstance(owner, str)
            and all(isinstance(v, str) for v in (fp, sub, issuer))):
        raise Refused(f"{FILE} holds no url and owner as text: run the join line `/choirbus:join` shows (`/choirbus-join` in OpenCode and pi) again")
    if not all(_plain(v) for v in (sub, issuer)):
        raise Refused(f"{FILE} holds a sub or issuer that is no plain text: run the join line `/choirbus:join` shows (`/choirbus-join` in OpenCode and pi) again")
    try:
        return Recorded(parse_url(url), owner_name(owner), fp.strip(), path, sub, issuer.rstrip("/"))
    except Refused as exc:
        raise Refused(f"{FILE}: {exc}") from None


def record(url: JoinURL, owner: str, fingerprint: str, sub: str = "", issuer: str = "") -> dict[str, Any]:
    """The file's content for the command: form 1, whose readers before 0.116.0 ignore `sub`
    and `issuer` and still read the owner (ADR-028's amendment of 2026-12-11)."""
    out: dict[str, Any] = {"form": FORM, "url": url.url, "owner": owner, "at": int(time.time())}
    login = {"sub": sub, "issuer": issuer} if issuer else {}
    return out | ({"fingerprint": fingerprint} if fingerprint else {}) | login


def write(content: dict[str, Any], *, mark: bool) -> Path:
    """The command's write (joincmd, at the host's terminal only): the directory 0700, the
    file 0600 through a temporary file and one rename, and the mark when `mark`. Never
    called by the MCP server."""
    folder = directory()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.stat(folder).st_uid == os.getuid():
        os.chmod(folder, 0o700)
    _check_dir(folder)
    # The mark before the file, and under tls-only the file before the mark goes: a write that
    # fails halfway leaves a host that refuses more, never less.
    if mark:
        _write_mark(folder)
    _write_file(folder, (json.dumps(content, indent=2) + "\n").encode())
    if not mark:  # tls-only, the person's choice at the terminal: an older mark no longer applies
        try:
            os.unlink(folder / MARK)
        except FileNotFoundError:
            pass
    return folder / FILE


def _write_mark(folder: Path) -> None:
    fd = os.open(folder / MARK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, b"a fingerprint is required: a tls-only from DNS is refused (ADR-028)\n")
    finally:
        os.close(fd)


def _write_file(folder: Path, body: bytes) -> None:
    """The join file through a temporary file of its own and one rename, the directory
    synced after it; the temporary file never stays behind."""
    tmp = folder / f".{FILE}.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, folder / FILE)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    dfd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
