# AdGuard Home: an additional DNS resolver with ad blocking

Added 2026-11-29 at the operator's request. **Nothing uses it yet**: no router, Firewalla or DHCP setting was
changed. It is one more resolver that you can point a device at, test, and later make the lab's default.
Real addresses are private (`make private-prepare`, then `.private/runtime/docs/addresses.md`); this page says
"the VIP" for the lab's k8s API address.

## What runs where

| Part | What | Where |
|---|---|---|
| App | `adguard/adguardhome` v1.0.0, image pinned by digest, 1 pod, non-root (uid/gid of the media apps), read-only root filesystem, only capability `NET_BIND_SERVICE` (the binary carries it as a file capability; with every capability dropped it will not start), limits 512 Mi / 1 CPU | `k8s/apps/adguard/` (namespace `adguard`) |
| Storage | 1 Gi PVC on the default `nfs-artnas` class: `conf/AdGuardHome.yaml`, `work/` (stats, query log, downloaded lists). NAS folder `k8s/adguard/adguard`. bbolt (stats DB) runs fine on this NFSv3 mount (tested) | PVC `adguard` |
| Config | Seeded from a ConfigMap on first start (no setup wizard); after that the file on the PVC is the truth and UI changes persist | `k8s/apps/adguard/AdGuardHome.yaml` |
| Login | user `admin`, a random password in Infisical `/operator/ADGUARD_PASSWORD`; the pod only gets `/k8s/adguard/USER` and the base64 bcrypt hash `PASSWORD_BCRYPT_B64` via ExternalSecret. The init container writes the hash into the config at every start (so a rotation applies on restart) | `k8s/secrets/adguard/` |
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
- Cache 16 MB with optimistic caching. Query log 7 days, statistics 30 days. DoH/DoT *to clients* is off.
- Rate limit **off**: every LAN client reaches the pod from the same node address (the Service SNATs), so a
  per-client limit would throttle the whole house. The resolver is not reachable from outside the lab.
- **The lab's own names keep working**: `k8s`, `artnas`, `pbs`, `host01`, `jellyfin`, `llm` + the lab domain are
  rewritten to their real addresses (from the cluster-vars), the rest of the lab domain and reverse lookups go to
  the lab gateway (the Firewalla). Public app names resolve normally through the upstreams (they are Cloudflare names).
- Egress wall: DNS to CoreDNS and the lab gateway, 443/853/53 to the internet only (never the lab LAN, pod and
  service networks, the tailnet or link-local; other private ranges such as the home network are not listed
  because the publication check bans such literals). Ingress: 5353 from anywhere (the LAN arrives as a node
  address), the web port only from the Tailscale proxy pod of this Service.

## Verified 2026-11-29

From a lab host on the same segment (the only path that does not cross the Firewalla), UDP **and** TCP: normal
names resolve; `doubleclick.net`, `ad.doubleclick.net`, `pagead2.googlesyndication.com` answer `0.0.0.0`; lab names
answer their real addresses; `cloudflare.com` returns the AD flag, `dnssec-failed.org` SERVFAIL. Also from a pod
via `adguard-dns:53`. Web UI answers on the tailnet, login works (401 without it). Policy proven both ways: a
foreign pod reaches 5353 but not 3000; from the AdGuard pod 1.1.1.1:443 and 9.9.9.9:853 open, NAS, Proxmox,
API server and 8.8.8.8:80 closed. Pod ~70 MB / limit 512 MB, 0 restarts, upstream replies ~20 ms. Flux all
Ready; the arr apps, Paperless and Prometheus targets unaffected.

## Limits (be honest)

- **Who can reach it.** Lab-LAN devices (same segment as the VIP) and tailnet devices that accept the lab
  routes. Devices on the **home (Xfinity) side cannot** reach the lab address
  directly (NAT: that is the Firewalla's design). They use the [home-side door](#home-side-access-2026-11-29) instead.
- **The Firewalla rewrites port 53.** Its DNS handling DNATs every port-53 packet that *crosses* it (lab LAN
  and VPN sources) to itself. So a query from the workstation over the WireGuard VPN, or any routed query,
  never reaches AdGuard (it looks like AdGuard "does not block"). Same-segment lab devices are not affected,
  because their packets do not cross the Firewalla. See [Firewalla](#firewalla).
- **Per-device statistics do not work**: AdGuard sees the node address for every client. To get real client
  addresses it would need a DaemonSet with `externalTrafficPolicy: Local` and per-node state (a later option).
- **A single pod.** A restart or node loss is a few seconds to a minute of no DNS *for devices that use only
  this resolver*. Give devices a second resolver only if you accept that blocking is then not guaranteed
  (clients use both). Rollouts are `Recreate` (brief gap).
- The three lists are third-party; an update can block something you need: see "Allow a domain".

## Operator steps (the new kinds only)

1. **Open the UI** (any device on your tailnet): `http://adguard`. User `admin`; password: Infisical, project
   *main*, environment *prod*, folder `/operator`, key `ADGUARD_PASSWORD` (copy it to your password manager).
2. **Test one device first.** Pick a device on the lab LAN (or a tailnet device that accepts the lab routes) and set
   its DNS **manually** to the VIP (Wi-Fi/Ethernet settings → DNS → manual, remove the others). Check
   `nslookup doubleclick.net <VIP>` returns `0.0.0.0` and lab names resolve. Then browse normally for a day.
   Do not test from the workstation over the WireGuard VPN (see Limits).
3. **See what is blocked:** UI → *Query Log* → filter *Blocked*, or the *Dashboard* (top blocked domains).
4. **Allow a domain:** *Query Log* → the blocked row → **Unblock**. Or *Filters → Custom filtering rules*, add
   `@@||example.com^`. It lives on the PVC.
5. **Make it the default (only when step 2 is happy):** see the next section. Do it for the lab network first.
6. **Rotate the password:** in Infisical delete `/operator/ADGUARD_PASSWORD` **and** `/k8s/adguard/PASSWORD_BCRYPT_B64`
   (the hash is derived from the password), run `make gen-secrets`, force a sync
   (`kubectl -n adguard annotate externalsecret adguard force-sync=$(date +%s) --overwrite`), then
   `kubectl -n adguard rollout restart deploy/adguard`. The init container writes the new hash at start.

### Pointing the network at it

Generic: in the DHCP settings of the router that serves the devices, set the DNS server to the VIP and
renew leases. Only networks that can reach the VIP can use it (see Limits).

#### Home-side access (2026-11-29)

The home devices sit on the Xfinity network, the Firewalla's WAN side. They never see the lab address, so the
Firewalla gets **one door**: its own home-side (WAN) address, port 53, UDP and TCP, is forwarded to AdGuard.
Home devices use **the Firewalla's WAN address as their DNS server** (private values:
`~/.local/share/hq-private/firewalla-backup-2026-11-29/README-adguard-home-dns.md`).

- **What exists:** six iptables rules on the Firewalla (comment `adguard-home-dns`): a DNAT and two ACCEPTs per
  protocol, restricted to the home subnet as source, the WAN address:53 as destination and the AdGuard address:53 as
  target. Script `~/.firewalla/config/post_main.d/adguard-home-dns.sh` (idempotent; `off` removes the rules),
  re-run every minute from a cron fragment and at start, so a Firewalla reload cannot silently drop it. No Firewalla
  policy (rule id) was created or changed; the app's inbound block and the lab-to-home block still apply to everything else.
- **Proven from the home side** (the admin PC's home NICs, not the VPN): `example.com` resolves over UDP and TCP,
  `doubleclick.net` answers `0.0.0.0`; ports 6443, 22, 80 and 445 on the AdGuard address and on a node stay closed from
  the home side (checked with a temporary host route via the Firewalla, removed again); household internet and the
  policy list unchanged (diffed against the backup).
- **Why not the Firewalla's own port-forward:** it only accepts targets it knows by MAC; the AdGuard address is a
  floating VIP, so it pruned the rule within a minute (tried and removed). **Why not "Firewalla upstream = AdGuard":**
  the home devices do not use the Firewalla's resolver (it only serves the lab network and VPN), so it would not
  reach them. **Why not a relay box:** one more thing to run; the Firewalla already sits on both sides.
- **Cost:** AdGuard sees the Firewalla/node address for every client (no per-device stats, as before). The door is
  open to every device on the home subnet (DNS only). Xfinity gateways cannot hand out a custom DNS, so the
  switch is **per device** (or later, a DHCP server you control), not household-wide.
- **If the lab is down:** a device with only this DNS has no name resolution. So **always give a second DNS**:
  the Xfinity gateway address (the usual `.1`) or `1.1.1.1`. Blocking is then best-effort (the OS may use either).
  Test per device first; do not remove the second one.
- **Undo (about 10 seconds):** on the Firewalla `bash ~/.firewalla/config/post_main.d/adguard-home-dns.sh off`, then
  delete that script and `~/.firewalla/config/crontab/adguard-home-dns`, and remove its line from `crontab -e`.
  Devices: set DNS back to automatic. Tested: `off` removes all six rules in under a second; `on` restores them.
- **Security note:** this is not a port forward from the internet: the Xfinity gateway has no port forwards, and
  the rules match only home-subnet sources arriving on the WAN port.

#### Firewalla

Only the home-side door above was added; nothing else was changed on it. Facts verified read-only: it is the lab's gateway and DHCP, and its DNS handling
DNATs port 53 from its networks to itself. Two ways, pick one:

- **Per device (safest, reversible in seconds):** step 2 above on lab-LAN devices.
- **For the lab network:** in the Firewalla app set the lab network's DNS to the VIP (look in the network's
  settings for the DNS / custom DNS option). Clients then get it by DHCP, and the Firewalla's own
  redirected queries can be forwarded there too. Undo: put the previous value back. If a device must keep
  its own DNS, use the device's own DNS Booster/DNS setting in the app.
- The Firewalla's own *Ad Block* / *Family Protect* keep working in front of or beside AdGuard; do not stack
  expectations: whichever resolves first decides.

### DNS that bypasses it

Anything that does not use the DHCP-supplied DNS ignores AdGuard: **Android "Private DNS"** (set to
*Off* or *Automatic*), **iOS** profiles/apps with their own DNS and **iCloud Private Relay**, and browsers with
**DNS over HTTPS** (Chrome/Edge "Secure DNS", Firefox "DNS over HTTPS": set to off or to the OS resolver).
Smart TVs and some IoT hard-code 8.8.8.8; only a firewall redirect (the Firewalla's DNS handling) catches that.

## Roll back and undo

- **Stop using it:** put the DNS setting back (router/Firewalla/device). Nothing else in the lab depends on it.
- **Pause blocking only:** UI → Dashboard → *Disable protection*.
- **Stop the pod, keep everything:** `flux suspend kustomization apps` then `kubectl -n adguard scale deploy/adguard --replicas=0`
  (resume: `scale --replicas=1` and `flux resume kustomization apps`).
- **Reset the config to the seed:** scale the Deployment to 0, delete `AdGuardHome.yaml` in the NAS folder
  `k8s/adguard/adguard/conf` by hand (it only holds this config; leave `work/`), scale back to 1: the init
  container seeds a fresh one. Statistics and the query log are in `work/` and survive.
- **Delete the app:** remove `k8s/apps/adguard/`, its line in `k8s/apps/artzima/kustomization.yaml`,
  `k8s/secrets/adguard/` and its line in `k8s/secrets/kustomization.yaml`, the `adguard` namespace in
  `k8s/infrastructure/namespaces/namespaces.yaml`, and the manifest entries (`/k8s/adguard`,
  `ADGUARD_PASSWORD`); push. Flux prunes it all. The PVC is `Retain`: the NAS folder `k8s/adguard` stays until
  you delete it by hand. Optionally delete the three Infisical keys.
