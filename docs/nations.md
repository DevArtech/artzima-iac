# Nations

The operator's browser strategy game: one persistent world that every player shares, at `https://nations.<domain>`.
Source and image: the private repo `DevArtech/nations`, whose own GitHub Actions build the private package
`ghcr.io/devartech/nations`. The game's own docs: `docs/nations.md` and `docs/notes/releases.md` in that repo.

| What | Where |
|---|---|
| Server, wall | `k8s/apps/nations/` (HelmRelease, NetworkPolicy) |
| Invite code | `k8s/secrets/nations/nations.yaml` (ExternalSecret → Secret `nations/nations`) |
| Route, DNS, tunnel | `/apps.yaml` entry `nations` → `make render` (Traefik) + `make cf-plan cf-apply` (Cloudflare) |
| Data | `/data` on PVC `nations` (nfs-artnas, Retain; NAS `<k8s share>/nations/nations`): `world.json`, `accounts.json`, `push-keys.json`, `push.json`, `releases/` |
| Backup | VolSync/restic → B2 nightly 11:14 UTC (`backups.yml`, [backups](backups.md)); a copy on the operator's PC before every release |

It ran on the operator's PC until 2026-12-30; the world and accounts were moved here unchanged.

## Who can get in

It is **public**, with no Cloudflare Access. Without an account one sees the sign-in page, the static page files and the
world's name. **New accounts are closed** (operator,
2026-12-30) to all but those with an invite made in the game (below); an existing one signs in with its username and password.

- Limits per client address (Cloudflare's `CF-Connecting-IP`; an IPv6 /64 counts as one): 600 requests a minute, 20 sign-ins in 15
  minutes, 10 tries at a new account and 20 looks at an invite an hour. 5 wrong passwords shut a username for that address for 15 minutes.
- Request bodies: 4 KB without an account, 2 MB with one. Passwords: scrypt (N=2^15). Sessions: `HttpOnly`, `Secure`,
  `SameSite=Strict`, 30 days, stored hashed.
- One non-root pod (uid 1000), read-only root filesystem, no capabilities, no service-account token; only Traefik may
  connect to it, and it may connect only to DNS and to public IPv4 addresses on 443 (for notifications).

## Open or close new accounts

One setting: `NATIONS_SIGNUP` in `k8s/apps/nations/helmrelease.yaml`. `open` takes new accounts, with the fixed invite code
(`INVITE_CODE`); anything else takes none, except by an invite made in the game. Change it, commit, push; Flux restarts the server (half a minute).
While it is closed, do not go back to game build `7e3514f02546` or before: those do not know the setting and take anyone with the code.

## Invite a friend

In the game: **Nations** (top right) → **Invite players**. Choose for how many people and how long, then share the link or code;
the same screen shows who joined and revokes it. It works while new accounts are closed. (From the first game release after 2026-12-31.)

Who may: the player ids in `NATIONS_INVITERS` (`k8s/apps/nations/helmrelease.yaml`), now only the operator's. List the ids with
`kubectl -n nations exec deploy/nations -- node --experimental-strip-types scripts/reset-password.ts`. Taking an id out also
stops the open invites that player made; codes are kept only as hashes, in `accounts.json`.

**The fixed code**, only while new accounts are open (above):

1. Infisical → the **k8s** project → production → `/k8s/nations` → `INVITE_CODE`.
2. Send the friend `https://nations.<domain>` and the code: **New here? Make an account**.

**Change the code** (existing accounts keep working): edit the value in Infisical (8 characters or more), then

```sh
kubectl -n nations annotate externalsecret nations force-sync=$(date +%s) --overwrite
kubectl -n nations rollout restart deploy/nations   # half a minute away; open pages wait and carry on
```

**A forgotten password** (types it hidden, signs that account out everywhere):
`kubectl -n nations exec -it deploy/nations -- node --experimental-strip-types scripts/reset-password.ts <username>`

## Notifications

Players turn them on for each phone or computer in the game (**Menu** → **Notifications**). The server sends them itself by Web Push to the
browser makers' push services (Google, Mozilla, Apple, Microsoft), sealed so that those cannot read them. `NATIONS_PUSH: "1"` in the
HelmRelease turns this on; take it out to send none. The wall lets the pod out on 443 for it (`networkpolicy.yaml`).

- `/data/push-keys.json`: the server's key pair, made at the first start and never again; nightly backed up with `/data`. It is a secret:
  never in git or logs. If it is lost, a new one is made, and each device is signed up again when its player next opens the game.
- `/data/push.json`: which devices, and what each player wants to be told of. A device goes when its player signs out or its push service says it is gone.
- Nothing arrives? `kubectl -n nations logs deploy/nations | grep -i notif`: "notifications on" at the start, and "not taken by … no answer" if the wall is in the way.

## Release

From the game's repository, on the operator's PC: `node scripts/release.mjs` (landing a branch ends with it). It runs every
test, tries the build on a copy of the live world, has GitHub build the image, copies the world to
`~/.local/share/nations-backups`, commits the `tag:` line of `k8s/apps/nations/helmrelease.yaml` here, asks Flux to hurry, and checks
the build at `https://nations.<domain>/api/world`. If that does not answer, it puts the old line back. `--back` returns to the
release before. A release takes the game away for about half a minute; open pages reload by themselves.

By hand it is the same line: `<commit>@sha256:<digest>` from the image workflow's job summary.

## Restore

The server refuses to start without `world.json`, and the world must be of the seed and size in the HelmRelease.

- **From a copy on the PC** (`lab-*.tar`) or any tar of `world.json` and `accounts.json`, in the game's repository:
  `node scripts/lab.mjs restore FILE.tar`. It suspends the HelmRelease, stops the server, puts the files in with a temporary pod
  (what was there goes to `/data/replaced-<time>/`), starts the server, checks it and resumes the HelmRelease.
- **From B2:** stop the server (`flux suspend helmrelease nations -n nations && kubectl -n nations scale deploy/nations --replicas=0`),
  [restic restore of a PVC](backups.md#restore-runbook-restic-restore-of-a-pvc) (namespace and PVC `nations`, repository Secret
  `nations-restic`, uid/gid 1000), then `flux resume helmrelease nations -n nations` and `kubectl -n nations scale deploy/nations --replicas=1`.
- **To the world of an earlier release:** the folders in `/data/releases/` are named by time and by the build that left them.

Never run a second server on these files or raise `replicas`: each server writes the whole world, over the other's.

## Undo

- **Bad release:** `node scripts/release.mjs --back` in the game's repository, or `git revert` the pin commit here and push.
- **Take it offline, keep everything:** `flux suspend helmrelease nations -n nations && kubectl -n nations scale deploy/nations --replicas=0`;
  back with `flux resume helmrelease nations -n nations && kubectl -n nations scale deploy/nations --replicas=1`.
- **Remove entirely:** copy the world first (`node scripts/lab.mjs backup`), revert the commit that added it and push; Flux prunes the app,
  route, Secret and namespace. The PVC is `Retain`: the NAS folder and the B2 repository stay. Then `make cf-plan cf-apply`
  removes the tunnel rule; the DNS record has `prevent_destroy` (see `tofu/cloudflare/main.tf`).
