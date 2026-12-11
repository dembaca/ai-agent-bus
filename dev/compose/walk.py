"""A throwaway host for smoke row 13 (#634): the join path of 0.114.0 (RT-6.51), walked in
the `walker` container of the quick start profile (compose.quickstart.yml).

`choirbus join` writes the join file into the home the user database names, never $HOME.
On the machine that runs the row that would be the person's own ~/.config/choirbus, and
under corral the command refuses to run at all. So the walk runs here, as the container's
own user, in a home that is a volume the row makes anew.

    walk.py join <url> [--fingerprint <fp>] [--confirm <answer>]
        runs `choirbus join` on a pseudo-terminal (its yes is read from /dev/tty only). The
        command logs in itself (ADR-028's amendment of 2026-12-11): once it shows the login's
        link and code, this prints `LOGIN <link> <code>` at once, so the smoke script answers
        that login from the machine (approve.py) as the person it names; then it answers the
        yes and prints one JSON line: the exit code, what it showed, the join file, its mode
        and its directory's, and whether the mark lies there. With WALK_TXT set, the join's
        own TXT lookup asks the same DNS stub as `serve`.
    walk.py serve
        the MCP server over stdio (`python3 -m choirbus`), as a host's harness starts it.
        In the loopback namespace localhost:4222 is not NATS: a forwarder on it passes the
        bytes on to nats:4222, so the served NATS address names NATS here as on the machine
        (the TLS stays end to end). With WALK_TXT set, a DNS stub on 127.0.0.1:5353 answers
        `_choirbus.localhost` with that TXT value and the server's resolver asks it, as the
        operator's zone would answer (RT-6.48 step 18); without it the lookup is the real one.

Runs on the walker image's Python (walker.Dockerfile: the choirbus package from mcp/uv.lock). Nothing
here is read by a host or a service.
"""
from __future__ import annotations

import argparse
import json
import os
import pty
import re
import select
import socket
import sys
import threading
import time
from pathlib import Path

NATS = ("nats", 4222)
# the served NATS address's port on the machine (DEV_PORT_NATS, compose.quickstart.yml)
LOCAL_NATS_PORT = int(os.environ.get("WALK_NATS_PORT", "4222"))
TXT_NAME = "_choirbus.localhost."
DNS_PORT = 5353


# --- join ---------------------------------------------------------------------

def _read_until(fd: int, buf: bytearray, want: bytes, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while want not in buf:
        left = end - time.monotonic()
        if left <= 0:
            return False
        ready, _, _ = select.select([fd], [], [], left)
        if not ready:
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:  # the child closed the terminal
            return want in buf
        if not chunk:
            return want in buf
        buf += chunk
    return True


def _mode(path: Path) -> str | None:
    try:
        return oct(path.lstat().st_mode & 0o777)
    except OSError:
        return None


_LOGIN = re.compile(rb"open (https://\S+)\s.*?type the code ([A-Za-z0-9-]+)\.", re.S)


def join(url: str, fingerprint: str, confirm: str) -> dict:
    argv = ["join", url] + (["--fingerprint", fingerprint] if fingerprint else [])
    txt = os.environ.pop("WALK_TXT", "")
    pid, fd = pty.fork()
    if pid == 0:  # the child: a session of its own with the pty as its terminal
        if txt:
            stub = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            stub.bind(("127.0.0.1", DNS_PORT))
            threading.Thread(target=_dns, args=(stub, txt), daemon=True).start()
            _ask_stub()
        sys.argv = ["choirbus", *argv]
        from choirbus.joincmd import main
        os._exit(main())
    buf = bytearray()
    shown = _read_until(fd, buf, b"type the code ", 30) and _read_until(fd, buf, b"min.", 5)
    m = _LOGIN.search(bytes(buf)) if shown else None
    if m:
        print(f"LOGIN {m.group(1).decode()} {m.group(2).decode()}", flush=True)
    asked_yes = bool(m) and _read_until(fd, buf, b"Type yes: ", 150)
    if asked_yes:
        os.write(fd, confirm.encode() + b"\n")
    _read_until(fd, buf, b"\x00never", 15)  # to the end of its output
    _, status = os.waitpid(pid, 0)
    from choirbus import joinfile
    path = joinfile.file_path()
    content = None
    try:
        content = json.loads(path.read_text())
    except (OSError, ValueError):
        pass
    return {"rc": os.waitstatus_to_exitcode(status), "login": bool(m), "asked_yes": asked_yes,
            "shown": buf.decode("utf-8", "replace")[-3000:], "file": content, "path": str(path),
            "file_mode": _mode(path), "dir_mode": _mode(path.parent),
            "mark": joinfile.mark_path().exists()}


# --- serve --------------------------------------------------------------------

def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s, how in ((dst, socket.SHUT_WR), (src, socket.SHUT_RD)):
            try:
                s.shutdown(how)
            except OSError:
                pass


def _forward(server: socket.socket) -> None:
    while True:
        client, _ = server.accept()
        try:
            upstream = socket.create_connection(NATS, timeout=10)
            upstream.settimeout(None)
        except OSError as exc:
            print(f"walk: nats:4222 not reached ({exc})", file=sys.stderr)
            client.close()
            continue
        for a, b in ((client, upstream), (upstream, client)):
            threading.Thread(target=_pipe, args=(a, b), daemon=True).start()


def _dns(server: socket.socket, txt: str) -> None:
    import dns.message
    import dns.name
    import dns.rcode
    import dns.rdataclass
    import dns.rdatatype
    import dns.rrset
    name = dns.name.from_text(TXT_NAME)
    while True:
        data, peer = server.recvfrom(4096)
        try:
            query = dns.message.from_wire(data)
        except Exception:  # noqa: BLE001 - not a query: no answer
            continue
        answer = dns.message.make_response(query)
        q = query.question[0] if query.question else None
        if q is not None and q.name == name and q.rdtype == dns.rdatatype.TXT:
            answer.answer.append(dns.rrset.from_text(name, 60, dns.rdataclass.IN, dns.rdatatype.TXT,
                                                     json.dumps(txt)))
        else:
            answer.set_rcode(dns.rcode.NXDOMAIN)
        server.sendto(answer.to_wire(), peer)


def _ask_stub() -> None:
    """Every resolver the server makes asks the stub instead of /etc/resolv.conf's: the
    container's resolv.conf is the loopback proxy's too, so it is not changed."""
    import dns.resolver
    original = dns.resolver.Resolver.__init__

    def init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        original(self, *args, **kwargs)
        self.nameservers = ["127.0.0.1"]
        self.port = DNS_PORT

    dns.resolver.Resolver.__init__ = init  # type: ignore[method-assign]


def serve() -> None:
    nats = socket.create_server(("127.0.0.1", LOCAL_NATS_PORT))
    threading.Thread(target=_forward, args=(nats,), daemon=True).start()
    txt = os.environ.pop("WALK_TXT", "")
    if txt:
        stub = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        stub.bind(("127.0.0.1", DNS_PORT))
        threading.Thread(target=_dns, args=(stub, txt), daemon=True).start()
        _ask_stub()
    from choirbus.entry import main
    sys.argv = ["choirbus-mcp"]
    main()


def main() -> int:
    ap = argparse.ArgumentParser(prog="walk.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    j = sub.add_parser("join")
    j.add_argument("url")
    j.add_argument("--fingerprint", default="")
    j.add_argument("--confirm", default="yes")
    sub.add_parser("serve")
    args = ap.parse_args()
    if args.cmd == "join":
        print(json.dumps(join(args.url, args.fingerprint, args.confirm)))
        return 0
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
