"""The rig's stand-in login (`natsserver.FakeLogin`) against the bus's own interface.

The server calls `login.Running`'s members on whatever `login.current()` holds:
the NATS port its token and nkey, the hook API and `bus_info` the approval's state,
every tool call the outbound check (`carries`, RT-6.34 step 11). A member the fake
lacks fails every scenario of a full run (#556 added `carries`, and full-nats
failed with `'FakeLogin' object has no attribute 'carries'`); here it fails one
test, in seconds. Both checks run under the bus's interpreter, as the fake does.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from bus_testrig.bus import MCP, REPO, interpreter

# Each member of login.Running on FakeLogin, of the same kind and with the same
# parameters; then the server's outbound check with the fake installed as the
# running login: nothing waits, a post passes; a grant waits, a post carrying its
# link or its code is refused, one without them passes.
CHECK = r'''
import asyncio, inspect, json, os
import nkeys
from mcp.server.mcpserver.exceptions import ToolError
from bus_testrig import natsserver
from mattermost_ai_agent_bus import login, server

seed = nkeys.encode_seed(os.urandom(32), nkeys.PREFIX_BYTE_USER).decode()
fake = natsserver.FakeLogin(seed, "testrig")
gaps = []
members = [n for n in (*vars(login.Running), *login.Running.__annotations__) if not n.startswith("_")]
for name in members:
    want = getattr(login.Running, name, None)
    if not hasattr(fake, name):
        gaps.append(f"{name}: missing")
    elif callable(want):
        got = getattr(natsserver.FakeLogin, name)
        if list(inspect.signature(got).parameters) != list(inspect.signature(want).parameters):
            gaps.append(f"{name}: {inspect.signature(got)} is not {inspect.signature(want)}")
        if inspect.iscoroutinefunction(got) != inspect.iscoroutinefunction(want):
            gaps.append(f"{name}: async differs")

def refused(text):
    try:
        server._outbound_check("post_message", {"message": text, "channel": "agents"})
    except ToolError as exc:
        return login.OUTBOUND_REFUSAL in str(exc)
    return False

link = "https://kc.example.test/realms/bus/device"
login._current = fake
out = {"members": members, "gaps": gaps, "idle": [fake.state().state, refused(f"approve at {link}")]}
fake.grant = login.DeviceGrant(verification_uri=link, verification_uri_complete=link + "?user_code=WXYZ-BCDF",
                               user_code="WXYZ-BCDF", expires_in=600)
out["shown"] = [fake.pending_line()[0], fake.state().link]
out["waiting"] = [fake.state().state, refused(f"approve at {link}"), refused("the code is wxyz bcdf"),
                  refused("nothing to approve here")]
print(json.dumps(out))
'''


@pytest.mark.bus
def test_the_fake_login_has_what_the_server_calls_and_refuses_its_grant():
    try:
        argv = interpreter()
    except RuntimeError as exc:
        pytest.skip(str(exc))
    run = subprocess.run(argv + ["-c", CHECK], capture_output=True, text=True, timeout=60, check=False,
                         env={"PYTHONPATH": f"{MCP / 'src'}:{REPO / 'testrig' / 'src'}", "PATH": "/usr/bin:/bin"})
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout.strip().splitlines()[-1])
    assert {"carries", "access_token", "nkey", "settings"} <= set(out["members"]), out["members"]
    assert out["gaps"] == []
    assert out["idle"] == ["token", False]  # the rig's runs: nothing waits, nothing refused
    assert out["waiting"] == ["waiting", True, True, False]
    # the plain link only, never the complete one (the owner's go of 2026-12-04)
    assert out["shown"] == ["https://kc.example.test/realms/bus/device"] * 2
