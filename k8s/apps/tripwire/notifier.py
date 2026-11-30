#!/usr/bin/env python3
"""Tripwire notifier: receives events from the decoy (localhost only) and tells HQ.

Holds the only secret (HQ's lab webhook URL, mounted read-only). One alert per source (and class: canary vs plain touch) per WINDOW seconds, a global
hourly cap, and a list of known lab scanners that are ignored. Everything else is logged to stdout.
"""
import hmac
import ipaddress
import json
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WINDOW = int(os.environ.get("WINDOW", "600"))
PER_HOUR = int(os.environ.get("PER_HOUR", "10"))
IGNORE = [ipaddress.ip_network(x.strip(), strict=False) for x in os.environ.get("IGNORE", "").split(",") if x.strip()]


def read(path):
    try:
        return open(path).read().strip()
    except OSError:
        return ""


URL = read("/secrets/url")
TEST_TOKEN = read("/test/token")
PUBLIC_PORT = {2222: 22, 4445: 445}  # container ports as the client sees them (Service ports)
lock = threading.Lock()
last = {}  # src -> time of the last alert sent
hour = {"start": 0.0, "count": 0, "warned": False}
TITLES = {"ssh": "SSH decoy touched", "smb": "SMB decoy touched", "http": "web decoy touched",
          "http-login": "decoy admin login tried", "canary-url": "CANARY URL used", "canary-key": "CANARY key used"}


def post(payload):
    req = urllib.request.Request(URL, json.dumps(payload).encode(), {"content-type": "application/json"})
    urllib.request.urlopen(req, timeout=8).read()


def handle(ev):
    src, now = str(ev.get("src", "?"))[:45], time.time()
    try:
        ip = ipaddress.ip_address(src)
    except ValueError:
        return "bad source"
    if any(ip in n for n in IGNORE):
        return "ignored (known scanner)"
    test = bool(TEST_TOKEN) and hmac.compare_digest(str(ev.get("probe", "")), TEST_TOKEN)
    kind = ev.get("kind", "?") if ev.get("kind") in TITLES else "http"
    cls = "canary" if kind.startswith("canary") else "touch"  # a canary credential is never hidden behind an earlier scan
    slot = (src, cls)
    with lock:
        if now - last.get(slot, 0) < WINDOW and not test:
            return "suppressed (same source in window)"
        if now - hour["start"] >= 3600:
            hour.update(start=now, count=0, warned=False)
        if hour["count"] >= PER_HOUR:
            if hour["warned"]:
                return "suppressed (hourly cap)"
            hour["warned"] = True
            kind, src_label = "flood", "many sources"
        else:
            src_label = src
        hour["count"] += 1
        last[slot] = now
        if len(last) > 2048:
            for k in sorted(last, key=last.get)[:512]:
                del last[k]
    port = PUBLIC_PORT.get(ev.get("port"), ev.get("port"))
    when = datetime.fromtimestamp(float(ev.get("ts", now)), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    prefix = "[TEST] " if test else ""
    if kind == "flood":
        name, summary, key = f"{prefix}Tripwire: touched by many sources", f"More than {PER_HOUR} sources this hour; the rest only in the pod log.", f"tripwire:flood:{int(now // 3600)}"
    else:
        name = f"{prefix}Tripwire: {TITLES[kind]} from {src}"
        summary = f"{when}. port {port}. {ev.get('detail', '')}".strip()
        key = f"tripwire:{cls}:{src}:{int(now // WINDOW)}" + (f":test{int(now * 1000)}" if test else "")
    payload = {"source": "tripwire", "name": name, "severity": "info" if test else "warning", "key": key, "summary": summary,
               "labels": {"from": src_label, "port": str(port)}}
    try:
        post(payload)
        return "sent"
    except Exception as e:
        return f"HQ post failed: {type(e).__name__}"


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        if self.path != "/event" or n > 2048:
            self.send_response(400); self.end_headers(); return
        try:
            result = handle(json.loads(self.rfile.read(n)))
        except Exception as e:
            result = f"error {type(e).__name__}"
        print(f"event: {result}", flush=True)
        self.send_response(204); self.end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"notifier up; url set: {bool(URL)}; ignoring {len(IGNORE)} networks", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 8099), H).serve_forever()
