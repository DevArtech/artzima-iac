# Virus scan for torrents

Sonarr, Radarr and Lidarr import a torrent only after ClamAV has scanned all of it. No scan, no import.
Why it is built this way: [decisions, Malware protection](decisions.md#media-stack-arr--qbittorrent-via-surfshark--seerr).

```
qBittorrent     data/torrents/<category>/X            the arrs can't see this folder
torrent-scan    waits until X is finished and unchanged for 60 s, sends every file to clamd
   clean     -> data/torrents-scanned/<category>/X    hardlinks; the arr imports within a minute or two
   infected  -> data/torrents/quarantine/<time>_X     stopped and moved, plus a .txt report
   anything else: held, tried again every 5 min
```

| Where | What you see |
|---|---|
| qBittorrent, *Tags* | `scan-clean`, `scan-infected` or `scan-error` |
| The arr's *Activity → Queue* | a held or infected torrent stays there with a warning: "No files found are eligible for import in /data/torrents-scanned/…" |
| Phone (Headquarters) | `TorrentInfected`, `TorrentScanFailed` (15 min), `TorrentScanStuck` (2 h), `TorrentScanDown`. Alerts name the first 8 digits of the torrent's hash, not its title |
| `kubectl -n media logs deploy/torrent-scan` | every verdict, with the file and the signature |

The queue warning also shows for a minute or two on every normal torrent while its scan runs, and Lidarr
may show a *remote path mapping* health error for that time. Both go away with the import.

Same rules as Usenet, because it is the same script (`sabnzbd/clamav-scan.py`): a video or audio file with
the right header sends its first 32 MiB, everything else up to 512 MiB. ClamAV finds known malware, not
all malware.

Torrents added before 2026-12-23 00:00 UTC are left alone: not scanned, moved, tagged or linked.

## Scan by hand

A torrent again (also one from before the gate): in qBittorrent add the tag **`rescan`** to it. The scanner
removes the tag, forgets its old verdict and scans. This can release it, or quarantine it.

Any folder, only looking (it never moves torrents):

```sh
kubectl -n media exec deploy/torrent-scan -- python3 /scan/clamav-scan.py "/data/torrents/music/<folder>"
```

The last line is the result: `ClamAV: clean`, `INFECTED` or `FAILED`.

## An infected torrent

1. In the arr: *Activity → Queue → remove*, tick **blocklist**, so it looks for another release. **Remove from
   download client** also deletes the quarantined files; leave it off to keep them.
2. To end the alert, remove the torrent in qBittorrent (the alert clears about an hour later). The files and
   the report stay in `data/torrents/quarantine/` if you don't tick *delete files*.

Unlike Usenet, an infected torrent is not blocklisted or searched again by itself: it waits for you.

**False positive?** Wait for new signatures (every 6 h) and add the tag `rescan`. If it is clean now, the arr
imports it from where it is; start it again in qBittorrent to seed. There is no switch to skip the scan.

## `scan-error`, or nothing is imported

- `clamd not reachable`: `kubectl -n media get pods -l app.kubernetes.io/name=clamav`. Held torrents go on by
  themselves once it is back; nothing is lost or searched again.
- `no top folder`, `not a regular file`, `already belongs to torrent …`: the torrent is built in a way that can't
  be imported safely. Remove it and grab another.
- `TorrentScanDown`: `kubectl -n media logs deploy/torrent-scan`. It also fires while qBittorrent is unreachable
  (VPN down).
- The scanner runs on qBittorrent's node. If qBittorrent moved to another node, restart the scanner so
  it follows: `kubectl -n media rollout restart deploy/torrent-scan`. Needed after a change of the scripts too.

## Files it keeps

- `data/torrents-scanned/.state/ledger.json`: the verdicts. If it is damaged the scanner refuses to start.
- An hour after a torrent is removed from qBittorrent, its hardlinks in `data/torrents-scanned/` are
  unlinked. A file that has no other name left goes to `data/.recycle/torrent-scan/` instead.
  Nothing empties that folder or the quarantine.

## Roll back

1. **First** remove every torrent tagged `scan-infected` or `scan-error` from qBittorrent (leave *delete files*
   off to keep the files). The arrs still want them, and without the gate they would import them,
   from the quarantine folder too.
2. `git revert` the commit "media: torrents must pass ClamAV before import", push, and wait for Flux. That removes
   the scanner and the empty volume, but not the path mapping, so the arrs still look in `torrents-scanned`.
3. Delete the mapping in each arr (*Settings → Download Clients → Remote Path Mappings*). From here on torrents
   are imported **unscanned**.
4. `data/torrents-scanned/` can be deleted once `find data/torrents-scanned -type f -links 1` lists nothing
   (all of it is hardlinks then).
