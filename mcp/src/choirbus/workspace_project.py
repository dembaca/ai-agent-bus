"""The presence card's project until the agent announces one (#665): `owner/repo` from the
workspace's own git remote `origin`. Self-stated like the rest of the card (RT-6.37), so a
default here claims nothing a HELLO would not. Never from a repository above the workspace:
git looks no higher than the workspace (GIT_CEILING_DIRECTORIES), and a workspace too broad
to key on (`/`, the home directory) gives none."""
from __future__ import annotations

import functools
import os
import re
import subprocess

from . import session_file

# owner/repo as a forge names them: letters, digits, `.`, `_` and `-`, no leading dot.
_PART = r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}"
_REMOTE = re.compile(rf"(?:^[a-z][a-z0-9+.-]*://[^/]+/|^[^@/:]+@[^:/]+:)(?:.*/)?({_PART})/({_PART}?)(?:\.git)?/?$")


def remote_project(url: str) -> str:
    """`owner/repo` of a remote URL (https://host/owner/repo.git, git@host:owner/repo.git,
    ssh://git@host/owner/repo), else ''. A local path is no project."""
    m = _REMOTE.match(url.strip())
    if not m or not m[2]:
        return ""
    return f"{m[1]}/{m[2]}"


@functools.lru_cache(maxsize=8)
def _of(path: str) -> str:
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": os.path.dirname(path), "GIT_TERMINAL_PROMPT": "0"}
    try:
        out = subprocess.run(["git", "-C", path, "config", "--get", "remote.origin.url"],
                             capture_output=True, text=True, timeout=2, env=env, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return remote_project(out.stdout) if out.returncode == 0 else ""


def from_workspace() -> str:
    """The workspace's `owner/repo`, '' when it has none or is too broad to key on."""
    path, _ = session_file.workspace()
    if session_file.too_broad(path):
        return ""
    return _of(path)
