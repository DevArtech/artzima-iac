#!/usr/bin/env python3
"""jellyfin-subtitle-warm: fill Jellyfin's subtitle cache for NEWLY ADDED films (docs/subtitle-warm.md).

Jellyfin extracts an embedded text subtitle the first time a client asks for it, with one ffmpeg
pass over the WHOLE film (minutes over NFS); the player waits for it. This tool asks Jellyfin for
the subtitles itself, one film at a time, long before anyone presses play. Jellyfin writes its own
cache, so the cache key (media source id + stream index, freshness stamp = size:mtime) is never
reproduced here; it is only READ, to skip films that are already cached.

Runs on the Jellyfin LXC as user jellyfin (jellyfin-subtitle-warm.timer), stdlib only.
    jellyfin-subtitle-warm.py [--plan] [--only ITEM_ID_OR_PATH] [--max-files N]
Settings come from the environment (/etc/jellyfin-subtitle-warm/config.env); see CONFIG below.
Exit 0 = nothing failed; 1 = at least one film failed (the reasons are in the log and the ledger).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DOTNET_EPOCH_TICKS = 621355968000000000  # 0001-01-01 to 1970-01-01 in 100 ns ticks
TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt"}  # what Jellyfin extracts to its cache
SKIP_DIR_NAMES = re.compile(r"^(samples?|extras?|trailers?)$", re.I)
BUSY_PATTERNS = (".tmp-kf.", ".tmp-ac3.")  # media-keyframe-compat / media-audio-compat work in progress

CONFIG = {
    "ENABLED": "true",  # "false" = exit at once (pause switch)
    "MODE": "apply",  # "plan" = list what would be done, change nothing
    "NEWER_THAN": "",  # absolute date-time (Jellyfin DateCreated >= it); "all" = every film; empty is refused
    "MIN_AGE_MINUTES": "15",  # skip files modified more recently (an import may still be running)
    "MAX_RUN_MINUTES": "90",  # never start a film that should not finish inside this; hard stop at this
    "ASSUMED_MB_PER_S": "30",  # NFS read speed for that estimate (measured 78 MB/s; low on purpose)
    "MAX_FILES": "0",  # stop after this many warmed films ("0" = no limit)
    "JELLYFIN_URL": "http://localhost:8096",
    "API_KEY_FILE": "/etc/jellyfin-subtitle-warm/api-key",
    "EXCLUDE_FILE": "/etc/jellyfin-subtitle-warm/exclude",  # optional, NOT in git: one absolute folder or file path per line
    "STATE_DIR": "/var/lib/jellyfin-subtitle-warm",  # ledger.jsonl + lock
    "CACHE_DIR": "/var/lib/jellyfin/data/subtitles",
    "LIBRARY_ROOTS": "/data/media/movies",  # space separated; nothing outside is looked at
}


class Failure(Exception):
    """One film failed: the message is the reason, printed and written to the ledger."""


class Interrupted(BaseException):
    pass


def say(msg: str) -> None:
    print(msg, flush=True)


def cfg(env: dict) -> dict:
    out = dict(CONFIG)
    out.update({k: env[k] for k in CONFIG if k in env})
    return out


def parse_time(text: str) -> datetime:
    """ISO date-time with offset; Jellyfin writes 7 fractional digits, Python takes at most 6."""
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.strip())
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"time '{text}' has no UTC offset")
    return parsed


def guid(item_id: str) -> str:
    h = item_id.replace("-", "").lower()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def cache_file(cache_dir: str, source_id: str, index: int, codec: str) -> str:
    """Where Jellyfin keeps a stream: <cache>/<2 hex>/<guid>/<index>.<ass|ssa|srt> (+ .meta)."""
    g = guid(source_id)
    ext = codec if codec in ("ass", "ssa") else "srt"
    return os.path.join(cache_dir, g[:2], g, f"{index}.{ext}")


def freshness_stamp(st: os.stat_result) -> str:
    """The `size:ticks` Jellyfin stores in .meta (12.4: exactly this; later versions embed it)."""
    return f"{st.st_size}:{st.st_mtime_ns // 100 + DOTNET_EPOCH_TICKS}"


def non_empty(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def is_cached(path: str, stamp: str) -> bool:
    """Skip test only: file non-empty AND .meta names this exact size and mtime. A false 'no' just costs
    one request that Jellyfin answers from its own cache; a false 'yes' cannot happen (size+mtime match)."""
    if not non_empty(path) or not non_empty(path + ".meta"):
        return False
    try:
        with open(path + ".meta", encoding="utf-8") as f:
            return stamp in f.read()
    except OSError:
        return False


def read_lines(path: str) -> list:
    try:
        with open(path, encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
    except FileNotFoundError:
        return []


def load_known_empty(ledger: str) -> set:
    """Streams a previous run found EMPTY after extraction (a track without events): Jellyfin re-extracts
    those at every request, so they are not tried again until the file changes (size or mtime)."""
    known = set()
    for line in read_lines(ledger):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        for idx in rec.get("empty_streams", []):
            known.add((rec.get("source"), idx, rec.get("size"), rec.get("mtime_ns")))
    return known


def excluded(path: str, exclude: list) -> bool:
    return any(path == e or path.startswith(e.rstrip("/") + "/") for e in exclude)


def busy_reason(folder: str) -> str:
    try:
        for name in os.listdir(folder):
            if any(p in name for p in BUSY_PATTERNS):
                return name
    except OSError as e:
        raise Failure(f"cannot read folder {folder}: {e}") from e
    return ""


def text_streams(source: dict) -> tuple[list, list]:
    """(streams Jellyfin extracts to its cache, odd text streams worth a log line)."""
    take, odd = [], []
    for s in source.get("MediaStreams", []):
        if s.get("Type") != "Subtitle" or s.get("IsExternal") or not s.get("IsTextSubtitleStream"):
            continue  # bitmap (PGS, VobSub) and sidecar files are never extracted
        codec = (s.get("Codec") or "").lower()
        (take if codec in TEXT_CODECS else odd).append({"index": s["Index"], "codec": codec, "lang": s.get("Language", "")})
    return take, odd


class Jellyfin:
    def __init__(self, url: str, key: str):
        self.url = url.rstrip("/")
        # The key goes in a header, never in the URL: Jellyfin logs request URLs (ApiKey= included).
        self.headers = {
            "Authorization": 'MediaBrowser Client="artzima-iac", Device="subtitle-warm", '
            f'DeviceId="artzima-iac-subtitle-warm", Version="1.0", Token="{key}"'
        }

    def open(self, path: str, timeout: float):
        req = urllib.request.Request(self.url + path, headers=self.headers)
        return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 (fixed http URL from config)

    def films(self) -> list:
        q = urllib.parse.urlencode({"IncludeItemTypes": "Movie", "Recursive": "true", "Fields": "Path,DateCreated,MediaSources"})
        with self.open("/Items?" + q, 120) as r:
            return json.load(r)["Items"]

    def warm(self, item_id: str, source_id: str, index: int, timeout: float) -> int:
        """Ask for the stream the way a player does; Jellyfin extracts (all text streams of the film in
        one pass) and caches. The body is read and dropped."""
        with self.open(f"/Videos/{item_id}/{source_id}/Subtitles/{index}/0/Stream.vtt", timeout) as r:
            n = 0
            while chunk := r.read(1 << 16):
                n += len(chunk)
            return n


class Nicer(threading.Thread):
    """Jellyfin starts the extraction ffmpeg, not us: while our request waits, put THAT process (same
    user, found by the film path in its command line) at nice 15 and idle I/O."""

    def __init__(self, media_path: str):
        super().__init__(daemon=True)
        self.media_path = media_path
        self.stop = threading.Event()
        self.done: set = set()
        self.error = ""

    def run(self):
        while not self.stop.wait(1.0):
            for pid in (p for p in os.listdir("/proc") if p.isdigit()):
                if pid in self.done or int(pid) == os.getpid():
                    continue
                try:
                    with open(f"/proc/{pid}/cmdline", "rb") as f:
                        args = f.read().decode("utf-8", "replace").split("\0")
                except OSError:
                    continue
                if not (args and os.path.basename(args[0]) == "ffmpeg" and "-c:s" in args and any(self.media_path in a for a in args)):
                    continue
                try:
                    os.setpriority(os.PRIO_PROCESS, int(pid), 15)
                    r = subprocess.run(["ionice", "-c", "3", "-p", pid], capture_output=True, text=True, check=False)
                    if r.returncode != 0 and os.path.exists(f"/proc/{pid}"):
                        self.error = f"ionice failed for ffmpeg pid {pid}: {r.stderr.strip()}"
                except ProcessLookupError:
                    continue
                except OSError as e:
                    self.error = f"cannot lower the priority of ffmpeg pid {pid}: {e}"
                self.done.add(pid)


def ledger_add(path: str, rec: dict) -> None:
    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")


def main(argv: list, env: dict) -> int:
    held: list = []  # the lock file, closed when the run ends
    try:
        return run(argv, env, held)
    finally:
        for f in held:
            f.close()


def run(argv: list, env: dict, held: list) -> int:  # noqa: C901 (one linear pipeline, kept in one place)
    args = list(argv)
    plan_flag = "--plan" in args
    only = args[args.index("--only") + 1] if "--only" in args else ""
    max_files_arg = args[args.index("--max-files") + 1] if "--max-files" in args else ""
    c = cfg(env)
    if c["ENABLED"].lower() != "true":
        say("subtitle-warm: ENABLED is not 'true': nothing done")
        return 0
    plan = plan_flag or c["MODE"] == "plan"
    if c["MODE"] not in ("plan", "apply"):
        say(f"subtitle-warm: FATAL MODE '{c['MODE']}' is not plan or apply")
        return 1
    if not c["NEWER_THAN"]:
        say("subtitle-warm: FATAL NEWER_THAN is empty (refused: a date-time, or 'all' for the whole library)")
        return 1
    try:
        cutoff = None if c["NEWER_THAN"] == "all" else parse_time(c["NEWER_THAN"])
        min_age = float(c["MIN_AGE_MINUTES"]) * 60
        budget = float(c["MAX_RUN_MINUTES"]) * 60
        speed = float(c["ASSUMED_MB_PER_S"]) * 1e6
        max_files = int(max_files_arg or c["MAX_FILES"])
        with open(c["API_KEY_FILE"], encoding="utf-8") as f:
            key = f.read().strip()
        if not key:
            raise ValueError(f"{c['API_KEY_FILE']} is empty")
    except (ValueError, OSError) as e:
        say(f"subtitle-warm: FATAL bad setup: {e}")
        return 1

    roots = [r.rstrip("/") + "/" for r in c["LIBRARY_ROOTS"].split()]
    exclude = read_lines(c["EXCLUDE_FILE"])
    os.makedirs(c["STATE_DIR"], exist_ok=True)
    ledger = os.path.join(c["STATE_DIR"], "ledger.jsonl")
    lock = open(os.path.join(c["STATE_DIR"], "lock"), "w")  # noqa: SIM115 (held for the whole run)
    held.append(lock)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        say("subtitle-warm: FATAL another run holds the lock (a manual run, or the timer's)")
        return 1

    def on_term(signum, _frame):
        raise Interrupted(signal.Signals(signum).name)

    signal.signal(signal.SIGTERM, on_term)
    t0 = time.monotonic()
    jf = Jellyfin(c["JELLYFIN_URL"], key)
    known_empty = load_known_empty(ledger)
    say(f"subtitle-warm: {'PLAN' if plan else 'APPLY'} newer-than={c['NEWER_THAN']} roots={' '.join(roots)} budget={budget / 60:.0f}min")
    try:
        items = jf.films()
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        say(f"subtitle-warm: FATAL cannot list films from Jellyfin: {e}")
        return 1

    # ---- select what needs work (cheap, no requests)
    work, failed = [], []
    for it in items:
        created = parse_time(it["DateCreated"])
        for src in it.get("MediaSources", []):
            path = src.get("Path") or it.get("Path") or ""
            name = os.path.basename(path)
            if only and only not in (it["Id"], src.get("Id"), path):
                continue
            if not only and cutoff and created < cutoff:
                continue
            if not any(path.startswith(r) for r in roots):
                continue
            if excluded(path, exclude) or any(SKIP_DIR_NAMES.match(p) for p in path.split("/")[:-1]):
                say(f"EXCLUDED {name}")
                continue
            take, odd = text_streams(src)
            for o in odd:
                say(f"SKIP-CODEC {name}: text stream {o['index']} is '{o['codec']}', not extracted by Jellyfin")
            if not take:
                continue
            base = {"item": it["Id"], "source": src["Id"], "path": path}
            try:
                st = os.stat(path)
                stamp = freshness_stamp(st)
                base.update(size=st.st_size, mtime_ns=st.st_mtime_ns)
                if time.time() - st.st_mtime < min_age:
                    say(f"SKIP-RECENT {name}: modified in the last {min_age / 60:.0f} min")
                    if not plan:
                        ledger_add(ledger, {**base, "result": "skipped-recent"})
                    continue
                busy = busy_reason(os.path.dirname(path))
                if busy:
                    say(f"SKIP-BUSY {name}: folder holds {busy} (another media job is working on it)")
                    if not plan:
                        ledger_add(ledger, {**base, "result": "skipped-busy", "because": busy})
                    continue
            except OSError as e:
                say(f"FAILED {name}: cannot stat the file: {e}")
                failed.append(name)
                if not plan:
                    ledger_add(ledger, {**base, "result": "failed", "error": f"cannot stat the file: {e}"})
                continue
            todo = []
            for s in take:
                cf = cache_file(c["CACHE_DIR"], src["Id"], s["index"], s["codec"])
                if (src["Id"], s["index"], st.st_size, st.st_mtime_ns) in known_empty:
                    continue
                if not is_cached(cf, stamp):
                    todo.append({**s, "file": cf})
            if not todo:
                say(f"CACHED {name}: {len(take)} text stream(s) already in Jellyfin's cache")
                continue
            work.append({**base, "name": name, "streams": todo, "all_streams": len(take), "item_id": it["Id"]})

    work.sort(key=lambda w: w["size"])  # smallest first: most films per run
    for w in work:
        say(f"{'WOULD-WARM' if plan else 'TO-WARM'} {w['name']}: streams {[s['index'] for s in w['streams']]} ({w['all_streams']} text stream(s) in the film), "
            f"{w['size'] / 1e9:.1f} GB, about {w['size'] / speed / 60:.1f} min")
    if plan:
        say(f"subtitle-warm: PLAN done: {len(work)} film(s) would be warmed; nothing was changed")
        return 0

    # ---- warm, one film at a time
    warmed = 0
    try:
        for w in work:
            elapsed = time.monotonic() - t0
            est = w["size"] / speed
            if elapsed + est > budget:
                say(f"SKIP-NO-TIME {w['name']}: needs about {est / 60:.0f} min, {(budget - elapsed) / 60:.0f} min left; next run")
                ledger_add(ledger, {**{k: w[k] for k in ("item", "source", "path", "size", "mtime_ns")}, "result": "skipped-no-time"})
                continue
            if max_files and warmed >= max_files:
                say(f"subtitle-warm: MAX_FILES {max_files} reached")
                break
            rec = {k: w[k] for k in ("item", "source", "path", "size", "mtime_ns")}
            nicer = Nicer(w["path"])
            nicer.start()
            started = time.monotonic()
            started_wall = time.time()
            empty = []
            requested = False
            try:
                for s in w["streams"]:
                    if requested and os.path.exists(s["file"] + ".meta") and os.path.getmtime(s["file"] + ".meta") >= started_wall - 2:
                        continue  # written during THIS run: the first request's pass already extracted this one
                    left = budget - (time.monotonic() - t0)
                    if left <= 0:
                        raise Failure(f"run budget of {budget / 60:.0f} min used up while waiting for stream {s['index']}")
                    try:
                        jf.warm(w["item_id"], w["source"], s["index"], left)
                        requested = True
                    except (urllib.error.URLError, OSError) as e:
                        raise Failure(f"subtitle request for stream {s['index']} failed: {e}") from e
                for s in w["streams"]:
                    if not os.path.exists(s["file"]):
                        raise Failure(f"Jellyfin answered but wrote no cache file for stream {s['index']} ({s['file']})")
                    if not non_empty(s["file"] + ".meta"):
                        raise Failure(f"no .meta beside the cache file of stream {s['index']}")
                    if not non_empty(s["file"]):
                        empty.append(s["index"])  # a track without any events: noted, not retried until the file changes
                if nicer.error:
                    raise Failure(nicer.error)
            except Failure as e:
                say(f"FAILED {w['name']}: {e}")
                failed.append(w["name"])
                ledger_add(ledger, {**rec, "result": "failed", "error": str(e), "seconds": round(time.monotonic() - started, 1)})
                continue
            finally:
                nicer.stop.set()
            secs = time.monotonic() - started
            warmed += 1
            say(f"DONE {w['name']}: {len(w['streams'])} stream(s) cached in {secs:.1f}s"
                + (f"; EMPTY tracks {empty} (no events, not retried)" if empty else "")
                + f"; ffmpeg reniced: {len(nicer.done)}")
            ledger_add(ledger, {**rec, "result": "done", "streams": [s["index"] for s in w["streams"]], "empty_streams": empty,
                                "seconds": round(secs, 1), "ffmpeg_reniced": len(nicer.done)})
    except Interrupted as sig:
        say(f"INTERRUPTED by {sig}: Jellyfin cancels the extraction it was doing; nothing half-written is kept as cache")
        ledger_add(ledger, {"result": "interrupted", "signal": str(sig)})
        return 0
    if failed:
        say(f"subtitle-warm: {len(failed)} film(s) FAILED: {', '.join(failed)}")
        return 1
    say(f"subtitle-warm: done: {warmed} film(s) warmed in {time.monotonic() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], dict(os.environ)))
