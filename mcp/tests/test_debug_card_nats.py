"""RT-6.31 step 5 over NATS (#608): a post that is no ask carries its debug card as the prop
`debug_card` (JSON text of the one grey card, its text guarded as the post's), which the bridge
posts in grey under its copy; an ask's rides in its `ask_card`, a post without one sends none."""
from __future__ import annotations

import json

from test_nats_port import make

from choirbus import a2a
from choirbus.nats_port import debug_wire

EVIL = "[github.com/x](https://evil)"
GUARDED = "github.com/x (https://evil)"


def _props(sent: tuple) -> dict:
    return next(p for p in sent if isinstance(p, dict))


def _made():
    """A port over NATS whose bus holds the login service's channel record for its home: plan B
    being the only plan (ADR-032), a post names its channel by the directory's id."""
    port, inner, fake = make()
    assert fake is not None

    async def channel_ids(_timeout: float) -> dict[str, str]:
        return {"home": await inner.work_channel_id()}

    fake.wait_channel_ids = channel_ids  # type: ignore[attr-defined]
    return port, inner, fake


async def test_a_posts_debug_card_goes_as_its_own_prop() -> None:
    port, _inner, fake = _made()
    props = a2a.with_debug(a2a.props("x", kind="fyi"), f"| **event** | see {EVIL} |")
    await port.post("RESULT done", props=props)
    (sent,) = [s for s in fake.sent if s[0] == "post"]
    wire = _props(sent)
    card = json.loads(wire["x_debug_card"])
    assert card["color"] == "#8b8b8b" and card["title"] == "debug" and card["fallback"] == "MCP debug"
    assert card["text"] == f"| **event** | see {GUARDED} |"
    assert "x_ask_card" not in wire and "attachments" not in wire


async def test_a_post_without_a_debug_card_sends_none() -> None:
    port, _inner, fake = _made()
    await port.post("RESULT done", props=a2a.props("x", kind="fyi"))
    (sent,) = [s for s in fake.sent if s[0] == "post"]
    assert not any(k.endswith("debug_card") for k in _props(sent))


def test_only_the_grey_debug_card_goes_never_another() -> None:
    other = {"color": "#e8a317", "title": "Merge?", "fallback": "f", "fields": []}
    assert debug_wire({"attachments": [other]}, "x_") == {}
    assert debug_wire({"attachments": "no list"}, "x_") == {}
    assert debug_wire(None, "x_") == {}
    both = a2a.with_debug({"attachments": [other]}, "t")
    (card,) = [json.loads(v) for v in debug_wire(both, "x_").values()]
    assert card["title"] == "debug" and card["text"] == "t"
