# Budgeteer

The operator's household budget, with **real financial data** (bank transactions, receipts, bills). Source and
image: the private repo `DevArtech/budgeteer`, whose own GitHub Actions build the private package
`ghcr.io/devartech/budgeteer`. The app's own docs: `README.md` (settings), `PRODUCT.md` and `DESIGN.md` in that repo.

| What | Where |
|---|---|
| App, Paperless alias, wall | `k8s/apps/budgeteer/` (HelmRelease, `paperless` alias Service, NetworkPolicy + `test_wall.py`) |
| Sealing key | `k8s/secrets/budgeteer/budgeteer.yaml` (ExternalSecret → Secret `budgeteer/budgeteer`) |
| Addresses | **`http://budgeteer`** on the tailnet (Tailscale operator; yours). **`https://budgeteer.<domain>`** in public, ONLY behind Cloudflare Access (`/apps.yaml` `access: required`), for you and your fiancée |
| Access emails | Infisical `/settings/CLOUDFLARE_ACCESS_EMAILS_BUDGETEER` (comma-separated; until set, nothing is published) |
| Data | `/app/data` on PVC `budgeteer` (nfs-artnas, Retain; NAS `<k8s share>/budgeteer/budgeteer`): `budgeteer.db` + `snapshots/` |
| Backup | VolSync/restic → B2 nightly 11:00 UTC (`backups.yml`, [backups](backups.md)); monthly restore self-check |

## Who can get in

Two layers, on every path:

- **Tailnet** (`http://budgeteer`): tailnet devices (the Tailscale ACLs decide which), then a Budgeteer account.
- **Public** (`https://budgeteer.<domain>`): first **Cloudflare Access**, which lets in only the two email addresses
  in `/settings/CLOUDFLARE_ACCESS_EMAILS_BUDGETEER` (a one-time code mailed to that address, 24 h session); then
  a Budgeteer account. The first-run pages `/setup` and `/api/setup` answer **403** through the tunnel, whoever
  asks (`/apps.yaml` `setup_paths`): the household can only be created over the tailnet.
- Inside the cluster, only this app's Tailscale proxy pod and Traefik may connect to it.

## Public access (Cloudflare Access)

The public host is published by `make cf-apply` only when **all** of these hold, in this order:

1. The household exists, created by you over the tailnet (**First start** below).
2. Zero Trust → Settings → Authentication has the **One-time PIN** login method (one click in the Cloudflare
   dashboard; the lab's API token cannot manage login methods).
3. Infisical `/settings/CLOUDFLARE_ACCESS_EMAILS_BUDGETEER` = your address and your fiancée's, comma-separated.
   Until it is set, `tofu/cloudflare` **skips Budgeteer entirely** (no DNS record, no tunnel rule; `make cf-plan`
   warns "NOT published", output `access_pending`), so no `cf-apply` by anyone can publish it without Access.
4. `make cf-plan` shows only: 1 DNS record, 1 tunnel rule change (budgeteer added), 1 Access application, 1 Access
   policy; nothing destroyed. Then `make cf-apply`.
5. Check from outside: `curl -sI https://budgeteer.<domain>` answers a redirect to `<team>.cloudflareaccess.com`
   (the Access login), never the app.

To add or remove a person: edit the Infisical key, `make cf-plan`, `make cf-apply`.

## How your fiancée signs in

1. **You, once:** Budgeteer → Settings → People → add her (her name, a temporary password of 10+ characters,
   role member or admin). Tell her the password another way than the email address you gave Access.
2. **She:** opens `https://budgeteer.<domain>`, sees the Cloudflare Access page, enters **her email** (the one in the
   Infisical key), receives a code by email, types it. Access remembers her for 24 hours.
3. Budgeteer's own sign-in page: her name and the password. Then Settings → Password to choose her own.

You can use the same public address too, or stay on `http://budgeteer` on the tailnet.

## First start: create the household (you, first, over the tailnet)

**The first person to open Budgeteer creates the household and becomes its admin.** Nothing else gates that
first form, so do it as soon as the deploy is done:

1. On a tailnet device, open **<http://budgeteer>**. You land on **Set up**.
2. Household name, your name, a password of at least 10 characters (keep it in your password manager).
3. Then **Settings → People**: you should be the only person. Add your partner there (member or admin).

If the page says **"already set up"** and it was not you: someone on the tailnet got there first. Nothing of yours is
in it yet. Stop and reset it: scale to 0, delete `budgeteer.db` in the NAS folder (only that file, while nothing
is in it), scale back to 1 (see **Undo**), and set up again.

Forgot the only admin password: `kubectl -n budgeteer exec deploy/budgeteer -- node scripts/reset-password.mjs "<name>" "<new password>"`
(signs that person out everywhere). Type it in your own terminal; it lands in your shell history, so clear that line.

The public host cannot be the first visitor: `/setup` and `/api/setup` answer 403 there, and it is published only
after you have done this (see **Public access**).

## Connect the sources (Integrations, admin only)

### Paperless-ngx (receipts and bills)

- **Server address:** type exactly `http://paperless`
  In the pod, `paperless` is an alias Service for the in-cluster Paperless (`paperless.paperless.svc`, port 80);
  in your browser it is the tailnet Paperless, so receipt links open too. Other names (the full `.svc` name, the
  `.ts.net` name) do **not** work: Paperless answers 400 to host names it does not know, and the pod cannot
  reach the tailnet.
- **API token:** the one in Infisical `/operator/PAPERLESS_API_TOKEN` (or make one for a Paperless user that may
  read the documents you want: Paperless → your profile → API token). Budgeteer only reads.
- Then pick the tags and document types for receipts and for bills, and **Save**.

### SimpleFIN Bridge (bank transactions)

1. At <https://beta-bridge.simplefin.org> (your account there), connect your banks, then **New connection → Setup
   token**, and copy the token.
2. In Budgeteer: Integrations → SimpleFIN → paste the token → **Connect**. The token works once; Budgeteer
   trades it for a read-only access address, sealed with `BUDGETEER_SECRET`.
3. Choose where each bank account goes (new, existing, skip), the schedule (SimpleFIN allows about 24 requests a
   day), **Save**.

### Bills mailbox (Gmail over IMAP)

1. Google account → Security → 2-Step Verification on → **App passwords** → create one named "Budgeteer".
2. Integrations → Bills inbox: host `imap.gmail.com`, port `993`, your Gmail address, the 16-letter app password.
3. Choose the folder and the senders to read. Messages stay unread unless you ask otherwise.
   Revoke: delete the app password in Google; then **Disconnect** in Budgeteer.

### Alerts (webhook)

The wall lets the pod out on **https (443) and IMAPS (993) to public addresses only**, so an `https://` webhook on
the internet (for example ntfy.sh) works; an `http://` one, or one inside the lab or on the tailnet (HQ, Grafana),
does not. To allow one: add a rule to `k8s/apps/budgeteer/networkpolicy.yaml` for exactly that target (for
HQ, the `hq-egress` Tailscale proxy pod in namespace `monitoring` on its port, as the tripwire does), `make lint`,
push, then **Send a test** in Settings → Alerts.

## Security notes (review of 2026-12-01)

Full report: `/tmp/budgeteer-security.md` on the workstation at deploy time; the summary:

- Passwords: scrypt (N=2^14) with a per-password salt; sign-in throttled per name (8 failures → 5 min).
  Sessions: random 256-bit token, stored hashed, cookie `HttpOnly`, `SameSite=Lax`, 30 days.
- **https and the cookie.** No fixed `ORIGIN`: `PROTOCOL_HEADER=x-forwarded-proto` lets one server answer both
  `https://budgeteer.<domain>` (Cloudflare sets `X-Forwarded-Proto: https`; Traefik trusts `X-Forwarded-*` only from
  pods, i.e. cloudflared) and `http://budgeteer` (no proxy header). The app marks the session cookie `Secure`
  exactly for https requests (Budgeteer `9233bea`). A fixed `ORIGIN=https://…` would mark it `Secure` on the
  tailnet too, and browsers drop a `Secure` cookie on plain http: your tailnet sign-in would silently fail.
  Proven on a throwaway build: public sign-in → `Secure`; tailnet sign-in → not `Secure`; both 200.
- Cross-site requests: every POST must carry this site's Origin (or none, with `Sec-Fetch-Site` not cross-site),
  and the app only takes JSON bodies (cross-site POST → 403 on both paths).
- Stored logins (SimpleFIN access, Paperless token, IMAP password) are sealed with AES-256-GCM under a key from
  `BUDGETEER_SECRET`, which is **not** on the PVC.
- Server addresses an admin types (Paperless, IMAP, webhook) are fetched by the server. The wall is the backstop:
  the pod cannot reach the Kubernetes API, nodes, NAS, LAN, other pods or the tailnet (tested at deploy).
- Fixed before deploy (Budgeteer commits `bac70bd`, `3bb658a`): journal mode for NFS, daily consistent snapshots, owner-only files, a password
  change signs out your other sessions, a cap on the sign-in throttle table, image hardening.

## Backup and restore

- **What is backed up:** the whole PVC nightly at 11:00 UTC: `budgeteer.db` (a live copy, which can be torn) **and**
  `snapshots/budgeteer-<date>.db`, a consistent copy the app writes after local midnight (7 kept). Restore from a
  snapshot when in doubt.
- **The sealing key** lives in Infisical (`/k8s/budgeteer/BUDGETEER_SECRET`), not in the backup. Lose it and the budget data is
  intact; only the three source logins must be entered again.
- **Monthly self-check:** `backup/restic-restore-test` takes its turn on `budgeteer/budgeteer` (restore + verify).
- **Restore** (pod stopped first: `flux suspend helmrelease budgeteer -n budgeteer && kubectl -n budgeteer scale deploy/budgeteer --replicas=0`):
  [restic restore of a PVC](backups.md#restore-runbook-restic-restore-of-a-pvc) with namespace `budgeteer`, PVC
  `budgeteer`, repository Secret `budgeteer-restic`, `moverSecurityContext: { runAsUser: 1000, runAsGroup: 1000, fsGroup: 1000 }`.
  Then, to use a snapshot: in the NAS folder, move `budgeteer.db` aside and copy `snapshots/budgeteer-<date>.db`
  to `budgeteer.db` (delete any `budgeteer.db-journal`). `flux resume helmrelease budgeteer -n budgeteer`.
- **Export:** Settings → Export (JSON of everything, CSV of transactions) is a second, human-readable copy.

## Update to a new image

One replica, `Recreate`: a deploy is a few seconds of downtime. Database migrations run at start. The nightly
snapshot covers a small change; before a big one, also take a backup now:
`kubectl -n budgeteer patch replicationsource budgeteer-b2 --type merge -p '{"spec":{"trigger":{"manual":"pre-upgrade-1"}}}'`
(change the value each time).

1. Push to `main` in the Budgeteer repo; its `image` workflow checks, builds `ghcr.io/devartech/budgeteer:<sha>` and
   prints `Lab pin line: tag: <sha>@sha256:<digest>` in the job summary. Use a **green** run only.
2. Replace `tag:` in `k8s/apps/budgeteer/helmrelease.yaml`, `make lint`, commit, push. Flux applies it within
   the hour, or at once: `flux reconcile kustomization apps --with-source`.
3. `kubectl -n budgeteer get pod` Ready; `curl -s http://budgeteer/healthz` answers `ok`.

Renovate cannot see the private package, so it never proposes these bumps; its rule says `automerge: false`.

## Undo

- **Close the public door, keep the tailnet:** delete `/settings/CLOUDFLARE_ACCESS_EMAILS_BUDGETEER` (or empty it) and
  `make cf-plan cf-apply`: tofu drops the Access app and policy and the tunnel rule; the DNS record has
  `prevent_destroy` (it then points at a tunnel that answers 404 for it; to delete it, see `tofu/cloudflare/main.tf`).
  Faster, without tofu: Cloudflare dashboard → Zero Trust → Access → Applications → "artzima budgeteer" → remove
  the policy's emails (everyone is then refused), then fix the Infisical key so the next apply agrees.
- **Take it offline, keep data:** `flux suspend helmrelease budgeteer -n budgeteer && kubectl -n budgeteer scale deploy/budgeteer --replicas=0`.
  `flux resume helmrelease budgeteer -n budgeteer` brings it back.
- **Bad image:** `git revert` the pin commit and push.
- **Disconnect a source:** Integrations → the source → Disconnect (the sealed login is erased). Also revoke it at the
  other end (SimpleFIN Bridge connection, Paperless token, Google app password).
- **Remove entirely:** revert the commit that added it and push; Flux prunes the app, wall, alias, Secret and
  namespace. The PVC is `Retain`: the NAS folder `<k8s share>/budgeteer/budgeteer` and the B2 restic repository
  stay (delete by hand only if you are sure). The Infisical key can stay.
