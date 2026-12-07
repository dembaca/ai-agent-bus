"""The MCP server's start in package mode (RT-6.20 step 1, RT-6.27 step 1; ADR-015, the
addition of 2026-12-03, point 3, and the owner's decision of 2026-12-03, bus ask
n1:ai-agent-bus-dev:8036: an own environment with hashes).

scripts/pack-packages.sh copies this file into each package as `start.py`. The OpenCode
plugin and the pi extension run it, with no shell, as

    <python> -I <package>/start.py <commit> <package dir> <environment dir> choirbus-mcp

where <python> is what `uv python find --no-config --no-project --system '>=3.11,<3.15'` names
(never a virtual environment of the workspace) and <environment dir> an absolute path.

It makes, once per commit, an environment of its own in <environment dir> (the user's
cache, `ai-agent-bus/venvs/<commit>`): `uv venv`, then the dependencies from the
package's `pins.txt` with `--require-hashes` and its build pins `build-pins.txt` with
`--require-build-hashes`, then the project itself with `--no-deps` from the repository
that the package's `build-info.json` names (only one of REPOSITORIES, and only for the
start's own commit) at the commit (a git URL takes no hash: it is pinned by its commit),
and last a marker that
names the commit and the digest of both pin files. A later start reuses the environment
only when that marker matches; a half-made or foreign one is made again. Then it hands
the process to `<environment>/cli/choirbus-mcp` (exec), whose stdio is
the harness's. uv's own output goes to stderr, never to stdout, which is the MCP stream.

The standard library only; every uv call gets `--no-config` and an environment without
the `UV_*` variables that could point it at another index, other pins or no hashes.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path

# The repositories a package may name as its source (build-info.json's "repository",
# which pack-packages.sh takes from GitHub at publish time): exactly these, compared as
# written, no host, no `.git`, no path. This is the one list: pack-packages.sh reads it
# from the packed commit's own copy of this file, so the repository's rename changes it
# here only. `dembaca/choirbus` is the name after the rename (#356, its fourth step): the
# packages built from the release tag once the owner renamed the repository name it.
REPOSITORIES = ("dembaca/ai-agent-bus", "dembaca/choirbus")
GITHUB = "git+https://github.com/"
BUILD_INFO = "build-info.json"
DIST = "choirbus"
ENTRY = "choirbus-mcp"
PINS = "pins.txt"
BUILD_PINS = "build-pins.txt"
MARKER = ".choirbus-ready"
COMMIT = re.compile(r"^[0-9a-f]{40}$")
# The least uv with every flag used here (`uv pip install --require-build-hashes`,
# measured for #464: 0.12.24 lacks it, 0.13.0 has it).
UV_LEAST = (0, 13, 0)
# Below the harness's bound of 180 s, so the reason is this script's, not a timeout's.
DEADLINE_SEC = 170.0
# The UV_* variables a uv call keeps: where uv keeps its cache and its Pythons, how it
# talks to the network. Every other one (an index, constraints, overrides, no hash
# checks, an insecure host, …) is dropped.
UV_KEPT = frozenset({"UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_HTTP_TIMEOUT", "UV_HTTP_RETRIES",
                     "UV_NATIVE_TLS", "UV_OFFLINE", "UV_NO_PROGRESS"})


class Refused(Exception):
    pass


def say(text: str) -> None:
    print(f"choirbus: {text}", file=sys.stderr, flush=True)


# Variables that pick a Python environment: never passed to a uv call.
PY_SELECT = frozenset({"VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH"})
# How often a start waiting for another start's lock looks again (s).
LOCK_POLL_SEC = 0.2


def clean_env(env: Mapping[str, str]) -> dict[str, str]:
    out = {k: v for k, v in env.items()
           if (not k.startswith("UV_") or k in UV_KEPT) and k not in PY_SELECT}
    out.update(GIT_TERMINAL_PROMPT="0", GIT_HTTP_LOW_SPEED_LIMIT="1000", GIT_HTTP_LOW_SPEED_TIME="30")
    return out


def digest(package: Path) -> str:
    h = hashlib.sha256()
    for name in (PINS, BUILD_PINS):
        h.update(name.encode() + b"\0" + (package / name).read_bytes() + b"\0")
    return h.hexdigest()


def source(package: Path, commit: str) -> str:
    """The repository the package's build-info.json names: only one of REPOSITORIES, and
    only for the start's own commit."""
    info = package / BUILD_INFO
    try:
        data = json.loads(info.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise Refused(f"{info} is missing or not JSON: the package starts no server without it") from None
    if not isinstance(data, dict) or data.get("commit") != commit:
        raise Refused(f"{info} names another commit than the start's {commit[:12]}")
    repo = data.get("repository")
    if not isinstance(repo, str) or repo not in REPOSITORIES:
        shown = json.dumps(repo, ensure_ascii=True)[:80]
        raise Refused(f"{info}: the repository {shown} is not one of {', '.join(REPOSITORIES)}")
    return repo


def check_args(commit: str, package: Path, venv: Path) -> str:
    """The repository to fetch the commit from, once every argument is one to vouch for."""
    if not COMMIT.fullmatch(commit):
        raise Refused("the commit is not 40 lower-case hex digits")
    if not venv.is_absolute() or venv.name != commit or venv.parent.name != "venvs":
        raise Refused(f"the environment directory must be an absolute …/venvs/{commit}")
    for name in (PINS, BUILD_PINS):
        try:
            text = (package / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise Refused(f"{package / name} is missing: the package starts no server without its pins") from None
        if "--hash=sha256:" not in text:
            raise Refused(f"{package / name} holds no hashed pin: the package starts no server without them")
    return source(package, commit)


def ready(venv: Path, commit: str, want: str) -> bool:
    """The environment is complete for this commit and these pins."""
    try:
        mark = json.loads((venv / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(mark, dict) and mark.get("commit") == commit and mark.get("pins") == want
            and (venv / "bin" / ENTRY).is_file() and (venv / "bin" / "python").exists())


@contextlib.contextmanager
def locked(path: Path, until: float) -> Iterator[None]:
    """One start at a time makes a commit's environment: the lock file never through a
    symbolic link, and no longer than the start's deadline for another start's lock."""
    import fcntl  # POSIX only, as the harnesses' package mode
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise Refused(f"the lock {path} cannot be opened ({exc.strerror}): remove it") from None
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise Refused(f"another start held {path} for longer than {DEADLINE_SEC:.0f} s") from None
                time.sleep(LOCK_POLL_SEC)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def run(cmd: list[str], env: Mapping[str, str], until: float) -> None:
    left = until - time.monotonic()
    if left <= 0:
        raise Refused(f"making the environment took longer than {DEADLINE_SEC:.0f} s")
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=sys.stderr, env=dict(env), timeout=left,
                              check=False)
    except subprocess.TimeoutExpired:
        raise Refused(f"making the environment took longer than {DEADLINE_SEC:.0f} s (`{cmd[1]} {cmd[2]}`)") from None
    except OSError as exc:
        raise Refused(f"uv could not be run ({exc})") from None
    if done.returncode != 0:
        raise Refused(f"`uv {' '.join(cmd[1:3])}` failed (exit {done.returncode}); uv's reason is above")


def uv_version(uv: str, env: Mapping[str, str]) -> tuple[int, ...]:
    try:
        out = subprocess.run([uv, "--version"], capture_output=True, text=True, env=dict(env), timeout=20,
                             stdin=subprocess.DEVNULL, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ()
    m = re.search(r"\buv (\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(x) for x in m.groups()) if m else ()


def build(uv: str, repo: str, commit: str, package: Path, venv: Path, want: str, env: Mapping[str, str],
          until: float) -> None:
    have = uv_version(uv, env)
    if have < UV_LEAST:
        least = ".".join(map(str, UV_LEAST))
        raise Refused(f"uv {'.'.join(map(str, have)) or '(unknown version)'} is older than {least}, "
                      f"which the package's start needs")
    if venv.is_symlink() or venv.is_file():
        venv.unlink()
    elif venv.exists():
        shutil.rmtree(venv)
    python = ["--python", str(venv / "bin" / "python")]
    run([uv, "venv", "--no-config", "--no-project", "--quiet", "--python", sys.executable, str(venv)], env, until)
    run([uv, "pip", "install", "--no-config", "--quiet", *python, "--require-hashes",
         "--build-constraints", str(package / BUILD_PINS), "--require-build-hashes",
         "-r", str(package / PINS)], env, until)
    run([uv, "pip", "install", "--no-config", "--quiet", *python, "--no-deps",
         "--build-constraints", str(package / BUILD_PINS), "--require-build-hashes",
         f"{DIST} @ {GITHUB}{repo}@{commit}#subdirectory=mcp"], env, until)
    if not (venv / "bin" / ENTRY).is_file():
        raise Refused(f"the environment has no {ENTRY} after the install")
    tmp = venv / (MARKER + ".tmp")
    tmp.write_text(json.dumps({"commit": commit, "pins": want}) + "\n", encoding="utf-8")
    os.replace(tmp, venv / MARKER)


def prepare(argv: list[str], env: Mapping[str, str]) -> Path:
    """The environment's entry point, made first when it is not complete."""
    if len(argv) != 4 or argv[3] != ENTRY:
        raise Refused(f"usage: start.py <commit> <package dir> <environment dir> {ENTRY}")
    commit, package, venv = argv[0], Path(argv[1]), Path(argv[2])
    repo = check_args(commit, package, venv)
    named = env.get("UV", "")
    uv = named if os.path.isabs(named) and os.path.isfile(named) else shutil.which("uv")
    if not uv:
        raise Refused("uv is not on PATH")
    want = digest(package)
    until = time.monotonic() + DEADLINE_SEC
    with locked(venv.parent / f"{commit}.lock", until):
        if not ready(venv, commit, want):
            say(f"making the environment for {commit[:12]} in {venv} (once per release)")
            build(uv, repo, commit, package, venv, want, clean_env(env), until)
    return venv / "bin" / ENTRY


def main(argv: list[str]) -> int:
    try:
        entry = prepare(argv, os.environ)
    except Refused as exc:
        say(f"no MCP server: {exc}")
        return 1
    os.execv(entry, [str(entry)])
    return 1  # not reached


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
