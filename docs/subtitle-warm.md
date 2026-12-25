# Subtitle cache warming: no wait for subtitles on the first play of a new film

**Problem (measured 2026-12-16).** The first time anyone plays a film, Jellyfin has to pull its embedded
text subtitles out of the file. It does that with one `ffmpeg -i <film.mkv> -map 0:N ... -c:s copy ... .srt`
that reads the **whole file** (all text streams of the film in the same pass). Example: Spider-Man
Homecoming, 15 GB over NFS at about 78 MB/s: **3 min**. The player's subtitle request
(`Videos/<id>/<id>/Subtitles/<n>/0/Stream.vtt`) waits for it, so the film is slow to START (the log shows
`Slow HTTP Response ... in 0:03:00`). The result is cached, so only the first play pays. `jellyfin-subtitle-warm`
makes Jellyfin do that work **right after a film is added**, with nobody waiting, **for newly added films
only**.

| | |
|---|---|
| Where | the **Jellyfin LXC** (a systemd timer; the cache is on its disk): role `jellyfin_setup`, `tasks/subtitle-warm.yml`, tool `ansible/roles/jellyfin_setup/files/jellyfin-subtitle-warm.py` (Python, stdlib only), installed as `/usr/local/sbin/jellyfin-subtitle-warm` |
| How | asks **Jellyfin's own API** for each embedded text subtitle, as a player does. Jellyfin writes its own cache; nothing is written into Jellyfin's folders by this tool |
| Key | the existing Jellyfin API key `artzima-iac` (Infisical `/k8s/media/JELLYFIN_API_KEY`, made by `make jellyfin`). Copied to `/etc/jellyfin-subtitle-warm/api-key` (`root:jellyfin`, 0640) by the role. **No operator step.** Sent in the `Authorization` header, never in a URL (Jellyfin logs URLs) |
| Runs as | user `jellyfin`; systemd: `NoNewPrivileges`, `ProtectSystem=strict` (writes only `/var/lib/jellyfin-subtitle-warm`), `ProtectHome`, `PrivateTmp`, `Nice=10`, idle I/O. It talks to `localhost:8096` only |
| Schedule | `jellyfin-subtitle-warm.timer`: **04:00 and 12:00 America/Los_Angeles** daily (see below). `Persistent=true`: a run missed while the LXC was down happens at boot |
| Limits | one film at a time, smallest first; **at most 90 min per run** (a film is started only if it should finish inside it; the unit stops at 95); the extraction ffmpeg is put at nice 15 and idle I/O |
| Ledger | `/var/lib/jellyfin-subtitle-warm/ledger.jsonl` on the LXC, one JSON line per film and run (`done`, `failed`, `skipped-recent`, `skipped-busy`, `skipped-no-time`, `interrupted`) |
| Changes | **no Jellyfin setting, no other job, no existing film**; nothing is deleted anywhere |

## How Jellyfin 12.4 keys its subtitle cache (why the API and not "run ffmpeg into the cache")

Read from the Jellyfin source (`SubtitleEncoder.cs`, `PathManager.GetSubtitlePath`) and checked on the LXC:

- **Path:** `/var/lib/jellyfin/data/subtitles/<2 hex>/<media source id as a GUID>/<stream index>.<ext>`.
  The id is the film's item/media-source id (not a hash of the path or the mtime), the index is Jellyfin's
  stream index (the same number the API shows). `<ext>` is `ass` / `ssa` when the stream is, `srt` for
  everything else. Spider-Man Homecoming: `a7/a760f5c7-8b2d-fb62-6871-98c200972ef0/{3,4,5}.srt`.
- **Freshness:** beside every file, `<index>.<ext>.meta`. In 12.4 it holds `<file size>:<file mtime as .NET ticks>`
  (Spider-Man: `15302805084:638393445220000000`); newer Jellyfin writes `v2:<ffmpeg stream>:<size>:<ticks>:<sha256 of path>`.
  Jellyfin uses the cached file only if it is non-empty, has a `.meta`, and the `.meta` matches the
  file **now**. A film that is re-encoded or replaced (new size/mtime) is extracted again at the next play.
- **One pass:** a request for any stream extracts **all** text streams of the film in one ffmpeg run.
- Only **text** streams are extracted (subrip, ass, ssa, mov_text, webvtt). Bitmap subtitles (PGS, VobSub) and
  sidecar `.srt` files are not (nothing slow happens for them).

Writing the cache by hand would have to copy that `.meta` format exactly, and it already changed between
12.4 and the current code. Asking Jellyfin through its API keeps the cache **Jellyfin's own**: whatever the
key derivation becomes, the file is right. The tool only **reads** the cache, to skip films already done:
it computes `size:ticks` from the file and looks for it in the `.meta` (works for both formats). If that
check is ever wrong in the harmless direction, it just sends one request that Jellyfin answers from its cache in
milliseconds.

## What one run does

1. Lists the films from Jellyfin (`GET /Items`, type Movie) and keeps those whose **Jellyfin `DateCreated` is
   at or after `newer_than`** (now `2026-12-16T16:20-08:00`, an absolute date-time with offset; the existing
   library is not touched until you move it back). `DateCreated` follows the file's date, and it does not change
   when media-audio/keyframe-compat swap a file, so an old film converted later stays old.
2. Only paths under `/data/media/movies`. Folders `sample(s)`, `extra(s)`, `trailer(s)` and anything listed in
   the optional **`/etc/jellyfin-subtitle-warm/exclude`** (one absolute folder or file path per line, `#`
   comments; **not in git**, library titles are private, never touched by Ansible) are logged `EXCLUDED`.
3. Takes the **embedded text** streams; others are not requested. A text stream of another codec is
   logged `SKIP-CODEC`.
4. Logs, ledgers and skips (loudly, retried next run): a file modified in the last 15 min (`SKIP-RECENT`: an import
   may still be running), a folder that holds `*.tmp-kf.*` or `*.tmp-ac3.*` (`SKIP-BUSY`: a re-encode is about to
   swap the file, which would make the cache stale; since 2026-12-25 keyframe-compat builds its temp file outside
   the library, so only the audio tool's is seen here, and a film swapped after being warmed is warmed again by the
   next run), a film that does not fit in the time left (`SKIP-NO-TIME`).
5. **Idempotent:** a film whose text streams are all cached and fresh is `CACHED`: no request. A stream that a
   previous run found **empty** (a track without events; Jellyfin would re-extract it at every request) is
   noted in the ledger and not retried until the file changes.
6. For the rest, smallest first, one film at a time: one request for the first missing stream (the others
   follow from the same pass; any still missing are requested). While it waits, the Jellyfin ffmpeg
   that is reading that film is found and set to `nice 15` / idle I/O (it belongs to Jellyfin, not to this tool).
7. **Verifies** that each stream's cache file exists, is non-empty and has its `.meta`. Anything else is a failure.

**If anything fails** (Jellyfin not answering, an HTTP error, no cache written, a timeout, the key missing,
a bad setting, the file gone): the line `FAILED <file>: <reason>` is printed, the ledger gets `result: failed`
with the `error`, the run **goes on with the other films**, and it **exits 1: the systemd unit shows
failed** with the reasons in its journal. There is no fallback and no silent skip.

## Schedule, and why

Jellyfin's **Scan Media Library** runs every 12 h (log: `IntervalTrigger fired for task Scan Media Library`
at about 06:30 and 18:30 UTC, that is about **10:30 and 22:30 PT**, creeping about 1 min later each run), and
the Radarr/Sonarr *Connect* notification refreshes the library right after an import. A new film is
therefore in Jellyfin before the next timer fires. The timer runs:

- **04:00 PT**: after the 22:30 scan and after Radarr imports of the evening and night.
- **12:00 PT**: after the 10:30 scan. `media-keyframe-compat` swaps a re-encoded film in place (new size and
  mtime), which makes Jellyfin's cache for it stale at the next scan; this run warms it again within about
  1.5 h instead of the next night.

A run with nothing to do takes seconds (one list request).

## Control it

On the LXC (`ssh root@<jellyfin LXC>`):

```sh
systemctl list-timers jellyfin-subtitle-warm.timer        # next runs
systemctl status jellyfin-subtitle-warm.service           # last result (failed = look at the journal)
journalctl -u jellyfin-subtitle-warm.service -n 50 --no-pager
systemctl start jellyfin-subtitle-warm.service            # run now (same settings)

# PLAN: what would be done, changes nothing (as the jellyfin user, with the timer's settings)
runuser -u jellyfin -- env $(grep -v '^#' /etc/jellyfin-subtitle-warm/config.env | xargs) python3 -I /usr/local/sbin/jellyfin-subtitle-warm --plan

# ONE FILM (ignores the date; still honours the 15 min and busy rules): item id from the plan output or the API
runuser -u jellyfin -- env $(grep -v '^#' /etc/jellyfin-subtitle-warm/config.env | xargs) python3 -I /usr/local/sbin/jellyfin-subtitle-warm --only <item id or /data/media/movies/... path>
```

Knobs: `jellyfin_setup_subtitle_warm` in `ansible/roles/jellyfin_setup/defaults/main.yml` (`enabled`, `mode`
`apply`/`plan`, `newer_than`, `calendar`, `max_run_minutes`, `min_age_minutes`, `assumed_mb_per_s`,
`library_roots`), applied by `make jellyfin` (the role's `config.env`; the next run reads it, no restart). **Pause**:
`enabled: false` then `make jellyfin`, or at once `systemctl disable --now jellyfin-subtitle-warm.timer`
(`make jellyfin` turns it on again). To **also warm the existing library**, set `newer_than: "all"` (or an older
date); the cost is one NFS read of each film (about 2 to 10 min each, 90 min cap per run, smallest first).

Ledger on the LXC:

```sh
tail -n 20 /var/lib/jellyfin-subtitle-warm/ledger.jsonl
```

## Measured (2026-12-16, lab)

| | before (what a player waited) | after |
|---|---|---|
| Spider-Man Homecoming, 15 GB, 3 text streams | first subtitle request: **3 min 0 s** (`Slow HTTP Response`, log 00:14 to 00:17 UTC) | n/a (cached by that play) |
| Wildwood, 8.3 GB, 2 text streams, never played | the extraction the player would have waited for: **100 s**, now done by the tool with nobody waiting | the same subtitle requests as a player sends them: **19 ms, 17 ms, 10 ms**; the Jellyfin log shows **no further ffmpeg extraction and no Slow HTTP Response** |

## Known limits

- **New films only** by design (`newer_than`). Raise it to cover the library.
- **Text subtitles only.** PGS/VobSub are not extracted by Jellyfin; they cost nothing at play time.
- A film that **changes** (re-encoded, replaced) has its cache invalidated by Jellyfin; the next run warms it again.
- A film **played before** it was warmed (within hours of import) simply pays once, as before.
- Needs Jellyfin up; if it is down the run fails loudly and the next timer tries again.
- Jellyfin logs request URLs of other clients with their `ApiKey=` (the Roku app puts its token in the URL).
  This tool never does; **do not paste Jellyfin logs anywhere unfiltered**.

## Troubleshooting

- **Unit failed:** `journalctl -u jellyfin-subtitle-warm.service`: `FAILED <file>: <reason>` names each film; the
  last line says how many. Nothing was deleted. Fix the cause (a missing file, Jellyfin down), it retries at the next timer.
- **`FATAL bad setup: ... api-key`:** the key file is missing or empty: run `make jellyfin` (it recreates it from Infisical).
- **`HTTP Error 401`:** the key in Infisical `/k8s/media/JELLYFIN_API_KEY` no longer matches Jellyfin: run `make jellyfin`.
- **`another run holds the lock`:** a manual run is going; wait for it.
- **Still slow on the first play of a new film:** check the ledger for that film (`skipped-recent`/`skipped-busy` mean
  it was not ready at the run), and that its `DateCreated` is after `newer_than`.

## Remove

Delete `tasks/subtitle-warm.yml`, its `include_tasks` in `tasks/main.yml`, the `jellyfin_setup_subtitle_warm`
defaults and the script; on the LXC `systemctl disable --now jellyfin-subtitle-warm.timer`, remove the two unit files in
`/etc/systemd/system/`, `/usr/local/sbin/jellyfin-subtitle-warm`, `/etc/jellyfin-subtitle-warm/`. The warmed
subtitle cache stays (it is Jellyfin's, and harmless).

## Test

`ansible/roles/jellyfin_setup/files/test_jellyfin_subtitle_warm.py` runs the tool against a fake Jellyfin (HTTP on
localhost, writes the cache like the real one): plan changes nothing; one request per film; second run does
nothing; old films untouched; a changed file is warmed again; no cache written, Jellyfin down, bad settings and a
missing key all fail loudly; recent, busy, excluded, bitmap-only and no-time cases; empty tracks; the key only in the
header. `make lint` runs it (`python3 -I ansible/roles/jellyfin_setup/files/test_jellyfin_subtitle_warm.py`).
