"""downtify-fallback: songs Lidarr could not find, fetched through Downtify (docs/downtify.md).

Runs as the CronJob media/downtify-fallback (k8s/apps/media/downtify-fallback.yaml). Stdlib only.

What one run does:
  1. Kill switch: FALLBACK_ENABLED must be "true" (ConfigMap downtify-fallback-control).
  2. Wants: (a) Lidarr wanted/missing, monitored albums only, whose last search is older than
     FALLBACK_MIN_AGE_DAYS: every track without a file; (b) optional extra lines in WANTS_FILE
     (ConfigMap downtify-fallback-wants, created by hand, not in git), one song per line:
     "Title - Artist [album: Album]" or "Artist<TAB>Title<TAB>Album".
  3. Skips what the library already has IN ANY VERSION (Jellyfin, Lidarr's track files and file
     names; if Jellyfin or Lidarr can't answer, the song is not fetched), what
     was placed before, and what failed FALLBACK_MAX_ATTEMPTS times or within FALLBACK_RETRY_DAYS.
  4. Finds the recording: Deezer metadata through Downtify's Finder (exact artist + title, album
     preferred; then track number and year from the album), else Downtify's YouTube Music search.
  5. dry-run (default): prints the plan, changes nothing. apply: at most FALLBACK_LIMIT songs:
     Downtify downloads into its own staging emptyDir; this Job copies the file into
       LIBRARY_ROOT/<Artist>/<Album> (<Year>)/<NN> - <Title>.<ext>
     NEVER overwriting (hard link of a private temp file = atomic create-if-absent), adds
     cover.jpg if the folder has none, deletes the staged copy, then asks Lidarr to rescan the
     artist folders (RescanFolders) and Jellyfin to scan the music library.
  6. Every placed file goes to STATE_DIR/manifest.jsonl (with sha256) and the run log
     STATE_DIR/runs/<run>.log. Undo one run:  fallback.py --undo <run>  (removes only files whose
     sha256 is unchanged, then the folders it created if they are empty).

Never prints a secret. No dollar signs in this file: Flux postBuild substitution.
"""

import argparse
import datetime as dt
import hashlib
import http.cookiejar
import json
import os
import re
import secrets as pysecrets
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

AUDIO_EXT = {".opus", ".ogg", ".m4a", ".mp3", ".flac", ".webm", ".aac", ".wav"}
AUDIO_MAGIC = (b"OggS", b"ID3", b"fLaC", b"RIFF", b"\x1aE\xdf\xa3")  # + ISO BMFF 'ftyp' at 4
BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
FEAT = re.compile(r"\s*[\(\[]\s*(feat\.?|ft\.?|featuring|with)\s[^\)\]]*[\)\]]", re.I)
FEAT_DASH = re.compile(r"\s+-\s+(feat\.?|ft\.?|featuring|with)\s.*", re.I)
REMASTER = re.compile(r"\s*([\(\[][^\)\]]*remaster[^\)\]]*[\)\]]|-\s+[^-]*remaster.*)", re.I)
NOW = dt.datetime.now(dt.timezone.utc)


# ----------------------------------------------------------------------------- helpers

def env(name, default=""):
    return os.environ.get(name, default).strip()


def norm(text):
    text = re.sub("['\u2018\u2019\u02bc`]", "", str(text or ""))  # Steve's == Steve\u2019s == Steves
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = text.replace("&", " and ").casefold()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def title_core(title):
    t = FEAT.sub("", str(title or ""))
    t = FEAT_DASH.sub("", t)
    t = REMASTER.sub("", t)
    return norm(t)


def title_base(title):
    """The title without ANY version suffix: "(Demo)", "- Demo", "[Live]", "- Radio Edit"...
    Used only to decide "already in the library": there, a false match only skips a song,
    while a miss would add a duplicate."""
    t = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", str(title or ""))
    t = re.split(r"\s+-\s+", t)[0]
    return norm(t)


def present_title(want_title, have_title):
    return title_ok(want_title, have_title) or (title_base(want_title) and title_base(want_title) == title_base(have_title))


def safe_part(text, limit=120):
    t = BAD_CHARS.sub("", str(text or ""))
    t = " ".join(t.split()).strip(" .")
    return t[:limit].strip(" .")


def parse_time(value):
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


class Log:
    def __init__(self, path):
        self.path = path
        self.lines = []

    def __call__(self, *parts):
        line = " ".join(str(p) for p in parts)
        print(line, flush=True)
        self.lines.append(line)

    def save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("\n".join(self.lines) + "\n")


class Http:
    """JSON over HTTP with an optional cookie session and fixed headers."""

    def __init__(self, base, headers=None, cookies=False, timeout=60):
        self.base = base.rstrip("/")
        self.headers = headers or {}
        self.timeout = timeout
        handlers = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())] if cookies else []
        self.op = urllib.request.build_opener(*handlers)

    def raw(self, method, path, params=None, body=None, timeout=None):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None if body is None else json.dumps(body).encode()
        hdrs = {"Accept": "application/json", **self.headers}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        return self.op.open(req, timeout=timeout or self.timeout)

    def json(self, method, path, params=None, body=None, timeout=None):
        try:
            with self.raw(method, path, params, body, timeout) as r:
                payload = r.read()
                return r.status, (json.loads(payload) if payload else None)
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read() or b"null")
            except ValueError:
                detail = None
            return e.code, detail


# ----------------------------------------------------------------------------- wants

class Want:
    def __init__(self, source, artist, title, album="", year="", track=None, artist_dir="",
                 lidarr_artist_id=None, duration_s=None, key=None):
        self.source = source
        self.artist = artist.strip()
        self.title = title.strip()
        self.album = (album or "").strip()
        self.year = str(year or "").strip()[:4]
        self.track = track
        self.artist_dir = artist_dir
        self.lidarr_artist_id = lidarr_artist_id
        self.duration_s = duration_s
        self.key = key or "wants:" + "|".join(norm(x) for x in (self.artist, self.title, self.album))

    def label(self):
        album = f" [album: {self.album}]" if self.album else ""
        return f"{self.artist} - {self.title}{album}"


def lidarr_wants(lidarr, min_age_days, log):
    wants, page = [], 1
    while True:
        status, data = lidarr.json("GET", "/api/v1/wanted/missing", {
            "page": page, "pageSize": 200, "monitored": "true", "includeArtist": "true",
            "sortKey": "releaseDate", "sortDirection": "descending"})
        if status != 200 or not isinstance(data, dict):
            raise RuntimeError(f"Lidarr wanted/missing: HTTP {status}")
        records = data.get("records") or []
        for album in records:
            searched = parse_time(album.get("lastSearchTime"))
            released = parse_time(album.get("releaseDate"))
            name = f"{album.get('artist', {}).get('artistName')} - {album.get('title')}"
            if searched is None:
                log("  lidarr: skip (never searched yet):", name)
                continue
            if NOW - searched < dt.timedelta(days=min_age_days):
                log(f"  lidarr: skip (searched {searched:%Y-%m-%d}, < {min_age_days} d ago):", name)
                continue
            if released and released > NOW:
                continue
            artist = album.get("artist") or {}
            st, tracks = lidarr.json("GET", "/api/v1/track", {"albumId": album["id"]})
            if st != 200:
                log("  lidarr: tracks failed for", name, "HTTP", st)
                continue
            for t in tracks or []:
                if t.get("hasFile"):
                    continue
                num = t.get("absoluteTrackNumber") or (int(t["trackNumber"]) if str(t.get("trackNumber", "")).isdigit() else None)
                wants.append(Want(
                    "lidarr", artist.get("artistName", ""), t.get("title", ""), album.get("title", ""),
                    (album.get("releaseDate") or "")[:4], num, artist.get("path", ""), artist.get("id"),
                    (t.get("duration") or 0) / 1000 or None,
                    key=f"lidarr:{album.get('foreignAlbumId')}:{t.get('foreignTrackId') or t.get('id')}"))
        if page * 200 >= int(data.get("totalRecords") or 0):
            break
        page += 1
    return wants


def file_wants(path, known_artists):
    """WANTS_FILE lines. Artist lists ("AJR, Rivers Cuomo") resolve to a known artist name first."""
    wants = []
    if not path or not os.path.isfile(path):
        return wants
    known = sorted(known_artists, key=len, reverse=True)
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            parts = [p.strip() for p in line.split("\t")]
            wants.append(Want("wants", parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
            continue
        album = ""
        idx = line.rfind("[album:")
        if idx >= 0 and line.endswith("]"):
            album, line = line[idx + 7:-1].strip(), line[:idx].strip()
        if " - " not in line:
            continue
        title, artists = line.rsplit(" - ", 1)
        artist = next((k for k in known if norm(artists).startswith(norm(k)) and norm(k)), None)
        if not artist:
            artist = artists.split(",")[0].strip()
        wants.append(Want("wants", artist, title, album))
    return wants


# ----------------------------------------------------------------------------- matching

def artist_ok(want_artist, artists):
    w = norm(want_artist)
    return any(norm(a) == w for a in (artists or []))


def is_live(album):
    return "live" in norm(album).split()


def title_ok(want_title, cand_title, live=False):
    """Exact title after dropping feat./remaster tags. For a want on a live album, the
    candidate's own "(Live)" / "- Live" suffix is allowed too."""
    w, c = title_core(want_title), title_core(cand_title)
    if not w:
        return False
    return w == c or (live and c == w + " live")


def find_candidate(dtfy, want, log):
    """(song, how) or (None, reason). Deezer metadata first, YouTube Music search second."""
    query = f"{want.artist} {FEAT_DASH.sub('', want.title)}"
    st, data = dtfy.json("GET", "/api/finder/search", {"query": query, "limit": 25}, timeout=60)
    songs = (data or {}).get("songs") or [] if st == 200 else []
    live = is_live(want.album)
    hits = [s for s in songs if artist_ok(want.artist, s.get("artists")) and title_ok(want.title, s.get("name"), live)]
    if want.duration_s:
        hits = [s for s in hits if not s.get("duration") or abs(int(s["duration"]) - want.duration_s) <= 10]
    same_album = [s for s in hits if want.album and norm(s.get("album_name")) == norm(want.album)]
    if want.source == "lidarr" or live:
        hits = same_album  # Lidarr wants that exact album; a live recording is never a studio one
    pick = (same_album or hits or [None])[0]
    if pick:
        song = own_artist_spelling(want, album_track(dtfy, pick) or pick)
        how = "deezer" + ("" if same_album else " (other album: " + str(pick.get("album_name")) + ")")
        return song, how
    st, data = dtfy.json("GET", "/api/songs/search", {"query": query}, timeout=60)
    rows = data if st == 200 and isinstance(data, list) else []
    hits = [s for s in rows if artist_ok(want.artist, s.get("artists")) and title_ok(want.title, s.get("name"), live)]
    same_album = [s for s in hits if want.album and norm(s.get("album_name")) == norm(want.album)]
    if want.source == "lidarr" or live:
        hits = same_album
    pick = (same_album or hits or [None])[0]
    if pick:
        return own_artist_spelling(want, pick), "youtube-music" + ("" if same_album else " (other album: " + str(pick.get("album_name")) + ")")
    return None, f"no exact artist+title match (deezer {len(songs)} rows, ytmusic {len(rows)} rows)"


def own_artist_spelling(want, song):
    """Tag with the library's spelling of the artist ("Poor Man's Poison", not Deezer's
    "Poor Mans Poison") so Jellyfin and Lidarr keep one artist."""
    song = dict(song)
    w = norm(want.artist)
    song["artists"] = [want.artist if norm(a) == w else a for a in song.get("artists") or []]
    for key in ("album_artist", "album_artists"):
        v = song.get(key)
        if isinstance(v, str) and norm(v) == w:
            song[key] = want.artist
        elif isinstance(v, list):
            song[key] = [want.artist if norm(a) == w else a for a in v]
    return song


def album_track(dtfy, song):
    """The same song from its Deezer album listing: adds track number, total, year, album artist."""
    album_id = song.get("deezer_album_id")
    if not album_id:
        return None
    st, album = dtfy.json("GET", "/api/finder/album", {"album_id": album_id}, timeout=60)
    if st != 200 or not isinstance(album, dict):
        return None
    for t in album.get("tracks") or []:
        if t.get("song_id") == song.get("song_id"):
            t = dict(t)
            t.setdefault("year", album.get("year") or "")
            if not t.get("year"):
                t["year"] = album.get("year") or ""
            return t
    return None


# ----------------------------------------------------------------------------- library

class Library:
    def __init__(self, root):
        self.root = os.path.realpath(root)
        self.folders = {}
        if os.path.isdir(self.root):
            for name in os.listdir(self.root):
                if os.path.isdir(os.path.join(self.root, name)):
                    self.folders.setdefault(norm(name), name)

    def artist_folder(self, want):
        if want.artist_dir and os.path.dirname(os.path.realpath(want.artist_dir)) == self.root:
            return os.path.basename(os.path.realpath(want.artist_dir))  # Lidarr's own folder
        return self.folders.get(norm(want.artist)) or safe_part(want.artist)

    def inside(self, path):
        real = os.path.realpath(path)
        return real.startswith(self.root + os.sep)

    def has_file_named(self, want):
        """Conservative "already there" by file name: (a) a file under the artist's folder whose
        name contains the title, or (b) anywhere in the library, a file named after the title
        inside a folder named after the album (catches odd artist folders such as "hey" for
        "hey, nothing"). Any version counts: a studio copy also covers a live want."""
        core = title_base(want.title)  # loose on purpose: a false match only skips a song
        if not core:
            return None
        pattern = re.compile(r"(^| )" + re.escape(core) + r"( |\Z)")
        album = norm(want.album)

        def match(dirpath, f):
            stem, ext = os.path.splitext(f)
            name = norm(stem.replace("_", " "))
            return ext.lower() in AUDIO_EXT and bool(pattern.search(name))

        folder = os.path.join(self.root, self.artist_folder(want))
        if os.path.isdir(folder):
            for dirpath, _dirs, files in os.walk(folder):
                for f in files:
                    if match(dirpath, f):
                        return os.path.join(dirpath, f)
        if album:
            for dirpath, _dirs, files in os.walk(self.root):
                if norm(os.path.basename(dirpath)).startswith(album):
                    for f in files:
                        if match(dirpath, f):
                            return os.path.join(dirpath, f)
        return None

    def target(self, want, song, ext):
        artist = self.artist_folder(want)
        if want.source == "lidarr":
            album, year, track = want.album, want.year, want.track
        else:
            album = song.get("album_name") or want.album
            year = str(song.get("year") or song.get("release_date") or "")[:4]
            track = song.get("track_number")
        title = safe_part(FEAT_DASH.sub("", want.title) if want.source == "lidarr" else song.get("name") or want.title)
        album_dir = safe_part(f"{album} ({year})" if album and year.isdigit() else album or "Singles")
        name = f"{int(track):02d} - {title}" if str(track or "").isdigit() and int(track) > 0 else title
        parts = [safe_part(artist), album_dir, safe_part(name) + ext]
        if any(p in ("", ".", "..") for p in parts):
            raise ValueError(f"unsafe path parts {parts!r}")
        path = os.path.join(self.root, *parts)
        if not self.inside(path):
            raise ValueError(f"outside the library: {path}")
        return path


def jellyfin_has(jf, want):
    """True/False from Jellyfin's index, None if Jellyfin can't answer."""
    if jf is None:
        return None
    term = re.split(r"\s+-\s+", re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", want.title))[0].strip() or want.title
    st, data = jf.json("GET", "/Items", {"searchTerm": term[:60], "IncludeItemTypes": "Audio",
                                         "Recursive": "true", "Fields": "Path", "Limit": 50})
    if st != 200 or not isinstance(data, dict):
        return None
    for item in data.get("Items") or []:
        artists = item.get("Artists") or []
        # "hey, nothing" may be split into ["hey", "nothing"] by tag readers: compare the joined list too.
        names = artists + [item.get("AlbumArtist") or "", ", ".join(artists)]
        # ANY version counts (studio for live, demo, remaster...): never fetch a second copy.
        if present_title(want.title, item.get("Name")) and artist_ok(want.artist, names):
            return True
    return False


class LidarrIndex:
    """Lidarr's own view: does any track of this artist (any album) already have a file?"""

    def __init__(self, lidarr, artists):
        self.lidarr = lidarr
        self.by_name = {norm(a.get("artistName")): a.get("id") for a in artists or []}
        self.cache = {}

    def has(self, want):
        """True/False, or None if Lidarr can't answer."""
        artist_id = self.by_name.get(norm(want.artist))
        if artist_id is None:
            return False  # Lidarr doesn't know the artist, so it has no file of it
        if artist_id not in self.cache:
            st, tracks = self.lidarr.json("GET", "/api/v1/track", {"artistId": artist_id})
            self.cache[artist_id] = tracks if st == 200 and isinstance(tracks, list) else None
        tracks = self.cache[artist_id]
        if tracks is None:
            return None
        return any(t.get("hasFile") and present_title(want.title, t.get("title")) for t in tracks)


def makedirs_tracked(path, created):
    missing = []
    p = path
    while not os.path.isdir(p):
        missing.append(p)
        p = os.path.dirname(p)
    for d in reversed(missing):
        os.mkdir(d, 0o2775)
        os.chmod(d, 0o2775)
        created.append(d)


def place_bytes(fetch, final, mode=0o664):
    """Write the stream to a private temp file next to `final`, then hard-link it into place:
    os.link fails if `final` exists, so nothing is ever overwritten. Returns (sha256, size)."""
    tmp = os.path.join(os.path.dirname(final), f".downtify-{pysecrets.token_hex(6)}.part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    digest, size, head = hashlib.sha256(), 0, b""
    try:
        with os.fdopen(fd, "wb") as out, fetch() as src:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                if len(head) < 16:
                    head += chunk[:16]
                digest.update(chunk)
                size += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, mode)
        return digest.hexdigest(), size, head, tmp
    except BaseException:
        os.unlink(tmp)
        raise


def link_into_place(tmp, final):
    try:
        os.link(tmp, final)
    finally:
        os.unlink(tmp)


def looks_like_audio(head):
    return head.startswith(AUDIO_MAGIC) or head[4:8] == b"ftyp"


# ----------------------------------------------------------------------------- state

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def undo(state_dir, run_id, apply):
    manifest = os.path.join(state_dir, "manifest.jsonl")
    with open(manifest, encoding="utf-8") as f:
        entries = [json.loads(line) for line in f if line.strip()]
    entries = [e for e in entries if e.get("run") == run_id]
    if not entries:
        print("no manifest entries for run", run_id)
        return 1
    for e in entries:
        path = e.get("path")
        if e.get("kind") == "dir":
            continue
        if not os.path.exists(path):
            print("gone already:", path)
            continue
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != e.get("sha256"):
            print("KEPT (changed since placed):", path)
            continue
        print(("remove " if apply else "would remove ") + path)
        if apply:
            os.unlink(path)
    for e in reversed(entries):
        if e.get("kind") == "dir" and os.path.isdir(e["path"]):
            if os.listdir(e["path"]):
                print("KEPT dir (not empty):", e["path"])
            else:
                print(("rmdir " if apply else "would rmdir ") + e["path"])
                if apply:
                    os.rmdir(e["path"])
    if apply:
        # Forget the undone wants, so a later run may fetch them again (or skip them if present).
        state_path = os.path.join(state_dir, "state.json")
        state = load_json(state_path, {})
        keys = {e.get("key") for e in entries if e.get("key")}
        labels = {e.get("want") for e in entries if e.get("want")}
        gone = [k for k, v in state.items() if k in keys or v.get("label") in labels]
        for k in gone:
            del state[k]
        if gone:
            save_json(state_path, state)
            print(f"state.json: forgot {len(gone)} want(s)")
    else:
        print("dry-run: add --apply to remove")
    return 0


# ----------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="really download and place (else FALLBACK_MODE)")
    ap.add_argument("--dry-run", action="store_true", help="force dry-run")
    ap.add_argument("--limit", type=int, help="max songs placed this run (FALLBACK_LIMIT)")
    ap.add_argument("--only", action="append", default=[], help="only wants whose label contains this (repeatable)")
    ap.add_argument("--wants", help="extra wants file (WANTS_FILE)")
    ap.add_argument("--no-lidarr", action="store_true", help="ignore Lidarr's wanted list")
    ap.add_argument("--undo", metavar="RUN", help="remove the files a run placed (with --apply)")
    args = ap.parse_args()

    state_dir = env("STATE_DIR", "/data/downtify-fallback")
    if args.undo:
        return undo(state_dir, args.undo, args.apply)

    if env("FALLBACK_ENABLED", "false").lower() != "true":
        print("kill switch: FALLBACK_ENABLED is not 'true' (ConfigMap downtify-fallback-control); nothing done")
        return 0
    mode_apply = (args.apply or env("FALLBACK_MODE", "dry-run") == "apply") and not args.dry_run
    limit = args.limit if args.limit is not None else int(env("FALLBACK_LIMIT", "10"))
    min_age = float(env("FALLBACK_MIN_AGE_DAYS", "3"))
    max_attempts = int(env("FALLBACK_MAX_ATTEMPTS", "3"))
    retry_days = float(env("FALLBACK_RETRY_DAYS", "7"))
    run_id = NOW.strftime("%Y%m%dT%H%M%SZ")
    os.makedirs(os.path.join(state_dir, "runs"), exist_ok=True)
    log = Log(os.path.join(state_dir, "runs", f"{run_id}-{'apply' if mode_apply else 'dry-run'}.log"))
    log(f"run {run_id} mode={'APPLY' if mode_apply else 'dry-run'} limit={limit} min_age_days={min_age}")

    dtfy = Http(env("DOWNTIFY_URL", "http://downtify.media.svc.cluster.local:8000"), cookies=True, timeout=120)
    st, _ = dtfy.json("POST", "/api/auth/login", body={"username": "admin", "password": env("DOWNTIFY_ADMIN_PASSWORD")})
    if st != 200:
        log(f"Downtify sign-in failed: HTTP {st} (is the guard Ready? password changed by hand?)")
        log.save()
        return 2
    if mode_apply:
        # Keep YouTube's own stream (no second lossy encode), no playlist files in staging.
        st, cur = dtfy.json("POST", "/api/settings/update", body={"format": "original", "generate_m3u": False})
        log(f"Downtify settings: format={(cur or {}).get('format') if st == 200 else '?'} (HTTP {st})")
    lidarr = Http(env("LIDARR_URL", "http://lidarr.media.svc.cluster.local:8686"),
                  {"X-Api-Key": env("LIDARR_API_KEY")})
    jf_key = env("JELLYFIN_API_KEY")
    jf = Http(env("JELLYFIN_URL", "http://jellyfin.external.svc.cluster.local"),
              {"Authorization": f'MediaBrowser Token="{jf_key}"'}) if jf_key else None
    lib = Library(env("LIBRARY_ROOT", "/data/media/music"))

    known = set(lib.folders.values())
    st, artists = lidarr.json("GET", "/api/v1/artist")
    if st != 200:
        log(f"Lidarr artist list failed: HTTP {st}; stopping (cannot check what exists)")
        log.save()
        return 2
    known |= {a.get("artistName", "") for a in artists or []}
    lidarr_index = LidarrIndex(lidarr, artists)
    wants = []
    if not args.no_lidarr:
        wants += lidarr_wants(lidarr, min_age, log)
    wants += file_wants(args.wants or env("WANTS_FILE", "/wants/wants.txt"), known)
    if args.only:
        wants = [w for w in wants if any(o.casefold() in w.label().casefold() for o in args.only)]
    seen, unique = set(), []
    for w in wants:
        if w.key not in seen:
            seen.add(w.key)
            unique.append(w)
    log(f"wants: {len(unique)} ({sum(w.source == 'lidarr' for w in unique)} from Lidarr, "
        f"{sum(w.source == 'wants' for w in unique)} from the wants file)")

    state_path = os.path.join(state_dir, "state.json")
    state = load_json(state_path, {})
    manifest = os.path.join(state_dir, "manifest.jsonl")
    placed, counts, lidarr_dirs = [], {}, set()

    def note(want, result, **extra):
        counts[result] = counts.get(result, 0) + 1
        if mode_apply:
            s = state.setdefault(want.key, {"attempts": 0})
            if result in ("failed", "no-match"):
                s["attempts"] = s.get("attempts", 0) + 1
            s.update({"result": result, "last": NOW.isoformat(), "label": want.label(), **extra})

    for want in unique:
        prior = state.get(want.key) or {}
        if prior.get("result") in ("placed", "present") and not args.only:
            counts["done-before"] = counts.get("done-before", 0) + 1
            continue
        last = parse_time(prior.get("last"))
        if not args.only and prior.get("attempts", 0) >= max_attempts:
            log("  give up (", prior["attempts"], "attempts):", want.label())
            counts["gave-up"] = counts.get("gave-up", 0) + 1
            continue
        if not args.only and last and NOW - last < dt.timedelta(days=retry_days) and prior.get("result") in ("failed", "no-match"):
            counts["retry-later"] = counts.get("retry-later", 0) + 1
            continue
        if mode_apply and len(placed) >= limit:
            counts["over-limit"] = counts.get("over-limit", 0) + 1
            continue
        # Already in the library in ANY version? Jellyfin, Lidarr and the file system must all say no.
        in_jf = jellyfin_has(jf, want)
        in_lidarr = lidarr_index.has(want)
        by_name = lib.has_file_named(want)
        if in_jf or in_lidarr or by_name:
            where = "jellyfin" if in_jf else "lidarr" if in_lidarr else by_name
            log(f"PRESENT  {want.label()}  ({where})")
            note(want, "present")
            continue
        if in_jf is None or in_lidarr is None:
            log(f"UNSURE   {want.label()}  -- Jellyfin or Lidarr did not answer; not fetched")
            counts["unverified"] = counts.get("unverified", 0) + 1
            continue
        song, how = find_candidate(dtfy, want, log)
        if not song:
            log(f"NO MATCH {want.label()}  -- {how}")
            note(want, "no-match")
            continue
        info = (f"{', '.join(song.get('artists') or [])} - {song.get('name')} | album: {song.get('album_name')} "
                f"| year: {song.get('year') or '?'} | track: {song.get('track_number') or '?'} "
                f"| {int(song.get('duration') or 0) // 60}:{int(song.get('duration') or 0) % 60:02d} | via {how}")
        try:
            guess = lib.target(want, song, ".<ext>")
        except ValueError as e:
            log(f"UNSAFE   {want.label()}  -- {e}")
            note(want, "failed", error=str(e))
            continue
        if not mode_apply:
            log(f"WOULD    {want.label()}\n           <- {info}\n           -> {guess}")
            counts["would-fetch"] = counts.get("would-fetch", 0) + 1
            continue
        # ---- apply: download, copy in, clean up
        st, res = dtfy.json("POST", "/api/download/url", {"url": song.get("url") or ""}, body=song, timeout=900)
        rel = res if isinstance(res, str) else (res or {}).get("filename") if isinstance(res, dict) else None
        if st != 200 or not rel:
            log(f"FAILED   {want.label()}  -- Downtify download: HTTP {st} {str(res)[:200]}")
            note(want, "failed", error=f"download HTTP {st}")
            continue
        ext = os.path.splitext(rel)[1].lower()
        created = []
        try:
            if ext not in AUDIO_EXT:
                raise ValueError(f"unexpected file type {ext!r}")
            final = lib.target(want, song, ext)
            makedirs_tracked(os.path.dirname(final), created)
            if os.path.exists(final):
                raise FileExistsError(final)
            quoted = urllib.parse.quote(rel)
            sha, size, head, tmp = place_bytes(lambda: dtfy.raw("GET", "/media/" + quoted, timeout=300), final)
            if size < 64 * 1024 or not looks_like_audio(head):
                os.unlink(tmp)
                raise ValueError(f"not audio or too small ({size} bytes)")
            link_into_place(tmp, final)
        except FileExistsError as e:
            log(f"CONFLICT {want.label()}  -- exists, left alone: {e}")
            note(want, "present")
            dtfy.json("DELETE", "/delete", {"file": rel})
            continue
        except (ValueError, OSError, urllib.error.URLError) as e:
            log(f"FAILED   {want.label()}  -- {e}")
            note(want, "failed", error=str(e)[:200])
            for d in reversed(created):
                if os.path.isdir(d) and not os.listdir(d):
                    os.rmdir(d)
            continue
        entries = [{"run": run_id, "kind": "dir", "path": d} for d in created]
        entries.append({"run": run_id, "kind": "file", "path": final, "sha256": sha, "size": size,
                        "want": want.label(), "key": want.key, "source": want.source, "song_id": song.get("song_id"),
                        "via": how, "time": dt.datetime.now(dt.timezone.utc).isoformat()})
        cover = os.path.join(os.path.dirname(final), "cover.jpg")
        if not any(os.path.exists(os.path.join(os.path.dirname(final), c)) for c in ("cover.jpg", "folder.jpg", "cover.png")):
            try:
                c_sha, c_size, c_head, c_tmp = place_bytes(
                    lambda: dtfy.raw("GET", "/cover", {"file": rel}, timeout=60), cover)
                if c_head.startswith(b"\xff\xd8") and c_size > 1024:
                    link_into_place(c_tmp, cover)
                    entries.append({"run": run_id, "kind": "file", "path": cover, "sha256": c_sha, "size": c_size})
                else:
                    os.unlink(c_tmp)
            except (OSError, urllib.error.URLError):
                pass
        with open(manifest, "a", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        st, _ = dtfy.json("DELETE", "/delete", {"file": rel})
        log(f"PLACED   {want.label()}\n           <- {info}\n           -> {final} ({size // 1024} KiB, sha256 {sha[:12]})"
            + ("" if st == 200 else f"  [staging cleanup HTTP {st}]"))
        note(want, "placed", path=final)
        placed.append(final)
        lidarr_dirs.add(os.path.join(lib.root, lib.artist_folder(want)))

    if mode_apply:
        save_json(state_path, state)
    if placed:
        st, _ = lidarr.json("POST", "/api/v1/command", body={
            "name": "RescanFolders", "folders": sorted(lidarr_dirs), "addNewArtists": False, "filter": "known"})
        log(f"Lidarr RescanFolders ({len(lidarr_dirs)} folders): HTTP {st}")
        if jf is not None:
            st, folders = jf.json("GET", "/Library/VirtualFolders")
            ids = [f.get("ItemId") for f in folders or [] if any(
                os.path.realpath(loc) == lib.root or lib.root.startswith(os.path.realpath(loc) + os.sep)
                for loc in f.get("Locations") or [])] if st == 200 else []
            for item_id in ids:
                st, _ = jf.json("POST", f"/Items/{item_id}/Refresh", {
                    "Recursive": "true", "MetadataRefreshMode": "Default", "ImageRefreshMode": "Default",
                    "ReplaceAllMetadata": "false", "ReplaceAllImages": "false"})
                log(f"Jellyfin scan of the music library: HTTP {st}")
            if not ids:
                log("Jellyfin: no library with this folder found; scan skipped")
    log("summary:", json.dumps(counts, sort_keys=True), f"placed={len(placed)}",
        f"manifest={manifest}" if placed else "")
    if placed:
        log(f"undo this run: python3 -I /scripts/fallback.py --undo {run_id} --apply")
    log.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
