#!/usr/bin/env python3
"""torrent-scan: the virus-scan gate between qBittorrent and Sonarr/Radarr/Lidarr. Fail closed.

Runs as the Deployment k8s/apps/media/torrent-scan.yaml (python stdlib only). Design:
docs/decisions.md "Malware protection"; how-to: docs/torrent-scan.md.

The arrs never see qBittorrent's own folder (RAW, /data/torrents): their pods mount an empty
volume over it, and a remote path mapping (wire.py) sends them to OUT (/data/torrents-scanned)
instead. This process is the only thing that puts a download there: HARDLINKS of a finished
torrent's files, and only after clamd called every one of them clean. So everything that can go
wrong (this process down, clamd down, a file unreadable, a timeout, an unexpected state) has the
same result: nothing appears in OUT, the arr keeps the download in its queue with the warning
"No files found are eligible for import" and tries again every minute.

Per finished torrent (all wanted files complete and unchanged for SETTLE seconds):
  clean     every wanted file scanned OK: linked under OUT/.staging, then ONE rename to the same
            relative path below OUT (never a half-visible folder). qBittorrent keeps seeding RAW.
  infected  stopped, then moved BY qBITTORRENT (setLocation) to QUARANTINE/<UTC time>_<name>, with
            a .txt report beside it. Never deleted, never linked. Stays until a human decides.
  error     anything else: held, tried again every RETRY seconds.
Tags in qBittorrent say the same: scan-clean, scan-infected, scan-error. Adding the tag `rescan`
to a torrent makes this process forget its verdict and scan again.

Torrents added before SINCE (the ones from before this gate) are never touched, moved, tagged or
linked, unless a human tags them `rescan`.

The scan itself is k8s/apps/media/sabnzbd/clamav-scan.py, imported unchanged: Usenet and torrents
have the same size rules and the same clamd.

Nothing here deletes data: a link in OUT is only unlinked while another name of the same file
exists; the last name of a file is moved to RECYCLE instead.
"""

from __future__ import annotations

import datetime
import hashlib
import http.cookiejar
import http.server
import importlib.util
import json
import os
import pathlib
import re
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# Finished states (qBittorrent 5 names + the 4.x ones), the same list the arrs call "Completed".
# checkingUP / moving / missingFiles / error / anything new are NOT in it: held.
DONE_STATES = {"stoppedUP", "pausedUP", "uploading", "stalledUP", "queuedUP", "forcedUP"}
VERDICT_TAGS = {"clean": "scan-clean", "infected": "scan-infected", "error": "scan-error"}
RESCAN_TAG = "rescan"


class ScanError(Exception):
    """This torrent can't be called clean now: hold it."""


class ClamdDown(ScanError):
    """clamd does not answer: hold everything, don't try file after file."""


class LoginRefused(Exception):
    pass


def log(msg: str) -> None:
    print(f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


# ---------------------------------------------------------------- qBittorrent
class Qbt:
    def __init__(self, url: str, user: str, password: str):
        self.url, self.user, self.password = url.rstrip("/"), user, password
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.logged_in = False

    def _req(self, path: str, form: dict | None = None) -> bytes:
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        with self.opener.open(urllib.request.Request(f"{self.url}/api/v2/{path}", data=data), timeout=60) as r:
            return r.read()

    def login(self) -> None:
        try:
            answer = self._req("auth/login", {"username": self.user, "password": self.password})
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):  # wrong login / banned: never hammer it (that earns the ban)
                raise LoginRefused(f"qBittorrent refused the login (HTTP {e.code})") from None
            raise
        if answer.strip() == b"Fails.":
            raise LoginRefused("qBittorrent refused the login")
        self.logged_in = True

    def call(self, path: str, form: dict | None = None) -> bytes:
        if not self.logged_in:
            self.login()
        try:
            return self._req(path, form)
        except urllib.error.HTTPError as e:
            if e.code != 403:
                raise
        self.logged_in = False  # the session expired: one new login
        self.login()
        return self._req(path, form)

    def torrents(self) -> list[dict]:
        out = json.loads(self.call("torrents/info"))
        if not isinstance(out, list):
            raise ValueError("torrents/info is not a list")
        return out

    def one(self, h: str) -> dict | None:
        found = json.loads(self.call(f"torrents/info?hashes={h}"))
        return found[0] if found else None

    def files(self, h: str) -> list[dict]:
        return json.loads(self.call(f"torrents/files?hash={h}"))

    def stop(self, h: str) -> None:
        self.call("torrents/stop", {"hashes": h})

    def set_location(self, h: str, path: str) -> None:
        self.call("torrents/setLocation", {"hashes": h, "location": path})

    def add_tags(self, h: str, tags: str) -> None:
        self.call("torrents/addTags", {"hashes": h, "tags": tags})

    def remove_tags(self, h: str, tags: str) -> None:
        self.call("torrents/removeTags", {"hashes": h, "tags": tags})


def tags_of(t: dict) -> set[str]:
    return {x.strip() for x in (t.get("tags") or "").split(",") if x.strip()}


# ---------------------------------------------------------------- the gate
class Gate:
    def __init__(self, qbt, scanner, data: str = "/data", since: int = 0, settle: int = 60, retry: int = 300,
                 forget: int = 3600, move_wait: int = 900, clock=time.monotonic):
        root = pathlib.Path(os.path.realpath(data))
        self.raw = root / "torrents"
        self.quarantine_dir = self.raw / "quarantine"
        self.out = root / "torrents-scanned"
        self.staging = self.out / ".staging"
        self.ledger_file = self.out / ".state" / "ledger.json"
        self.recycle = root / ".recycle" / "torrent-scan"
        self.qbt, self.scanner = qbt, scanner
        self.since, self.settle, self.retry, self.forget, self.move_wait = since, settle, retry, forget, move_wait
        self.clock = clock
        self.seen: dict[str, tuple] = {}     # hash -> (file stats, first seen like that)
        self.retry_at: dict[str, float] = {}
        self.missing: dict[str, float] = {}  # hash in the ledger but not in qBittorrent -> since when
        self.pending: dict[str, float] = {}  # hash finished but without a verdict -> since when
        self.live: dict[str, dict] = {}
        self.beat = time.time()              # last sign of life with a working qBittorrent
        if not self.raw.is_dir():
            raise SystemExit(f"{self.raw} is not there: is /data mounted?")
        for d in (self.quarantine_dir, self.staging, self.ledger_file.parent, self.recycle):
            d.mkdir(parents=True, exist_ok=True)
        # A damaged ledger stops the process (alert: scanner down), it is never replaced by an empty one.
        self.ledger: dict[str, dict] = (json.loads(self.ledger_file.read_text())
                                        if self.ledger_file.exists() else {})

    def save(self) -> None:
        tmp = self.ledger_file.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump(self.ledger, f, indent=1, sort_keys=True, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.ledger_file)

    # ------------------------------------------------------------ one pass
    def run_once(self) -> None:
        torrents = self.qbt.torrents()
        self.beat = time.time()
        self.live = {t["hash"]: t for t in torrents}
        for t in torrents:
            try:
                self.handle(t)
            except urllib.error.HTTPError as e:
                self.hold(t, f"qBittorrent answered HTTP {e.code} ({urllib.parse.urlsplit(e.url).path})")
            except (LoginRefused, urllib.error.URLError, ConnectionError):
                raise  # qBittorrent is gone: nothing was released, start the next pass from scratch
            except Exception as e:  # noqa: BLE001 (one odd torrent must not stop the others; it is held)
                self.hold(t, f"unexpected {type(e).__name__}: {e}")
        self.forget_removed()

    def handle(self, t: dict) -> None:
        h, tags = t["hash"], tags_of(t)
        rec = self.ledger.get(h)
        if RESCAN_TAG in tags:
            log(f"{h[:8]} rescan asked for (was {rec['verdict'] if rec else 'unknown'})")
            if rec and rec.get("dest"):
                self.retire(self.out / rec["dest"])
            rec = self.ledger[h] = {"verdict": "pending", "asked": True}
            self.save()
            self.seen.pop(h, None)
            self.retry_at.pop(h, None)
            self.qbt.remove_tags(h, RESCAN_TAG)
        if rec is None and int(t.get("added_on") or 0) < self.since:
            return  # from before the gate: not ours
        if rec and rec["verdict"] == "infected":
            if not rec.get("quarantined") and self.clock() >= self.retry_at.get(h, 0):
                self.quarantine(t, rec)
            self.tag(t, "infected")
            return
        if t.get("state") not in DONE_STATES or t.get("amount_left") or t.get("progress") != 1:
            self.pending.pop(h, None)
            self.seen.pop(h, None)
            return  # not finished: the arrs don't import it either, and nothing was linked
        try:
            files = self.wanted(t)
            fp = self.fingerprint(files)
            if rec and rec["verdict"] == "clean" and rec["fingerprint"] == fp:
                self.tag(t, "clean")
                return
            self.pending.setdefault(h, self.clock())
            if self.clock() < self.retry_at.get(h, 0):
                return
            stats = self.stats(files)
        except ScanError as e:
            self.pending.setdefault(h, self.clock())
            if self.clock() >= self.retry_at.get(h, 0):
                self.hold(t, str(e))
            return
        # Settle: qBittorrent has just closed the files; judge only what no longer changes.
        known = self.seen.get(h)
        if known is None or known[0] != stats:
            self.seen[h] = (stats, self.clock())
            return
        if self.clock() - known[1] < self.settle:
            return
        try:
            found, scanned = self.scan(files, stats)
            if found:
                self.infected(t, files, found)
                return
            dest = self.publish(t, files, stats)
        except (ScanError, OSError) as e:
            self.hold(t, str(e))
            return
        self.ledger[h] = {"verdict": "clean", "fingerprint": fp, "dest": str(dest.relative_to(self.out)),
                          "name": t.get("name"), "category": t.get("category"), "files": scanned, "when": now()}
        self.save()
        self.pending.pop(h, None)
        self.retry_at.pop(h, None)
        log(f"{h[:8]} CLEAN ({scanned} files) -> {dest}: {t.get('name')}")
        self.tag(t, "clean")

    # ------------------------------------------------------------ what belongs to the torrent
    def wanted(self, t: dict) -> list[tuple[pathlib.PurePosixPath, pathlib.Path, int]]:
        """[(path below RAW, real path, size)] of the files qBittorrent was asked to download."""
        save = pathlib.Path(t["save_path"])
        try:
            base = save.relative_to(self.raw)
        except ValueError:
            raise ScanError(f"save path {save} is outside {self.raw}") from None
        out = []
        for f in self.qbt.files(t["hash"]):
            if f["priority"] == 0:
                continue  # "do not download" (excluded file names): never linked, so never visible
            if f["progress"] != 1:
                raise ScanError(f"not complete: {f['name']}")
            rel = base / f["name"]
            if (pathlib.PurePosixPath(f["name"]).is_absolute()
                    or any(p in ("", ".", "..") for p in f["name"].split("/"))
                    or any(p.startswith(".") for p in base.parts)):
                raise ScanError(f"refused path: {rel}")
            out.append((pathlib.PurePosixPath(rel), self.raw / rel, int(f["size"])))
        if not out:
            raise ScanError("no wanted files (all excluded by name?)")
        return out

    @staticmethod
    def fingerprint(files) -> str:
        return hashlib.sha256(json.dumps(sorted((str(r), s) for r, _, s in files)).encode()).hexdigest()

    @staticmethod
    def stats(files) -> list[tuple]:
        out = []
        for rel, path, size in files:
            try:
                st = os.lstat(path)
            except OSError as e:
                raise ScanError(f"{rel}: {e.strerror}") from None
            if not stat.S_ISREG(st.st_mode) or os.path.realpath(path) != str(path):
                raise ScanError(f"{rel}: not a regular file")
            if st.st_size != size:
                raise ScanError(f"{rel}: {st.st_size} bytes on disk, {size} expected")
            out.append((st.st_ino, st.st_size, st.st_mtime_ns))
        return out

    # ------------------------------------------------------------ the scan
    def ping(self) -> None:
        try:
            ok = self.scanner.clamd(b"PING") == "PONG"
        except OSError as e:
            raise ClamdDown(f"clamd not reachable: {e}") from None
        if not ok:
            raise ClamdDown("clamd did not answer PONG")

    def scan(self, files, stats) -> tuple[list[str], int]:
        """-> (finds, number of files). Raises unless every single file got a verdict."""
        self.ping()
        found, errors = [], []
        for rel, path, _ in files:
            try:
                verdict, detail = self.scanner.scan_file(path)
            except Exception as e:  # noqa: BLE001 (whatever it is: no verdict = not clean)
                verdict, detail = "ERROR", f"{type(e).__name__}: {e}"
            self.beat = time.time()
            if verdict == "FOUND":
                found.append(f"{rel}: {detail}")
            elif verdict != "OK":
                errors.append(f"{rel}: {detail}")
                if not found:
                    self.ping()  # clamd gone: stop here instead of failing file after file
        if found:
            return found + [f"error {e}" for e in errors], len(files)
        if errors:
            raise ScanError(f"{len(errors)} of {len(files)} files not scanned: {errors[0]}")
        if self.stats(files) != stats:
            raise ScanError("files changed during the scan")
        return [], len(files)

    # ------------------------------------------------------------ clean: make it visible
    def publish(self, t: dict, files, stats) -> pathlib.Path:
        h = t["hash"]
        depth = len(pathlib.Path(t["save_path"]).relative_to(self.raw).parts)
        tops = {r.parts[:depth + 1] for r, _, _ in files}
        if len(tops) != 1:
            raise ScanError("no top folder: the arrs can't import such a torrent either")
        top = pathlib.PurePosixPath(*tops.pop())
        if top.parts[0].startswith("."):
            raise ScanError(f"refused path: {top}")
        dest, stage = self.out / top, self.staging / h
        for other, rec in list(self.ledger.items()):
            if other != h and rec.get("dest") == str(top):
                if other in self.live:
                    raise ScanError(f"{top} already belongs to torrent {other[:8]}")
                self.retire(dest)
                del self.ledger[other]
        self.retire(stage)
        for (rel, path, _), (ino, size, mtime) in zip(files, stats):
            link = stage / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            os.link(path, link, follow_symlinks=False)
            st = os.lstat(link)
            if (st.st_ino, st.st_size, st.st_mtime_ns) != (ino, size, mtime):
                raise ScanError(f"{rel}: replaced after the scan")
        self.retire(dest)  # an earlier release of the same torrent, or a leftover
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(stage / top, dest)
        self.retire(stage)
        return dest

    def retire(self, path: pathlib.Path) -> None:
        """Take `path` (inside OUT) away without losing data: unlink a file only while it has another
        name, move the last name to RECYCLE."""
        if path != self.out and self.out not in path.parents:
            raise ValueError(f"{path} is outside {self.out}")
        if not os.path.lexists(path):
            return
        if path.is_dir() and not path.is_symlink():
            for child in sorted(path.iterdir()):
                self.retire(child)
            path.rmdir()
        elif path.lstat().st_nlink > 1:
            path.unlink()
        else:
            keep = self.recycle / f"{stamp()}_{hashlib.sha256(str(path).encode()).hexdigest()[:8]}_{path.name[:150]}"
            if os.path.lexists(keep):
                raise OSError(f"{keep} exists")
            os.rename(path, keep)
            log(f"kept the only copy of {path} as {keep}")

    # ------------------------------------------------------------ not clean
    def infected(self, t: dict, files, found: list[str]) -> None:
        h = t["hash"]
        signatures = sorted({f.rsplit(": ", 1)[1] for f in found if not f.startswith("error ")})
        old = self.ledger.get(h) or {}
        if old.get("dest"):  # was clean before (new signatures or more files): take it back
            self.retire(self.out / old["dest"])
        rec = self.ledger[h] = {"verdict": "infected", "signatures": signatures, "found": found,
                                "name": t.get("name"), "category": t.get("category"),
                                "files": len(files), "quarantined": None, "when": now()}
        self.save()  # the verdict first: whatever fails below, it is never linked
        self.pending.pop(h, None)
        log(f"{h[:8]} INFECTED ({', '.join(signatures)}): {t.get('name')}")
        for f in found:
            log(f"{h[:8]}   {f}")
        self.quarantine(t, rec)
        self.tag(t, "infected")

    def quarantine(self, t: dict, rec: dict) -> None:
        h = t["hash"]
        self.retry_at[h] = self.clock() + self.retry
        self.qbt.stop(h)
        save = pathlib.Path(t["save_path"])
        if self.quarantine_dir not in save.parents:
            safe = re.sub(r"[^\w .()\[\]-]", "_", t.get("name") or h)[:100].strip(" .") or h
            base = f"{stamp()}_{safe}"
            n = 0
            while True:
                target = self.quarantine_dir / (base if n == 0 else f"{base}.{n}")
                try:
                    target.mkdir()  # never an existing folder
                    break
                except FileExistsError:
                    n += 1
            self.qbt.set_location(h, str(target))
            end = self.clock() + self.move_wait
            while True:
                cur = self.qbt.one(h)
                if cur and cur["save_path"].rstrip("/") == str(target) and cur["state"] != "moving":
                    break
                if self.clock() > end:
                    log(f"{h[:8]} NOT moved to {target} after {self.move_wait} s; still held, will try again")
                    return
                self.beat = time.time()
                time.sleep(1)
            save = target
        report = save.with_name(save.name + ".txt")
        if not report.exists():
            report.write_text(f"ClamAV finds in torrent {h} ({t.get('name')}), category {t.get('category')}, "
                              f"{rec['when']}:\n" + "\n".join(rec["found"]) + "\n")
        rec["quarantined"] = str(save)
        self.save()
        log(f"{h[:8]} stopped and moved to {save}")

    def hold(self, t: dict, why: str) -> None:
        h = t["hash"]
        self.pending.setdefault(h, self.clock())
        self.retry_at[h] = self.clock() + self.retry
        rec = self.ledger.get(h) or {}
        if rec.get("verdict") == "infected":
            log(f"{h[:8]} infected, {why}")
            return
        self.ledger[h] = {**{k: v for k, v in rec.items() if k in ("dest", "asked")}, "verdict": "error", "why": why,
                          "name": t.get("name"), "category": t.get("category"), "when": now()}
        self.save()
        log(f"{h[:8]} HELD, not importable (next try in {self.retry} s): {why}: {t.get('name')}")
        self.tag(t, "error")

    def tag(self, t: dict, verdict: str) -> None:
        """Best effort: the ledger decides, the tag is for humans."""
        have, want = tags_of(t), VERDICT_TAGS[verdict]
        try:
            stale = have & (set(VERDICT_TAGS.values()) - {want})
            if stale:
                self.qbt.remove_tags(t["hash"], ",".join(sorted(stale)))
            if want not in have:
                self.qbt.add_tags(t["hash"], want)
        except (OSError, LoginRefused) as e:
            log(f"{t['hash'][:8]} tag {want} not set: {e}")

    def forget_removed(self) -> None:
        """A torrent removed from qBittorrent for FORGET seconds: drop its links and its record."""
        for h in list(self.missing):
            if h in self.live:
                del self.missing[h]
        for d in (self.seen, self.retry_at, self.pending):
            for h in [h for h in d if h not in self.live]:
                del d[h]
        for h, rec in list(self.ledger.items()):
            if h in self.live or self.clock() - self.missing.setdefault(h, self.clock()) < self.forget:
                continue
            try:
                if rec.get("dest"):
                    self.retire(self.out / rec["dest"])
            except OSError as e:
                log(f"{h[:8]} removed from qBittorrent, links not cleaned up: {e}")
                continue
            del self.ledger[h], self.missing[h]
            self.save()
            log(f"{h[:8]} removed from qBittorrent: links dropped")

    # ------------------------------------------------------------ metrics
    def metrics(self) -> str:
        out = ["# TYPE artzima_torrent_scan_last_ok_timestamp_seconds gauge",
               f"artzima_torrent_scan_last_ok_timestamp_seconds {self.beat:.0f}",
               "# TYPE artzima_torrent_scan_pending_seconds gauge"]
        clock = self.clock()
        pending = list(self.pending.values())
        out.append(f"artzima_torrent_scan_pending_seconds {max((clock - p for p in pending), default=0):.0f}")
        out.append("# TYPE artzima_torrent_scan_verdict gauge")
        for h, rec in list(self.ledger.items()):  # no titles: the hash finds it in qBittorrent
            labels = {"torrent": h[:8], "category": rec.get("category") or "", "verdict": rec["verdict"],
                      "signature": ",".join(rec.get("signatures", []))}
            text = ",".join(f'{k}="{esc(v)}"' for k, v in labels.items())
            out.append(f"artzima_torrent_scan_verdict{{{text}}} 1")
        return "\n".join(out) + "\n"


def esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def load_scanner(path: str):
    spec = importlib.util.spec_from_file_location("clamav_scan", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def serve(gate: Gate, port: int, dead_after: int) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/metrics":
                code, body = 200, gate.metrics()
            elif self.path == "/alive":  # liveness: only a stuck process, not a qBittorrent outage
                ok = time.time() - max(gate.beat, gate.loop_beat) < dead_after
                code, body = (200, "ok\n") if ok else (503, "stuck\n")
            else:
                code, body = 404, "not found\n"
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main() -> None:
    os.umask(0o002)
    e = os.environ
    since = datetime.datetime.fromisoformat(e["GATE_SINCE"])
    if since.tzinfo is None:
        raise SystemExit("GATE_SINCE needs a time zone")
    gate = Gate(Qbt(e["QBITTORRENT_URL"], e["QBITTORRENT_USERNAME"], e["QBITTORRENT_PASSWORD"]),
                load_scanner(e.get("SCAN_SCRIPT", "/scan/clamav-scan.py")), e.get("DATA_ROOT", "/data"),
                since=int(since.timestamp()), settle=int(e.get("SETTLE_SECONDS", "60")),
                retry=int(e.get("RETRY_SECONDS", "300")))
    gate.loop_beat = time.time()
    serve(gate, int(e.get("METRICS_PORT", "9101")), 1800)
    log(f"torrent-scan: {gate.raw} -> {gate.out}, torrents added since {since.isoformat()}, "
        f"{len(gate.ledger)} in the ledger")
    poll = int(e.get("POLL_SECONDS", "15"))
    while True:
        wait = poll
        try:
            gate.run_once()
        except LoginRefused as err:
            log(f"{err}; nothing is released; next try in 15 min")
            wait = 900
        except (OSError, ValueError) as err:  # URLError/HTTPError/timeouts are OSErrors
            log(f"pass failed, nothing is released: {type(err).__name__}: {err}")
        gate.loop_beat = time.time()
        time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())
