"""The suite's environment holds no harness session id (#491): a test run inside a
Claude Code, OpenCode or pi session inherits the real one, the server it starts
ties itself to that session (session_file.session_tie, #477) and refuses the
test's header-less calls — the whole suite failed inside an OpenCode session,
also on a pristine tree. The autouse fixture of mcp/tests/conftest.py clears
them; these tests pin that it does.
"""

import os

from mattermost_ai_agent_bus.session_file import session_tie

HARNESS_SESSION_VARS = ("CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID", "PI_SESSION_ID")


def test_the_suite_holds_no_harness_session_variable() -> None:
    """None of the session ids the tie reads may leak in from the harness's shell."""
    for name in HARNESS_SESSION_VARS:
        assert name not in os.environ, f"{name} leaked into the suite"


def test_the_tie_is_the_workspace_without_a_session_variable() -> None:
    """With none of them set the server ties to the workspace, not to a session."""
    assert session_tie()[0] == "workspace"
