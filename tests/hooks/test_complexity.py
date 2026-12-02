"""scripts/complexity.py, the complexity ratchet (decision 8, 0.108.0): the rules that decide
what breaks it, and which files count as production code. The measuring itself needs lizard
(`uv run --no-project --with lizard==1.26.1 scripts/complexity.py`) and runs there, not here."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("complexity", ROOT / "scripts" / "complexity.py")
assert spec and spec.loader
complexity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(complexity)


def test_a_new_function_above_15_breaks_it_and_one_at_15_does_not():
    assert complexity.check({"a.py::f": 15, "a.py::g": 3}, {}) == []
    assert [p for p in complexity.check({"a.py::f": 16}, {}) if "new function above 15" in p]


def test_a_baseline_function_may_not_get_more_complex():
    base = {"a.py::f": 40}
    assert complexity.check({"a.py::f": 40}, base) == []
    assert [p for p in complexity.check({"a.py::f": 41}, base) if "more complex" in p]


def test_a_function_that_got_simpler_or_went_leaves_the_baseline():
    base = {"a.py::f": 40, "a.py::g": 20, "a.py::h": 18}
    # 40 -> 30 (still above 15), g gone, h down to 15: three stale entries
    stale = complexity.check({"a.py::f": 30, "a.py::h": 15}, base)
    assert len(stale) == 3 and all(p.startswith("stale baseline entry") for p in stale)


def test_shrink_lowers_and_drops_but_never_adds_or_raises():
    base = {"a.py::f": 40, "a.py::g": 20, "a.py::h": 18}
    now = {"a.py::f": 30, "a.py::h": 15, "a.py::new": 99, "a.py::g": 25}
    after = complexity.shrink(now, base)
    assert after == {"a.py::f": 30, "a.py::g": 20}  # f lowered, h dropped, g kept (not raised), new not added
    assert complexity.check({"a.py::f": 30, "a.py::g": 20}, after) == []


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
])
def test_which_files_count_as_production_code(name, production):
    assert (not complexity.EXCLUDED.search(name) and Path(name).suffix in complexity.LANGUAGES) is production


def test_the_baseline_file_is_sound():
    data = json.loads((ROOT / "scripts" / "complexity-baseline.json").read_text())
    assert data["limit"] == complexity.LIMIT
    assert data["functions"] and all(v > complexity.LIMIT for v in data["functions"].values())
    assert list(data["functions"]) == sorted(data["functions"])  # sorted: a diff shows what changed
    for ident in data["functions"]:
        assert not complexity.EXCLUDED.search(ident.split("::", 1)[0]), ident
        assert (ROOT / ident.split("::", 1)[0]).exists(), ident
