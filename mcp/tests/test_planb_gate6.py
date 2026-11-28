"""Plan B gate 6, PR 1 (#244, docs/plan-b-piece-14.md section 3): with CB_RECORDS_URL
set, a home's signed records are read from the bridge's address, not the
registrar's: the ask mode (RT-6.25 step 8), the mandate (RT-6.26 step 8) and the
debug setting (RT-6.31 step 2). The address is parsed as the release notice
parses it (release.records_url); a setting it refuses reads nothing, as there.
Unset, every address is the registrar's, as before. Verification is unchanged:
a forged key id, another channel or an expired record is still refused."""

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mattermost_ai_agent_bus import attest, gate, lease, mandate, release, server
from mattermost_ai_agent_bus.client import MattermostAdapter

from fakes import WORK
from test_ask_mode_signed import _key, _sign, _x, record as mode_record
from test_debug import record as debug_record
from test_mandate import NOW
from test_mandate_signed import record as mandate_record

OTHER_CHANNEL = "d" * 26


class _Bridge:
    """A fake bridge: `GET /register/v1/{modes,mandates,debug}/<id>` answers
    `{"record": ...}` from `records[(kind, id)]`, else the bridge's own 404
    (`no mode set`, `no mandate set`, `no debug set`). Every request is kept."""

    NONE = {"modes": "no mode set", "mandates": "no mandate set", "debug": "no debug set"}

    def __init__(self):
        self.records: dict[tuple[str, str], str] = {}
        self.seen: list[tuple[str, dict[str, str]]] = []
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 — the stdlib's name
                bridge.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                parts = self.path.split("/")  # '', register, v1, kind, id
                kind, cid = (parts[3], parts[4]) if len(parts) == 5 else ("", "")
                got = bridge.records.get((kind, cid))
                if got is not None:
                    code, body = 200, {"record": got}
                else:
                    code, body = 404, {"error": self.NONE_OF.get(kind, "not found")}
                data = json.dumps(body).encode() + b"\n"
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            NONE_OF = _Bridge.NONE

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def bridge(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    b = _Bridge()
    yield b
    b.close()


def _adapter(token=None, register=None):
    """A session's adapter; token None: a session without a Mattermost bot."""
    return MattermostAdapter(base_url="https://mm.example", token=token, register_url=register)


# --- where the records are read -----------------------------------------------------------

@pytest.mark.parametrize("register,root", [
    ("https://reg.example/register/v1/agents", "https://reg.example/register/v1"),
    (None, "https://mm.example/register/v1"),
])
def test_unset_every_record_is_the_registrars_as_before(monkeypatch, register, root):
    """RT-6.25, RT-6.26, RT-6.31: without CB_RECORDS_URL nothing moves."""
    monkeypatch.delenv(release.RECORDS_ENV, raising=False)
    c = _adapter(register=register)
    assert c.modes_url(WORK) == f"{root}/modes/{WORK}"
    assert c.mandates_url(WORK) == f"{root}/mandates/{WORK}"
    assert c.debug_url(WORK) == f"{root}/debug/{WORK}"
    assert c.attestations_url(WORK) == f"{root}/attestations/{WORK}"
    assert release.records_signer() == "the registrar"


@pytest.mark.parametrize("setting", [
    "https://bridge.example", "https://bridge.example/", "https://bridge.example/register/v1",
    "https://bridge.example/register/v1/agents", "https://bridge.example/register/v1/release",
])
def test_with_the_setting_the_records_come_from_the_bridge(monkeypatch, setting):
    """The setting names the bridge as the release notice reads it (its base, `…/register/v1`,
    `…/agents` or the full `…/release`); the three records sit beside the release record.
    The attestation is no record the bridge serves: it stays the registrar's."""
    monkeypatch.setenv(release.RECORDS_ENV, setting)
    c = _adapter(register="https://reg.example/register/v1/agents")
    root = "https://bridge.example/register/v1"
    assert c.modes_url(WORK) == f"{root}/modes/{WORK}"
    assert c.mandates_url(WORK) == f"{root}/mandates/{WORK}"
    assert c.debug_url(WORK) == f"{root}/debug/{WORK}"
    assert c.attestations_url(WORK) == f"https://reg.example/register/v1/attestations/{WORK}"
    assert release.records_signer() == "the bridge"


@pytest.mark.parametrize("setting", [
    "http://bridge.example", "https://user:pw@bridge.example", "https://bridge.example/?x=1",
    "ftp://bridge.example",
])
async def test_a_refused_setting_reads_nothing_not_the_registrar(monkeypatch, setting):
    """As the release notice does (release.records_url): plain http to a host that is not
    loopback, credentials, a query, another scheme: no request at all, a failed read
    (the kept mode holds, the mandate goes stale, debug stays off), never the registrar."""
    monkeypatch.setenv(release.RECORDS_ENV, setting)
    c = _adapter(register="https://reg.example/register/v1/agents")
    for read in (c.ask_mode_record, c.mandate_record, c.debug_record):
        with pytest.raises(ValueError, match="no record is read"):
            await read(WORK)
    assert c._client is None  # no request went anywhere


# --- the fetch from the bridge, without a bot ---------------------------------------------

async def test_a_session_without_a_bot_reads_all_three_records_from_the_bridge(monkeypatch, bridge):
    """No Mattermost token, no Authorization header: the bridge's reads are public, as the
    registrar's were; its own 404 bodies still mean none."""
    monkeypatch.setenv(release.RECORDS_ENV, bridge.url)
    c = _adapter(token=None)
    assert await c.ask_mode_record(WORK) is None
    assert await c.mandate_record(WORK) is None
    assert await c.debug_record(WORK) is None
    bridge.records[("modes", WORK)] = "m.o.de"
    bridge.records[("mandates", WORK)] = "man.da.te"
    bridge.records[("debug", WORK)] = "de.b.ug"
    assert await c.ask_mode_record(WORK) == "m.o.de"
    assert await c.mandate_record(WORK) == "man.da.te"
    assert await c.debug_record(WORK) == "de.b.ug"
    paths = [p for p, _ in bridge.seen]
    assert paths == [f"/register/v1/{k}/{WORK}" for k in ("modes", "mandates", "debug")] * 2
    assert all("authorization" not in h for _, h in bridge.seen)
    await c.close()


async def test_a_bot_token_never_goes_to_the_bridge_either(monkeypatch, bridge):
    monkeypatch.setenv(release.RECORDS_ENV, bridge.url + "/register/v1")
    c = _adapter(token="bot-token")
    bridge.records[("mandates", WORK)] = "man.da.te"
    assert await c.mandate_record(WORK) == "man.da.te"
    assert "authorization" not in bridge.seen[0][1]
    await c.close()


# --- verification is as strong as before ----------------------------------------------------

def _b64d(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _keys():
    return attest.pinned(_x(_key()))


@pytest.mark.parametrize("kind", ["modes", "mandates", "debug"])
async def test_the_bridges_record_verifies_against_the_pinned_keys(monkeypatch, bridge, kind):
    """A record signed by a pinned key, for this home, fresh: verified (RT-6.25, RT-6.26,
    RT-6.31); a forged kid, another channel's record or an expired one: refused."""
    monkeypatch.setenv(release.RECORDS_ENV, bridge.url)
    c = _adapter(token=None)
    make, read, verify = {
        "modes": (mode_record, c.ask_mode_record, attest.verify_mode),
        "mandates": (mandate_record, c.mandate_record, attest.verify_mandate),
        "debug": (debug_record, c.debug_record, attest.verify_debug),
    }[kind]

    async def verified(token, channel=WORK):
        bridge.records[(kind, WORK)] = token
        return verify(await read(WORK), _keys(), channel_id=channel)

    got, why = await verified(make())
    assert got is not None and why == "" and got.channel_id == WORK
    # A forged key id: the header names a kid that is not pinned.
    good = make()
    head, payload, _sig = good.split(".")
    forged_head = json.dumps({"alg": "EdDSA", "typ": json.loads(
        _b64d(head))["typ"], "kid": "forgedkid0000000"}).encode()
    forged = _sign(forged_head, _b64d(payload))
    got, why = await verified(forged)
    assert got is None and why
    # Another home's record served for this one.
    got, why = await verified(make(), channel=OTHER_CHANNEL)
    assert got is None and why
    # An expired record.
    old = int(time.time()) - 3 * 3600
    got, why = await verified(make(iat=old))
    assert got is None and why
    await c.close()


# --- what the server says about the source --------------------------------------------------

async def test_bus_info_says_the_mandate_came_from_the_bridge(monkeypatch):
    """`source` stays "registrar" (hooks and tests read it); `from: bridge` says where."""
    from test_mandate import _Homes

    monkeypatch.setenv(attest.KEYS_ENV, _x(_key()))
    c = _Homes()
    c.mandate_records[WORK] = mandate_record()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setattr(gate, "_coord", None)
    monkeypatch.setattr(lease, "crown_held", lambda uid: False)
    got = await mandate.info(c, NOW)
    assert got["source"] == "registrar" and "from" not in got
    monkeypatch.setenv(release.RECORDS_ENV, "https://bridge.example")
    got = await mandate.info(c, NOW)
    assert got["source"] == "registrar" and got["from"] == "bridge"
