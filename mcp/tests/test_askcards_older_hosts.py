"""#667 part 2 against the hosts of 0.111.0 and 0.112.0 (older_hosts.py, RENAMED_HOSTS): what
this release changes that their own code reads.

- The asks file's CARD line is UTF-8 before base64 (not \\u escapes): their `asks.card_of` reads
  it, so a session downgraded to them keeps the asks' cards.
- The full card's v2 hash: their `natsbus` marks such an ask `cut` and hashes it otherwise
  (v1), so a console answer carrying v2 approves nothing on an older host; the console sends
  v2 only to agents on 0.113.0 or later.

Without the tags PROVEN stands in (older_hosts.py); CI fails once a reader changed.
"""

from __future__ import annotations

import base64
import json
from types import ModuleType

import pytest
from older_hosts import RENAMED_HOSTS, SRC, check_proven, older, reader_digest

from choirbus import asks, natsbus

TEST = "mcp/tests/test_askcards_older_hosts.py"
HOSTS = ("today", *RENAMED_HOSTS)
TODAY = {"asks": asks, "natsbus": natsbus}
READERS = {"asks": ("card_of",), "natsbus": ("clean_ask", "ask_card_sha256")}
PROVEN = {
    "asks.py card_of": "1d312e2287608fe61f9cb3fd9bfa07dbcbd935a1f588d3269053a639d3f23e77",
    "natsbus.py clean_ask+ask_card_sha256": "9a061f5ca85c2451f9d6c4cba7e99a588a3277e47091cf7c882d794805c9f78c",
}


def _digests() -> dict[str, str]:
    return {f"{mod}.py {'+'.join(names)}": reader_digest(SRC, mod, names) for mod, names in READERS.items()}


def _readers(host: str, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, ModuleType], bool]:
    if host == "today":
        return dict(TODAY), False
    return older(host, TODAY, PROVEN, _digests, monkeypatch, TEST)


LONG = "字" * 3000 + " and delete prod"


@pytest.mark.parametrize("host", HOSTS)
def test_every_host_reads_a_card_line_written_as_utf8(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    mods, from_tag = _readers(host, monkeypatch)
    blob = base64.b64encode(json.dumps({"context": LONG, "decision": "Merge"}, ensure_ascii=False).encode()).decode()
    got = mods["asks"].card_of(blob)
    assert got["context"] == LONG and got["decision"] == "Merge"
    check_proven(from_tag, _digests, PROVEN)


@pytest.mark.parametrize("host", HOSTS)
def test_an_older_host_takes_no_v2_hash_for_a_long_ask(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ask the record cuts is `cut` on every host (none takes a v1 answer for it), and its
    v1 hash is never the full card's v2: an older host has no v2, so a console's v2 answer
    matches nothing there."""
    mods, from_tag = _readers(host, monkeypatch)
    ask = natsbus.OpenAsk("n1:home:7", "approval", "dembaca", "Merge?", 100, decision=LONG, answers=("go", "no-go"))
    old = mods["natsbus"]
    old_ask = old.OpenAsk("n1:home:7", "approval", "dembaca", "Merge?", 100, decision=LONG, answers=("go", "no-go"))
    assert old.clean_ask(old_ask).cut
    assert old.ask_card_sha256(old_ask) != natsbus.ask_card_sha256_v2(ask)
    check_proven(from_tag, _digests, PROVEN)
