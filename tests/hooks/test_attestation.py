"""RT-6.24 owner attestation, the shell side: the registration carries the
registrar's attestation to the export lines and the session file; the keys
helper shows the registrar's keys for pinning and writes nothing.

No token is printed: the tests compare hashes and look for names.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess

import pytest
from conftest import ME, ROOT

# The shape of a compact JWS, nothing signed: what the shell carries is opaque to it.
SHAPED = "aGVhZA.cGF5bG9hZA.c2ln"
ANSWER = {"username": "agent-xyz", "bot_token": "bot-token-for-tests", "user_id": ME}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _exports(stdout: str) -> dict[str, str]:
    out = {}
    for line in stdout.splitlines():
        if line.startswith("export ") and "=" in line:
            k, v = line.removeprefix("export ").split("=", 1)
            out[k] = v
    return out


def _session_file(stdout: str) -> dict[str, str]:
    path = _exports(stdout)["CB_AGENT_SESSION_FILE"]
    return dict(line.split("=", 1) for line in open(path).read().splitlines()
                if "=" in line and not line.startswith("#"))


def test_register_exports_the_attestation(mm, run):
    """Step 1: taken from the registrar's answer like the other fields, exported
    as MM_BOT_ATTESTATION and written to the session file; never on stderr."""
    mm.register_reply = {**ANSWER, "attestation": SHAPED}
    r = run("bin/mm-agent-register.sh", "--exports", "xyz", CB_MM_BOT_TOKEN=None, MM_REG_SECRET="s")
    assert r.code == 0
    exported = _exports(r.stdout).get("MM_BOT_ATTESTATION", "")
    assert _digest(exported) == _digest(SHAPED)
    stored = _session_file(r.stdout).get("MM_BOT_ATTESTATION", "")
    assert _digest(stored) == _digest(SHAPED)
    assert SHAPED not in r.stderr


@pytest.mark.parametrize("attestation", [None, "", "not a jws", {"x": 1}, "a.b"])
def test_register_without_a_sound_attestation_changes_nothing(mm, run, attestation):
    """Absent: no line anywhere. Malformed: dropped with a warning."""
    mm.register_reply = ANSWER if attestation is None else {**ANSWER, "attestation": attestation}
    r = run("bin/mm-agent-register.sh", "--exports", "xyz", CB_MM_BOT_TOKEN=None, MM_REG_SECRET="s",
            MM_BOT_ATTESTATION="stale.left.over")
    assert r.code == 0
    assert "MM_BOT_ATTESTATION" not in r.stdout
    assert "MM_BOT_ATTESTATION" not in _session_file(r.stdout)
    assert ("attestation is malformed" in r.stderr) == (attestation not in (None, ""))


def test_the_session_file_loader_takes_it(tmp_path):
    f = tmp_path / "s.env"
    f.write_text(f"MM_BOT_USER_ID={ME}\nMM_BOT_ATTESTATION={SHAPED}\nMM_OTHER=x\n")
    out = subprocess.run(["bash", "-c", 'source "$1"; mm_load_env_file "$2"; '
                          'printf "%s" "${MM_BOT_ATTESTATION:-}" | shasum -a 256',
                          "_", str(ROOT / "bin" / "mm-agent-lib.sh"), str(f)],
                         capture_output=True, text=True, timeout=30)
    assert out.stdout.split()[0] == _digest(SHAPED)


# --- the keys helper --------------------------------------------------------------

def _seed_x() -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))  # the public test seed
    return _b64(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))


def _keys(kid: str) -> dict:
    return {"keys": [{"kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "use": "sig",
                      "kid": kid, "x": _seed_x()}]}


@pytest.mark.parametrize("via", ["chat", "register"])
def test_the_keys_helper_shows_them_for_pinning(mm, run, tmp_path, via):
    mm.registrar_keys = _keys("Vkdap1RjR0wChd9d")
    env = {"MM_REGISTER_URL": f"{mm.url}/register/v1/agents"} if via == "register" else {}
    r = run("bin/mm-agent-registrar-keys.sh", CB_MM_BOT_TOKEN=None, **env)
    assert r.code == 0, r.stderr
    x = _seed_x()
    assert f"kid Vkdap1RjR0wChd9d  x {x}" in r.stdout
    assert ("(kid checked)" in r.stdout) == bool(shutil.which("openssl"))
    assert f"export MM_REGISTRAR_KEYS={x}" in r.stdout and "out of band" in r.stdout
    assert mm.writes == [] and not (tmp_path / "state").exists()  # writes nothing


@pytest.mark.skipif(not shutil.which("openssl"), reason="the kid is checked with openssl")
def test_the_keys_helper_refuses_a_kid_that_is_not_the_keys(mm, run):
    mm.registrar_keys = _keys("AAAAAAAAAAAAAAAA")
    r = run("bin/mm-agent-registrar-keys.sh", CB_MM_BOT_TOKEN=None)
    assert r.code == 1 and "MISMATCH" in r.stderr and "export MM_REGISTRAR_KEYS" not in r.stdout


def test_the_keys_helper_without_keys_fails(mm, run):
    r = run("bin/mm-agent-registrar-keys.sh", CB_MM_BOT_TOKEN=None)
    assert r.code == 1 and "could not read" in r.stderr


# --- a failed registration prints no token (RT-6.1 step 3) ---------------------

def test_register_failure_shows_the_registrar_message_not_its_answer(mm, run):
    mm.register_reply = {"bot_token": "leaked-token-x", "message": "username taken"}
    r = run("bin/mm-agent-register.sh", "--exports", "xyz", MM_BOT_TOKEN=None, MM_REG_SECRET="s")
    assert r.code != 0 and "username taken" in r.stderr
    assert "leaked-token-x" not in r.stderr + r.stdout


def test_register_refusal_names_the_registrars_reason(mm, run):
    """RT-6.1 step 3: an HTTP error shows the registrar's words, with the status."""
    reason = "forbidden: the token's 3 bots are registered; unregister one first"
    mm.register_error = (403, reason)
    r = run("bin/mm-agent-register.sh", "--exports", "xyz", MM_BOT_TOKEN=None, MM_REG_SECRET="s3cret-reg")
    assert r.code != 0
    assert f"register failed: HTTP 403: {reason}" in r.stderr
    assert r.stdout == ""


def test_register_refusal_in_json_uses_its_message(mm, run):
    """RT-6.1 step 3."""
    mm.register_error = (429, json.dumps({"message": "rate limit"}))
    r = run("bin/mm-agent-register.sh", "--exports", "xyz", MM_BOT_TOKEN=None, MM_REG_SECRET="s3cret-reg")
    assert r.code != 0 and "register failed: HTTP 429: rate limit" in r.stderr


def test_register_refusal_echoing_the_secret_is_not_shown(mm, run):
    """RT-6.1 step 3: a refusal body that holds the secret is not printed."""
    mm.register_error = (403, "forbidden; got Authorization: Bearer s3cret-reg")
    r = run("bin/mm-agent-register.sh", "--exports", "xyz", MM_BOT_TOKEN=None, MM_REG_SECRET="s3cret-reg")
    assert r.code != 0 and "HTTP 403" in r.stderr
    assert "s3cret-reg" not in r.stderr + r.stdout


def test_register_success_prints_no_token_but_the_exports(mm, run):
    """RT-6.1 step 3: the success body is never shown; only the export lines carry the token."""
    r = run("bin/mm-agent-register.sh", "--exports", "xyz", MM_BOT_TOKEN=None, MM_REG_SECRET="s")
    assert r.code == 0
    assert "bot-token-for-tests" not in r.stderr
    assert "register failed" not in r.stderr
