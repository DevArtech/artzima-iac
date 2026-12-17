#!/usr/bin/env python3
"""Offline tests of jellyfin-subtitle-warm.py (docs/subtitle-warm.md). Run: python3 -I <this file>

A fake Jellyfin (HTTP on 127.0.0.1) lists films and, like the real one, writes the cache files
(+ .meta stamp) for ALL text streams of a film at the first subtitle request. No network, no Jellyfin.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("sw", os.path.join(HERE, "jellyfin-subtitle-warm.py"))
sw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sw)

KEY = "k" * 32
NEW, OLD = "2026-12-17T01:00:00.1234567Z", "2026-12-01T01:00:00.0000000Z"


class Fake:
    """A fake Jellyfin: films = list of dicts; behaviour switches for the failure tests."""

    def __init__(self, cache: str):
        self.cache, self.films, self.requests, self.headers = cache, [], [], []
        self.write_cache, self.empty_track = True, False
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                fake.headers.append(self.headers.get("Authorization", ""))
                if self.path.startswith("/Items?"):
                    body = json.dumps({"Items": [f["item"] for f in fake.films]}).encode()
                else:
                    fake.requests.append(self.path)
                    film = next(f for f in fake.films if f["item"]["Id"] in self.path)
                    if fake.write_cache:
                        st = os.stat(film["path"])
                        for s in film["item"]["MediaSources"][0]["MediaStreams"]:
                            if s["Type"] == "Subtitle" and s.get("IsTextSubtitleStream") and not s.get("IsExternal"):
                                f = sw.cache_file(fake.cache, film["item"]["Id"], s["Index"], s["Codec"])
                                os.makedirs(os.path.dirname(f), exist_ok=True)
                                with open(f, "w") as fh:
                                    fh.write("" if fake.empty_track else "1\n00:00:01,000 --> 00:00:02,000\nhi\n")
                                with open(f + ".meta", "w") as fh:
                                    fh.write(sw.freshness_stamp(st))
                    body = b"WEBVTT\n"
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def stream(i, codec="subrip", text=True, external=False):
    return {"Type": "Subtitle", "Index": i, "Codec": codec, "IsTextSubtitleStream": text, "IsExternal": external, "Language": "eng"}


class WarmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.movies, self.cache, self.state = f"{t}/movies", f"{t}/cache", f"{t}/state"
        os.makedirs(self.movies)
        with open(f"{t}/key", "w") as f:
            f.write(KEY + "\n")
        self.fake = Fake(self.cache)
        self.addCleanup(self.fake.server.shutdown)
        self.addCleanup(self.tmp.cleanup)

    def film(self, name, created=NEW, streams=None, age_s=7200, size=1000, folder_extra=None):
        d = f"{self.movies}/{name}"
        os.makedirs(d, exist_ok=True)
        path = f"{d}/{name}.mkv"
        with open(path, "wb") as f:
            f.write(b"x" * size)
        t = time.time() - age_s
        os.utime(path, (t, t))
        for extra in folder_extra or []:
            open(f"{d}/{extra}", "w").close()
        iid = (name.encode().hex() * 4)[:32].ljust(32, "0")
        item = {"Id": iid, "DateCreated": created, "Path": path,
                "MediaSources": [{"Id": iid, "Path": path, "Size": size,
                                  "MediaStreams": streams if streams is not None else [stream(2), stream(3, "ass"), stream(4, "hdmv_pgs_subtitle", text=False)]}]}
        self.fake.films.append({"item": item, "path": path})
        return iid, path

    def run_tool(self, extra_env=None, args=None):
        env = {"NEWER_THAN": "2026-12-16T16:20-08:00", "JELLYFIN_URL": self.fake.url, "API_KEY_FILE": f"{self.tmp.name}/key",
               "EXCLUDE_FILE": f"{self.tmp.name}/exclude", "STATE_DIR": self.state, "CACHE_DIR": self.cache, "LIBRARY_ROOTS": self.movies}
        env.update(extra_env or {})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = sw.main(args or [], env)
        return rc, out.getvalue()

    def ledger(self):
        p = f"{self.state}/ledger.jsonl"
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f]

    # ---- pure helpers
    def test_helpers(self):
        self.assertEqual(sw.guid("A760F5C78B2DFB62687198C200972EF0"), "a760f5c7-8b2d-fb62-6871-98c200972ef0")
        self.assertEqual(sw.cache_file("/c", "a760f5c78b2dfb62687198c200972ef0", 3, "subrip"), "/c/a7/a760f5c7-8b2d-fb62-6871-98c200972ef0/3.srt")
        self.assertTrue(sw.cache_file("/c", "a760f5c78b2dfb62687198c200972ef0", 3, "ass").endswith("/3.ass"))
        self.assertTrue(sw.cache_file("/c", "a760f5c78b2dfb62687198c200972ef0", 3, "mov_text").endswith("/3.srt"))
        # the stamp seen on the lab for a 15 GB film (4.srt.meta): size:ticks
        st = SimpleNamespace(st_size=15302805084, st_mtime_ns=(638393445220000000 - sw.DOTNET_EPOCH_TICKS) * 100)
        self.assertEqual(sw.freshness_stamp(st), "15302805084:638393445220000000")
        self.assertEqual(sw.parse_time("2026-12-17T00:19:26.4315268Z").year, 2026)
        with self.assertRaises(ValueError):
            sw.parse_time("2026-12-16T16:20")  # no offset: refused

    def test_stream_selection(self):
        src = {"MediaStreams": [stream(1), stream(2, "mov_text"), stream(3, "webvtt"), stream(4, "hdmv_pgs_subtitle", text=False),
                                stream(5, "dvd_subtitle", text=False), stream(6, external=True), stream(7, "weird")]}
        take, odd = sw.text_streams(src)
        self.assertEqual([s["index"] for s in take], [1, 2, 3])
        self.assertEqual([s["index"] for s in odd], [7])

    # ---- the tool against the fake Jellyfin
    def test_plan_changes_nothing(self):
        self.film("New")
        rc, out = self.run_tool(args=["--plan"])
        self.assertEqual(rc, 0)
        self.assertIn("WOULD-WARM", out)
        self.assertEqual((self.fake.requests, self.ledger()), ([], []))
        self.assertFalse(os.path.exists(self.cache))

    def test_warms_once_then_idempotent_and_leaves_old_films(self):
        iid, _ = self.film("New")
        self.film("Old", created=OLD)
        rc, out = self.run_tool()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.fake.requests), 1)  # one request fills both text streams (PGS ignored)
        self.assertIn(f"/Videos/{iid}/{iid}/Subtitles/2/0/Stream.vtt", self.fake.requests[0])
        for i, ext in ((2, "srt"), (3, "ass")):
            f = f"{self.cache}/{sw.guid(iid)[:2]}/{sw.guid(iid)}/{i}.{ext}"
            self.assertGreater(os.path.getsize(f), 0)
        led = self.ledger()
        self.assertEqual([r["result"] for r in led], ["done"])
        self.assertEqual(led[0]["streams"], [2, 3])
        rc, out = self.run_tool()  # second run: nothing to do
        self.assertEqual(rc, 0)
        self.assertIn("CACHED", out)
        self.assertEqual(len(self.fake.requests), 1)
        self.assertTrue(all(h.startswith("MediaBrowser ") and KEY in h for h in self.fake.headers))  # key in the header...
        self.assertFalse(any(KEY in r for r in self.fake.requests))  # ...never in a URL (Jellyfin logs URLs)

    def test_changed_file_is_warmed_again(self):
        _, path = self.film("New")
        self.run_tool()
        t = time.time() - 3600  # a re-encode swap gives the file a new mtime: Jellyfin's cache is stale
        os.utime(path, (t, t))
        rc, _ = self.run_tool()
        self.assertEqual((rc, len(self.fake.requests)), (0, 2))

    def test_no_cache_written_fails_loudly(self):
        self.film("New")
        self.fake.write_cache = False
        rc, out = self.run_tool()
        self.assertEqual(rc, 1)
        self.assertIn("FAILED New.mkv: Jellyfin answered but wrote no cache file", out)
        self.assertEqual(self.ledger()[0]["result"], "failed")

    def test_jellyfin_down_fails_loudly(self):
        self.film("New")
        rc, out = self.run_tool({"JELLYFIN_URL": "http://127.0.0.1:1"})
        self.assertEqual(rc, 1)
        self.assertIn("FATAL cannot list films", out)

    def test_empty_track_noted_and_not_retried(self):
        self.film("New", streams=[stream(2)])
        self.fake.empty_track = True
        rc, out = self.run_tool()
        self.assertEqual(rc, 0)
        self.assertIn("EMPTY tracks [2]", out)
        rc, _ = self.run_tool()
        self.assertEqual((rc, len(self.fake.requests)), (0, 1))

    def test_skips_are_logged_and_ledgered(self):
        self.film("Recent", age_s=60)
        self.film("Busy", folder_extra=["Busy.tmp-kf.mkv"])
        self.film("Excluded")
        self.film("Bitmap", streams=[stream(2, "hdmv_pgs_subtitle", text=False)])
        with open(f"{self.tmp.name}/exclude", "w") as f:
            f.write(f"# private list\n{self.movies}/Excluded\n")
        rc, out = self.run_tool()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.fake.requests, [])
        for word in ("SKIP-RECENT", "SKIP-BUSY", "EXCLUDED"):
            self.assertIn(word, out)
        self.assertEqual(sorted(r["result"] for r in self.ledger()), ["skipped-busy", "skipped-recent"])

    def test_time_budget(self):
        self.film("New", size=10**6)
        rc, out = self.run_tool({"MAX_RUN_MINUTES": "1", "ASSUMED_MB_PER_S": "0.0001"})
        self.assertEqual(rc, 0)
        self.assertIn("SKIP-NO-TIME", out)
        self.assertEqual(self.fake.requests, [])

    def test_refusals(self):
        self.film("New")
        self.assertEqual(self.run_tool({"NEWER_THAN": ""})[0], 1)
        self.assertEqual(self.run_tool({"NEWER_THAN": "2026-12-16T16:20"})[0], 1)  # no offset
        self.assertEqual(self.run_tool({"MODE": "oops"})[0], 1)
        self.assertEqual(self.run_tool({"API_KEY_FILE": "/nonexistent"})[0], 1)
        rc, out = self.run_tool({"ENABLED": "false"})
        self.assertEqual((rc, self.fake.requests), (0, []))
        self.assertEqual(self.run_tool({"LIBRARY_ROOTS": "/nonexistent"})[0], 0)  # roots filter: nothing selected
        self.assertEqual(self.fake.requests, [])

    def test_only_ignores_cutoff(self):
        iid, _ = self.film("Old", created=OLD)
        rc, _ = self.run_tool(args=["--only", iid])
        self.assertEqual((rc, len(self.fake.requests)), (0, 1))


if __name__ == "__main__":
    unittest.main(verbosity=1)
