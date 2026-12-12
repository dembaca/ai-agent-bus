"""What failed at a session's start, said to the person with the next step (issue #825).

Each stage of a start (name, settings, login, nats, home) that fails reports here; a
success of that stage clears it. The reports are shown in bus_info (`for_person`), in the
start notes of the session-start hook and by `/choirbus:join`; the file
`start-stage-sid-<key>.json` (or `start-stage-<key>.json` without a session id, keyed as
the endpoint files are) in the state directory lets the join command say it when no server
answers (RT-6.48, RT-6.34, RT-6.10, RT-6.50). After the same refusal three times in five
minutes the next start stops instead of trying again (`stopped`), until one of the stage's
inputs changes (`inputs_key`) or the person asks again (`reset_stops`).

The standard library only: entry.py imports it before the other modules. Texts are cut,
stripped of control characters, URL queries, tokens and codes (`sanitise`); the file holds
exactly stage, why, step, at, count, key (a hash of the inputs, never a value).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

STAGES = ("name", "settings", "login", "nats", "home")
KEYS = ("stage", "why", "step", "at", "count", "key")
MAX_TEXT = 300
WINDOW = 300          # seconds in which refused starts of the same kind count together
STOP_AFTER = 3
# The settings a start's stages read (served settings are in os.environ by the login's start).
INPUTS = ("CB_LOGIN_ISSUER", "CB_LOGIN_CLIENT_ID", "CB_NATS_URL", "CB_JOIN_URL", "CB_SETTINGS_URL",
          "CB_SETTINGS_FINGERPRINT", "CB_MM_PROJECT_CHANNEL", "CB_NATS_HOMES")

_entries: dict[str, dict[str, Any]] = {}
_notes: list[dict[str, Any]] = []   # this process's stops: shown, never written to the file


def _sha1_16(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def _name() -> str:
    """The file's name, keyed as session_file.keyed_path and cb_bus_file key the endpoint file:
    the session id, else the workspace (not imported from there: this module needs the
    standard library only)."""
    sid = "".join(os.environ.get("CLAUDE_CODE_SESSION_ID", "").split())
    if sid:
        return f"start-stage-sid-{_sha1_16(sid)}.json"
    for var in ("CLAUDE_PROJECT_DIR", "CB_WORKSPACE"):
        value = os.environ.get(var, "").strip()
        if value:
            return f"start-stage-{_sha1_16(os.path.realpath(value))}.json"
    return f"start-stage-{_sha1_16(os.path.realpath(os.getcwd()))}.json"


def path() -> Path:
    """This session's file, beside the session files (session_file.state_dir, without importing it)."""
    base = Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state"))
    return base / "choirbus" / _name()


_URL = re.compile(r"(https?://[^\s?#]*)[?#]\S*", re.IGNORECASE)
_JWT = re.compile(r"eyJ[\w-]*\.[\w-]*\.[\w-]*")
_LABELLED = re.compile(r"\b(user_code|device_code|code|token|secret)(\s*[:=]\s*|\s+)\S+", re.IGNORECASE)
_LONG = re.compile(r"[A-Za-z0-9_-]{32,}")


def sanitise(text: object) -> str:
    """One line of plain text: control characters dropped, every URL's query and fragment cut,
    a JWT, a labelled code, token or secret and any long run of key characters replaced, at
    most MAX_TEXT characters."""
    if not isinstance(text, str):
        return ""
    spaced = text.replace("\n", " ").replace("\r", " ").replace("\t", " ")
    clean = " ".join("".join(c for c in spaced if c.isprintable()).split())  # the other control characters go
    clean = _URL.sub(r"\1", clean)
    clean = _JWT.sub("<token>", clean)
    clean = _LABELLED.sub(lambda m: f"{m.group(1).lower()} <redacted>", clean)
    return _LONG.sub("<redacted>", clean)[:MAX_TEXT]


def inputs_key() -> str:
    """A digest of the names and values of the settings a start reads, so that a stop holds
    only while they stay as they were; the digest alone is kept, never a value."""
    h = hashlib.sha256()
    for name in INPUTS:
        h.update(f"{name}={os.environ.get(name, '')}\0".encode())
    return h.hexdigest()[:16]


def _read() -> dict[str, dict[str, Any]]:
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


def _write(rows: dict[str, dict[str, Any]]) -> None:
    target = path()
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


@contextmanager
def _locked() -> Iterator[None]:
    """An exclusive lock on a file beside this session's file; best effort (none when it
    cannot be made)."""
    fh = None
    try:
        target = path()
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fh = open(target.with_name(target.name + ".lock"), "a")  # noqa: SIM115
        fcntl.flock(fh, fcntl.LOCK_EX)
    except OSError:
        if fh is not None:
            fh.close()
        fh = None
    try:
        yield
    finally:
        if fh is not None:
            fh.close()  # closing releases the lock


def _update(change: Callable[[dict[str, dict[str, Any]]], object]) -> None:
    """Read the file, let `change(rows)` alter the rows, write them back: one step under the
    lock, so one stage's change never drops another's row. Best effort."""
    try:
        with _locked():
            rows = _read()
            change(rows)
            _write(rows)
    except OSError as exc:
        log.debug("start stage file not written: %s", type(exc).__name__)


def report(stage: str, why: str, step: str, *, key: str | None = None, log_it: bool = True) -> None:
    """A stage failed: remember it, log it, persist it with the key of the inputs now
    (`inputs_key`). The same (stage, why) again within WINDOW seconds counts up, else it
    starts at 1. `log_it` False: the caller's own line is the report (a refusal at the start
    prints exactly one line, #856), so nothing is logged here."""
    if stage not in STAGES:
        raise ValueError(f"unknown start stage {stage!r}")
    why, step = sanitise(why), sanitise(step)
    key = inputs_key() if key is None else sanitise(key)
    now = int(time.time())
    mine = _entries.get(stage)

    def change(rows: dict[str, dict[str, Any]]) -> None:
        before = mine or rows.get(stage)
        same = bool(before and before["why"] == why and now - before["at"] <= WINDOW)
        # a second report of the same text within one process is the same refused start
        count = (int(before["count"]) + (0 if mine and mine["why"] == why else 1)) if same and before else 1
        _entries[stage] = rows[stage] = {"stage": stage, "why": why, "step": step, "at": now,
                                         "count": count, "key": key}

    _update(change)
    if stage not in _entries:  # the file could not be read or written: count in this process alone
        _entries[stage] = {"stage": stage, "why": why, "step": step, "at": now, "count": 1, "key": key}
    if log_it:
        log.warning("start stage %s: %s; next: %s", stage, why, step)


def clear(stage: str) -> None:
    """A success of the stage: its entry and its count go, here and in the file."""
    _entries.pop(stage, None)
    _notes[:] = [n for n in _notes if n["stage"] != stage]
    if path().exists():
        _update(lambda rows: rows.pop(stage, None))


def reset_stops() -> None:
    """The person asked to join again: every stop is lifted (the counts go to 0, the rows
    stay for /choirbus:join to read)."""
    _notes.clear()
    for e in _entries.values():
        e["count"] = 0

    def change(rows: dict[str, dict[str, Any]]) -> None:
        for e in rows.values():
            e["count"] = 0

    if path().exists():
        _update(change)


def note_stop(stage: str, text: str) -> None:
    """A start refused because of a stop: an entry of this process (shown by `current`, `line`
    and `note`), not a row of the file, so the count stays what the refusals made it."""
    _notes[:] = [n for n in _notes if n["stage"] != stage]
    _notes.append({"stage": stage, "why": sanitise(text), "step": "restart the session after the fix",
                   "at": int(time.time()), "count": 0})


def current() -> list[dict[str, Any]]:
    """This process's reports: stage, why, step, at, count."""
    rows = [{k: e[k] for k in ("stage", "why", "step", "at", "count")} for e in _entries.values()]
    return [*rows, *({k: n[k] for k in ("stage", "why", "step", "at", "count")} for n in _notes)]


def refusals(stage: str, why: str) -> int:
    """The consecutive refused starts of this (stage, why) within the last WINDOW seconds."""
    e = _read().get(stage)
    if not e or e["why"] != sanitise(why) or time.time() - e["at"] > WINDOW:
        return 0
    return int(e["count"])


def stopped(stage: str) -> str:
    """'' normally; after STOP_AFTER refusals of the stage's current why with the inputs as
    they are now, the sentence."""
    e = _read().get(stage)
    if not e or time.time() - e["at"] > WINDOW or e["count"] < STOP_AFTER or e["key"] != inputs_key():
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
