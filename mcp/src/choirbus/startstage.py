"""What failed at a session's start, said to the person with the next step (issue #825).

Each stage of a start (name, settings, login, nats, home) that fails reports here; a
success of that stage clears it. The reports are shown in bus_info (`for_person`), in the
start notes of the session-start hook and by `/choirbus:join`; the file `start-stage.json`
in the state directory lets the join command say it when no server answers (RT-6.48,
RT-6.34, RT-6.10, RT-6.50). After the same refusal three times in five minutes the next
start stops instead of trying again (`stopped`).

The standard library only: entry.py imports it before the other modules. The module takes
ready texts, never a token, a code or a URL query: texts are cut and stripped of control
characters, and the file holds exactly stage, why, step, at, count, key.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

STAGES = ("name", "settings", "login", "nats", "home")
FILE_NAME = "start-stage.json"
KEYS = ("stage", "why", "step", "at", "count", "key")
MAX_TEXT = 300
WINDOW = 300          # seconds in which refused starts of the same kind count together
STOP_AFTER = 3

_entries: dict[str, dict[str, Any]] = {}


def path() -> Path:
    """The file, beside the session files (session_file.state_dir, without importing it)."""
    base = Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state"))
    return base / "choirbus" / FILE_NAME


def sanitise(text: object) -> str:
    """One line of plain text: control characters dropped, at most MAX_TEXT characters."""
    if not isinstance(text, str):
        return ""
    spaced = text.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    clean = "".join(c for c in spaced if c.isprintable())  # the other control characters go
    return " ".join(clean.split())[:MAX_TEXT]


def _load() -> dict[str, dict[str, Any]]:
    """The file's entries by stage; {} when absent or unreadable."""
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in data if isinstance(data, list) else []:
        if (isinstance(item, dict) and item.get("stage") in STAGES
                and isinstance(item.get("at"), (int, float)) and isinstance(item.get("count"), int)):
            out[item["stage"]] = {k: item.get(k, "" if k not in ("at", "count") else 0) for k in KEYS}
    return out


def _save(dropped: str = "") -> None:
    """Write the file (this process's entries over what earlier starts left, minus the
    dropped stage), 0600 and atomically; best effort."""
    target = path()
    try:
        rows = {s: e for s, e in _load().items() if s != dropped} | _entries
        if not rows:
            target.unlink(missing_ok=True)
            return
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".start-stage-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump([{k: e[k] for k in KEYS} for e in rows.values()], fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        log.debug("start stage file not written: %s", type(exc).__name__)


def report(stage: str, why: str, step: str, *, key: str = "") -> None:
    """A stage failed: remember it, log it, persist it. The same (stage, why) again within
    WINDOW seconds counts up, else it starts at 1."""
    if stage not in STAGES:
        raise ValueError(f"unknown start stage {stage!r}")
    why, step, key = sanitise(why), sanitise(step), sanitise(key)
    now = int(time.time())
    mine = _entries.get(stage)
    before = mine or _load().get(stage)
    same = bool(before and before["why"] == why and now - before["at"] <= WINDOW)
    # a second report of the same text within one process is the same refused start
    count = (int(before["count"]) + (0 if mine and mine["why"] == why else 1)) if same and before else 1
    _entries[stage] = {"stage": stage, "why": why, "step": step, "at": now, "count": count, "key": key}
    log.warning("start stage %s: %s; next: %s", stage, why, step)
    _save()


def clear(stage: str) -> None:
    """A success of the stage: its entry and its count go, here and in the file."""
    had = _entries.pop(stage, None) is not None
    if had or stage in _load():
        _save(dropped=stage)


def current() -> list[dict[str, Any]]:
    """This process's reports: stage, why, step, at, count."""
    return [{k: e[k] for k in ("stage", "why", "step", "at", "count")} for e in _entries.values()]


def refusals(stage: str, why: str) -> int:
    """The consecutive refused starts of this (stage, why) within the last WINDOW seconds."""
    e = _load().get(stage)
    if not e or e["why"] != sanitise(why) or time.time() - e["at"] > WINDOW:
        return 0
    return int(e["count"])


def stopped(stage: str) -> str:
    """'' normally; after STOP_AFTER refusals of the stage's current why, the sentence."""
    e = _load().get(stage)
    if not e or time.time() - e["at"] > WINDOW or e["count"] < STOP_AFTER:
        return ""
    return (f"stopped after {e['count']} refused starts in 5 minutes; after fixing: restart "
            f"the session (or delete {path()})")


def _text(e: dict[str, Any]) -> str:
    return f"{e['stage']}: {e['why']}. Next: {e['step']}."


def line() -> str:
    """One plain sentence for the person; '' when no stage failed."""
    return " | ".join(f"Choirbus start: {_text(e)}" for e in current())


def note() -> str:
    """The same text for the session-start notes."""
    return line()
