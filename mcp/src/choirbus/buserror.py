"""The bus's own refusals, shown as written in a tool's error line (#408, RT-6.11 step 1).

A tool's error line shows the text of any other exception only when no secret's word stands in it
(`secret_scan.error_text`), since that text may carry what a person pasted or a library echoed. A
refusal the bus writes itself is trusted by where it comes from instead: `MM_REG_SECRET is required
for session_start` names a setting, and hiding it cost a session an hour (#408).

What a `BusError` may say is typed, not promised (fcae45's conditions on #530,
n1:ai-agent-bus-dev:7239, 7243 and 7290): its one argument is a string literal, or a template whose
values are upper-case names a package module binds at its top level to a string or number literal
(`bridge_requests.HISTORY_SEC`). Never another exception's text, a request or response body, a
file's content, a header or a value from outside; no f-string over a variable, no `%` and no
`.format` over one. A class derived from `BusError` has no body but its docstring (no `__init__`,
no `__str__`), is never imported under another name, assigned or passed on, and is only raised,
derived from or checked (`isinstance`, `except`). `server._cause_text` shows the `args` as given at
the raise, so nothing assigns `.args` afterwards. A constant counts only when its module binds
it exactly once in all of it, by a top-level assignment of a literal, no attribute store names it,
and the function around the raise does not bind the name; an imported constant or a module alias
counts only when the import is its one binding in the importing module. `tests/test_bus_error.py`
walks every module of the package and fails on anything else. `raise BusError(...) from exc`
shows the template only.

A review rule the walk cannot check: no reflection on these classes or their instances
(`e.__class__(…)`, `e.__init__(text)`, `setattr(e, "args", …)`, `getattr(module, "BusError")`); a reviewer refuses it.
"""

from __future__ import annotations


class BusError(Exception):
    """A refusal the bus wrote itself: `server._cause_text` shows its text as written."""


class BusRuntimeError(BusError, RuntimeError):
    """A `BusError` where the code raised a RuntimeError before, so its callers catch it as one."""
