"""#702: the NATS port's own refusals reach the agent with their reason.

A plain `NatsPortError`'s text goes through the credential scan of a tool's error
(`server._cause_text`, `secret_scan.error_text`), which hides the whole text on a secret's word
anywhere, also inside "signal", "session" or "key". The port's refusals are written from
literals and its own channel names, so they are `NatsPortRefusal`s (a `BusError`), shown as
written. What a caller passed in is never put into one; an error that may carry it stays a
`NatsPortError` and is still judged."""
from __future__ import annotations

import ast
from pathlib import Path

from choirbus import nats_port, server
from choirbus.nats_port import NatsPortError, NatsPortRefusal

SRC = Path(nats_port.__file__).read_text()
# What a refusal's text may hold besides literals: the port's own names and constants, never a
# value a caller passed in (a channel parsed from the caller's id stays a NatsPortError).
OWN = {"name", "n", "channel", "what", "', '.join(self._homes)", "self._s.home",
       "bridge_requests.HISTORY_SEC"}


def _refusal_values() -> list[tuple[int, str]]:
    out = []
    for node in ast.walk(ast.parse(SRC)):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) \
                and getattr(node.exc.func, "id", "") == "NatsPortRefusal":
            for part in ast.walk(node.exc):
                if isinstance(part, ast.FormattedValue):
                    out.append((node.lineno, ast.unparse(part.value)))
    return out


def test_a_refusal_holds_only_literals_and_the_port_s_own_names():
    """The 👑's guard on #702: a later edit cannot put a caller's value into a refusal that
    passes the credential scan unjudged."""
    values = _refusal_values()
    assert values, "no NatsPortRefusal with a value found: the walk reads nothing"
    assert all(v in OWN for _, v in values), [x for x in values if x[1] not in OWN]


def test_the_piece_7_refusal_reaches_the_caller_whole():
    """Row 8's run 1 (#702): "signal" held "sig", a secret's word, so only the type came through."""
    exc = NatsPortRefusal("replies and reactions to people's posts in ~web-app go over NATS (plan B "
                          "piece 7), but no fresh signal of the bridge says it posts them there: "
                          "nothing sent; try again later")
    shown = server._cause_text(exc)
    assert "no fresh signal of the bridge" in shown and "details hidden" not in shown


def test_the_unplaced_root_refusal_names_channel_id():
    text = server._cause_text(NatsPortRefusal(
        "the channel of the root post is not known here (…): pass channel_id, the ~name of the "
        "post's channel; nothing sent"))
    assert "pass channel_id" in text


def test_a_plain_port_error_with_a_token_still_hides():
    """The guard stays: a NatsPortError (what may carry a caller's value) is judged as before."""
    shown = server._cause_text(NatsPortError("refused for token abc123def456ghi789jkl0mn"))
    assert "abc123" not in shown and "details hidden" in shown
