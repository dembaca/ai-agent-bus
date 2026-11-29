"""scripts/doc-check.py refuses a merge conflict marker left in any file of the tree.

The squash of #416 carried `<<<<<<< HEAD` blocks into CHANGELOG.md and two arc42
sections of cutover/plan-b, and no check saw them.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _doc_check():
    spec = importlib.util.spec_from_file_location("doc_check_markers", ROOT / "scripts" / "doc-check.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


doc_check = _doc_check()

OURS, THEIRS = "<" * 7, ">" * 7


@pytest.fixture(autouse=True)
def _fresh_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doc_check, "errors", [])


def test_a_clean_tree_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.md").write_text("# Title\n\n" + "=" * 7 + "\n\nA heading underline.\n")
    (tmp_path / "b.sh").write_text(f'echo "{OURS} not at the start"\n')
    (tmp_path / "c.bin").write_bytes(b"\xff\xfe" + OURS.encode() + b" HEAD\n")
    monkeypatch.setattr(doc_check, "ROOT", tmp_path)
    doc_check.check_conflict_markers(["a.md", "b.sh", "c.bin"])
    assert doc_check.errors == []


def test_a_marker_is_reported_with_its_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "CHANGELOG.md").write_text(
        f"## Unreleased\n{OURS} HEAD\n- ours\n" + "=" * 7 + f"\n- theirs\n{THEIRS} 4344c9be\n"
    )
    monkeypatch.setattr(doc_check, "ROOT", tmp_path)
    doc_check.check_conflict_markers(["CHANGELOG.md"])
    assert [(p, n) for p, n, _ in doc_check.errors] == [("CHANGELOG.md", 2), ("CHANGELOG.md", 6)]


def test_the_shipped_tree_has_no_marker() -> None:
    doc_check.check_conflict_markers()
    assert doc_check.errors == []
