"""The host's addresses from one name, CB_HOST (RT-6.49, issue #653): the name's check,
the order hand, console, host, the derived console address fetched only with a
fingerprint, the refused start, and bus_info's `settings.host`."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from choirbus import bushost, config, entry, hostsettings, keystore, sandbox, served

from test_hostsettings import ALL, FP, answering, body, never, silent

HOST = "bus.example.org"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(bushost, "_state", bushost.State())
    monkeypatch.setattr(hostsettings, "_state", hostsettings.State())


@pytest.fixture
def store(tmp_path: Path) -> keystore.HostFile:
    return keystore.HostFile(tmp_path / "store")


def boot(env: dict[str, str], store: keystore.HostFile, transport: httpx.BaseTransport,
         ) -> hostsettings.State:
    """entry.main's order: CB_HOST checked, the console's settings, then the fill."""
    bushost.start(env)
    state = hostsettings.start(env, store=store, transport=transport)
    bushost.fill(env, console=hostsettings.console_source(), served=hostsettings.served_source())
    return state


# --- the name (RT-6.49 step 1) ---------------------------------------------------------

@pytest.mark.parametrize(("raw", "nats", "https"), [
    (HOST, f"tls://{HOST}:4222", f"https://{HOST}"),
    ("Bus.Example.ORG", f"tls://{HOST}:4222", f"https://{HOST}"),
    (f"{HOST}:8443", f"tls://{HOST}:4222", f"https://{HOST}:8443"),
    ("[2001:db8::1]", "tls://[2001:db8::1]:4222", "https://[2001:db8::1]"),
    ("[2001:db8::1]:8443", "tls://[2001:db8::1]:4222", "https://[2001:db8::1]:8443"),
    ("localhost", "tls://localhost:4222", "https://localhost"),
])
def test_one_name_gives_the_three_addresses(raw, nats, https):
    got = bushost.parse(raw)
    assert (got.nats_url, got.records_url, got.console_url) == (nats, https, https)


@pytest.mark.parametrize("raw", [
    f"https://{HOST}", f"tls://{HOST}:4222", f"{HOST}/", f"{HOST}/bus", f"user@{HOST}",
    f"{HOST}?x=1", f"{HOST}#x", f"{HOST}:0", f"{HOST}:99999", "-bus.example.org",
    "bus_example.org", "bus example.org", "[not:an:ip]", "a" * 201, " ",
])
def test_anything_but_a_bare_name_is_refused(raw):
    with pytest.raises(bushost.Refused) as exc:
        bushost.parse(raw)
    assert raw.strip() not in str(exc.value) or not raw.strip()


def test_the_name_is_a_known_setting_without_an_old_spelling():
    assert config.RENAMED["CB_HOST"] == ()
    assert config.unknown_names({"CB_HOST": HOST}) == []


def test_a_bad_name_refuses_the_start_in_one_line(monkeypatch, capsys):
    from choirbus import server

    monkeypatch.setattr(sandbox, "_old_host", "")
    monkeypatch.setenv("CB_HOST", f"https://{HOST}")
    monkeypatch.setattr(server, "main", lambda: pytest.fail("the server started"))
    with pytest.raises(SystemExit) as exc:
        entry.main([])
    err = capsys.readouterr().err
    assert exc.value.code == 1 and err.count("\n") == 1 and "CB_HOST is a bare host name" in err


def test_the_entry_point_checks_the_name_then_settings_then_fills(monkeypatch):
    from choirbus import server

    order: list[str] = []
    monkeypatch.setattr(sandbox, "_old_host", "")
    monkeypatch.setattr(bushost, "start", lambda: order.append("host"))
    monkeypatch.setattr(hostsettings, "start", lambda: order.append("settings") or hostsettings.State())
    monkeypatch.setattr(bushost, "fill", lambda console, served: order.append(f"fill:{console}:{served}"))
    monkeypatch.setattr(server, "main", lambda: order.append("server"))
    entry.main([])
    assert order == ["host", "settings", "fill::console", "server"]


# --- the order: hand, console, host (RT-6.49 step 2) -----------------------------------

def test_without_the_name_nothing_changes(store):
    env: dict[str, str] = {}
    state = boot(env, store, never())
    assert state == hostsettings.State() and env == {}
    info = hostsettings.info()
    assert bushost.info() is None and info["source"] == "hand" and "host" not in info


def test_the_name_fills_what_is_unset(store):
    env = {"CB_HOST": HOST}
    boot(env, store, never())
    assert env["CB_NATS_URL"] == f"tls://{HOST}:4222"
    assert env["CB_RECORDS_URL"] == f"https://{HOST}"
    assert "CB_SETTINGS_URL" not in env
    assert bushost.info() == {"name": HOST, "CB_NATS_URL": "host", "CB_RECORDS_URL": "host",
                              "CB_SETTINGS_URL": "host, not used"}


def test_a_value_set_by_hand_wins(store):
    env = {"CB_HOST": HOST, "CB_NATS_URL": "tls://nats.other.org:4222"}
    boot(env, store, never())
    assert env["CB_NATS_URL"] == "tls://nats.other.org:4222"
    assert env["CB_RECORDS_URL"] == f"https://{HOST}"
    assert bushost.info()["CB_NATS_URL"] == "hand"


def test_a_placeholder_counts_as_unset(store):
    env = {"CB_HOST": HOST, "CB_RECORDS_URL": "${CB_RECORDS_URL}"}
    boot(env, store, never())
    assert env["CB_RECORDS_URL"] == f"https://{HOST}"


def test_a_console_set_by_hand_is_fetched_and_its_values_come_before_the_name(store):
    env = {"CB_HOST": HOST, "CB_SETTINGS_URL": "https://console.example.org",
           "CB_SETTINGS_FINGERPRINT": FP}
    state = boot(env, store, answering())
    assert state.source == "console" and not state.reason
    assert env["CB_NATS_URL"] == ALL["CB_NATS_URL"] and env["CB_RECORDS_URL"] == ALL["CB_RECORDS_URL"]
    assert bushost.info() == {"name": HOST, "CB_NATS_URL": "console", "CB_RECORDS_URL": "console",
                              "CB_SETTINGS_URL": "hand"}


def test_a_value_from_the_console_s_cache_is_named_cache(store):
    env = {"CB_HOST": HOST, "CB_SETTINGS_URL": "https://console.example.org",
           "CB_SETTINGS_FINGERPRINT": FP}
    boot(dict(env), store, answering())  # a fresh answer fills the cache
    env2 = dict(env)
    state = boot(env2, store, silent())
    assert state.source == "cache" and not state.reason
    assert bushost.info()["CB_NATS_URL"] == "cache" and bushost.info()["CB_RECORDS_URL"] == "cache"


def test_with_a_fingerprint_the_name_fills_what_the_console_left_out(store):
    served_ = {k: v for k, v in ALL.items() if k != "CB_RECORDS_URL"}
    env = {"CB_HOST": HOST, "CB_SETTINGS_FINGERPRINT": served.fingerprint(served_)}
    state = boot(env, store, answering(body(served_)))
    assert state.source == "console" and not state.reason
    assert env["CB_NATS_URL"] == ALL["CB_NATS_URL"] and env["CB_RECORDS_URL"] == f"https://{HOST}"
    assert bushost.info()["CB_NATS_URL"] == "console" and bushost.info()["CB_RECORDS_URL"] == "host"


# --- the derived console address (RT-6.49 step 3) --------------------------------------

def test_a_derived_console_without_a_fingerprint_is_not_fetched_and_the_gate_stays_open(store):
    env = {"CB_HOST": HOST}
    state = boot(env, store, never())
    assert state.source == "hand" and hostsettings.gate() == ""
    assert not store.directory.exists()
    info = hostsettings.info()
    assert info["source"] == "hand" and info["console_derived"] == f"https://{HOST}"
    assert "not used" in info["note"] and "CB_SETTINGS_FINGERPRINT" in info["note"]
    assert info["host"]["CB_SETTINGS_URL"] == "host, not used"


def test_a_derived_console_with_a_fingerprint_is_fetched_and_checked(store):
    fetched: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        return httpx.Response(200, content=body())
    env = {"CB_HOST": HOST, "CB_SETTINGS_FINGERPRINT": FP}
    state = boot(env, store, httpx.MockTransport(handle))
    assert fetched == [f"https://{HOST}{served.PATH}"]
    assert state.source == "console" and not state.reason and hostsettings.gate() == ""
    assert env["CB_SETTINGS_URL"] == f"https://{HOST}"
    assert env["CB_NATS_URL"] == ALL["CB_NATS_URL"]
    assert hostsettings.info()["host"]["CB_SETTINGS_URL"] == "host"
    assert "console_derived" not in hostsettings.info()


def test_a_derived_console_whose_fingerprint_does_not_match_closes_the_gate(store):
    env = {"CB_HOST": HOST, "CB_SETTINGS_FINGERPRINT": "0" * 64}
    state = boot(env, store, answering())
    assert state.reason and hostsettings.gate() == state.reason
    assert "do not match" in state.reason
    # none of the served values is used; the name still fills the two addresses
    assert env["CB_NATS_URL"] == f"tls://{HOST}:4222"
