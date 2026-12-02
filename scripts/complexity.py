#!/usr/bin/env python3
"""The complexity ratchet (fcae45's decision 8, 0.108.0): production code gets no new
function above cyclomatic complexity 15, and a function already above 15 gets no more
complex. Today's functions above 15 are in scripts/complexity-baseline.json, which may only
shrink.

    uv run --no-project --with lizard==1.26.1 scripts/complexity.py                    # check
    uv run --no-project --with lizard==1.26.1 scripts/complexity.py --base origin/main  # and the baseline did not grow
    uv run --no-project --with lizard==1.26.1 scripts/complexity.py --update            # shrink it

One tool for Python, Go and TypeScript (lizard), because the repo runs a complexity rule for
none of them but Python (ruff has one, switched off here) and the three languages' numbers
should be comparable. Production code means the tracked .py, .go, .ts and .tsx files that are
not tests, test data, the test rig, the dev stack, test-support packages, mock data, the site,
the docs or the vendored arc42-lint; a new file counts before it is staged. The count is lizard's cyclomatic complexity per function
(a nested or anonymous function counts as its own).

It prints, per language, the code lines (lizard's NLOC: no blanks or comments), the mean
complexity per function, and the functions above 15 and above 30.

A function is named `file::name`; several of one name in a file (`__init__` of two classes,
overloads) share the name and are compared by their values, largest first, so a small new one
changes nothing and a complex new one finds no free slot.

Exit 0: no new function above 15, none above its baseline, no stale baseline entry, and with
--base the baseline holds nothing the base branch's does not. Exit 1: one of those. Exit 2: the
tool, the tree or the baseline is not usable. `--update` lowers or removes baseline entries
whose function got simpler or went; it never adds an entry or raises one (a moved function
above 15 is a new one: say why in the PR and edit the baseline by hand, which --base then shows
as growth). `--init` writes the first baseline and refuses when there is one.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "complexity-baseline.json"
BASELINE_IN_GIT = "scripts/complexity-baseline.json"
LIMIT = 15
HIGH = 30
LANGUAGES = {".py": "Python", ".go": "Go", ".ts": "TypeScript", ".tsx": "TypeScript"}
# Not production code: tests and their data, the test rig, the dev stack, test-support
# packages, mock and fixture data, the site, the docs, the vendored arc42-lint.
EXCLUDED = re.compile(
    r"(^|/)(tests?|testdata|testrig|__tests__|fixtures|node_modules|testrealm)/"
    r"|^(dev|site|docs)/|^scripts/arc42-lint/"
    r"|_test\.go$|\.(test|spec)\.tsx?$|(^|/)conftest\.py$|\.d\.ts$|(^|/)mock[^/]*\.tsx?$"
)

Functions = dict[str, list[int]]  # `file::name` -> the complexities of the functions of that name, largest first


class Unusable(Exception):
    """The tool, the tree or the baseline cannot be used (exit 2)."""


def production_files(root: Path = ROOT) -> list[str]:
    """The tracked files, and the untracked ones git does not ignore: a new file is measured
    before it is staged (the ratchet runs before a push, not after `git add`)."""
    try:
        out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                             cwd=root, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise Unusable(f"git ls-files failed in {root}: this needs a git checkout ({exc})") from None
    names = {n for n in out.decode().split("\0") if n and (root / n).is_file()}  # a deleted file is still listed
    return sorted(n for n in names if Path(n).suffix in LANGUAGES and not EXCLUDED.search(n))


def measure(root: Path = ROOT) -> tuple[Functions, dict[str, dict[str, float]]]:
    """({file::name: [complexity, ...]}, {language: {lines, functions, mean, over15, over30}})."""
    try:
        import lizard
    except ImportError:
        raise Unusable("lizard is missing: uv run --no-project --with lizard==1.26.1 scripts/complexity.py") from None
    functions: Functions = defaultdict(list)
    totals: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    files = production_files(root)
    for info in lizard.analyze_files([str(root / f) for f in files], exts=lizard.get_extensions([])):
        rel = str(Path(info.filename).resolve().relative_to(root))
        lang = LANGUAGES[Path(rel).suffix]
        totals[lang]["lines"] += info.nloc
        for fn in info.function_list:
            cc = fn.cyclomatic_complexity
            functions[f"{rel}::{fn.name}"].append(cc)
            totals[lang]["functions"] += 1
            totals[lang]["total"] += cc
            totals[lang]["over15"] += cc > LIMIT
            totals[lang]["over30"] += cc > HIGH
    stats = {}
    for lang, c in totals.items():
        stats[lang] = {"lines": c["lines"], "functions": c["functions"],
                       "mean": round(c["total"] / c["functions"], 2) if c["functions"] else 0.0,
                       "over15": c["over15"], "over30": c["over30"]}
    return {k: sorted(v, reverse=True) for k, v in functions.items()}, stats


def _over(values: list[int]) -> list[int]:
    return [v for v in values if v > LIMIT]  # values are sorted, largest first


def check(current: Functions, baseline: Functions) -> list[str]:
    """What breaks the ratchet: a function above 15 that the baseline has no slot for, one above
    its slot, and a baseline slot no function fills any more or fills with less (the function got
    simpler or went: the baseline must shrink with it, so the gain cannot be lost)."""
    problems = []
    for ident in sorted(set(current) | set(baseline)):
        over, base = _over(current.get(ident, [])), baseline.get(ident, [])
        for i, cc in enumerate(over):
            if i >= len(base):
                problems.append(f"new function above {LIMIT}: {ident} has {cc}")
            elif cc > base[i]:
                problems.append(f"more complex than its baseline: {ident} has {cc}, the baseline {base[i]}")
        for i in range(len(over), len(base)):
            problems.append(f"stale baseline entry, no such function above {LIMIT} any more (gone, or moved: "
                            f"a new one then): {ident} ({base[i]}); run --update")
        for i, cc in enumerate(over[:len(base)]):
            if cc < base[i]:
                problems.append(f"stale baseline entry, the function is at {cc} now: {ident} ({base[i]}); run --update")
    return problems


def shrink(current: Functions, baseline: Functions) -> Functions:
    """The baseline after a ratchet: slots lowered to today's value, those no function above 15
    fills any more dropped, none added, none raised."""
    out: Functions = {}
    for ident, base in baseline.items():
        over = _over(current.get(ident, []))
        kept = [min(was, over[i]) for i, was in enumerate(base[:len(over)])]
        if kept:
            out[ident] = kept
    return out


def growth(base_branch: Functions, mine: Functions) -> list[str]:
    """What the baseline holds that the base branch's does not: an entry, a slot, or a value above."""
    problems = []
    for ident, slots in sorted(mine.items()):
        was = base_branch.get(ident, [])
        for i, cc in enumerate(slots):
            if i >= len(was):
                problems.append(f"the baseline grew: {ident} has a slot at {cc}, the base branch's has none")
            elif cc > was[i]:
                problems.append(f"the baseline grew: {ident} {cc}, the base branch's {was[i]}")
    return problems


def parse_baseline(text: str, where: str) -> Functions:
    try:
        data = json.loads(text)
        out = {str(k): sorted((int(x) for x in v), reverse=True) for k, v in data["functions"].items()}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Unusable(f"{where} is no usable baseline ({type(exc).__name__}: {exc})") from None
    return out


def load_baseline(path: Path) -> Functions:
    if not path.exists():
        return {}
    return parse_baseline(path.read_text(), str(path))


def base_baseline(ref: str, root: Path = ROOT) -> Functions | None:
    """The baseline of the base branch, or None when it has none (the ratchet's first PR)."""
    try:
        out = subprocess.run(["git", "show", f"{ref}:{BASELINE_IN_GIT}"], cwd=root, capture_output=True)
    except OSError as exc:
        raise Unusable(f"git show failed: {exc}") from None
    if out.returncode != 0:
        err = out.stderr.decode()
        if "does not exist" in err or "exists on disk, but not in" in err or "Path" in err:
            return None
        raise Unusable(f"git show {ref}:{BASELINE_IN_GIT} failed: {err.strip()[:200]}")
    return parse_baseline(out.stdout.decode(), f"{ref}:{BASELINE_IN_GIT}")


def save_baseline(functions: Functions, path: Path) -> None:
    lines = [f' "{k}": {json.dumps(v)}' for k, v in sorted(functions.items())]
    path.write_text(
        '{\n "about": "Functions above complexity 15 as of the ratchet\'s start (decision 8, 0.108.0), '
        'each name with the complexities of its functions above 15, largest first. It may only shrink: '
        'scripts/complexity.py --update lowers or drops entries and never adds or raises one, and '
        '--base compares it with the base branch\'s.",\n'
        f' "limit": {LIMIT},\n "functions": {{\n' + ",\n".join(" " + ln for ln in lines) + "\n }\n}\n")


def print_summary(stats: dict[str, dict[str, float]]) -> None:
    print(f"{'language':<12}{'code lines':>12}{'functions':>11}{'mean':>8}{f'>{LIMIT}':>7}{f'>{HIGH}':>7}")
    for lang in sorted(stats):
        s = stats[lang]
        print(f"{lang:<12}{int(s['lines']):>12}{int(s['functions']):>11}{s['mean']:>8}"
              f"{int(s['over15']):>7}{int(s['over30']):>7}")


def run(argv: list[str], measure_fn: Callable[[], tuple[Functions, dict]] = measure,
        baseline_path: Path = BASELINE, base_fn: Callable[[str], Functions | None] = base_baseline) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--update", action="store_true", help="shrink the baseline to today's tree")
    ap.add_argument("--init", action="store_true", help="write the first baseline; refuses when there is one")
    ap.add_argument("--base", metavar="REF", help="also check the baseline holds nothing REF's does not")
    args = ap.parse_args(argv)
    functions, stats = measure_fn()
    print_summary(stats)
    if args.init:
        if baseline_path.exists():
            raise Unusable(f"{baseline_path.name} exists: --init writes the first baseline only; "
                           "--update shrinks it")
        first = {i: _over(v) for i, v in functions.items() if _over(v)}
        save_baseline(first, baseline_path)
        print(f"baseline written: {sum(len(v) for v in first.values())} functions above {LIMIT}")
        return 0
    baseline = load_baseline(baseline_path)
    if args.update:
        baseline = shrink(functions, baseline)
        save_baseline(baseline, baseline_path)
    problems = [p for p in check(functions, baseline) if not (args.update and p.startswith("stale"))]
    if args.base:
        theirs = base_fn(args.base)
        if theirs is None:
            print(f"complexity: {args.base} has no baseline yet: nothing to compare it with")
        else:
            problems += growth(theirs, baseline)
    for p in problems:
        print(f"complexity: {p}", file=sys.stderr)
    if problems:
        print(f"complexity: {len(problems)} problem(s): keep new functions at {LIMIT} or below "
              "(split them), and never raise or add a baseline entry", file=sys.stderr)
        return 1
    n = sum(len(v) for v in baseline.values())
    print(f"complexity: ok ({n} baseline functions above {LIMIT}, none new, none worse)")
    return 0


def main(argv: list[str]) -> int:
    try:
        return run(argv)
    except Unusable as exc:
        print(f"complexity: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
