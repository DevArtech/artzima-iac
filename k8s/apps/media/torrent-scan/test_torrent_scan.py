"""Offline tests for torrent_scan.py (run by `make lint`): only clean torrents become visible, every
failure holds, nothing is lost. Real files, the real scan script (sabnzbd/clamav-scan.py) and a fake
clamd on a TCP port; only qBittorrent is a stub."""

import contextlib
import importlib.util
import io
import os
import pathlib
import re
import socketserver
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error

HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ts = load("torrent_scan", HERE / "torrent_scan.py")
BAD = b"PRETEND-VIRUS"


class FakeClamd(socketserver.ThreadingTCPServer):
    """PING + INSTREAM. `mode`: ok | hangup (closes in the middle of a scan) | garbage."""
    allow_reuse_address = daemon_threads = True
    mode = "ok"

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            cmd = b""
            while not cmd.endswith(b"\0"):
                cmd += self.rfile.read(1)
            if cmd == b"zPING\0":
                return self.wfile.write(b"PONG\0")
            data = b""
            while n := struct.unpack("!L", self.rfile.read(4))[0]:
                data += self.rfile.read(n)
            if self.server.mode == "hangup":
                return None
            if self.server.mode == "garbage":
                return self.wfile.write(b"INSTREAM size limit exceeded. ERROR\0")
            self.wfile.write(b"stream: Test-Sig FOUND\0" if BAD in data else b"stream: OK\0")


class FakeQbt:
    def __init__(self):
        self.t, self.f, self.calls = {}, {}, []
        self.move_error = False

    def torrents(self):
        return [dict(t) for t in self.t.values()]

    def one(self, h):
        return self.t.get(h)

    def files(self, h):
        return self.f[h]

    def stop(self, h):
        self.calls.append(("stop", h))
        self.t[h]["state"] = "stoppedUP"

    def set_location(self, h, path):
        self.calls.append(("move", h))
        if self.move_error:
            raise urllib.error.HTTPError("http://q/api/v2/torrents/setLocation", 409, "no", {}, None)
        for top in {f["name"].split("/")[0] for f in self.f[h]}:
            os.rename(pathlib.Path(self.t[h]["save_path"]) / top, pathlib.Path(path) / top)
        self.t[h]["save_path"] = path

    def add_tags(self, h, tags):
        self.t[h]["tags"] = ",".join(sorted(ts.tags_of(self.t[h]) | set(tags.split(","))))

    def remove_tags(self, h, tags):
        self.t[h]["tags"] = ",".join(sorted(ts.tags_of(self.t[h]) - set(tags.split(","))))


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = pathlib.Path(os.path.realpath(self.tmp.name))
        (self.data / "torrents/music").mkdir(parents=True)
        self.start_clamd()
        self.now = 1000.0
        self.qbt = FakeQbt()
        self.log = io.StringIO()
        out = contextlib.redirect_stdout(self.log)
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        self.gate = self.new_gate()

    def start_clamd(self):
        self.clamd = FakeClamd(("127.0.0.1", 0), FakeClamd.Handler)
        threading.Thread(target=self.clamd.serve_forever, daemon=True).start()
        self.addCleanup(self.stop_clamd)
        self.scanner = load("clamav_scan", HERE.parent / "sabnzbd/clamav-scan.py")
        self.scanner.HOST, self.scanner.PORT = "127.0.0.1", self.clamd.server_address[1]

    def stop_clamd(self):
        if self.clamd:
            self.clamd.shutdown()
            self.clamd.server_close()
            self.clamd = None

    def new_gate(self):
        return ts.Gate(self.qbt, self.scanner, str(self.data), since=100, settle=60, retry=300, forget=3600,
                       move_wait=0, clock=lambda: self.now)

    def add(self, h, files, cat="music", top="Album", **kw):
        """files: {name below the top folder: content}; top=None: the names as they are."""
        entries = []
        for name, content in files.items():
            rel = f"{top}/{name}" if top else name
            p = self.data / "torrents" / cat / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
            entries.append({"name": rel, "size": len(content), "progress": 1, "priority": 1})
        self.qbt.f[h] = entries
        self.qbt.t[h] = {"hash": h, "name": top or "x", "category": cat, "state": "stalledUP", "progress": 1,
                         "amount_left": 0, "added_on": 200, "tags": "", "save_path": f"{self.data}/torrents/{cat}",
                         **kw}

    def passes(self, *seconds):
        for s in seconds or (0, 61):
            self.now += s
            self.gate.run_once()

    def visible(self):
        out = self.data / "torrents-scanned"
        return sorted(str(p.relative_to(out)) for p in out.rglob("*")
                      if p.is_file() and p.relative_to(out).parts[0] != ".state")

    def held(self, h, verdict="error"):
        self.assertEqual(self.visible(), [])
        self.assertEqual(self.gate.ledger[h]["verdict"], verdict)
        self.assertIn(f'verdict="{verdict}"', self.gate.metrics())

    # ---- clean
    def test_clean_is_linked_after_settling(self):
        self.add("a" * 40, {"1.flac": b"fLaC1", "cd/2.flac": b"fLaC2"})
        self.passes(0, 30)
        self.assertEqual(self.visible(), [])
        self.passes(31)
        self.assertEqual(self.visible(), ["music/Album/1.flac", "music/Album/cd/2.flac"])
        raw, link = (self.data / d / "music/Album/1.flac" for d in ("torrents", "torrents-scanned"))
        self.assertTrue(raw.samefile(link))  # a hardlink: seeding goes on from the same bytes
        self.assertEqual(self.qbt.t["a" * 40]["tags"], "scan-clean")
        self.assertEqual(self.qbt.calls, [])

    def test_single_file_torrent(self):
        self.add("a" * 40, {"Song.flac": b"fLaC"}, top=None)
        self.passes()
        self.assertEqual(self.visible(), ["music/Song.flac"])

    def test_only_wanted_files_are_linked(self):
        self.add("a" * 40, {"1.flac": b"fLaC", "setup.exe": BAD})
        self.qbt.f["a" * 40][1].update(priority=0, progress=0)
        (self.data / "torrents/music/Album/planted.txt").write_bytes(b"not in the torrent")
        self.passes()
        self.assertEqual(self.visible(), ["music/Album/1.flac"])

    def test_not_repeated_after_an_import_moved_the_links(self):
        self.add("a" * 40, {"1.flac": b"fLaC"})
        self.passes()
        os.rename(self.data / "torrents-scanned/music/Album", self.data / "library")
        self.gate = self.new_gate()  # also after a restart
        self.passes(0, 61, 400, 400)
        self.assertEqual(self.visible(), [])

    # ---- infected
    def test_infected_is_stopped_and_quarantined(self):
        h = "b" * 40
        self.add(h, {"1.flac": b"fLaC", "readme.txt": BAD})
        self.passes()
        self.held(h, "infected")
        self.assertEqual(self.qbt.calls, [("stop", h), ("move", h)])
        q = self.data / "torrents/quarantine"
        (folder,) = [p for p in q.iterdir() if p.is_dir()]
        self.assertEqual((folder / "Album/readme.txt").read_bytes(), BAD)  # moved, not deleted
        self.assertIn("Test-Sig", (q / (folder.name + ".txt")).read_text())
        self.assertIn('signature="Test-Sig"', self.gate.metrics())
        self.assertEqual(self.qbt.t[h]["tags"], "scan-infected")
        self.gate = self.new_gate()  # and it stays that way
        self.passes(0, 400, 400)
        self.held(h, "infected")
        self.assertEqual(len(self.qbt.calls), 2)

    def test_infected_but_move_fails_stays_hidden_and_is_retried(self):
        h = "b" * 40
        self.add(h, {"readme.txt": BAD})
        self.qbt.move_error = True
        self.passes()
        self.held(h, "infected")
        self.qbt.move_error = False
        self.passes(301)
        self.held(h, "infected")
        self.assertTrue(self.gate.ledger[h]["quarantined"])

    def test_infected_wins_over_unreadable(self):
        h = "b" * 40
        self.add(h, {"a.txt": BAD, "b.txt": b"x"})
        self.scanner_breaks_on("b.txt")
        self.passes()
        self.held(h, "infected")

    def test_disguised_media_is_scanned_whole(self):
        self.scanner.HEAD_MIB = 0  # a real header would send nothing at all here
        self.add("b" * 40, {"movie.mkv": b"MZ" + BAD})
        self.passes()
        self.held("b" * 40, "infected")

    # ---- every failure holds, and recovers by itself
    def scanner_breaks_on(self, name):
        real = self.scanner.scan_file

        def broken(path):
            if path.name == name:
                raise PermissionError(13, "Permission denied")
            return real(path)
        self.scanner.scan_file = broken
        return real

    def test_clamd_down_holds_then_recovers(self):
        h = "c" * 40
        self.add(h, {"1.flac": b"fLaC"})
        self.stop_clamd()
        self.passes()
        self.held(h)
        self.assertIn("clamd not reachable", self.gate.ledger[h]["why"])
        self.assertEqual(self.qbt.t[h]["tags"], "scan-error")
        self.start_clamd()
        self.gate.scanner = self.scanner
        self.passes(301)
        self.assertEqual(self.visible(), ["music/Album/1.flac"])
        self.assertEqual(self.qbt.t[h]["tags"], "scan-clean")

    def test_clamd_dies_or_refuses_during_the_scan(self):
        for mode in ("hangup", "garbage"):
            with self.subTest(mode):
                self.clamd.mode = mode
                h = mode[0] * 40
                self.add(h, {"1.flac": b"fLaC"}, top=mode)
                self.passes()
                self.held(h)

    def test_unreadable_file(self):
        self.add("c" * 40, {"1.flac": b"fLaC", "2.flac": b"fLaC"})
        self.scanner_breaks_on("2.flac")
        self.passes()
        self.held("c" * 40)

    def test_missing_short_or_linked_file(self):
        album = self.data / "torrents/music/Album"
        for i, act in enumerate((lambda f: f.unlink(), lambda f: f.write_bytes(b"f"),
                                 lambda f: (f.unlink(), f.symlink_to("/etc/passwd")))):
            with self.subTest(i):
                h = str(i) * 40
                self.add(h, {"1.flac": b"fLaC"})
                act(album / "1.flac")
                self.passes()
                self.held(h)
                (album / "1.flac").unlink(missing_ok=True)
                del self.qbt.t[h]

    def test_changed_during_the_scan(self):
        self.add("c" * 40, {"1.flac": b"fLaC"})
        real = self.scanner.scan_file

        def scan_and_change(path):
            verdict = real(path)
            os.utime(path, (1, 1))
            return verdict
        self.scanner.scan_file = scan_and_change
        self.passes()
        self.held("c" * 40)

    def test_unsafe_names_and_paths(self):
        for i, change in enumerate(({"name": "../../media/x"}, {"name": "/etc/passwd"}, {"name": "a/../b"})):
            with self.subTest(change):
                h = str(i) * 40
                self.add(h, {"1.flac": b"fLaC"})
                self.qbt.f[h][0].update(change)
                self.passes()
                self.held(h)
                del self.qbt.t[h]
        self.add("d" * 40, {"1.flac": b"fLaC"}, save_path=f"{self.data}/media")
        self.passes()
        self.held("d" * 40)

    def test_no_wanted_files_or_no_top_folder(self):
        self.add("c" * 40, {"1.flac": b"fLaC"})
        self.qbt.f["c" * 40][0]["priority"] = 0
        self.add("d" * 40, {"1.flac": b"fLaC", "2.flac": b"fLaC"}, top=None)
        self.passes()
        self.held("c" * 40)
        self.held("d" * 40)

    def test_unfinished_and_unknown_states_do_nothing(self):
        for i, state in enumerate(("downloading", "stalledDL", "checkingUP", "moving", "missingFiles", "error", "new")):
            self.add(str(i) * 40, {"1.flac": b"fLaC"}, top=state, state=state)
        self.passes(0, 61, 400)
        self.assertEqual((self.visible(), self.gate.ledger), ([], {}))

    def test_qbittorrent_down_ends_the_pass(self):
        def down():
            raise urllib.error.URLError("refused")
        self.qbt.torrents = down
        with self.assertRaises(urllib.error.URLError):
            self.gate.run_once()

    def test_damaged_ledger_is_never_replaced(self):
        self.gate.ledger_file.write_text("{")
        with self.assertRaises(ValueError):
            self.new_gate()
        self.assertEqual(self.gate.ledger_file.read_text(), "{")

    # ---- existing torrents, rescans, clean-up
    def test_older_torrents_are_not_touched_unless_asked(self):
        h = "e" * 40
        self.add(h, {"readme.txt": BAD}, added_on=50)
        self.passes(0, 61, 400)
        self.assertEqual((self.qbt.calls, self.qbt.t[h]["tags"], self.gate.ledger), ([], "", {}))
        self.qbt.t[h]["tags"] = "rescan"
        self.passes()
        self.held(h, "infected")

    def test_rescan_releases_a_false_positive(self):
        h = "b" * 40
        self.add(h, {"readme.txt": BAD})
        self.passes()
        self.held(h, "infected")
        self.scanner.scan_file = lambda path: ("OK", "")  # new signatures
        self.qbt.add_tags(h, "rescan")
        self.passes()
        self.assertEqual(len(self.visible()), 1)
        self.assertRegex(self.visible()[0], r"^quarantine/\d{8}T\d{6}Z_Album/Album/readme.txt$")
        self.assertEqual(self.qbt.t[h]["tags"], "scan-clean")

    def test_rescan_takes_a_release_back(self):
        h = "a" * 40
        self.add(h, {"1.txt": BAD})
        real, self.scanner.scan_file = self.scanner.scan_file, lambda path: ("OK", "")
        self.passes()
        self.assertEqual(len(self.visible()), 1)
        self.scanner.scan_file = real
        self.qbt.add_tags(h, "rescan")
        self.passes()
        self.held(h, "infected")

    def test_same_path_of_two_torrents(self):
        self.add("a" * 40, {"1.flac": b"fLaC"})
        self.passes()
        self.add("d" * 40, {"1.flac": b"fLaC"})
        self.passes()
        self.assertEqual(self.gate.ledger["d" * 40]["verdict"], "error")
        self.assertEqual(self.gate.ledger["a" * 40]["verdict"], "clean")

    def test_removed_torrent_links_go_but_no_data_is_lost(self):
        self.add("a" * 40, {"1.flac": b"fLaC1", "2.flac": b"fLaC2"})
        self.passes()
        os.link(self.data / "torrents-scanned/music/Album/1.flac", self.data / "library.flac")
        for f in (self.data / "torrents/music/Album").iterdir():  # removed with its files
            f.unlink()
        del self.qbt.t["a" * 40]
        self.passes(0, 100)
        self.assertEqual(len(self.visible()), 2)  # not at once: qBittorrent may only be starting
        self.passes(3600)
        self.assertEqual((self.visible(), self.gate.ledger), ([], {}))
        self.assertEqual((self.data / "library.flac").read_bytes(), b"fLaC1")
        (kept,) = (self.data / ".recycle/torrent-scan").iterdir()  # the last name of 2.flac
        self.assertEqual(kept.read_bytes(), b"fLaC2")

    def test_retire_refuses_paths_outside(self):
        with self.assertRaises(ValueError):
            self.gate.retire(self.data / "torrents")


class Manifests(unittest.TestCase):
    """The other half of "fail closed": the arrs can't see /data/torrents, and look in the scanned tree."""

    def test_raw_folder_is_masked_in_every_arr(self):
        for app in ("sonarr", "radarr", "lidarr"):
            text = (HERE.parent / f"{app}.yaml").read_text()
            self.assertRegex(text, re.compile(
                r"^      torrents-mask:.*\n        type: emptyDir.*\n(?:        sizeLimit: .*\n)?"
                r"        globalMounts:\n          - path: /data/torrents\n            readOnly: true$", re.M), app)

    def test_path_mapping_is_wired_and_idempotent(self):
        wire = load("wire", HERE.parent / "wiring/wire.py")

        class Api:
            name, prefix, items = "x", "/api/v3", []

            def get(self, path):
                return [dict(m) for m in self.items]

            def post(self, path, body):
                self.items.append({**body, "id": 7})

            def put(self, path, body):
                self.items = [body]

        api = Api()
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                wire.ensure_path_mapping(api, "qbt", "/data/torrents", "/data/torrents-scanned")
            self.assertEqual(len(api.items), 1)
            api.items[0]["localPath"] = "/data/torrents/"  # somebody opened the gate by hand
            wire.ensure_path_mapping(api, "QBT", "/data/torrents", "/data/torrents-scanned")
        self.assertEqual([(m["remotePath"], m["localPath"]) for m in api.items],
                         [("/data/torrents/", "/data/torrents-scanned/")])


if __name__ == "__main__":
    unittest.main()
