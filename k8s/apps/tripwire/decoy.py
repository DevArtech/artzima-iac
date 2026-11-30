#!/usr/bin/env python3
"""Tripwire decoy: fake SSH, SMB and HTTP listeners that only record who touched them.

Stdlib only. Nothing here executes, forwards or stores anything a client sends: a connection is read for at most
a few hundred bytes, reduced to a short sanitized description and handed to the notifier sidecar on localhost.
Passwords and tokens are never read into any log or event. This container has no credentials and no API token.
"""
import asyncio
import json
import re
import sys
import time
import urllib.request

NOTIFY = "http://127.0.0.1:8099/event"
MAX_CONN = 64
TIMEOUT = 8
SAFE = re.compile(r"[^A-Za-z0-9._/:=-]")
CANARY_PATH = re.compile(r"^/t/([0-9a-f]{12,48})(?:[/?]|$)")
SIGV4 = re.compile(r"Credential=([A-Z0-9]{16,24})/")
sem = asyncio.Semaphore(MAX_CONN)

LOGIN = (b"<!doctype html><title>Sign in</title><form method=post action=/login>"
         b"<h3>Backup gateway</h3><input name=username placeholder=Username>"
         b"<input name=password type=password placeholder=Password><button>Sign in</button></form>")


def clean(s, n=48):
    return SAFE.sub("", str(s))[:n]


def emit(kind, peer, port, detail="", probe=""):
    ev = {"kind": kind, "src": peer[0], "port": port, "detail": clean(detail), "probe": clean(probe, 64), "ts": time.time()}
    print(json.dumps({k: v for k, v in ev.items() if k != "probe"}), flush=True)

    def send():
        try:
            req = urllib.request.Request(NOTIFY, json.dumps(ev).encode(), {"content-type": "application/json"})
            urllib.request.urlopen(req, timeout=3).read()
        except Exception as e:  # the notifier being down must not stop the decoy
            print(f"notifier unreachable: {type(e).__name__}", flush=True)

    asyncio.get_running_loop().run_in_executor(None, send)


async def guarded(handler, reader, writer, port):
    peer = writer.get_extra_info("peername") or ("?", 0)
    if sem.locked():
        writer.close()
        return
    async with sem:
        try:
            await asyncio.wait_for(handler(reader, writer, peer, port), TIMEOUT)
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass


async def ssh(reader, writer, peer, port):
    writer.write(b"SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13.5\r\n")
    await writer.drain()
    try:
        line = await asyncio.wait_for(reader.readline(), 4)
    except Exception:
        line = b""
    banner = line.decode("latin-1").strip()
    m = re.match(r"SSH-2\.0-selftest-([A-Za-z0-9]{8,64})$", banner)
    emit("ssh", peer, port, "" if m else banner, m.group(1) if m else "")


async def smb(reader, writer, peer, port):
    try:
        await asyncio.wait_for(reader.read(64), 3)
    except Exception:
        pass
    emit("smb", peer, port)


async def http(reader, writer, peer, port):
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    method, path = (parts[0], parts[1]) if len(parts) >= 2 else ("?", "?")
    hdr = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        if v:
            hdr[k.strip().lower()] = v.strip()
    probe = hdr.get("x-selftest", "")
    kind, detail, status, body = "http", f"{method} {path}", b"404 Not Found", b""
    m = CANARY_PATH.match(path)
    key = SIGV4.search(hdr.get("authorization", ""))
    if m:
        kind, detail, status, body = "canary-url", m.group(1), b"200 OK", b'{"ok":true}'
    elif key:
        kind, detail, status, body = "canary-key", key.group(1), b"403 Forbidden", b"<Error><Code>AccessDenied</Code></Error>"
    elif path.split("?")[0] in ("/", "/login", "/admin"):
        status, body = b"200 OK", LOGIN
        if method == "POST":
            kind, detail, status, body = "http-login", "login attempt", b"401 Unauthorized", b"Invalid credentials"
            # the body is deliberately never read: no usernames, no passwords
    writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
    await writer.drain()
    emit(kind, peer, port, detail, probe)


async def main():
    ports = {int(p.split(":")[0]): p.split(":")[1] for p in sys.argv[1:]}  # 2222:ssh 4445:smb 8080:http
    handlers = {"ssh": ssh, "smb": smb, "http": http}
    servers = []
    for port, name in ports.items():
        h = handlers[name]
        servers.append(await asyncio.start_server(lambda r, w, h=h, p=port: guarded(h, r, w, p), "0.0.0.0", port, limit=8192))
    print("decoy up", flush=True)
    await asyncio.gather(*(s.serve_forever() for s in servers))


asyncio.run(main())
