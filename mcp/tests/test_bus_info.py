"""bus_info off the bus says so instead of failing (RT-6.1, step 3); while the no-bot decision
is open it names the login it waits for, and once the decision needs a bot it gives the reason
(#427)."""

import asyncio
import json

from choirbus import nobot, server


class _NoBotClient:
    """A client without a Mattermost bot: get_me raises, as client.py does without a token."""

    work_channel_name = "ai-agent-bus-dev"
    guest_channel_names: tuple[str, ...] = ()
    channel_name = ""

    async def get_me(self):
        raise RuntimeError("bot token required (outside a corral sandbox: session_start or "
                           "CB_MM_BOT_TOKEN)")


def test_off_the_bus(monkeypatch):
    for var in ("CB_MM_CHAT_URL", "CB_MM_CHAT_URL", "CB_MM_BOT_TOKEN", "CB_MM_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_client", None)
    out = json.loads(asyncio.run(server.bus_info()))
    assert out["on_bus"] is False and out["version"] == server.VERSION
    assert "required" in out["reason"]
    assert server._client is None


def test_while_the_no_bot_decision_is_open_it_says_the_login_is_awaited(monkeypatch):
    """#427 point 4: before nobot.hold() there is a login in flight, so bus_info says that
    instead of the generic text that sent the smoke test looking for a missing token."""
    nobot.reset()
    monkeypatch.setattr(server, "_client", _NoBotClient())
    monkeypatch.setattr(nobot, "deferrable", lambda client, environ=None: True)
    try:
        out = json.loads(asyncio.run(server.bus_info()))
    finally:
        nobot.reset()
    assert out["on_bus"] is False
    assert out["reason"].startswith("waiting for the NATS login")
