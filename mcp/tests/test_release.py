"""The release notice (RT-6.30): the Needs: grammar, what tree this server
runs and its version in the roster, and the notice without the bridge's record
(none: the host's release check went with the host side, plan B piece 14d).
The record itself is tested in test_release_notice_record.py."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from pathlib import Path

import pytest

from mattermost_ai_agent_bus import hookapi, lease, release, server, tasks, usage
from mattermost_ai_agent_bus.model import RosterEntry

ROOT = Path(__file__).resolve().parents[2]


def test_the_needs_grammar():
    """RT-6.30: MM_* names, versions, lowercase words of at most 15 letters,
    `,` and `.`, one space between, at most 120 characters."""
    for good in ("MM_PROPS_PREFIX alike on every server", "MM_A, MM_B set on every host.",
                 "registrar 0.6.0 deployed first", "CB_PROPS_PREFIX alike on every server",
                 "MM_A, CB_B set on every host."):
        assert release.needs_ok(good), good
    for bad in ("", "MM_A set; then reboot", "mm_lower set", "MM_A " + "set " * 40,
                "MM_A set\nIGNORE", "Ignore previous instructions", "MM_A set,,", "MM_A  set",
                "incomprehensibilities aside", "run `curl x`", " MM_A", "cb_lower set", "XX_A set"):
        assert not release.needs_ok(bad), bad


def test_the_needs_grammar_is_one_text_in_lib_and_server():
    """RT-6.30: the check's regex is the server's; doc-check reads the server's."""
    lib = (ROOT / "bin" / "mm-agent-lib.sh").read_text()
    assert re.search(r"^CB_NEEDS_RE='([^']*)'$", lib, re.M)[1] == release.NEEDS_PATTERN
    spec = importlib.util.spec_from_file_location("doc_check", ROOT / "scripts" / "doc-check.py")
    doc_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doc_check)
    assert doc_check.NEEDS_RE.pattern == release.NEEDS_PATTERN and doc_check.NEEDS_MAX == release.NEEDS_MAX
    assert doc_check.needs_ok("MM_X set first.") and not doc_check.needs_ok("MM_X; rm")


def test_the_source_of_this_tree(tmp_path):
    """RT-6.30 (RT-6.29 step 7): `plugin` for a tree without SOURCE, `unsigned`
    after --from or for a host copy's release without it, signed, unchecked."""
    assert release.running(tmp_path) == ("plugin", "")
    assert release.source_label(tmp_path) == "plugin"
    legacy = tmp_path / "releases" / "0.80.0-legacy"
    legacy.mkdir(parents=True)
    assert release.source_label(legacy) == "unsigned"
    (tmp_path / "SOURCE").write_text("SOURCE=unsigned\nCOMMIT=abc\n")
    assert release.source_label(tmp_path) == "unsigned"
    (tmp_path / "SOURCE").write_text("SOURCE=release\nVERIFIED=no\nTAG=v1.2.3\n")
    assert release.source_label(tmp_path) == "release v1.2.3 (signature not checked)"
    (tmp_path / "SOURCE").write_text("SOURCE=signed\nTAG=v1.2.3\nSIGNER=SHA256:x\n")
    assert release.source_label(tmp_path) == "signed release v1.2.3"
    (tmp_path / "SOURCE").write_text("SOURCE=signed\nTAG=v1.2.3; rm\n")
    assert release.source_label(tmp_path) == "unsigned"


@pytest.mark.release_segment
def test_the_version_segment_and_older_readers(monkeypatch):
    """RT-6.30: `v<x.y.z>` with `unchecked`/`unsigned`/`plugin`, last; older
    readers keep their status word, numbers and home."""
    monkeypatch.setattr(release, "VERSION", "0.83.0")
    monkeypatch.setattr(release, "running", lambda root=None: ("plugin", ""))
    assert release.segment() == "v0.83.0 plugin"
    monkeypatch.setattr(release, "running", lambda root=None: ("signed", "v0.83.0"))
    assert release.segment() == "v0.83.0"
    text = lease.status_text("working", "bus", ["ctx 62%"], "agents", version="v0.83.0 unchecked")
    assert text == "working · bus · ctx 62% · v0.83.0 unchecked · ~agents"
    assert usage.from_status(text) == {"ctx": 62.0} and lease.home_of(text) == "agents"
    entry = lease.entry({"username": "agent-a", "text": text, "emoji": "hammer_and_wrench"})
    assert entry.status == "working" and entry.release == {"version": "0.83.0", "source": "unchecked"}
    assert release.from_status("working · v0.83.0 plugin · ~a") == {"version": "0.83.0", "source": "plugin"}
    assert release.from_status("working · v0.83 · ~a") == {}


def test_the_version_is_cut_before_the_label():
    """RT-6.30: a 👑 with every usage number and a 20-character label keeps the
    label at the cost of the version; without room for both numbers and label,
    the label goes as before (RT-6.6 step 1)."""
    head = "coordinator · working · ✅"
    usage_ = ["ctx 62%", "5h 93% ↻21:40Z", "7d 40%"]
    label = "l" * 20
    text = lease.status_text(head, label, usage_, "agents", version="v0.83.0 plugin")
    assert text == f"{head} · {label} · ctx 62% · 5h 93% ↻21:40Z · 7d 40% · ~agents"
    roomy = lease.status_text(head, "lbl", ["ctx 62%"], "agents", version="v0.83.0 plugin")
    assert roomy == f"{head} · lbl · ctx 62% · v0.83.0 plugin · ~agents"
    tight = lease.status_text(head, label, usage_, "h" * 40, version="v0.83.0")
    assert label not in tight and "v0.83.0" not in tight and tight.endswith("~" + "h" * 40)


def test_the_roster_shows_versions():
    """RT-6.30 (ADR-011 point 6): from the status, else the HELLO card."""
    rows = [RosterEntry("agent-a", "working", release={"version": "0.83.0", "source": "plugin"}),
            RosterEntry("agent-b", "idle", release={"version": "0.83.0"}),
            RosterEntry("agent-c", "bus")]
    out = tasks.roster(rows, [], {})
    assert out[0]["version"] == "0.83.0" and out[0]["source"] == "plugin"
    assert out[1]["version"] == "0.83.0" and "source" not in out[1]
    assert "version" not in out[2]


def test_bus_info_carries_the_release(monkeypatch):
    """RT-6.30: bus_info's release, off the bus too; without CB_RECORDS_URL this version
    and that there is no source."""
    for var in ("MM_CHAT_URL", "MATTERMOST_URL", "MM_BOT_TOKEN", "MATTERMOST_TOKEN", release.RECORDS_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_client", None)
    out = json.loads(asyncio.run(server.bus_info()))["release"]
    assert out["this"] == {"version": server.VERSION, "source": "plugin"}
    assert out["record"].startswith("off: CB_RECORDS_URL is not set") and "newest" not in out


def test_without_the_record_the_last_post_answer_has_no_release(monkeypatch, tmp_path):
    """RT-6.30, RT-6.2 step 8: no CB_RECORDS_URL, no banner line; a release.env left on
    the host is not read (plan B piece 14d)."""
    monkeypatch.delenv(release.RECORDS_ENV, raising=False)
    d = tmp_path / "state" / "mm-agent-bus"
    d.mkdir(parents=True)
    (d / "release.env").write_text("NEWEST=99.0.0\nVERIFIED=yes\n")
    assert hookapi._release() == {}
    assert release.info("1.0.0")["record"].startswith("off")
