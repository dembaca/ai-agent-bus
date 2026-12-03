"""Cross-language: a record the Go bridge signed, verified by the hosts' verifier.

#151 step 4: the bridge signs the release record with its own key; the hosts
verify it with `attest.pinned` and their own verifier. `testdata/release_record.txt`
is the record `internal/release`'s Go test also asserts (same seed, same times),
so a change on either side fails here. `testdata/release_record_withdrawn.txt` is
the same with the withdrawn claim of 0.110.0 (`CB_BRIDGE_RELEASE_WITHDRAWN`,
RT-6.30 step 2), which the hosts of 0.108.0 and 0.109.0 read as they are.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest

from mattermost_ai_agent_bus import attest, release

TESTDATA = Path(__file__).parent / "testdata"
FIXTURE = (TESTDATA / "release_record.txt").read_text().strip()
WITHDRAWN = (TESTDATA / "release_record_withdrawn.txt").read_text().strip()
NOW = 1_800_000_500
KID = "ZbYGc9btiEvwHCwi"
PUB_B64 = "ebVWLo_mVPlAeLES6KmLp5AfhTrmlb7X4OORC60ElmQ"
SIGNER = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHm1Vi6P5lT5QHixEuipi6eQH4U65pW+1+DjkQutBJZk"


def test_a_go_signed_release_record_verifies() -> None:
    keys = attest.pinned(PUB_B64)  # the pin derives the kid, as a host's does
    assert list(keys) == [KID]
    rec, why = attest.verify_release(FIXTURE, keys, now=1_800_000_500)
    assert rec is not None, why
    assert rec.signers == (SIGNER,)
    assert rec.version == "latest"
    assert rec.set_at_ms == 1_800_000_000_000
    assert rec.iat == 1_800_000_000 and rec.exp == 1_800_003_600
    assert rec.kid == KID


def test_the_same_record_with_another_pin_is_refused() -> None:
    other = attest.pinned("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    rec, why = attest.verify_release(FIXTURE, other, now=1_800_000_500)
    assert rec is None and why


# --- the withdrawn claim (RT-6.30 step 2, 0.110.0) -----------------------------

def _forged(token: str, **claims: object) -> str:
    """The token with its payload changed after signing, the signature kept."""
    head, payload, sig = token.split(".")
    body = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    body.update(claims)
    raw = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode()).rstrip(b"=")
    return f"{head}.{raw.decode()}.{sig}"


def test_the_bridge_s_withdrawn_claim_verifies() -> None:
    """RT-6.30 step 2: the Go bridge's record with `withdrawn`, signed in
    version order (v0.9.0 before v0.10.0), as the host's verifier reads it."""
    rec, why = attest.verify_release(WITHDRAWN, attest.pinned(PUB_B64), now=NOW)
    assert rec is not None, why
    assert rec.version == "0.110.0" and rec.withdrawn == ("0.9.0", "0.10.0", "0.108.0")
    assert rec.needs == () and rec.breaking == ()


def test_a_withdrawn_claim_added_after_signing_is_refused() -> None:
    """RT-6.30 step 2: a forged addition to the bridge's list, or a list taken
    out of a signed record, breaks the signature: no record at all."""
    keys = attest.pinned(PUB_B64)
    for token in (_forged(FIXTURE, withdrawn=["v0.9.0"]),
                  _forged(WITHDRAWN, withdrawn=["v0.9.0", "v0.10.0", "v0.108.0", "v0.109.0"]),
                  _forged(WITHDRAWN, withdrawn=[])):
        rec, why = attest.verify_release(token, keys, now=NOW)
        assert rec is None and why == "bad signature"


# The older hosts' reader. With the tags at hand (a full clone) their own code is
# loaded from git; a checkout without them (CI's shallow one) uses this code only
# while the reader's functions are still those of the tags, by their digest
# below (sha256 over the functions' source, joined by newlines, as at both tags).
OLDER_HOSTS = ("v0.108.0", "v0.109.0")
PKG = "mattermost_ai_agent_bus"
READER = {
    "attest": (("_release_versions", "_release_needs", "_release_record", "verify_release", "_verify_jws"),
               "23687ebfb17289942cb46cf429668cb53f7293f5c87c6afd75fab477b66765d7"),
    "release": (("record_state", "record_notice", "record_line", "_release_parts", "_between", "_step",
                 "_key", "older"),
                "93c836042202fd1fa169ac94269eb37257079601e246f4ace1f775e5cd8a2620"),
}
URL = "https://bridge.example/register/v1"


def _digest(source: str, names: tuple[str, ...]) -> str:
    tree = ast.parse(source)
    seg = {n.name: ast.get_source_segment(source, n) or "" for n in tree.body
           if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
    return hashlib.sha256("\n".join(seg.get(n, "") for n in names).encode()).hexdigest()


def _tag_source(tag: str, name: str) -> str | None:
    try:
        out = subprocess.run(["git", "show", f"{tag}:mcp/src/{PKG}/{name}.py"], cwd=Path(__file__).parent,
                             capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 and out.stdout else None


def _older(tag: str, name: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The tag's module, loaded beside today's package; or today's while its
    reader is the tag's; else the test cannot prove it here and skips."""
    source = _tag_source(tag, name)
    if source is None:
        names, digest = READER[name]
        current = sys.modules[f"{PKG}.{name}"]
        if _digest(Path(current.__file__ or "").read_text(), names) != digest:
            pytest.skip(f"{tag} is not in this checkout and {name}.py's reader changed since")
        return current
    modname = f"{PKG}._at_{tag.replace('.', '_')}_{name}"
    spec = importlib.util.spec_from_loader(modname, loader=None)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = PKG
    mod.__file__ = sys.modules[f"{PKG}.{name}"].__file__  # its paths are the package's, as on that host
    monkeypatch.setitem(sys.modules, modname, mod)  # the dataclasses look their module up
    exec(compile(source, f"{tag}:{name}.py", "exec"), mod.__dict__)  # noqa: S102 — the tag's own code
    return mod


@pytest.mark.parametrize("tag", OLDER_HOSTS)
def test_hosts_of_0_108_and_0_109_verify_and_show_the_withdrawn_claim(
        tag: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.30 step 2: the claim needs no `Needs:` line. The hosts of 0.108.0
    and 0.109.0 verify the Go bridge's record carrying `withdrawn`, show the
    line for a withdrawn version and none for another, and refuse a forged
    addition. It informs only: the line names the release, nothing stops."""
    old_attest = _older(tag, "attest", monkeypatch)
    old_release = _older(tag, "release", monkeypatch)
    if old_release is not release:
        monkeypatch.setattr(old_release, "attest", old_attest)
    keys = old_attest.pinned(PUB_B64)
    rec, why = old_attest.verify_release(WITHDRAWN, keys, now=NOW)
    assert rec is not None, why
    assert rec.withdrawn == ("0.9.0", "0.10.0", "0.108.0")
    rec, why = old_attest.verify_release(_forged(FIXTURE, withdrawn=["v0.108.0"]), keys, now=NOW)
    assert rec is None and why == "bad signature"

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"record": WITHDRAWN})

    env = {old_release.RECORDS_ENV: URL, old_attest.KEYS_ENV: PUB_B64}
    state = old_release.record_state(URL + "/release", environ=env, now=NOW,
                                     transport=httpx.MockTransport(answer))
    assert state.newest == "0.110.0" and state.withdrawn == {"0.9.0", "0.10.0", "0.108.0"}
    assert old_release.record_line("0.108.0", state) == (
        "this host's 0.108.0 is withdrawn (the release record of v0.110.0); "
        "release v0.110.0 is out (minor; record signed)")
    assert old_release.record_line("0.109.0", state) == "release v0.110.0 is out (minor; record signed)"
    notice = old_release.record_notice("0.108.0", state)
    assert notice["withdrawn"] is True and notice["note"] == release.RECORD_NOTE
    assert "withdrawn" not in old_release.record_notice("0.109.0", state)
