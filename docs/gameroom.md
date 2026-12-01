# The Gameroom

The operator's multiplayer board-game site, at `https://gameroom.<domain>`. Source and image:
the private repo `DevArtech/the-gameroom`, whose own GitHub Actions build the private package
`ghcr.io/devartech/the-gameroom`. The game's own docs: `docs/accounts.md` (accounts, owner,
switches, hash format) and `docs/container.md` (image, environment) in that repo.

| What | Where |
|---|---|
| App, wall | `k8s/apps/gameroom/` (HelmRelease, NetworkPolicy) |
| Owner login for the pod | `k8s/secrets/gameroom/gameroom.yaml` (ExternalSecret → Secret `gameroom/gameroom`) |
| Route, DNS, tunnel | `/apps.yaml` entry `gameroom` → `make render` (Traefik) + `make cf-plan cf-apply` (Cloudflare) |
| Data | `/data/gameroom.db` (SQLite) on PVC `gameroom` (nfs-artnas, Retain; NAS `<k8s share>/gameroom/gameroom`) |
| Backup | VolSync/restic → B2 nightly 11:00 UTC (`backups.yml`, [backups](backups.md)) |

## Who can get in

It is **public**: there is no Cloudflare Access in front. The app's own sign-in is the gate.

- Every page except the sign-in form and `/api/health` + `/api/auth/status` needs an account.
- One **owner** account comes from the pod's environment (below). The owner alone has the front
  desk (`/admin`) and the developer console.
- Two switches, both **off** after the first start: **Gameroom open** (others may sign in and play)
  and **Enrollment open** (anyone who reaches the site may create an account, while it is also open).
  Closing the Gameroom disconnects every non-owner at once.
- The Claude chat of the developer console (`GAMEROOM_DEV_ASK`) is off and could not work here
  anyway (no Claude login in the pod, and the egress wall blocks it).

Hardening in the lab: one non-root pod (uid 10001), read-only root filesystem, no capabilities, no
service-account token; a NetworkPolicy lets only Traefik in on 3001 and nothing out but DNS (the
server needs no internet). Traefik is reached only through the Cloudflare tunnel, so
`APP_TRUST_PROXY=true` is safe: the app's rate limits and sign-in backoff use Cloudflare's
`CF-Connecting-IP`.

## The owner login

- **You keep** the plain login in Infisical, main project, `/operator/GAMEROOM_OWNER_USERNAME` and
  `/operator/GAMEROOM_OWNER_PASSWORD`. Keep a copy in your password manager.
- **The cluster gets** only `/k8s/gameroom/OWNER_USERNAME` (a copy) and
  `/k8s/gameroom/OWNER_PASSWORD_HASH`: the app's `scrypt:ln=16,r=8,p=2:<salt>:<key>` hash of the
  password. `make gen-secrets` creates both **once** (recipes `copy-of:` and `gameroom-scrypt-of:` in
  `scripts/gen_secrets.py`, checked against the app's published test vector by
  `scripts/test_gen_secrets.py`). It never prints them and never overwrites an existing key.
- The app re-seeds the owner from them at every start. The hash must stay the same between starts: a
  different hash counts as a new password and signs the owner out on every device. That is why it is
  generated once and stored, not re-derived on deploys.

### Rotate the owner password (or rename the owner)

1. Change `/operator/GAMEROOM_OWNER_PASSWORD` (or `_USERNAME`) in Infisical.
2. Delete `/k8s/gameroom/OWNER_PASSWORD_HASH` (or `OWNER_USERNAME`) in the k8s project.
3. `make gen-secrets` (creates the missing key from the new value).
4. Wait for ESO (up to 1 h) or force it, then restart the pod at a quiet time (see **Update**):
   ```sh
   kubectl -n gameroom annotate externalsecret gameroom force-sync=$(date +%s) --overwrite
   kubectl -n gameroom rollout restart deploy/gameroom
   ```
   The owner is signed out everywhere and signs in with the new password. A new username renames the
   owner row in place.

## First start: open the Gameroom

After the first deploy (and `make cf-apply`), the Gameroom is **closed**: only the owner can sign in.

1. Go to `https://gameroom.<domain>` and sign in with the owner login.
2. Open **Front desk** in the header (`/admin`).
3. Turn on **Gameroom open**, and **Enrollment open** while friends make their accounts. You can turn
   enrollment off again once everyone has one; existing accounts keep working.

Check from anywhere: `curl -s https://gameroom.<domain>/api/auth/status` shows
`{"gameroomOpen":…,"enrollmentOpen":…,"signedIn":false}`.

No password reset, deletion or disabling of players in the UI yet: see the game repo's
`docs/accounts.md` "Decisions for the operator" (`sqlite3` on the file, with the pod stopped).

## Update to a new image

Every restart or deploy **ends every live game** (games live in memory). One replica, `Recreate`: a
deploy is about 10–20 s of downtime.

1. Merge in the game repo; its `image` workflow builds `ghcr.io/devartech/the-gameroom:<sha>` and
   prints the pin line `tag: <sha>@sha256:<digest>` in the job summary
   (`gh run view <id> --log | grep 'Lab pin line'`). Use a **green** run only.
2. Check nobody is playing:
   ```sh
   kubectl -n gameroom port-forward svc/gameroom 3001:3001 &
   curl -s localhost:3001/api/health   # wait for "liveTables":0,"connectedSockets":0
   ```
3. Replace `tag:` in `k8s/apps/gameroom/helmrelease.yaml`, `make lint`, commit, push. Flux applies it
   within the hour, or at once: `flux reconcile kustomization apps --with-source`.
4. `kubectl -n gameroom get pod` Ready; `curl -s https://gameroom.<domain>/api/health`.

Renovate cannot see the private package (the hosted app has no GHCR token, the same as the patched
Seerr), so it never proposes these bumps; its rule for the image says `automerge: false` in case it
ever can.

## Undo

- **Close it, keep everything:** sign in as owner and turn **Gameroom open** off (everyone else is
  disconnected at once).
- **Take it offline, keep DNS and data:**
  `flux suspend helmrelease gameroom -n gameroom && kubectl -n gameroom scale deploy/gameroom --replicas=0`.
  Cloudflare then answers an error for this host only. `flux resume helmrelease gameroom -n gameroom` brings it back.
- **Bad image:** `git revert` the pin commit and push.
- **Remove entirely:** revert the commit that added it and push; Flux prunes the app, route, Secret
  and namespace. The PVC is `Retain`: the NAS folder `<k8s share>/gameroom/gameroom` and the B2
  restic repository stay (delete by hand only if you are sure). Then `make cf-plan cf-apply` removes
  the tunnel rule; the DNS record has `prevent_destroy`, so either leave it (the tunnel answers 404)
  or follow the removal note in `tofu/cloudflare/main.tf`. Infisical keys can stay.
- **Restore the database:** [backups, restic restore of a PVC](backups.md#restore-runbook-restic-restore-of-a-pvc)
  (namespace `gameroom`, PVC `gameroom`); scale the deployment to 0 first.

## Notes

- **SQLite on NFSv3:** `GAMEROOM_DB_JOURNAL=delete` (WAL needs shared memory, which NFS cannot do).
  The app holds one connection and runs one replica, so there is no lock contention (the 30 s stalls
  the arrs had came from several writers).
- **Backup consistency:** VolSync copies the live file. The database is small and quiet at 11:00 UTC
  (03:00/04:00 Pacific); a torn copy is possible but unlikely. Worst case, restore the previous night.
- **Caps** (app defaults, set explicitly): idle tables removed after 30 min with nobody connected,
  20 spectators per table; per-account 8 and per-address 32 sockets.
