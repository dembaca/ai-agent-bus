"""#665: the presence card's project until announce states one, from the workspace's own git
remote; and the reminder while a session has not announced."""
import json
import subprocess

import pytest

from choirbus import ownpost, server, session_file, workspace_project


@pytest.mark.parametrize("url,want", [
    ("https://github.com/dembaca/choirbus.git", "dembaca/choirbus"),
    ("https://github.com/dembaca/choirbus", "dembaca/choirbus"),
    ("git@github.com:dembaca/choirbus.git", "dembaca/choirbus"),
    ("ssh://git@github.com/dembaca/choirbus.git", "dembaca/choirbus"),
    ("https://gitlab.example.org/group/sub/project.git\n", "sub/project"),
    # credentials and a port in the URL never reach the card: only owner/repo comes out
    ("https://user:token@github.com/dembaca/choirbus.git", "dembaca/choirbus"),
    ("ssh://git@host.example:2222/dembaca/choirbus", "dembaca/choirbus"),
    ("/srv/git/choirbus.git", ""),
    ("../choirbus", ""),
    ("", ""),
    ("https://github.com/dembaca/.hidden", ""),
])
def test_a_remote_names_its_project(url, want):
    """#665: owner/repo from the remote's URL; a local path is no project."""
    assert workspace_project.remote_project(url) == want


def _repo(path, url):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url], check=True)


def test_the_project_comes_from_the_workspaces_own_remote_only(tmp_path, monkeypatch):
    """#665: the workspace's own repository gives its project; a workspace inside another
    repository gives none (git looks no higher than the workspace), nor one too broad to key on."""
    workspace_project._of.cache_clear()
    repo = tmp_path / "repo"
    _repo(repo, "git@github.com:dembaca/choirbus.git")
    monkeypatch.setenv("CB_WORKSPACE", str(repo))
    assert workspace_project.from_workspace() == "dembaca/choirbus"
    inner = repo / "mcp"
    inner.mkdir()
    monkeypatch.setenv("CB_WORKSPACE", str(inner))
    assert workspace_project.from_workspace() == ""
    monkeypatch.setattr(session_file, "too_broad", lambda path: True)
    monkeypatch.setenv("CB_WORKSPACE", str(repo))
    assert workspace_project.from_workspace() == ""


@pytest.mark.asyncio
async def test_channel_ok_reminds_a_session_that_has_not_announced(monkeypatch):
    """#665: until the session announces, channel_ok's answer says so, once per confirmation;
    an announce in this process or kept by one before it ends the reminder."""
    async def my_id(_client):
        return ""

    monkeypatch.setattr(server, "_get_client", lambda: None)
    monkeypatch.setattr(server, "_my_id", my_id)
    monkeypatch.setattr(server._pusher, "confirm", lambda code: True)
    monkeypatch.setattr(server, "_hello", {})
    out = json.loads(await server.channel_ok("x"))
    assert out["ok"] is True and out["announce"] == server.ANNOUNCE_REMINDER
    monkeypatch.setattr(server, "_hello", {"project": "dembaca/choirbus"})
    assert "announce" not in json.loads(await server.channel_ok("x"))
    monkeypatch.setattr(server, "_hello", {})
    monkeypatch.setattr(ownpost, "hello_card", lambda uid, home="": {"task": "x"})
    assert server._announced("u" * 26) and not server._announced("")
