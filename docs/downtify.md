# Downtify: the fallback for songs Lidarr can't find

[Downtify](https://github.com/henriquesebastiao/downtify) (AGPL-3.0) is a self-hosted song downloader. It takes a
song from Spotify/Deezer metadata (no account needed), downloads the audio from **YouTube Music** with yt-dlp, and
tags the file with title, artist, album, year, track number and the embedded cover.
Here it does one job: get the songs Lidarr cannot find. The `downtify-fallback` CronJob asks it for them and files
the results into the music library.

> **Quality: lossy.** The audio is YouTube Music's own stream, AAC (`.m4a`, about 96-160 kbps) or Opus. It is
> kept as delivered (`format: original`), so it is never re-encoded a second time. It will never match a CD rip,
> FLAC or a store purchase. Use it for songs you can't get any other way, and replace them later if a better copy
> turns up (see [Undo](#undo)).
>
> **Terms:** downloading from YouTube is against YouTube's terms of service. The operator has accepted that for his
> own library. Nothing here is shared or published.

| | |
|---|---|
| Manifests | `k8s/apps/media/downtify.yaml` (app, its Postgres, NetworkPolicies), `k8s/apps/media/downtify-fallback.yaml` (CronJob + kill switch), scripts in `k8s/apps/media/downtify/` (`guard.py`, `fallback.py`, tests run by `make lint`) |
| Web UI | **tailnet only**: `http://downtify:8000` (Tailscale operator, like Sonarr/Lidarr). No Traefik route, no tunnel, not in `/apps.yaml` |
| Sign-in | user `admin`, password Infisical `/k8s/media/DOWNTIFY_ADMIN_PASSWORD` (`make gen-secrets`) |
| Image | `ghcr.io/henriquesebastiao/downtify:3.14.0@sha256:5f288efa…` (upstream's own CI build, pinned by digest; Renovate proposes bumps, "container images" group) |
| State | CNPG `downtify-db` (own cluster and role; nightly volume snapshot on the NAS, no B2: rebuildable). PVC `downtify-data` 1 Gi (`settings.json`, signing key, caches; not backed up) |
| Staging | `/downloads` is an **emptyDir** (4 Gi). Downtify never sees the music library |
| Fallback output | the library `data/media/music/<Artist>/<Album> (<Year>)/<NN> - <Title>.<ext>`; log, manifest, state in `data/downtify-fallback/` on the NAS (outside `media/`, so neither Jellyfin nor Lidarr sees it) |

## How the fallback works

`downtify-fallback` (namespace `media`, python stdlib, runs as `media_puid:media_pgid`). One run does this:

1. **Kill switch:** reads ConfigMap `downtify-fallback-control`. `FALLBACK_ENABLED` other than `"true"` = exit at
   once, before anything else.
2. **Wants**, from two sources:
   - **Lidarr:** `wanted/missing` for **monitored** albums whose **last search is at least 3 days old**
   (`FALLBACK_MIN_AGE_DAYS`). Every track of such an album without a file becomes a want. Albums never searched
   are skipped.
   - **Extra list (optional):** ConfigMap `downtify-fallback-wants`, key `wants.txt`, created by hand and **never
   in git** (your own list is personal). One song per line, `Title - Artist [album: Album]` (the Car Songs report
   format) or `Artist<TAB>Title<TAB>Album`; `#` starts a comment.
3. **Already there, in any version?** Before anything is fetched, three checks must all say no:
   - **Jellyfin** has no track with that title and artist;
   - **Lidarr** has no track file of that artist with that title, on any album;
   - the **file system** has no audio file named after the title in the artist's folder, or in a folder named
     after the album anywhere in the library.

   Version tags ("(Live)", "(Demo)", "- Radio Edit", remasters) are ignored, so a studio copy also covers a live
   want. If Jellyfin or Lidarr doesn't answer, the song is **not** fetched (`UNSURE`). It errs toward skipping: a
   wrong "already there" only skips a song, while a miss would add a duplicate. It also skips wants it placed before, and wants that failed
   `FALLBACK_MAX_ATTEMPTS` (3) times or within `FALLBACK_RETRY_DAYS` (7) (`state.json`).
4. **Find the recording:** Deezer metadata through Downtify's Finder. The artist must match exactly and the title
   must match after dropping feat./remaster tags. The same album is preferred, and the album listing adds track
   number and year. If Deezer has nothing, YouTube Music search is tried. Lidarr wants and live-album wants
   **must** match the same album, so a live want that is truly missing gets the live take. Tags use the library's
   spelling of the artist, so Jellyfin keeps one artist.
5. **dry-run** prints the plan (`WOULD … <- match -> target path`) and changes nothing. **apply** handles at most
   `FALLBACK_LIMIT` (10) songs per run:
   - pins Downtify's `format: original` (no second encode);
   - asks Downtify to download each song into its staging emptyDir;
   - copies the file into the library: a private temp file, then a **hard link** into place, which fails if the
     name exists, so **nothing is ever overwritten**;
   - checks the file is audio, then adds `cover.jpg` if the album folder has no cover;
   - deletes the staged copy;
   - finally asks Lidarr to `RescanFolders` the artist folders (filter `known`, never adds artists) and Jellyfin to
     scan the music library.
6. **Records:** every placed file goes to `data/downtify-fallback/manifest.jsonl` with its sha256 and the folders
   it created. The run log is `data/downtify-fallback/runs/<run>-<mode>.log`. The pod log has the same text.

## Running it

```bash
export KUBECONFIG=.private/runtime/tofu/out/kubeconfig
# a run exactly as scheduled (FALLBACK_MODE from the ConfigMap; today: apply, 10 songs)
kubectl -n media create job --from=cronjob/downtify-fallback dtf-manual-1
kubectl -n media logs -f job/dtf-manual-1
```

To pass flags (`--dry-run`, `--limit N`, `--only "<text in 'Artist - Title'>"`, `--no-lidarr`), create the Job
from the CronJob with `-o json`, add `args` to the container, and `kubectl apply` it. For a dry-run,
`--dry-run` always wins over the ConfigMap.

**Extra wants:**
`kubectl -n media create configmap downtify-fallback-wants --from-file=wants.txt=<your file> --dry-run=client -o yaml | kubectl apply -f -`.
Flux doesn't own this ConfigMap, so it stays until you delete it.

**The schedule** is **on** since 2026-12-01: daily 05:15 local time, at most 10 songs, fed by Lidarr's
monitored wanted list (albums whose own search failed at least 3 days ago). It is for **future** Lidarr failures:
it never fetches anything the library already has in any version. Pause it: `suspend: true` in
`k8s/apps/media/downtify-fallback.yaml`, push (or the kill switch below).

## Kill switch, limits, undo

- **Stop everything now:** `kubectl -n media patch cm downtify-fallback-control -p '{"data":{"FALLBACK_ENABLED":"false"}}'`.
  Every run, scheduled or manual, then exits without doing anything. Flux restores `"true"` on its next sync, so
  for a lasting stop set it in git, or `kubectl -n media patch cronjob downtify-fallback -p '{"spec":{"suspend":true}}'`
  plus `flux suspend kustomization apps`.
- **Only plan:** `FALLBACK_MODE: "dry-run"` in the same ConfigMap.
- **Fewer per run:** `FALLBACK_LIMIT`.

### Undo

Remove the files one run placed:

```bash
# preview, then really remove (run id: the log name, or "undo this run:" at the end of the run's log)
<Job from the CronJob with args: ["--undo", "<run id>"]>
<Job from the CronJob with args: ["--undo", "<run id>", "--apply"]>
```

It removes **only** files listed in that run's manifest whose sha256 is unchanged, so anything edited since is
kept and reported. It then removes the folders that run created, if they are empty, and forgets those wants in
`state.json`. Then let Jellyfin and Lidarr rescan (the next run does it; or Jellyfin *Scan library*).

**Remove Downtify entirely:** delete `downtify.yaml`, `downtify-fallback.yaml`, `downtify/` and their lines in
`k8s/apps/media/kustomization.yaml`, delete `k8s/secrets/media/downtify.yaml` and its line, drop
`DOWNTIFY_ADMIN_PASSWORD` from `secrets.manifest.yaml`, and push. Flux prunes the app, DB and Job. The PVs are
`Retain`, so the NAS folders `k8s/media/downtify-*` stay until you delete them. Files placed in the library stay
(undo them first if you want them gone).

## Security review (2026-12-01, release 3.14.0)

Read from the tag's source (commit `a9dc668`), not run on a workstation. About 83k lines of Python: the parts
below were read, the rest grepped. **Verdict: fine to run with these controls.** Nothing steals credentials, no
hidden network calls, no telemetry, no open security advisories, and the project is very active.

| Finding | Control here |
|---|---|
| **Built-in admin login `admin`/`downtify`**, created on first start, only a warning in the UI (`downtify/users.py`) | `guard` sidecar replaces it with the Infisical password; the pod is Ready (reachable through the Service/tailnet) only once the built-in password is refused. Proven at first start: replaced 1 s after the app answered; from the tailnet the built-in login and unauthenticated settings get 401 |
| **Runs as root** (no `USER`; `entrypoint.sh` never drops privileges) | uid/gid 1000, `runAsNonRoot`, all capabilities dropped, no privilege escalation, read-only root filesystem, seccomp `RuntimeDefault`, no service-account token |
| **Code fetched at runtime:** yt-dlp loads YouTube's challenge solver (`ejs`, from yt-dlp's GitHub releases) and runs it in Deno | Accepted (needed for YouTube today), contained by everything here. Option: our own build with `yt-dlp-ejs` baked in (artzima-images) |
| **Unpinned build bases** (`…:latest`, `npm@latest`); the image has a SLSA provenance attestation but no signature | Image pinned by digest, so we run exactly what was reviewed |
| Outbound hosts in code: YouTube/YouTube Music, Spotify embed, Deezer, Apple lookup, MusicBrainz, Cover Art Archive, lyrics sites; hourly anonymous GitHub release check. Opt-in only (all off): ntfy, Discord, slskd, Navidrome, Deemix, OIDC, Tor proxy test | **Egress wall** (NetworkPolicy, enforced by kube-network-policies): CoreDNS, its own Postgres, TCP 443 to public IPv4 only. Proven: YouTube/Deezer reachable; pods, Services, the API server, nodes, NAS, gateway, Jellyfin and tailnet addresses time out |
| mDNS announcement | `DOWNTIFY_DISCOVERY=false` |
| ffmpeg/ffprobe run as argv lists, never a shell; filename parts sanitised (`/`, `..` removed) | Downtify writes only to its emptyDir/`/data`; the fallback re-sanitises, checks containment and never overwrites |
| Its own DB role | Downtify parses untrusted web content, so it gets its own CNPG cluster, not the arr-db login |

Ingress: only the Tailscale proxy pod and the fallback Job reach port 8000; other pods time out (proven from
`recs`). Not checked: the whole API surface dynamically, npm/Python dependencies one by one, yt-dlp/Deno internals.
**Image choice:** upstream's own GHCR image, pinned. Building it ourselves would pull the same unpinned bases unless
patched, and `artzima-images` CI is not visible from the workstation. Switch if upstream stops publishing or ships
something unexplained.

## First runs (2026-12-01)

- **Lidarr's monitored wanted list was empty** (all 45 artists are unmonitored; 1,938 unmonitored items are out of
  scope). Albums you monitor whose search keeps failing will feed it.
- **No real wants, so a labelled proof test:** 5 well-known tracks by artists absent from the library, in a temporary
  `downtify-fallback-wants`. The dry-run found all 5 absent (Jellyfin, Lidarr, file system) and matched them.
  The real run, `--limit 3`, placed Fleetwood Mac "Dreams" and a-ha "Take on Me". Toto "Africa" failed once inside
  Downtify (YouTube: "The page needs to be reloaded"; nothing written, attempt recorded) and placed fine on a retry.
  Jellyfin showed all three with title, artist, album artist, album, year, track number and a JPEG cover, as
  AAC ~128 kbps.
- **No existing file touched:** a snapshot of all 810 library files (inode, size, mtime) before and after showed
  only the 6 new files (3 songs and 3 covers).
- **Then undone** with `--undo` (preview first). It removed exactly those 6 files and the 4 folders it created, and
  forgot the wants. After a Jellyfin rescan the library was identical to the snapshot. The test ConfigMap was
  deleted.
- An earlier test set (the Car Songs report's "missing" lines) was dropped: those songs were already in the
  library. One of them was briefly duplicated and undone. That led to the rule that **any** existing version
  (live, demo, remaster) means "do not fetch".
