#!/usr/bin/env python3
"""series-sort: make films of one series sort together, in release order (docs/series-sort.md).

Radarr says which TMDb collection each film belongs to. Every film of a collection with 2 or more
films IN JELLYFIN gets the ForcedSortName "<series> <year> <title>". Nothing else is changed.
Stdlib only; runs as the CronJob media/series-sort, or by hand.

    series_sort.py            apply (or only print, with MODE=dry-run)
    series_sort.py --plan     only print what would change
    series_sort.py --undo     clear every ForcedSortName this tool wrote

Exit codes: 0 done (also "nothing to do"), 1 a real error (nothing is guessed or skipped).
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

# The only fields an edit of ForcedSortName may change. UserData changes when somebody watches.
MAY_CHANGE = {"ForcedSortName", "SortName", "Etag", "DateLastSaved", "UserData"}


class Failure(Exception):
    pass


def log(msg):
    print(msg, flush=True)


class Api:
    def __init__(self, base, headers, tries=1, wait=5):
        self.base, self.headers, self.tries, self.wait = base.rstrip("/"), headers, tries, wait

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        headers = dict(self.headers)
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers)
        tries = self.tries if data is None else 1
        for attempt in range(1, tries + 1):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read()
                return json.loads(raw) if raw else None
            except urllib.error.HTTPError as err:
                raise Failure(f"{req.get_method()} {self.base}{path}: HTTP {err.code}") from err
            except (OSError, ValueError) as err:
                # A new pod's first packets can be dropped until its NetworkPolicy is in place.
                if attempt == tries:
                    raise Failure(f"{req.get_method()} {self.base}{path}: {err}") from err
                time.sleep(self.wait)


def series_name(title):
    name = re.sub(r"(\s+-)?(\s+the)?\s+collection\s*$", "", title.strip(), flags=re.I)
    return re.sub(r"^the\s+", "", name, flags=re.I).strip()


def ours(forced, film):
    """Did this tool write `forced`? Its shape is "<series> <year> [<mm> <dd>] <title>"."""
    year = film.get("ProductionYear") or str(film.get("PremiereDate") or "")[:4]
    if year and re.match(rf"^.+ {year} .+$", forced):
        return True
    # the film's year was corrected since: still "... <some year> <this title>"
    return bool(re.match(rf"^.+ (19|20)\d\d( \d\d \d\d)? {re.escape(film['Name'])}$", forced))


def memberships(films, radarr, exclude, assign):
    """{jellyfin id: series name} for every film Radarr (or the operator) puts in a series."""
    by_tmdb = {str(m["tmdbId"]): m for m in radarr if m.get("tmdbId")}
    by_path = {m["movieFile"]["path"]: m for m in radarr if (m.get("movieFile") or {}).get("path")}
    member = {}
    for film in films:
        tmdb = str((film.get("ProviderIds") or {}).get("Tmdb") or "")
        movie = by_tmdb.get(tmdb) or by_path.get(film.get("Path"))
        if movie is None and tmdb not in assign:
            log(f"not in Radarr, so in no series: {film['Name']}")
        if tmdb in assign:
            if assign[tmdb]:
                member[film["Id"]] = series_name(assign[tmdb])
            continue
        coll = (movie or {}).get("collection") or {}
        if coll.get("title") and str(coll.get("tmdbId")) not in exclude:
            member[film["Id"]] = series_name(coll["title"])
    known = {str((f.get("ProviderIds") or {}).get("Tmdb")) for f in films} | {f.get("Path") for f in films}
    for movie in radarr:
        if movie.get("hasFile") and str(movie.get("tmdbId")) not in known \
                and (movie.get("movieFile") or {}).get("path") not in known:
            log(f"in Radarr, not in Jellyfin yet (next library scan): {movie.get('title')}")
    return member


def wanted_names(films, member):
    """{jellyfin id: ForcedSortName} for the films of series with 2+ different films in Jellyfin."""
    series = {}
    for film in films:
        if film["Id"] in member:
            series.setdefault(member[film["Id"]].lower(), []).append(film)
    wanted = {}
    for group in series.values():
        if len({(f.get("ProviderIds") or {}).get("Tmdb") or f["Id"] for f in group}) < 2:
            continue
        dated = []
        for film in group:
            premiere = str(film.get("PremiereDate") or "")[:10]
            year = film.get("ProductionYear") or premiere[:4]
            if not year:
                raise Failure(f"no release year in Jellyfin for series film: {film['Name']}")
            dated.append((int(year), premiere, film))
        years = [y for y, _, _ in dated]
        name = min(member[f["Id"]] for f in group)
        for year, premiere, film in dated:
            key = str(year)
            if years.count(year) > 1:
                # Same year: the full premiere date decides, then the title.
                if not premiere.startswith(key):
                    raise Failure(f"{name}: two films of {year}, and no premiere date in that year "
                                  f"for {film['Name']}")
                # Spaces, not hyphens: Jellyfin deletes "-" from sort names, which would turn the
                # date into one big number that sorts after every later year.
                key = premiere.replace("-", " ")
            wanted[film["Id"]] = f"{name} {key} {film['Name']}"
    return wanted


def plan(films, wanted):
    """[(film, new ForcedSortName or "")]; "" clears a name of ours that no longer applies."""
    changes = []
    for film in films:
        have = film.get("ForcedSortName") or ""
        want = wanted.get(film["Id"], "")
        if have == want:
            continue
        if have and not ours(have, film):
            log(f"hand-set sort title, left alone: {film['Name']} = {have!r}")
            continue
        changes.append((film, want))
    return changes


def get_item(jf, item_id, user):
    return jf.call(f"/Items/{item_id}?userId={user}")


def write(jf, item_id, user, forced):
    before = get_item(jf, item_id, user)
    body = dict(before, ForcedSortName=forced)
    jf.call(f"/Items/{item_id}", body)
    after = get_item(jf, item_id, user)
    changed = sorted(k for k in (set(before) | set(after)) - MAY_CHANGE if before.get(k) != after.get(k))
    if (after.get("ForcedSortName") or "") != forced:
        raise Failure(f"Jellyfin did not keep the sort title of {before['Name']}")
    if changed:
        raise Failure(f"writing {before['Name']} also changed {', '.join(changed)}; stopped")


def load_films(jf):
    users = jf.call("/Users")
    admins = sorted((u for u in users if u["Policy"]["IsAdministrator"]), key=lambda u: u["Name"])
    if not admins:
        raise Failure("Jellyfin returned no administrator user")
    user = admins[0]["Id"]
    listed = jf.call(f"/Items?IncludeItemTypes=Movie&Recursive=true&userId={user}")["Items"]
    if not listed:
        raise Failure("Jellyfin returned no films")
    return user, [get_item(jf, f["Id"], user) for f in listed]


def run(argv, env, radarr_api=None, jf=None):
    if set(argv) - {"--plan", "--undo"}:
        raise Failure(f"unknown argument: {' '.join(argv)}")
    enabled = env.get("ENABLED", "true")
    if enabled != "true":
        log("disabled (ENABLED is not \"true\"): nothing done")
        return 0
    mode = env.get("MODE", "apply")
    if mode not in ("apply", "dry-run"):
        raise Failure(f"MODE must be apply or dry-run, not {mode!r}")
    dry = "--plan" in argv or mode == "dry-run"
    exclude = set(env.get("EXCLUDE_COLLECTIONS", "").replace(",", " ").split())
    assign = json.loads(env.get("ASSIGN") or "{}")

    def key(name):
        value = env.get(name, "").strip()
        if not value:
            raise Failure(f"{name} is empty")
        return value

    jf = jf or Api(env["JELLYFIN_URL"], {"Authorization": f'MediaBrowser Token="{key("JELLYFIN_API_KEY")}"'}, tries=6)
    user, films = load_films(jf)
    if "--undo" in argv:
        changes = [(f, "") for f in films if f.get("ForcedSortName") and ours(f["ForcedSortName"], f)]
    else:
        radarr_api = radarr_api or Api(env["RADARR_URL"], {"X-Api-Key": key("RADARR_API_KEY")}, tries=6)
        radarr = radarr_api.call("/api/v3/movie")
        # An empty answer must never look like "no series any more" (that would clear every name).
        if not radarr or not any(m.get("collection") for m in radarr):
            raise Failure("Radarr returned no films, or no film with a collection")
        changes = plan(films, wanted_names(films, memberships(films, radarr, exclude, assign)))

    for film, forced in changes:
        log(f"{'would change' if dry else 'change'}: {film['Name']}: "
            f"{film.get('SortName')!r} -> {forced!r}" if forced else
            f"{'would clear' if dry else 'clear'}: {film['Name']}: {film.get('ForcedSortName')!r}")
        if not dry:
            write(jf, film["Id"], user, forced)
    log(f"{len(films)} films, {len(changes)} {'to change (nothing written)' if dry else 'changed'}")
    return 0


def main():
    try:
        return run(sys.argv[1:], os.environ)
    except Failure as err:
        log(f"FAILED: {err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
