# AdGuard Home: ad-blocking DNS for the lab and the home network

Added 2026-11-29, removed 2026-12-01 (morning), **brought back 2026-12-01 (evening)** after the home network
changed: an ASUS router now runs the home network, so its DNS setting can point every home device at AdGuard
(the Xfinity gateway, now in bridge mode, could not). The lab itself does **not** depend on AdGuard: the Firewalla
keeps its own upstream DNS (Quad9 and Cloudflare) and the lab's DHCP still hands out the Firewalla.

Real addresses are private. This public copy uses documentation addresses: `192.0.2.x` is the lab, `198.51.100.x`
is the home network. Run `make private-prepare` and read `.private/runtime/docs/adguard.md` for the real values
(the same text with real addresses): there `198.51.100.112` becomes the Firewalla's home-side address and
`192.0.2.110` the lab's k8s API VIP.

## How it fits together (2026-12-01)

```
home devices --DHCP DNS--> ASUS router (198.51.100.1)
                            WAN DNS 1: 198.51.100.112  = Firewalla WAN port  --(door: DNAT udp/tcp 53 only)--> AdGuard 192.0.2.110:53 (lab)
                            WAN DNS 2: 94.140.14.14    = AdGuard DNS (public), used when the lab does not answer
lab devices  --DHCP DNS--> Firewalla 192.0.2.1 --> 9.9.9.9 / 1.1.1.1 (unchanged; never AdGuard)
```

- **Fails open.** If the lab, the cluster or the Firewalla is down, the ASUS uses DNS server 2 (AdGuard's public
  resolver, which also blocks ads). Home internet keeps working; only the lab's own filter lists and query log are
  skipped. Which of the two the ASUS asks first is the ASUS's business; both block ads.
- **The door** on the Firewalla is six iptables rules: DNS (UDP and TCP 53) arriving on its WAN port from the home
  subnet and addressed to its WAN address is forwarded to AdGuard, nothing else. Details in
  [the door](#the-firewalla-door-home-side-access).

## What runs where

| Part | What | Where |
|---|---|---|
| App | `adguard/adguardhome` v1.0.0, pinned as tag + digest (Renovate proposes stable releases only), 1 pod, non-root (uid/gid of the media apps), read-only root filesystem, only capability `NET_BIND_SERVICE` (the binary carries it as a file capability; with every capability dropped it will not start), limits 512 Mi / 1 CPU | `k8s/apps/adguard/` (namespace `adguard`) |
| Storage | **No NAS, no PVC** (since 2026-12-02, [why](#storage-no-nas-since-2026-12-02)): an `emptyDir` (256 Mi) on the node holds `conf/AdGuardHome.yaml` and `work/` (stats, query log, downloaded lists). Volatile: a new pod starts empty | `emptyDir` `data` |
| Config | Written from git (a ConfigMap) by the init container at **every pod start** (no setup wizard). Git is the truth: UI changes last only until the pod is replaced | `k8s/apps/adguard/AdGuardHome.yaml` |
| Login | user `admin`, a random password in Infisical `/operator/ADGUARD_PASSWORD`; the pod only gets `/k8s/adguard/USER` and the base64 bcrypt hash `PASSWORD_BCRYPT_B64` via ExternalSecret (Infisical cloud, not the NAS). The init container writes the hash into the config at every start (so a rotation applies on restart) | `k8s/secrets/adguard/` |
| DNS on the LAN | Service `adguard-dns`, UDP+TCP **53 on the VIP** (`externalIPs`, like `tripwire` and `nas-alert-relay`). Also `adguard-dns.adguard:53` in the cluster | `k8s/apps/adguard/adguard.yaml` |
| Web UI | tailnet only: `http://adguard` (MagicDNS, Tailscale operator Service annotation, like Sonarr/Paperless). No Traefik route, no tunnel, not in `/apps.yaml` | same file |
| Wall | NetworkPolicy, **enforced** ([tripwire](tripwire.md#the-egress-wall)) | same file |

**Why the VIP and not "a free pool IP".** The cluster has no LoadBalancer provider (no MetalLB or kube-vip); a
new address on the LAN would not be announced by anything. The k8s API VIP is already announced by Talos and
the repo already serves LAN-only things on it (other ports). Port 53 was free on it. Cost: DNS shares the
API VIP, and moves with it if the node holding it dies (seconds). No other address was used.

## Settings that were chosen

- Upstreams, load-balanced: Quad9 and Cloudflare over **DoH**, and over **DoT**. Bootstrap (to find those
  hosts): 9.9.9.9, 149.112.112.112, 1.1.1.1, 1.0.0.1. Plain fallback: 9.9.9.9, 1.1.1.1. **DNSSEC** on (validated
  names answer with the AD flag; a bad signature returns SERVFAIL).
- Lists: AdGuard DNS filter, AdAway, OISD small (about 266 000 rules; refreshed every 24 h from
  `adguardteam.github.io`).
- Cache 16 MB with optimistic caching. Query log and statistics **24 hours**, and only for the life of the pod
  (node-local `emptyDir`). DoH/DoT *to clients* is off.
- Rate limit **off**: every LAN client reaches the pod from the same node address (the Service SNATs), so a
  per-client limit would throttle the whole house. The resolver is not reachable from outside the lab.
- **The lab's own names keep working**: `k8s`, `artnas`, `pbs`, `host01`, `jellyfin`, `llm` + the lab domain are
  rewritten to their real addresses (from the cluster-vars), the rest of the lab domain and reverse lookups go to
  the lab gateway (the Firewalla). Public app names resolve normally through the upstreams (they are Cloudflare names).
- Egress wall: DNS to CoreDNS and the lab gateway, 443/853/53 to the internet only (never the lab LAN, pod and
  service networks, the tailnet or link-local; other private ranges such as the home network are not listed
  because the publication check bans such literals). Ingress: 5353 from anywhere (the LAN arrives as a node
  address), the web port only from the Tailscale proxy pod of this Service.

## Verified

**2026-11-29** (first build): from a lab host on the same segment, UDP and TCP, normal names resolve, ad names
answer `0.0.0.0`, lab names their real addresses, DNSSEC works; the policy was proven both ways.

**2026-12-01** (back): the PVC re-attached the same NAS folder (`k8s/adguard/adguard`), so the config, upstreams,
filter lists and the admin hash from 11-29 are the ones running (init log: "kept the existing config"). Image
digest unchanged (v1.0.0 is still the newest stable release). Infisical: `/operator/ADGUARD_PASSWORD` and
`/k8s/adguard/USER`, `PASSWORD_BCRYPT_B64` all present, and the stored hash matches the password (checked
without printing either). Tests:

- From host01 (lab segment) to `192.0.2.110`, UDP and TCP: `example.com` resolves; `doubleclick.net` and
  `pagead2.googlesyndication.com` answer `0.0.0.0`; `cloudflare.com` has the AD flag, `dnssec-failed.org` SERVFAIL.
- From the workstation on the **home** network to the door `198.51.100.112`, UDP and TCP: `example.com` resolves,
  `doubleclick.net` answers `0.0.0.0`.
- Nothing else is reachable from the home side: on the Firewalla WAN address, ports 22, 80, 443, 445, 3000, 5353,
  6443 and 8080 time out; with a temporary host route via the Firewalla (removed afterwards), the AdGuard address
  on 22, 80, 443, 445, 3000, 6443, 8080 and 50000, a node on 22, 8006 and 50000, and even port 53 sent **straight**
  to `192.0.2.110` all time out. Only DNS sent to the WAN address passes.
- The door survives on its own: rules removed by hand were back within 75 s (cron). The full Firewalla ruleset
  differs from the backup taken just before by exactly the six tagged rules.

**2026-12-02** (moved off the NAS, commit 0201a54): pod `Running 1/1` with volumes `data` (emptyDir), `seed`, `tmp`;
`grep -c nfs` on the pod spec and on `/proc/mounts` inside the container both `0`; no PVC in the namespace; the
old PV is `Released` / `Retain` (NAS folder untouched). Init log "seeded the config from git"; the admin user and
hash in the running config match the ExternalSecret (same login as before). DNS listened 0.1 s after the start,
the three lists (269 426 rules) were loaded 6 s later. From the workstation through the door, UDP and TCP:
`example.com` resolves, `doubleclick.net` and `pagead2.googlesyndication.com` answer `0.0.0.0`, `k8s.<lab domain>`
the VIP, `cloudflare.com` has the AD flag, `dnssec-failed.org` SERVFAIL. **Gap during the rollout** (dig every
second on the door, 1 s timeout): one lost query, about 3 s between the last answer of the old pod and the first
of the new one; for the first 6 s the new pod answered but did not block yet (lists still loading). The same loop
also lost a single query about once a minute before and after the rollout (background, not the change).

## Limits (be honest)

- **The Firewalla rewrites routed port 53.** Its DNS handling DNATs every port-53 packet from the lab LAN and VPN
  that *crosses* it to itself. So from the workstation over the WireGuard VPN, `dig @192.0.2.110` is answered by
  the Firewalla, not AdGuard (ads not blocked). Test from the home side (the door) or from a lab host.
- **No per-device statistics**: AdGuard sees a node address for every client (the Service SNATs); with the
  ASUS in between, home queries all look like one client anyway.
- **A single pod.** A node loss is seconds to a minute without the lab resolver; the ASUS then uses
  DNS server 2 (fail-open), so the house does not notice. A rollout (image bump, config change) starts the new
  pod first and stops the old one only when the new one is Ready (`maxUnavailable: 0`, 5 s `preStop`); measured:
  one lost query, and about 6 s without blocking while the new pod downloads its lists.
- **Volatile history.** Stats, the query log, UI logins and UI-made changes are lost when the pod is replaced
  (on purpose, see [storage](#storage-no-nas-since-2026-12-02)).
- The three lists are third-party; an update can block something you need: see "Allow a domain".
- **The ASUS's own DNS features win over this.** If *DNS Director* (Parental controls / AiProtection) forces a
  DNS on clients, devices under it never reach AdGuard. Turn DNS Director off (or set it to "Router") for devices
  that should use the lab.

## Storage: no NAS (since 2026-12-02)

DNS for the whole house must keep working when the NAS is off (disk swap, NAS reboot, NFS hang). With the old
NFS PVC, a NAS outage froze AdGuard on NFS I/O while it still held port 53, so every home query waited for the
ASUS's DNS 1 timeout before trying DNS 2: the house felt broken. Now the pod has **no NFS volume at all**:

- `data` is an `emptyDir` on the node's own disk. The init container writes `conf/AdGuardHome.yaml` from git
  (ConfigMap `adguard-seed` + the admin hash from the ExternalSecret) at every pod start; AdGuard downloads the
  three lists in the background (about 266 000 rules, seconds). DNS answers right away from the upstreams; the
  bootstrap resolvers are plain IP addresses, so nothing waits on a name lookup or a download.
- Nothing else in the pod's path touches the NAS: the image comes from Docker Hub (no registry mirror), the
  secret from Infisical cloud through ESO (an outage there leaves the existing Secret in place), the ConfigMap
  from Flux (git).
- **Volatile (accepted):** statistics and query log (24 h retention, lost with the pod), UI sessions (log in
  again), anything changed in the UI (put lasting changes in `AdGuardHome.yaml`).
- **Old data:** the NAS folder `/volume1/Artzima/k8s/adguard/adguard` (11-29 to 12-02 config, stats, 7-day query
  log) stays untouched as a backup. The PV was `Retain`; deleting the PVC did not touch the folder.
- **Check it** (must print `0` and nothing): `kubectl -n adguard get pod -l app=adguard -o jsonpath='{.items[*].spec.volumes}' | grep -c nfs`;
  `kubectl -n adguard get pvc`.
- **Revert to the NAS-backed version (one command, then push):**
  `git revert $(git log -1 --format=%h --grep='^adguard: run without the NAS')` and `git push`. Flux recreates PVC
  `adguard` on `nfs-artnas`; the class's `subDir` is `<namespace>/<pvc name>`, so it re-attaches the **same** NAS
  folder with its old config and history (as it did on 2026-12-01). The NAS must be up for that pod to start.

## Operator steps

### 1. The ASUS: point the home network at AdGuard (yours, about 2 minutes)

In the ASUS web UI (`http://198.51.100.1` on the home network, or the ASUS Router app):

1. Left menu, **Advanced Settings**, then **WAN**, tab **Internet Connection**.
2. Section **WAN DNS Setting**: **Connect to DNS Server automatically** = **No**.
3. The DNS list at the bottom, **Manual setting** (the "Assign" / "DNS Server" list, depending on firmware):
   - **DNS Server1** = `198.51.100.112` (the Firewalla's home-side address; real value in the private copy)
   - **DNS Server2** = `94.140.14.14` (AdGuard DNS, public: the fail-open fallback)
   - leave DNS-over-TLS / DNSPrivacy **off** (with it on, the ASUS would bypass both plain servers).
4. **Apply** at the bottom. The ASUS hands itself out as DNS to its clients and forwards to these two.
4a. **DNS Director** (Advanced Settings → **LAN** → tab **DNS Director**; on some firmware under Parental Controls):
   if **Global Redirection** is set to AdGuard (or any public resolver), clients are forced there and never reach
   the lab. Set it to **Router** (clients use the ASUS, which uses the two servers above) or **No Redirection**,
   Apply. Per-device exceptions (the Firewalla) can stay. (Menu names from ASUS's docs; not seen by the agent.)
5. Check on any home device (after reconnecting Wi-Fi, or `ipconfig /flushdns` on Windows):
   `nslookup doubleclick.net` answers `0.0.0.0`, and the AdGuard *Query Log* (step 2) shows the queries.

**Undo:** the same page, **Connect to DNS Server automatically** = **Yes** (or put back the AdGuard public
servers it had: `94.140.14.14` and `94.140.15.15`), Apply.

### 2. The AdGuard web UI

1. **Open it** (any device on your tailnet): `http://adguard`. User `admin`; password: Infisical, project *main*,
   environment *prod*, folder `/operator`, key `ADGUARD_PASSWORD` (copy it to your password manager).
2. **See what is blocked:** *Query Log* → filter *Blocked*, or the *Dashboard* (top blocked domains).
3. **Allow a domain:** *Query Log* → the blocked row → **Unblock** works at once, but **only until the pod is
   replaced** (restart, node move, image bump). To keep it, add the rule to `user_rules:` in
   `k8s/apps/adguard/AdGuardHome.yaml` (for example `- "@@||example.com^"`) and push.
4. **Rotate the password:** in Infisical delete `/operator/ADGUARD_PASSWORD` **and** `/k8s/adguard/PASSWORD_BCRYPT_B64`
   (the hash is derived from the password), run `make gen-secrets`, force a sync
   (`kubectl -n adguard annotate externalsecret adguard force-sync=$(date +%s) --overwrite`), then
   `kubectl -n adguard rollout restart deploy/adguard`. The init container writes the new hash at start.

## The Firewalla door (home-side access)

The home devices sit on the ASUS network, the Firewalla's WAN side. They never see the lab address, so the
Firewalla has **one door**: its own home-side (WAN) address, port 53, UDP and TCP, is forwarded to AdGuard.

- **What exists on the box** (`ssh pi@<Firewalla VPN address>` through the WireGuard tunnel):
  - `~/.firewalla/config/post_main.d/adguard-home-dns.sh`: idempotent; `on` (default) inserts six rules with the
    comment `adguard-home-dns` at the top of the base `nat PREROUTING` and `filter FORWARD` chains, before the
    Firewalla's own chains: a DNAT (home subnet → WAN address:53 → AdGuard:53) and two ACCEPTs (the forward, only
    for flows that were DNATed from the WAN address, `--ctorigdst`; and the replies, `ESTABLISHED`) per protocol.
    `off` deletes every rule carrying the tag (by rule number), in under a second.
  - `~/.firewalla/config/crontab/adguard-home-dns` and the same two lines in pi's crontab: every minute, and at
    boot (after 90 s), so a Firewalla reload or restart cannot silently drop the door.
  - Private copies: `~/.local/share/hq-private/firewalla-backup-2026-12-01/` (the script, a README with the
    real values, and the iptables backups before/after).
- **Not changed:** no Firewalla policy (rule id), no port forward, no mode or network setting, and the Firewalla's
  own upstream DNS (Quad9/Cloudflare). The lab never uses AdGuard through the door.
- **Why not the Firewalla's own port-forward:** it only accepts targets it knows by MAC; the AdGuard address is a
  floating VIP, so it pruned the rule within a minute (tried 2026-11-29). **Why not "Firewalla upstream = AdGuard":**
  the home devices do not use the Firewalla's resolver, and the lab must not depend on AdGuard.
- **Cost:** the door is open to every device on the home subnet (DNS only). It is not reachable from the
  internet: the rules match only home-subnet sources arriving on the WAN port, and the ASUS has no port forward.
- **If the WAN address changes** (the ASUS reservation is lost), the door stops matching and the ASUS falls back to
  DNS server 2. Fix: restore the reservation, or change `WAN_IP` in the script (private copy too) and the ASUS DNS 1.
- **Undo (about 10 seconds):** on the Firewalla `bash ~/.firewalla/config/post_main.d/adguard-home-dns.sh off`, then
  `rm ~/.firewalla/config/post_main.d/adguard-home-dns.sh ~/.firewalla/config/crontab/adguard-home-dns` and
  `crontab -l | grep -v adguard-home-dns | crontab -`. Do the ASUS undo first, or the house briefly uses DNS 2 only.

## Switching the DNS server later (for example Technitium)

The house and the Firewalla never point at "AdGuard": they point at a **generic DNS address**, the lab's k8s API VIP
on port 53 (`192.0.2.110:53`). Whatever answers there is the home DNS. So a swap only touches the cluster.

- **What stays:** the Firewalla door (it forwards to `192.0.2.110:53`, nothing AdGuard-specific; the script and
  rule tag are still named `adguard-home-dns`, just a name), the ASUS DNS entries (Server1 = the Firewalla's
  home-side address, Server2 = a public fallback), and the lab's own DNS (Firewalla → Quad9/Cloudflare).
- **What moves:** the app behind the address: its folder `k8s/apps/<new>/` (Deployment, PVC, NetworkPolicy, tailnet
  UI Service), its `externalIPs` Service on the VIP port 53 UDP+TCP (same shape as `adguard-dns`), its namespace
  and its secrets (`k8s/secrets/<new>/`, manifest keys, `/operator` login).
- **Order (no gap for the house, which falls back to DNS 2 anyway):**
  1. Deploy the new server with its Service on a **test port** of the VIP (or no externalIP) and test it from a lab host.
  2. In one commit: remove AdGuard's `adguard-dns` Service (or the whole app, see "Delete the app" below) and move the
     new Service to port 53. Only one Service may own VIP:53.
  3. Its NetworkPolicy must admit DNS from anywhere (home queries arrive as a node address after the Service DNAT),
     and its egress needs the upstreams (443/853/53 to the internet), as AdGuard's does.
  4. Re-test from the home side: `dig @198.51.100.112 example.com` and a blocked name.
- **Optional rename** of the door (cosmetic): on the Firewalla run the script `off`, install it under a new name with
  a new `TAG`, update its crontab lines, run it `on`. Not needed for a swap.

### DNS that bypasses it

Anything that does not use the DHCP-supplied DNS ignores AdGuard: **Android "Private DNS"** (set to
*Off* or *Automatic*), **iOS** profiles/apps with their own DNS and **iCloud Private Relay**, and browsers with
**DNS over HTTPS** (Chrome/Edge "Secure DNS", Firefox "DNS over HTTPS": set to off or to the OS resolver).
Smart TVs and some IoT hard-code 8.8.8.8; on the home side only the ASUS's DNS Director (Global Redirection = Router)
catches that.

## Roll back and undo

- **Stop using it:** the ASUS undo ([step 1](#1-the-asus-point-the-home-network-at-adguard-yours-about-2-minutes)), then the
  [door undo](#the-firewalla-door-home-side-access). Nothing in the lab depends on it.
- **Pause blocking only:** UI → Dashboard → *Disable protection*.
- **Stop the pod, keep everything:** `flux suspend kustomization apps` then `kubectl -n adguard scale deploy/adguard --replicas=0`
  (resume: `scale --replicas=1` and `flux resume kustomization apps`).
- **Reset the config to git:** `kubectl -n adguard rollout restart deploy/adguard` (the new pod is seeded from
  git, the old one keeps answering until it is Ready; stats and query log start empty).
- **Go back to the NAS-backed version** (PVC on `nfs-artnas`): see [storage](#storage-no-nas-since-2026-12-02).
- **Delete the app:** remove `k8s/apps/adguard/`, its line in `k8s/apps/artzima/kustomization.yaml`,
  `k8s/secrets/adguard/` and its line in `k8s/secrets/kustomization.yaml`, the `adguard` namespace in
  `k8s/infrastructure/namespaces/namespaces.yaml`, and the manifest entries (`/k8s/adguard`,
  `ADGUARD_PASSWORD`); push. Flux prunes it all. The old NAS folder `k8s/adguard` (from before 2026-12-02) stays
  until you delete it by hand. Optionally delete the three Infisical keys.
