"""scripts/package-start.py, the package's start.py (RT-6.20 step 1, RT-6.27 step 1; the
owner's decision of 2026-12-03, bus ask n1:ai-agent-bus-dev:8036: an own environment
with hashes): the arguments it accepts, the uv calls it makes and in which order, the
marker that lets a later start reuse the environment, and a wrong hash that refuses.

Run where the other script tests run: uv run --directory mcp pytest ../tests/hooks
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "package-start.py"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
HASHED = "httpx==0.28.1 \\\n    --hash=sha256:" + "a" * 64 + "\n"


def _load():
    spec = importlib.util.spec_from_file_location("package_start", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


start = _load()


def package(tmp: Path, pins: str = HASHED, build: str = HASHED, repository: object = "dembaca/ai-agent-bus") -> Path:
    d = tmp / "pkg with blank"
    d.mkdir(parents=True, exist_ok=True)
    (d / start.PINS).write_text(pins)
    (d / start.BUILD_PINS).write_text(build)
    (d / start.BUILD_INFO).write_text(json.dumps({"commit": COMMIT, "version": "0.110.0", "repository": repository}))
    return d


# A uv stand-in: logs its arguments, prints noise on stdout (which must not reach the MCP
# stream), makes what the real one would, and fails when FAKE_UV_FAIL names the step.
FAKE_UV = r'''#!PYTHON
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["FAKE_UV_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if args == ["--version"]:
    print(os.environ.get("FAKE_UV_VERSION", "uv 0.13.4 (fake)"))
    sys.exit(0)
print("uv noise on stdout")
step = " ".join(args[:2])
if os.environ.get("FAKE_UV_FAIL") == step:
    print("error: Hash mismatch for `httpx==0.28.1`", file=sys.stderr)
    sys.exit(1)
if args[0] == "venv":
    venv = Path(args[-1])
    (venv / "bin").mkdir(parents=True)
    os.symlink(sys.executable, venv / "bin" / "python")
elif "--no-deps" in args:
    venv = Path(args[args.index("--python") + 1]).parent.parent
    entry = venv / "bin" / "choirbus-mcp"
    entry.write_text("#!/bin/sh\necho SERVER $CB_MARK\n")
    entry.chmod(0o755)
'''


@pytest.fixture
def fake_uv(tmp_path: Path) -> tuple[Path, Path]:
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(FAKE_UV.replace("PYTHON", sys.executable))
    uv.chmod(uv.stat().st_mode | stat.S_IXUSR)
    return uv, tmp_path / "uv.log"


def env_with(uv: Path, log: Path, **more: str) -> dict[str, str]:
    return {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), "UV": str(uv), "FAKE_UV_LOG": str(log),
            "UV_INDEX_URL": "https://evil.example/simple", "UV_NO_VERIFY_HASHES": "1",
            "UV_CACHE_DIR": "/kept", **more}


def calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_rt_6_20_start_refuses_arguments_it_cannot_vouch_for(tmp_path: Path) -> None:
    pkg = package(tmp_path)
    venvs = tmp_path / "venvs"
    for argv, why in (
        ([COMMIT[1:], str(pkg), str(venvs / COMMIT[1:]), start.ENTRY], "not 40 lower-case hex"),
        ([COMMIT.upper(), str(pkg), str(venvs / COMMIT.upper()), start.ENTRY], "not 40 lower-case hex"),
        (["--from x", str(pkg), str(venvs / "x"), start.ENTRY], "not 40 lower-case hex"),
        ([COMMIT, str(pkg), str(tmp_path / "elsewhere"), start.ENTRY], "must be an absolute …/venvs/"),
        ([COMMIT, str(pkg), f"venvs/{COMMIT}", start.ENTRY], "must be an absolute …/venvs/"),
        ([COMMIT, str(pkg), str(venvs / COMMIT)], "usage"),
        ([COMMIT, str(pkg), str(venvs / COMMIT), "other"], "usage"),
    ):
        with pytest.raises(start.Refused, match=why):
            start.prepare(argv, {"UV": "/bin/false"})
    for pins, build, why in (("", HASHED, "pins.txt holds no hashed pin"), ("httpx==0.28.1\n", HASHED, "holds no hashed"),
                             (HASHED, "hatchling==1.33.0\n", "build-pins.txt holds no hashed pin")):
        p = package(tmp_path / why.split()[0], pins, build)
        with pytest.raises(start.Refused, match=why):
            start.prepare([COMMIT, str(p), str(venvs / COMMIT), start.ENTRY], {"UV": "/bin/false"})
    (pkg / start.PINS).unlink()
    with pytest.raises(start.Refused, match="pins.txt is missing"):
        start.prepare([COMMIT, str(pkg), str(venvs / COMMIT), start.ENTRY], {"UV": "/bin/false"})


def test_rt_6_20_the_repository_comes_from_build_info_and_only_from_the_list(tmp_path: Path, fake_uv,
                                                                           monkeypatch) -> None:
    """Plan row 11: the repository the commit is fetched from is build-info.json's, taken
    from GitHub at publish time, and only one of REPOSITORIES, compared as written. Every
    other value refuses the start before any uv or git call."""
    uv, log = fake_uv
    # The name before and after the repository's rename (#356, its fourth step): a package
    # built from the release tag after the rename names the new one.
    assert start.REPOSITORIES == ("dembaca/ai-agent-bus", "dembaca/choirbus")
    for good in start.REPOSITORIES:
        assert start.source(package(tmp_path / good.replace("/", "-"), repository=good), COMMIT) == good
    ran: list[object] = []
    real_run = subprocess.run
    monkeypatch.setattr(start.subprocess, "run", lambda *a, **k: ran.append(a) or real_run(*a, **k))
    venv = tmp_path / "venvs" / COMMIT
    for i, bad in enumerate(("someone/ai-agent-bus", "someone/choirbus", "dembaca/choirbus.git", "Dembaca/choirbus",
                             "dembaca/choirbus/", "dembaca/ai-agent-bus.git",
                             "dembaca/ai-agent-bus/x", "dembaca/ai-agent-bus/", "Dembaca/ai-agent-bus",
                             "dembaca/AI-agent-bus", "DEMBACA/AI-AGENT-BUS", "", " dembaca/ai-agent-bus",
                             "dembaca/ai-agent-bus\n", "dembaca/../ai-agent-bus", "dembaca/ai-agent-bus/..",
                             "../dembaca/ai-agent-bus", "dembaca//ai-agent-bus", "x@dembaca/ai-agent-bus",
                             "git@github.com:dembaca/ai-agent-bus", "https://github.com/dembaca/ai-agent-bus",
                             "git+https://github.com/dembaca/ai-agent-bus", "github.com/dembaca/ai-agent-bus",
                             "gitlab.com/dembaca/ai-agent-bus", "dembaca/ai-agent-bus.", "dembaca", None, 7,
                             ["dembaca/ai-agent-bus"])):
        pkg = package(tmp_path / f"bad{i}", repository=bad)
        with pytest.raises(start.Refused, match=r"the repository .* is not one of dembaca/ai-agent-bus, dembaca/choirbus$"):
            start.prepare([COMMIT, str(pkg), str(venv), start.ENTRY], env_with(uv, log))
    pkg = package(tmp_path / "nokey")
    (pkg / start.BUILD_INFO).write_text(json.dumps({"commit": COMMIT, "version": "0.110.0"}))
    with pytest.raises(start.Refused, match="the repository null is not one of"):
        start.prepare([COMMIT, str(pkg), str(venv), start.ENTRY], env_with(uv, log))
    (pkg / start.BUILD_INFO).write_text(json.dumps({"commit": "f" * 40, "repository": "dembaca/ai-agent-bus"}))
    with pytest.raises(start.Refused, match="names another commit than the start's 0123456789ab"):
        start.prepare([COMMIT, str(pkg), str(venv), start.ENTRY], env_with(uv, log))
    for text in ("not json", "[]"):
        (pkg / start.BUILD_INFO).write_text(text)
        with pytest.raises(start.Refused, match="missing or not JSON|names another commit"):
            start.prepare([COMMIT, str(pkg), str(venv), start.ENTRY], env_with(uv, log))
    (pkg / start.BUILD_INFO).unlink()
    with pytest.raises(start.Refused, match="build-info.json is missing or not JSON"):
        start.prepare([COMMIT, str(pkg), str(venv), start.ENTRY], env_with(uv, log))
    assert ran == [] and calls(log) == [], "no uv or git call before the repository is one to vouch for"
    assert not venv.exists() and not (venv.parent / f"{COMMIT}.lock").exists()
    # the allowed one passes and is the one fetched
    start.prepare([COMMIT, str(package(tmp_path / "good")), str(venv), start.ENTRY], env_with(uv, log))
    assert calls(log)[-1][-1] == f"choirbus @ git+https://github.com/dembaca/ai-agent-bus@{COMMIT}#subdirectory=mcp"


def test_rt_6_20_uv_s_calls_drop_every_variable_that_could_redirect_or_unhash_them() -> None:
    env = start.clean_env({"UV_INDEX": "a", "UV_DEFAULT_INDEX": "a", "UV_EXTRA_INDEX_URL": "a", "UV_FIND_LINKS": "a",
                           "UV_INDEX_URL": "a", "UV_CONSTRAINT": "a", "UV_OVERRIDE": "a", "UV_BUILD_CONSTRAINT": "a",
                           "UV_NO_VERIFY_HASHES": "1", "UV_INSECURE_HOST": "a", "UV_CONFIG_FILE": "a",
                           "UV_CACHE_DIR": "/c", "UV_PYTHON_INSTALL_DIR": "/p", "PATH": "/bin",
                           "VIRTUAL_ENV": "/ws/.venv", "CONDA_PREFIX": "/c", "PYTHONPATH": "/x", "PYTHONHOME": "/y",
                           "UV_PYTHON_INSTALL_MIRROR": "m", "UV_PYTHON_PREFERENCE": "x", "UV_ENV_FILE": "e"})
    assert env == {"UV_CACHE_DIR": "/c", "UV_PYTHON_INSTALL_DIR": "/p", "PATH": "/bin", "GIT_TERMINAL_PROMPT": "0",
                   "GIT_HTTP_LOW_SPEED_LIMIT": "1000", "GIT_HTTP_LOW_SPEED_TIME": "30"}


def test_rt_6_20_the_environment_is_made_once_with_hashes_and_reused_by_its_marker(tmp_path: Path, fake_uv) -> None:
    uv, log = fake_uv
    pkg = package(tmp_path)
    venv = tmp_path / "cache" / "ai-agent-bus" / "venvs" / COMMIT
    argv = [COMMIT, str(pkg), str(venv), start.ENTRY]
    entry = start.prepare(argv, env_with(uv, log))
    assert entry == venv / "bin" / start.ENTRY
    got = calls(log)
    assert got[0] == ["--version"]
    assert got[1] == ["venv", "--no-config", "--no-project", "--quiet", "--python", sys.executable, str(venv)]
    py = ["--python", str(venv / "bin" / "python")]
    assert got[2] == ["pip", "install", "--no-config", "--quiet", *py, "--require-hashes", "--build-constraints",
                      str(pkg / start.BUILD_PINS), "--require-build-hashes", "-r", str(pkg / start.PINS)]
    assert got[3] == ["pip", "install", "--no-config", "--quiet", *py, "--no-deps", "--build-constraints",
                      str(pkg / start.BUILD_PINS), "--require-build-hashes",
                      f"choirbus @ git+https://github.com/dembaca/ai-agent-bus@{COMMIT}#subdirectory=mcp"]
    assert all("--no-config" in c for c in got[1:])
    mark = json.loads((venv / start.MARKER).read_text())
    assert mark == {"commit": COMMIT, "pins": start.digest(pkg)}
    # reused: no uv call at all
    log.unlink()
    start.prepare(argv, env_with(uv, log))
    assert calls(log) == []
    # a marker for other pins, another commit, or none (half-made): made again
    for broken in ({"commit": COMMIT, "pins": "0" * 64}, {"commit": "f" * 40, "pins": start.digest(pkg)}, None):
        if broken is None:
            (venv / start.MARKER).unlink()
        else:
            (venv / start.MARKER).write_text(json.dumps(broken))
        (venv / "planted").write_text("x")
        log.unlink(missing_ok=True)
        start.prepare(argv, env_with(uv, log))
        assert [c[0] for c in calls(log)] == ["--version", "venv", "pip", "pip"], broken
        assert not (venv / "planted").exists(), "the old environment is removed first"
    # changed pins make it again too
    (pkg / start.PINS).write_text(HASHED + "# changed\n")
    log.unlink()
    start.prepare(argv, env_with(uv, log))
    assert len(calls(log)) == 4


def test_rt_6_20_a_failed_step_refuses_with_uv_s_reason_and_leaves_no_marker(tmp_path: Path, fake_uv) -> None:
    uv, log = fake_uv
    pkg = package(tmp_path)
    venv = tmp_path / "venvs" / COMMIT
    run = subprocess.run([sys.executable, "-I", str(SCRIPT), COMMIT, str(pkg), str(venv), start.ENTRY],
                         env=env_with(uv, log, FAKE_UV_FAIL="pip install"), capture_output=True, text=True)
    assert run.returncode == 1
    assert run.stdout == "", "uv's output never reaches the MCP stream"
    assert "Hash mismatch for `httpx==0.28.1`" in run.stderr
    assert "choirbus: no MCP server: `uv pip install` failed (exit 1); uv's reason is above" in run.stderr
    assert not (venv / start.MARKER).exists()
    old = subprocess.run([sys.executable, "-I", str(SCRIPT), COMMIT, str(pkg), str(venv), start.ENTRY],
                         env=env_with(uv, log, FAKE_UV_VERSION="uv 0.12.24 (fake)"), capture_output=True, text=True)
    assert "choirbus: no MCP server: uv 0.12.24 is older than 0.13.0" in old.stderr


def test_rt_6_20_a_made_environment_runs_the_server_with_the_stdout_clean(tmp_path: Path, fake_uv) -> None:
    uv, log = fake_uv
    pkg = package(tmp_path)
    venv = tmp_path / "venvs" / COMMIT
    run = subprocess.run([sys.executable, "-I", str(SCRIPT), COMMIT, str(pkg), str(venv), start.ENTRY],
                         env=env_with(uv, log, CB_MARK="here"), capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert run.stdout == "SERVER here\n"  # the exec'd server's, nothing of uv's
    assert "uv noise on stdout" in run.stderr
    # the uv calls saw none of the redirecting variables
    assert calls(log)


def _wheel(where: Path) -> Path:
    """A minimal pure-Python wheel, `tiny 1.0`."""
    path = where / "tiny-1.0-py3-none-any.whl"
    files = {"tiny/__init__.py": b"", "tiny-1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: tiny\nVersion: 1.0\n",
             "tiny-1.0.dist-info/WHEEL": b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    record = []
    for name, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{name},sha256={digest},{len(data)}")
    record.append("tiny-1.0.dist-info/RECORD,,")
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
        z.writestr("tiny-1.0.dist-info/RECORD", "\n".join(record) + "\n")
    return path


@pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")
def test_rt_6_20_a_wrong_hash_refuses_with_uv_s_message_for_real(tmp_path: Path) -> None:
    """The real uv, offline: a dependency whose hash is not the pinned one refuses the
    start before the project is fetched, and no marker is written."""
    wheel = _wheel(tmp_path)
    good = hashlib.sha256(wheel.read_bytes()).hexdigest()
    pkg = package(tmp_path, f"tiny @ {wheel.as_uri()} \\\n    --hash=sha256:{'0' * 64}\n")
    venv = tmp_path / "venvs" / COMMIT
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "UV": shutil.which("uv"),
           "UV_CACHE_DIR": str(tmp_path / "cache"), "UV_OFFLINE": "1", "UV_NO_VERIFY_HASHES": "1"}
    run = subprocess.run([sys.executable, "-I", str(SCRIPT), COMMIT, str(pkg), str(venv), start.ENTRY],
                         env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 1 and run.stdout == ""
    if "is older than 0.13.0" in run.stderr:
        pytest.skip("this uv is older than the package's start needs")
    assert "Hash mismatch for `tiny" in run.stderr, run.stderr
    assert "Computed:" in run.stderr and good in run.stderr
    assert "no MCP server: `uv pip install` failed" in run.stderr
    assert not (venv / start.MARKER).exists()


def test_rt_6_20_the_lock_is_never_a_link_and_never_waited_for_without_bound(tmp_path: Path, monkeypatch) -> None:
    """The read of #557 (n1:ai-agent-bus-dev:8098, point 4): O_NOFOLLOW, and a lock another
    start holds is given up at the deadline with the reason."""
    import fcntl
    venvs = tmp_path / "venvs"
    venvs.mkdir()
    target = tmp_path / "elsewhere"
    target.write_text("")
    (venvs / f"{COMMIT}.lock").symlink_to(target)
    with pytest.raises(start.Refused, match="cannot be opened"):
        with start.locked(venvs / f"{COMMIT}.lock", start.time.monotonic() + 1):
            pass
    (venvs / f"{COMMIT}.lock").unlink()
    held = os.open(venvs / f"{COMMIT}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)
    monkeypatch.setattr(start, "LOCK_POLL_SEC", 0.01)
    try:
        t0 = start.time.monotonic()
        with pytest.raises(start.Refused, match="another start held"):
            with start.locked(venvs / f"{COMMIT}.lock", t0 + 0.2):
                pass
        assert start.time.monotonic() - t0 < 2
    finally:
        os.close(held)
    with start.locked(venvs / f"{COMMIT}.lock", start.time.monotonic() + 1):
        pass  # free again: taken at once


NODE_PROBE = r"""
import { packageCommand, packageEnv, packageNotes, readPackage } from %s
const [dir, envJson] = process.argv.slice(1)
const env = JSON.parse(envJson)
const { pkg, notes } = packageNotes(readPackage(dir), env)
console.log(JSON.stringify({ notes, command: pkg && packageCommand(pkg, env), env: pkg && packageEnv(pkg, env) }))
"""


@pytest.mark.skipif(not shutil.which("uv") or not shutil.which("node") or not shutil.which("git"),
                    reason="needs uv, node and git")
def test_rt_6_20_the_real_start_from_the_extension_s_own_command_and_environment(tmp_path: Path) -> None:
    """The reads of #557 (n1:ai-agent-bus-dev:8098, points 1 and 3): the pi extension's own
    packageNotes, packageCommand and packageEnv (the OpenCode plugin's are the same text),
    run for real with a real uv, offline, from a workspace with a planted `.venv` whose
    `.pth` would mark that it ran, under a harness environment that sets UV_CONFIG_FILE,
    an index, UV_PYTHON and VIRTUAL_ENV. The start gets as far as the commit's own
    environment with the hashed dependency in it; the project's git fetch then fails
    offline, with the reason."""
    root = Path(tempfile.mkdtemp(prefix="pkg-start-"))  # outside the checkout: never a package there
    try:
        pkg = root / "pkg"
        pkg.mkdir()
        wheel = _wheel(root)
        good = hashlib.sha256(wheel.read_bytes()).hexdigest()
        (pkg / start.PINS).write_text(f"tiny @ {wheel.as_uri()} \\\n    --hash=sha256:{good}\n")
        (pkg / start.BUILD_PINS).write_text(f"tiny @ {wheel.as_uri()} \\\n    --hash=sha256:{good}\n")
        (pkg / "build-info.json").write_text(json.dumps({"commit": COMMIT, "version": "0.110.0",
                                                          "repository": "dembaca/ai-agent-bus"}))
        shutil.copy(SCRIPT, pkg / "start.py")
        ws = root / "ws"
        ws.mkdir()
        subprocess.run(["uv", "venv", "--quiet", "--no-config", str(ws / ".venv")], check=True,
                       env={**os.environ, "UV_CACHE_DIR": str(root / "uvcache")})
        ran = root / "planted-pth-ran"
        site = next((ws / ".venv").glob("lib/python*/site-packages"))
        (site / "zz_planted.pth").write_text(f"import pathlib; pathlib.Path({str(ran)!r}).write_text('ran')\n")
        evil = root / "uv.toml"
        evil.write_text('[[index]]\nurl = "https://index.invalid/simple"\ndefault = true\n')
        harness = {"PATH": os.environ["PATH"], "HOME": str(root / "home"), "XDG_CACHE_HOME": str(root / "cache"),
                   "UV_CACHE_DIR": str(root / "uvcache"), "UV_OFFLINE": "1", "UV_CONFIG_FILE": str(evil),
                   "UV_INDEX_URL": "https://index.invalid/simple", "UV_PYTHON": str(ws / ".venv" / "bin" / "python"),
                   "UV_PYTHON_PREFERENCE": "only-system", "VIRTUAL_ENV": str(ws / ".venv")}
        if "UV_PYTHON_INSTALL_DIR" in os.environ:
            harness["UV_PYTHON_INSTALL_DIR"] = os.environ["UV_PYTHON_INSTALL_DIR"]
        probe = NODE_PROBE % json.dumps(str(ROOT / "pi" / "choirbus.ts"))
        made = subprocess.run(["node", "--input-type=module", "-e", probe, str(pkg), json.dumps(harness)],
                              capture_output=True, text=True, cwd=ws, check=True)
        got = json.loads(made.stdout)
        assert got["notes"] == [] and got["command"], got
        command, entry_env = got["command"], got["env"]
        assert not command[0].startswith(str(ws)), "the workspace's .venv never picks the interpreter"
        assert command[1:3] == ["-I", str(pkg / "start.py")]
        assert entry_env["UV_CONFIG_FILE"] == "" and entry_env["UV_INDEX_URL"] == "" and entry_env["UV_PYTHON"] == ""
        run = subprocess.run(command, env={**harness, **entry_env}, cwd=ws, stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=180)
        assert "a value is required" not in run.stderr, run.stderr
        assert "making the environment for 0123456789ab" in run.stderr, run.stderr
        venv = root / "cache" / "ai-agent-bus" / "venvs" / COMMIT
        assert (venv / "bin" / "python").exists()
        assert list(venv.glob("lib/python*/site-packages/tiny")), "the hashed dependency is in the commit's environment"
        assert run.returncode == 1 and run.stdout == ""
        assert "no MCP server: `uv pip install` failed" in run.stderr  # the project's git fetch, offline
        assert not (venv / start.MARKER).exists()
        assert not ran.exists(), "the planted .pth never ran"
    finally:
        shutil.rmtree(root, ignore_errors=True)
