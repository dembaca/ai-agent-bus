"""The console server's settings: required keys raise their names, the
NATS URL rule is the transport's (tls:// anywhere, nats:// loopback only),
the cookie is secure off loopback."""
from __future__ import annotations

import os

import pytest

from console_server import config


def test_required(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(config.ConfigError, match="CB_CONSOLE_PUBLIC_URL"):
        config.find()


def test_nat_url_rules(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    base = {"CB_CONSOLE_PUBLIC_URL": "https://console.example", "CB_CONSOLE_LOGIN_OFF": "1"}
    for k, v in base.items():
        monkeypatch.setenv(k, v)

    # nats:// anywhere but loopback is refused
    monkeypatch.setenv("CB_CONSOLE_NATS_URL", "nats://nats.example:4222")
    with pytest.raises(config.ConfigError, match="loopback"):
        config.find()

    # the loopback URL needs nothing else: no seed, no account (RT-6.43)
    monkeypatch.setenv("CB_CONSOLE_NATS_URL", "nats://127.0.0.1:4222")
    s = config.find()
    assert s.nats_url == "nats://127.0.0.1:4222"


def test_login_off_needs_no_keycloak(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("CB_CONSOLE_LOGIN_OFF", "1")
    monkeypatch.setenv("CB_CONSOLE_NATS_URL", "nats://127.0.0.1:4222")
    s = config.find()
    assert s.login_off
    assert not config.secure_cookie(s)


def test_cookie_secure_off_loopback(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("CB_CONSOLE_NATS_URL", "nats://127.0.0.1:4222")
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "https://console.example")
    monkeypatch.setenv("CB_CONSOLE_LOGIN_OFF", "1")
    assert config.secure_cookie(config.find())
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "http://console.example")
    with pytest.raises(config.ConfigError, match="https"):
        config.find()


def test_the_operators_group_is_required(monkeypatch: pytest.MonkeyPatch,
                                        tmp_path) -> None:
    """Fail closed (the reviews' blocker): an unset group admits nobody of
    the realm's choosing — the console refuses to start."""
    for k, v in {"CB_CONSOLE_PUBLIC_URL": "https://console.example",
                 "CB_CONSOLE_ISSUER": "https://kc", "CB_CONSOLE_CLIENT_ID": "console",
                 "CB_CONSOLE_NATS_URL": "nats://127.0.0.1:4222",
                 }.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(config.ConfigError, match="CB_CONSOLE_OPERATOR_GROUP"):
        config.find()
    monkeypatch.setenv("CB_CONSOLE_OPERATOR_GROUP", "operators")
    assert config.find().operator_group == "operators"


def test_login_off_refuses_a_public_listener(monkeypatch: pytest.MonkeyPatch,
                                             tmp_path) -> None:
    for k, v in {"CB_CONSOLE_PUBLIC_URL": "http://127.0.0.1:8747",
                 "CB_CONSOLE_LOGIN_OFF": "1",
                 "CB_CONSOLE_NATS_URL": "nats://127.0.0.1:4222",
                 "CB_CONSOLE_ADDR": "0.0.0.0:8747"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(config.ConfigError, match="non-loopback"):
        config.find()
    monkeypatch.setenv("CB_CONSOLE_ADDR", "127.0.0.1:8747")
    assert config.find().listen_host == "127.0.0.1"


def test_a_static_seed_refuses_the_start_unread(monkeypatch: pytest.MonkeyPatch,
                                                tmp_path) -> None:
    """The static account is gone (RT-6.43, the console decision's point 7):
    a leftover CB_CONSOLE_NATS_SEED_FILE refuses the start, so its secret is
    removed too, and the file is never opened — not even to check it."""
    for k, v in {"CB_CONSOLE_PUBLIC_URL": "http://127.0.0.1:8747",
                 "CB_CONSOLE_LOGIN_OFF": "1",
                 "CB_CONSOLE_NATS_URL": "nats://127.0.0.1:4222"}.items():
        monkeypatch.setenv(k, v)
    settings = config.find()
    assert not hasattr(settings, "nats_seed_file")
    seed = tmp_path / "seed"
    seed.write_text("SUA-not-a-real-seed")
    seed.chmod(0o000)          # an open would fail loudly
    monkeypatch.setenv("CB_CONSOLE_NATS_SEED_FILE", str(seed))
    import builtins
    opened: list[str] = []
    real_open = builtins.open

    def spy(file, *a, **kw):  # type: ignore[no-untyped-def]
        opened.append(str(file))
        return real_open(file, *a, **kw)
    monkeypatch.setattr(builtins, "open", spy)
    with pytest.raises(config.ConfigError, match="static NATS account is gone"):
        config.find()
    assert str(seed) not in opened


def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    """No console setting under either name, and no warning remembered."""
    for old, new in config.RENAMED.items():
        monkeypatch.delenv(old, raising=False)
        monkeypatch.delenv(new, raising=False)
    config._WARNED.clear()


def _base(monkeypatch: pytest.MonkeyPatch) -> None:
    """A console that starts: loopback, no login, a loopback NATS."""
    _clean(monkeypatch)
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "http://127.0.0.1:1831")
    monkeypatch.setenv("CB_CONSOLE_LOGIN_OFF", "1")
    monkeypatch.setenv("CB_CONSOLE_NATS_URL", "nats://127.0.0.1:4222")


def test_the_old_names_are_the_tables(monkeypatch) -> None:
    """The refused names are the console's table of docs/env-names.md, less
    the web build's `VITE_CONSOLE_API`: nineteen, each `CB_` in front."""
    assert len(config.RENAMED) == 19
    assert all(new == "CB_" + old and old.startswith("CONSOLE_")
               for old, new in config.RENAMED.items())


@pytest.mark.parametrize("old", sorted(config.RENAMED))
def test_an_old_name_alone_refuses_the_start(monkeypatch, old) -> None:
    """docs/env-names.md, "After the fallbacks go: refuse, never ignore"
    (0.106.0): an old name set without its new one is never read; the start
    refuses, naming both, never the value."""
    _base(monkeypatch)
    new = config.RENAMED[old]
    monkeypatch.delenv(new, raising=False)         # the base names some
    monkeypatch.setenv(old, "secret-value-1831")
    with pytest.raises(config.ConfigError) as exc:
        config.find()
    assert str(exc.value) == (f"{old} is no longer read since 0.106.0;"
                              f" set {new} instead")
    assert "secret-value" not in str(exc.value)


@pytest.mark.parametrize("old", ["CONSOLE_NATS_CA_FILE", "CONSOLE_OPERATOR_GROUP"])
def test_a_protective_old_name_never_fails_open(monkeypatch, tmp_path, old) -> None:
    """The protective settings of docs/env-names.md's list: the pinned CA
    file and the operators' group. Ignored, the system roots would count, or
    the realm's choice of who operates: the start refuses instead, also where
    the console would otherwise start (login on, the group named)."""
    _clean(monkeypatch)
    ca = tmp_path / "ca.pem"
    ca.write_text("pinned")
    for k, v in {"CB_CONSOLE_PUBLIC_URL": "https://console.example",
                 "CB_CONSOLE_ISSUER": "https://kc", "CB_CONSOLE_CLIENT_ID": "console",
                 "CB_CONSOLE_OPERATOR_GROUP": "operators",
                 "CB_CONSOLE_NATS_URL": "tls://nats.example:4222"}.items():
        monkeypatch.setenv(k, v)
    if old == "CONSOLE_OPERATOR_GROUP":
        monkeypatch.delenv("CB_CONSOLE_OPERATOR_GROUP")
    assert old not in os.environ
    monkeypatch.setenv(old, "operators" if old == "CONSOLE_OPERATOR_GROUP" else str(ca))
    with pytest.raises(config.ConfigError, match=f"^{old} is no longer read since"
                       f" 0.106.0; set CB_{old} instead$"):
        config.find()
    # under its new name the same value is read
    monkeypatch.delenv(old)
    monkeypatch.setenv("CB_" + old, "operators" if old == "CONSOLE_OPERATOR_GROUP" else str(ca))
    s = config.find()
    assert (s.operator_group if old == "CONSOLE_OPERATOR_GROUP" else s.nats_ca_file) \
        == ("operators" if old == "CONSOLE_OPERATOR_GROUP" else str(ca))


def test_both_names_differ_or_agree(monkeypatch, caplog) -> None:
    """Both set: different values refuse, naming the names, never a value
    (compared as given, unstripped; empty counts as set); equal values pass
    with one warning per process that the old name can go."""
    _base(monkeypatch)
    monkeypatch.setenv("CONSOLE_PUBLIC_URL", "http://127.0.0.1:1832")
    with pytest.raises(config.ConfigError, match="differ") as exc:
        config.find()
    assert "CB_CONSOLE_PUBLIC_URL" in str(exc.value) and "CONSOLE_PUBLIC_URL" in str(exc.value)
    assert "1832" not in str(exc.value) and "1831" not in str(exc.value)

    # a space is a difference the operator can see in the refusal
    monkeypatch.setenv("CONSOLE_PUBLIC_URL", "http://127.0.0.1:1831 ")
    with pytest.raises(config.ConfigError, match="differ"):
        config.find()

    # empty counts as set, both ways
    monkeypatch.setenv("CONSOLE_PUBLIC_URL", "")
    with pytest.raises(config.ConfigError, match="differ"):
        config.find()
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "")
    monkeypatch.setenv("CONSOLE_PUBLIC_URL", "http://127.0.0.1:1831")
    with pytest.raises(config.ConfigError, match="differ"):
        config.find()

    # equal: passes, the new name's value, one warning for two starts
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "http://127.0.0.1:1831")
    caplog.clear()
    assert config.find().public_url == "http://127.0.0.1:1831"
    config.find()
    warns = [r.getMessage() for r in caplog.records if "can go" in r.getMessage()]
    assert warns == ["console: CONSOLE_PUBLIC_URL is no longer read since 0.106.0"
                     " and can go: CB_CONSOLE_PUBLIC_URL holds the same value"]


def test_a_placeholder_stays_a_refusal(monkeypatch) -> None:
    """An unexpanded `${NAME}` refuses under the new name: the console has
    no plugin manifest that would expand it, so read as unset it would
    silently drop the setting (the Go services' rule). Under the old name
    alone it is refused as every old name is."""
    _base(monkeypatch)
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "${CB_CONSOLE_PUBLIC_URL}")
    with pytest.raises(config.ConfigError, match=r"CB_CONSOLE_PUBLIC_URL.*placeholder"):
        config.find()
    monkeypatch.delenv("CB_CONSOLE_PUBLIC_URL")
    monkeypatch.setenv("CONSOLE_PUBLIC_URL", "${CONSOLE_PUBLIC_URL}")
    with pytest.raises(config.ConfigError, match="CONSOLE_PUBLIC_URL is no longer read"):
        config.find()


def test_the_values_are_stripped(monkeypatch) -> None:
    """main's ``given()`` stripped its answer; the reading rule keeps that
    (the comparison of two names stays unstripped, above). A value of
    blanks is empty, so it never refuses a seed as set."""
    _clean(monkeypatch)
    monkeypatch.setenv("CB_CONSOLE_NATS_URL", "nats://127.0.0.1:4222")
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", " http://127.0.0.1:1831 ")
    monkeypatch.setenv("CB_CONSOLE_LOGIN_OFF", "1 ")
    monkeypatch.setenv("CB_CONSOLE_ADDR", "127.0.0.1:8747 ")
    monkeypatch.setenv("CB_CONSOLE_OPERATOR_GROUP", "operators ")
    monkeypatch.setenv("CB_CONSOLE_NATS_SEED_FILE", " ")
    s = config.find()
    assert s.public_url == "http://127.0.0.1:1831"
    assert s.login_off is True
    assert (s.listen_host, s.listen_port) == ("127.0.0.1", 8747)
    assert s.operator_group == "operators"



def test_a_placeholder_refuses_every_setting(monkeypatch, tmp_path) -> None:
    """The placeholder rule over the metric and seed settings: the page is
    not silently off, and a placeholder seed does not skip the gone-account
    refusal."""
    from console_server import config

    config._WARNED.clear()
    for k in ("CB_CONSOLE_METRICS_TOKEN_FILE", "CB_CONSOLE_METRICS_NKEY_SEED_FILE",
              "CB_CONSOLE_NATS_SEED_FILE", "CONSOLE_METRICS_TOKEN_FILE",
              "CONSOLE_METRICS_NKEY_SEED_FILE", "CONSOLE_NATS_SEED_FILE"):
        monkeypatch.delenv(k, raising=False)
    seed = tmp_path / "seed"
    seed.write_text("s")
    monkeypatch.setenv("CB_CONSOLE_NATS_URL", "nats://127.0.0.1:4222")
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "http://127.0.0.1:1831")
    monkeypatch.setenv("CB_CONSOLE_LOGIN_OFF", "1")
    monkeypatch.setenv("CB_CONSOLE_METRICS_NKEY_SEED_FILE", str(seed))
    monkeypatch.setenv("CB_CONSOLE_METRICS_TOKEN_FILE",
                       "${CB_CONSOLE_METRICS_TOKEN_FILE}")
    with pytest.raises(config.ConfigError, match=r"CB_CONSOLE_METRICS_TOKEN_FILE.*placeholder"):
        config.find()

    monkeypatch.delenv("CB_CONSOLE_METRICS_TOKEN_FILE")
    monkeypatch.delenv("CB_CONSOLE_METRICS_NKEY_SEED_FILE")
    monkeypatch.setenv("CB_CONSOLE_NATS_SEED_FILE", "${CB_CONSOLE_NATS_SEED_FILE}")
    with pytest.raises(config.ConfigError, match=r"CB_CONSOLE_NATS_SEED_FILE.*placeholder"):
        config.find()


def test_the_bus_prefix_is_one_token_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.43 step 14: a person's answer goes out on <CB_CONSOLE_BUS_SUBJECT>.ans.…, default
    `bus`; a prefix with a dot or a wildcard, or one of the presence or stats prefixes,
    `deliver` or `notice`, refuses the start."""
    for k, v in {"CB_CONSOLE_PUBLIC_URL": "https://console.example", "CB_CONSOLE_LOGIN_OFF": "1",
                 "CB_CONSOLE_NATS_URL": "nats://127.0.0.1:4222"}.items():
        monkeypatch.setenv(k, v)
    assert config.find().bus_subject == "bus"
    monkeypatch.setenv("CB_CONSOLE_BUS_SUBJECT", "lab")
    assert config.find().bus_subject == "lab"
    for bad in ("a.b", "bus*", ">", "presence", "stats", "deliver", "notice"):
        monkeypatch.setenv("CB_CONSOLE_BUS_SUBJECT", bad)
        with pytest.raises(config.ConfigError, match="CB_CONSOLE_BUS_SUBJECT"):
            config.find()
