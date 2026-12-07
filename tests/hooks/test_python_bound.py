"""The MCP server's Python range matches the wheels its lock holds (#635).

`uv run --locked` builds the plugin's environment on the person's machine at the first start
(RT-6.17). A Python the range admits but a compiled package of the lock has no wheel for makes
uv build that package from source, which needs Rust and fails on most machines: so it happened
with Python 3.15 and pydantic-core in the walk of 0.110.0's quick start. The upper bound keeps
uv to a Python the lock covers (an installed one, else one it downloads). The console server's
range and lock are checked the same way.

Since #642 the check is per platform: macOS arm64 and x86_64, Linux x86_64 and aarch64
(manylinux), each Python of the range. An abi3 wheel counts from its floor up, compressed
tags (`cp311.cp312-…`, `macosx_…_x86_64.macosx_…_arm64`) are read, and a package whose
wheels are all for Windows is none of these platforms' (pywin32). A gap no lock can close
is named in KNOWN_GAPS, and the docs say it: `cryptography` ships no macOS x86_64 wheel, so
an Intel Mac needs Rust for the first start (the owner's decision, bus n1:ai-agent-bus-dev:11837)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MCP = ROOT / "mcp"
RANGE = re.compile(r"^>=3\.(?P<lo>\d+),\s*<3\.(?P<hi>\d+)$")
PLATFORMS = ("macos-arm64", "macos-x86_64", "linux-x86_64", "linux-aarch64")
# (package, platform) the lock cannot cover: said in the docs instead (#642). A gap that closes
# fails the test too, so the docs' sentence goes with it.
KNOWN_GAPS = {"cryptography": {"macos-x86_64"}}


def _range(spec: str) -> range:
    m = RANGE.match(spec)
    assert m, f"requires-python {spec!r} is not '>=3.x,<3.y': give it an upper bound"
    return range(int(m["lo"]), int(m["hi"]))


def _platforms(tag: str) -> set[str]:
    """The supported platforms one platform tag of a wheel installs on."""
    if tag == "any":
        return set(PLATFORMS)
    if tag.startswith("macosx_"):
        if tag.endswith("_universal2"):
            return {"macos-x86_64", "macos-arm64"}
        return ({"macos-x86_64"} if tag.endswith(("_x86_64", "_intel"))
                else {"macos-arm64"} if tag.endswith("_arm64") else set())
    if tag.startswith("manylinux") or tag.startswith("linux_"):
        arch = "x86_64" if tag.endswith("x86_64") else "aarch64" if tag.endswith("aarch64") else ""
        return {f"linux-{arch}"} if arch else set()
    return set()  # musllinux, Windows, others: none of the four


def _minors(py: str, abi: str, lo: int, hi: int) -> set[int]:
    """The 3.x minors in [lo, hi) a wheel's python and abi tags install on."""
    out: set[int] = set()
    for tag in py.split("."):
        m = re.fullmatch(r"(cp|py)(\d)(\d*)", tag)
        if not m or m[2] != "3":
            continue
        floor = int(m[3]) if m[3] else lo
        if m[1] == "py" or abi == "abi3":
            out |= set(range(max(floor, lo), hi))  # a pure wheel, or abi3 from its floor up
        elif abi == "none":
            out.add(floor)  # cpXY-none: for 3.XY alone (7jy3's read of #705)
        elif not abi.endswith("t"):  # a free-threaded build is another interpreter
            out.add(floor)
    return out


def _gaps(lock: dict, versions: range) -> dict[str, dict[str, list[str]]]:
    """package -> platform -> the Pythons of the range it has no wheel for there. A package
    without wheels (an sdist only, pure: nkeys) and one whose wheels are all Windows' are left out."""
    gaps: dict[str, dict[str, list[str]]] = {}
    for pkg in lock.get("package", []):
        have: dict[str, set[int]] = {p: set() for p in PLATFORMS}
        wheels = [w["url"].rsplit("/", 1)[-1][:-4] for w in pkg.get("wheels", [])]
        if not wheels or all(w.split("-")[-1].startswith("win") for w in wheels):
            continue
        for w in wheels:
            parts = w.split("-")
            py, abi, plat = parts[-3], parts[-2], parts[-1]
            minors = _minors(py, abi, versions.start, versions.stop)
            for tag in plat.split("."):
                for p in _platforms(tag):
                    have[p] |= minors
        missing = {p: [f"3.{v}" for v in versions if v not in have[p]] for p in PLATFORMS}
        missing = {p: v for p, v in missing.items() if v}
        if missing:
            gaps[pkg["name"]] = missing
    return gaps


@pytest.mark.parametrize("project", [MCP, ROOT / "console" / "server"], ids=["mcp", "console"])
def test_the_python_range_is_what_the_lock_has_wheels_for_on_each_platform(project):
    """#635, per platform since #642: every compiled package has a wheel for every Python of the
    range on each supported platform, but for the gaps named in KNOWN_GAPS, which the docs say."""
    spec = tomllib.loads((project / "pyproject.toml").read_text())["project"]["requires-python"]
    lock = tomllib.loads((project / "uv.lock").read_text())
    assert lock["requires-python"].replace(" ", "") == spec.replace(" ", ""), "uv lock after a range change"
    gaps = _gaps(lock, _range(spec))
    found = {name: set(plats) for name, plats in gaps.items()}
    assert found == {n: p for n, p in KNOWN_GAPS.items() if n in found or n in {x["name"] for x in lock["package"]}}, \
        f"wheels missing beyond the named gaps, or a named gap closed (drop it and its docs sentence): {gaps}"


def test_the_platform_reading():
    """The tags the per-platform check reads (#642): universal2, a compressed macOS tag, abi3's
    floor, a free-threaded build, manylinux and musllinux."""
    assert _platforms("macosx_10_12_universal2") == {"macos-x86_64", "macos-arm64"}
    assert _platforms("macosx_11_0_arm64") == {"macos-arm64"}
    assert _platforms("macosx_10_12_x86_64") == {"macos-x86_64"}
    assert _platforms("manylinux_2_28_aarch64") == {"linux-aarch64"}
    assert _platforms("musllinux_1_2_x86_64") == set() and _platforms("win_amd64") == set()
    assert _minors("cp311", "abi3", 11, 15) == {11, 12, 13, 14}
    assert _minors("cp313", "abi3", 11, 15) == {13, 14}
    assert _minors("cp313", "cp313t", 11, 15) == set()
    assert _minors("cp311.cp312", "cp311", 11, 15) == {11, 12}
    assert _minors("py3", "none", 11, 15) == {11, 12, 13, 14}
    assert _minors("cp311", "none", 11, 15) == {11}


def test_every_known_gap_is_a_package_of_a_lock():
    """A gap whose package left both locks (dropped, replaced) would leave its docs sentence
    standing with no test failing (7jy3's read of #705)."""
    names = {p["name"] for proj in (MCP, ROOT / "console" / "server")
             for p in tomllib.loads((proj / "uv.lock").read_text()).get("package", [])}
    assert set(KNOWN_GAPS) <= names, f"a known gap's package is in no lock: {set(KNOWN_GAPS) - names}"


def test_the_docs_say_the_intel_mac_gap():
    """The owner's decision on #642: the deployment view says it once (07, "An Intel Mac needs
    Rust"), the site's quick start says it, and the README and the three guides link there, as
    long as KNOWN_GAPS names cryptography on an Intel Mac."""
    assert "macos-x86_64" in KNOWN_GAPS["cryptography"]
    for doc in ("docs/arc42/07-deployment-view.md", "site/index.html"):
        text = " ".join((ROOT / doc).read_text().split())
        assert "Intel Mac (macOS x86_64)" in text and "Rust" in text, f"{doc} should say that an Intel Mac needs Rust"
    for doc in ("README.md", "adapters/claude.md", "adapters/opencode.md", "adapters/pi.md"):
        assert "07-deployment-view.md#an-intel-mac-needs-rust" in (ROOT / doc).read_text(), \
            f"{doc} should link the Intel Mac note"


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
