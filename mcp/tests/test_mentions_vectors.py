"""RT-6.11 step 1, #827: the vectors the bridge's mention guard and the MCP server's reading of a mention
share (`tests/vectors/mentions.json`, the Go side: services/bridge/internal/mirror/mirror_test.go).
`out` is the text the bridge mirrors: a zero-width space after every @ outside code that Mattermost
would read as a mention. Here the same cases are held to the server's own rule (server._MENTION_RE
and _prose_parts): code is left as it was, and every mention the server reads in prose is defused."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from choirbus import server

ZWSP = "​"
VECTORS = json.loads((Path(__file__).parents[2] / "tests" / "vectors" / "mentions.json").read_text())


@pytest.mark.parametrize("case", VECTORS, ids=[c["why"] for c in VECTORS])
def test_the_bridge_defuses_what_the_server_reads_as_a_mention_and_leaves_code(case):
    text, out = case["in"], case["out"]
    assert out.replace(ZWSP, "") == text  # only zero-width spaces are added
    in_parts, out_parts = server._prose_parts(text), server._prose_parts(out)
    # code parts are left as written; the prose parts differ only by the added spaces
    assert [p for code, p in in_parts if code] == [p for code, p in out_parts if code]
    for (_, plain), (_, shown) in zip(in_parts, out_parts, strict=True):
        assert shown.replace(ZWSP, "") == plain
    # every mention the server reads in prose is defused in the bridge's text
    for code, part in out_parts:
        if not code:
            assert not server._MENTION_RE.search(part), (case["why"], part)
    # and no @ is defused in code
    assert all(ZWSP not in p for code, p in out_parts if code)
    assert not re.search(rf"@{ZWSP}\s", out)
