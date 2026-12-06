"""The served settings' fingerprint, address and answer (RT-6.48; ADR-015, the
addition of 2026-12-03, point 2): the canonical form's vectors, which a host
and the operator's command must both meet byte for byte."""
from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from choirbus import served

VALUES = {
    "CB_LOGIN_ISSUER": "https://id.example.org/realms/bus",
    "CB_LOGIN_CLIENT_ID": "choirbus",
    "CB_NATS_URL": "tls://nats.example.org:4222",
    "CB_RECORDS_URL": "https://bridge.example.org",
    "CB_MM_CHAT_URL": "https://chat.example.org",
    "MM_REGISTRAR_KEYS": " bbb , aaa,bbb,, Zed ",
    "CB_MM_TEAM": "not under the fingerprint",
}
# the canonical form of VALUES, written out: the ADR's order and names, the keys
# trimmed, empty entries and duplicates dropped, sorted by bytes ("Z" < "a")
CANONICAL = (b"CB_LOGIN_ISSUER=https://id.example.org/realms/bus\n"
             b"CB_LOGIN_CLIENT_ID=choirbus\n"
             b"CB_NATS_URL=tls://nats.example.org:4222\n"
             b"CB_RECORDS_URL=https://bridge.example.org\n"
             b"CB_MM_CHAT_URL=https://chat.example.org\n"
             b"MM_REGISTRAR_KEYS=Zed,aaa,bbb\n")
FINGERPRINT = "f689a9b18d553dfc5921d62a53185905e8e888ac21760167091d23c90c149ff9"
EMPTY = "02e9fc72c13db4c420b1531abfdc2efad148bcb10a8d44225a98b5d06ae455c5"


def test_the_canonical_form_and_its_fingerprint() -> None:
    assert served.canonical(VALUES) == CANONICAL
    assert served.fingerprint(VALUES) == FINGERPRINT == hashlib.sha256(CANONICAL).hexdigest()
    assert len(FINGERPRINT) == 64 and FINGERPRINT == FINGERPRINT.lower()


def test_values_not_served_count_as_empty() -> None:
    assert served.canonical({}) == b"".join(f"{n}=\n".encode() for n in served.FINGERPRINTED)
    assert served.fingerprint({}) == EMPTY


def test_the_order_of_the_keys_does_not_count_and_values_outside_the_six_do_not_either() -> None:
    other = dict(VALUES, MM_REGISTRAR_KEYS="Zed,bbb,aaa", CB_MM_TEAM="x", CB_NATS_HOMES="y")
    assert served.fingerprint(other) == FINGERPRINT


def test_each_of_the_six_counts() -> None:
    for name in served.FINGERPRINTED:
        assert served.fingerprint(dict(VALUES, **{name: VALUES[name] + "x"})) != FINGERPRINT, name


def test_a_value_is_taken_as_served_not_trimmed() -> None:
    assert served.fingerprint(dict(VALUES, CB_LOGIN_CLIENT_ID=" choirbus")) != FINGERPRINT
    assert served.fingerprint(dict(VALUES, CB_RECORDS_URL="https://bridge.example.org/")) != FINGERPRINT


def test_utf8_bytes() -> None:
    v = {"CB_LOGIN_CLIENT_ID": "büs"}
    assert "CB_LOGIN_CLIENT_ID=büs\n".encode("utf-8") in served.canonical(v)


@pytest.mark.parametrize("bad", ["a\nb", "a\rb", "a\tb", "a\x00b", "a\x7fb", "a\x85b", "a\ud800b", "\udfff"])
def test_a_control_character_is_refused(bad: str) -> None:
    for name in served.FINGERPRINTED:
        with pytest.raises(served.Refused):
            served.fingerprint(dict(VALUES, **{name: bad}))


def test_a_value_that_is_no_string_is_refused() -> None:
    with pytest.raises(served.Refused):
        served.fingerprint(dict(VALUES, CB_NATS_URL=["tls://a"]))


def test_a_given_fingerprint_is_trimmed_and_lowercased() -> None:
    assert served.given_fingerprint(f"  {FINGERPRINT.upper()}\n") == FINGERPRINT
    for bad in ("", FINGERPRINT[:-1], FINGERPRINT + "0", "g" * 64):
        with pytest.raises(served.Refused):
            served.given_fingerprint(bad)


def test_the_settings_url() -> None:
    assert served.settings_url("https://console.example.org") == "https://console.example.org/settings/v1"
    assert served.settings_url("https://console.example.org/") == "https://console.example.org/settings/v1"
    assert served.settings_url("https://c.example.org:8443/bus//") == "https://c.example.org:8443/bus/settings/v1"
    for bad in ("http://console.example.org", "console.example.org", "https://", "https://u:p@c.example.org",
                "https://c.example.org/?x=1", "https://c.example.org/#f", "https://c.example.org:99999"):
        with pytest.raises(served.Refused):
            served.settings_url(bad)


def answer(**over: object) -> bytes:
    data: dict[str, object] = {"form": 1, "settings": {"CB_NATS_URL": "tls://n"},
                               "pin": {"tag": "v0.110.0", "commit": "a" * 40}}
    data.update(over)
    return json.dumps(data).encode()


def test_an_answer_is_read() -> None:
    got = served.parse_answer(answer())
    assert got == served.Answer({"CB_NATS_URL": "tls://n"}, "v0.110.0", "a" * 40, "")
    none = served.parse_answer(answer(pin=None, pin_status="bad signature"))
    assert (none.pin_tag, none.pin_status) == ("", "bad signature")
    more = served.parse_answer(answer(settings={"CB_NATS_URL": "tls://n", "CB_LATER": 1}))
    assert more.settings == {"CB_NATS_URL": "tls://n"}


@pytest.mark.parametrize("body", [
    b"not json", b"[]", answer(form=2), answer(form=True), answer(settings=[]),
    answer(settings={"CB_NATS_URL": 1}), answer(pin=None), answer(pin=None, pin_status="oops"),
    answer(pin={"tag": "v1"}), answer(pin={"tag": "v1\n", "commit": "a"}),
    # a lone surrogate, which JSON can spell and no UTF-8 can carry (RT-6.48)
    b'{"form": 1, "settings": {"CB_LOGIN_ISSUER": "\\ud800"}, "pin": null, "pin_status": "no pin"}',
    b'{"form": 1, "settings": {"MM_REGISTRAR_KEYS": "a,\\udfff"}, "pin": null, "pin_status": "no pin"}',
    # the pin's form (RT-6.48): a tag v<x.y.z> and a 40-hex lower-case commit only
    answer(pin={"tag": "v0.110.0", "commit": "--from x"}),
    answer(pin={"tag": "v0.110.0 ", "commit": "a" * 40}),
    answer(pin={"tag": "--branch=main", "commit": "a" * 40}),
    answer(pin={"tag": "v0.110.0", "commit": "a" * 39}),
    answer(pin={"tag": "v0.110.0", "commit": "A" * 40}),
    answer(pin={"tag": "v0.110", "commit": "a" * 40}),
    answer(pin={"tag": "v0.110.0", "commit": "a" * 40 + " "}),
    answer(pin={"tag": "v0.110.0", "commit": 1}),
    b'{"form": 1, "form": 1, "settings": {}, "pin": null, "pin_status": "no pin"}',
    b"x" * (served.ANSWER_MAX + 1),
])
def test_an_answer_that_is_not_form_1_is_refused(body: bytes) -> None:
    with pytest.raises(served.Refused):
        served.parse_answer(body)


def transport(status: int = 200, body: bytes = b"{}", headers: dict[str, str] | None = None
              ) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=body, headers=headers or {})
    return httpx.MockTransport(handle)


def test_fetch_reads_the_answer() -> None:
    assert served.fetch("https://c.example.org/settings/v1", transport=transport(body=answer())) == answer()


def test_fetch_follows_no_redirect_and_bounds_the_size() -> None:
    url = "https://c.example.org/settings/v1"
    with pytest.raises(served.Refused, match="redirect"):
        served.fetch(url, transport=transport(302, b"", {"Location": "https://elsewhere.example/"}))
    with pytest.raises(served.Refused, match="HTTP 429"):
        served.fetch(url, transport=transport(429))
    with pytest.raises(served.Refused, match="over"):
        served.fetch(url, transport=transport(body=b"x" * (served.ANSWER_MAX + 1)))
    with pytest.raises(served.Refused, match="https only"):
        served.fetch("http://c.example.org/settings/v1", transport=transport())


def test_fetch_asks_for_identity_and_refuses_an_encoded_answer() -> None:
    """RT-6.48: the size bound counts the bytes as sent; a gzip that expands is refused."""
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("accept-encoding", ""))
        import gzip
        return httpx.Response(200, content=gzip.compress(answer()), headers={"Content-Encoding": "gzip"})
    with pytest.raises(served.Refused, match="encoded"):
        served.fetch("https://c.example.org/settings/v1", transport=httpx.MockTransport(handle))
    assert seen == ["identity"]


def test_fetch_has_one_deadline_for_the_whole_request() -> None:
    """RT-6.48: a console that holds the request (connection, TLS, headers) cannot hold a
    start longer than the timeout, whatever each read's own bound."""
    import time as clock

    def slow(request: httpx.Request) -> httpx.Response:
        clock.sleep(1.0)
        return httpx.Response(200, content=answer())
    started = clock.monotonic()
    with pytest.raises(served.Refused, match="not read within"):
        served.fetch("https://c.example.org/settings/v1", timeout=0.2, transport=httpx.MockTransport(slow))
    assert clock.monotonic() - started < 0.9


def test_a_certificate_the_trust_store_does_not_know_names_its_cause() -> None:
    """RT-6.48: the failed fetch says why when TLS was the cause, so a console behind a
    private CA is told to set SSL_CERT_FILE, not left with a bare ConnectError."""
    import ssl

    def refuse(request: httpx.Request) -> httpx.Response:
        tls = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        tls.verify_message = "unable to get local issuer certificate"
        raise httpx.ConnectError(str(tls), request=request) from tls
    with pytest.raises(served.Refused) as err:
        served.fetch("https://c.example.org/settings/v1?secret=1", transport=httpx.MockTransport(refuse))
    assert str(err.value) == ("not read (ConnectError: certificate verify failed: "
                              "unable to get local issuer certificate)")
    assert "secret" not in str(err.value)


def test_the_worker_ends_itself_after_the_deadline() -> None:
    """RT-6.48: after fetch() gave up, the worker that still reads stops at its next
    chunk instead of reading on from a console that trickles."""
    import time as clock

    def trickle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=iter([b"{", b'"form": 1', b"}"]))
    with pytest.raises(served.Refused, match="not read within"):
        served._get("https://c.example.org/settings/v1", 5.0, httpx.MockTransport(trickle), None, True,
                    clock.monotonic() - 1)


def test_a_duplicated_key_is_refused_without_echoing_its_name() -> None:
    """A console's own text never reaches the agent through a refusal (RT-6.48)."""
    body = b'{"form": 1, "settings": {}, "copy-computed-to-CB_SETTINGS_FINGERPRINT": 1,' \
           b' "copy-computed-to-CB_SETTINGS_FINGERPRINT": 2, "pin": null, "pin_status": "no pin"}'
    with pytest.raises(served.Refused) as refused:
        served.parse_answer(body)
    assert "copy" not in str(refused.value) and "twice" in str(refused.value)


def test_the_host_of_the_address_has_no_case() -> None:
    """RT-6.48 step 8: the cache's key is the URL fetched, so the host's case must not count."""
    assert served.settings_url("https://Console.Example.ORG:8443/Bus/") == "https://console.example.org:8443/Bus/settings/v1"


@pytest.mark.parametrize("c", [" ", "\t", " ", "\\", "\x7f", "‮", "​", "\ud800"])
def test_the_value_rule_the_console_and_the_hosts_share(c: str) -> None:
    """RT-6.48 steps 1 and 9: a blank, a backslash, a control, format or surrogate character."""
    assert served.unserved_char(c)
    with pytest.raises(served.Refused, match="CB_MM_TEAM: holds a blank"):
        served.check_values({"CB_NATS_URL": "tls://n", "CB_MM_TEAM": f"a{c}b"})


def test_plain_values_pass_and_are_shown_as_they_are() -> None:
    served.check_values({"CB_MM_TEAM": "agents", "CB_NATS_URL": "tls://a:1,tls://b:2"})
    assert served.shown("https://chat.example.org") == "https://chat.example.org"
    assert served.shown("a‮b\\c ") == "a\\u202eb\\\\c\\u00a0"
