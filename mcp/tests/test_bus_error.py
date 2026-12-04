"""#408, RT-6.11 step 1: the bus's own refusals (`buserror.BusError`) are shown as written in a
tool's error line, so what they may say is typed, not promised (fcae45's conditions on #530,
n1:ai-agent-bus-dev:7239 and 7243): every raise site of the package is walked, and its one
argument must be a string literal or a template whose values are named module constants. An
f-string over a variable, `%` or `.format` over one, or another exception's text fails here."""

from __future__ import annotations

import ast
import functools
from pathlib import Path

import pytest

from mattermost_ai_agent_bus import buserror
from mattermost_ai_agent_bus import server as srv
from mattermost_ai_agent_bus.client import MattermostAdapter
from mattermost_ai_agent_bus.nats_port import NatsPortError, NatsPortRefusal
from mattermost_ai_agent_bus.sandbox import SANDBOX_MARKERS

PACKAGE = Path(buserror.__file__).resolve().parent
_LITERAL = (str, int, float)


class _Package:
    """The package's sources, walked whole (`rglob`, so a subpackage added later is read too)."""

    def __init__(self) -> None:
        self.trees = {p: ast.parse(p.read_text(), str(p)) for p in sorted(PACKAGE.rglob("*.py"))}
        self.classes = _bus_error_classes(self.trees)
        self.attr_stores = {n for tree in self.trees.values() for n in _attr_stores(tree)}
        self.constants = {p.stem: _module_constants(tree, self.attr_stores) for p, tree in self.trees.items()}

    def module(self, path: Path) -> _Module:
        return _Module(self, self.trees[path])


class _Module:
    """One file's view: its own constants and what it imports from the package."""

    def __init__(self, package: _Package, tree: ast.Module) -> None:
        self.attr_stores = package.attr_stores | _attr_stores(tree)
        self.bindings = _bindings(tree)
        self.constants = _module_constants(tree, self.attr_stores)
        self.modules: dict[str, str] = {}             # alias -> module (`bridge_requests` -> requests)
        self.names: dict[str, tuple[str, str]] = {}   # imported name -> (module, name)
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.level >= 1:
                for alias in node.names:
                    if node.module is None:
                        self.modules[alias.asname or alias.name] = alias.name
                    else:
                        self.names[alias.asname or alias.name] = (node.module.rsplit(".", 1)[-1], alias.name)
        self.package = package

    def constant(self, node: ast.expr, local: frozenset[str] = frozenset()) -> bool:
        """A name its module binds exactly once, at its top level, to a string or number literal,
        that no attribute store anywhere names, and that the function around the call does not
        bind (`local`); an imported name or a module alias counts only when the import is its
        one binding in this module (fcae45's read of f8106e73)."""
        if isinstance(node, ast.Name):
            if node.id in local:
                return False
            if node.id in self.constants:
                return True
            module, name = self.names.get(node.id, ("", ""))
            return (self.bindings.get(node.id) == 1 and name not in self.attr_stores
                    and name in self.package.constants.get(module, set()))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in local or self.bindings.get(node.value.id) != 1:
                return False
            module = self.modules.get(node.value.id, "")
            return node.attr not in self.attr_stores and node.attr in self.package.constants.get(module, set())
        return False


def _bindings(tree: ast.Module) -> dict[str, int]:
    """How often each name is bound anywhere in a module, of any kind: a store (also nested at
    module level, a `for` or comprehension target, `:=`), a deletion, an import's name, a `def`
    or `class`, `except … as`, a parameter, `global`/`nonlocal`."""
    count: dict[str, int] = {}
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names = [node.id]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names = [node.name]
        elif isinstance(node, ast.alias):
            names = [(node.asname or node.name).split(".")[0]]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names = list(node.names)
        for name in names:
            count[name] = count.get(name, 0) + 1
    return count


def _attr_stores(tree: ast.Module) -> set[str]:
    """The attribute names a module assigns or deletes (`br.HISTORY_SEC = x`)."""
    return {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del))}


def _module_constants(tree: ast.Module, attr_stores: set[str] | frozenset[str] = frozenset()) -> set[str]:
    """Upper-case names a module binds exactly once in all of it (`_bindings`), that binding a
    top-level assignment of a string or number literal, and no attribute store names."""
    bindings, out = _bindings(tree), set()
    for node in tree.body:
        target, value = None, None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if (isinstance(target, ast.Name) and target.id.isupper() and isinstance(value, ast.Constant)
                and isinstance(value.value, _LITERAL) and not isinstance(value.value, bool)):
            out.add(target.id)
    return {n for n in out if bindings.get(n) == 1 and n not in attr_stores}


def _local_names(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> frozenset[str]:
    """The names the functions around a call bind themselves: parameters and any store."""
    names: set[str] = set()
    node: ast.AST | None = parents.get(call)
    while node is not None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            a = node.args
            names |= {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg] if x}
            names |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        node = parents.get(node)
    return frozenset(names)


def _bus_error_classes(trees: dict[Path, ast.Module]) -> set[str]:
    """The names of BusError and every class of the package derived from it (to a fixpoint)."""
    names = {"BusError"}
    while True:
        more = {node.name for tree in trees.values() for node in ast.walk(tree)
                if isinstance(node, ast.ClassDef) and node.name not in names
                and any(_name(base) in names for base in node.bases)}
        if not more:
            return names
        names |= more


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _static(node: ast.expr, module: _Module, local: frozenset[str] = frozenset()) -> bool:
    """A literal, or a template of literals and constants the package binds to a literal."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return all(isinstance(v, ast.Constant) or (
            isinstance(v, ast.FormattedValue) and module.constant(v.value, local)
            and (v.format_spec is None or _static(v.format_spec, module, local))) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _static(node.left, module, local) and _static(node.right, module, local)
    return False


def _allowed(call: ast.Call, module: _Module, local: frozenset[str] = frozenset()) -> bool:
    return len(call.args) == 1 and not call.keywords and _static(call.args[0], module, local)


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _a_class_check(node: ast.AST, parent: ast.AST | None, parents: dict[ast.AST, ast.AST]) -> bool:
    """`isinstance(x, C)`, `issubclass(x, C)` or `except C`, also inside a tuple or `A | C`."""
    while isinstance(parent, (ast.Tuple, ast.BinOp)):
        node, parent = parent, parents.get(parent)
    if isinstance(parent, ast.ExceptHandler):
        return parent.type is node
    return (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
            and parent.func.id in ("isinstance", "issubclass") and parent.args[1:2] == [node])


def _misuses(path: Path, tree: ast.Module, classes: set[str]) -> list[str]:
    """Every way a BusError's text could come from elsewhere than its one call: a class with a
    body (`__init__`, `__str__`), the class under another name (an aliased import, an assignment,
    passed on), a call of a computed class (`type(e)(…)`), a text set after the raise (`.args =`)."""
    out, parents = [], _parents(tree)
    for node in ast.walk(tree):
        where = f"{path.name}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.ClassDef) and node.name in classes and any(
                not (isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)))
                for s in node.body):
            out.append(f"{where} class {node.name} has a body")
        elif isinstance(node, ast.alias) and node.name in classes and node.asname not in (None, node.name):
            out.append(f"{where} {node.name} imported as {node.asname}")
        elif isinstance(node, (ast.Name, ast.Attribute)) and _name(node) in classes:
            parent = parents.get(node)
            if not ((isinstance(parent, ast.Call) and parent.func is node)
                    or (isinstance(parent, ast.ClassDef) and node in parent.bases)
                    or _a_class_check(node, parent, parents)):
                out.append(f"{where} {_name(node)} used other than raised, derived or checked")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Call) and _name(node.func.func) == "type":
            out.append(f"{where} a call of type(…)(…)")
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(x, ast.Attribute) and x.attr == "args" for x in targets):
                out.append(f"{where} an assignment to .args")
    return out


def test_every_bus_error_says_only_what_the_bus_wrote() -> None:
    package = _Package()
    sites = []
    for p, tree in package.trees.items():
        parents = _parents(tree)
        sites += [(f"{p.name}:{node.lineno}", node, package.module(p), _local_names(node, parents))
                  for node in ast.walk(tree) if isinstance(node, ast.Call) and _name(node.func) in package.classes]
    assert len(sites) >= 16, sites  # the issue's refusals are there: the walk is not empty
    bad = [where for where, call, module, local in sites if not _allowed(call, module, local)]
    assert bad == [], f"a BusError with an argument that is no literal or constant template: {bad}"


def test_no_bus_error_text_comes_in_another_way() -> None:
    """fcae45's read of af2c5c43: what the call-site walk does not see."""
    package = _Package()
    bad = [m for p, tree in package.trees.items() for m in _misuses(p, tree, package.classes)]
    assert bad == [], bad
    assert {"BusError", "BusRuntimeError", "NatsPortRefusal"} <= package.classes


@functools.cache
def _package() -> _Package:
    return _Package()


@functools.cache
def _nats_port() -> _Module:
    """nats_port.py's view (it imports `requests as bridge_requests`), for the rows below."""
    return _package().module(PACKAGE / "nats_port.py")


@pytest.mark.parametrize("source", [
    'BusError(f"refused: {exc}")', "BusError(str(exc))", "BusError(exc.args[0])",
    'BusError("refused: %s" % reason)', 'BusError("refused: {}".format(reason))', "BusError(text)",
    'BusError("refused: " + body)', 'BusError(f"{bridge_requests.HISTORY_SEC} s", extra)', 'BusError(msg="x")',
    'BusRuntimeError(f"{self.no_bot}")', 'BusError(f"{settings.MM_REG_SECRET}")', 'BusError(f"{self.TOKEN}")',
    'BusError(f"{bridge_requests.NOT_THERE}")', 'BusError(f"{UNKNOWN_NAME}")',
])
def test_the_walk_refuses_a_value_from_outside(source: str) -> None:
    """The check itself: another exception's text (no laundering), a variable, `%`, `.format`,
    an upper-case name the package does not bind to a literal."""
    call = ast.parse(source, mode="eval").body
    assert isinstance(call, ast.Call) and not _allowed(call, _nats_port())


@pytest.mark.parametrize("source", [
    'BusError("MM_REG_SECRET is required for session_start")',
    'BusError("a " "b")', 'BusError(f"within {bridge_requests.HISTORY_SEC:.0f} s")',
    'BusError("a" + f"{bridge_requests.HISTORY_SEC} s")',
])
def test_the_walk_takes_a_literal_or_a_constant_template(source: str) -> None:
    call = ast.parse(source, mode="eval").body
    assert isinstance(call, ast.Call) and _allowed(call, _nats_port())


@pytest.mark.parametrize("source", [
    "HISTORY_SEC = 35.0\ndef f(exc):\n    HISTORY_SEC = str(exc)\n    raise BusError(f'{HISTORY_SEC}')",
    "HISTORY_SEC = 35.0\ndef f(HISTORY_SEC):\n    raise BusError(f'{HISTORY_SEC}')",
    "HISTORY_SEC = 35.0\nHISTORY_SEC = 36.0\ndef f():\n    raise BusError(f'{HISTORY_SEC}')",
    "HISTORY_SEC = 35.0\ndef g(x):\n    global HISTORY_SEC\n    HISTORY_SEC = x\ndef f():\n    raise BusError(f'{HISTORY_SEC}')",
    # fcae45's read of f8106e73: every other way a module binds the name again
    "LIMIT = 5\ntry:\n    LIMIT = x\nexcept E:\n    pass\ndef f():\n    raise BusError(f'{LIMIT}')",
    "LIMIT = 5\nif c:\n    LIMIT = x\ndef f():\n    raise BusError(f'{LIMIT}')",
    "LIMIT = 5\nfor LIMIT in xs:\n    pass\ndef f():\n    raise BusError(f'{LIMIT}')",
    "LIMIT = 5\n(LIMIT := x)\ndef f():\n    raise BusError(f'{LIMIT}')",
    "LIMIT = 5\ntry:\n    pass\nexcept E as LIMIT:\n    pass\ndef f():\n    raise BusError(f'{LIMIT}')",
    "LIMIT = 5\nmsgs = [BusError(f'{LIMIT}') for LIMIT in xs]",
    "from .requests import HISTORY_SEC\nHISTORY_SEC = x\ndef f():\n    raise BusError(f'{HISTORY_SEC}')",
    "from .requests import HISTORY_SEC\nfrom os import environ as HISTORY_SEC\ndef f():\n    raise BusError(f'{HISTORY_SEC}')",
    "from . import requests as br\nbr = other\ndef f():\n    raise BusError(f'{br.HISTORY_SEC}')",
    "from . import requests as br\nbr.HISTORY_SEC = x\ndef f():\n    raise BusError(f'{br.HISTORY_SEC}')",
])
def test_a_constant_shadowed_or_bound_again_is_none(source: str) -> None:
    """The crown's read of dc602158: a local of the same name, a second binding, a `global`."""
    tree = ast.parse(source)
    module = _Module(_package(), tree)
    parents = _parents(tree)
    (call,) = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _name(n.func) == "BusError"]
    assert not _allowed(call, module, _local_names(call, parents))


@pytest.mark.parametrize("source", [
    "HISTORY_SEC = 35.0\ndef f(exc):\n    raise BusError(f'{HISTORY_SEC:.0f} s')",
    "from .requests import HISTORY_SEC\ndef f():\n    raise BusError(f'{HISTORY_SEC:.0f} s')",
    "from . import requests as br\ndef f():\n    raise BusError(f'{br.HISTORY_SEC:.0f} s')",
])
def test_a_constant_bound_once_counts(source: str) -> None:
    tree = ast.parse(source)
    parents = _parents(tree)
    (call,) = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _name(n.func) == "BusError"]
    assert _allowed(call, _Module(_package(), tree), _local_names(call, parents))


@pytest.mark.parametrize("source", [
    "class Loud(BusError):\n    def __str__(self):\n        return secret",
    "class Loud(NatsPortRefusal):\n    def __init__(self, text):\n        super().__init__(text)",
    "from .buserror import BusError as Quiet",
    "raiser = BusRuntimeError",
    "make(BusError, text)",
    "raise type(err)(text)",
    "err.args = (text,)",
])
def test_the_walk_refuses_a_text_from_around_the_call(source: str) -> None:
    tree = ast.parse(source)
    assert _misuses(Path("x.py"), tree, {"BusError", "BusRuntimeError", "NatsPortRefusal", "Loud"})


@pytest.mark.parametrize("source", [
    "class Refusal(BusError):\n    \"\"\"A docstring only.\"\"\"",
    "from .buserror import BusError",
    "isinstance(cause, BusError)", "issubclass(Kind, NatsPortRefusal)",
    "try:\n    pass\nexcept (ValueError, BusError):\n    pass",
    "isinstance(cause, NatsPortError | BusError)",
])
def test_the_walk_takes_a_check_a_base_and_a_plain_import(source: str) -> None:
    assert _misuses(Path("x.py"), ast.parse(source), {"BusError", "NatsPortRefusal"}) == []


@pytest.mark.parametrize("text", [
    "MM_REG_SECRET is required for session_start",           # the issue's two messages
    "bot token required (outside a corral sandbox: session_start or CB_MM_BOT_TOKEN)",
    "MM_REG_SECRET or bot token required for session_end",
    "no agent name; pass name or call session_start first",
])
def test_the_bus_s_own_refusal_reads_whole(text: str) -> None:
    """#408: the setting it names reaches the agent; the same words from elsewhere hide."""
    assert srv._cause_text(buserror.BusRuntimeError(text)) == f"BusRuntimeError: {text}"
    assert "details hidden" in srv._cause_text(RuntimeError(text))


def test_a_bus_error_from_a_caught_exception_shows_the_template_only() -> None:
    """`raise BusError(...) from exc`: the cause's text stays in the log, never in the line."""
    try:
        try:
            raise ValueError("password=hunter2")
        except ValueError as exc:
            raise buserror.BusRuntimeError("the login failed: ask again") from exc
    except buserror.BusError as err:
        got = srv._cause_text(err)
    assert got == "BusRuntimeError: the login failed: ask again"


def test_a_refusal_keeps_its_old_class_for_its_callers() -> None:
    """A BusRuntimeError is still a RuntimeError, a NatsPortRefusal still a NatsPortError."""
    assert issubclass(buserror.BusRuntimeError, RuntimeError)
    assert issubclass(NatsPortRefusal, NatsPortError) and issubclass(NatsPortRefusal, buserror.BusError)


@pytest.mark.asyncio
async def test_session_start_without_the_secret_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """The issue's own path: the client's refusal, through the error line, whole."""
    for marker in SANDBOX_MARKERS:
        monkeypatch.delenv(marker, raising=False)
    client = MattermostAdapter(base_url="https://mm.example", token="", register_url="https://r.example")
    with pytest.raises(buserror.BusError) as refused:
        await client.session_start("x")
    assert srv._cause_text(refused.value) == "BusRuntimeError: MM_REG_SECRET is required for session_start"
