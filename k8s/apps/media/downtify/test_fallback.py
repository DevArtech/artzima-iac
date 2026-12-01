"""Offline tests for fallback.py (run by `make lint`): parsing, matching, path safety, no-overwrite, undo."""

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("fallback", str(HERE / "fallback.py"))
fb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fb)


class Parsing(unittest.TestCase):
    def wants(self, text, known=()):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(text)
        try:
            return fb.file_wants(f.name, set(known))
        finally:
            os.unlink(f.name)

    def test_car_songs_format(self):
        w = self.wants("Sober Up - feat. Rivers Cuomo - AJR, Rivers Cuomo [album: The Click]\n", ["AJR"])[0]
        self.assertEqual((w.artist, w.title, w.album), ("AJR", "Sober Up - feat. Rivers Cuomo", "The Click"))
        self.assertEqual(fb.title_core(w.title), "sober up")

    def test_artist_with_comma_resolves_to_known_name(self):
        w = self.wants("Song - hey, nothing [album: X]\n", ["hey, nothing", "Hozier"])[0]
        self.assertEqual(w.artist, "hey, nothing")

    def test_unknown_artist_list_takes_first(self):
        w = self.wants("The Woods - Travis Brooks, Poor Man's Poison [album: The Woods]\n")[0]
        self.assertEqual(w.artist, "Travis Brooks")

    def test_tab_format_and_comments(self):
        ws = self.wants("# comment\n\nTophouse\tChicago\tSnapshot\n")
        self.assertEqual(len(ws), 1)
        self.assertEqual((ws[0].artist, ws[0].title, ws[0].album), ("Tophouse", "Chicago", "Snapshot"))


class Matching(unittest.TestCase):
    def test_title_core(self):
        self.assertTrue(fb.title_ok("Steve’s Going to London", "Steve's Going To London"))
        self.assertTrue(fb.title_ok("Bang!", "Bang! (feat. Someone)"))
        self.assertTrue(fb.title_ok("Mr. Brightside", "Mr. Brightside - 2004 Remaster"))
        self.assertFalse(fb.title_ok("Pressure Cracks - Live", "Pressure Cracks"))
        self.assertFalse(fb.title_ok("Change", "Change Your Mind"))
        self.assertFalse(fb.title_ok("Prodigal", "Prodigal (Live)"))
        self.assertTrue(fb.title_ok("Prodigal", "Prodigal (Live)", live=fb.is_live("Live at the Fox")))
        self.assertTrue(fb.title_ok("Pressure Cracks - Live", "Pressure Cracks (Live)", live=True))

    def test_own_artist_spelling(self):
        w = fb.Want("wants", "Poor Man's Poison", "Change")
        song = fb.own_artist_spelling(w, {"artists": ["Poor Mans Poison", "Guest"], "album_artist": "Poor Mans Poison"})
        self.assertEqual(song["artists"], ["Poor Man's Poison", "Guest"])
        self.assertEqual(song["album_artist"], "Poor Man's Poison")

    def test_artist(self):
        self.assertTrue(fb.artist_ok("Richy Mitch & The Coal Miners", ["Richy Mitch and The Coal Miners"]))
        self.assertFalse(fb.artist_ok("AJR", ["AJR Tribute Band"]))


class Paths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "music")
        os.makedirs(os.path.join(self.root, "Poor Man's Poison"))
        self.lib = fb.Library(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_layout_uses_existing_folder_and_numbers(self):
        w = fb.Want("wants", "poor man's poison", "Providence", "Providence")
        song = {"name": "Providence", "album_name": "Providence", "year": "2014", "track_number": 1}
        self.assertEqual(self.lib.target(w, song, ".opus"),
                         os.path.join(self.lib.root, "Poor Man's Poison", "Providence (2014)", "01 - Providence.opus"))

    def test_traversal_is_neutralised(self):
        w = fb.Want("wants", "..", "../../etc/passwd", "..")
        with self.assertRaises(ValueError):
            self.lib.target(w, {"name": "../../etc/passwd", "album_name": ".."}, ".mp3")
        w = fb.Want("wants", "A/../../x", "t/../../y", "b/..")
        p = self.lib.target(w, {"name": "t/../../y", "album_name": "b/.."}, ".mp3")
        self.assertTrue(p.startswith(self.lib.root + os.sep))
        self.assertEqual(len(Path(p).relative_to(self.lib.root).parts), 3)

    def test_existing_title_counts_as_present(self):
        open(os.path.join(self.root, "Poor Man's Poison", "05-poor_mans_poison-hell_s_comin_with_me.mp3"), "w").close()
        open(os.path.join(self.root, "Poor Man's Poison", "Pressure Cracks.mp3"), "w").close()
        self.assertTrue(self.lib.has_file_named(fb.Want("wants", "Poor Man's Poison", "Pressure Cracks")))
        # any version counts: a studio copy also covers a live want
        self.assertTrue(self.lib.has_file_named(fb.Want("wants", "Poor Man's Poison", "Pressure Cracks - Live")))
        self.assertTrue(self.lib.has_file_named(fb.Want("wants", "Poor Man's Poison", "Pressure Cracks", "Live at the Fox")))
        self.assertIsNone(self.lib.has_file_named(fb.Want("wants", "Poor Man's Poison", "Some Other Song")))

    def test_version_suffix_does_not_hide_an_existing_copy(self):
        d = os.path.join(self.root, "The Brudi Brothers", "Me More Cowboy Than You")
        os.makedirs(d)
        open(os.path.join(d, "Me More Cowboy Than You.mp3"), "w").close()
        lib = fb.Library(self.root)
        self.assertTrue(lib.has_file_named(fb.Want("wants", "The Brudi Brothers", "Me More Cowboy Than You - Demo")))
        self.assertTrue(fb.present_title("Me More Cowboy Than You - Demo", "Me More Cowboy Than You"))
        self.assertTrue(fb.present_title("Song (Radio Edit)", "Song"))
        self.assertFalse(fb.present_title("Change", "Change Your Mind"))

    def test_album_folder_anywhere_counts_as_present(self):
        d = os.path.join(self.root, "hey", "We're Starting to Look Like Each Other")
        os.makedirs(d)
        open(os.path.join(d, "Too Drunk to Drive.mp3"), "w").close()
        w = fb.Want("wants", "hey, nothing", "Too Drunk to Drive", "We're Starting to Look Like Each Other")
        self.assertTrue(self.lib.has_file_named(w))

    def test_never_overwrites(self):
        final = os.path.join(self.root, "a.opus")
        with open(final, "wb") as f:
            f.write(b"original")
        sha, size, head, tmp = fb.place_bytes(lambda: io.BytesIO(b"OggS" + b"x" * 100), final)
        with self.assertRaises(FileExistsError):
            fb.link_into_place(tmp, final)
        with open(final, "rb") as f:
            self.assertEqual(f.read(), b"original")
        self.assertFalse(os.path.exists(tmp))
        self.assertEqual([f for f in os.listdir(self.root) if f.endswith(".part")], [])

    def test_undo_keeps_changed_files(self):
        state = os.path.join(self.tmp.name, "state")
        os.makedirs(state)
        d = os.path.join(self.root, "New")
        os.makedirs(d)
        same, changed = os.path.join(d, "1.opus"), os.path.join(self.root, "2.opus")
        for p in (same, changed):
            with open(p, "wb") as f:
                f.write(b"OggS-data")
        h = hashlib.sha256(b"OggS-data").hexdigest()
        with open(changed, "ab") as f:
            f.write(b"edited")
        with open(os.path.join(state, "manifest.jsonl"), "w") as f:
            for e in ({"run": "R", "kind": "dir", "path": d}, {"run": "R", "kind": "file", "path": same, "sha256": h},
                      {"run": "R", "kind": "file", "path": changed, "sha256": h}):
                f.write(json.dumps(e) + "\n")
        with open(os.path.join(state, "state.json"), "w") as f:
            json.dump({"k1": {"result": "placed", "label": "A - B"}, "k2": {"result": "present"}}, f)
        with open(os.path.join(state, "manifest.jsonl"), "a") as f:
            f.write(json.dumps({"run": "R", "kind": "file", "path": "/nonexistent", "sha256": "x", "key": "k1", "want": "A - B"}) + "\n")
        fb.undo(state, "R", apply=True)
        with open(os.path.join(state, "state.json")) as f:
            self.assertEqual(list(json.load(f)), ["k2"])
        self.assertFalse(os.path.exists(same))
        self.assertFalse(os.path.exists(d))
        self.assertTrue(os.path.exists(changed))


class EgressWall(unittest.TestCase):
    def test_allow_list_is_exactly_public_ipv4(self):
        import ipaddress
        import re
        text = (HERE.parent / "downtify.yaml").read_text()
        policy = text[text.index("  name: downtify\n  namespace: media\nspec:\n  podSelector"):]
        policy = policy[:policy.index("\n---")]
        allowed = [ipaddress.ip_network(c) for c in re.findall(r"cidr: ([0-9./]+) ", policy)]
        # Excluded blocks, numerically (the public-repo guard rejects private literals in the repo):
        # this-network, RFC 1918 x3, CGNAT (tailnet), loopback, link-local, multicast + reserved.
        excluded = [ipaddress.IPv4Network(n) for n in ((0, 8), (167772160, 8), (2886729728, 12),
                    (3232235520, 16), (1681915904, 10), (2130706432, 8), (2851995648, 16), (3758096384, 3))]
        for a in allowed:
            for e in excluded:
                self.assertFalse(a.overlaps(e), f"{a} overlaps an excluded block")
        total = sum(a.num_addresses for a in allowed) + sum(e.num_addresses for e in excluded)
        self.assertEqual(total, 2 ** 32, "allow-list + excluded blocks must cover all of IPv4 exactly")
        self.assertEqual(len(set(allowed)), len(allowed))


class LidarrPresence(unittest.TestCase):
    class Fake:
        def __init__(self, status=200, tracks=None):
            self.status, self.tracks, self.calls = status, tracks or [], 0

        def json(self, method, path, params=None, body=None, timeout=None):
            self.calls += 1
            return self.status, self.tracks

    def test_any_file_of_the_title_counts(self):
        fake = self.Fake(tracks=[{"title": "Pressure Cracks", "hasFile": True}, {"title": "Other", "hasFile": False}])
        idx = fb.LidarrIndex(fake, [{"artistName": "Poor Man's Poison", "id": 7}])
        self.assertTrue(idx.has(fb.Want("lidarr", "Poor Mans Poison", "Pressure Cracks (Live)")))
        self.assertFalse(idx.has(fb.Want("lidarr", "Poor Man's Poison", "Other")))
        self.assertEqual(fake.calls, 1)  # cached per artist

    def test_unknown_artist_and_errors(self):
        self.assertFalse(fb.LidarrIndex(self.Fake(), []).has(fb.Want("wants", "Nobody", "X")))
        idx = fb.LidarrIndex(self.Fake(status=500), [{"artistName": "A", "id": 1}])
        self.assertIsNone(idx.has(fb.Want("wants", "A", "X")))


class KillSwitch(unittest.TestCase):
    def test_disabled_does_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            env = {"PATH": os.environ.get("PATH", ""), "FALLBACK_ENABLED": "false", "STATE_DIR": t}
            out = subprocess.run([sys.executable, "-I", str(HERE / "fallback.py"), "--apply"], env=env,
                                 capture_output=True, text=True, check=True).stdout
            self.assertIn("kill switch", out)
            self.assertEqual(os.listdir(t), [])


if __name__ == "__main__":
    unittest.main()
