"""The MCP server's Python range matches the wheels its lock holds (#635).

`uv run --locked` builds the plugin's environment on the person's machine at the first start
(RT-6.17). A Python the range admits but a compiled package of the lock has no wheel for makes
uv build that package from source, which needs Rust and fails on most machines: so it happened
with Python 3.15 and pydantic-core in the walk of 0.110.0's quick start. The upper bound keeps
uv to a Python the lock covers (an installed one, else one it downloads). The console server's
range and lock are checked the same way.

Limits, left to #642: an abi3 wheel counts for every version (its floor is not read), and
`cpXY-none` wheels and compressed tags (`cp311.cp312-…`) are not parsed."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MCP = ROOT / "mcp"
WHEEL = re.compile(r"-(?P<impl>cp|py)(?P<ver>\d+)-(?P<abi>[a-z0-9_]+)-[^-]+\.whl$")
RANGE = re.compile(r"^>=3\.(?P<lo>\d+),\s*<3\.(?P<hi>\d+)$")


def _range(spec: str) -> range:
    m = RANGE.match(spec)
    assert m, f"requires-python {spec!r} is not '>=3.x,<3.y': give it an upper bound"
    return range(int(m["lo"]), int(m["hi"]))


def _covered(lock: dict) -> tuple[set[int], dict[str, set[int]]]:
    """The 3.x minors every version-specific compiled package has a wheel for, and each one's."""
    each: dict[str, set[int]] = {}
    for pkg in lock.get("package", []):
        minors: set[int] = set()
        for wheel in pkg.get("wheels", []):
            m = WHEEL.search(wheel["url"].rsplit("/", 1)[-1])
            if not m:
                continue
            if m["impl"] == "py" or m["abi"] in ("abi3", "none"):
                minors = set()  # a wheel for every version: not version-specific
                break
            if not m["abi"].endswith("t"):  # free-threaded builds are another interpreter
                minors.add(int(m["ver"][1:]))
        if minors:
            each[pkg["name"]] = minors
    covered = set.intersection(*each.values()) if each else set()
    return covered, each


@pytest.mark.parametrize("project", [MCP, ROOT / "console" / "server"], ids=["mcp", "console"])
def test_the_python_range_is_what_the_lock_has_wheels_for(project):
    spec = tomllib.loads((project / "pyproject.toml").read_text())["project"]["requires-python"]
    lock = tomllib.loads((project / "uv.lock").read_text())
    assert lock["requires-python"].replace(" ", "") == spec.replace(" ", ""), "uv lock after a range change"
    covered, each = _covered(lock)
    missing = {f"3.{v}": sorted(n for n, m in each.items() if v not in m) for v in _range(spec) if v not in covered}
    assert not missing, f"the range admits Pythons the lock has no wheels for: {missing}"


def test_the_quick_start_names_the_python_range():
    """The prerequisites a person reads on the site say the same range (the README links there)."""
    spec = tomllib.loads((MCP / "pyproject.toml").read_text())["project"]["requires-python"]
    versions = _range(spec)
    words = f"Python 3.{versions[0]} to 3.{versions[-1]}"
    assert words in (ROOT / "site/index.html").read_text(), f"the site's quick start should name {words}"


def test_the_packages_look_up_the_same_range():
    """OpenCode's plugin and pi's extension find the Python for `start.py` with `uv python find`
    (RT-6.20 step 1, RT-6.27 step 1): the same range, or a machine whose system Python is
    newer than the lock's wheels fails there just as the plugin's first start did (#635)."""
    spec = tomllib.loads((MCP / "pyproject.toml").read_text())["project"]["requires-python"].replace(" ", "")
    for src in ("opencode/plugin/choirbus.ts", "pi/choirbus.ts"):
        text = (ROOT / src).read_text()
        found = re.findall(r'"--system", "([^"]+)"\]', text)
        assert found == [spec], f"{src} looks up {found}, not {spec}"
