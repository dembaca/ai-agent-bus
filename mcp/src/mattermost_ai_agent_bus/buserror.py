"""The bus's own refusals, shown as written in a tool's error line (#408, RT-6.11 step 1).

A tool's error line shows the text of any other exception only when no secret's word stands in it
(`secret_scan.error_text`), since that text may carry what a person pasted or a library echoed. A
refusal the bus writes itself is trusted by where it comes from instead: `MM_REG_SECRET is required
for session_start` names a setting, and hiding it cost a session an hour (#408).

What a `BusError` may say is typed, not promised (fcae45's conditions on #530,
n1:ai-agent-bus-dev:7239 and 7243): its one argument is a string literal, or a template whose
values are named module constants (`bridge_requests.HISTORY_SEC`). Never another exception's text, a
request or response body, a file's content, a header or a value from outside; no f-string over a
variable, no `%` and no `.format` over one. `tests/test_bus_error.py` walks every raise site of the
package and fails on anything else. `raise BusError(...) from exc` shows the template only.
"""

from __future__ import annotations


class BusError(Exception):
    """A refusal the bus wrote itself: `server._cause_text` shows its text as written."""


class BusRuntimeError(BusError, RuntimeError):
    """A `BusError` where the code raised a RuntimeError before, so its callers catch it as one."""
