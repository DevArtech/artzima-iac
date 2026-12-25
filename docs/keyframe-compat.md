# Keyframe compatibility: a keyframe every 2 s for new films (Roku)

**Problem (measured 2026-12-08).** Jellyfin serves the Roku (Jellyfin Roku app) with HLS and **copies**
the h264 video, with no re-encode, into 6 s pieces. HLS pieces can only be cut at keyframes. Many x264
Blu-ray rips have a keyframe only every 8 to 10 s (one film averaged 7.8 s with a 10.4 s maximum). The pieces
then do not match the playlist: after a seek or a resume the picture and the sound start at different
places, the sound drops, and the Roku keeps stopping the stream and asking again (buffering). The same
film re-encoded with a keyframe exactly every 2.0 s plays correctly. Server settings cannot force a video
re-encode here (tested: "allow video playback that requires conversion without re-encoding" does not stop
the copy). So the **files** are fixed. `media-keyframe-compat` does that, automatically, **for newly
added films only**.

| | |
|---|---|
| Manifests | `k8s/apps/media-keyframe-compat/` (own folder, easy to remove): `cronjob.yaml` (control ConfigMap, CronJob, NetworkPolicy), `keyframe-compat.sh` (the tool, bash, mounted from a ConfigMap) |
| Namespace | `media`, on the shared `media-data` volume (the folder Radarr writes), as `media_puid:media_pgid` |
| Image | the same pinned `jellyfin/jellyfin` digest as media-audio-compat, used only for its jellyfin-ffmpeg |
| Security | non-root, no privilege escalation, all capabilities dropped, seccomp RuntimeDefault, read-only root filesystem, **CPU limit 2 cores**, 3 GiB, **NetworkPolicy: no ingress, no egress**, no secrets |
| Schedule | CronJob **enabled**, nightly **03:00 America/Los_Angeles**, `concurrencyPolicy: Forbid`, Job hard deadline 7 h |
| Ledger | `data/keyframe-compat/ledger.jsonl` on the NAS (outside `media/`), one JSON line per event |
| Library root | `/data/media/movies` only (films, not TV). Nothing else is read or written |

## What it does to one file

Per file, smallest first, one at a time:

1. **Consider** it only if it is `.mkv`, `.mp4` or `.m4v` and was **modified after `NEWER_THAN`** (an
   absolute date-time in the control ConfigMap, now `2026-12-08T17:00-08:00`): the existing library stays
   untouched until you move that date back. A file's "added" time is the **oldest** of its own modification time and
   its `.orig-audio` / `.orig-video` backups (a swap gives the new file a fresh time, the backup keeps the
   old one), so an old film converted by media-audio-compat is still old. Folders `sample(s)`, `extra(s)`, `trailer(s)` and
   `media-keyframe-compat-exclude` folders are never looked at. Files modified in the last 15 min are
   skipped (`SKIP-RECENT`). Other containers (avi, ts…) are never touched.
2. **Detect, without reading the whole file.** `ffprobe` lists the video packet flags in **5 windows of
   120 s** at about 10, 30, 50, 70 and 90 % of the duration; the largest distance between two keyframes
   is the file's *max gap*. One log line per file: `GAP 7.800s NEEDS-KF …` or `GAP 2.000s ok …`.
   **Above 2.5 s = needs the fix.** Regular files (~2.0 s) are skipped quietly. Video that is not h264 is
   logged `SKIP-NOT-H264` and left alone; so are several real video streams, data streams and files
   whose container does not match the extension (all logged). An mp4 chapter track is not copied as a stream:
   the chapters are rebuilt from the original (and counted in the verify).
3. **Skip, loudly,** a folder holding any `*.tmp-kf.*`, `*.failed-kf*`, `*.tmp-ac3.mkv` or
   `*.failed-ac3*` (this tool's or media-audio-compat's work in progress or failure), in the film's folder
   or in its **work folder** (below), and any file that already has a `<file>.orig-video`.
4. **Check space.** Free space must exceed 2× the file and 500 GB (`MIN_FREE_GB`), or the run stops.
5. **Encode** (CPU, `nice -n 15`, 2 cores): x264 `-preset veryfast -crf 18 -profile:v high -pix_fmt
   yuv420p -sc_threshold 0`, a keyframe every 2 s (`-force_key_frames 'expr:gte(t,n_forced*2)'`), the
   frame timing left as is. **All audio, subtitle and attachment streams are copied untouched**, chapters
   and metadata kept, same container (mkv stays mkv; mp4 stays mp4 with `-movflags +faststart`). Output
   `<stem>.tmp-kf.<ext>` in the **work folder** (below), `ffmpeg -n` (never overwrites). Files with other stream types
   (data, timecode…) are listed `SKIP-ODD-STREAMS`, never half-copied. Every video, audio and subtitle
   stream gets an explicit `-disposition:<type>:<n> +default|-default` copied from the original (the other
   flags, such as forced or hearing impaired, are copied by ffmpeg). **Why:** with no `-disposition` option
   at all, the `ffmpeg` program itself marks the first stream of a type as default when there are two or
   more and none is default. Until 2026-12-23 that turned on a default subtitle in the output, the verify
   rejected it, and the Job failed every night. The matroska muxer's `-default_mode` was not the cause
   (it is already `passthrough` in jellyfin-ffmpeg 8.1.3).
   **mkv cover art** (an attachment that shows up as an `attached_pic` video stream) is extracted and
   attached again: a plain stream copy would turn it into an ordinary video track, which the verify rejects.
6. **Verify** before touching anything: duration within 2 s; the same video/audio/subtitle/attachment
   streams (codec, size, channels, language, **every disposition flag**: default, forced, hearing impaired…); the new video is h264 yuv420p; the **max
   gap in the same 5 windows is at most 2.2 s**.
7. **Swap by rename (`mv --no-copy`), never delete:** original → `<file>.orig-video` (refused if that name exists), then
   the new file → the original name. If the second rename fails, the first is undone at once and the failure
   is reported loudly. The media file is never renamed otherwise, so Radarr keeps tracking it.

**If anything fails** (ffmpeg error, a verify check, the original changed while encoding): the output is
renamed `<stem>.failed-kf` and stays in the work folder, outside the library, the original is untouched, the
failure goes to the ledger, the run **goes on with the other folders**, and the Job **ends Failed** so
you see it. That film's folder is skipped on the next nights until you look and delete the `.failed-kf`; the skip
is only the presence of that file (the ledger is not consulted), so the next run then tries again. There
is no fallback encoder and no silent skipping.

Jellyfin is **not** asked to rescan (no API key here by design); it sees the new file at its next scheduled
library scan (or run *Dashboard → Scheduled Tasks → Scan Media Library*).

## The work folder: unfinished files are never in the library

Temp and failed outputs live in `data/keyframe-compat/work/`, which mirrors the film's full pod path:

```
/data/keyframe-compat/work/data/media/movies/<Folder>/<stem>.tmp-kf.mkv
```

Until 2026-12-25 the temp file was built beside the original. A Jellyfin scan during an encode listed it as
a second copy of the film. The Jellyfin LXC mounts only `data/media` (read-only) and `data/transcodes`, so it
cannot see the work folder. The work folder is on the same NAS volume and the same pod mount as the library,
so moving the verified file into place is still an atomic rename. The script refuses to start if `WORK_DIR`
overlaps a library root, stops before encoding if the work folder is on another filesystem, and never copies
(`mv --no-copy`). There is no fallback to the old location. No Jellyfin ignore rule is needed or added.
media-audio-compat still builds its `*.tmp-ac3.mkv` beside the original (it is suspended): the same ghost
entry can appear if it is enabled again.

## Time, and how a night is bounded

CPU x264 `veryfast` ran about 1.2× real time on 3 cores; on this pod's 2 cores plan for **0.7 to 0.8×**:
a 2-hour film takes **about 2.5 to 3 hours**, so a night holds about two films. `STOP_AFTER_HOURS`
(default 6) works like this: a file is only **started** if its estimated time (`duration / ENCODE_SPEED`)
fits before that many hours after the run began, otherwise `SKIP-NO-TIME` and it waits for a later night.
A film longer than about `STOP_AFTER_HOURS × ENCODE_SPEED` (about 4 h of film) never fits and is logged
`SKIP-NO-TIME` every night: to do it, run it by hand with `ONLY_FILE`, `STOP_AFTER_HOURS=0` and a longer
`activeDeadlineSeconds` on that one Job.
The Job also has a hard deadline of 7 h (`activeDeadlineSeconds`). A stop (deadline, or `kubectl delete job`)
is **clean for the files**: ffmpeg is stopped, the half-made file becomes `<stem>.failed-kf` in the work folder, the original is
untouched, the script exits 0 with a ledger line `interrupted`. But when the deadline fires, **Kubernetes
shows the Job as Failed (DeadlineExceeded)** whatever the script says. That `.failed-kf` also **blocks that
folder** on later nights until you delete it. The time estimate is there to make this rare.

## Not at the same time as media-audio-compat

Both tools edit the same files. They differ in schedule (audio 01:30, this one 03:00; audio is suspended
today), both use `concurrencyPolicy: Forbid`, each skips a folder holding the other's temp or failed files
(media-audio-compat looks only in the film's folder, so it no longer sees this tool's; the lock still keeps
them apart), and **each refuses to start while the other holds its lock** (`data/audio-compat/lock`,
`data/keyframe-compat/lock`). If the audio tool is running at 03:00, this Job fails with a clear message and
tries again the next night. This tool only looks at video; a file without 5.1 or AC3 audio is treated like any other.

## Control it

Everything below needs the cluster kubeconfig.

```sh
# PAUSE (every future run exits at once): set ENABLED to "false" in the control ConfigMap
kubectl -n media patch configmap media-keyframe-compat-control --type merge -p '{"data":{"ENABLED":"false"}}'
# and the same with "true" to resume. (In git: k8s/apps/media-keyframe-compat/cronjob.yaml; Flux resets
# a hand edit to the git value, so for a lasting change edit the file.)
# Or stop the schedule entirely: suspend the CronJob
kubectl -n media patch cronjob media-keyframe-compat -p '{"spec":{"suspend":true}}'

# PLAN: what would be done, changes nothing
kubectl -n media create job --from=cronjob/media-keyframe-compat kf-plan --dry-run=client -o yaml \
  | kubectl set env --local -f - MODE=plan -o yaml | kubectl create -f -
kubectl -n media logs -f job/kf-plan

# ONE FILE (ignores NEWER_THAN, still honours the 15 min rule, the free-space rule and folder checks)
kubectl -n media create job --from=cronjob/media-keyframe-compat kf-one --dry-run=client -o yaml \
  | kubectl set env --local -f - ONLY_FILE="/data/media/movies/<Folder>/<file>.mkv" MAX_FILES=1 -o yaml \
  | kubectl create -f -

# STOP a running job (clean, see above)
kubectl -n media delete job <name>
```

To also fix the **existing library**, set `NEWER_THAN` back (e.g. `2000-01-01T00:00+00:00`, or `all`) in
`cronjob.yaml` and push; the nightly job then works through it, smallest first. Do that only when you want
every h264 film that has wide keyframes re-encoded (hundreds of GB of extra space while `.orig-video`
backups exist, many nights of CPU).

Folders to leave alone (optional, **not in git**): ConfigMap `media-keyframe-compat-exclude`, key
`EXCLUDE_DIRS`, one absolute path per line (it exists today with the two films G.A.R.T.H. already handled).

## Ledger

```sh
IMG=docker.io/jellyfin/jellyfin:12.4@sha256:fea863d0cd9ec445985d9c75fc6ed64e38a1d2766cf0c250a33d553f4fc1b771
kubectl -n media run kf-ledger --rm -i --restart=Never --image=$IMG \
  --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":1000},"volumes":[{"name":"d","persistentVolumeClaim":{"claimName":"media-data"}}],"containers":[{"name":"c","image":"'$IMG'","command":["tail","-n","20","/data/keyframe-compat/ledger.jsonl"],"volumeMounts":[{"name":"d","mountPath":"/data","readOnly":true}]}]}}'
```

`result` is `done` (with `gap_before_s`, `gap_after_s`, sizes, seconds, backup), `failed` (`error`, `kept`),
`interrupted`, `skipped-recent`, `skipped-busy`, `skipped-orig-exists` or `stopped-low-space`. The Job log
(`kubectl -n media logs job/<name>`) has one `GAP` line per file and one `BUILD`/`DONE` pair per encode.

## Restore one film (undo)

The original is beside the new file. Rename it back over the new one, from a pod on `media-data` or any
machine with the NAS media folder mounted read-write:

```sh
cd "/data/media/movies/<Folder>"
mv -f -- "<file>.mkv.orig-video" "<file>.mkv"
```

Then let Jellyfin rescan. The nightly job would fix that file again (it is still newer than `NEWER_THAN`);
to prevent it add the folder to `media-keyframe-compat-exclude`. After a few films have played fine, free
the space: `find /data/media/movies -name '*.orig-video' -printf '%s\t%p\n' | sort -n` (look first), then
delete what you no longer need.

## Known limits

- **CPU only, slow:** no GPU in the cluster; ~0.7-0.8× real time on 2 cores, about two films a night.
- **Roku/Jellyfin only:** it fixes one HLS problem for this client. Re-encoded video is a new generation
  (CRF 18 veryfast: file size usually shrinks a little, quality is not bit-identical; 10-bit or HDR h264 is
  converted to 8-bit yuv420p). Other clients do not need it.
- mp4/m4v only: ffmpeg's mp4 writer always enables one track of each type. A source with **no** default
  audio or **no** default subtitle track cannot be reproduced; the verify then fails (loudly). None of the
  library's mp4 films was like that on 2026-12-23. Put such a folder in the exclude list.
- h264 in mkv/mp4/m4v only; one real video stream; no data streams; films only (not TV).
- Detection samples 5 windows (about 10 minutes of a 2-hour film): a file that is regular in those
  windows but not elsewhere is not caught; the verify uses the same windows.
- A clean stop leaves a `.failed-kf` that must be deleted by hand before that folder is retried.
- Jellyfin only sees the change at its next library scan.

## Troubleshooting

- **Job Failed**: `kubectl -n media logs job/<name>`: `FAILED <file>: <reason>` lines name each file; the
  last line says how many. Nothing was deleted or overwritten. Fix or exclude the file, delete its
  `.failed-kf` (the log line gives the path, under `data/keyframe-compat/work/`), run again.
- **"media-audio-compat is running"**: wait, or if no audio pod exists remove `data/audio-compat/lock`.
- **"another run holds …/lock"**: a previous run was killed hard (OOM, node loss). If no
  `media-keyframe-compat` pod is running, remove the folder `data/keyframe-compat/lock`.
- **Low space stop**: delete `.orig-video` / `.orig-audio` backups you no longer need.

## Remove

Delete `k8s/apps/media-keyframe-compat/` and its line in `k8s/apps/artzima/kustomization.yaml` (and the
hand-made `media-keyframe-compat-exclude` ConfigMap). Fixed files stay fixed; backups and the ledger stay
on the NAS.

## Test

`keyframe-compat.sh selftest` makes small synthetic clips under `/tmp` (mkv with AC3, subtitle, chapters
and a font; mkv and mp4 with several subtitles and various default/forced flags and cover art; mp4; an already-regular file; hevc; a recent file; an old file; a folder with a failed file; a
folder with a backup) and checks plan (changes nothing), a `WORK_DIR` inside the library (refused), an ffmpeg
failure after partial output, a SIGTERM mid-encode and a forced verify failure (the temp output is outside the
library, the library listing is unchanged, `.failed-kf` in the work folder, original
byte-identical, folder skipped until the `.failed-kf` is removed), a run with the `-disposition` options
stripped (the verify must catch the changed default flag), every flag preserved, the fix of both containers, faststart, chapters and attachment kept, and a second run that
does nothing. It needs the image, not the library:

```sh
kubectl -n media run kf-selftest --rm -i --restart=Never \
  --image=docker.io/jellyfin/jellyfin:12.4@sha256:fea863d0cd9ec445985d9c75fc6ed64e38a1d2766cf0c250a33d553f4fc1b771 \
  --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":1000}}}' \
  --command -- sh -c 'cat >/tmp/a.sh; bash /tmp/a.sh selftest' < k8s/apps/media-keyframe-compat/keyframe-compat.sh
```

`make lint` runs `bash -n` and shellcheck on the script.
