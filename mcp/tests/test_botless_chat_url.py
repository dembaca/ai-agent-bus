"""A session without a bot needs no chat URL (#612, RT-6.18 step 13).

A session whose home, guest channels and lobby all run over NATS, with no bot token, may run
without a Mattermost bot (login.botless_expected). It used to refuse to start without
CB_MM_CHAT_URL, though it never calls Mattermost. Now it starts, and each use of the chat URL
says what it does without one. The strict part: no request to Mattermost goes out at all, on
any path; each is refused before it is made (MattermostAdapter._chat, an httpx.HTTPError)."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from choirbus import compose
from choirbus.buserror import BusRuntimeError
from choirbus.client import MattermostAdapter, NoChatURL


@pytest.fixture
def botless(monkeypatch):
    """A bot-less session's settings: every channel over NATS, no token, no chat URL; every
    request httpx would send is recorded instead (none may come)."""
    monkeypatch.delenv("CB_MM_CHAT_URL", raising=False)
    monkeypatch.delenv("CB_MM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("MM_REGISTER_URL", raising=False)
    monkeypatch.delenv("CB_RECORDS_URL", raising=False)
    monkeypatch.setenv("CB_MM_CHANNEL", "agents")
    monkeypatch.setenv("CB_MM_PROJECT_CHANNEL", "home")
    monkeypatch.setenv("CB_NATS_HOMES", "home,agents")
    sent: list[str] = []

    def sync(self, request):
        sent.append(str(request.url))
        raise AssertionError(f"a request went out: {request.url}")

    async def asyn(self, request):
        sent.append(str(request.url))
        raise AssertionError(f"a request went out: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", asyn)
    return sent


def test_a_botless_session_starts_without_a_chat_url(botless):
    """#612: from_env no longer refuses; the chat URL, the registrar and the permalinks are empty."""
    adapter = MattermostAdapter.from_env()
    assert adapter.base_url == "" and adapter.register_url == ""
    assert adapter.permalink_base == ""  # ids stay plain text (links.send without a post_url)


def test_a_session_that_needs_a_bot_still_needs_the_url(botless, monkeypatch):
    """#612: only a session that may run without a bot starts without it: a channel not over
    NATS, or a token handed in, still needs CB_MM_CHAT_URL."""
    monkeypatch.setenv("CB_NATS_HOMES", "home")  # the lobby over Mattermost
    with pytest.raises(RuntimeError, match="CB_MM_CHAT_URL is required"):
        MattermostAdapter.from_env()
    monkeypatch.setenv("CB_NATS_HOMES", "home,agents")
    monkeypatch.setenv("CB_MM_BOT_TOKEN", "t" * 26)
    with pytest.raises(RuntimeError, match="CB_MM_CHAT_URL is required"):
        MattermostAdapter.from_env()


def test_no_mattermost_request_goes_out_on_any_path(botless):
    """#612, the crown's point: every path that would call Mattermost (/api/v4) is refused
    before the request, as a failed request (NoChatURL is an httpx.HTTPError), and nothing
    reaches a transport."""
    adapter = MattermostAdapter.from_env()

    async def run() -> None:
        with pytest.raises(NoChatURL):
            await adapter._api("GET", "/api/v4/users/me")
        with pytest.raises(NoChatURL):
            await adapter.upload_file("c" * 26, "a.png", b"x")
        with pytest.raises(NoChatURL):
            await adapter.file_bytes("f" * 26, limit=10)
        with pytest.raises(httpx.HTTPError):
            await adapter.get_me()
        with pytest.raises(httpx.HTTPError):
            await adapter.get_channel("c" * 26)

    asyncio.run(run())
    # the exit handler's posts: refused for the missing URL or the missing token, both before any request
    with pytest.raises((NoChatURL, BusRuntimeError)):
        adapter.post_sync("hi", channel_id="c" * 26)
    with pytest.raises((NoChatURL, BusRuntimeError)):
        adapter.post_by_name_sync("agents", "hi")
    assert adapter.shutdown_sync() == "no session"
    assert botless == []


def test_the_registrar_s_records_are_not_read_without_an_address(botless):
    """#612: without MM_REGISTER_URL and the chat URL there is no registrar: its records (ask
    mode, mandate, attestation) raise ValueError, which their readers take as "not readable",
    and no request goes anywhere (never `/register/v1` on no host)."""
    adapter = MattermostAdapter.from_env()
    with pytest.raises(ValueError, match="no registrar address"):
        adapter.attestations_url("b" * 26)
    with pytest.raises(ValueError, match="no registrar address"):
        adapter.modes_url("c" * 26)
    assert botless == []


def test_the_composed_client_of_a_botless_session_is_made(botless):
    """#612: the composition root makes the client without a chat URL (the NATS port around
    the adapter), so the server starts."""
    client = compose.client_from_env()
    assert client.permalink_base == ""
    assert botless == []
