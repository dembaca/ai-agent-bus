"""RT-6.33: an agent attaches a file (ADR-012). The bytes come from inside
the sandbox — the hook API's POST /v1/files, the attach tool's text, or,
since #474, a path the server reads with its own sandbox rights, never its
own state; the server checks the type by its bytes, the name, the channel,
and lets a post carry only its own fresh uploads."""

import asyncio
import json
from pathlib import Path
import os

import httpx
import pytest
from fakes import BOT, WORK, HookClient

from choirbus import attach, hookapi, secret_scan, server
from choirbus.client import MattermostAdapter
from choirbus.model import Channel, NotFound, Refused

GUEST, DM, GROUP, OTHER, PEER, ROOT = "g" * 26, "d" * 26, "x" * 26, "o" * 26, "p" * 26, "r" * 26
GONE = "n" * 26  # a channel id that does not exist, or is none of the bot's
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + bytes(20)
JPEG = b"\xff\xd8\xff\xe0" + bytes(20)
GIF = b"GIF89a" + bytes(10)
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + bytes(10)
PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"
CSV = "a,b\n1,2\n".encode()


class Chat(HookClient):
    """HookClient with a guest channel, a DM with a peer agent, a group and
    a channel the bot is merely in; the DM with an agent by name; a person
    refused there as the adapter refuses one."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.guests = {GUEST}
        self.channel_ids = {"guest-x": GUEST, "elsewhere": OTHER}

    async def get_channel(self, channel_id: str) -> Channel:
        if channel_id == GONE:
            raise NotFound(f"no channel {channel_id}")
        if channel_id == DM:
            return Channel(id=DM, name=f"{BOT}__{PEER}", type="D")
        return Channel(id=channel_id, name="g-room", type="G" if channel_id == GROUP else "O")

    async def direct_channel_with_bot(self, username: str) -> str:
        if username == "dembaca":
            raise ValueError("dembaca is a person: ask people with ask_human")
        return DM

    async def post_channel_id(self, post_id: str) -> str:
        return GUEST if post_id == ROOT else WORK


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    attach._pending.clear()
    monkeypatch.setattr(server, "_inbox", None)
    yield
    attach._pending.clear()


@pytest.fixture
async def api():
    made = []

    async def serve(client):
        async def get():
            return client

        a = hookapi.HookAPI(get)
        await a.start(write_file=False)
        h = httpx.AsyncClient(base_url=a.endpoint, headers={"Authorization": f"Bearer {a.key}"})
        made.append((a, h))
        return a, h

    yield serve
    for a, h in made:
        await h.aclose()
        await a.close()


# --- what may go out (RT-6.33 step 3) ---------------------------------------------

@pytest.mark.parametrize("name,data,kind", [
    ("chart.png", PNG, "png"), ("photo.JPG", JPEG, "jpeg"), ("a.jpeg", JPEG, "jpeg"), ("x.gif", GIF, "gif"),
    ("x.webp", WEBP, "webp"), ("report.pdf", PDF, "pdf"), ("data.csv", CSV, "text"),
    ("notes.md", "# Hä\n".encode(), "text"), ("x.json", b"{}", "text"), ("run.log", b"ok\n", "text"),
    ("c.yaml", b"a: 1\n", "text"), ("t.tsv", b"a\tb\n", "text"), ("r.txt", b"plain", "text")])
def test_allowed_types_by_their_bytes(name, data, kind):
    """RT-6.33 step 3: the allowlist, by magic bytes; text only as UTF-8 without NUL."""
    assert attach.check(name, data) == (name, kind)


@pytest.mark.parametrize("name,data,why", [
    ("chart.png", b"ssh-ed25519 AAAA key", "named .png but its bytes are a text file"),
    ("id_rsa.txt", b"\x00\x01binary", "no allowed type"),
    ("notes.txt", b"\xff\xfe latin-1 \xe4", "no allowed type"),
    ("x.txt", PNG, "its bytes are a png file"),
    ("x.svg", b"<svg onload='x'/>", "SVG is refused"),
    ("app.exe", b"MZ", ".exe is not allowed"),
    ("x.html", b"<html>", ".html is not allowed"),
    ("x.png", b"", "empty"),
    ("noext", b"a", "a name with an extension"),
    (".png", PNG, "a name with an extension"),
    ("../", PNG, "a name with an extension")])
def test_refused_types_names_and_mismatches(name, data, why):
    """RT-6.33 step 3: a key named chart.png is refused; SVG, other types, an
    empty file and a name without extension too."""
    with pytest.raises(attach.NotAllowed, match=why):
        attach.check(name, data)


def test_the_name_is_a_plain_base_name():
    """RT-6.33 step 3: no directory, no control characters, at most NAME_MAX."""
    assert attach.clean_name("../../home/me/.ssh/chart.png") == "chart.png"
    assert attach.clean_name("C:\\Users\\x\\a.csv") == "a.csv"
    assert attach.clean_name("re\x00po\u202ert\n.md") == "report.md"
    long = attach.clean_name("a" * 300 + ".png")
    assert len(long) == attach.NAME_MAX and long.endswith(".png")


def test_over_the_size_cap_is_refused(monkeypatch):
    monkeypatch.setattr(attach, "FILE_MAX", 10)
    with pytest.raises(attach.NotAllowed, match="over"):
        attach.check("a.txt", b"x" * 11)


# --- POST /v1/files (RT-6.33 steps 1, 2, 4) -----------------------------------------

async def test_the_route_needs_the_key_and_uploads_into_the_home(api):
    """RT-6.33 steps 1 and 4, RT-6.17: the session's key; the body is the file,
    uploaded to the home, answered with its id; the id waits for a post."""
    c = Chat()
    c.upload_ids = ["f" * 26]
    a, h = await api(c)
    async with httpx.AsyncClient(base_url=a.endpoint) as anon:
        assert (await anon.post("/v1/files?name=chart.png", content=PNG)).status_code == 401
    assert c.uploads == []
    r = await h.post("/v1/files?name=chart.png", content=PNG)
    assert r.status_code == 200, r.text
    assert r.json() == {"file_id": "f" * 26, "name": "chart.png", "type": "png", "size": len(PNG),
                        "channel": WORK}
    assert c.uploads == [{"channel_id": WORK, "name": "chart.png", "size": len(PNG), "id": "f" * 26}]
    assert "f" * 26 in attach._pending


async def test_a_body_over_the_cap_is_refused_before_it_is_read(api, monkeypatch):
    """RT-6.33 step 1: Content-Length over FILE_MAX: 413 at once, nothing read;
    every other route keeps its 64 KiB."""
    _, h = await api(Chat())
    a = await api(Chat())
    host, port = a[0].endpoint.removeprefix("http://").split(":")
    r, w = await asyncio.open_connection(host, int(port))
    w.write((f"POST /v1/files?name=a.png HTTP/1.1\r\nAuthorization: Bearer {a[0].key}\r\n"
             f"Content-Length: {attach.FILE_MAX + 1}\r\n\r\n").encode())  # and no body at all
    await w.drain()
    head = await asyncio.wait_for(r.read(), 2)  # answered, not waiting for the bytes
    w.close()
    assert head.startswith(b"HTTP/1.1 413") and b"file over 10 MB" in head
    big = await h.post("/v1/post", content=b"x" * (hookapi.MAX_BODY + 1))
    assert big.status_code == 413


@pytest.mark.parametrize("query,cid", [
    ("", WORK), ("&channel=guest-x", GUEST), ("&channel=~guest-x", GUEST), (f"&channel={GUEST}", GUEST),
    (f"&channel={DM}", DM), ("&to=agent-peer", DM), (f"&root={ROOT}", GUEST)])
async def test_the_channels_a_post_goes_to(api, query, cid):
    """RT-6.33 step 2: the home, a guest channel, the lobby, a DM of the bot;
    by name, id, the thread's root or the agent of the DM."""
    c = Chat()
    _, h = await api(c)
    r = await h.post(f"/v1/files?name=data.csv{query}", content=CSV)
    assert r.status_code == 200, r.text
    assert r.json()["channel"] == cid and c.uploads[-1]["channel_id"] == cid


@pytest.mark.parametrize("query,status,why", [
    (f"&channel={GROUP}", 403, "only the home, a guest channel, the lobby or a DM"),
    (f"&channel={OTHER}", 403, "only the home"),
    (f"&channel={GONE}", 403, "not a channel of the bot"),
    ("&channel=elsewhere", 400, "not the home, a guest channel or the lobby"),
    ("&to=dembaca", 400, "is a person"),
    (f"&to=agent-peer&channel={GUEST}", 400, "one of them"),
    ("&root=../x", 400, "invalid"),
    ("", 400, "named .csv but its bytes"),
])
async def test_refused_channels_and_files(api, query, status, why):
    """RT-6.33 steps 2 and 3: another channel, a group, a person's DM; a
    mismatch between name and bytes: nothing uploaded."""
    c = Chat()
    _, h = await api(c)
    body = PNG if not query else CSV
    r = await h.post(f"/v1/files?name=data.csv{query}", content=body)
    assert r.status_code == status and why in r.json()["error"], r.text
    assert c.uploads == []
    assert (await h.post("/v1/files", content=CSV)).status_code == 400  # no name


async def test_mattermosts_refusal_comes_back(api):
    """RT-6.33 step 4: over Mattermost's own MaxFileSize, attachments off: its
    refusal is the answer, nothing remembered."""
    c = Chat()

    async def upload_file(channel_id, name, data):
        raise Refused("Mattermost refused the file (413): file too large", status=413)
    c.upload_file = upload_file
    _, h = await api(c)
    r = await h.post("/v1/files?name=a.png", content=PNG)
    assert r.status_code == 422 and "file too large" in r.json()["error"]
    assert attach._pending == {}


# --- posts carry their own fresh uploads (RT-6.33 steps 4, 5) -------------------------

async def _upload(c, name="chart.png", data=PNG, channel=WORK) -> str:
    return (await attach.upload(c, name, data, channel))["file_id"]


async def test_a_post_carries_its_uploads_once(monkeypatch):
    """RT-6.33 step 5: post_message(files=…) posts them; the same id again is
    refused, nothing posted; an attachment-only post has no text."""
    c = Chat()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    fid = await _upload(c)
    out = json.loads(await server.post_message("", files=[fid]))
    assert out.get("posted") is not False, out
    assert c.posted[-1]["file_ids"] == [fid] and c.posted[-1]["message"] == ""
    assert out["files"] == [{"id": fid}]
    n = len(c.posted)
    again = json.loads(await server.post_message("again", files=[fid]))
    assert again["posted"] is False and "not an upload of this session" in again["refused"]
    assert len(c.posted) == n


async def test_foreign_expired_and_too_many_ids_are_refused(monkeypatch):
    """RT-6.33 step 5: an id this server did not upload (a human's file, another
    agent's), one older than PENDING_SEC, more than POST_MAX: refused, nothing
    posted, the good ids still usable."""
    c = Chat()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    mine = await _upload(c)
    for files, why in (([mine, "h" * 26], "not an upload of this session"),
                       (["../etc"], "not an upload of this session"),
                       ([mine] + [f"{i:0>26}" for i in range(1, 11)], "at most 10")):
        out = json.loads(await server.post_message("x", files=files))
        assert out["posted"] is False and why in out["refused"], out
    assert c.posted == [] and mine in attach._pending
    for _ in range(attach.PENDING_MAX):  # pushed out by newer uploads: the refusal says so
        await _upload(c)
    out = json.loads(await server.post_message("x", files=[mine]))
    assert out["posted"] is False and f"more than {attach.PENDING_MAX} uploads since" in out["refused"]
    mine = await _upload(c)
    now = attach._pending[mine].at
    monkeypatch.setattr(attach.time, "time", lambda: now + attach.PENDING_SEC + 1)
    out = json.loads(await server.post_message("x", files=[mine]))
    assert out["posted"] is False and c.posted == []


async def test_the_file_must_be_in_the_posts_channel(monkeypatch):
    """RT-6.33 step 5: Mattermost attaches only a file of the post's channel:
    one uploaded elsewhere is refused with the channel to upload to."""
    c = Chat()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    fid = await _upload(c)  # into the home
    out = json.loads(await server.reply_in_thread(ROOT, "here", files=[fid]))  # the root is in GUEST
    assert out["posted"] is False and f"upload it again with channel {GUEST}" in out["refused"]
    assert c.posted == [] and fid in attach._pending
    gid = await _upload(c, channel=GUEST)
    out = json.loads(await server.reply_in_thread(ROOT, "here", files=[gid]))
    assert out.get("posted") is not False and c.posted[-1]["file_ids"] == [gid]


async def test_a_refused_post_gives_its_files_back(monkeypatch):
    """RT-6.33 step 5: Mattermost refuses the post: the uploads stay usable."""
    c = Chat()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    fid = await _upload(c)

    async def post(message, **kw):
        raise Refused("Mattermost refused the post (403)", status=403)
    c.post = post
    out = json.loads(await server.post_message("x", files=[fid]))
    assert out["posted"] is False and fid in attach._pending


async def test_the_shell_routes_pass_files(api, monkeypatch):
    """RT-6.33 step 5, RT-6.17: POST /v1/post and /v1/reply take `files`, a
    list of ids; a file alone is a post; another type is a 400."""
    calls = []

    async def as_bot(client, **kw):
        calls.append(kw)
        return {"id": "n"}

    monkeypatch.setattr(hookapi, "_tools", lambda: type("M", (), {
        "post_as_bot": staticmethod(as_bot), "reply_as_bot": staticmethod(as_bot)}))
    _, h = await api(Chat())
    assert (await h.post("/v1/post", json={"message": "", "files": ["f" * 26]})).status_code == 200
    assert calls[-1]["files"] == ["f" * 26] and calls[-1]["message"] == ""
    r = await h.post("/v1/reply", json={"root_id": ROOT, "message": "x", "files": ["f" * 26]})
    assert r.status_code == 200 and calls[-1]["files"] == ["f" * 26]
    for bad in ({"message": "x", "files": "f"}, {"message": "x", "files": [1]},
                {"message": "x", "files": ["f"] * 11}):
        assert (await h.post("/v1/post", json=bad)).status_code == 400
    assert (await h.post("/v1/post", json={"message": "x"})).status_code == 200
    assert "files" not in calls[-1]


# --- the attach tool (RT-6.33 step 6) ------------------------------------------------

async def test_attach_uploads_a_small_text(monkeypatch):
    """RT-6.33 step 6: a text file without a shell, checked as the route checks."""
    c = Chat()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = json.loads(await server.attach_text("data.csv", "a,b\n1,2\n"))
    assert out["name"] == "data.csv" and out["type"] == "text" and out["channel"] == WORK
    assert out["file_id"] in attach._pending
    out = json.loads(await server.attach_text("t.md", "# x", channel="~guest-a"))
    assert out["posted"] is False and 'unknown channel "guest-a"' in out["refused"]
    out = json.loads(await server.attach_text("t.md", "# x", channel=DM))
    assert out["channel"] == DM
    out = json.loads(await server.attach_text("t.md", "# x", to="agent-peer"))  # as --to
    assert out["channel"] == DM
    for kw, why in (({"to": "dembaca"}, "is a person"), ({"to": "agent-peer", "channel": DM}, "one of them"),
                    ({"channel": GONE}, "not a channel of the bot")):
        out = json.loads(await server.attach_text("t.md", "# x", **kw))
        assert out["posted"] is False and why in out["refused"], out
    for name, text, why in (("chart.png", "not a png", "named .png"),
                            ("x.svg", "<svg/>", "SVG is refused"),
                            ("big.txt", "x" * (attach.TEXT_MAX + 1), "over 100 KB")):
        out = json.loads(await server.attach_text(name, text))
        assert out["posted"] is False and why in out["refused"], out
    out = json.loads(await server.attach_text("a.txt", "x", channel=GROUP))
    assert out["posted"] is False and "only the home" in out["refused"]
    assert len(c.uploads) == 3


# --- the adapter (RT-6.33 step 4) ------------------------------------------------------

async def test_the_adapter_uploads_multipart_and_posts_the_ids():
    """RT-6.33 step 4: POST /api/v4/files with channel_id and the file; the
    post names the ids in file_ids."""
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, req.headers.get("content-type", ""), req.content))
        if req.url.path == "/api/v4/files":
            return httpx.Response(201, json={"file_infos": [
                {"id": "f" * 26, "name": "chart.png", "extension": "png", "size": len(PNG)}]})
        if req.url.path == "/api/v4/posts":
            return httpx.Response(201, json={"id": "n" * 26, **json.loads(req.content)})
        return httpx.Response(200, json={})

    c = MattermostAdapter(base_url="https://mm.example", token="t")
    c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    c._me = {"id": BOT, "username": "agent-me"}
    info = await c.upload_file(WORK, "chart.png", PNG)
    assert info.id == "f" * 26 and info.name == "chart.png"
    method, path, ctype, body = seen[0]
    assert (method, path) == ("POST", "/api/v4/files") and ctype.startswith("multipart/form-data")
    assert b'name="channel_id"' in body and WORK.encode() in body and PNG in body
    assert b'filename="chart.png"' in body
    await c.post("see", channel_id=WORK, file_ids=["f" * 26])
    assert json.loads(seen[-1][3])["file_ids"] == ["f" * 26]


async def test_a_bot_less_session_refuses_attach_to_a_dm(monkeypatch):
    """RT-6.33 step 2, plan B gate 3: a DM is Mattermost's, so a session without a bot
    refuses `attach(to=…)` as the hook API refuses `?to=` (403), with no Mattermost call."""
    from choirbus import nobot

    c = Chat()
    c.token = None

    async def no_dm(username: str) -> str:
        raise AssertionError("no Mattermost call without a bot")

    monkeypatch.setattr(c, "direct_channel_with_bot", no_dm)
    monkeypatch.setattr(server, "_get_client", lambda: c)
    nobot.reset()
    nobot.hold(c)
    try:
        out = json.loads(await server.attach_text(name="note.txt", text="hi", to="peer-bot"))
    finally:
        nobot.reset()
    assert out["refused"] == f"to: {hookapi.NEEDS_BOT}"


# --- the path (RT-6.33, #474: the server reads a path inside its own sandbox) -------------

async def _held(session: str, tmp_path: Path, monkeypatch) -> "object":
    """The outbox held for `session` below `tmp_path` as the workspace, fresh
    for each test (the module holds one per server start)."""
    from choirbus import outbox

    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path))
    outbox._held = None
    return outbox, outbox.hold(session)



def _sibling_of(session: str, suffix: str) -> str:
    """The exact outbox directory name of `session` (M4): <12 hex of the
    key's hash>.<8 hex>."""
    import hashlib

    key = hashlib.sha256(session.lower().encode()).hexdigest()[:12]
    return f"{key}.{suffix}"

def _git_untracked(ws: Path) -> list[str]:
    import subprocess

    r = subprocess.run(["git", "-C", str(ws), "status", "--porcelain", "--untracked-files=all"],
                       capture_output=True, text=True, check=True, timeout=60)
    return [line for line in r.stdout.splitlines() if line]


async def test_the_outbox_s_parent_brings_its_own_ignore(tmp_path, monkeypatch):
    """#648: the outbox is `.choirbus-outbox/` (no `mm` after the rename) and its parent gets an
    ignore file of its own holding `*`, so neither a copied file nor a stale sibling's leftover
    shows as untracked; the workspace's own `.gitignore` is never written."""
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=60)
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    root = tmp_path / ".choirbus-outbox"
    assert box.path.parent == root
    assert (root / ".gitignore").read_bytes() == outbox._MARKER + b"*\n"
    assert os.stat(root / ".gitignore").st_mode & 0o777 == 0o600
    (box.path / "chart.png").write_bytes(PNG)
    leftover = root / "not-a-session-dir"
    leftover.mkdir()
    (leftover / "left.txt").write_text("x")
    assert _git_untracked(tmp_path) == []
    assert not (tmp_path / ".gitignore").exists()


async def test_a_parent_ignore_that_is_there_is_left_as_it_is(tmp_path, monkeypatch):
    """#648: the parent's ignore file is made only where none is (O_EXCL), never rewritten or
    followed: a link there stays a link and its target is untouched; the outbox works."""
    root = tmp_path / ".choirbus-outbox"
    root.mkdir(mode=0o700)
    target = tmp_path / "elsewhere.txt"
    target.write_text("mine\n")
    (root / ".gitignore").symlink_to(target)
    _, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    assert (root / ".gitignore").is_symlink() and target.read_text() == "mine\n"
    assert box.path.is_dir()


async def test_a_workspace_that_ignores_the_outbox_itself_still_works(tmp_path, monkeypatch):
    """#648 (the crown's point): a workspace whose own `.gitignore` already names the outbox
    keeps it unchanged, and attaching from the outbox works as before."""
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=60)
    (tmp_path / ".gitignore").write_text(".choirbus-outbox/\n")
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    (box.path / "chart.png").write_bytes(PNG)
    fd = outbox.open_file(box, "chart.png")
    os.close(fd)
    assert (tmp_path / ".gitignore").read_text() == ".choirbus-outbox/\n"
    assert _git_untracked(tmp_path) == ["?? .gitignore"]


async def test_an_old_mm_outbox_is_left_alone(tmp_path, monkeypatch):
    """#648: an outbox of before 0.113.0 (`.mm-outbox/`) is never read, swept or adopted: the
    server makes `.choirbus-outbox/` beside it, and the old files stay for the person to delete."""
    old = tmp_path / ".mm-outbox" / _sibling_of("kohry2", "deadbeef")
    old.mkdir(parents=True, mode=0o700)
    (old / "old.png").write_bytes(PNG)
    os.utime(old, (1, 1))
    _, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    assert box.path.parent == tmp_path / ".choirbus-outbox"
    assert (old / "old.png").read_bytes() == PNG


async def test_the_outbox_is_made_fresh_and_never_adopted(tmp_path, monkeypatch):
    """#508's plan read, 1: a fresh `<session>.<random>` per server start,
    0700, empty, with the marker ignore file that keeps every copied file
    out of a git add -A; a planted directory of the same name — marker
    forged, files inside — is never adopted: it is emptied as a stale
    sibling, never read."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    assert box.path.parent == tmp_path / ".choirbus-outbox"
    name = box.path.name
    assert name == _sibling_of("kohry2", name.split(".")[1])  # <hash12>.<8 hex>
    st = os.stat(box.path)
    assert st.st_mode & 0o777 == 0o700
    assert os.listdir(box.path) == [".gitignore"]
    ign = (box.path / ".gitignore").read_bytes()
    assert ign.startswith(outbox._MARKER) and b"\n*\n" in ign
    # what the shell copies there is kept out of git: the ignore file holds *
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=60)
    (box.path / "chart.png").write_bytes(PNG)
    r = subprocess.run(["git", "-C", str(tmp_path), "check-ignore", "-q",
                        str(box.path / "chart.png")], timeout=60)
    assert r.returncode == 0, "the outbox's file is not ignored by git"
    os.unlink(box.path / "chart.png")
    # a planted sibling of the same session with a forged marker: not adopted
    planted = tmp_path / ".choirbus-outbox" / _sibling_of("kohry2", "aaaa1111")
    planted.mkdir()
    (planted / ".gitignore").write_bytes(outbox._MARKER + outbox._IGNORE)
    (planted / "key.txt").write_text("secret = hunter2\n")
    os.utime(planted, (0, 0))  # older than FRESH_SEC: the sweep may take it
    outbox._held = None  # a new server start
    box2 = outbox.hold("kohry2")
    assert box2.path != planted and box2.path != box.path
    assert not planted.exists()  # emptied as a stale sibling, never read
    # a prefix of another session's name never sweeps it (M4)
    other = tmp_path / ".choirbus-outbox" / _sibling_of("kohry2x", "aaaa1111")
    other.mkdir()
    os.utime(other, (0, 0))
    (other / "x.txt").write_text("x")
    outbox._held = None
    outbox.hold("kohry2")
    assert (other / "x.txt").exists()  # kohry2x is not kohry2


async def test_a_planted_mm_outbox_link_is_refused(tmp_path, monkeypatch):
    """#508's plan read, 1: a `.choirbus-outbox` that is a symlink is refused, never
    followed — `path` is off, the session goes on."""
    from choirbus import outbox

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "id_ed25519").write_text("a key\n")
    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path / "work"))
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / ".choirbus-outbox").symlink_to(outside)
    outbox._held = None
    with pytest.raises(outbox.NotAllowed, match="no plain directory"):
        outbox.hold("kohry2")
    with pytest.raises(attach.NotAllowed):
        await attach.read_file("kohry2", "id_ed25519")


async def test_the_outbox_takes_a_plain_name_only(tmp_path, monkeypatch):
    """#508's plan read, 5: `path` is a plain file name in the outbox — a
    directory part, a parent or a dot-name (the marker is the server's) is
    refused, the outbox named so the shell knows where to copy."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    for bad in ("/etc/passwd", "../x.png", "..", ".", ".gitignore", "sub/x.png"):
        with pytest.raises(attach.NotAllowed):
            await attach.read_file("kohry2", bad)
    assert os.listdir(box.path) == [".gitignore"]  # nothing was unlinked


async def test_read_file_takes_a_regular_file_and_refuses_the_rest(tmp_path, monkeypatch):
    """A regular file reads; a fifo, a symlink, a directory and a subdirectory
    are refused, and nothing lingers after the refusal."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    import shutil

    (box.path / "note.txt").write_text("hello")
    name, data, where = await attach.read_file("kohry2", "note.txt")
    assert (name, data) == ("note.txt", b"hello") and Path(where) == box.path
    assert os.listdir(box.path) == [".gitignore"]  # removed after the read
    os.mkfifo(box.path / "pipe")
    with pytest.raises(attach.NotAllowed, match="no regular file"):
        await attach.read_file("kohry2", "pipe")
    assert os.listdir(box.path) == [".gitignore"]  # M3: removed after the refusal
    (box.path / "elsewhere").mkdir()
    (box.path / "elsewhere" / "x.txt").write_text("hi")
    with pytest.raises(attach.NotAllowed):
        await attach.read_file("kohry2", "elsewhere")
    target = tmp_path / "target.txt"
    target.write_text("outside")
    (box.path / "link.txt").symlink_to(target)
    with pytest.raises(attach.NotAllowed):
        await attach.read_file("kohry2", "link.txt")
    assert "link.txt" not in os.listdir(box.path)  # M3: removed after the refusal
    shutil.rmtree(box.path / "elsewhere")


async def test_a_file_with_other_names_is_refused(tmp_path, monkeypatch):
    """#508's plan read, 3: `st_nlink == 1` on the opened file — a hardlink of
    the workspace into the outbox is a hurdle the agent can clear, but not
    one the server reads past."""
    await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    from choirbus import outbox

    box = outbox.hold("kohry2")
    src = tmp_path / "src.txt"
    src.write_text("two names")
    os.link(src, box.path / "linked.txt")
    with pytest.raises(attach.NotAllowed, match="other names"):
        await attach.read_file("kohry2", "linked.txt")


async def test_the_bus_own_state_never_leaves_through_the_outbox(tmp_path, monkeypatch):
    """The identity deny list as the backstop (#508's rounds, best effort):
    a hardlink of a state file copied into the outbox is refused by its
    device and inode, never by its path alone."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    from choirbus import outbox

    state = tmp_path / "state" / "choirbus" / "login" / "overflow"
    state.mkdir(parents=True)
    seed = state / "overflow-key"
    seed.write_text("k")
    box = outbox.hold("kohry2")
    hard = box.path / "key.txt"
    os.link(seed, hard)
    with pytest.raises(attach.NotAllowed, match="bus's own state"):
        await attach.read_file("kohry2", "key.txt")


async def test_the_identity_check_covers_subdirs_of_the_denied(tmp_path, monkeypatch):
    """#508's second read, 7, kept: a hardlink of a file inside a
    subdirectory of a denied dir is refused, not only a top-level entry."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    state = tmp_path / "state" / "choirbus" / "login" / "overflow"
    state.mkdir(parents=True)
    seed = state / "overflow-key"
    seed.write_text("k")
    await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    from choirbus import outbox

    box = outbox.hold("kohry2")
    hard = box.path / "key.txt"
    os.link(seed, hard)
    with pytest.raises(attach.NotAllowed, match="bus's own state"):
        await attach.read_file("kohry2", "key.txt")


async def test_a_too_broad_workspace_refuses_path(tmp_path, monkeypatch):
    """#508's second read, 1, kept: a workspace of / or the home directory is
    no workspace — the outbox would sit where everything is."""
    from choirbus import outbox

    outbox._held = None
    monkeypatch.setenv("CB_WORKSPACE", "/")
    with pytest.raises(attach.NotAllowed, match="no workspace"):
        await attach.read_file("kohry2", "x.png")
    outbox._held = None
    monkeypatch.setenv("CB_WORKSPACE", str(Path.home()))
    with pytest.raises(attach.NotAllowed, match="no workspace"):
        await attach.read_file("kohry2", "x.png")


async def test_the_outbox_bounds_stop_the_read(tmp_path, monkeypatch):
    """#508's plan read, 6: while the outbox holds more than 10 files or
    50 MiB, nothing is attached from it."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    for i in range(11):
        (box.path / f"f{i}.txt").write_text("x")
    with pytest.raises(attach.NotAllowed, match="11 files"):
        await attach.read_file("kohry2", "f0.txt")
    for i in range(11):
        (box.path / f"f{i}.txt").unlink(missing_ok=True)
    (box.path / "big.txt").write_bytes(b"x" * (attach.FILE_MAX + 1))
    with pytest.raises(attach.NotAllowed, match="MB"):
        await attach.read_file("kohry2", "big.txt")


async def test_git_clean_costs_a_fresh_outbox(tmp_path, monkeypatch):
    """#508's plan read, 7: `git clean -fdx` removes the directory; the held
    descriptor sees it (st_nlink 0) and the next read makes a fresh one."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    import shutil

    (box.path / "note.txt").write_text("hello")
    shutil.rmtree(box.path)

    box2 = outbox.hold("kohry2")  # the fresh one the next read uses
    assert box2.path != box.path
    (box2.path / "note.txt").write_text("hello")  # the shell copies again
    name, data, where = await attach.read_file("kohry2", "note.txt")
    assert Path(where) == box2.path and data == b"hello"


async def test_stale_siblings_of_the_session_are_emptied(tmp_path, monkeypatch):
    """#508's plan read, 1: the previous run's directory of the same session
    loses its plain files and is removed at the next start; two sessions in
    one workspace never touch each other's."""
    from choirbus import outbox

    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path))
    stale = tmp_path / ".choirbus-outbox" / _sibling_of("kohry2", "deadbeef")
    stale.mkdir(parents=True)
    (stale / "old.txt").write_text("old")
    os.utime(stale, (0, 0))
    other = tmp_path / ".choirbus-outbox" / _sibling_of("another", "ffffaaaa")
    other.mkdir()
    (other / "keep.txt").write_text("keep")
    outbox._held = None
    box = outbox.hold("kohry2")
    assert not stale.exists()
    assert (other / "keep.txt").exists()  # another session's stays
    assert box.path.name == _sibling_of("kohry2", box.path.name.split(".")[1])


async def test_read_file_refuses_a_text_file_that_holds_a_credential(tmp_path, monkeypatch):
    """The scan stays (#508's rounds, 3): a text file with a credential is
    refused by line number; nothing lingers."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    f = box.path / "c.txt"
    f.write_text("hello\ntoken = ghp_" + "x" * 36 + "\n")
    with pytest.raises(attach.NotAllowed, match="line 2"):
        await attach.read_file("kohry2", "c.txt")
    assert os.listdir(box.path) == [".gitignore"]


async def test_the_scan_takes_bare_credentials_and_passes_prose(tmp_path, monkeypatch):
    """#508's second read, 3, kept: a bare JWT, an AWS key id, a GitHub token
    are refused; prose that only names a concept passes."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    for i, content in enumerate((
        "hello\neyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJ\n",
        "key = AKIAIOSFODNN7EXAMPLE\n",
        "token ghp_" + "x" * 36 + "\n",
    )):
        (box.path / f"a{i}.txt").write_text(content)
        with pytest.raises(attach.NotAllowed):
            await attach.read_file("kohry2", f"a{i}.txt")
    (box.path / "p.txt").write_text("the design of the page uses a token bucket\n")
    assert (await attach.read_file("kohry2", "p.txt"))[1].startswith(b"the design")


async def test_the_scan_is_bounded_in_time_on_a_huge_line(tmp_path, monkeypatch):
    """#508's third read, 2, kept: a line over SCAN_LINE_MAX bytes is refused
    as unscannable, never passed, and the scan stays linear."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    import time as _time

    (box.path / "big.txt").write_text("ok\n" + "x" * (secret_scan.MAX_LINE + 100) + "\n")
    t0 = _time.monotonic()
    with pytest.raises(attach.NotAllowed, match="line 2"):
        await attach.read_file("kohry2", "big.txt")
    assert _time.monotonic() - t0 < 5


async def test_the_scan_takes_json_keys_and_more_and_passes_prose(tmp_path, monkeypatch):
    """#508's third read, 3, kept: JSON keys, a PGP block, an NKey seed,
    github_pat_, sk-, a bearer, a .netrc line — and no false positives."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    cases = [
        ('{"password": "hunter2"}\n', 1),
        ('"client_secret": "shh"\n', 1),
        ("-----BEGIN PGP PRIVATE KEY BLOCK-----\n", 1),
        ("SU" + "A" * 54 + "\n", 1),
        ("github_pat_" + "x" * 30 + "\n", 1),
        ("sk-" + "x" * 24 + "\n", 1),
        ("Authorization: Bearer abc123def456ghi789\n", 1),
        ("machine example.com\npassword hunter2\n", 2),
    ]
    for i, (content, line) in enumerate(cases):
        (box.path / f"c{i}.txt").write_text(content)
        with pytest.raises(attach.NotAllowed, match=f"line {line}"):
            await attach.read_file("kohry2", f"c{i}.txt")
    for i, content in enumerate(("auth: none\n", "cookie: chocolate chip\n")):
        (box.path / f"p{i}.txt").write_text(content)
        assert (await attach.read_file("kohry2", f"p{i}.txt"))[1].startswith(
            content[:4].encode())


async def test_attach_takes_a_path_and_only_one_of_text_and_path(monkeypatch, tmp_path):
    """#474: the tool uploads a binary by a plain name in the outbox, its name
    the file's unless the agent names one; text or path, one of them; the
    answer names the outbox."""
    from choirbus import outbox

    c = Chat()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path))
    outbox._held = None
    box = outbox.hold("kohry2")
    (box.path / "chart.png").write_bytes(PNG)
    out = json.loads(await server.attach_text("", path="chart.png"))
    assert out["name"] == "chart.png" and out["type"] == "png" and out["channel"] == WORK
    assert out["file_id"] in attach._pending
    assert out["outbox"] == str(box.path) and out["size"] == len(PNG)
    assert c.uploads[-1] == {"channel_id": WORK, "name": "chart.png",
                             "size": len(PNG), "id": out["file_id"]}
    (box.path / "again.png").write_bytes(PNG)
    out = json.loads(await server.attach_text("renamed.png", path="again.png"))
    assert out["name"] == "renamed.png"
    for kw, why in (({"text": "x", "path": "again.png"}, "one of them"),
                    ({"text": "", "path": ""}, "one of them"),
                    ({"path": "missing.png"}, "is not in the outbox")):
        out = json.loads(await server.attach_text("t.md", **kw))
        assert out["posted"] is False and why in out["refused"], out
    assert len(c.uploads) == 2


async def test_the_scans_known_misses_are_caught(tmp_path, monkeypatch):
    """fcae45's point 1 of the outbox read: SECRET_KEY=, sk-ant-…, a JSON
    "refresh_token", an upper-case HTTPS://user:pw@ and an inline .netrc are
    each refused — the scan is the only guard on content, no known miss stays."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    cases = [
        ("SECRET_KEY=hunter2\n", 1),
        ("sk-ant-api03-" + "a" * 30 + "-x\n", 1),
        ('{"refresh_token": "abc"}\n', 1),
        ("go to HTTPS://bob:hunter2@example.com/x\n", 1),
        ("machine example.com login bob password hunter2\n", 1),
    ]
    for i, (content, line) in enumerate(cases):
        (box.path / f"m{i}.txt").write_text(content)
        with pytest.raises(attach.NotAllowed, match=f"line {line}"):
            await attach.read_file("kohry2", f"m{i}.txt")


async def test_bus_info_names_and_makes_the_outbox(monkeypatch, tmp_path):
    """fcae45's point 3, as the crown chose it: `bus_info` names the outbox
    and makes it on demand, so the agent learns where to copy before the
    first attach — a first use from nothing."""
    from choirbus import outbox

    c = Chat()
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path))
    outbox._held = None
    out = json.loads(await server.bus_info())
    named = out["outbox"]
    assert named.startswith(str(tmp_path / ".choirbus-outbox")) and os.path.isdir(named)
    assert os.stat(named).st_mode & 0o777 == 0o700  # made, not merely named


async def test_a_live_sibling_of_the_same_session_is_left_alone(tmp_path, monkeypatch):
    """fcae45's point 4: two servers of one session name — a stale sibling
    whose ignore file is flocked (a live server holds it) is never emptied;
    one without the lock goes as before."""
    import fcntl as _fcntl

    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path))
    from choirbus import outbox

    live = tmp_path / ".choirbus-outbox" / _sibling_of("kohry2", "11ee00aa")
    live.mkdir(parents=True)
    ign = os.open(str(live / ".gitignore"), os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(ign, outbox._MARKER + outbox._IGNORE)
    _fcntl.flock(ign, _fcntl.LOCK_EX | _fcntl.LOCK_NB)  # the other server holds it
    os.utime(live, (0, 0))  # idle far beyond FRESH_SEC: the lock alone protects it
    dead = tmp_path / ".choirbus-outbox" / _sibling_of("kohry2", "dead00bb")
    dead.mkdir()
    os.write(os.open(str(dead / ".gitignore"), os.O_WRONLY | os.O_CREAT, 0o600),
             outbox._MARKER + outbox._IGNORE)
    (dead / "old.txt").write_text("old")
    os.utime(dead, (0, 0))
    outbox._held = None
    outbox.hold("kohry2")
    assert (live / ".gitignore").exists()  # a live server's stays, however idle
    assert not dead.exists()  # a dead one's goes
    _fcntl.flock(ign, _fcntl.LOCK_UN)
    os.close(ign)


async def test_a_short_read_still_attaches_the_whole_file(tmp_path, monkeypatch):
    """fcae45's point 5: one os.read may come back short — the read loops
    until the end or the limit and the attached bytes are the whole file."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    (box.path / "all.txt").write_text("the whole file, in one piece")
    real_read = os.read
    reads = {"n": 0}

    def short(fd, n):
        reads["n"] += 1
        return real_read(fd, 1)  # a byte at a time, as a slow pipe would
    monkeypatch.setattr(os, "read", short)
    name, data, _ = await attach.read_file("kohry2", "all.txt")
    assert data == b"the whole file, in one piece" and reads["n"] > 1


def test_the_made_directory_is_ours_and_empty_and_plain(tmp_path, monkeypatch):
    """L5 of the boundary read: a directory that is not 0700, not this uid's
    or not empty is not the server's — each guard proven alone (dropping one
    passes without this test)."""
    from choirbus import outbox

    d = tmp_path / "d"
    d.mkdir()
    os.chmod(d, 0o700)  # the server's own form; a plain mkdir is 0755
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert outbox._plain_empty(fd)  # the honest case
        os.chmod(d, 0o770)
        assert not outbox._plain_empty(fd)  # group bits: not plain
        os.chmod(d, 0o700)
        (d / "x").write_text("not empty")
        assert not outbox._plain_empty(fd)
        (d / "x").unlink()
        monkeypatch.setattr(os, "geteuid", lambda: -1)
        assert not outbox._plain_empty(fd)  # another uid's: never adopted
    finally:
        os.close(fd)


async def test_a_nul_in_the_name_is_refused_not_raised(tmp_path, monkeypatch):
    """L2: a NUL in the name never reaches the kernel — a raw ValueError is
    not an answer the agent can read."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    with pytest.raises(attach.NotAllowed, match="no plain file name"):
        await attach.read_file("kohry2", "bad\x00name")


async def test_a_recreated_outbox_path_gets_a_fresh_one(tmp_path, monkeypatch):
    """L3: on APFS a removed-then-recreated path can hold a live descriptor;
    the held directory is compared with its path's identity — a recreated
    path means a fresh outbox, never the old descriptor's files."""
    from choirbus import outbox

    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path))
    outbox._held = None
    box = outbox.hold("kohry2")
    (box.path / "note.txt").write_text("hello")
    import shutil

    shutil.rmtree(box.path)
    (tmp_path / ".choirbus-outbox" / box.path.name).mkdir()  # the name back, another dir
    (tmp_path / ".choirbus-outbox" / box.path.name / "planted.txt").write_text("planted")
    # note.txt is gone with the old directory: the read fails closed, the
    # refusal names the outbox — and the next hold is a fresh directory,
    # never the old descriptor reading a path that is not its own
    with pytest.raises(attach.NotAllowed, match="is not in the outbox"):
        await attach.read_file("kohry2", "note.txt")
    fresh = outbox.hold("kohry2")
    assert fresh.path != box.path
    assert (tmp_path / ".choirbus-outbox" / box.path.name / "planted.txt").exists()


async def test_the_bounds_stop_at_the_limit(tmp_path, monkeypatch):
    """L4: a huge outbox costs no full walk — the count stops at the limit
    and the refusal names it."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    for i in range(11):
        (box.path / f"f{i}.txt").write_text("x")
    fd = os.open(box.path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        files, _ = outbox.bounds(fd)
        assert files == 11  # listed only to the limit
    finally:
        os.close(fd)
    for i in range(11):
        (box.path / f"f{i}.txt").unlink(missing_ok=True)


async def test_the_slack_key_needs_its_boundary_and_prose_passes(tmp_path, monkeypatch):
    """fcae45's delta read: without a left boundary the sk- pattern refuses
    ordinary prose (a slug, a file name) that merely follows a word ending
    in "sk" — a Markdown report is exactly what gets attached. The three
    pass, and a real key is caught alone and after key=."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    for i, content in enumerate((
        "see the task-management-and-planning-notes page\n",
        "a risk-based-authentication-model\n",
        "ask-human-question-flow-diagram.png\n",
    )):
        (box.path / f"p{i}.txt").write_text(content)
        assert (await attach.read_file("kohry2", f"p{i}.txt"))[1].startswith(content[:3].encode())
    for i, content in enumerate((
        "sk-ant-api03-" + "a" * 30 + "-x\n",
        "key = sk-" + "a" * 24 + "\n",
    )):
        (box.path / f"k{i}.txt").write_text(content)
        with pytest.raises(attach.NotAllowed):
            await attach.read_file("kohry2", f"k{i}.txt")


async def test_the_scan_is_linear_on_ten_mebibytes_of_lines(tmp_path, monkeypatch):
    """The crown's delta read, 1: the case-insensitive scheme match was
    quadratic — 85 s for 10 MiB of 4 KiB plain lines; anchored on `://` with
    a bounded run, and the JWT with a left boundary, the same text costs
    a second."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    import time as _time

    line = "a" * 4000 + "\n"  # just under the 4 KiB scan bound
    (box.path / "big.txt").write_text(line * 2500)  # 10 MiB of plain lines
    t0 = _time.monotonic()
    name, data, _ = await attach.read_file("kohry2", "big.txt")
    took = _time.monotonic() - t0
    assert len(data) == len(line) * 2500
    assert took < 15, f"the scan took {took:.1f}s for 10 MiB of plain lines"


async def test_the_sweep_pins_each_guard(tmp_path, monkeypatch):
    """The crown's delta read, 4: the sweep's uid check, the exact sibling
    form and the server's own lock each survive a mutation — one test
    each."""
    import fcntl as _fcntl

    monkeypatch.setenv("CB_WORKSPACE", str(tmp_path))
    from choirbus import outbox

    key = __import__("hashlib").sha256(b"kohry2").hexdigest()[:12]
    # the exact form: anything else stays, however old — the sweep takes
    # only <key>.<8 hex>
    for bad in (f"{key}aaaa1111x", f"{key}aaaa1111.extra", f"{key}xaaaa111", "other.1111aaaa"):
        d = tmp_path / ".choirbus-outbox" / bad
        d.mkdir(parents=True)
        (d / "keep.txt").write_text("keep")
        os.utime(d, (0, 0))
    outbox._held = None
    box = outbox.hold("kohry2")
    for bad in (f"{key}aaaa1111x", f"{key}aaaa1111.extra", f"{key}xaaaa111", "other.1111aaaa"):
        assert (tmp_path / ".choirbus-outbox" / bad / "keep.txt").exists(), bad
    # the server's own lock: the held box's marker is flocked by this server
    ign = os.open(str(box.path / ".gitignore"), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        _fcntl.flock(ign, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        raise AssertionError("the held box's marker is not flocked")
    except OSError:
        pass
    finally:
        os.close(ign)
    # the uid guard (mutation: the st_uid check dropped would sweep every
    # sibling): from the eyes of another uid nothing of ours is swept
    honest = tmp_path / ".choirbus-outbox" / _sibling_of("kohry2", "2222bbbb")
    honest.mkdir()
    (honest / "keep.txt").write_text("keep")
    os.utime(honest, (0, 0))
    monkeypatch.setattr(os, "geteuid", lambda: -1)
    rootfd = os.open(tmp_path / ".choirbus-outbox", os.O_RDONLY | os.O_DIRECTORY)
    try:
        outbox._stale(rootfd, key, box.path.name)
    finally:
        os.close(rootfd)
    assert (honest / "keep.txt").exists()  # another uid's: not ours to empty


async def test_the_early_stop_counts_only_to_the_limit(tmp_path, monkeypatch):
    """The crown's delta read, 4: the bounds walk stops at FILES_MAX + 1
    files — a mutation back to the full walk returns the whole count."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    for i in range(20):
        (box.path / f"f{i}.txt").write_text("x")
    fd = os.open(box.path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        files, _ = outbox.bounds(fd)
        assert files == outbox.FILES_MAX + 1  # stopped, not the whole 20
    finally:
        os.close(fd)


async def test_a_lone_surrogate_in_the_name_is_refused(tmp_path, monkeypatch):
    """The delta read's lows: a lone surrogate reaches no kernel call as a
    raw error — it is no plain name."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    with pytest.raises(attach.NotAllowed, match="no plain file name"):
        await attach.read_file("kohry2", "bad\udc80name")


async def test_plain_sentences_beginning_with_the_netrc_words_pass(tmp_path, monkeypatch):
    """fcae45's read of the crown's delta: a line beginning with
    password/login/default is no credential — a .netrc line on its own is
    exactly two tokens; the three sentences pass, the real lines stay caught."""
    outbox, box = await _held("kohry2", tmp_path, monkeypatch)  # type: ignore[attr-defined]
    for i, content in enumerate((
        "Default timeout is 30 seconds.\n",
        "Login page shows the roster after the redirect.\n",
        "Password rotation is done by the operator.\n",
    )):
        (box.path / f"s{i}.txt").write_text(content)
        assert (await attach.read_file("kohry2", f"s{i}.txt"))[1].startswith(content[:3].encode())
    for i, content in enumerate((
        "login alice\n",
        "password s3cret\n",
        "machine example.com login bob password hunter2\n",
        "default login anonymous password x\n",
    )):
        (box.path / f"n{i}.txt").write_text(content)
        with pytest.raises(attach.NotAllowed):
            await attach.read_file("kohry2", f"n{i}.txt")
