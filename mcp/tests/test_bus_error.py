"""#408, RT-6.11 step 1: the bus's own refusals (`buserror.BusError`) are shown as written in a
tool's error line, so what they may say is typed, not promised (fcae45's conditions on #530,
n1:ai-agent-bus-dev:7239 and 7243): every raise site of the package is walked, and its one
argument must be a string literal or a template whose values are named module constants. An
f-string over a variable, `%` or `.format` over one, or another exception's text fails here."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from mattermost_ai_agent_bus import buserror
from mattermost_ai_agent_bus import server as srv
from mattermost_ai_agent_bus.client import MattermostAdapter
from mattermost_ai_agent_bus.nats_port import NatsPortError, NatsPortRefusal
from mattermost_ai_agent_bus.sandbox import SANDBOX_MARKERS

PACKAGE = Path(buserror.__file__).resolve().parent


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


def _constant_ref(node: ast.expr) -> bool:
    """A named module constant (`HISTORY_SEC`, `bridge_requests.HISTORY_SEC`): upper case."""
    name = _name(node)
    return name is not None and name.isupper() and (
        isinstance(node, ast.Name) or isinstance(node.value, (ast.Name, ast.Attribute)))  # type: ignore[attr-defined]


def _static(node: ast.expr) -> bool:
    """A literal, or a template of literals and named constants; nothing else."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return all(isinstance(v, ast.Constant) or (
            isinstance(v, ast.FormattedValue) and _constant_ref(v.value)
            and (v.format_spec is None or _static(v.format_spec))) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _static(node.left) and _static(node.right)
    return False


def _sites() -> list[tuple[str, ast.Call]]:
    trees = {p: ast.parse(p.read_text(), str(p)) for p in sorted(PACKAGE.glob("*.py"))}
    classes = _bus_error_classes(trees)
    return [(f"{p.name}:{node.lineno}", node) for p, tree in trees.items() for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _name(node.func) in classes]


def _allowed(call: ast.Call) -> bool:
    return len(call.args) == 1 and not call.keywords and _static(call.args[0])


def test_every_bus_error_says_only_what_the_bus_wrote() -> None:
    sites = _sites()
    assert len(sites) >= 10, sites  # the issue's refusals are there: the walk is not empty
    bad = [where for where, call in sites if not _allowed(call)]
    assert bad == [], f"a BusError with an argument that is no literal or constant template: {bad}"


@pytest.mark.parametrize("source", [
    'BusError(f"refused: {exc}")', "BusError(str(exc))", "BusError(exc.args[0])",
    'BusError("refused: %s" % reason)', 'BusError("refused: {}".format(reason))', "BusError(text)",
    'BusError("refused: " + body)', 'BusError(f"{HISTORY_SEC} s", extra)', 'BusError(msg="x")',
    'BusRuntimeError(f"{self.no_bot}")',
])
def test_the_walk_refuses_a_value_from_outside(source: str) -> None:
    """The check itself: another exception's text (no laundering), a variable, `%`, `.format`."""
    call = ast.parse(source, mode="eval").body
    assert isinstance(call, ast.Call) and not _allowed(call)


@pytest.mark.parametrize("source", [
    'BusError("MM_REG_SECRET is required for session_start")',
    'BusError("a " "b")', 'BusError(f"within {bridge_requests.HISTORY_SEC:.0f} s")',
    'BusError("a" + f"{HISTORY_SEC} s")',
])
def test_the_walk_takes_a_literal_or_a_constant_template(source: str) -> None:
    call = ast.parse(source, mode="eval").body
    assert isinstance(call, ast.Call) and _allowed(call)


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
