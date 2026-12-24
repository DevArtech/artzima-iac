#!/usr/bin/env python3
"""Offline tests of series_sort.py against a fake Jellyfin and Radarr (no network)."""
import contextlib
import io
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import series_sort as s  # noqa: E402


def film(i, name, year, premiere=None, **extra):
    return dict({"Id": i, "Name": name, "ProductionYear": year, "SortName": name.lower(),
                 "PremiereDate": premiere or f"{year}-06-01T00:00:00Z", "ProviderIds": {"Tmdb": i},
                 "Path": f"/data/media/movies/{i}.mkv", "Genres": ["Horror"], "Etag": "a"}, **extra)


def movie(i, collection=None, **extra):
    coll = {"title": collection, "tmdbId": "c-" + collection.replace(" ", "")} if collection else None
    return dict({"tmdbId": i, "title": i, "hasFile": True, "collection": coll}, **extra)


def jellyfin_sortname(name):
    """What Jellyfin 12.4 makes of a ForcedSortName (seen on the live server, default settings)."""
    name = name.lower()
    for ch in ",&-{}'":
        name = name.replace(ch, "")
    for ch in ".+%":
        name = name.replace(ch, " ")
    name = re.sub(r"^(the|a|an) | (the|a|an)(?= )", "", name)
    return re.sub(r"\d+", lambda m: m.group().zfill(10), name)


class FakeJellyfin:
    def __init__(self, films, damage=None, ignore=False):
        self.films = {f["Id"]: dict(f) for f in films}
        self.posts, self.damage, self.ignore = [], damage, ignore

    def call(self, path, body=None):
        if body is not None:
            item = path.split("/")[2]
            self.posts.append(item)
            if not self.ignore:
                self.films[item] = dict(body, Etag="b")
            if self.damage:
                self.films[item][self.damage] = []
            return None
        if path == "/Users":
            return [{"Id": "u", "Name": "admin", "Policy": {"IsAdministrator": True}}]
        if path.startswith("/Items?"):
            return {"Items": list(self.films.values())}
        return dict(self.films[path.split("/")[2].split("?")[0]])


class FakeRadarr:
    def __init__(self, movies):
        self.movies = movies

    def call(self, path):
        return self.movies


FILMS = [film("1", "The Haunting", 2013), film("2", "The First Haunting", 2018),
         film("3", "Lonely", 2001), film("4", "Solo Sequel", 2002)]
RADARR = [movie("1", "The Haunting Collection"), movie("2", "The Haunting Collection"),
          movie("3"), movie("4", "Solo Collection")]


def run(films, radarr, argv=(), env=None, **kw):
    jf = films if isinstance(films, FakeJellyfin) else FakeJellyfin(films, **kw)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = s.run(list(argv), env or {}, FakeRadarr(radarr), jf)
    assert code == 0
    return jf, out.getvalue()


def forced(jf):
    return {i: f["ForcedSortName"] for i, f in jf.films.items() if f.get("ForcedSortName")}


class SeriesSort(unittest.TestCase):
    def test_names(self):
        for title, want in [("The Purge Collection", "Purge"), ("Thing - Collection", "Thing"),
                            ("Matrix - The Collection", "Matrix"), ("Love Trilogy", "Love Trilogy")]:
            self.assertEqual(s.series_name(title), want)

    def test_only_series_of_two_change_and_second_run_changes_nothing(self):
        jf, _ = run(FILMS, RADARR)
        self.assertEqual(forced(jf), {"1": "Haunting 2013 The Haunting", "2": "Haunting 2018 The First Haunting"})
        jf.posts.clear()
        _, out = run(jf, RADARR)
        self.assertEqual(jf.posts, [])
        self.assertIn("0 changed", out)

    def test_same_year_uses_premiere_date_even_against_title_order(self):
        films = [film("1", "Alpha", 2026, "2026-12-15"), film("2", "Zulu", 2026, "2026-06-23"),
                 film("3", "Mid", 2027), film("4", "Old", 2025)]
        jf, _ = run(films, [movie(i, "K Collection") for i in "1234"])
        names = forced(jf)
        self.assertEqual(sorted(names, key=lambda i: jellyfin_sortname(names[i])), ["4", "2", "1", "3"])
        self.assertEqual(names["2"], "K 2026 06 23 Zulu")
        self.assertEqual(names["3"], "K 2027 Mid")

    def test_missing_dates_fail(self):
        with self.assertRaises(s.Failure):
            run([film("1", "A", None, PremiereDate=None), film("2", "B", 2000)], RADARR)

    def test_not_in_jellyfin_yet_does_not_count_and_does_not_fail(self):
        jf, out = run(FILMS[:1], RADARR)
        self.assertEqual(forced(jf), {})
        self.assertIn("not in Jellyfin yet", out)

    def test_match_by_path_without_tmdb_id(self):
        films = [dict(FILMS[0], ProviderIds={}), FILMS[1]]
        radarr = [movie("9", "The Haunting Collection", movieFile={"path": films[0]["Path"]}), RADARR[1]]
        jf, _ = run(films, radarr)
        self.assertEqual(len(forced(jf)), 2)

    def test_hand_set_name_is_kept_and_stale_own_name_is_cleared(self):
        films = [dict(FILMS[0], ForcedSortName="aaa first"), FILMS[1],
                 dict(FILMS[3], ForcedSortName="Solo 2002 Solo Sequel")]
        jf, out = run(films, RADARR)
        self.assertEqual(forced(jf), {"1": "aaa first", "2": "Haunting 2018 The First Haunting"})
        self.assertIn("left alone", out)

    def test_own_name_survives_a_renamed_title_or_year(self):
        self.assertTrue(s.ours("Haunting 2013 Old Title", FILMS[0]))
        self.assertTrue(s.ours("Haunting 2012 The Haunting", FILMS[0]))
        self.assertTrue(s.ours("Haunting 2012 06 01 The Haunting", FILMS[0]))

    def test_film_removed_from_radarr_leaves_its_series(self):
        films = [dict(FILMS[0], ForcedSortName="Haunting 2013 The Haunting"), FILMS[1]]
        jf, out = run(films, RADARR[1:])
        self.assertEqual(forced(jf), {})
        self.assertIn("in no series: The Haunting", out)

    def test_exclude_and_assign(self):
        jf, _ = run(FILMS, RADARR, env={"EXCLUDE_COLLECTIONS": "c-TheHauntingCollection",
                                        "ASSIGN": '{"3": "Solo", "4": "Solo"}'})
        self.assertEqual(sorted(forced(jf)), ["3", "4"])

    def test_dry_run_and_disabled_write_nothing(self):
        for argv, env in [(["--plan"], {}), ([], {"MODE": "dry-run"}), ([], {"ENABLED": "false"})]:
            jf, _ = run(FILMS, RADARR, argv, env)
            self.assertEqual(jf.posts, [])

    def test_undo(self):
        jf, _ = run(FILMS, RADARR)
        run(jf, RADARR, ["--undo"])
        self.assertEqual(forced(jf), {})

    def test_failures_are_loud(self):
        for kw in ({"damage": "Genres"}, {"ignore": True}):
            jf = FakeJellyfin(FILMS, **kw)
            with self.assertRaises(s.Failure):
                run(jf, RADARR)
            self.assertEqual(len(jf.posts), 1, "stops at the first bad write")
        for films, radarr in [([], RADARR), (FILMS, []), (FILMS, [movie("1")])]:
            with self.assertRaises(s.Failure):
                run(films, radarr)
        with self.assertRaises(s.Failure):
            run(FILMS, RADARR, env={"MODE": "aply"})


if __name__ == "__main__":
    unittest.main()
