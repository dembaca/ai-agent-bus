#!/usr/bin/env python3
"""The complexity ratchet (fcae45's decision 8, 0.108.0): production code gets no new
function above cyclomatic complexity 15, and a function already above 15 gets no more
complex. Today's functions above 15 are in scripts/complexity-baseline.json, which may only
shrink.

    uv run --no-project --with lizard==1.26.1 scripts/complexity.py            # check
    uv run --no-project --with lizard==1.26.1 scripts/complexity.py --update   # shrink it

One tool for Python, Go and TypeScript (lizard), because the repo runs a complexity rule for
none of them but Python (ruff has one, switched off here) and the three languages' numbers
should be comparable. Production code means the tracked .py, .go, .ts and .tsx files that are
not tests, test data, the test rig, the dev stack, test-support packages, the site, the docs
or the vendored arc42-lint. The count is lizard's cyclomatic complexity per function
(a nested or anonymous function counts as its own).

It prints, per language, the code lines (lizard's NLOC: no blanks or comments), the mean
complexity per function, and the functions above 15 and above 30.

Exit 0: no new function above 15, none above its baseline, no stale baseline entry. Exit 1:
one of those. Exit 2: the tool or the tree is not usable. `--update` lowers or removes baseline
entries whose function got simpler or went; it never adds an entry or raises one (a moved
function above 15 is a new one: say why in the PR and edit the baseline by hand).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "complexity-baseline.json"
LIMIT = 15
HIGH = 30
LANGUAGES = {".py": "Python", ".go": "Go", ".ts": "TypeScript", ".tsx": "TypeScript"}
# Not production code: tests and their data, the test rig, the dev stack, test-support
# packages, mock and fixture data, the site, the docs, the vendored arc42-lint.
EXCLUDED = re.compile(
    r"(^|/)(tests?|testdata|testrig|__tests__|fixtures|node_modules|testrealm)/"
    r"|^(dev|site|docs)/|^scripts/arc42-lint/"
    r"|_test\.go$|\.(test|spec)\.tsx?$|(^|/)conftest\.py$|\.d\.ts$"
)


def production_files(root: Path = ROOT) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
    names = [n for n in out.decode().split("\0") if n]
    return sorted(n for n in names if Path(n).suffix in LANGUAGES and not EXCLUDED.search(n))


def measure(root: Path = ROOT) -> tuple[dict[str, int], dict[str, dict[str, float]]]:
    """({function id: complexity}, {language: {lines, functions, mean, over15, over30}})."""
    try:
        import lizard
    except ImportError:
        print("complexity: lizard is missing: uv run --no-project --with lizard==1.26.1 scripts/complexity.py",
              file=sys.stderr)
        raise SystemExit(2) from None
    functions: dict[str, int] = {}
    stats: dict[str, dict[str, float]] = defaultdict(lambda: Counter())  # type: ignore[arg-type]
    seen: Counter[str] = Counter()
    files = production_files(root)
    for info in lizard.analyze_files([str(root / f) for f in files], exts=lizard.get_extensions([])):
        rel = str(Path(info.filename).resolve().relative_to(root))
        lang = LANGUAGES[Path(rel).suffix]
        stats[lang]["lines"] += info.nloc
        for fn in info.function_list:
            ident = f"{rel}::{fn.name}"
            seen[ident] += 1
            if seen[ident] > 1:  # the same name twice in a file (overloads, closures): by order
                ident = f"{ident}#{seen[ident]}"
            functions[ident] = fn.cyclomatic_complexity
            stats[lang]["functions"] += 1
            stats[lang]["total"] += fn.cyclomatic_complexity
            stats[lang]["over15"] += fn.cyclomatic_complexity > LIMIT
            stats[lang]["over30"] += fn.cyclomatic_complexity > HIGH
    out = {}
    for lang, c in stats.items():
        out[lang] = {"lines": c["lines"], "functions": c["functions"],
                     "mean": round(c["total"] / c["functions"], 2) if c["functions"] else 0.0,
                     "over15": c["over15"], "over30": c["over30"]}
    return functions, out


def check(current: dict[str, int], baseline: dict[str, int]) -> list[str]:
    """What breaks the ratchet: a function above 15 that the baseline does not hold, one above
    its baseline, and a baseline entry that no longer matches (the function got simpler or went:
    the baseline must shrink with it, so the gain cannot be lost)."""
    problems = []
    for ident, cc in sorted(current.items()):
        if cc <= LIMIT and ident not in baseline:
            continue
        if ident not in baseline:
            problems.append(f"new function above {LIMIT}: {ident} has {cc}")
        elif cc > baseline[ident]:
            problems.append(f"more complex than its baseline: {ident} has {cc}, the baseline {baseline[ident]}")
    for ident, was in sorted(baseline.items()):
        now = current.get(ident)
        if now is None:
            problems.append(f"stale baseline entry, the function is gone (or moved: a new one then): {ident} ({was})")
        elif now <= LIMIT:
            problems.append(f"stale baseline entry, the function is at {now} now: {ident} ({was}); run --update")
        elif now < was:
            problems.append(f"stale baseline entry, the function is at {now} now: {ident} ({was}); run --update")
    return problems


def shrink(current: dict[str, int], baseline: dict[str, int]) -> dict[str, int]:
    """The baseline after a ratchet: entries lowered to today's value, those at 15 or below or
    gone dropped, none added, none raised."""
    out = {}
    for ident, was in baseline.items():
        now = current.get(ident)
        if now is not None and now > LIMIT:
            out[ident] = min(was, now)
    return out


def load_baseline(path: Path = BASELINE) -> dict[str, int]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    return {k: int(v) for k, v in data.get("functions", {}).items()}


def save_baseline(functions: dict[str, int], path: Path = BASELINE) -> None:
    doc = {
        "about": "Functions above complexity 15 as of the ratchet's start (decision 8, 0.108.0). "
                 "It may only shrink: scripts/complexity.py --update lowers or drops entries and "
                 "never adds or raises one.",
        "limit": LIMIT,
        "functions": dict(sorted(functions.items())),
    }
    path.write_text(json.dumps(doc, indent=1) + "\n")


def print_summary(stats: dict[str, dict[str, float]]) -> None:
    print(f"{'language':<12}{'code lines':>12}{'functions':>11}{'mean':>8}{f'>{LIMIT}':>7}{f'>{HIGH}':>7}")
    for lang in sorted(stats):
        s = stats[lang]
        print(f"{lang:<12}{int(s['lines']):>12}{int(s['functions']):>11}{s['mean']:>8}"
              f"{int(s['over15']):>7}{int(s['over30']):>7}")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--update", action="store_true", help="shrink the baseline to today's tree")
    ap.add_argument("--init", action="store_true", help="write the first baseline (every function above 15)")
    args = ap.parse_args(argv)
    functions, stats = measure()
    print_summary(stats)
    if args.init:
        save_baseline({i: c for i, c in functions.items() if c > LIMIT})
        print(f"baseline written: {sum(1 for c in functions.values() if c > LIMIT)} functions above {LIMIT}")
        return 0
    baseline = load_baseline()
    if args.update:
        save_baseline(shrink(functions, baseline))
        problems = [p for p in check(functions, shrink(functions, baseline)) if not p.startswith("stale")]
    else:
        problems = check(functions, baseline)
    for p in problems:
        print(f"complexity: {p}", file=sys.stderr)
    if problems:
        print(f"complexity: {len(problems)} problem(s): keep new functions at {LIMIT} or below "
              "(split them), and never raise a baseline entry", file=sys.stderr)
        return 1
    print(f"complexity: ok ({len(baseline)} baseline functions above {LIMIT}, none new, none worse)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
