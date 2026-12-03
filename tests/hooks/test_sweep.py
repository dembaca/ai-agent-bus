"""mm-agent-sweep.sh: clean up session files a failed teardown left behind (RT-6.1),
and the reach it and the other host scripts keep (arc42 §7.3)."""

from __future__ import annotations

import os
import subprocess

import pytest

from conftest import ROOT

SWEEP = "bin/mm-agent-sweep.sh"
DEAD_PID = "999999"  # far above any pid in use on a test machine


def session(run, name: str, *, token: str = "bot-token-for-tests", pid: str = DEAD_PID,
            legacy: bool = False, prefix: str = "agent-") -> str:
    d = run.state_dir
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{name}.env"
    lines = ["# ephemeral session — do not commit",
             f"{'MM_BOT_NAME' if legacy else 'MM_REG_BOT_NAME'}={name}",
             f"MM_BOT_USERNAME={prefix}{name}", f"MM_BOT_TOKEN={token}",
             f"MM_SESSION_PID={pid}"]
    f.write_text("\n".join(lines) + "\n")
    return f.name


def deletes(mm) -> list[str]:
    return [p for m, p, _ in mm.writes if m == "DELETE"]


def test_unregisters_a_dead_session_and_removes_its_file(mm, run):
    f = session(run, "mac-proj-aaa111")
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "unregistered mac-proj-aaa111" in r.stderr
    assert deletes(mm) == ["/register/v1/agents/mac-proj-aaa111"]
    assert not (run.state_dir / f).exists()


def test_a_bot_whose_token_is_rejected_is_gone_already(mm, run):
    """A 401 for the bot's own token means the bot no longer exists: the file is
    stale, not a failure to keep forever."""
    f = session(run, "mac-proj-bbb222", token="revoked")
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "gone    mac-proj-bbb222" in r.stderr and "FAILED" not in r.stderr
    assert not (run.state_dir / f).exists()
    assert "1 removed, 0 failed" in r.stderr


def test_a_failure_says_why_and_keeps_the_file(mm, run):
    f = session(run, "mac-proj-ccc333")
    mm.deny.add("/register/v1/agents/mac-proj-ccc333")
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "FAILED mac-proj-ccc333: unregister failed http=403" in r.stderr
    assert (run.state_dir / f).exists()


def test_a_live_session_is_left_alone(mm, run):
    f = session(run, "mac-proj-ddd444", pid=str(os.getpid()))
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "ACTIVE  mac-proj-ddd444" in r.stderr
    assert deletes(mm) == [] and (run.state_dir / f).exists()


def test_files_from_before_the_registration_name_are_swept_too(mm, run):
    f = session(run, "mac-proj-eee555", legacy=True)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "unregistered mac-proj-eee555" in r.stderr
    assert not (run.state_dir / f).exists()


def state_file(run, name: str, *, days_old: float) -> str:
    """A per-bot state file (no token), aged by its mtime."""
    import time
    d = run.state_dir
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text("STATE=idle\n")
    t = time.time() - days_old * 86400
    os.utime(f, (t, t))
    return name


GONE = "g" * 26
LIVE = "l" * 26


def test_state_files_are_not_sessions(mm, run):
    """RT-6.1: presence, listen, turn and coord files are no sessions to skip noisily."""
    state_file(run, f"presence-{GONE}.env", days_old=0)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "skip" not in r.stderr and deletes(mm) == []


def test_old_state_of_a_bot_without_session_is_removed(mm, run):
    """RT-6.1: leftovers of bots that are gone go; a live session's state stays."""
    session(run, "mac-proj-fff666", pid=str(os.getpid()))  # live, uid below
    (run.state_dir / "mac-proj-fff666.env").write_text(
        (run.state_dir / "mac-proj-fff666.env").read_text() + f"MM_BOT_USER_ID={LIVE}\n")
    old = [state_file(run, f"{k}-{GONE}.env", days_old=3)
           for k in ("coord", "listen", "presence", "turn")]
    old.append(state_file(run, f"stats-{GONE}.jsonl", days_old=3))
    old.append(state_file(run, f"permission-{GONE}.log", days_old=3))  # the relay log (RT-6.13)
    old.append(state_file(run, f"crown-{GONE}.log", days_old=3))  # the crown log (RT-6.6 step 11)
    fresh = state_file(run, f"coord-{'f' * 26}.env", days_old=0.1)  # touched today
    live = state_file(run, f"presence-{LIVE}.env", days_old=3)
    dry = run(SWEEP, CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "would remove 7 state file(s)" in dry.stdout
    assert all((run.state_dir / f).exists() for f in old)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "removed 7 state file(s) of bots without a session" in r.stderr
    assert not any((run.state_dir / f).exists() for f in old)
    assert (run.state_dir / fresh).exists() and (run.state_dir / live).exists()


# #327: the per-bot kinds the sweep missed (threads, unanswered, remind, read, and the rest of
# session_file.STATE_KINDS), and the locks one sender per bot takes.
NEW_KINDS = [f"{k}-{{uid}}.env" for k in ("askmode", "channel", "notice", "read", "remind", "stall",
                                          "theft", "threads", "unanswered")] + [
    f"{k}-{{uid}}.lock" for k in ("asks", "remind", "stats")]


@pytest.mark.parametrize("pattern", NEW_KINDS)
def test_every_per_bot_kind_goes_with_its_bot_and_stays_with_a_live_one(mm, run, pattern):
    """RT-6.1 step 7 (#327): each per-bot state kind of a gone bot is removed, the same kind of a
    live session's bot stays, as for the kinds the sweep knew before."""
    session(run, "mac-proj-fff666", pid=str(os.getpid()))  # live, uid below
    (run.state_dir / "mac-proj-fff666.env").write_text(
        (run.state_dir / "mac-proj-fff666.env").read_text() + f"MM_BOT_USER_ID={LIVE}\n")
    gone = state_file(run, pattern.format(uid=GONE), days_old=3)
    live = state_file(run, pattern.format(uid=LIVE), days_old=3)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "removed 1 state file(s) of bots without a session" in r.stderr
    assert not (run.state_dir / gone).exists() and (run.state_dir / live).exists()
    assert "skip" not in r.stderr and deletes(mm) == []


def test_a_per_bot_lock_a_server_still_holds_stays(mm, run):
    """#327: a gone bot's lock file is removed, unless a process holds it (lock_held)."""
    import fcntl
    held = state_file(run, f"remind-{GONE}.lock", days_old=3)
    with open(run.state_dir / held) as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
        assert (run.state_dir / held).exists() and "of bots without a session" not in r.stderr
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert not (run.state_dir / held).exists()


def test_the_sweep_knows_every_state_kind_the_server_keeps():
    """#327: every kind in session_file.STATE_KINDS, keyed by a bot id, matches the sweep's
    STATE_RE, so a kind the server adds cannot be left behind unnoticed."""
    import re

    from mattermost_ai_agent_bus import session_file

    text = (ROOT / SWEEP).read_text(encoding="utf-8")
    state_re = re.search(r"^STATE_RE='([^']+)'", text, re.M)
    assert state_re
    for kind in session_file.STATE_KINDS:
        base, _, ext = kind.partition(".")
        name = f"{base}-{GONE}.{ext or 'env'}"
        assert re.search(state_re[1], name), name

def mcp_session(run, name: str, *, hours_ago: float) -> str:
    """A bot an agent registered itself, its Claude process gone."""
    import time
    f = session(run, name)
    p = run.state_dir / f
    target = run.state_dir / f"mcp-sid-{name}.env"
    p.rename(target)
    t = time.time() - hours_ago * 3600
    os.utime(target, (t, t))
    return target.name


def test_a_bot_kept_for_claude_continue_waits_out_the_grace_period(mm, run):
    """RT-6.10: a self-registered bot outlives its process for --continue; the
    sweep leaves it alone for 24 h unless forced."""
    recent = mcp_session(run, "hogan-vtpm-aaa1", hours_ago=2)
    old = mcp_session(run, "hogan-vtpm-bbb2", hours_ago=30)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "KEPT    hogan-vtpm-aaa1 (ended 2 h ago" in r.stderr
    assert "unregistered hogan-vtpm-bbb2" in r.stderr
    assert (run.state_dir / recent).exists() and not (run.state_dir / old).exists()
    forced = run(SWEEP, "--apply", "--force", CB_MM_BOT_TOKEN=None)
    assert "unregistered hogan-vtpm-aaa1" in forced.stderr


def test_orphans_are_found_by_the_registrar_prefix(mm, run):
    """arc42 §7.1: without a bot of its own the sweep learns the prefix from a
    session file; only bots with that prefix can be orphans."""
    session(run, "live-one", pid=str(os.getpid()), prefix="bot-")
    mm.agent("o" * 26, "bot-orphan", 1000)
    mm.agent("f" * 26, "agent-foreign", 1000)
    r = run(SWEEP, MM_REG_SECRET="s")
    assert "would unregister bot-orphan" in r.stdout and "agent-foreign" not in r.stdout
    run(SWEEP, "--apply", MM_REG_SECRET="s")
    assert deletes(mm) == ["/register/v1/agents/orphan"]


def test_endpoint_files_of_gone_servers_are_removed(run):
    """RT-6.17 error handling: a crashed MCP server leaves its endpoint file;
    the sweep removes it once its MM_BUS_PID is dead and the file an hour old.
    A live server's file and a fresh one stay."""
    import time

    d = run.state_dir
    d.mkdir(parents=True, exist_ok=True)

    def endpoint(key: str, pid: str, hours_ago: float) -> str:
        f = d / f"endpoint-sid-{key}.env"
        f.write_text(f"MM_BUS_ENDPOINT=http://127.0.0.1:9\nMM_BUS_KEY=x\nMM_BUS_PID={pid}\n")
        t = time.time() - hours_ago * 3600
        os.utime(f, (t, t))
        return f.name

    gone = endpoint("a" * 16, DEAD_PID, 2)
    fresh = endpoint("b" * 16, DEAD_PID, 0)
    live = endpoint("c" * 16, str(os.getpid()), 2)
    dry = run(SWEEP, CB_MM_BOT_TOKEN=None)
    assert "would remove 1 endpoint file(s)" in dry.stdout and (d / gone).exists()
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "removed 1 endpoint file(s)" in r.stderr
    assert not (d / gone).exists() and (d / fresh).exists() and (d / live).exists()


def test_a_leftover_endpoint_temp_file_is_swept_too(run):
    """A signal between writing `endpoint-*.env.tmp` and its `os.replace` leaves
    the temp file behind, and nothing else would ever remove it: the sweep took
    only `endpoint-*.env` (review of #34)."""
    import time

    d = run.state_dir
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f"endpoint-sid-{'d' * 16}.env.tmp"
    tmp.write_text("MM_BUS_ENDPOINT=http://127.0.0.1:9\nMM_BUS_KEY=x\n"
                   f"MM_BUS_PID={DEAD_PID}\n")
    t = time.time() - 2 * 3600
    os.utime(tmp, (t, t))

    dry = run(SWEEP, CB_MM_BOT_TOKEN=None)
    assert "would remove" in dry.stdout and tmp.exists()
    run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert not tmp.exists(), "the leftover temp file survived the sweep"


def test_a_bot_kept_for_the_workspace_waits_out_the_grace_period_only(mm, run):
    """RT-6.10 step 7: a server without a session id marked its end and kept
    the bot; its harness (MM_SESSION_PID) lives on, so only the grace counts."""
    import time
    files = {}
    for name, hours in (("ws-recent-aaa1", 2), ("ws-old-bbb2", 30)):
        f = run.state_dir / session(run, name, pid=str(os.getpid()))
        t = time.time() - hours * 3600
        target = run.state_dir / f"mcp-{name}.env"
        target.write_text(f.read_text() + f"MM_SERVER_ENDED={int(t)}\n")
        f.unlink()
        os.utime(target, (t, t))
        files[name] = target
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "KEPT    ws-recent-aaa1 (ended 2 h ago" in r.stderr
    assert "unregistered ws-old-bbb2" in r.stderr
    assert files["ws-recent-aaa1"].exists() and not files["ws-old-bbb2"].exists()


def test_a_corral_bot_kept_for_continue_waits_out_the_grace_period(mm, run):
    """RT-6.18 step 9 / RT-6.1 step 7: postEnd kept a corral session's bot for
    `claude --continue` (end mark, no host process, no corral pid). The sweep
    counts the grace period from the mark, not from the file's mtime, and
    past it unregisters with the bot's own token and removes its file and its
    host state directory (the same lib function as preStart's reaping)."""
    import time
    files = {}
    for name, hours in (("mac-proj-kept1", 2), ("mac-proj-kept2", 30)):
        f = run.state_dir / session(run, name, pid="")
        t = time.time() - hours * 3600
        f.write_text(f.read_text().replace("MM_SESSION_PID=\n", "")
                     + f"MM_SERVER_ENDED={int(t)}\nMM_KEPT_WORKDIR={'1' * 16}\n"
                     f"MM_KEPT_CLAUDE_SID={'2' * 16}\n")
        (run.state_dir / "hosted" / name).mkdir(parents=True)
        files[name] = f
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "KEPT    mac-proj-kept1 (ended 2 h ago" in r.stderr
    assert "unregistered mac-proj-kept2" in r.stderr
    assert deletes(mm) == ["/register/v1/agents/mac-proj-kept2"]
    assert files["mac-proj-kept1"].exists() and (run.state_dir / "hosted" / "mac-proj-kept1").is_dir()
    assert not files["mac-proj-kept2"].exists()
    assert not (run.state_dir / "hosted" / "mac-proj-kept2").exists()


def test_a_dead_takeovers_claim_goes_back(mm, run):
    """RT-6.18 step 10: a preStart that died after claiming a kept bot
    (.<session>.env.taken-<pid>) gives it back under its name, so it is
    reaped in time. A claim whose bot already has a session file is only a
    copy and goes."""
    import time
    f = run.state_dir / session(run, "mac-proj-kept3", pid="")
    f.write_text(f.read_text().replace("MM_SESSION_PID=\n", "")
                 + f"MM_BOT_USER_ID={'k' * 26}\nMM_SERVER_ENDED={int(time.time()) - 60}\n"
                 f"MM_KEPT_WORKDIR={'1' * 16}\nMM_KEPT_CLAUDE_SID={'2' * 16}\n")
    claim = run.state_dir / f".{f.name}.taken-{DEAD_PID}"
    f.rename(claim)
    copy = run.state_dir / f".other.env.taken-{DEAD_PID}"
    copy.write_text(f"MM_BOT_USER_ID={'c' * 26}\n")
    (run.state_dir / "live.env").write_text(f"MM_REG_BOT_NAME=live\nMM_BOT_USER_ID={'c' * 26}\n"
                                            f"MM_SESSION_PID={os.getpid()}\n")
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None)
    assert "KEPT    mac-proj-kept3" in r.stderr
    assert f.exists() and not claim.exists() and not copy.exists()


# --- state keyed by the NATS name (RT-6.1 step 7, RT-6.2 step 9, plan B piece 2b) ---

NAME = "g" * 25  # a NATS name: 25 lower-case base32 characters, no prefix (#274)
OTHER = "h" * 25
DEAD_UID = "d" * 26
# Today's name-keyed kinds and those plan B piece 14c moves to the name (any kind counts):
# the MCP server's (askmode, asks, channel, gate, notice, read, remind, stall, ...) and the
# shell's (listen, update, presence, coord, turn).
NAME_KINDS = ("last", "threads", "unanswered", "listen", "update", "presence", "coord", "turn",
              "askmode", "asks", "channel", "gate", "notice", "read", "remind", "stall")


def name_state(run, name: str, *, uid: str | None, days_old: float) -> list[str]:
    """The files of one NATS name, aged; with `uid` the marker copied-<name>.env naming it."""
    files = [state_file(run, f"{k}-{name}.env", days_old=days_old) for k in NAME_KINDS]
    files.append(state_file(run, f"stats-{name}.jsonl", days_old=days_old))
    files.append(state_file(run, f"crown-{name}.log", days_old=days_old))
    files += [state_file(run, f"{k}-{name}.lock", days_old=days_old) for k in ("asks", "remind", "stats")]
    if uid is not None:
        m = run.state_dir / f"copied-{name}.env"
        m.write_text(f"CB_COPIED_FROM={uid}\n")
        t = os.path.getmtime(run.state_dir / files[0])
        os.utime(m, (t, t))
        files.append(m.name)
    return files


def test_name_keyed_state_of_bots_without_a_session_is_removed(mm, run):
    """RT-6.1 step 7: a name whose marker names only bots without a session file, none of
    its files touched for a day, loses all of them, every kind, the marker too."""
    files = name_state(run, NAME, uid=DEAD_UID, days_old=3)
    dry = run(SWEEP, CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    n = len(files)
    assert f"would remove {n} state file(s) keyed by a NATS name" in dry.stdout
    assert all((run.state_dir / f).exists() for f in files)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert f"removed {n} state file(s) keyed by a NATS name" in r.stderr
    assert "skip" not in r.stderr and deletes(mm) == []
    assert not any((run.state_dir / f).exists() for f in files)


def test_name_keyed_state_of_a_live_session_stays(mm, run):
    """RT-6.1 step 7: the marker ties the name to a bot whose session file is there: kept,
    however old the files; so does a bot whose MCP server still runs (its endpoint file)."""
    session(run, "mac-proj-ggg777", pid=str(os.getpid()))
    f = run.state_dir / "mac-proj-ggg777.env"
    f.write_text(f.read_text() + f"MM_BOT_USER_ID={LIVE}\n")
    kept = name_state(run, NAME, uid=LIVE, days_old=3)
    served_uid = "s" * 26
    (run.state_dir / f"endpoint-sid-{'e' * 16}.env").write_text(
        f"CB_BUS_ENDPOINT=http://127.0.0.1:9\nCB_BUS_KEY=x\nCB_BUS_PID={os.getpid()}\n"
        f"CB_MM_BOT_USER_ID={served_uid}\n")
    served = name_state(run, OTHER, uid=served_uid, days_old=3)
    m = run.state_dir / f"copied-{OTHER}.env"
    m.write_text(f"CB_COPIED_FROM={DEAD_UID}\nCB_COPIED_FROM={served_uid}\n")  # one of two bots
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "keyed by a NATS name" not in r.stderr
    assert all((run.state_dir / x).exists() for x in kept + served)


def test_a_taken_over_name_of_a_live_bot_goes_by_the_day_rule(mm, run):
    """RT-6.1 step 7, RT-6.2 step 9: a name a later start of its session took over
    (CB_TAKEN_BY in its marker) is tied to no bot, even a live one: its files untouched for
    a day go; the name that took it over stays tied to the bot."""
    session(run, "mac-proj-ggg777", pid=str(os.getpid()))
    f = run.state_dir / "mac-proj-ggg777.env"
    f.write_text(f.read_text() + f"MM_BOT_USER_ID={LIVE}\n")
    old = name_state(run, NAME, uid=LIVE, days_old=3)
    m = run.state_dir / f"copied-{NAME}.env"
    t = os.path.getmtime(m)
    m.write_text(f"CB_COPIED_FROM={LIVE}\nCB_TIE=claude:{'0' * 16}\nCB_TAKEN_BY={OTHER}\n")
    os.utime(m, (t, t))
    new = name_state(run, OTHER, uid=LIVE, days_old=3)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert f"removed {len(old)} state file(s) keyed by a NATS name" in r.stderr
    assert not any((run.state_dir / x).exists() for x in old)
    assert all((run.state_dir / x).exists() for x in new)


def test_a_name_whose_lock_is_held_stays(mm, run):
    """RT-6.1 step 7, RT-6.2 step 9: a process holding key-<name>.lock runs under that name:
    none of its files go, however old, its lock file neither."""
    import fcntl

    files = name_state(run, NAME, uid=DEAD_UID, days_old=3)
    lock = run.state_dir / f"key-{NAME}.lock"
    lock.write_text("")
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
        assert "keyed by a NATS name" not in r.stderr
        assert all((run.state_dir / f).exists() for f in files) and lock.exists()
    finally:
        os.close(fd)
    old = os.path.getmtime(run.state_dir / files[0])
    os.utime(lock, (old, old))
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)  # released: by the rules
    assert not lock.exists() and not any((run.state_dir / f).exists() for f in files)


def test_the_lock_probe_takes_no_exclusive_lock(mm, run):
    """RT-6.1 step 7, RT-6.2 step 9: the sweep probes key-<name>.lock with a shared lock, so
    another shared holder (a second sweep's probe) reads as not held, and the probe never
    holds the exclusive lock a starting MCP server takes."""
    import fcntl

    files = name_state(run, NAME, uid=DEAD_UID, days_old=3)
    lock = run.state_dir / f"key-{NAME}.lock"
    lock.write_text("")
    old = os.path.getmtime(run.state_dir / files[0])
    os.utime(lock, (old, old))
    fd = os.open(lock, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    try:
        r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    finally:
        os.close(fd)
    assert f"removed {len(files) + 1} state file(s) keyed by a NATS name" in r.stderr
    assert not lock.exists()


def test_a_bots_counter_claim_a_kill_left_goes_with_the_bot(mm, run):
    """RT-6.2 step 9: the counter move claims on the source side, so a kill leaves
    stats-<bot id>.jsonl.moving-<pid>: the bot's state file, by the same rules."""
    f = state_file(run, f"stats-{DEAD_UID}.jsonl.moving-4242", days_old=3)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "removed 1 state file(s) of bots without a session" in r.stderr
    assert not (run.state_dir / f).exists()


def test_a_counter_move_a_crash_left_goes_with_its_name(mm, run):
    """RT-6.2 step 9: stats-<name>.jsonl.moving-<pid> is the name's file, by the same rules."""
    files = name_state(run, NAME, uid=DEAD_UID, days_old=3)
    files.append(state_file(run, f"stats-{NAME}.jsonl.moving-4242", days_old=3))
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert f"removed {len(files)} state file(s) keyed by a NATS name" in r.stderr
    assert not any((run.state_dir / f).exists() for f in files)


def test_name_keyed_state_touched_today_stays(mm, run):
    """RT-6.1 step 7: one file of the name written within a day keeps the name's files."""
    files = name_state(run, NAME, uid=DEAD_UID, days_old=3)
    os.utime(run.state_dir / f"presence-{NAME}.env")
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "keyed by a NATS name" not in r.stderr
    assert all((run.state_dir / f).exists() for f in files)


def test_name_keyed_state_without_a_marker_stays_unless_forced(mm, run):
    """RT-6.1 step 7: without copied-<name>.env nothing ties the name to a session: left,
    with a note; --force includes them by the day rule."""
    files = name_state(run, NAME, uid=None, days_old=3)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert f"left {len(files)} state file(s) keyed by a NATS name without copied-<name>.env" in r.stderr
    assert all((run.state_dir / f).exists() for f in files)
    r = run(SWEEP, "--apply", "--force", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert f"removed {len(files)} state file(s) keyed by a NATS name" in r.stderr
    assert not any((run.state_dir / f).exists() for f in files)


def test_a_session_file_with_a_name_like_name_is_still_a_session(mm, run):
    """RT-6.1 step 7: a file that holds a bot's token is a session whatever its name; the
    name-keyed sweep never removes it, and a 26-character bot id is no NATS name."""
    f = session(run, "mac-" + "a" * 25, pid=str(os.getpid()))
    os.utime(run.state_dir / f, (0, 0))
    uid_file = state_file(run, f"presence-{LIVE}.env", days_old=0)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "ACTIVE  mac-" in r.stderr and "keyed by a NATS name" not in r.stderr
    assert (run.state_dir / f).exists() and (run.state_dir / uid_file).exists()


def endpoint_file(run, *, pid: str, key: str | None, uid: str | None = None) -> str:
    f = run.state_dir / f"endpoint-sid-{'e' * 16}.env"
    f.write_text("CB_BUS_ENDPOINT=http://127.0.0.1:9\nCB_BUS_KEY=x\n"
                 f"CB_BUS_PID={pid}\n" + (f"CB_MM_BOT_USER_ID={uid}\n" if uid else "")
                 + (f"CB_STATE_KEY={key}\n" if key else ""))
    return f.name


def test_a_running_server_keeps_the_name_it_keys_by(mm, run):
    """RT-6.1 step 7: a running MCP server names its state key in its endpoint file
    (CB_STATE_KEY); its name's files stay whatever the marker says (it may run as another
    bot by now, or as none), and a name without any marker too."""
    files = name_state(run, NAME, uid=DEAD_UID, days_old=3)
    others = name_state(run, OTHER, uid=None, days_old=3)
    endpoint_file(run, pid=str(os.getpid()), key=NAME)
    r = run(SWEEP, "--apply", "--force", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert all((run.state_dir / f).exists() for f in files)
    assert f"removed {len(others)} state file(s) keyed by a NATS name" in r.stderr


@pytest.mark.parametrize("force", [False, True])
def test_a_live_bot_less_session_idle_for_days_keeps_its_state(mm, run, force):
    """#516 (fcae45's question): a session without a bot keys its state by its NATS name
    (25 characters, so the bot-id pattern STATE_RE never matches it); its running MCP server
    names that key in its endpoint file (CB_STATE_KEY). Idle for two days, with no marker and no
    bot id anywhere, every file it keeps - the read marks, the unanswered list, the reminders,
    the threads, the asks and their locks - stays, also with --force."""
    files = name_state(run, NAME, uid=None, days_old=2)
    endpoint_file(run, pid=str(os.getpid()), key=NAME)
    args = ("--apply", "--force") if force else ("--apply",)
    r = run(SWEEP, *args, CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert all((run.state_dir / f).exists() for f in files), r.stderr
    assert "keyed by a NATS name" not in r.stderr and "of bots without a session" not in r.stderr

def test_a_gone_servers_state_key_keeps_nothing(mm, run):
    """RT-6.1 step 7: an endpoint file whose CB_BUS_PID is dead ties neither its key nor
    its bot: the name's files go by the marker's and the day's rule."""
    files = name_state(run, NAME, uid=DEAD_UID, days_old=3)
    endpoint_file(run, pid=DEAD_PID, key=NAME, uid=DEAD_UID)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert f"removed {len(files)} state file(s) keyed by a NATS name" in r.stderr
    assert not any((run.state_dir / f).exists() for f in files)


def test_a_symlinked_marker_ties_nothing(mm, run):
    """RT-6.1 step 7: a marker that is a symlink is no marker: the name's files stay
    (untied) without --force."""
    files = name_state(run, NAME, uid=None, days_old=3)
    target = run.state_dir.parent / "elsewhere.env"
    target.write_text(f"CB_COPIED_FROM={DEAD_UID}\n")
    (run.state_dir / f"copied-{NAME}.env").symlink_to(target)
    r = run(SWEEP, "--apply", CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None)
    assert "without copied-<name>.env" in r.stderr and "removed" not in r.stderr.replace("0 removed", "")
    assert all((run.state_dir / f).exists() for f in files) and target.exists()


# --- the reach the sweep keeps (arc42 §7.3), from the host-hardening suite ----------

BASH = "/bin/bash"
# What a planted command would be found as: anything the scripts run.
PLANTED = ("bash", "curl", "jq", "git", "tar", "dirname", "readlink", "head", "sed", "env",
           "mktemp", "find", "chmod", "mv", "rm", "cat", "stat", "date", "sleep", "kill",
           "basename", "hostname", "tr", "uv", "ps", "od", "grep", "sort", "cut", "python3")


def _plant(at, marker):
    at.mkdir(parents=True, exist_ok=True)
    for name in PLANTED:
        (at / name).write_text(f'#!/bin/sh\necho {name} >>"{marker}"\nexit 1\n')
        (at / name).chmod(0o755)


def _workdir(tmp_path, *, absolute=True):
    """A sandbox's workdir with its own commands, and a PATH that would find
    them: relative entries, and the workdir by name (CORRAL_WORKDIR)."""
    wd = tmp_path / "work"
    marker = tmp_path / "planted.ran"
    _plant(wd, marker)
    _plant(wd / "relbin", marker)
    path = os.pathsep.join([".", "", "relbin", *([str(wd)] if absolute else []),
                            os.environ["PATH"]])
    return wd, marker, path


def _direct(script, args, *, cwd, env):
    """Started the way corral does, with an absolute bash: the test's own
    lookup must not find the planted one."""
    return subprocess.run([BASH, str(ROOT / script), *args], cwd=cwd, env=env, input="{}",
                          capture_output=True, text=True, timeout=60)


def test_the_sweep_runs_no_command_from_the_workdir(tmp_path):
    """arc42 §7.3: `.`, empty and relative PATH entries and the workdir are
    dropped, and the sweep works from /, so a workdir's command is never run."""
    wd, marker, path = _workdir(tmp_path, absolute=False)
    state = tmp_path / "state" / "mm-agent-bus"
    state.mkdir(parents=True)
    (state / "gone.env").write_text("MM_REG_BOT_NAME=gone\nMM_BOT_USERNAME=agent-gone\n"
                                    "MM_BOT_TOKEN=bot-token-for-tests\nMM_SESSION_PID=999999\n")
    env = {"PATH": path, "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state"),
           "CB_MM_CHAT_URL": "http://127.0.0.1:1"}
    p = _direct(SWEEP, ["--apply"], cwd=wd, env=env)
    assert p.returncode == 0, p.stderr
    assert not marker.exists(), marker.read_text()


def _shims(tmp_path, extra: dict[str, str] | None = None) -> tuple[str, object]:
    """Every command on PATH, wrapped: it logs its argv and dumps its own
    initial environment (what another sandbox reads with KERN_PROCARGS2 on
    macOS, /proc/<pid>/environ on Linux), then runs the real one. The sweep
    itself is not wrapped: its own environment is the operator's."""
    shim = tmp_path / "shim"
    shim.mkdir()
    fake = tmp_path / "fake-bin"
    fake.mkdir()
    for name, body in (extra or {}).items():
        (fake / name).write_text(body)
        (fake / name).chmod(0o755)
    dump = tmp_path / "exec.log"
    dirs = [str(fake), *os.environ["PATH"].split(os.pathsep)]
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            real = os.path.join(d, name)
            if (shim / name).exists() or not name.replace(".", "").replace("-", "").replace(
                    "_", "").replace("+", "").isalnum() or not os.access(real, os.X_OK):
                continue
            (shim / name).write_text(
                '#!/bin/sh\ncase "$1" in */bin/mm-agent-sweep.sh) ;;\n'
                f'*) {{ echo "== {name} $*"; /usr/bin/env; }} >>"{dump}" ;;\nesac\n'
                f'exec "{real}" "$@"\n')
            (shim / name).chmod(0o755)
    return os.pathsep.join([str(shim), *dirs]), dump


def test_the_sweep_puts_no_credential_into_any_environment_or_argv(mm, run, tmp_path):
    """arc42 §7.3: the session's bot token and the operator's token and secret
    reach the helpers on fd 3 and curl on stdin only."""
    path, dump = _shims(tmp_path)
    state = run.state_dir
    state.mkdir(parents=True)
    (state / "gone.env").write_text("MM_REG_BOT_NAME=gone\nMM_BOT_USERNAME=agent-gone\n"
                                    "MM_BOT_TOKEN=bot-token-for-tests\nMM_SESSION_PID=999999\n")
    mm.agent("o" * 26, "agent-orphan", 1000)
    r = run(SWEEP, "--apply", PATH=path, CB_MM_BOT_TOKEN="operator-token", MM_REG_SECRET="op-secret")
    assert "unregistered gone" in r.stderr, r.stderr
    dels = [p for m, p, _ in mm.writes if m == "DELETE"]
    assert "/register/v1/agents/gone" in dels and "/register/v1/agents/orphan" in dels
    text = dump.read_text()
    assert "== bash " in text and "== curl " in text
    for v in ("bot-token-for-tests", "operator-token", "op-secret", "Bearer"):
        assert v not in text, v
