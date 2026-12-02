"""scripts/complexity.py, the complexity ratchet (decision 8, 0.108.0): the rules that decide
what breaks it, and which files count as production code. The measuring itself needs lizard
(`uv run --no-project --with lizard==1.26.1 scripts/complexity.py`) and runs there, not here."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("complexity", ROOT / "scripts" / "complexity.py")
assert spec and spec.loader
complexity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(complexity)


def test_a_new_function_above_15_breaks_it_and_one_at_15_does_not():
    assert complexity.check({"a.py::f": [15], "a.py::g": [3]}, {}) == []
    assert [p for p in complexity.check({"a.py::f": [16]}, {}) if "new function above 15" in p]


def test_a_baseline_function_may_not_get_more_complex():
    base = {"a.py::f": [40]}
    assert complexity.check({"a.py::f": [40]}, base) == []
    assert [p for p in complexity.check({"a.py::f": [41]}, base) if "more complex" in p]


def test_a_function_that_got_simpler_or_went_leaves_the_baseline():
    base = {"a.py::f": [40], "a.py::g": [20], "a.py::h": [18]}
    # 40 -> 30 (still above 15), g gone, h down to 15: three stale entries
    stale = complexity.check({"a.py::f": [30], "a.py::h": [15]}, base)
    assert len(stale) == 3 and all(p.startswith("stale baseline entry") for p in stale)


def test_functions_of_one_name_are_compared_by_their_values_not_their_order():
    # `__init__` of two classes in one file: one at 40 in the baseline
    base = {"a.py::__init__": [40]}
    # a small new one (3) changes nothing, wherever it stands in the file
    assert complexity.check({"a.py::__init__": [40, 3]}, base) == []
    assert complexity.check({"a.py::__init__": [40, 3, 2]}, base) == []
    # a complex new one (20) finds no free slot, and the old one is judged on its own value
    assert [p for p in complexity.check({"a.py::__init__": [40, 20]}, base) if "new function above 15" in p]
    # the old one at 40 went and a 20 stands in the same name: judged as the slot's, simpler: stale
    assert [p for p in complexity.check({"a.py::__init__": [20]}, base) if p.startswith("stale")]
    # two in the baseline: a pair at (40, 18) may become (40, 17), not (41, 18)
    two = {"a.py::f": [40, 18]}
    assert [p for p in complexity.check({"a.py::f": [41, 18]}, two) if "more complex" in p]
    assert [p for p in complexity.check({"a.py::f": [40, 17]}, two) if p.startswith("stale")]


def test_shrink_lowers_and_drops_but_never_adds_or_raises():
    base = {"a.py::f": [40], "a.py::g": [20], "a.py::h": [18], "a.py::k": [30, 20]}
    now = {"a.py::f": [30], "a.py::h": [15], "a.py::new": [99], "a.py::g": [25], "a.py::k": [30]}
    after = complexity.shrink(now, base)
    # f lowered, h dropped, g kept (not raised), new not added, k's second slot dropped
    assert after == {"a.py::f": [30], "a.py::g": [20], "a.py::k": [30]}


def test_the_baseline_may_not_grow_against_the_base_branch():
    theirs = {"a.py::f": [40], "a.py::k": [30, 20]}
    assert complexity.growth(theirs, {"a.py::f": [40]}) == []
    assert complexity.growth(theirs, {"a.py::f": [35], "a.py::k": [30]}) == []
    assert [p for p in complexity.growth(theirs, {"a.py::f": [41]}) if "grew" in p]            # raised
    assert [p for p in complexity.growth(theirs, {"a.py::new": [20]}) if "grew" in p]         # added
    assert [p for p in complexity.growth(theirs, {"a.py::f": [40, 16]}) if "grew" in p]       # a slot more


def _run(tmp_path, argv, functions, base_fn=lambda ref: None):
    return complexity.run(argv, measure_fn=lambda: (functions, {}), baseline_path=tmp_path / "baseline.json",
                          base_fn=base_fn)


def test_init_writes_the_first_baseline_and_refuses_when_there_is_one(tmp_path, capsys):
    now = {"a.py::f": [40, 3], "a.py::g": [4]}
    assert _run(tmp_path, ["--init"], now) == 0
    saved = json.loads((tmp_path / "baseline.json").read_text())
    assert saved["functions"] == {"a.py::f": [40]} and saved["limit"] == 15
    with pytest.raises(complexity.Unusable, match="exists"):
        _run(tmp_path, ["--init"], {"a.py::f": [40], "a.py::new": [99]})
    assert json.loads((tmp_path / "baseline.json").read_text())["functions"] == {"a.py::f": [40]}


def test_update_shrinks_through_main_and_a_check_follows(tmp_path, capsys):
    (tmp_path / "baseline.json").write_text(json.dumps({"limit": 15, "functions": {"a.py::f": [40], "a.py::g": [20]}}))
    assert _run(tmp_path, [], {"a.py::f": [30], "a.py::g": [20]}) == 1               # stale: f got simpler
    assert _run(tmp_path, ["--update"], {"a.py::f": [30], "a.py::g": [20]}) == 0
    assert json.loads((tmp_path / "baseline.json").read_text())["functions"] == {"a.py::f": [30], "a.py::g": [20]}
    assert _run(tmp_path, [], {"a.py::f": [30], "a.py::g": [20]}) == 0
    assert _run(tmp_path, ["--update"], {"a.py::f": [30], "a.py::g": [20], "a.py::new": [50]}) == 1  # never adds


def test_base_compares_the_baseline_with_the_base_branchs(tmp_path, capsys):
    (tmp_path / "baseline.json").write_text(json.dumps({"limit": 15, "functions": {"a.py::f": [40]}}))
    now = {"a.py::f": [40]}
    assert _run(tmp_path, ["--base", "origin/x"], now, base_fn=lambda ref: {"a.py::f": [40]}) == 0
    assert _run(tmp_path, ["--base", "origin/x"], now, base_fn=lambda ref: {"a.py::f": [35]}) == 1
    assert _run(tmp_path, ["--base", "origin/x"], now, base_fn=lambda ref: None) == 0  # no baseline there yet
    assert "grew" in capsys.readouterr().err


def test_an_unusable_baseline_or_tree_is_exit_2_not_a_traceback(tmp_path, capsys):
    (tmp_path / "baseline.json").write_text("{not json")
    with pytest.raises(complexity.Unusable):
        _run(tmp_path, [], {})
    (tmp_path / "baseline.json").write_text(json.dumps({"functions": {"a.py::f": 40}}))  # the old scalar form
    with pytest.raises(complexity.Unusable):
        _run(tmp_path, [], {})
    with pytest.raises(complexity.Unusable):
        complexity.production_files(tmp_path / "no-such-checkout")  # git cannot run there
    with pytest.raises(complexity.Unusable):
        complexity.load_baseline(tmp_path / "baseline.json")  # still the old scalar form


@pytest.mark.parametrize("name,production", [
    ("mcp/src/mattermost_ai_agent_bus/server.py", True),
    ("services/auth/internal/callout/service.go", True),
    ("console/web/src/ui/App.tsx", True),
    ("opencode/plugin/mattermost-agent-bus.ts", True),
    ("scripts/doc-check.py", True),
    ("mcp/tests/test_server.py", False),
    ("tests/hooks/test_complexity.py", False),
    ("services/auth/internal/callout/service_test.go", False),
    ("opencode/test/plugin.test.ts", False),
    ("console/web/src/ui/App.test.tsx", False),
    ("services/auth/internal/testrealm/realm.go", False),
    ("testrig/src/run.py", False),
    ("dev/compose/smoke.py", False),
    ("site/src/main.ts", False),
    ("docs/arc42/x.py", False),
    ("scripts/arc42-lint/arc42-lint.py", False),
    ("console/web/node_modules/x/index.ts", False),
    ("console/web/src/types.d.ts", False),
    ("console/web/src/api/mock.ts", False),
    ("console/web/src/api/mockGoals.ts", False),
])
def test_which_files_count_as_production_code(name, production):
    assert (not complexity.EXCLUDED.search(name) and Path(name).suffix in complexity.LANGUAGES) is production


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                   capture_output=True)


def test_a_new_untracked_file_is_measured_and_an_ignored_or_deleted_one_is_not(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("ignored.py\n")
    (tmp_path / "kept.py").write_text("x = 1\n")
    (tmp_path / "gone.py").write_text("x = 1\n")
    _git(tmp_path, "add", ".gitignore", "kept.py", "gone.py")
    _git(tmp_path, "commit", "-q", "-m", "one")
    (tmp_path / "gone.py").unlink()                    # tracked, deleted in the tree
    (tmp_path / "new.go").write_text("package x\n")  # not yet staged
    (tmp_path / "ignored.py").write_text("x = 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_new.py").write_text("x = 1\n")  # untracked, but a test
    assert complexity.production_files(tmp_path) == ["kept.py", "new.go"]


def test_the_baseline_file_is_sound():
    data = json.loads((ROOT / "scripts" / "complexity-baseline.json").read_text())
    assert data["limit"] == complexity.LIMIT
    assert data["functions"] and all(v and all(x > complexity.LIMIT for x in v) and v == sorted(v, reverse=True)
                                     for v in data["functions"].values())
    assert list(data["functions"]) == sorted(data["functions"])  # sorted: a diff shows what changed
    for ident in data["functions"]:
        assert not complexity.EXCLUDED.search(ident.split("::", 1)[0]), ident
        assert (ROOT / ident.split("::", 1)[0]).exists(), ident
