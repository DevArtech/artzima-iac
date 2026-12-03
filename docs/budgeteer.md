# Budgeteer

The operator's household budget, with **real financial data** (bank transactions, receipts, bills). Source and
image: the private repo `DevArtech/budgeteer`, whose own GitHub Actions build the private package
`ghcr.io/devartech/budgeteer`. The app's own docs: `README.md` (settings), `PRODUCT.md` and `DESIGN.md` in that repo.

| What | Where |
|---|---|
| App, Paperless alias, wall | `k8s/apps/budgeteer/` (HelmRelease, `paperless` alias Service, NetworkPolicy + `test_wall.py`) |
| Sealing key, pre-seeded admin | `k8s/secrets/budgeteer/budgeteer.yaml` (ExternalSecret → Secret `budgeteer/budgeteer`) |
| Addresses | **`https://budgeteer.<domain>`** (public, through the tunnel, **no Cloudflare Access**: the app's login is the gate) and **`http://budgeteer`** on the tailnet (yours) |
| Data | `/app/data` on PVC `budgeteer` (nfs-artnas, Retain; NAS `<k8s share>/budgeteer/budgeteer`): `budgeteer.db` + `snapshots/` |
| Backup | VolSync/restic → B2 nightly 11:00 UTC (`backups.yml`, [backups](backups.md)); monthly restore self-check |

## Who can get in

- **Public** (`https://budgeteer.<domain>`): anyone can reach the sign-in page; only people with a Budgeteer account
  get further. There is **no Cloudflare Access** in front (your decision of 2026-12-01: the bank connection is
  read-only). The first-run setup does not exist here (below).
- **Tailnet** (`http://budgeteer`): the same accounts, for tailnet devices only.
- Inside the cluster, only this app's Tailscale proxy pod and Traefik may connect to it.

## The admin is pre-created (no "first visitor becomes admin")

Budgeteer would normally let the first person who opens it create the household and become admin. Here that
page never exists:

- **You keep** the login in Infisical, main project, production, folder `/operator`:
  `BUDGETEER_ADMIN_NAME` (your name as shown in the app and typed at sign-in, max 40 characters),
  `BUDGETEER_ADMIN_PASSWORD` (min 10 characters; keep a copy in your password manager) and
  `BUDGETEER_HOUSEHOLD_NAME`.
- **The cluster gets** only `/k8s/budgeteer/ADMIN_NAME` and `HOUSEHOLD_NAME` (copies) and `ADMIN_PASSWORD_HASH`: the
  password's hash in the app's own format (`scrypt$16384$<salt>$<key>`), made **once** by `make gen-secrets`
  (recipe `budgeteer-scrypt-of:`, checked against a test vector shared with the app). The password never
  reaches the cluster.
- At its **first start on an empty database** the app creates the household and you as its admin from those
  three values. Its log says `admin pre-seed: created the household and its admin from the environment`.
- While those values are set, `/setup` and `/api/setup` answer **404** (and **403** through the tunnel as a
  second lock, `/apps.yaml` `setup_paths`). If the values were wrong, the app logs `admin pre-seed ignored: …`,
  serves 503 and still offers no setup.
- **Later starts change nothing** (`a household already exists; nothing changed`): the values are only read for an
  empty server.

### Change your password (after the first sign-in)

In the app: **Settings → Password** (current password, new one). It signs out your other devices. A restart does
not bring the old password back: the pre-seed never touches an existing household. Then update
`/operator/BUDGETEER_ADMIN_PASSWORD` in Infisical so your record is right. The derived hash in `/k8s/budgeteer` is
only used for an empty server (a restore onto a blank volume): to make it match, delete
`/k8s/budgeteer/ADMIN_PASSWORD_HASH` and run `make gen-secrets`.

Forgot the only admin password: `kubectl -n budgeteer exec deploy/budgeteer -- node scripts/reset-password.mjs "<name>" "<new password>"`
(signs that person out everywhere). Type it in your own terminal; it lands in your shell history, so clear that line.

## Amelie's account

1. **You:** sign in, **Settings → People → Add**: her name, a temporary password (10+ characters), role
   **member** (or admin if she should manage people and connections). Give her the password in person or by a
   message app, not in the same message as the address.
2. **She:** opens `https://budgeteer.<domain>`, signs in with her name and that password, then **Settings →
   Password** to choose her own.
3. Remove or disable her later: Settings → People (disabling signs her out at once).

## API tokens (for G.A.R.T.H.)

Budgeteer `061ae9a` adds a small JSON API at `/api/v1` for programs, with tokens only an admin can make. Full
reference: `docs/api.md` in the Budgeteer repo. In short: **read** tokens see the summary, transactions, budget,
categories, bills, review, alerts, accounts, source status and receipt matching (never a source address or
credential); **write** tokens can also file a transaction under a category, mark a bill paid or unpaid, resolve a
review item and start a sync, and nothing else (no people, passwords, tokens, settings, connections, import,
export, delete or backups). Only `Authorization: Bearer` on `/api/v1` counts; the session cookie is refused there and
a token is refused everywhere else. 120 requests a minute and 10 syncs an hour per token; every request is logged.

**Make the two tokens** (you, signed in as the admin; nobody else can):

1. `https://budgeteer.<domain>` (or `http://budgeteer` on the tailnet) → **Settings → API tokens**.
2. Name `GARTH read`, **Can: Read**, Expires: your choice (a year is a good default) → **Make token** (no password is asked; a signed-in admin session is enough).
   The token (`bgt_…`) is shown **once**: copy it straight into your password manager, then **I have stored it, hide it**.
3. Again with name `GARTH write`, **Can: Read and write**.
4. Never paste a token into a chat, a task, an email or a URL. If one ever is, revoke it (step below) and make a new one.

**Where G.A.R.T.H. keeps them:** in HQ's sealed credential store (`docs/credentials.md` in the HQ repo), never in a
prompt, a task or the world object. The `budgeteer` tool in HQ is a later task; it will come with a setup script, like
`scripts/paperless-setup.sh`, that reads each token from your terminal (not from the chat) and stores it with the
Budgeteer host pinned (`budgeteer` on the tailnet), sending it only in the `Authorization` header. Until then the
tokens stay in your password manager only.

**Revoke or delete:** Settings → API tokens → **Revoke** (your password): it fails from the next request.
**Requests made with tokens** there shows the last 200 requests (time, token, method, path, status).
A token also dies when the admin who made it is disabled or loses admin.

Security notes: tokens are 32 random bytes; only a SHA-256 is stored; a token in the query string is refused;
bodies are JSON up to 4 KB with known fields only; errors are JSON without stack traces.

**The API is tailnet-only (since 2026-12-03, audit B-E2):** `/api/v1` on the public name answers **403** from
Traefik before Budgeteer sees the request (`deny_paths: [/api/v1]` in `/apps.yaml`, generated route
`public-budgeteer` in `k8s/apps/routes/routes.yaml`; case-insensitive, `//` tolerant). The tailnet name
`http://budgeteer` goes from the Tailscale proxy straight to the Service, not through Traefik, so programs
(G.A.R.T.H.) use `http://budgeteer/api/v1/...`. Check:
`curl -s -o /dev/null -w '%{http_code}' https://budgeteer.<domain>/api/v1/summary` → `403` (the app's own answer
without a token would be `401`), and `curl -s http://budgeteer/api/v1/summary` on the tailnet → `401` JSON.
The local branch `cf-budgeteer-api-block` (a Cloudflare WAF rule; needs *Zone WAF Edit* on the tofu token) is
**superseded** by this route and was never merged; a WAF rule would only add blocking at the edge as well.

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

- **Public with the app's own login only.** What the internet sees without an account: the sign-in page and API,
  `/healthz` ("ok"), static assets; everything else redirects to sign-in or answers 401. Setup answers 404.
  Passwords: scrypt (N=2^14) with a per-password salt; sign-in throttled **per name** (8 failures → 5 min lock).
  There is no per-address limit and no second factor: use long, unique passwords (a password manager), and know
  that someone guessing at your name can lock you out for 5 minutes at a time (sign in over the tailnet then).
  Sessions: random 256-bit token, stored hashed, cookie `HttpOnly`, `SameSite=Lax`, `Secure` over https, 30 days.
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
- API tokens (Budgeteer `061ae9a`): see [API tokens](#api-tokens-for-garth).
- Fixed before deploy (Budgeteer commits `bac70bd`, `3bb658a`, `9233bea`, `0889a8b`): journal mode for NFS, daily
  consistent snapshots, owner-only files, a password change signs out your other sessions, a cap on the sign-in
  throttle table, image hardening, the cookie's `Secure` flag from the real scheme, the admin pre-seed (no setup
  window).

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

- **Close the public door, keep the tailnet:** remove the `budgeteer` entry from `/apps.yaml`, `make render`,
  `make cf-plan cf-apply`, commit and push: the Traefik route and the tunnel rule go; the DNS record has
  `prevent_destroy` (it then points at a tunnel that answers 404 for it; to delete it, see `tofu/cloudflare/main.tf`).
  Faster, in an emergency: Cloudflare dashboard → the zone → put an Access application or a WAF block rule on
  `budgeteer.<domain>`, then do the above.
- **Take it offline, keep data:** `flux suspend helmrelease budgeteer -n budgeteer && kubectl -n budgeteer scale deploy/budgeteer --replicas=0`.
  `flux resume helmrelease budgeteer -n budgeteer` brings it back.
- **Bad image:** `git revert` the pin commit and push.
- **Disconnect a source:** Integrations → the source → Disconnect (the sealed login is erased). Also revoke it at the
  other end (SimpleFIN Bridge connection, Paperless token, Google app password).
- **Remove entirely:** revert the commit that added it and push; Flux prunes the app, wall, alias, Secret and
  namespace. The PVC is `Retain`: the NAS folder `<k8s share>/budgeteer/budgeteer` and the B2 restic repository
  stay (delete by hand only if you are sure). The Infisical key can stay.
