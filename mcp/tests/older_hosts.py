"""The older hosts' own readers in today's tests (#559, #566).

With the release tags at hand (a full clone) a test loads an older host's module
from git and runs its own code. A checkout without them (CI's shallow one) cannot,
so it relies on the last run that could: a test's PROVEN holds the digests of
today's reader code and of the fixtures as they were when the older readers last
passed with the tags. While every digest still holds, that proof stands and
today's code stands in; when one changed, the proof must be made again with the
tags, and CI fails until it is (outside CI: a skip).

Two digests: ``file_digest`` takes a whole file (a fixture, or a reader module
proven whole, as #559's attest.py and release.py are), ``reader_digest`` takes
only the named reader functions of a module and every module-level name they
reach (see its docstring), so an edit elsewhere in a large module such as
natsbus.py does not void the proof.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import os
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from types import ModuleType

import pytest

OLDER_HOSTS = ("v0.108.0", "v0.109.0")
# The hosts of the rename's releases (#667 part 2's rows): CI fetches these tags too.
RENAMED_HOSTS = ("v0.111.0", "v0.112.0")
PKG = "choirbus"
# The package's directory in the older hosts' tags, from before the rename to Choirbus (#356).
TAG_PKG = "mattermost_ai_agent_bus"  # the old name, on purpose
SRC = Path(__file__).resolve().parents[1] / "src" / PKG
TESTDATA = Path(__file__).parent / "testdata"
FETCH = "git fetch origin tag v0.108.0 tag v0.109.0 tag v0.111.0 tag v0.112.0 --no-tags"


def tag_pkg(tag: str) -> str:
    """The package's directory at `tag`: `choirbus` since the rename (0.111.0), before it the
    old name."""
    return PKG if tag in RENAMED_HOSTS else TAG_PKG


def reprove(test: str) -> str:
    """What to do when the proof is out of date, naming the test file to run."""
    return (f"the older readers' proof is out of date: run {test} locally with the tags ({FETCH}) "
            "and, once the older readers pass, update PROVEN to the digests it names")


def older_source(have_tags: bool, proven: bool, environ: Mapping[str, str]) -> str:
    """Where the older readers come from: `tag` (the tags' own code), `current`
    (today's code, the files unchanged since the older readers last passed),
    else `fail` in CI and `skip` outside it: the guard never goes quiet in CI."""
    if have_tags:
        return "tag"
    if proven:
        return "current"
    return "fail" if environ.get("CI", "").strip().lower() not in ("", "0", "false") else "skip"


def tag_source(tag: str, name: str) -> str | None:
    """The source of the package's module `name` at `tag`, None without the tag."""
    try:
        out = subprocess.run(["git", "show", f"{tag}:mcp/src/{tag_pkg(tag)}/{name}.py"], cwd=Path(__file__).parent,
                             capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 and out.stdout else None


def load(tag: str, name: str, source: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The tag's module, loaded beside today's package as `<PKG>._at_<tag>_<name>`.
    Its relative imports resolve to today's package (its siblings are today's,
    unless the caller replaces one, as `older` does for those it is given)."""
    modname = f"{PKG}._at_{tag.replace('.', '_')}_{name}"
    spec = importlib.util.spec_from_loader(modname, loader=None)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = PKG
    today = sys.modules.get(f"{PKG}.{name}")
    mod.__file__ = today.__file__ if today is not None else str(SRC / f"{name}.py")  # the package's paths
    monkeypatch.setitem(sys.modules, modname, mod)  # the dataclasses look their module up
    exec(compile(source, f"{tag}:{name}.py", "exec"), mod.__dict__)  # noqa: S102 — the tag's own code
    return mod


def older(tag: str, current: Mapping[str, ModuleType], proven: Mapping[str, str],
          digests: Callable[[], dict[str, str]], monkeypatch: pytest.MonkeyPatch,
          test: str) -> tuple[dict[str, ModuleType], bool]:
    """The older host's modules named by `current` (today's modules, by name), and
    whether they are the tag's own code (older_source decides). Loaded from the
    tag, each module that names another of them as an attribute (`from . import
    planb` makes `planb` one) gets the tag's: a reader of 0.108.0 then reads with
    0.108.0's siblings, not today's."""
    sources = {name: tag_source(tag, name) for name in current}
    have = all(sources.values())
    how = older_source(have, digests() == dict(proven), os.environ)
    if how == "fail":
        pytest.fail(f"{tag} is not in this checkout; {reprove(test)}")
    if how == "skip":
        pytest.skip(f"{tag} is not in this checkout; {reprove(test)}")
    if how == "current":
        return dict(current), False
    mods = {name: load(tag, name, sources[name] or "", monkeypatch) for name in current}
    for mod in mods.values():
        for name, sibling in mods.items():
            if isinstance(getattr(mod, name, None), ModuleType):
                monkeypatch.setattr(mod, name, sibling)
    return mods, True


def check_proven(from_tag: bool, digests: Callable[[], dict[str, str]], proven: Mapping[str, str]) -> None:
    """After the tags' readers passed: the digests they were proven with must be
    PROVEN's, or a checkout without the tags (CI) could not rely on this run."""
    if from_tag and (now := digests()) != dict(proven):
        pytest.fail(f"the older readers pass with the tags; set PROVEN to {now}")


# --- the digests ------------------------------------------------------------------

def file_digest(path: Path) -> str:
    """sha256 of the whole file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    """A copy of the tree without its docstrings: words, not behaviour."""
    tree = copy.deepcopy(tree)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                node.body = body[1:] or [ast.Pass()]
    return tree


def _canonical(node: object) -> str:
    """The tree as text, alike on every Python the package supports: each node's
    type name and its fields sorted by name, a field that is None or an empty
    list left out. `ast.dump` is not: 3.13 leaves out such fields, 3.12 added
    `type_params` to every def, so its text, and a digest over it, depends on
    the Python that made it. Positions (line, column) are attributes, not
    fields, so a move within the file changes nothing."""
    if isinstance(node, ast.AST):
        fields = sorted(f"{k}={_canonical(v)}" for k, v in ast.iter_fields(node) if v is not None and v != [])
        return f"{type(node).__name__}({', '.join(fields)})"
    if isinstance(node, list):
        return f"[{', '.join(_canonical(v) for v in node)}]"
    return repr(node)


class _Module:
    """One module's top level: what each name is bound to there."""

    def __init__(self, src: Path, name: str) -> None:
        self.name = name
        tree = ast.parse((src / f"{name}.py").read_text(encoding="utf-8"))
        self.defs: dict[str, list[ast.stmt]] = {}
        self.imports: dict[str, tuple[str, str | None]] = {}  # name -> (sibling, attribute or None)
        for stmt in tree.body:
            for bound in _binds(stmt):
                self.defs.setdefault(bound, []).append(stmt)
            self.imports.update(_sibling_imports(stmt))


def _binds(stmt: ast.stmt) -> list[str]:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [stmt.name]
    if isinstance(stmt, ast.Assign):
        return [n.id for t in stmt.targets for n in ast.walk(t) if isinstance(n, ast.Name)]
    if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)) and isinstance(stmt.target, ast.Name):
        return [stmt.target.id]
    return []


def _sibling_imports(node: ast.AST) -> dict[str, tuple[str, str | None]]:
    """The package-internal imports in `node`: `from . import x` binds x to the
    module x, `from .x import y [as z]` binds z to x's y; absolute imports of the
    package alike. Imports of other packages are not followed."""
    out: dict[str, tuple[str, str | None]] = {}
    for n in ast.walk(node):
        if not isinstance(n, ast.ImportFrom):
            continue
        mod = n.module or ""
        if n.level == 1 or (n.level == 0 and (mod == PKG or mod.startswith(PKG + "."))):
            sub = mod.removeprefix(PKG).lstrip(".") if n.level == 0 else mod
            for alias in n.names:
                bound = alias.asname or alias.name
                out[bound] = (sub, alias.name) if sub else (alias.name, None)
    return out


def reader_digest(src: Path, module: str, readers: Iterable[str]) -> str:
    """sha256 over the named readers of `module` (a module of the package in `src`)
    and every module-level name they reach, transitively: the functions, classes,
    constants and compiled regexes their code names, found by an `ast` walk of the
    names used inside them that are bound at module level. It follows the package's
    own imports into the sibling modules: `from .x import y` to x's y, and `x.y`
    where x is a sibling module (`from . import x`), also imports inside a function.

    Each definition counts as its syntax tree without docstrings, so a comment, a
    docstring, a blank line or a move within the file changes nothing; an edit of
    any definition reached does. What the walk does not follow: a name looked up by
    string (`getattr`, `globals()`), what a decorator or a metaclass does beyond its
    own definition, a sibling's `import *`, and code outside the package (the
    standard library, nats): their change leaves the digest as it was."""
    parts = _walk(src, module, tuple(readers))
    return hashlib.sha256("\n".join(f"{m}:{n}\n{parts[m, n]}" for m, n in sorted(parts)).encode()).hexdigest()


def reached(src: Path, module: str, readers: Iterable[str]) -> frozenset[tuple[str, str]]:
    """The (module, name) definitions reader_digest covers for these readers."""
    return frozenset(_walk(src, module, tuple(readers)))


def _walk(src: Path, module: str, readers: tuple[str, ...]) -> dict[tuple[str, str], str]:
    """Each definition the readers reach, by (module, name), as its syntax tree's
    canonical text (_canonical)."""
    modules: dict[str, _Module] = {}

    def mod(name: str) -> _Module | None:
        if name not in modules:
            if not (src / f"{name}.py").is_file():
                return None
            modules[name] = _Module(src, name)
        return modules[name]

    seen: set[tuple[str, str]] = set()
    parts: dict[tuple[str, str], str] = {}
    todo = [(module, r) for r in readers]
    while todo:
        where, name = todo.pop()
        m = mod(where)
        if m is None or (where, name) in seen:
            continue
        seen.add((where, name))
        if name in m.imports:  # a name imported from a sibling: follow it there
            sub, attr = m.imports[name]
            if attr is not None:
                todo.append((sub, attr))
            continue
        stmts = m.defs.get(name)
        if not stmts:
            if where == module and name in readers:
                raise KeyError(f"{module}.{name} is not defined at module level")
            continue
        parts[where, name] = "\n".join(_canonical(_strip_docstrings(s)) for s in stmts)
        for stmt in stmts:
            todo.extend(_reached(m, stmt))
    return parts


def _reached(m: _Module, stmt: ast.stmt) -> list[tuple[str, str]]:
    """The (module, name) pairs `stmt` uses: names bound at the top of m or
    imported from a sibling, and a sibling module's attributes."""
    local = {**m.imports, **_sibling_imports(stmt)}
    out: list[tuple[str, str]] = []
    for n in ast.walk(stmt):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
            bound = local.get(n.value.id)
            if bound is not None and bound[1] is None:  # x.y, x a sibling module
                out.append((bound[0], n.attr))
        if isinstance(n, ast.Name):
            sub, attr = local.get(n.id, ("", None))
            if attr is not None:
                out.append((sub, attr))
            elif n.id in m.defs:
                out.append((m.name, n.id))
    return out
