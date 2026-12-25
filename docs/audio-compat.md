# Audio compatibility: a Dolby Digital track for the Roku

The Roku (Jellyfin Roku app) can't play DTS, DTS-HD MA, TrueHD or multichannel FLAC/PCM. When that is
a video's **only** audio, the film plays **silent** (first seen with a DTS-only Blu-ray rip,
2026-12-03). `media-audio-compat` fixes those files for good. It keeps every original stream untouched
and adds **one Dolby Digital (AC3) track**, made the default audio, which every Roku plays directly.

| | |
|---|---|
| Manifests | `k8s/apps/media-audio-compat/` (own folder, easy to remove): `cronjob.yaml` (knobs ConfigMap, CronJob, NetworkPolicy), `audio-compat.sh` (the tool, bash, mounted from a ConfigMap) |
| Namespace | `media`, on the shared `media-data` volume (the same NAS folder Radarr/Sonarr write), as `media_puid:media_pgid` |
| Image | `docker.io/jellyfin/jellyfin:12.4@sha256:fea863d0…`, used only for its jellyfin-ffmpeg 8.1 (`/usr/lib/jellyfin-ffmpeg/{ffmpeg,ffprobe}`). Pinned by digest; Renovate proposes bumps ("container images" group: digest bumps automerge after CI, a new minor waits for you) |
| Security | non-root, no privilege escalation, all capabilities dropped, seccomp RuntimeDefault, read-only root filesystem, CPU 2 / 2 GiB limits, **NetworkPolicy: no ingress, no egress** (no DNS, no API, no internet), no secrets |
| Schedule | CronJob created **suspended**: nothing runs unless you start it (below). `suspend: false` = nightly at 01:30 |
| Ledger | `data/audio-compat/ledger.jsonl` on the NAS (outside `media/`: no library sees it), one JSON line per file |
| Library roots | `/data/media/movies` and `/data/media/tv` only. Music and anything else are never read or written |

## What it does to one file

Classes (the same code classifies for the audit and for the job, `audio-compat.sh audit`):

- **OK**: at least one Roku-safe audio stream (AAC, AC3, E-AC3, MP3; or stereo/mono FLAC, PCM, Opus,
  Vorbis, MP2, ALAC). Left alone. Every file this tool has converted is OK afterwards, so runs are
  **resumable and idempotent**.
- **NEEDS-AC3**: Matroska (`.mkv`), every audio stream convertible but not Roku-safe, one audio
  language, one video stream, nothing odd. These are converted.
- **SPECIAL**: never touched, listed for a decision: other containers (mp4, avi, ts…) without safe
  audio, no audio, unknown codecs, data streams, several video streams, **several audio languages**
  (which one gets the AC3?), ffprobe errors.

Folders named `sample(s)`, `extra(s)`, `trailer(s)` are skipped.

For a NEEDS-AC3 file, **one file at a time, smallest first**:

1. **Skip** it if it changed in the last 15 min (`MIN_AGE_MINUTES`), if its folder holds any
   `*.tmp-ac3.mkv` or `*.failed-ac3` (work in progress, ours or by hand), or if `<file>.orig-audio`
   already exists. **Stop** if the NAS volume has less than 2× the file size or less than 500 GB free
   (`MIN_FREE_GB`).
2. **Build** `<stem>.tmp-ac3.mkv` beside the original (`nice -n 15`, `ffmpeg -n` = never overwrite,
   one file at a time, so the NAS keeps headroom for streaming; `READRATE` can cap the read speed,
   but it is off: in jellyfin-ffmpeg 8.1 `-readrate 20` ran these films at about 1× real time). All video,
   audio and subtitle streams are copied untouched, in their order. Then one AC3 track, then the
   attachments (fonts). The AC3 is made from the best audio stream: most channels, lossless
   preferred, commentary tracks never. ≤ 5.1 keeps its layout, 7.1/6.1 is downmixed to 5.1.
   640 kb/s for 5.1, 448 kb/s for 3–5 channels, 192 kb/s stereo. Title `Dolby Digital 5.1` (or the
   right layout), language copied. **The AC3 becomes the default audio, every other audio track loses
   its default flag.** Chapters, global and stream metadata are kept.
3. **Verify** before touching anything:
   - every original stream is still there (type, codec, size, pixel format, channels, language);
   - the new stream is AC3 with the expected channels, default and the right language, and no other
     audio track is default;
   - the duration is within 1 s and the file size is the original's plus the expected AC3 size;
   - a **5-minute decode test of the new track from the middle of the film**: ffmpeg exits 0, prints
     no decode errors, `volumedetect` is not silent (-91 dB), and it is not more than 10 dB quieter
     than the same 5 minutes of the source track.
4. **Swap by rename, never delete**: original → `<file>.orig-audio` (Jellyfin, Radarr and Sonarr
   ignore that extension), then the new file → the original name. Ledger line `done`.

Any unexpected error **stops the whole run loudly** (job Failed, full message in the log, ledger line
`failed`). An unfinished output is renamed `<stem>.failed-ac3` (not a video extension, so Jellyfin
ignores it). Its folder is then skipped until you look at it. No fallback encoder, no silent skipping.

Jellyfin is **not** asked to rescan. That would need an API key, and this job has no secrets and no
network. Jellyfin sees the changed files at its next scheduled library scan (`Scan Media Library`
task). Until then it still believes the file has only the old track. To see it sooner, run
*Dashboard → Scheduled Tasks → Scan Media Library* yourself.

## Run it

Everything below needs the cluster kubeconfig (`make talos-env` / the runtime kubeconfig).

```sh
# What would it do? (read-only; prints one WOULD line per NEEDS-AC3 file)
kubectl -n media create job --from=cronjob/media-audio-compat ac3-plan --dry-run=client -o yaml \
  | kubectl set env --local -f - MODE=plan -o yaml | kubectl create -f -
kubectl -n media logs -f job/ac3-plan

# Exactly one file, end to end
kubectl -n media create job --from=cronjob/media-audio-compat ac3-one --dry-run=client -o yaml \
  | kubectl set env --local -f - ONLY_FILE="/data/media/movies/<Folder>/<file>.mkv" MAX_FILES=1 -o yaml \
  | kubectl create -f -

# Everything (sequential, can take many hours; leave it running)
kubectl -n media create job --from=cronjob/media-audio-compat media-audio-compat-manual-1
kubectl -n media logs -f job/media-audio-compat-manual-1
```

Stop a run: `kubectl -n media delete job <name>`. The pod gets SIGTERM, ffmpeg is stopped, the
half-made file becomes `*.failed-ac3`, and the original is untouched. Pause every future run:
`ENABLED: "false"` in `media-audio-compat-control`. Bound a night's work: `STOP_AFTER_HOURS`.

Folders to leave alone (optional, **not in git**; library titles are private):

```sh
kubectl -n media create configmap media-audio-compat-exclude \
  --from-literal=EXCLUDE_DIRS="/data/media/movies/<Folder>"   # one absolute path per line
```

## See what it did: the ledger

```sh
IMG=docker.io/jellyfin/jellyfin:12.4@sha256:fea863d0cd9ec445985d9c75fc6ed64e38a1d2766cf0c250a33d553f4fc1b771
kubectl -n media run ac3-ledger --rm -i --restart=Never --image=$IMG \
  --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":1000},"volumes":[{"name":"d","persistentVolumeClaim":{"claimName":"media-data"}}],"containers":[{"name":"c","image":"'$IMG'","command":["tail","-n","20","/data/audio-compat/ledger.jsonl"],"volumeMounts":[{"name":"d","mountPath":"/data","readOnly":true}]}]}}'
```

Or the job log (`kubectl -n media logs job/<name>`): one `BUILD` and one `DONE` line per file. Ledger
fields: `time`, `run`, `result` (`done`, `failed`, `skipped-recent`, `skipped-tmp-exists`,
`skipped-orig-exists`, `stopped-low-space`), `file`, `orig_bytes`, `new_bytes`, `added`, `title`,
`source`, `language`, `duration_s`, `mean_volume_db`, `source_mean_volume_db`, `seconds`, `backup`,
`error`, `kept`.

## Undo one file

The original is untouched beside the new file. Rename it back over the converted file:

```sh
# in a pod on media-data as media_puid (e.g. the ledger command above with readOnly false and "sh"),
# or from any machine that mounts the NAS media folder read-write:
cd "/data/media/movies/<Folder>"
mv -f -- "<file>.mkv.orig-audio" "<file>.mkv"    # the converted file is replaced by the original
```

Then let Jellyfin rescan. The tool would convert that file again on its next run. To prevent that, add
its folder to `media-audio-compat-exclude`.

## Free the space: delete the backups

Each converted file keeps its original as `<file>.orig-audio`, so the library holds **both** until you
decide. Once a few films have played fine on the Roku, list them and delete them:

```sh
find /data/media/movies /data/media/tv -name '*.orig-audio' -printf '%s\t%p\n' | sort -n   # look first
find /data/media/movies /data/media/tv -name '*.orig-audio' -delete                        # then delete
```

Leftover `*.failed-ac3` files (only after a failed run) can be deleted the same way once you have read
the failure.

## Not at the same time as media-keyframe-compat

[`media-keyframe-compat`](keyframe-compat.md) (nightly 03:00) edits the same files. This tool skips a folder
holding its `*.tmp-kf.*` / `*.failed-kf*` files (since 2026-12-25 it keeps those in
`data/keyframe-compat/work/`, outside the film's folder, so only the lock matters), and **refuses to start while it holds its lock**
(`data/keyframe-compat/lock`); it refuses the same way in the other direction.

## Troubleshooting

- **Job Failed**: `kubectl -n media logs job/<name>` ends with `FATAL: <file>: <reason>`. Nothing was
  deleted or overwritten. The unfinished output is `<stem>.failed-ac3` beside the original. Fix or
  exclude the file, delete the `.failed-ac3`, run again.
- **"another run holds …/lock"**: a previous run was killed hard (OOM, node loss). If no
  `media-audio-compat` pod is running, remove the folder `data/audio-compat/lock` and run again.
- **Low space stop**: free space first (delete `.orig-audio` backups you no longer need).

## Remove

Delete `k8s/apps/media-audio-compat/` and its line in `k8s/apps/artzima/kustomization.yaml`, and the
hand-made `media-audio-compat-exclude` ConfigMap if you made one. Converted files stay converted, and
backups and the ledger stay on the NAS.

## Test

`audio-compat.sh selftest` builds synthetic files under `/tmp` and converts them. They cover DTS 5.1
with subtitles, chapters and a font, 7.1 PCM with a stereo DTS commentary track, AAC (must stay OK),
two languages (SPECIAL), an excluded folder and an `extras/` folder. It needs the image, not the
library:

```sh
kubectl -n media run ac3-selftest --rm -i --restart=Never \
  --image=docker.io/jellyfin/jellyfin:12.4@sha256:fea863d0cd9ec445985d9c75fc6ed64e38a1d2766cf0c250a33d553f4fc1b771 \
  --overrides='{"spec":{"securityContext":{"runAsNonRoot":true,"runAsUser":1000}}}' \
  --command -- sh -c 'cat >/tmp/a.sh; bash /tmp/a.sh selftest' < k8s/apps/media-audio-compat/audio-compat.sh
```

`make lint` runs `bash -n` and shellcheck on the script.
