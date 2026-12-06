"""The unattended metrics reading against a real nats-server (#168 round 2,
RT-6.43 step 10), in the real shape: a JetStream stream and push consumers
delivering onto the two deliver subjects, so the **server** publishes the
`$JS.ACK` reply (a client cannot — NATS reserves `$JS` subjects; that was the
round's grammar finding). What it proves, on the wire, with no fakes: the
dial in nats-py's own shape (`nkeys_seed_str`, coroutine callbacks), both
consumer names in the ack metadata, and the two subjects feeding the service
view's books. Needs ``CB_TEST_NATS=1`` (``MM_TEST_NATS``, its old name, read until 0.113.0) and a binary in ``CB_NATS_SERVER`` (``MM_NATS_SERVER``, its old name)
(the same gate as test_nats_live.py)."""
from __future__ import annotations

import asyncio
import os
import secrets
import select
import subprocess
import time

import nkeys
import pytest

from console_server import config
from console_server.metrics_service import MetricsService
from console_server.nats_read import View

from test_metrics_service import _settings_unit  # the unit settings
from choirbus.natsbus import agent_name, encode_presence
from test_asks_stats import LINE, SPLIT    # the house STATS line and its split


# the nats-server binary: CB_NATS_SERVER, or MM_NATS_SERVER, its old name
NATS_SERVER = os.environ.get("CB_NATS_SERVER") or os.environ.get("MM_NATS_SERVER", "")

pytestmark = pytest.mark.skipif(
    (os.environ.get("CB_TEST_NATS") or os.environ.get("MM_TEST_NATS")) != "1" or not (
        os.path.exists(NATS_SERVER)),
    reason="needs CB_TEST_NATS=1 and a nats-server binary")


def user_seed() -> tuple[bytes, str]:
    seed32 = secrets.token_bytes(32)
    seed = nkeys.encode_seed(seed32, nkeys.PREFIX_BYTE_USER)
    return seed, nkeys.from_seed(seed).public_key.decode()


@pytest.fixture
def live_nats(tmp_path):
    """One nats-server with JetStream, two nkey users: the console's
    (subscribe-only on the two deliver subjects, publish denied outright —
    the example conf's pinned shape, untouched) and the login service's
    stand-in (the stream and consumer rights, the subjects to publish)."""
    seed, pub = user_seed()
    seed_file = tmp_path / "seed"
    seed_file.write_bytes(seed + b"\n")
    os.chmod(seed_file, 0o600)
    pseed, ppub = user_seed()
    pseed_file = tmp_path / "publisher.seed"
    pseed_file.write_bytes(pseed + b"\n")
    conf = tmp_path / "nats.conf"
    conf.write_text(f"""
listen: 127.0.0.1:-1
jetstream {{ store_dir: "{tmp_path}/js" }}
authorization {{
  users: [
    {{ nkey: "{pub}"
       permissions: {{ publish: {{ deny: ">" }}
                      subscribe: [ "deliver.metrics.presence",
                                   "deliver.metrics.stats" ] }} }},
    {{ nkey: "{ppub}"
       permissions: {{ publish: [ "presence.>", "stats.>", "$JS.API.>" ],
                      subscribe: [ "_INBOX.>" ] }} }}
  ]
}}
""")
    proc = subprocess.Popen(
        [NATS_SERVER, "-c", str(conf)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(tmp_path))
    port = None
    t0 = time.monotonic()
    while time.monotonic() - t0 < 10:
        ready, _, _ = select.select([proc.stderr], [], [], 0.2)
        for stream in ready:
            for line in stream.read1(65536).splitlines():
                if b"istening for client connections" in line:
                    port = int(line.decode().rpartition("127.0.0.1:")[2].split()[0])
                    break
        if port is not None:
            break
        if proc.poll() is not None:
            pytest.fail("nats-server died at start")
    if port is None:
        proc.kill()
        pytest.fail("no port from the nats-server")
    yield port, proc, pseed_file
    proc.terminate()
    proc.wait(timeout=5)


async def test_live_deliveries_feed_both_books(live_nats, tmp_path) -> None:
    """A presence claim and a STATS line published into the streams arrive
    through the push consumers onto the wire — the server's own `$JS.ACK`
    replies, the two consumer names — and land in the service view's fleet
    and stats book."""
    from choirbus import stats as mcp_stats
    from nats.js.api import ConsumerConfig

    port, proc, publisher_seed = live_nats
    s = config.Settings(**{**_settings_unit(tmp_path).__dict__,
                           "nats_url": f"nats://127.0.0.1:{port}",
                           "metrics_nkey_file": str(tmp_path / "seed")})
    view = View("presence", "stats")
    svc = MetricsService(s, view)
    task = asyncio.create_task(svc._run())

    import nats.aio.client as nac
    pnc = nac.Client()
    await pnc.connect([f"nats://127.0.0.1:{port}"],
                      nkeys_seed_str=publisher_seed.read_text().strip(),
                      connect_timeout=5)
    js = pnc.jetstream()
    await js.add_stream(name="PRESENCE", subjects=["presence.*.*", "presence.ask.*.*"])
    await js.add_stream(name="STATS", subjects=["stats.*"])
    await js.add_consumer("PRESENCE", config=ConsumerConfig(
        durable_name="console-metrics_presence",
        deliver_subject="deliver.metrics.presence",
        filter_subjects=["presence.*.*", "presence.ask.*.*"],
        ack_policy="none", deliver_policy="last_per_subject"))
    await js.add_consumer("STATS", config=ConsumerConfig(
        durable_name="console-metrics_stats",
        deliver_subject="deliver.metrics.stats",
        filter_subjects=["stats.*"],
        ack_policy="none", deliver_policy="all"))
    try:
        await asyncio.wait_for(svc.subscribed.wait(), 10)

        NKEY = "UDXU4RCSJNZOIQHZNWXHXORDPRTGNJAHAHFRGZNEEJCPQTT2M7NFCNF4"
        name = agent_name("dion", NKEY)
        # the second claim after the subscription (a last-per-subject
        # consumer delivers each subject's newest on subscribe)
        await js.publish(f"presence.dion.{name}", encode_presence("online", "", ""))
        await js.publish(f"stats.{name}", mcp_stats.nats_body(LINE | {"tok": LINE["tok"] | SPLIT}))
        for _ in range(100):
            if view.fleet.cards() and view.stats_lines >= 1:
                break
            await asyncio.sleep(0.05)

        assert svc.last_delivery > 0.0, "no delivery reached the reading"
        assert view.fleet.cards(), "the fleet received nothing"
        assert view.fleet.cards()[0]["state"] == "online"
        # the stats book's CONTENT (M2): the LINE's own numbers are in its
        # reports — the split is computed over the delivered line, proving
        # the real consumer name in the ack metadata parsed
        # the split's presence (a stack list) is the parse's proof; the
        # house LINE's numbers come out in whatever stack holds data
        reports = view.stats.reports()
        tokens = next((r for r in reports if r["id"] == "tokens-by-category"), None)
        assert tokens is not None, "the stats book has no split: the delivery was dropped"
        assert len(tokens["stacks"]) >= 1, "the split computed over nothing"

    finally:
        await svc.stop()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, TimeoutError):
            pass
        try:
            await pnc.drain()
        except Exception:  # noqa: BLE001 - the server may already be gone
            pass


async def test_the_reading_survives_a_server_restart(live_nats, tmp_path) -> None:
    """Round 3's blocker test: the lost callback (called with no argument)
    ends _serve, and the loop connects to the restarted server again — a
    second subscription proves it. With the old one-argument callback this
    froze (nats-py's TypeError inside its _close, `lost` never set)."""
    from nats.js.api import ConsumerConfig

    port, proc, publisher_seed = live_nats
    s = config.Settings(**{**_settings_unit(tmp_path).__dict__,
                           "nats_url": f"nats://127.0.0.1:{port}",
                           "metrics_nkey_file": str(tmp_path / "seed")})
    view = View("presence", "stats")
    svc = MetricsService(s, view)
    task = asyncio.create_task(svc._run())

    import nats.aio.client as nac
    pnc = nac.Client()
    await pnc.connect([f"nats://127.0.0.1:{port}"],
                      nkeys_seed_str=publisher_seed.read_text().strip(),
                      connect_timeout=5)
    js = pnc.jetstream()
    await js.add_stream(name="PRESENCE", subjects=["presence.*.*"])
    await js.add_consumer("PRESENCE", config=ConsumerConfig(
        durable_name="console-metrics_presence",
        deliver_subject="deliver.metrics.presence",
        filter_subjects=["presence.*.*"],
        ack_policy="none", deliver_policy="last_per_subject"))
    try:
        await asyncio.wait_for(svc.subscribed.wait(), 10)

        # the server dies: the lost callback (no argument) must fire
        proc.terminate()
        proc.wait(timeout=5)
        for _ in range(200):
            if not svc.subscribed.is_set():
                break
            await asyncio.sleep(0.05)
        assert not svc.subscribed.is_set(), "subscribed never cleared after the loss"

        # a fresh server on the SAME port (the fixture's config bound a random
        # one; the copy pins it so the reading finds it again)
        conf2 = tmp_path / "nats-restart.conf"
        conf2.write_text((tmp_path / "nats.conf").read_text().replace(
            "listen: 127.0.0.1:-1", f"listen: 127.0.0.1:{port}"))
        proc2 = subprocess.Popen(
            [NATS_SERVER, "-c", str(conf2)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(tmp_path))
        try:
            svc.subscribed.clear()          # a clean wait, not the stale set
            await asyncio.wait_for(svc.subscribed.wait(), 30)
            assert svc.subscribed.is_set()
        finally:
            proc2.terminate()
            proc2.wait(timeout=5)
    finally:
        await svc.stop()                    # awaited (M3): ends _serve at once
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, TimeoutError):
            pass
        try:
            await pnc.drain()
        except Exception:  # noqa: BLE001 - its server may already be gone
            pass
