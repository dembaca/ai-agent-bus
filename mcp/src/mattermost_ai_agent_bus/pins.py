"""The start's check of a server installed from a harness's package (RT-6.20 and RT-6.27
step 1; ADR-015, the addition of 2026-12-03, point 3).

The standard library only: `entry.main` imports and runs this before any other module of
the package, so before httpx, mcp, nats-py and the rest are imported; a dependency at a
version the commit's lock does not name never runs a line of its own first.

It stands behind the package's `start.py` (scripts/package-start.py), which installs the
dependencies with their hashes into the commit's own environment: a second line, should
that install have been changed or bypassed. The server checks what it got against the
`uv.lock` its own wheel carries (mcp/pyproject.toml, force-include): every installed distribution at a
version the lock names, none the lock does not name, none missing that a no-dev install
on this platform needs. A checkout (the project installed editable by `uv run --locked`)
is held to its lock by uv and is not checked.
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import platform
import re
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DIST = "mattermost-ai-agent-bus"
# This package's own directory: src/mattermost_ai_agent_bus/ in a checkout, the installed
# package in the commit's own environment that a harness's package's start.py made.
PACKAGE_DIR = Path(__file__).resolve().parent
PACKAGED_LOCK = PACKAGE_DIR / "uv.lock"
# The commit a harness's package started this server from: set by the package, never by a
# person; it informs (bus_info's pin, RT-6.48 step 13) and must match the installed commit.
COMMIT_ENV = "CB_RUNNING_COMMIT"
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
HOW = "the package's pins were not applied (adapters/opencode.md, adapters/pi.md)"


def running_commit(env: Mapping[str, str] | None = None) -> str:
    """`CB_RUNNING_COMMIT`, exactly 40 lower-case hex digits; anything else is ignored with
    a log line."""
    value = (os.environ if env is None else env).get(COMMIT_ENV, "")
    if value and not _COMMIT.fullmatch(value):
        log.warning("%s ignored: not 40 lower-case hex digits", COMMIT_ENV)
        return ""
    return value


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# --- environment markers ---------------------------------------------------------------
# The few a lock's edges carry, decided for this interpreter. A marker this does not
# know is undecided, and an undecided edge is not required: the check never refuses a
# sound install for a marker it cannot read (it still refuses every version the lock does
# not name and every distribution it does not name).

class Undecided(Exception):
    pass


def marker_env() -> dict[str, str]:
    return {"sys_platform": sys.platform, "os_name": os.name, "platform_system": platform.system(),
            "platform_machine": platform.machine(), "implementation_name": sys.implementation.name,
            "platform_python_implementation": platform.python_implementation(),
            "python_full_version": platform.python_version(),
            "python_version": ".".join(platform.python_version_tuple()[:2])}


_TOKEN = re.compile(r"\s*(\(|\)|==|!=|<=|>=|<|>|'[^']*'|\"[^\"]*\"|[A-Za-z_][A-Za-z0-9_.]*)")
_VERSIONED = {"python_version", "python_full_version"}


def _version(text: str) -> tuple[int, ...]:
    parts = []
    for piece in text.split("."):
        m = re.match(r"\d+", piece)
        if not m:
            break
        parts.append(int(m[0]))
    return tuple(parts)


_OPS = frozenset({"==", "!=", "<", "<=", ">", ">="})


def _compare(var: str, op: str, value: str, env: Mapping[str, str]) -> bool:
    if var not in env:
        raise Undecided(var)
    if op not in _OPS:  # `in`, `not in`, `~=`, `===`: not decided here
        raise Undecided(op)
    have = env[var]
    if var in _VERSIONED:
        if value.endswith(".*") and op in ("==", "!="):
            prefix = _version(value[:-2])
            same = _version(have)[:len(prefix)] == prefix
            return same if op == "==" else not same
        a, b = _version(have), _version(value)
        n = max(len(a), len(b))
        a, b = a + (0,) * (n - len(a)), b + (0,) * (n - len(b))
    else:
        if op not in ("==", "!="):
            raise Undecided(op)
        a, b = (have,), (value,)  # type: ignore[assignment]
    return {"==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]


def marker(text: str, env: Mapping[str, str]) -> bool:
    """A PEP 508 marker of `and`, `or`, brackets and `<var> <op> '<value>'`; Undecided for
    anything else."""
    tokens: list[str] = []
    pos = 0
    while pos < len(text.rstrip()):
        m = _TOKEN.match(text, pos)
        if not m:
            raise Undecided(text)
        tokens.append(m[1])
        pos = m.end()

    def expr(i: int) -> tuple[bool, int]:
        value, i = conj(i)
        while i < len(tokens) and tokens[i] == "or":
            other, i = conj(i + 1)
            value = value or other
        return value, i

    def conj(i: int) -> tuple[bool, int]:
        value, i = atom(i)
        while i < len(tokens) and tokens[i] == "and":
            other, i = atom(i + 1)
            value = value and other
        return value, i

    def atom(i: int) -> tuple[bool, int]:
        if i < len(tokens) and tokens[i] == "(":
            value, i = expr(i + 1)
            if i >= len(tokens) or tokens[i] != ")":
                raise Undecided(text)
            return value, i + 1
        if i + 3 > len(tokens):
            raise Undecided(text)
        left, op, right = tokens[i:i + 3]
        if left[:1] in "'\"" and right[:1] not in "'\"":
            left, right = right, left
            op = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}.get(op, op)
        if right[:1] not in "'\"" or left[:1] in "'\"":
            raise Undecided(text)
        return _compare(left, op, right[1:-1], env), i + 3

    value, end = expr(0)
    if end != len(tokens):
        raise Undecided(text)
    return value


# --- the lock --------------------------------------------------------------------------

def _packages(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [p for p in data.get("package", []) if isinstance(p, dict) and isinstance(p.get("name"), str)]


def _own(pkg: Mapping[str, Any]) -> bool:
    source = pkg.get("source", {})
    return not isinstance(source, dict) or "editable" in source or "virtual" in source


def lock_versions(data: Mapping[str, Any]) -> dict[str, set[str]]:
    """The versions the lock names per package (normalised name), the project's own left out."""
    out: dict[str, set[str]] = {}
    for pkg in _packages(data):
        if not _own(pkg) and isinstance(pkg.get("version"), str):
            out.setdefault(norm(pkg["name"]), set()).add(pkg["version"])
    return out


def required(data: Mapping[str, Any], env: Mapping[str, str] | None = None) -> set[str]:
    """What a no-dev install needs on this platform (normalised names): from the project's
    `dependencies` (never `dev-dependencies`), each edge whose marker holds here or that
    has none, with the optional dependencies its `extra` names, transitively. An edge
    whose marker is undecided is not followed."""
    env = marker_env() if env is None else env
    by_name: dict[str, list[dict[str, Any]]] = {}
    for pkg in _packages(data):
        by_name.setdefault(norm(pkg["name"]), []).append(pkg)
    roots = [p for p in _packages(data) if _own(p) and norm(p["name"]) == norm(DIST)]
    need: set[str] = set()
    done: set[tuple[str, str]] = set()  # (package, "" for its dependencies or an extra's name)
    todo: list[Any] = [e for p in roots for e in p.get("dependencies", [])]
    while todo:
        edge = todo.pop()
        if not isinstance(edge, dict) or not isinstance(edge.get("name"), str) or not _holds(edge.get("marker"), env):
            continue
        key = norm(edge["name"])
        need.add(key)
        for pkg in by_name.get(key, []):
            if "version" not in edge or pkg.get("version") == edge["version"]:
                todo += _edges(pkg, key, edge, done)
    return need


def _edges(pkg: Mapping[str, Any], key: str, edge: Mapping[str, Any], done: set[tuple[str, str]]) -> list[Any]:
    """A package's dependencies and those of the extras the edge names, each once."""
    out: list[Any] = []
    for part in ["", *(x for x in edge.get("extra", []) if isinstance(x, str))]:
        if (key, part) in done:
            continue
        done.add((key, part))
        out += pkg.get("dependencies", []) if not part else pkg.get("optional-dependencies", {}).get(part, [])
    return out


def _holds(text: object, env: Mapping[str, str]) -> bool:
    """An edge's marker holds here; none holds always, an undecided one does not."""
    if not isinstance(text, str):
        return True
    try:
        return marker(text, env)
    except Undecided:
        return False


def differ(data: Mapping[str, Any], installed: Mapping[str, str],
           env: Mapping[str, str] | None = None) -> list[str]:
    """Each installed distribution the lock does not allow, `name have (lock: want)` or
    `name have (not in the lock)`, and each it requires that is not installed,
    `name (missing)`; the project itself is left out."""
    want = lock_versions(data)
    out = []
    have_keys = {norm(n) for n in installed}
    for name, have in sorted(installed.items()):
        key = norm(name)
        if key == norm(DIST):
            continue
        if key not in want:
            out.append(f"{name} {have} (not in the lock)")
        elif have not in want[key]:
            out.append(f"{name} {have} (lock: {', '.join(sorted(want[key]))})")
    out += [f"{key} (missing)" for key in sorted(required(data, env) - have_keys)]
    return out


# --- the mode and the check ------------------------------------------------------------

def direct_url() -> dict[str, Any] | None:
    """The installed project's direct_url.json (PEP 610), {} when it has none, None when
    the project is not installed (run from a source tree)."""
    try:
        dist = importlib.metadata.distribution(DIST)
    except importlib.metadata.PackageNotFoundError:
        return None
    try:
        data = json.loads(dist.read_text("direct_url.json") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def from_package(env: Mapping[str, str], info: dict[str, Any] | None) -> bool:
    """Whether this server was installed as a package: not editable (a checkout's
    `uv run --locked` installs the project editable), and installed at all or started by a
    package (`CB_RUNNING_COMMIT`)."""
    if info is None:
        return bool(env.get(COMMIT_ENV))
    dir_info = info.get("dir_info")
    return not (isinstance(dir_info, dict) and dir_info.get("editable") is True)


def _installed() -> dict[str, str]:
    return {str(d.metadata["Name"]): d.version for d in importlib.metadata.distributions()
            if d.metadata["Name"]}


_ASK = object()


def _commit_differs(named: str, url: dict[str, Any] | None) -> str:
    """The package's commit against the installed one (direct_url.json's vcs_info)."""
    vcs = (url or {}).get("vcs_info")
    installed = str(vcs.get("commit_id", "")) if isinstance(vcs, dict) else ""
    if named and not installed:
        return (f"the package names commit {named[:12]}, but the installed server's commit is not "
                "known (no git install record): reinstall the package")
    if named and named != installed:
        return f"the package names commit {named[:12]}, the installed server is {installed[:12]}: reinstall the package"
    return ""


def check(env: Mapping[str, str] | None = None, lock: Path | None = None, info: Any = _ASK) -> str:
    """The reason to refuse the start, '' when the server runs from a checkout or its
    installed distributions are those of its commit's lock. `info` is the project's
    direct_url.json as `direct_url` reads it (a test hands one in)."""
    env = os.environ if env is None else env
    lock = PACKAGED_LOCK if lock is None else lock
    url: dict[str, Any] | None = direct_url() if info is _ASK else info
    if not from_package(env, url):
        return ""
    try:
        text = lock.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"this server was installed as a package without its uv.lock: {HOW}"
    except (OSError, UnicodeDecodeError) as exc:
        return f"the package's uv.lock is not readable ({exc}): reinstall the package"
    if why := _commit_differs(running_commit(env), url):
        return why
    try:
        got = differ(tomllib.loads(text), _installed())
    except (tomllib.TOMLDecodeError, KeyError, TypeError, AttributeError) as exc:
        return f"the package's uv.lock is not readable ({exc}): reinstall the package"
    if not got:
        return ""
    return ("installed dependencies differ from this release's uv.lock: " + "; ".join(got[:5])
            + (f" and {len(got) - 5} more" if len(got) > 5 else "") + f": {HOW}")
