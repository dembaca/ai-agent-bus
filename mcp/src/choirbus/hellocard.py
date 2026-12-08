"""What the session's card states, kept current (#688, RT-6.14 step 1, RT-6.37 step 6).

`announce` states model, task, branch and project; the presence of a NATS home carries them,
and the roster reads them from the agent's newest card. Two things keep it current:

- a second `announce` replies in the agent's HELLO thread with the new card instead of opening
  another HELLO (server.announce);
- where the harness reports the model per turn (Claude Code's status line, the OpenCode
  plugin's assistant messages), the report's `model` updates the card by itself, and one line in
  the HELLO thread notes the switch: only when the model really changed, at most one line a
  minute (LINE_EVERY), so a status line refreshed every few seconds never posts per refresh.
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any

MODEL_CHARS = 80  # a model's name as a report gives it ("Opus 5.5", "anthropic/claude-opus-5-5")
LINE_EVERY = 60.0  # the least time between two model lines in the HELLO thread
# What a reported model may hold: a plain name, never a mention or Markdown (7jy3's read of #707).
_PLAIN = re.compile(r"[A-Za-z0-9 ·./:_()-]+")

# The card's data, shared with server.announce (server._hello is this dict).
CARD: dict[str, str] = {}
_last_line = 0.0


def model_of(body: Mapping[str, Any]) -> str:
    """The model a report names, one printable line of at most MODEL_CHARS; '' for none."""
    raw = body.get("model") if isinstance(body, Mapping) else None
    if not isinstance(raw, str):
        return ""
    text = " ".join(raw.split())
    if not text or len(text) > MODEL_CHARS or not _PLAIN.fullmatch(text):
        return ""
    return text


def reported(model: str, now: float | None = None) -> tuple[bool, str | None]:
    """A reported model: (whether the card changed, the line to post or None). The last report is
    kept apart from the announced model (`reported`), since a harness names a model in its own
    form ("Opus 5.5") and an announce in another ("Claude Code · Opus 5.5"): only a report that
    differs from an earlier report is a switch. The card takes it then, with a line
    `model: <old> → <new>` when none went out within LINE_EVERY. The first report changes the
    card only where no announce named a model."""
    global _last_line
    if not model or CARD.get("reported") == model:
        return False, None
    before = CARD.get("reported", "")
    CARD["reported"] = model
    if not before:
        if CARD.get("model"):
            return False, None
        CARD["model"] = model
        return True, None
    CARD["model"] = model
    at = time.monotonic() if now is None else now
    if at - _last_line < LINE_EVERY:
        return True, None
    _last_line = at
    return True, f"model: {before} → {model}"


def changes(stated: Mapping[str, str]) -> list[str]:
    """What a new announce changes against the card, as `<field>: <old> → <new>` (or `<field>:
    <new>` where the card stated none), in a fixed order; [] when nothing changed."""
    out = []
    for name in ("task", "model", "branch", "project", "capabilities"):
        new, old = stated.get(name, ""), CARD.get(name, "")
        if new != old:
            out.append(f"{name}: {old} → {new}" if old else f"{name}: {new}")
    return out
