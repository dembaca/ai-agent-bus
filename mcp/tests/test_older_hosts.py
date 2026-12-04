"""The reader-scoped digest of older_hosts.py (#566): an edit of anything a reader
reaches voids the older readers' proof, an edit elsewhere in the module does not.

What the walk does not follow, and so what does not move the digest: a name
looked up by string (`getattr(mod, "X")`, `globals()["X"]`), what a decorator or
a metaclass does beyond its own definition, a sibling's `from .x import *`, and
code outside the package (the standard library, nats).
"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

import pytest
from older_hosts import SRC, check_proven, older, reached, reader_digest

READER = '''\
import re
from . import sib
from .sib import LIMIT

PAT = re.compile(r"[a-z]+")  # compiled at import time
MAX = 5
WIDTH = 8
UNUSED = 1


def reader(x):
    """Reads x."""
    return len(x) <= MAX and helper(x) and PAT.fullmatch(x) and len(x) <= LIMIT and sib.check(x)


def helper(x):
    return inner(x)


def inner(x):
    return len(x) < WIDTH


def late(x):
    from . import other
    return other.ok(x)


def elsewhere():
    return UNUSED
'''

SIB = '''\
LIMIT = 10
OTHER = 3


def check(x):
    return bool(x) and _deep(x)


def _deep(x):
    return x != "no"


def unrelated():
    return OTHER
'''

OTHER = '''\
def ok(x):
    return x == "ok"
'''


def _package(root: Path, **edits: tuple[str, str]) -> Path:
    """A package of three modules, with each edit (module: (old, new)) applied."""
    src = {"rd": READER, "sib": SIB, "other": OTHER}
    for module, (old, new) in edits.items():
        assert src[module].count(old) == 1, old
        src[module] = src[module].replace(old, new)
    for module, text in src.items():
        (root / f"{module}.py").write_text(text)
    return root


@pytest.mark.parametrize("module, old, new, moves", [
    # what a reader reaches: each edit moves the digest
    ("rd", "MAX = 5", "MAX = 6", True),  # a module-level constant it names
    ("rd", "len(x) < WIDTH", "len(x) <= WIDTH", True),  # a helper two calls away
    ("rd", "WIDTH = 8", "WIDTH = 9", True),  # a constant that helper names
    ("rd", 'r"[a-z]+"', 'r"[a-z0-9]+"', True),  # a regex compiled at import time
    ("sib", "LIMIT = 10", "LIMIT = 11", True),  # `from .sib import LIMIT`
    ("sib", 'x != "no"', 'x != "nope"', True),  # `sib.check`, and its helper in sib
    ("other", 'x == "ok"', 'x == "fine"', True),  # an import inside the function
    # what no reader reaches: the digest stays
    ("rd", "UNUSED = 1", "UNUSED = 2", False),
    ("rd", "    return UNUSED", "    return UNUSED + 1", False),
    ("sib", "OTHER = 3", "OTHER = 4", False),
    ("sib", "    return OTHER", "    return -OTHER", False),
    # words and layout: the digest stays
    ("rd", '"""Reads x."""', '"""Reads x, and says so."""', False),
    ("rd", "  # compiled at import time", "  # a comment that changed", False),
    ("rd", "\n\ndef helper(x):", "\n\n\n# moved down a line\ndef helper(x):", False),
])
def test_the_digest_moves_with_what_the_reader_reaches(tmp_path: Path, module: str, old: str, new: str,
                                                       moves: bool) -> None:
    readers = ("reader", "late")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    base = reader_digest(_package(tmp_path / "a"), "rd", readers)
    edited = reader_digest(_package(tmp_path / "b", **{module: (old, new)}), "rd", readers)
    assert (edited != base) is moves


def test_an_edit_of_a_reader_voids_the_proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard end to end: PROVEN made before a reader changed. A checkout
    without the tags (CI's) then fails rather than standing in today's code, and
    the run with the tags names the new digest to prove; unchanged, the proof
    stands in."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    key = "rd.py reader+late"
    proven = {key: reader_digest(_package(tmp_path / "a"), "rd", ("reader", "late"))}
    edited = _package(tmp_path / "b", rd=("len(x) < WIDTH", "len(x) <= WIDTH"))
    now = {key: reader_digest(edited, "rd", ("reader", "late"))}
    assert now != proven
    today = {"rd": ModuleType("rd")}
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception, match="not in this checkout; the older readers' proof is out of date"):
        older("v0.0.0-no-such-tag", today, proven, lambda: now, monkeypatch, "tests/test_older_hosts.py")
    with pytest.raises(pytest.fail.Exception, match=f"set PROVEN to .*{now[key]}"):
        check_proven(True, lambda: now, proven)
    assert older("v0.0.0-no-such-tag", today, proven, lambda: dict(proven), monkeypatch,
                 "tests/test_older_hosts.py") == (today, False)
    check_proven(True, lambda: dict(proven), proven)


def test_the_walk_reaches_what_it_names(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    got = reached(_package(tmp_path / "p"), "rd", ("reader", "late"))
    assert got == {("rd", "reader"), ("rd", "late"), ("rd", "helper"), ("rd", "inner"), ("rd", "PAT"),
                   ("rd", "MAX"), ("rd", "WIDTH"), ("sib", "LIMIT"), ("sib", "check"), ("sib", "_deep"),
                   ("other", "ok")}


def test_a_reader_that_is_not_defined_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    with pytest.raises(KeyError, match="rd.missing"):
        reader_digest(_package(tmp_path / "p"), "rd", ("missing",))


def test_the_bridge_signal_reader_reaches_its_sibling_s_bound() -> None:
    """In the package itself: decode_bridge_signal_pieces checks pieces against
    planb.MAX_PIECE, a sibling module's constant, and the username prefix
    against BOT_PREFIX_RE; decode_bot_record reaches the regexes and helpers it
    checks with."""
    got = reached(SRC, "natsbus", ("decode_bridge_signal_pieces", "decode_bot_record"))
    assert {("planb", "MAX_PIECE"), ("natsbus", "BOT_PREFIX_RE"), ("natsbus", "_BRIDGE_KEYS"),
            ("natsbus", "USERNAME_RE"), ("natsbus", "_mm_id"), ("natsbus", "BOT_RE"),
            ("natsbus", "MessageError"), ("natsbus", "BotRecord")} <= got
