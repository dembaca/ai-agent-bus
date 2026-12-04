"""The version pin's signature check (RT-6.48 step 5; ADR-015, the addition of
2026-12-03, point 4), against real vectors.

Fixtures in ``fixtures/pin`` (public data only, no private key):

- ``v0.109.0.tag``: the real tag object of v0.109.0 (``git cat-file tag
  v0.109.0``, it points at 83b334fb…), signed with the owner's security key;
  ``release-owner.pub`` is that key (``sk-ssh-ed25519``), as every release
  signature from v0.106.0 to v0.109.0 carries it. ``git verify-tag v0.109.0``
  with it as the allowed signer says Good "git" signature (OpenSSH 10.6p2 and
  macOS's ssh-keygen).
- ``ed25519-v1.2.3.tag`` and ``ed25519-tree-v1.2.4.tag`` (a tag of a tree):
  ``git tag -s`` with ``gpg.format=ssh`` on a throwaway key (``k1.pub``) in a
  throwaway repository whose commit is ``commit.txt``;
  ``other-key-v1.2.3.tag`` the same payload signed by a second throwaway key
  (``k2.pub``), ``namespace-file-v1.2.3.tag`` by k1 in the namespace ``file``,
  ``sha256-v1.2.3.tag`` by k1 with ``-O hashalg=sha256``,
  ``ecdsa-v1.2.3.tag`` by an ECDSA key (``k3.pub``), each made with
  ``ssh-keygen -Y sign`` and checked with ``ssh-keygen -Y verify``.
- ``sk-no-presence-v1.2.3.tag``: the same payload signed by a fabricated
  security key (``sk-fabricated.pub``, an Ed25519 key in the sk wire form) with
  the user-presence flag unset; ``ssh-keygen -Y verify`` accepts it.
"""
from __future__ import annotations

import base64
import logging
import struct
from pathlib import Path

import pytest

from console_server import pin

FIX = Path(__file__).parent / "fixtures" / "pin"
REAL_COMMIT = "83b334fb186535e9e71327c27615d1c1b0f6f9ff"
TEST_COMMIT = (FIX / "commit.txt").read_text().strip()


def raw(name: str) -> bytes:
    return (FIX / name).read_bytes()


def keys(*names: str) -> str:
    return "".join((FIX / n).read_text() for n in names)


def check(tag_obj: bytes, signers: str, tag: str = "v1.2.3", commit: str = "") -> str:
    """The status of one check: 'verified' or the reason."""
    try:
        return pin.verify(tag_obj, signers, tag, commit or TEST_COMMIT).status
    except pin.PinError as exc:
        assert exc.status in pin.REASONS
        return exc.status


def split(tag_obj: bytes) -> tuple[bytes, bytes]:
    at = tag_obj.index(b"-----BEGIN SSH SIGNATURE-----")
    return tag_obj[:at], tag_obj[at:]


def sshsig_of(tag_obj: bytes) -> bytes:
    _payload, block = split(tag_obj)
    lines = block.decode().splitlines()[1:-1]
    return base64.b64decode("".join(lines))


def armour(blob: bytes) -> bytes:
    b64 = base64.b64encode(blob).decode()
    return ("-----BEGIN SSH SIGNATURE-----\n"
            + "\n".join(b64[i:i + 70] for i in range(0, len(b64), 70))
            + "\n-----END SSH SIGNATURE-----\n").encode()


# --- what verifies -----------------------------------------------------------------

def test_the_real_release_tag_verifies_with_the_owners_security_key() -> None:
    assert check(raw("v0.109.0.tag"), keys("release-owner.pub"), "v0.109.0", REAL_COMMIT) == "verified"


def test_an_ed25519_tag_made_by_git_verifies() -> None:
    assert check(raw("ed25519-v1.2.3.tag"), keys("k1.pub")) == "verified"


def test_a_sha256_signature_verifies_as_sshsig_allows() -> None:
    assert check(raw("sha256-v1.2.3.tag"), keys("k1.pub")) == "verified"


def test_any_listed_key_will_do() -> None:
    assert check(raw("ed25519-v1.2.3.tag"), keys("k2.pub", "release-owner.pub", "k1.pub")) == "verified"


def test_comments_and_blank_lines_in_the_signers_file() -> None:
    assert check(raw("ed25519-v1.2.3.tag"), "# the release keys\n\n" + keys("k1.pub") + "\n") == "verified"


def test_a_security_key_signature_without_user_presence_verifies_as_with_ssh_keygen() -> None:
    """The rule: the flags are under the signature and no policy reads them,
    as `ssh-keygen -Y verify` (which `git verify-tag` runs) applies none; it
    also refuses `no-touch-required` in allowed signers as an unknown option."""
    assert check(raw("sk-no-presence-v1.2.3.tag"), keys("sk-fabricated.pub")) == "verified"


# --- the forgery and refusal rows ------------------------------------------------------

def test_no_signature_is_unsigned() -> None:
    payload, _sig = split(raw("ed25519-v1.2.3.tag"))
    assert check(payload, keys("k1.pub")) == "unsigned"


def test_a_key_outside_the_signers_file_is_an_unknown_signer() -> None:
    assert check(raw("other-key-v1.2.3.tag"), keys("k1.pub")) == "unknown signer"
    assert check(raw("v0.109.0.tag"), keys("k1.pub"), "v0.109.0", REAL_COMMIT) == "unknown signer"


def test_another_namespace_is_a_bad_signature() -> None:
    assert check(raw("namespace-file-v1.2.3.tag"), keys("k1.pub")) == "bad signature"


def test_a_signature_over_another_tags_text_is_a_bad_signature() -> None:
    payload, _ = split(raw("ed25519-v1.2.3.tag"))
    _, other = split(raw("ed25519-tree-v1.2.4.tag"))
    assert check(payload + other, keys("k1.pub")) == "bad signature"


def test_a_changed_tag_or_object_line_breaks_the_signature() -> None:
    obj = raw("ed25519-v1.2.3.tag")
    assert check(obj.replace(b"tag v1.2.3\n", b"tag v1.2.9\n"), keys("k1.pub"), "v1.2.9") == "bad signature"
    forged = obj.replace(TEST_COMMIT.encode(), b"0" * 40)
    assert check(forged, keys("k1.pub"), commit="0" * 40) == "bad signature"


def test_a_signed_tag_naming_another_tag_is_a_tag_mismatch() -> None:
    assert check(raw("ed25519-v1.2.3.tag"), keys("k1.pub"), "v1.2.4") == "tag mismatch"
    assert check(raw("v0.109.0.tag"), keys("release-owner.pub"), "v0.110.0", REAL_COMMIT) == "tag mismatch"


def test_a_signed_tag_of_another_commit_is_a_commit_mismatch() -> None:
    assert check(raw("ed25519-v1.2.3.tag"), keys("k1.pub"), commit="1" * 40) == "commit mismatch"
    assert check(raw("v0.109.0.tag"), keys("release-owner.pub"), "v0.109.0", TEST_COMMIT) == "commit mismatch"


def test_a_tag_of_a_tree_is_a_commit_mismatch() -> None:
    obj = raw("ed25519-tree-v1.2.4.tag")
    tree = obj.split(b"\n", 1)[0].split()[1].decode()
    assert b"type tree\n" in obj
    assert check(obj, keys("k1.pub"), "v1.2.4", tree) == "commit mismatch"


def test_trailing_bytes_after_the_block_are_refused() -> None:
    for tail in (b"\n", b"x", b"-----BEGIN SSH SIGNATURE-----\n"):
        assert check(raw("ed25519-v1.2.3.tag") + tail, keys("k1.pub")) == "bad signature"


def test_a_truncated_signature_is_refused() -> None:
    payload, _ = split(raw("ed25519-v1.2.3.tag"))
    blob = sshsig_of(raw("ed25519-v1.2.3.tag"))
    for cut in (1, 10, len(blob) // 2):
        assert check(payload + armour(blob[:-cut]), keys("k1.pub")) == "bad signature"
    obj = raw("ed25519-v1.2.3.tag")
    assert check(obj[:-len(b"-----END SSH SIGNATURE-----\n")], keys("k1.pub")) == "bad signature"


def test_a_flipped_byte_anywhere_in_the_signature_is_refused() -> None:
    payload, _ = split(raw("v0.109.0.tag"))
    blob = sshsig_of(raw("v0.109.0.tag"))
    for at in range(0, len(blob)):
        bent = bytearray(blob)
        bent[at] ^= 0x01
        got = check(payload + armour(bytes(bent)), keys("release-owner.pub"), "v0.109.0", REAL_COMMIT)
        # refused either way: a flip in the signing key's type name reads as a
        # key type the check does not take, every other one as a bad signature
        assert got in ("bad signature", "unsupported key"), at


def test_the_user_presence_flag_changed_on_the_real_vector_fails_the_signature() -> None:
    """The real security-key signature carries flags 0x01 (user present); with
    the flag byte cleared it is no longer what the key signed."""
    payload, _ = split(raw("v0.109.0.tag"))
    blob = bytearray(sshsig_of(raw("v0.109.0.tag")))
    flags_at = len(blob) - 5           # flags, then the 4-byte counter, end the blob
    assert blob[flags_at] == 0x01
    blob[flags_at] = 0x00
    got = check(payload + armour(bytes(blob)), keys("release-owner.pub"), "v0.109.0", REAL_COMMIT)
    assert got == "bad signature"


def test_an_unknown_key_type_is_refused() -> None:
    # a valid signature by an ECDSA key: not a forgery, a key type the check
    # does not take (RT-6.48), whatever the signers file lists
    assert check(raw("ecdsa-v1.2.3.tag"), keys("k1.pub")) == "unsupported key"
    assert check(raw("ecdsa-v1.2.3.tag"), keys("k3.pub")) == "unsupported key"


def test_an_unknown_hash_algorithm_is_refused() -> None:
    payload, _ = split(raw("ed25519-v1.2.3.tag"))
    blob = sshsig_of(raw("ed25519-v1.2.3.tag"))
    bent = blob.replace(struct.pack(">I", 6) + b"sha512", struct.pack(">I", 6) + b"sha384")
    assert bent != blob
    assert check(payload + armour(bent), keys("k1.pub")) == "bad signature"


def test_an_empty_or_unusable_signers_file_is_an_unknown_signer() -> None:
    for text in ("", "\n\n", "# only a comment\n"):
        assert check(raw("ed25519-v1.2.3.tag"), text) == "unknown signer"


def test_a_signer_line_with_options_is_refused() -> None:
    k1 = keys("k1.pub")
    for line in ('namespaces="git" ' + k1, "no-touch-required " + k1,
                 "cert-authority " + k1, "release " + k1):
        assert check(raw("ed25519-v1.2.3.tag"), line) == "unknown signer"
    owner = keys("release-owner.pub")
    assert check(raw("v0.109.0.tag"), "no-touch-required " + owner, "v0.109.0",
                 REAL_COMMIT) == "unknown signer"


def test_a_broken_or_doubled_signer_line_refuses_the_whole_file() -> None:
    k1 = keys("k1.pub")
    assert check(raw("ed25519-v1.2.3.tag"), k1 + k1) == "unknown signer"
    assert check(raw("ed25519-v1.2.3.tag"), k1 + "ssh-ed25519 AAAA\n") == "unknown signer"
    assert check(raw("ed25519-v1.2.3.tag"), k1 + keys("k3.pub")) == "unknown signer"
    # an ed25519 key under the security key's type
    t, b64 = k1.split()[:2]
    assert check(raw("ed25519-v1.2.3.tag"), f"{pin.SK_ED25519} {b64}\n") == "unknown signer"
    assert t == pin.ED25519


def test_another_armour_line_in_the_payload_is_refused() -> None:
    payload, sig = split(raw("ed25519-v1.2.3.tag"))
    assert check(payload + b"-----BEGIN PGP SIGNATURE-----\n" + sig, keys("k1.pub")) == "bad signature"


# --- load: the settings' side --------------------------------------------------------------

def test_load_without_a_pin_is_no_pin() -> None:
    assert pin.load("", "", "", "") == pin.Pin("no pin")


def test_load_verifies_the_real_pin() -> None:
    got = pin.load("v0.109.0", REAL_COMMIT, str(FIX / "v0.109.0.tag"), str(FIX / "release-owner.pub"))
    assert got == pin.Pin("verified", "v0.109.0", REAL_COMMIT)
    assert got.as_json() == {"pin": {"tag": "v0.109.0", "commit": REAL_COMMIT}}
    assert got.health() == "pin: verified"


def test_load_maps_missing_files_to_their_reasons_and_logs_the_detail(
        caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    caplog.set_level(logging.WARNING, "console")
    tag_file, signers = str(FIX / "v0.109.0.tag"), str(FIX / "release-owner.pub")
    assert pin.load("v0.109.0", REAL_COMMIT, "", signers).status == "unsigned"
    assert pin.load("v0.109.0", REAL_COMMIT, str(tmp_path / "gone"), signers).status == "unsigned"
    assert pin.load("v0.109.0", REAL_COMMIT, tag_file, "").status == "unknown signer"
    (tmp_path / "empty").write_text("")
    assert pin.load("v0.109.0", REAL_COMMIT, tag_file, str(tmp_path / "empty")).status == "unknown signer"
    big = tmp_path / "big.tag"
    big.write_bytes(b"x" * (pin.TAG_MAX + 1))
    assert pin.load("v0.109.0", REAL_COMMIT, str(big), signers).status == "unsigned"
    assert "CB_CONSOLE_RELEASE_SIGNERS_FILE is not set" in caplog.text
    bad = pin.load("v0.109.0", REAL_COMMIT, tag_file, str(tmp_path / "empty"))
    assert bad.as_json() == {"pin": None, "pin_status": "unknown signer"}
    assert bad.health() == "pin: not verified: unknown signer"
