"""RT-6.17, #610: the shell finds this session's MCP server by the file the server writes, and
only without one by CB_BUS_ENDPOINT / CB_BUS_KEY from the environment. Since the plan B cutover
only an old corral host hook sets those, and they name a dead endpoint: a hook that took them
first called nothing and failed open."""
import hashlib
import os
import subprocess

from conftest import ROOT

LIB = ROOT / "cli" / "choirbus-lib.sh"
SID = "sess-610"
LIVE = "http://127.0.0.1:4711"
STALE = "http://127.0.0.1:9"
# cb_curl_auth stubbed: it answers 200 with the URL and the key it was given, so the test sees
# which server a call went to and with which key, and nothing leaves the test.
SCRIPT = ('source "$1"; cb_curl_auth() { printf "%s %s\\n200" "${@: -1}" "$1"; }; '
          'cb_bus GET /v1/me; echo "rc=$? from=$CB_BUS_FROM body=$CB_BUS_BODY"')


def _env(tmp_path, file: str | None, **extra: str) -> dict[str, str]:
    state = tmp_path / "s" / "choirbus"
    state.mkdir(parents=True, exist_ok=True)
    if file is not None:
        key = hashlib.sha1(SID.encode()).hexdigest()[:16]
        (state / f"endpoint-sid-{key}.env").write_text(file)
    return {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "XDG_STATE_HOME": str(tmp_path / "s"),
            "CLAUDE_CODE_SESSION_ID": SID, **extra}


def _call(env: dict[str, str]) -> str:
    r = subprocess.run(["bash", "-c", SCRIPT, "_", str(LIB)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_the_file_wins_over_a_stale_env_endpoint(tmp_path):
    """#610: an old host hook's CB_BUS_ENDPOINT and CB_BUS_KEY beside the live server's file:
    the call goes to the file's server, with the file's key."""
    env = _env(tmp_path, f"CB_BUS_ENDPOINT={LIVE}\nCB_BUS_KEY=live-key\nCB_BUS_PID=1\n",
               CB_BUS_ENDPOINT=STALE, CB_BUS_KEY="stale-key")
    out = _call(env)
    assert out.startswith("rc=0 from=") and out.endswith(f"body={LIVE}/v1/me live-key")
    assert "endpoint-sid-" in out and STALE not in out and "stale-key" not in out


def test_the_env_endpoint_alone_still_works(tmp_path):
    """#610: no file of this session: the environment's endpoint is used, and CB_BUS_FROM says so."""
    out = _call(_env(tmp_path, None, CB_BUS_ENDPOINT=LIVE, CB_BUS_KEY="env-key"))
    assert out == f"rc=0 from=env body={LIVE}/v1/me env-key"


def test_a_file_without_an_endpoint_falls_back_to_the_env(tmp_path):
    """#610: a file that names neither endpoint nor key is no server: the environment's is taken."""
    out = _call(_env(tmp_path, "CB_BUS_PID=1\n", CB_BUS_ENDPOINT=LIVE, CB_BUS_KEY="env-key"))
    assert out == f"rc=0 from=env body={LIVE}/v1/me env-key"


def test_neither_finds_no_server(tmp_path):
    """#610: no file and no env: no call, and CB_BUS_FROM is empty (cb_bus_explain: none found)."""
    assert _call(_env(tmp_path, None)) == "rc=1 from= body="


def test_a_file_with_only_an_endpoint_takes_no_key_from_the_env(tmp_path):
    """#610: endpoint and key come from one place, never mixed: a file with an endpoint and no
    key, beside an env pair, uses the env pair whole."""
    out = _call(_env(tmp_path, f"CB_BUS_ENDPOINT={LIVE}\n", CB_BUS_ENDPOINT=STALE, CB_BUS_KEY="stale-key"))
    assert out == f"rc=0 from=env body={STALE}/v1/me stale-key"


def test_an_unreadable_file_takes_nothing_from_the_env(tmp_path):
    """#610 (the review's nit): a file of this session's server that cannot be read means
    something is wrong; no fallback to the environment, as the plugins' busTarget."""
    env = _env(tmp_path, f"CB_BUS_ENDPOINT={LIVE}\nCB_BUS_KEY=live-key\n",
               CB_BUS_ENDPOINT=STALE, CB_BUS_KEY="stale-key")
    f = next((tmp_path / "s" / "choirbus").glob("endpoint-sid-*.env"))
    f.chmod(0)
    try:
        out = _call(env)
    finally:
        f.chmod(0o600)
    assert out.startswith("rc=1 from=") and "endpoint-sid-" in out and out.endswith("body=")
