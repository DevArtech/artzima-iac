# Series sort: films of one series in release order

**Problem.** "Sort: Title" (Jellyfin web and the Roku app) sorts by `SortName`, so a series comes out
alphabetically: *The First Purge*, *The Forever Purge*, *The Purge*, *Anarchy*, *Election Year*.

**Fix.** Each film of a series gets Jellyfin's **ForcedSortName** `<series> <release year> <title>`
(`Purge 2013 The Purge`, `Purge 2014 The Purge: Anarchy`). The series then sits where its name sorts, in
release order. The title shown does not change; no other field, file or setting is touched.

**Why not Jellyfin collections.** A collection (BoxSet) is a separate entry: the web and the Roku app list
it on a "Collections" tab, and the Roku Movies grid does not ask Jellyfin to fold films into collections.
This library had none, and `AutomaticallyAddToCollection` is off. SortName is what both grids use.

| What | Where |
| --- | --- |
| Tool | `k8s/apps/media-series-sort/series_sort.py` (Python, stdlib), tests `test_series_sort.py` (`make lint`) |
| CronJob | `media/media-series-sort`, **04:45** (lab time zone); also NetworkPolicy and the knobs ConfigMap |
| Keys | ExternalSecret `media/media-series-sort`: `/k8s/media/RADARR_API_KEY`, `/k8s/media/JELLYFIN_API_KEY` |
| Alerts | a failed run = a failed Job = `KubeJobFailed` |

## Rules

- Series membership is Radarr's `collection` (from TMDb), matched to Jellyfin by TMDb id, else by file path.
- Only series with **2 or more films in Jellyfin**. A film that drops out of that (sibling removed) gets its
  forced name cleared again.
- Series name = collection title without a trailing "Collection" / " - Collection" and a leading "The ".
- Year = Jellyfin's release year. If two films of a series share it, both get the full premiere date
  (`<series> 2026 06 23 <title>`). Spaces, not hyphens: Jellyfin deletes `-` from sort names, which would
  make `20260623` one number that sorts after every later year.
- A sort title **you** set by hand (not of the shape above) is never overwritten; the log says so.
- A film Radarr has that Jellyfin has not scanned yet is logged and picked up a later night.
- Fails (exit 1) on: an unreachable or refusing API, an empty film list, Radarr without any collection, a
  series film without a release date, a write that did not stick or changed any other field (it stops at
  the first one).

Jellyfin has no "lock sort title" field (`LockedFields` has none, and `LockData` would freeze the whole
item). Tested on one film: a metadata refresh with "replace all metadata" **off** keeps the forced name
(it did reorder two pairs of crew credits, which is the refresh, not this tool). "Replace all metadata"
was not tested; if it clears the name, the next run sets it again.

## TMDb groups films differently than you want

Edit `ConfigMap media-series-sort-control` in `cronjob.yaml`, commit, push:

- **A film TMDb leaves out** (seen: *Transformers: Rise of the Beasts* has no collection; it happens to
  sort right after the others anyway): `ASSIGN: '{"<its TMDb id>": "Transformers"}'`. The name must be the
  series name as in the sort titles.
- **A series you do not want grouped** (e.g. a loose pairing): add its TMDb collection id to
  `EXCLUDE_COLLECTIONS`. Forced names from before are cleared on the next run.
- **One film out of a series:** `ASSIGN: '{"<its TMDb id>": ""}'`.

The TMDb id is in the film's themoviedb.org URL, and in Radarr.

## Run, check

```sh
kubectl -n media create job --from=cronjob/media-series-sort series-sort-manual-1
kubectl -n media logs job/series-sort-manual-1     # every change, then "N films, M changed"
```

Preview without writing: set `MODE: "dry-run"`.

## Undo

1. **Stop the nightly run first** (or it puts the names back): set `ENABLED: "false"` in `cronjob.yaml`,
   commit, push, and wait for Flux.
2. Clear every name this tool wrote (hand-set ones stay). Run the tool on the Jellyfin host, which has an
   API key in `/etc/jellyfin-subtitle-warm/api-key` (add `MODE=dry-run` to preview):

   ```sh
   ssh root@<jellyfin LXC> 'JELLYFIN_URL=http://localhost:8096 \
     JELLYFIN_API_KEY=$(cat /etc/jellyfin-subtitle-warm/api-key) python3 -I - --undo' \
     < k8s/apps/media-series-sort/series_sort.py
   ```

By hand for one film: Jellyfin web, the film, Edit metadata, empty "Sort title", Save.
