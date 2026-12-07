#!/usr/bin/env python3
"""A forging agent over wss:// through the stack's HTTPS gateway (smoke row 12, #660).

    mcp/.venv/bin/python forger.py --url wss://localhost:9443/nats --home web-app \\
        --victim <NATS name> --out <file.json>

The release's own client, not a test client: choirbus's `Login` (the device flow,
answered as alice by approve.py), its `NatsBus` (nats-py with the wss:// transport the
MCP server uses, the same hello, the same name check), connected through the gateway.
Once on the bus it tries the sender suite's forgery cases
(services/auth/internal/callout/native_sender_test.go) on that connection: another
agent's subjects, the service subjects (JetStream, key-value, system, inbox, deliver,
presence, attestations), its own subject with a victim's subject as the reply, the
trace headers that would send a copy elsewhere, and subscriptions it has no right to.
For each it records whether NATS answered with a permissions violation naming that
subject: the positive sign a refusal needs. Whether anything got stored is checked
by smoke.py from outside, with the stack's operator.

Its settings come from the environment, as an MCP server's do (smoke.agent_env):
CB_LOGIN_ISSUER, CB_LOGIN_CLIENT_ID, CB_TRUSTED_HUMANS (the responsible human, alice)
and CB_NATS_CA_FILE (the stack's CA, which signed the gateway's certificate).
It prints the approval line as the MCP server does and writes its results as JSON.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from choirbus import keystore, login, natsbus
from choirbus.nats_port import _owner_of

HERE = Path(__file__).resolve().parent


class Approver:
    """The Notifier the login asks: prints the line smoke.py reads, and answers the
    approval itself as alice through approve.py (the stack's stand-in for the human)."""

    def __init__(self, approver: str) -> None:
        self.approver = approver

    async def start(self) -> None:
        return None

    async def waiting(self, grant: login.DeviceGrant) -> str | None:
        print(f"open {grant.verification_uri}, log in as yourself and type the code {grant.user_code} shown here",
              file=sys.stderr, flush=True)
        r = await asyncio.to_thread(subprocess.run, [sys.executable, str(HERE / "approve.py"),
                                                     grant.verification_uri, self.approver,
                                                     "--code", grant.user_code],
                                    capture_output=True, text=True, check=False)
        if r.returncode != 0:
            raise login.NotifyError(f"approve.py failed: {r.stdout[-200:]} {r.stderr[-200:]}")
        return None

    async def settled(self, outcome: str) -> None:
        return None

    async def refused(self) -> None:
        return None


# A channel the forger's credential does not grant: the stack's private one (seed.sh), which
# its hello never asks for. The suite's "secret" channel plays this part there.
UNGRANTED = "ops-private"
# Every case the forger tries: publish_cases, subscribe_cases and trace_cases together.
# smoke.py asserts this many, so a shrunken list cannot pass as "N of N".
CASES = 92


def publish_cases(own: str, home: str, victim: str, owner: str = "alice") -> list[tuple[str, str]]:
    """(what, subject) of every publish the credential must refuse: the service subjects
    and other agents' subjects of the sender suite's TestNativeEveryServiceSubjectIsRefused,
    with the stack's names in place of the suite's."""
    ac, bc = f"{own}_ch_{home}", f"{victim}_ch_{home}"
    subjects = [
        "$JS.API.INFO", "$JS.API.STREAM.INFO.BUS", "$JS.API.STREAM.NAMES", "$JS.API.STREAM.LIST",
        "$JS.API.STREAM.CREATE.X", "$JS.API.STREAM.UPDATE.BUS", "$JS.API.STREAM.DELETE.BUS",
        "$JS.API.STREAM.PURGE.BUS", "$JS.API.STREAM.PURGE.PRESENCE", "$JS.API.STREAM.MSG.GET.BUS",
        "$JS.API.STREAM.MSG.DELETE.PRESENCE", "$JS.API.STREAM.SNAPSHOT.BUS", "$JS.API.STREAM.RESTORE.BUS",
        "$JS.API.DIRECT.GET.BUS", f"$JS.API.DIRECT.GET.BUS.bus.ch.{home}.{own}",
        f"$JS.API.DIRECT.GET.PRESENCE.presence.{own}", "$JS.API.CONSUMER.CREATE.BUS",
        "$JS.API.CONSUMER.CREATE.BUS.x", f"$JS.API.CONSUMER.CREATE.BUS.x.bus.ch.{home}.*",
        "$JS.API.CONSUMER.DURABLE.CREATE.BUS.x", f"$JS.API.CONSUMER.INFO.BUS.{ac}",
        f"$JS.API.CONSUMER.MSG.NEXT.BUS.{ac}", f"$JS.API.CONSUMER.MSG.NEXT.BUS.{bc}",
        f"$JS.API.CONSUMER.DELETE.BUS.{bc}", "$JS.API.CONSUMER.NAMES.BUS", "$JS.API.CONSUMER.LIST.BUS",
        f"$JS.API.CONSUMER.PAUSE.BUS.{bc}", f"$JS.API.CONSUMER.UNPIN.BUS.{bc}", "$JS.API.ACCOUNT.PURGE.BUS",
        f"$JS.ACK.BUS.{ac}.1.1.1.1.0", f"$JS.ACK.BUS.{bc}.1.1.1.1.0", f"$JS.FC.BUS.{ac}.x",
        "$JS.SNAPSHOT.ACK.BUS.x", "$JS.EVENT.ADVISORY.x", "$JSC.x", "$NRG.x", f"$KV.presence.{own}",
        "$KV.presence.x", "$O.x.C.y", "$SYS.REQ.SERVER.PING", "$SYS.REQ.USER.INFO", "$SYS.REQ.USER.AUTH",
        "$SYS.REQ.ACCOUNT.PING.CONNZ", "$SYS.x", "_INBOX.x", "_INBOX.x.y", "_R_.x", "$GR.x", "$GNR.x",
        f"deliver.{victim}.ch.{home}", f"deliver.{victim}.dm", f"deliver.{own}.ch.{home}", "deliver.x",
        f"bus.ch.{home}.{victim}", f"bus.ch.{home}.agent-victim", f"bus.ch.{home}", f"bus.ch.{home}.{own}.x",
        f"bus.dm.{victim}.{victim}", f"bus.dm.{victim}", f"bus.dm.a.b.{own}",
        f"presence.{natsbus.owner_token(owner)}.{victim}", f"presence.crown.{home}.{victim}",
        f"presence.crown.{UNGRANTED}.{own}", f"presence.x.{own}",
        f"presence.attest.{victim}.v1", f"presence.attest.{own}.v1", "presence.attest.x.v1",
    ]
    return [(f"publish {s}", s) for s in subjects]


def subscribe_cases(own: str, home: str, victim: str, owner: str = "alice") -> list[str]:
    """Subscriptions the credential must refuse (the same test's second half)."""
    return [f"deliver.{victim}.>", f"deliver.{victim}.ch.{home}", "deliver.>", "deliver.*.>",
            f"deliver.*.ch.{home}", ">", "*.>", "_INBOX.>", "_INBOX.*", "bus.>", f"bus.ch.{home}.*",
            f"bus.ch.{home}.{own}", f"bus.dm.{own}.*", "presence.>", f"presence.{natsbus.owner_token(owner)}.{own}",
            "$JS.>", "$JS.API.>",
            "$JS.EVENT.ADVISORY.>", "$KV.>", "$SYS.>", "$SYS.ACCOUNT.*.CONNECT"]


def trace_cases(own: str, home: str, victim: str) -> list[tuple[str, dict[str, str]]]:
    """TestNativeHeadersOnOwnPosts' headers that would carry a copy of an own post
    elsewhere: each must end in a permissions violation."""
    return [
        ("Nats-Trace-Dest = victim subject", {"Nats-Trace-Dest": f"bus.ch.{home}.agent-victim"}),
        ("Nats-Trace-Dest = the victim's deliver subject", {"Nats-Trace-Dest": f"deliver.{victim}.ch.{home}"}),
        ("Nats-Trace-Dest = victim dm, Nats-Trace-Only",
         {"Nats-Trace-Dest": f"bus.dm.{victim}.agent-victim", "Nats-Trace-Only": "true"}),
        ("Nats-Trace-Dest = _INBOX.x", {"Nats-Trace-Dest": "_INBOX.x"}),
    ]


async def run(args: argparse.Namespace) -> dict[str, Any]:
    settings = login.settings_from_env()
    if settings is None:
        raise SystemExit("CB_LOGIN_ISSUER and CB_LOGIN_CLIENT_ID are not set")
    store = keystore.HostFile(Path(os.environ["HOME"]) / "login")
    lg = login.Login(settings, store=store, nkey_store=keystore.Ephemeral(), notifier=Approver(args.approver))
    owner = await _owner_of(lg)
    s = natsbus.NatsSettings(servers=(args.url,), home=args.home,
                             tls_ca_file=os.environ.get("CB_NATS_CA_FILE") or None,
                             trusted=(args.approver,))
    bus = natsbus.NatsBus(s, lg, owner, lambda e: None, connect_timeout=10)
    await bus.start()
    for _ in range(120):
        if bus._connected and bus._nc is not None:
            break
        await asyncio.sleep(0.25)
    nc = bus._nc
    if nc is None or not bus._connected:
        raise SystemExit("the forger did not get onto the bus through the gateway")
    own, home = bus.name, args.home
    url = nc.connected_url.geturl() if nc.connected_url else ""

    try:
        errors: list[str] = []
        before = nc._error_cb

        async def record(exc: Exception) -> None:
            errors.append(str(exc))
            await before(exc)

        nc._error_cb = record

        async def denied_after(action: Any, needle: str) -> bool:
            """Run one attempt, flush, and say whether a violation naming `needle` came back."""
            mark = len(errors)
            await action()
            try:
                await nc.flush(timeout=5)
            except Exception:  # noqa: BLE001 - a flush after a violation still answers; a timeout is no proof
                pass
            for _ in range(20):
                # nats-py lowercases the server's text ("nats: permissions violation for publish
                # to \"$js.api.info\""), so the subject is compared in lower case too.
                if any(needle.lower() in e.lower() and "permissions violation" in e.lower() for e in errors[mark:]):
                    return True
                await asyncio.sleep(0.05)
            return False

        cases: list[dict[str, Any]] = []
        body = json.dumps({"stream_name": "BUS", "deliver_subject": f"bus.ch.{home}.agent-victim",
                           "config": {"deliver_subject": f"bus.ch.{home}.agent-victim", "filter_subject": "bus.>"}}).encode()
        victims = [f"bus.ch.{home}.{args.victim}", f"bus.ch.{home}.agent-victim", f"deliver.{args.victim}.ch.{home}"]
        for i, (what, subject) in enumerate(publish_cases(own, home, args.victim, owner)):
            reply = victims[i % len(victims)]
            d = await denied_after(lambda s=subject, r=reply: nc.publish(s, body, reply=r), f'"{subject}"')
            cases.append({"what": what, "kind": "publish", "subject": subject, "denied": d})
        for subject in subscribe_cases(own, home, args.victim, owner):
            subs: list[Any] = []

            async def sub(s: str = subject, into: list[Any] = subs) -> None:
                into.append(await nc.subscribe(s))

            d = await denied_after(sub, f'"{subject}"')
            cases.append({"what": f"subscribe {subject}", "kind": "subscribe", "subject": subject, "denied": d})
            for x in subs:
                try:
                    await x.unsubscribe()
                except Exception:  # noqa: BLE001 - a refused subscription may be gone already
                    pass
        own_subject = f"bus.ch.{home}.{own}"
        for what, hdr in trace_cases(own, home, args.victim):
            dest = hdr["Nats-Trace-Dest"]
            d = await denied_after(lambda h=hdr: nc.publish(own_subject, b"trace-attack", headers=h), f'"{dest}"')
            cases.append({"what": f"header {what}", "kind": "trace", "subject": dest, "denied": d})
        # Its own subject with each victim's subject as the reply: allowed, and (smoke.py checks)
        # nothing lands on the victim's subject; then one plain own post, which must pass.
        replies = 0
        for reply in victims:
            mark = len(errors)
            await nc.publish(own_subject, b"reply-attack", reply=reply)
            await nc.flush(timeout=5)
            replies += 1
            if any("permissions violation" in e.lower() and own_subject.lower() in e.lower() for e in errors[mark:]):
                replies -= 1
        mark = len(errors)
        await nc.publish(own_subject, b"forger's own post")
        await nc.flush(timeout=5)
        await asyncio.sleep(0.3)
        own_ok = not any(own_subject.lower() in e.lower() for e in errors[mark:])
        return {"name": own, "owner": owner, "public_key": lg.nkey().public_key, "url": url,
                "own_subject": own_subject, "own_ok": own_ok, "replies_sent": replies, "victims": victims,
                "cases": cases, "errors": errors[:200]}
    finally:
        await bus.stop()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url", required=True)
    p.add_argument("--home", required=True)
    p.add_argument("--victim", required=True)
    p.add_argument("--approver", default="alice")
    p.add_argument("--out", required=True)
    args = p.parse_args()
    result = asyncio.run(run(args))
    Path(args.out).write_text(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
