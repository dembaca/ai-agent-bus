"""The host's own join settings and the mark "fingerprint required" (ADR-028 points 2
and 4).

They lie in the host's settings directory, ``~/.config/choirbus/``, outside what the agent
can write: the person's command at the host's terminal writes them, never the agent. The
home is the one the user database names (``pwd``), not ``$HOME``: under corral ``$HOME`` is
the sandbox's own, so the command in the person's shell and the MCP server in the sandbox
name the same directory, which the person grants read-only there (``providers.paths.ro``).

The mark: ``join.fingerprint-required`` beside the join file. With it, a ``tls-only`` from
DNS is refused (dnsfp, hostsettings): a forged record cannot switch the comparison off on a
host joined with a fingerprint required. Anything at its path counts, a link or a directory
too; a directory this process may not read counts as a mark that cannot be ruled out.
"""
from __future__ import annotations

import errno
import os
import pwd
from pathlib import Path

DIR_PARTS = (".config", "choirbus")
MARK = "join.fingerprint-required"


def _home() -> str:
    """The home the user database names for this process's user (not $HOME)."""
    return pwd.getpwuid(os.getuid()).pw_dir


def directory() -> Path:
    """The host's settings directory; OSError when the user database names no home."""
    try:
        home = _home()
    except KeyError:
        raise OSError(errno.ENOENT, "the user database names no home for this user") from None
    return Path(home, *DIR_PARTS)


def mark_path() -> Path:
    return directory() / MARK


def fingerprint_required() -> str:
    """'' when the mark is surely absent; else why a fingerprint is required: the mark is
    there, or whether it is there cannot be read (fail closed)."""
    try:
        path = mark_path()
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as exc:
        name = errno.errorcode.get(exc.errno or 0, type(exc).__name__)
        return f"whether the mark {MARK} is there cannot be read ({name})"
    return f"the mark {path} says this host was joined with a fingerprint required"
