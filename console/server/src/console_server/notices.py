"""The theft notices in the console (RT-6.34, the ADR-015 addition of 2026-11-29 "a theft
notice stays until its owner confirms it").

The login service keeps each notice in its own key-value bucket, ``BUS_NOTICES``, under the
owner's anchor (hex, as the directory keys anchors) and the notice's key:
``$KV.BUS_NOTICES.<hex anchor>.<key>``. Each console login reads its own anchor's records
through a consumer the service makes for it (``deliver.person.<login>.notices``). A copied
notice stays open until its owner says "Seen" or 30 days pass; a moved one is a report and
lives a day. "Seen" is the console's one publish: ``{"v":1,"key":…}`` on
``notice.confirm.<anchor>.<login>``, the one subject the person's credential may publish on;
the login service checks it and writes the record confirmed, which every login of that owner
then reads. Nothing answers: the outcome is the record itself.

Pure here: the decoder and the subject forms; the fleet keeps the records, the reader sends.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from mattermost_ai_agent_bus import natsbus
from mattermost_ai_agent_bus.natsbus import agent_ok

BUCKET = "BUS_NOTICES"
STREAM = "KV_" + BUCKET
CONFIRM_PREFIX = "notice.confirm"
COPIED_LIFE_SEC = 30 * 24 * 3600
MOVED_LIFE_SEC = 24 * 3600
RECORD_MAX = 512
STATES = ("open", "confirmed")

KEY_RE = re.compile(r"[a-z0-9]{16}")
HEX_RE = re.compile(r"(?:[0-9a-f]{2}){1,64}")
LOGIN_RE = re.compile(r"u[a-z2-7]{55}")
# the anchor in its subject form, as the login's own record gives it ("." as "~")
TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9~_-]{0,63}")

_REQUIRED = {"v", "key", "kind", "verdict", "iat", "exp", "state"}
_OPTIONAL = {"agent", "confirmed_at", "confirmed_by"}


@dataclass(frozen=True)
class NoticeRecord:
    key: str
    kind: str
    verdict: str
    agent: str
    iat: int
    exp: int
    state: str


def anchor_key(token: str) -> str | None:
    """The bucket's form of an anchor in its subject form: the plain anchor ("~" as ".") in
    hex, as the login service's ``notices.AnchorKey``; None for no subject token."""
    if not TOKEN_RE.fullmatch(token):
        return None
    return token.replace("~", ".").encode().hex()


def confirm_subject(token: str, login: str) -> str | None:
    """The one subject a login may publish on: its anchor token and the login."""
    if not TOKEN_RE.fullmatch(token) or not LOGIN_RE.fullmatch(login):
        return None
    return f"{CONFIRM_PREFIX}.{token}.{login}"


def _int(value: object) -> bool:
    return type(value) is int          # not a bool, not a float


def decode_record(data: bytes, key: str) -> NoticeRecord:
    """Strict: a v1 record of exactly the login service's shape, its key the subject's, its
    life within its verdict's, a confirmed one with its time and login; else ValueError."""
    if len(data) > RECORD_MAX:
        raise ValueError("record too big")
    doc = json.loads(data)
    if not isinstance(doc, dict) or not _REQUIRED <= set(doc) <= _REQUIRED | _OPTIONAL:
        raise ValueError("not the record's fields")
    v, iat, exp, state = doc["v"], doc["iat"], doc["exp"], doc["state"]
    kind, verdict, agent = doc["kind"], doc["verdict"], doc.get("agent", "")
    if not (_int(v) and v == 1):
        raise ValueError("v is not 1")
    if doc["key"] != key:
        raise ValueError("key is not the subject's")
    if kind not in natsbus.NOTICE_KINDS or verdict not in natsbus.NOTICE_VERDICTS:
        raise ValueError("kind or verdict")
    if not isinstance(agent, str) or (agent and not agent_ok(agent)):
        raise ValueError("agent is not an agent name")
    life = COPIED_LIFE_SEC if verdict == "copied" else MOVED_LIFE_SEC
    if not (_int(iat) and _int(exp) and iat < exp <= iat + life):
        raise ValueError("times")
    if state not in STATES:
        raise ValueError("state")
    if state == "open" and ("confirmed_at" in doc or "confirmed_by" in doc):
        raise ValueError("an open record names a confirmation")
    if state == "confirmed":
        at, by = doc.get("confirmed_at"), doc.get("confirmed_by")
        if not (_int(at) and at >= iat and isinstance(by, str) and LOGIN_RE.fullmatch(by)):
            raise ValueError("a confirmation without its time or login")
    return NoticeRecord(key=key, kind=kind, verdict=verdict, agent=agent, iat=iat, exp=exp,
                        state=state)
