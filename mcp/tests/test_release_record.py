"""Cross-language: a record the Go bridge signed, verified by the hosts' verifier.

#151 step 4: the bridge signs the release record with its own key; the hosts
verify it with `attest.pinned` and their own verifier. `testdata/release_record.txt`
is the record `internal/release`'s Go test also asserts (same seed, same times),
so a change on either side fails here. `testdata/release_record_withdrawn.txt` is
the same with the withdrawn claim of 0.110.0 (`CB_BRIDGE_RELEASE_WITHDRAWN`,
RT-6.30 step 2), which the hosts of 0.108.0 and 0.109.0 read as they are.
"""

from __future__ import annotations

import base64
import json
from types import ModuleType

import httpx
import pytest
from older_hosts import OLDER_HOSTS, SRC, TESTDATA, check_proven, file_digest, older, older_source

from mattermost_ai_agent_bus import attest, release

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


# The older hosts' readers (older_hosts.py, #559): with the tags their own code
# runs; without them (CI's shallow checkout) PROVEN, the sha256 of today's reader
# files and of the bridge's fixtures as they were when the older readers last
# passed with the tags, lets today's code stand in, and CI fails once one changed.
# attest.py and release.py are proven whole, as #559 did.
PROVEN = {
    "attest.py": "05bd34a1d6683fc9c57ad9172fad19d2dfca0f3a21d68e49c51a67b260da6ce0",
    "release.py": "5e457de29088a4d8d00e280b8a391fa89ff0ef4c3173d96818f9146b5a3105b1",
    "release_record.txt": "ff63346d2a4439ed08d430d58cf3e69ee8af642cfbff5f533bd91111629b8950",
    "release_record_withdrawn.txt": "41a5222600f780ed095452f5a5b5ebe496855dd3d4e8e72f6abe4895c308dfa2",
}
URL = "https://bridge.example/register/v1"


def _digests() -> dict[str, str]:
    """sha256 of the whole text of each file PROVEN names, as it is now."""
    return {name: file_digest(SRC / name if name.endswith(".py") else TESTDATA / name) for name in PROVEN}


@pytest.mark.parametrize("have_tags, proven, ci, want", [
    (True, False, "true", "tag"),
    (True, True, "", "tag"),
    (False, True, "true", "current"),
    (False, False, "true", "fail"),
    (False, False, "1", "fail"),
    (False, False, "", "skip"),
    (False, False, "false", "skip"),
])
def test_the_older_readers_guard_fails_in_ci_when_it_cannot_prove(
        have_tags: bool, proven: bool, ci: str, want: str) -> None:
    """RT-6.30 step 2: without the tags and with a reader file or a fixture
    changed since the last proof, CI fails rather than skipping."""
    assert older_source(have_tags, proven, {"CI": ci} if ci else {}) == want


def _older(tag: str, monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, ModuleType, bool]:
    """The older host's attest and release modules (release reading the tag's
    attest), and whether they are the tag's own code (older_source decides)."""
    mods, from_tag = older(tag, {"attest": attest, "release": release}, PROVEN, _digests, monkeypatch,
                           "tests/test_release_record.py")
    return mods["attest"], mods["release"], from_tag


@pytest.mark.parametrize("tag", OLDER_HOSTS)
def test_hosts_of_0_108_and_0_109_verify_and_show_the_withdrawn_claim(
        tag: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.30 step 2: the claim needs no `Needs:` line. The hosts of 0.108.0
    and 0.109.0 verify the Go bridge's record carrying `withdrawn`, show the
    line for a withdrawn version and none for another, and refuse a forged
    addition. It informs only: the line names the release, nothing stops."""
    old_attest, old_release, from_tag = _older(tag, monkeypatch)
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
    # The tags' readers passed: the files they were proven with must be PROVEN's,
    # or a checkout without the tags (CI) could not rely on this run.
    check_proven(from_tag, _digests, PROVEN)
