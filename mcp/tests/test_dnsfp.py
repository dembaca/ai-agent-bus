"""The settings' fingerprint from DNS (ADR-028 point 2; RT-6.48 steps 8 and 10): the TXT
record at `_choirbus.<host>`, its parse, the order of the fingerprint's sources, tls-only
and its two refusals, no cache under tls-only, and bus_info's `fingerprint_source`."""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from choirbus import dnsfp, hookapi, hostsettings, joinfile, keystore, release, served

URL = "https://console.example.org"
NAME = "_choirbus.console.example.org"
SIX = {
    "CB_LOGIN_ISSUER": "https://id.example.org/realms/bus",
    "CB_LOGIN_CLIENT_ID": "agent-bus",
    "CB_NATS_URL": "tls://nats.example.org:4222",
    "CB_RECORDS_URL": "https://bridge.example.org",
    "MM_REGISTRAR_KEYS": "kid1:" + "A" * 43,
    "CB_MM_CHAT_URL": "https://chat.example.org",
}
FP = served.fingerprint(SIX)
OTHER = "b" * 64
REAL_HOME = joinfile._home  # taken at import, before conftest replaces it for each test


def own(notices: list[str] | tuple[str, ...]) -> list[str]:
    """The notices of the fingerprint's source, without CB_SETTINGS_URL's own (its last
    release, ADR-028 point 1), which every start through it shows."""
    return [n for n in notices if not n.startswith("CB_SETTINGS_URL is read only until")]


def body() -> bytes:
    return json.dumps({"form": 1, "settings": SIX,
                       "pin": {"tag": f"v{release.VERSION}", "commit": "a" * 40}}).encode()


def answering() -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(200, content=body()))


def silent() -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)
    return httpx.MockTransport(handle)


def zone(*values: bytes | str, seen: list[tuple[str, float]] | None = None) -> dnsfp.Resolve:
    """A resolver whose name holds these TXT values (each already joined)."""
    def resolve(name: str, timeout: float) -> list[bytes]:
        if seen is not None:
            seen.append((name, timeout))
        if not values:
            raise dnsfp.NoRecord
        return [v.encode() if isinstance(v, str) else v for v in values]
    return resolve


def failing(why: str = "no answer within 3 s") -> dnsfp.Resolve:
    def resolve(name: str, timeout: float) -> list[bytes]:
        raise dnsfp.LookupFailed(why)
    return resolve


@pytest.fixture
def store(tmp_path: Path) -> keystore.HostFile:
    return keystore.HostFile(tmp_path / "store")


def run(env: dict[str, str], store: keystore.HostFile, resolve: dnsfp.Resolve,
        transport: httpx.BaseTransport | None = None) -> hostsettings.State:
    return hostsettings.start(env, store=store, transport=transport or answering(), resolve=resolve)


# --- the record's name and its parse ------------------------------------------------------

@pytest.mark.parametrize("url,name", [
    ("https://Console.Example.ORG", NAME),
    ("https://console.example.org.:8443/bus/settings/v1", NAME),   # port and path not part of it
    ("https://bücher.example/join", "_choirbus.xn--bcher-kva.example"),  # IDNA, UTS 46
])
def test_the_name_is_the_hosts_lowercased_without_port_path_or_dot_in_ascii(url, name):
    assert dnsfp.record_name(url) == name


@pytest.mark.parametrize("url", ["https://192.0.2.7", "https://[2001:db8::1]:8443"])
def test_an_ip_literal_has_no_name_and_gives_no_fingerprint(url):
    with pytest.raises(served.Refused, match="an IP literal"):
        dnsfp.record_name(url)
    record = dnsfp.lookup(url, resolve=zone(f"v=cb1 fp={FP}"))
    assert record.fingerprints == () and "no name for a TXT record (an IP literal)" in record.why_none()


def test_values_without_the_tag_are_skipped_and_count_toward_no_limit():
    record = dnsfp.parse(NAME, [b"v=spf1 -all", b"v=cb2 key=abc", b"v=cb10 fp=x", b"\xff\xfe",
                                f"v=cb1 fp={FP.upper()}".encode(), f"v=cb1 fp={OTHER}".encode()])
    assert record.fingerprints == (FP, OTHER) and record.count == 2 and not record.tls_only


@pytest.mark.parametrize("values,match", [
    ([f"v=cb1 fp={FP}", f"v=cb1 fp={OTHER}", f"v=cb1 fp={'c' * 64}"], "3 v=cb1 records: at most 2"),
    (["v=cb1 fp=abc"], "neither"),
    ([f"v=cb1 fp={FP} "], "neither"),
    (["v=cb1 TLS-only"], "neither"),
    (["v=cb1 tls-only", f"v=cb1 fp={FP}"], "both `v=cb1 tls-only` and a fingerprint"),
])
def test_a_record_of_the_wrong_form_refuses(values, match):
    with pytest.raises(served.Refused, match=match):
        dnsfp.parse(NAME, [v.encode() for v in values])


def test_a_value_split_into_strings_is_joined_before_it_is_read(monkeypatch):
    import dns.resolver

    class Rdata:
        strings = (b"v=cb1 fp=" + FP[:40].encode(), FP[40:].encode())

    class Resolver:
        def resolve(self, name, rdtype, lifetime, search):
            assert name == NAME + "." and rdtype == "TXT" and search is False and lifetime == 2.0
            return [Rdata()]

    monkeypatch.setattr(dns.resolver, "Resolver", Resolver)
    assert dnsfp.parse(NAME, dnsfp._real_resolve(NAME, 2.0)).fingerprints == (FP,)


@pytest.mark.parametrize("exc,why", [
    ("Timeout", "no answer within 3 s"),
    ("NoNameservers", "no name server answered it (a server failure)"),
    ("NoResolverConfiguration", "NoResolverConfiguration"),
])
def test_a_failed_lookup_says_why_and_gives_no_fingerprint(monkeypatch, exc, why):
    import dns.exception
    import dns.resolver

    error = getattr(dns.resolver, exc, None) or getattr(dns.exception, exc)

    class Resolver:
        def resolve(self, *a, **k):
            raise error()

    monkeypatch.setattr(dns.resolver, "Resolver", Resolver)
    with pytest.raises(dnsfp.LookupFailed, match=why.replace("(", r"\(").replace(")", r"\)")):
        dnsfp._real_resolve(NAME, 3.0)


@pytest.mark.parametrize("exc", ["NXDOMAIN", "NoAnswer"])
def test_no_such_name_or_no_txt_is_no_record(monkeypatch, exc):
    import dns.resolver

    class Resolver:
        def resolve(self, *a, **k):
            raise getattr(dns.resolver, exc)()

    monkeypatch.setattr(dns.resolver, "Resolver", Resolver)
    with pytest.raises(dnsfp.NoRecord):
        dnsfp._real_resolve(NAME, 3.0)


def test_no_test_reaches_the_real_dns():
    """conftest: every lookup fails unless a test hands in its own resolver."""
    assert dnsfp.lookup(URL).failed == "no DNS in tests"


# --- the order of sources -------------------------------------------------------------------

def test_without_a_hand_set_one_the_record_gives_the_fingerprint(store):
    env = {"CB_SETTINGS_URL": URL}
    seen: list[tuple[str, float]] = []
    state = run(env, store, zone("v=spf1 -all", f"v=cb1 fp={FP}", seen=seen))
    assert state.reason == "" and hostsettings.gate() == ""
    assert seen == [(NAME, dnsfp.TIMEOUT)] and env["CB_NATS_URL"] == SIX["CB_NATS_URL"]
    info = hostsettings.info()
    assert info["fingerprint_source"] == "dns" and info["dns"] == {"name": NAME, "records": 1}
    assert info["given"] == [FP] and not own(info.get("notices", []))


def test_during_a_change_either_of_two_records_matches(store):
    state = run({"CB_SETTINGS_URL": URL}, store, zone(f"v=cb1 fp={OTHER}", f"v=cb1 fp={FP}"))
    assert state.reason == "" and hostsettings.info()["dns"]["records"] == 2


def test_a_record_that_does_not_match_keeps_the_session_off_and_names_it(store):
    state = run({"CB_SETTINGS_URL": URL}, store, zone(f"v=cb1 fp={OTHER}"))
    assert f"do not match the fingerprint given in the TXT record at {NAME}" in state.reason
    assert f"computed {FP}, given {OTHER}" in state.reason and hostsettings.gate()


@pytest.mark.parametrize("resolve,why", [
    (failing(), f"the lookup of {NAME} failed (no answer within 3 s)"),
    (zone(), f"{NAME} holds no v=cb1 record"),
    (zone("v=spf1 -all"), f"{NAME} holds no v=cb1 record"),
])
def test_a_failed_lookup_or_no_record_is_no_fingerprint_never_a_match(store, resolve, why):
    state = run({"CB_SETTINGS_URL": URL}, store, resolve)
    assert state.reason.startswith("no fingerprint is given: none is set by hand "
                                   f"(CB_SETTINGS_FINGERPRINT) and {why}, so nothing")
    assert hostsettings.info()["fingerprint_source"] == "none"


def test_a_failed_lookup_reads_the_cache_against_no_fingerprint(store):
    """The cache is checked against the fingerprint read at this start: none, so no match."""
    run({"CB_SETTINGS_URL": URL}, store, zone(f"v=cb1 fp={FP}"))  # a good start fills the cache
    state = run({"CB_SETTINGS_URL": URL}, store, failing(), silent())
    assert state.source == "cache" and "no fingerprint is given" in state.reason and hostsettings.gate()


def test_a_console_at_an_ip_literal_needs_the_fingerprint_by_hand(store):
    seen: list[tuple[str, float]] = []
    state = run({"CB_SETTINGS_URL": "https://192.0.2.7"}, store, zone(f"v=cb1 fp={FP}", seen=seen))
    assert "has no name for a TXT record (an IP literal)" in state.reason and seen == []
    state = run({"CB_SETTINGS_URL": "https://192.0.2.7", "CB_SETTINGS_FINGERPRINT": FP}, store, zone())
    assert state.reason == ""


def test_a_hand_set_fingerprint_wins_over_the_record_and_the_notice_says_so(store):
    seen: list[tuple[str, float]] = []
    env = {"CB_SETTINGS_URL": URL, "CB_SETTINGS_FINGERPRINT": FP}
    state = run(env, store, zone(f"v=cb1 fp={OTHER}", seen=seen))
    assert state.reason == "" and state.given == (FP,)
    assert seen == [(NAME, hostsettings.BESIDE_TIMEOUT)]  # informs only, kept short
    info = hostsettings.info()
    assert info["fingerprint_source"] == "hand" and info["dns"] == {"name": NAME, "records": 1}
    [notice] = own(info["notices"])
    assert "the hand-set one wins" in notice and "remove CB_SETTINGS_FINGERPRINT once" in notice
    assert notice in hookapi.start_notes()


def test_a_hand_set_fingerprint_decides_alone_whatever_the_record_holds(store):
    for resolve in (failing(), zone(), zone("v=cb1 tls-only", f"v=cb1 fp={OTHER}")):
        env = {"CB_SETTINGS_URL": URL, "CB_SETTINGS_FINGERPRINT": OTHER}
        state = run(env, store, resolve)
        assert "do not match the fingerprint given in CB_SETTINGS_FINGERPRINT" in state.reason
        assert hostsettings.info()["fingerprint_source"] == "hand"
    assert hostsettings.info()["dns"]["refused"].startswith(f"{NAME} holds both")
    assert not own(hostsettings.info().get("notices", []))


def test_a_record_of_the_wrong_form_keeps_the_session_off(store):
    state = run({"CB_SETTINGS_URL": URL}, store, zone("v=cb1 tls-only", f"v=cb1 fp={FP}"))
    assert state.reason.startswith(f"{NAME} holds both") and hostsettings.gate()
    assert hostsettings.info()["dns"]["refused"] == state.reason


# --- tls-only -------------------------------------------------------------------------------

def test_tls_only_from_dns_follows_the_console_without_a_comparison(store):
    env = {"CB_SETTINGS_URL": URL}
    state = run(env, store, zone("v=cb1 tls-only"))
    assert state.reason == "" and env["CB_LOGIN_ISSUER"] == SIX["CB_LOGIN_ISSUER"]
    info = hostsettings.info()
    assert info["fingerprint_source"] == "tls-only" and info["given"] == [] and info["computed"] == FP
    [notice] = own(info["notices"])
    assert notice == (f"the settings from {URL}/settings/v1 are not checked against a fingerprint, "
                      f"by the operator's choice (tls-only, from {NAME}); tls-only is never set "
                      "on a post's word")
    assert notice in hookapi.start_notes()


def test_under_tls_only_no_cache_is_written_or_read(store):
    run({"CB_SETTINGS_URL": URL}, store, zone(f"v=cb1 fp={FP}"))  # a cache from a checked start
    assert store.load(hostsettings.ANSWER_ENTRY) is not None
    store.delete(hostsettings.ANSWER_ENTRY)
    run({"CB_SETTINGS_URL": URL}, store, zone("v=cb1 tls-only"))
    assert store.load(hostsettings.ANSWER_ENTRY) is None  # none written under tls-only
    run({"CB_SETTINGS_URL": URL}, store, zone(f"v=cb1 fp={FP}"))
    state = run({"CB_SETTINGS_URL": URL}, store, zone("v=cb1 tls-only"), silent())
    assert state.source == "none" and hostsettings.gate()
    assert "did not answer (" in state.reason and "under tls-only no cache is read" in state.reason


def test_under_tls_only_the_notice_comes_also_at_a_start_that_stays_off(store):
    state = run({"CB_SETTINGS_URL": URL}, store, zone("v=cb1 tls-only"), silent())
    assert state.reason and len(own(state.notices)) == 1 and "not checked against a fingerprint" in own(state.notices)[0]


def test_under_corral_a_fingerprint_from_dns_reads_no_cache(store):
    """The cross-review of the build: a steered agent rewrites the cache in the sandbox's
    home, an attacker on the resolver forges a record that matches it, the console does not
    answer: no console breach, no certificate. So under corral only a hand-set fingerprint,
    which no agent sets, checks a cache."""
    corral = {"CB_SETTINGS_URL": URL, "CORRAL_SANDBOX": "1"}
    run(dict(corral), store, zone(f"v=cb1 fp={FP}"))  # a good start writes the cache
    assert store.load(hostsettings.ANSWER_ENTRY) is not None
    state = run(dict(corral), store, zone(f"v=cb1 fp={FP}"), silent())
    assert state.source == "none" and hostsettings.gate()
    assert state.reason.endswith("and under corral no cache is read with a fingerprint from DNS")
    # by hand, the cache is read as before
    state = run({**corral, "CB_SETTINGS_FINGERPRINT": FP}, store, zone(f"v=cb1 fp={FP}"), silent())
    assert state.reason == "" and state.source == "cache"
    # and outside corral a fingerprint from DNS reads it too
    state = run({"CB_SETTINGS_URL": URL}, store, zone(f"v=cb1 fp={FP}"), silent())
    assert state.reason == "" and state.source == "cache"


def test_a_hand_set_fingerprint_beside_a_tls_only_record_keeps_the_comparison(store):
    env = {"CB_SETTINGS_URL": URL, "CB_SETTINGS_FINGERPRINT": FP}
    state = run(env, store, zone("v=cb1 tls-only"))
    assert state.reason == "" and hostsettings.info()["fingerprint_source"] == "hand"
    [notice] = own(state.notices)
    assert "says tls-only, but a fingerprint is set by hand" in notice and "the comparison stays on" in notice
    assert "remove" not in notice


def test_under_corral_a_mark_directory_that_is_not_visible_cannot_be_ruled_out(store):
    """A sandbox that hides an ungranted path may answer "no such file"."""
    state = run({"CB_SETTINGS_URL": URL, "CORRAL_SANDBOX": "1"}, store, zone("v=cb1 tls-only"))
    assert "cannot be read under corral without the read-only grant of ~/.config/choirbus" in state.reason
    joinfile.directory().mkdir(parents=True)  # granted, no mark: ruled out
    assert run({"CB_SETTINGS_URL": URL, "CORRAL_SANDBOX": "1"}, store, zone("v=cb1 tls-only")).reason == ""
    joinfile.directory().rmdir()  # outside corral a missing directory is no mark
    assert run({"CB_SETTINGS_URL": URL}, store, zone("v=cb1 tls-only")).reason == ""


def test_tls_only_set_by_hand_is_the_persons_choice_on_this_host(store):
    env = {"CB_SETTINGS_URL": URL, "CB_SETTINGS_FINGERPRINT": " TLS-only "}
    state = run(env, store, zone(f"v=cb1 fp={OTHER}"))
    assert state.reason == "" and hostsettings.info()["fingerprint_source"] == "tls-only"
    notices = own(hostsettings.info()["notices"])
    assert any("(tls-only, from your own setting)" in n for n in notices)
    assert not any("the hand-set one wins" in n for n in notices) and len(notices) == 2


@pytest.mark.parametrize("text", [f"tls-only,{FP}", f"{FP},tls-only", "tls-only,"])
def test_tls_only_takes_no_fingerprint_beside_it(store, text):
    state = run({"CB_SETTINGS_URL": URL, "CB_SETTINGS_FINGERPRINT": text}, store, zone())
    assert state.reason.startswith("CB_SETTINGS_FINGERPRINT: ") and hostsettings.gate()


def test_the_mark_refuses_a_tls_only_from_dns(store):
    mark = joinfile.mark_path()
    mark.parent.mkdir(parents=True)
    mark.write_text("")
    state = run({"CB_SETTINGS_URL": URL}, store, zone("v=cb1 tls-only"))
    assert state.reason.startswith(f"{NAME} says tls-only, but the mark {mark} says this host was "
                                   "joined with a fingerprint required")
    assert "set CB_SETTINGS_FINGERPRINT=tls-only by hand" in state.reason and hostsettings.gate()
    # beside the mark only the join file's tls-only, set at the terminal, holds; one from the
    # environment, which a file an agent writes can set, is refused (RT-6.51)
    state = run({"CB_SETTINGS_URL": URL, "CB_SETTINGS_FINGERPRINT": "tls-only"}, store, zone())
    assert state.reason.startswith("CB_SETTINGS_FINGERPRINT=tls-only is refused here.")
    assert "Why: the mark" in state.reason


def test_a_mark_that_is_a_link_or_a_directory_counts(store):
    mark = joinfile.mark_path()
    mark.parent.mkdir(parents=True)
    mark.symlink_to(mark.parent / "nowhere")
    assert joinfile.fingerprint_required()
    mark.unlink()
    mark.mkdir()
    assert joinfile.fingerprint_required()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
def test_a_mark_that_cannot_be_ruled_out_refuses_too(store):
    folder = joinfile.directory()
    folder.mkdir(parents=True)
    folder.chmod(0)
    try:
        state = run({"CB_SETTINGS_URL": URL}, store, zone("v=cb1 tls-only"))
    finally:
        folder.chmod(0o700)
    assert "whether the mark join.fingerprint-required is there cannot be read (EACCES)" in state.reason


def test_the_join_directory_is_the_user_databases_home_not_home(monkeypatch, tmp_path):
    """Under corral $HOME is the sandbox's own: the host's command and the sandboxed server
    must name one directory."""
    import pwd

    monkeypatch.setattr(joinfile, "_home", REAL_HOME)  # the real one, not conftest's
    monkeypatch.setenv("HOME", str(tmp_path))
    assert joinfile.directory() == Path(pwd.getpwuid(os.getuid()).pw_dir, ".config", "choirbus")
    assert not str(joinfile.directory()).startswith(str(tmp_path))


def test_a_host_without_a_home_in_the_user_database_cannot_rule_the_mark_out(store, monkeypatch):
    """The cross-review of #733: a container's uid without a passwd entry is no absent mark."""
    def no_home() -> str:
        raise KeyError("uid")
    monkeypatch.setattr(joinfile, "_home", no_home)
    with pytest.raises(OSError) as raised:
        joinfile.directory()
    assert not isinstance(raised.value, FileNotFoundError)
    assert "the user database names no home" in joinfile.fingerprint_required({})
    state = run({"CB_SETTINGS_URL": URL}, store, zone("v=cb1 tls-only"))
    assert "whether the mark join.fingerprint-required is there cannot be read" in state.reason
    assert hostsettings.gate()


def test_tls_only_by_hand_beside_a_published_fingerprint_says_the_host_could_compare(store):
    state = run({"CB_SETTINGS_URL": URL, "CB_SETTINGS_FINGERPRINT": "tls-only"}, store, zone(f"v=cb1 fp={FP}"))
    assert state.reason == ""
    assert any("publishes a fingerprint: remove the setting and this host compares again" in n
               for n in state.notices)
