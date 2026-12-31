# Design decisions

## Talos Linux for Kubernetes

- **Immutable, API-only OS.** It has no SSH, no package drift, and nothing to patch by hand. The
  whole node is its machine config, generated and applied by OpenTofu
  (`siderolabs/talos` provider). Rebuilding a node is cheap: destroy the VM, apply, done.
- **Small footprint** on mini PCs, compared with a full distro plus k3s or kubeadm.
- **Built-in HA endpoint.** The `Layer2VIPConfig` VIP fronts the API without
  keepalived or HAProxy. All 3 nodes are control plane + worker, which is the right shape for
  3 boxes.
- **Image Factory** bakes in the extensions we need (qemu-guest-agent,
  nfs-utils for the NFS CSI driver). The `nocloud` image takes its static IP from the Proxmox
  cloud-init drive, so a fresh VM is reachable at its final address in maintenance mode, and
  OpenTofu can push the config without DHCP guessing.
- **Trade-off:** you debug with `talosctl`, not a shell.

## Flux for GitOps

- Everything in `k8s/` is declarative and reconciled from git. Drift is
  corrected, and a rebuilt cluster converges by itself after bootstrap.
- **Secrets from Infisical via External Secrets Operator**, not from git: the repo is
  public and holds no secret material (see [below](#secrets-infisical--external-secrets-not-sops)).
  Flux orders it: `namespaces → external-secrets → secrets → controllers`.
- `postBuild.substituteFrom` lets k8s manifests use inventory-derived values
  (`cluster-vars.yaml`) without hard-coding addresses.
- Ordering with `dependsOn` (namespaces → secrets → controllers → configs → apps)
  avoids CRD races.
- **Not Argo CD:** Flux is lighter, has no UI to secure or expose, and its HelmRelease +
  dependsOn model fits a single-operator lab.

## QDevice on the PBS ZimaBoard

- The cluster has **4 PVE nodes**, an even number. Losing 2 nodes, or a 2/2 split, loses quorum and
  freezes HA and config changes.
- `corosync-qnetd` on pbs adds a **5th vote** for an odd total. pbs is
  outside the cluster, always on, and cheap. QNetd is a tiny daemon and does not need
  low latency.
- **Why not a 5th PVE node:** the ZimaBoard is too small to be a useful hypervisor and
  already has a job.
- Caveat: with an even node count, Proxmox recommends the default `ffsplit`
  algorithm (the default). Re-run `pvecm qdevice setup` after adding or removing nodes.

## GPU workloads stay outside Kubernetes

- **Jellyfin in an LXC on host01:** a GPU-enabled host provides hardware acceleration in the reference design.
  Inside k8s it would mean the NVIDIA device plugin, Talos NVIDIA extensions and
  driver/kernel lockstep, all for a workload pinned to one machine anyway. An LXC
  shares the host driver directly (`devN:` lines). That is simple, and NVENC works.
- It is backed up by vzdump to PBS like any other guest.
- **Home Assistant is not part of the lab** (removed 2026-11-23, [below](#home-assistant-leaves-the-lab-2026-11-23)).

## One reverse proxy behind one Cloudflare Tunnel

- **No open ports.** `cloudflared` only makes *outbound* connections to
  Cloudflare. Neither the Firewalla nor the Xfinity gateway has port forwards, and there is no public IP or DynDNS to
  keep in sync. CGNAT or an IP change doesn't matter.
- **One way in, one place to look.** The tunnel has exactly one origin,
  `http://traefik.traefik.svc.cluster.local:80`. Every hostname, in-cluster or not, is a
  Traefik route. Jellyfin stays outside k8s (see above) but is published
  through the same Traefik via a selector-less Service + EndpointSlice. Logging,
  metrics and routing rules are therefore uniform, and there is no second proxy on host01.
- **TLS at the edge.** Cloudflare terminates HTTPS with its certificate for `<app>.<domain>`.
  The tunnel to cloudflared is encrypted, and cloudflared → Traefik is plain HTTP on the
  pod network. Traefik does **not** redirect to HTTPS, which would loop. It trusts
  `X-Forwarded-*` only from the pod CIDR. cert-manager's internal CA stays available for
  anything that needs in-cluster TLS.
- **Cloudflare Access** can be put in front of admin-ish apps (e.g. Grafana) with no app changes, managed per app in `tofu/cloudflare` (`access_apps`).
- **Tailscale for admin, the tunnel for apps.** Proxmox UIs, SSH, `talosctl`, `kubectl` and
  PBS are never published through the tunnel. They are reached over the tailnet: hosts run
  Tailscale with `--ssh`, and two subnet routers give HA access to `lab_subnet`.
  The internet-facing surface is limited to the app list in `/apps.yaml`.
- **The tunnel is code** (`tofu/cloudflare`, official `cloudflare/cloudflare` v5
  provider): the tunnel, its ingress rules, the DNS records and Access are reviewed, diffable
  and reproducible from its configuration. The tunnel is remotely managed
  (`config_src = "cloudflare"`), so the k8s side is only a token, which `make cf-apply`
  writes into Infisical and ESO syncs into the cluster, and 2 replicas for HA.
- **One list, `/apps.yaml`.** It generates the Traefik IngressRoutes (`make render`) and feeds the
  tunnel rules, DNS and Access. Adding an app is one edit. Charts' own ingresses are
  disabled, and `make lint` fails on any other Ingress/IngressRoute, on a route or app
  mismatch, or on a route whose backend Service or port doesn't exist in the rendered charts.
  `tofu test` (mocked, offline) asserts one rule and one record per app, plus the catch-all.
- **Traefik is ClusterIP-only** by default, so nothing on the LAN can bypass Cloudflare
  (and Access). Exposing it to the LAN (a LoadBalancer via MetalLB/Cilium L2, or
  hostPorts) is an optional shortcut for local speed and offline use. The trade-off is a second,
  unauthenticated path to every app from any LAN device. If you enable it, use a
  separate entrypoint with an IP allowlist middleware.
- **Trade-offs:** traffic hairpins through Cloudflare even from home. Large Jellyfin
  streams go through Cloudflare, so check their terms for video before relying on it.
  Tailscale or the LAN option is the fallback. Cloudflare sees the plaintext at the edge.

## Public first-run pages (2026-11-24)

Jellyfin, Wizarr and Seerr each have a first-run wizard that makes **whoever completes it first**
the admin. All three are public through the tunnel, so on a fresh build or rebuild that page is
open to the internet from the moment the route works until its setup automation has run
(Jellyfin: `make jellyfin`; Wizarr: the `wizarr-setup` Job; Seerr: the `media-wiring` Job). This
was not theoretical: on 2026-11-24 an unknown client reached Jellyfin's open wizard.

- **The automation never needs the public host.** `make jellyfin` talks to `localhost:8096` in the
  LXC; the Wizarr and Seerr Jobs use the in-cluster Services. So the first-run paths can be closed
  to the internet for good without hurting the setup.
- **Rule: `setup_paths` in `/apps.yaml`.** `make render` adds a priority route per app:
  `Host && PathRegexp(setup prefixes) && (HeaderRegexp(Cf-Connecting-Ip) || HeaderRegexp(Cf-Ray))`
  → a Traefik `ipAllowList` that matches nobody → **403**. Blocked from the internet:

  | App | Prefixes | Why |
  |---|---|---|
  | Jellyfin | `/Startup` | the whole wizard API (`StartupController`). The web wizard is a `#/wizard…` route, never sent to the server. |
  | Seerr | `/setup`, `/api/v1/settings/initialize`, `/api/v1/auth/plex` | the setup page, the "wizard done" call, and the Plex sign-in, which on a fresh Seerr makes **any** Plex account admin (we never use Plex). |
  | Wizarr | `/setup` | creates the admin; invites (`/j/<code>`) stay public. |

- **How "came through the tunnel" is decided.** Traefik is ClusterIP-only: its clients are
  cloudflared and other pods (LAN and tailnet reach the apps directly, not through Traefik), and
  cloudflared's source is an ordinary pod IP. What only tunnel traffic carries is Cloudflare's
  headers: the edge sets `Cf-Connecting-Ip` and `Cf-Ray` on every request it proxies and
  overwrites what a client sent, so an internet client can't remove them. The rule only ever
  **blocks** on a header; nothing is allowed because of one. A pod that sends the header (even
  empty) blocks itself, which is the safe direction.
- **Match details.** Prefixes are plain paths turned into `(?i)^/+seg/+seg…`: Jellyfin
  (ASP.NET) and Seerr (Express) route case-insensitively, `//Startup` reaches the same handler,
  and Traefik decodes unreserved `%XX` (`/%53tartup`) before matching. Prefix match, so it can
  over-block a path that merely starts the same way, never under-block.
- **Seerr's residual window.** The first admin can also come from `POST /api/v1/auth/jellyfin`,
  which is the normal login and can't be denied. On a Seerr that has no Jellyfin server yet it
  accepts a `hostname`, so until the `media-wiring` Job has set our Jellyfin server, a stranger
  could sign in against their own Jellyfin and become admin. Close it on a rebuild by applying the
  Cloudflare route (`make cf-apply`) after the first green `media-wiring`, or seed
  `jellyfin.ip` in `wiring/seed.py` before Seerr's first start (not done yet). After the wiring,
  Seerr refuses a `hostname` and Plex sign-in is disabled.

## The lab network: behind a Firewalla, no VLANs (2026-11-23)

- **Decision:** a Firewalla Purple SE in **Router mode** sits between the Xfinity gateway (WAN
  side, the home network) and the lab's own switch (LAN side). The whole lab **and the NAS** sit on
  their own subnet behind it (`lab_subnet`, gateway and first DNS = the Firewalla), untagged
  (`lab_vlan_id: null`). Every machine kept its host offset (`host_index`), so only
  `network.yml` changed.
- **Why no VLANs:** the lab already has its own physical switch (the unmanaged UGREEN 2.5G), and
  nothing else is plugged into it. Physical separation plus a router between the two networks gives
  the same result as a tagged VLAN: a separate broadcast domain, a separate subnet, and a firewall
  between the lab and the home devices. It needs no managed switch, no trunk ports and no tagged
  host bridges. The earlier VLAN plan needed both a managed switch and a lab router; the router
  alone is enough when the cabling already separates the two networks.
- **What the Firewalla gives:** the home network can't open connections into the lab (NAT; the
  Xfinity can't hold a static route to it anyway). The lab's outbound traffic can be watched and,
  later, restricted. Lab DHCP and DNS are under the operator's control, independent of the
  Xfinity, so a Pi-hole for the lab later is a single Firewalla DNS setting.
- **Cost:** home devices (phones, the TV) reach the NAS and lab services only over Tailscale, via
  the two subnet routers, which already exist for remote access ([manual steps §4a](manual-steps.md#4a-reaching-the-lab-from-the-home-network)).
  The NAS moved with the lab, so every home client that used it needs Tailscale. Public apps
  are unchanged: Cloudflare Tunnel and Tailscale only make outbound connections, so there are still no
  port forwards (now double NAT, which both handle).
- **When VLANs come back:** only if a managed switch is added and one cable has to carry several
  networks (for example IoT devices on the same switch). The Firewalla can then serve the VLANs;
  the repo already supports `lab_vlan_id` ([manual steps §5](manual-steps.md#5-later-vlans-only-with-a-managed-switch)).
- **Alternatives:** a lab VLAN on a TL-SG108E plus a separate router (more hardware, same
  result here); leaving the lab on the Xfinity LAN (no separation, no control over DHCP/DNS); a
  static route on the Xfinity (not possible).

> Update 2026-12-01: the "home network" side above is now an ASUS router with the Xfinity gateway in bridge
> mode, see [the home router swap](#the-home-router-swap-asus-and-a-bridged-xfinity-2026-12-01).

## Home Assistant leaves the lab (2026-11-23)

- **Decision (the operator):** Home Assistant is no longer part of this lab. The HAOS VM, its image
  staging (the Ansible `guest_images` role and the `import` storage content), its public route and
  `/apps.yaml` entry, its Traefik external Service, its off-site backups (the NAS folder and its
  VolSync/restic repository) and its Firewalla reservation are removed. Nothing else depended on it.
- **Consequence:** Jellyfin is the only app outside Kubernetes; every lab guest has a static
  address, so the Firewalla needs no DHCP reservations.
- **Not migrated:** no Home Assistant backup is saved before the wipe (the fresh-lab decision,
  [journal](JOURNAL.md)). If Home Assistant returns, it is a separate project.

## Infisical: two projects (2026-11-23)

- **Decision (the operator):** the secrets are split into two Infisical projects. The **main**
  project keeps the operator, Ansible and OpenTofu secrets (`/settings`, `/bare-metal`, `/ansible`,
  `/tofu`, `/operator`). A new **k8s** project holds only what the cluster reads (`/k8s/**`, plus
  `/k8s/settings/PUBLIC_DOMAIN`, a copy of `/settings/PUBLIC_DOMAIN`). The ESO identity has the
  built-in **Viewer** role on the k8s project and no access to the main project.
- **Why:** the first design gave ESO a custom project role limited to `/k8s/**` and
  `/settings/PUBLIC_DOMAIN`. Infisical's free plan refuses it (confirmed through the API:
  "Failed to create custom role due to plan RBAC restriction. Upgrade to Infisical Enterprise
  plan"; `make ids-apply` failed at that resource). The only built-in read-only role, Viewer, reads
  a whole project. In a single project that would expose the root credentials, the NAS restic
  password and the state passphrase to a compromised cluster. A second project draws the same line
  with a free feature: project membership.
- **How:** one rule (`projects:` in `secrets.manifest.yaml`: `/k8s/**` = k8s project) used by every
  tool (`scripts/infisical_projects.py`), checked by `make lint` for OpenTofu and Ansible. Writers
  of `/k8s` keys write into the k8s project (`gen-secrets`, `tofu/backblaze`, `tofu/cloudflare`,
  the Proxmox exporter token); the ClusterSecretStore names only the k8s project. A one-time,
  verified `make secrets-migrate-k8s` moved the secrets that already existed.
- **Costs:** a second project to create and to back up in the emergency kit, and one mirrored
  value (`PUBLIC_DOMAIN`) that `make secrets-check` keeps equal. Inside the k8s project there is no
  per-app isolation (Viewer reads all of it), the same as the custom role would have allowed.
- **Alternatives:** a paid plan for custom roles (cost, for one boundary); Viewer on a single project
  (exposes everything); the Infisical Kubernetes operator with per-namespace service tokens (more
  moving parts, a second sync path).

## Other choices

- **`pvecm` over SSH, not `community.proxmox.proxmox_cluster`:** the module's join
  needs the peer's root password over the API. Root here is SSH-key-only (the
  installer gets a random, discarded password hash). `pvecm add --use_ssh` is
  idempotent via `creates: /etc/pve/corosync.conf`.
- **LXC `devN:` and `mpN:` lines via Ansible:** Proxmox only lets `root@pam` set raw device
  passthrough and bind mounts, and API tokens (OpenTofu) can't. OpenTofu creates the containers and
  ignores `device_passthrough` and `mount_point`. `make lxc-devices` adds the lines from the
  inventory (`lxc_devices`, `lxc_mounts`).
- **Static IPs, DHCP pool outside them:** the router (now the Firewalla) is configured by
  hand, not by code. Static config keeps the lab independent of it. The Firewalla's DHCP pool
  (`lab_dhcp_pool`) sits outside every static address, which `make render` checks, so no
  reservations are needed (every guest has a static address).
- **Postgres via CNPG on NFS** is a compromise. NFS is the only shared storage. Backups
  are CSI volume snapshots on the same NAS. Add barman-cloud plus S3 for real off-box backups.
- **OpenTofu state** is local, gitignored, and **encrypted** (native state
  encryption, passphrase from Infisical), because it holds Talos secrets and the kubeconfig.

## Private app images on GHCR

- **The operator wants the images private.** `alexandria` and `skyjo` (both removed 2026-11-28)
  were personal apps, and the patched Seerr still is: their images should not be pullable by anyone else.
- **Private GHCR packages built by this (public) repo's Actions** are the cheapest way to get
  that with no new infrastructure:
  - The build runs in GitHub Actions (`images.yml`) with the job's own `GITHUB_TOKEN`
    (`packages: write`). There is no long-lived push credential anywhere, and the lab doesn't build anything.
  - The workflow's `GITHUB_TOKEN` gets `packages: write` only in the build job, only on
    `main`, and the workflow has no `pull_request` trigger, so forks can't publish.
  - The cluster pulls with a **classic PAT scoped to `read:packages` only** (GHCR does not take
    fine-grained tokens for pulls). It is stored like every other secret, in Infisical
    (`/k8s/ghcr`), and an ESO `ClusterExternalSecret` templates it into a `dockerconfigjson`
    in every namespace labelled `artzima.io/ghcr-pull=true`.
  - The repo itself is **public** but the packages are not. Visibility is per package, and
    each one must show *Private* (check after the first run).
  - Builds now live in the separate `artzima-images` repository (the `images/` tree here was removed 2026-11-28).
- **Trade-offs:** the build depends on GitHub (Actions, GHCR) and the pull on the internet
  plus one PAT that expires. A pod rescheduled onto a node without the cached image can't start
  while GitHub is down or the PAT has lapsed. The weekly rebuild overwrites the `<sha>` tag with a
  fresh digest. Pin digests if you need byte-identical deploys.
- **Alexandria and Skyjo: removed 2026-11-28.** The operator spun both apps down. Namespace, HelmRelease, route,
  VolSync source, `/k8s/alexandria` secrets entry, Skyjo's namespace and HelmRelease, and the `images/` build
  definitions plus the private-builder workflow template are deleted. Skyjo had no state; its GHCR packages
  stay, unbuilt
  (`git revert` of the removal commit restores them). Its library PVC held only an empty initialised
  tree. The old restic snapshots `alexandria/alexandria-library` stay in B2, untouched and no longer
  pruned; the NAS folder `/volume1/Artzima/k8s/alexandria` is not deleted by the cluster (`Retain`).
- **Fully internal alternative (possible later step, not built):** an in-cluster OCI
  registry such as **Zot** (single binary, OCI-native, NFS-backed storage, htpasswd/OIDC auth,
  optional pull-through cache for Docker Hub/GHCR), plus **in-cluster builds** (BuildKit
  rootless as a Job, or Kaniko, triggered by a Flux/Tekton/Argo Workflows pipeline, or by a
  self-hosted Actions runner in the cluster). That removes the GitHub dependency for pulls, the PAT
  and any egress for images. The costs are another stateful service to run, back up and
  secure, a registry TLS/trust setup for containerd on Talos (`machine.registries` mirrors/config),
  and build CPU on the mini PCs (the Rust build is heavy). Worth it if the lab should keep
  working with no internet, or once there are many private images. With a public repo it
  also keeps even the image *names* off GitHub. See also the self-hosted Infisical note in
  the next section.

## Secrets: Infisical + External Secrets, not SOPS

- **The repo is public, so it holds no secret material at all, not even encrypted.**
  SOPS files are safe only as long as the age key is, and as long as the ciphertext's
  algorithms hold. In a public repo they are published forever, together with
  metadata (which secrets exist, when they changed). With an external store, the repo
  holds only *names*: an Infisical folder and key per secret ([secrets](secrets.md)).
  Personal data (domain, email addresses, SSH public keys, Cloudflare IDs) moves out the
  same way, to `/settings`.
- **Infisical** (free Infisical Cloud now, self-hostable later by changing one URL in
  `ansible/group_vars/all/infisical.yml`) has first-party integrations for every
  consumer here: an OpenTofu provider with **ephemeral** resources and **write-only**
  attributes (secrets stay out of state where the consuming provider allows it), an
  Ansible collection (`infisical.vault`), a Python SDK, and an ESO provider.
- **External Secrets Operator** in the cluster, not the Infisical operator: ESO is the
  vendor-neutral standard (one `ClusterSecretStore` to swap if the backend ever changes),
  it templates (`dockerconfigjson`, `pve.yml`), and its CRDs are validated offline by
  `make lint` against the pinned chart.
- **One imperative bootstrap secret:** ESO's own Infisical credentials
  (`make eso-bootstrap`), once per cluster. Everything else converges from git + Infisical.
- **Two machine identities:** an admin identity (workstation: Ansible, OpenTofu) and a
  read-only one for ESO. A compromised cluster can't write secrets, and since 2026-11-23 it can't
  read the operator's secrets either ([two projects](#infisical-two-projects-2026-11-23)).
- **Trade-offs:**
  - Applying anything now needs Infisical reachable, which also means internet while on
    Infisical Cloud.
  - A secret change is no longer a reviewed git diff (Infisical keeps its own versions
    and audit log instead).
  - The admin identity (`~/.config/artzima/infisical.env`) is a single high-value credential.
  - OpenTofu state still holds what the providers force into it (Talos CA, Cloudflare
    tunnel secret), so state stays encrypted and gitignored.
- **Guards:** `make check-public`, a gitleaks pre-commit hook and a CI job
  (`security.yml`) fail on any token pattern, password hash, personal email or SOPS leftover.
- **Fully internal later:** together with the Zot registry above, a self-hosted Infisical in
  the cluster (or on the NAS) would remove the last internet dependency for secrets and
  images. The catch is bootstrapping: the cluster would depend on a secrets store that it
  hosts itself. So it is best on a separate small host (e.g. the PBS ZimaBoard or an LXC), with
  its own backup. That is a possible later step, not built.

## Media stack: arr + qBittorrent via Surfshark + Seerr

Prowlarr, Sonarr, Radarr, Bazarr, qBittorrent (+ gluetun) and Seerr run in Kubernetes
(`k8s/apps/media`, bjw-s app-template). Jellyfin stays in its GPU LXC (see above) and reads the
same files. Steps: [manual steps §10](manual-steps.md#10-media-stack-arr--qbittorrent--seerr).

- **One shared volume, TRaSH "data" layout.** Downloads (`/data/torrents/{tv,movies,music}`) and the
  library (`/data/media/{tv,movies,music}`) live in **one** NAS folder (`/volume1/Artzima/data`,
  `media_data_subdir`), mounted once at `/data` in qBittorrent, Sonarr, Radarr and Bazarr.
  Same filesystem, same paths everywhere, so imports are instant **hardlinks** (seeding and the
  library share the bytes) or atomic moves, and no app needs remote path mappings. It is a
  **static** NFS PV (`Retain`, pre-bound to `media/media-data`), not the `nfs-artnas`
  StorageClass: the library is a fixed NAS folder that must outlive the cluster and must not
  move under `k8s/<ns>/<pvc>`. Per-app config stays on separate dynamic RWO PVCs.
- **One uid/gid, umask 002.** Every media pod runs as `media_puid:media_pgid` (1000:1000).
  The NAS folder root is `1000:1000 2775`, so kubelet's `fsGroup` handling
  (`OnRootMismatch`) never walks the library. Files stay world-readable, which is all the
  unprivileged Jellyfin LXC needs: it reads as "other" through a read-only bind mount
  ([§10.4](manual-steps.md#104-jellyfin-lxc-uidgid-mapping-unprivileged); an idmap is the documented
  stricter option).
- **Same paths in Jellyfin.** The LXC sees the library at `/data/media` too (`mp0`, `ro=1`). That's why
  Sonarr/Radarr's Jellyfin "Connect" refresh needs no path mapping. The bind mount is set by
  Ansible (`make lxc-devices`, `lxc_mounts` in `hosts.yml`) because, like `devN:`, only `root@pam`
  may set bind mounts; OpenTofu ignores `mount_point`. host01 mounts the NAS folder read-only
  (`hard`), and `pve-guests` waits for remote filesystems. Bind-mounting a *sub*-folder means a
  missing NFS mount makes the CT fail to start instead of showing Jellyfin an empty library.
- **Transcodes on the NAS too** (2026-11-25, after leftover segments filled the LXC's 32 GB root
  disk). `data/transcodes` is a separate **read-write** NFS mount on host01 (the library mount stays
  read-only), bind-mounted at `/data/transcodes` (`rw: true` in `lxc_mounts`). Because a failed
  `nofail` mount would leave an empty local directory to bind, the folder carries a marker file and
  Jellyfin refuses to start without it, rather than fall back to a local disk. Cleared by Jellyfin's
  segment deletion + throttling and a 15-minute timer (files > 60 min). NFS write latency doesn't
  matter at these rates; a NAS outage stalls playback (hard mount) instead of breaking the database.
  [§10.4](manual-steps.md#104-jellyfin-lxc-uidgid-mapping-unprivileged).
- **Images: home-operations** (`ghcr.io/home-operations/*`) for the arr apps and qBittorrent.
  They are rootless and run as any uid with a read-only root filesystem, without s6 or
  `PUID`/`PGID` root init. LSIO images need root at start. Sonarr is pinned to that image's
  **last v4 build** because the image now follows v5 pre-releases.
- **Usenet (SABnzbd) without the VPN.** Only BitTorrent needs gluetun: a swarm sees every peer's IP
  and every client uploads. Usenet is a plain client → provider download over TLS (port 563, strict
  certificate check): no peers, no uploads, and the provider's TLS hides the content from the ISP.
  SABnzbd downloads into `/data/usenet/{incomplete,complete/<category>}` on the same `/data` volume, so
  the arrs' imports are atomic moves. It is wired over its API by the same Job (server, categories,
  login); NZBGeek is a Prowlarr Newznab indexer synced to the apps like the others.
- **Malware protection: block file types, then scan before import.** Fake releases carry
  executables, shortcuts or disc images, not infected video. Layer 1 (wire.py `DANGEROUS_EXT`):
  SABnzbd aborts a job with such a file (also inside its RARs) or with a password-protected RAR;
  qBittorrent's *excluded file names* never downloads them. Subtitles, nfo and media types are
  not on the list; `iso`/`img` are (the TRaSH profiles reject disc images anyway). Layer 2: a
  ClamAV clamd (official image, signatures in an emptyDir seeded from the image, freshclam every
  6 h) and a SABnzbd post-processing script that streams every file of a finished job to clamd
  and **fails closed** (`script_can_fail`: infected, unreadable or clamd unreachable = job
  Failed, so the arrs never import it). Infected jobs are renamed into `/data/usenet/quarantine`,
  never deleted. Video/audio files with a matching container header send only their first
  32 MiB (a real MKV cannot run; streaming whole remuxes over NFS would take minutes); anything
  else up to 512 MiB. **Torrents pass the same scan** (since 2026-12-22), through a gate instead of
  a hook:
  - **The arrs can't see qBittorrent's folder.** An empty read-only volume is mounted over
    `/data/torrents` in the Sonarr, Radarr and Lidarr pods, and a remote path mapping (`wire.py`)
    sends them to `/data/torrents-scanned`. Only `torrent-scan` (`k8s/apps/media/torrent-scan.yaml`)
    puts anything there: hardlinks of a finished torrent, in one rename, after clamd called
    **every** wanted file clean (same script, same size rules). Seeding continues from the original
    path, and imports stay hardlinks.
  - **Fail closed by construction.** Scanner down, clamd down, timeout, unreadable or changed file,
    unknown state, mapping deleted by hand: in each case the path the arr looks for doesn't exist.
    The arr keeps the grab in its queue (*import pending*, "No files found are eligible for
    import") and tries again every minute; it does not blocklist, search again or delete.
    Infected torrents are stopped and moved by qBittorrent into `/data/torrents/quarantine`.
    Alerts, manual scan, false positives: [torrent-scan](torrent-scan.md).
  - **Rejected: a parking category** that the scanner changes to the arr's when clean. The arrs grab
    straight into the category they watch, so the scanner would race their one-minute poll, and with
    the scanner down everything would be imported unscanned.
  - **Rejected: scan, then call the arr's import API.** Completed-download handling is one switch
    per app, not per client: turning it off for torrents turns it off for Usenet too.
  - **Rejected: qBittorrent's *run on torrent finished*.** It runs asynchronously and holds nothing.
- **qBittorrent only through Surfshark: gluetun as a sidecar.** One pod, one network
  namespace. gluetun owns the namespace's routes and iptables, and qBittorrent has no other way out.
  - **Kill-switch:** gluetun's firewall (default DROP) allows only the tunnel, the Talos pod and
    service CIDRs (`FIREWALL_OUTBOUND_SUBNETS`, rendered from `network.yml`, which also feeds the
    Talos config, so it can't drift), and the WebUI/health input ports. The LAN is not allowed.
  - **Ordering:** gluetun is a native sidecar (`restartPolicy: Always` init container). Its
    startupProbe (healthy tunnel) gates qBittorrent's start, and qBittorrent's readiness *is*
    gluetun's health, so Sonarr/Radarr stop seeing it while the VPN is down.
  - **Rules survive restarts:** gluetun doesn't remove its rules on exit, and they live in the
    pod's netns, so they survive a sidecar restart.
  - **Second guard:** gluetun falls back to ACCEPT only if *enabling* the firewall fails. For that case,
    qBittorrent is also **bound to `tun0`** (seeded config + API), so no tunnel means no BitTorrent
    traffic.
  - **DNS:** goes to gluetun's resolver on 127.0.0.1, through the tunnel.
  - **Talos:** `tun` and WireGuard are built into the kernel; `/dev/net/tun` is a hostPath char
    device. `NET_ADMIN` + hostPath need PSA `privileged` on the `media` namespace. That is the
    one exception: every other media container is non-root with all capabilities dropped.
  - **Why not a pod-gateway/VPN router for the whole namespace:** more moving parts (a
    gateway pod, a mutating webhook, VXLAN) for one client.
  - **WireGuard over OpenVPN:** lower CPU on the mini PCs, in-kernel. OpenVPN with
    Surfshark service credentials is the documented fallback.
  - **Trade-off:** **Surfshark has no port forwarding**, so there are no incoming peer
    connections: seeding and thin swarms suffer. A provider with forwarding (gluetun supports
    PIA, ProtonVPN, …) would fix it, at the cost of changing providers.
- **Exposure.** Only **Seerr** is public (`/apps.yaml` → Traefik → tunnel). It has its own
  login (Jellyfin accounts), and Cloudflare Access is an optional extra. The arr apps, Bazarr and
  qBittorrent are admin tools that hold indexer credentials and the download client. They are
  **tailnet-only** via the Tailscale operator's Service annotation (`tailscale.com/expose`): one
  tailnet device per app, reachable by MagicDNS name, and governed by the tailnet ACLs. This was
  chosen over a second, "internal" Traefik entrypoint because Traefik is deliberately
  ClusterIP-only. An internal entrypoint would need a LAN/tailnet-reachable LoadBalancer
  plus allowlists, and `make lint`'s "every route is in /apps.yaml" rule would get an exception.
  The operator approach adds no route and no LAN listener.
- **Auth:** arr apps use Forms auth, **required** even for "local" addresses, because the
  Tailscale proxy reaches them from the pod network. qBittorrent's image default "bypass auth
  for private subnets" is turned off for the same reason.
- **Wiring as code: pre-seeded keys + one idempotent Job, not Buildarr or Configarr.**
  - **Pre-seeded keys:** every app's API key is chosen in Infisical and given to the app at start
    (`*__AUTH__APIKEY` env for Sonarr/Radarr/Prowlarr; `API_KEY` + a first-start
    `settings.json` for Seerr; a first-start `config.yaml` for Bazarr; a PBKDF2 hash written into
    `qBittorrent.conf` by an init container). No key ever has to be copied out of a UI.
  - **The Job** (`media-wiring`, Python stdlib in a pinned `python` image, script in git) re-runs
    on every Flux sync (TTL-deleted, re-created by the Kustomization). Each step reads the current
    state and only changes what differs, starting from each API's own `/schema` so it doesn't
    hard-code every field. Steps fail or skip independently.
  - **What it wires:** the TRaSH folders, qBittorrent (save path, categories `tv`/`movies`, `tun0`
    binding), Sonarr/Radarr (root folders, hardlinks, qBittorrent download client, Jellyfin
    Connect), Prowlarr (Sonarr/Radarr apps, optional FlareSolverr proxy), Bazarr (Sonarr/Radarr)
    and Seerr (its whole setup wizard: first sign-in with the Jellyfin admin login, Jellyfin
    server and libraries, application URL, initialized; then Sonarr/Radarr).
  - **Buildarr** (last stable release 2023-11, last commit 2024-05) and **Flemmarr** (last commit
    2024-01) are unmaintained.
  - **Configarr** (raydak-labs, actively released, v1.39 in 2026-11) is maintained. It covers
    quality profiles/custom formats, root folders, download clients and Prowlarr apps, and
    notifications are experimental. It does *not* cover qBittorrent itself, Bazarr or Seerr,
    so a Job would still be needed. It is not clearly better: it would split the wiring across
    two tools and replace Recyclarr, which the TRaSH guide points to.
  - **Recyclarr** stays the TRaSH tool: a daily CronJob with its v8 config in git
    (`WEB-1080p`, `HD Bluray + WEB`). v8 dropped include templates, so the profiles are
    referenced by TRaSH `trash_id`.
  - **Revisit Configarr** if the Job grows, or if one tool for profiles and wiring becomes
    attractive.
- **arr apps on Postgres (CNPG `media/arr-db`), not SQLite on NFS.** Sonarr, Radarr, Lidarr and
  Prowlarr started on their default SQLite (WAL mode) on the `nfs-artnas` config PVCs. Those are
  NFSv3 mounts, so every SQLite lock is an NLM round trip to the NAS, and lock waits came in steps
  of ~30 s (the kernel lockd client's blocked-lock poll). Proven 2026-11-24 from the apps' own
  request logs: `GET config/naming` 61 s, `PUT downloadclient` 92 s, provider init at startup
  30-60 s; `/ping` timed out, and the liveness probe restarted each app every few minutes
  (Sonarr 24 times in 3 h), so the wiring Job's calls timed out. They now use one CNPG cluster
  (`k8s/apps/media/database.yaml`, a database per app, role `arr`, `*__POSTGRES__*` env) with the
  same backups and monthly restore self-check as the other CNPG databases. The config PVC keeps
  `config.xml`, logs and covers; the old `*.db` files there are no longer read.
  - **Bazarr stays on SQLite:** no stalls seen (it writes little), and its Postgres support is a
    separate code path. Move it the same way if it ever shows them.
  - **The switch started the apps empty** (they held only what the wiring Job and Recyclarr
    create, plus the adopted rips, which the Job re-adopts). Seerr's Sonarr/Radarr entries keep
    working: the Job re-points a quality-profile id the arr no longer has to the profile of the
    same name.
- **Seerr on Postgres (CNPG `media/seerr-db`), not SQLite.** Seerr's SQLite runs in WAL mode (a
  `-shm` shared-memory file), which is a corruption risk on the NFSv3 `nfs-artnas` volume, and its
  requests and users deserve real database backups. Seerr therefore uses its own CNPG cluster
  (`k8s/apps/media/database.yaml`), like Vaultwarden and Paperless, with the same backups and
  monthly restore self-check. The config PVC keeps only `settings.json` and logs.
  - **First-start pitfall:** Seerr 3.5 reads `settings.json` raw, and a file without
    `main.mediaServerType` sends it into the Overseerr→Seerr merge. On a brand-new database
    that merge exits with `Failed to insert migration records … migrations` (SQLite or
    Postgres alike). The seed-config init container therefore writes `mediaServerType: 4`
    (Seerr's own "not configured" default) next to the API key (`k8s/apps/media/wiring/seed.py`).
- **Public torrent indexers: all three apps, after NZBGeek.** Some titles are missing on Usenet
  (indie bands, some films), so Prowlarr also has two free, public, account-less indexers,
  **Knaben** (an aggregator that carries The Pirate Bay's results) and **TorrentDownload**, picked
  because they pass Prowlarr's test and return seeded music from the cluster without FlareSolverr
  (1337x, LimeTorrents, KickassTorrents and similar sites are Cloudflare-blocked or reset the TLS
  connection; The Pirate Bay returns nothing for Lidarr's empty-query sync test, so Lidarr refuses
  it). They were Lidarr-only at first; since 2026-12-22 Sonarr and Radarr get them too. They carry
  the Prowlarr tags `music-torrents` and `video` and priority 40 (NZBGeek and Internet Archive:
  25, lower = first). A tagged Prowlarr app only receives indexers with one of its tags and an
  untagged one receives all, so Sonarr and Radarr carry the tag `video` (as do NZBGeek and
  Internet Archive) and Lidarr none. Indexers added by hand without a tag therefore reach Lidarr
  only. Torrents download through qBittorrent behind Surfshark, and the arrs see them only after
  ClamAV found them clean (see *Malware protection* above).
  **Internet Archive uses the Prowlarr app profile "Search only" (no RSS).** archive.org's
  empty-term "latest torrents" poll (sorted by publicdate, which the apps run every few minutes)
  intermittently times out; each timeout lengthens Prowlarr's back-off until it flags the indexer
  as failing for 6+ hours and the apps' test of it fails (2026-11-26..29). Title searches are fast
  and still work; the profile is created and assigned by `wire.py` (`prowlarr_indexers`, key `profile`).
- **FlareSolverr** is only needed for some Cloudflare-protected public indexers. It ships
  suspended (rendered and linted, not deployed), and enabling it is two edits.
- **Existing rips: hardlinks, then "owned" titles.** The operator's existing rips must
  never be lost ([README](../README.md#bringing-in-your-existing-rips)).
  - **`make media-adopt` hardlinks, never moves.** Each file gets a second name in
    `/data/media/{movies,tv}` (same inode, no extra space). The original path stays as the
    untouched safety net: whatever an app does to its name, the original name keeps the bytes.
  - **The script only works where that's possible.** It runs on the NAS, compares `st_dev` and
    refuses across filesystems. UGOS shares can be separate btrfs subvolumes. The data folder is
    never moved out of `/volume1/Artzima` to follow the rips: a verified copy, or the operator
    moving the rips, are the options.
  - **It is safe to re-run.** It skips existing links and reports conflicts instead of overwriting.
  - **It proves the result.** It counts and sizes both sides and checks inode equality for every file.
  - **Why not `cp -al` or `rsync --link-dest`:** both would also link, but a per-file `ln` with
    explicit checks gives exact conflict and verification reporting.
  - **Why the arrs must never chown or chmod adopted files:** they share the original's inode.
    That is why `setPermissionsLinux` stays off and the NAS root is pre-set so kubelet's `fsGroup`
    pass (`OnRootMismatch`) never walks the library.
- **How adopted titles are protected in Sonarr/Radarr.** All of these are applied by the wiring
  Job and re-enforced on every run for every title tagged `owned-rip`:
  1. **No renaming:** "Rename Movies/Episodes" is off.
  2. **A quality profile "Owned rip"** that allows every quality with **`upgradeAllowed: false`**,
     created from the API's own `/qualityprofile/schema`.
  3. **Unmonitored:** the movie, or every Sonarr episode that has a file.
  4. **Propers/repacks** are set to "Do not prefer" (also the TRaSH recommendation).
  5. **A recycle bin** on the same volume (`/data/.recycle/{sonarr,radarr}`, `media_recycle_days`).

  **Why both a profile and unmonitoring:** both are plain, long-standing fields of the v3 API
  (`qualityProfileId`/`upgradeAllowed` and `monitored` via the `editor` and `episode/monitor`
  endpoints), so both are reliable, and they cover different paths. Unmonitored items are never
  searched or grabbed from RSS. The no-upgrade profile makes the import step reject anything that
  would *replace* an existing file, even if something gets monitored again, e.g. a Seerr request
  for a missing season (the next run re-freezes the episodes that have files).

  **Auto-import is limited to unambiguous matches** (an id in the folder name, or an exact title
  + year). Everything else is listed for a manual Library Import, because a wrong match is worse
  than a manual step. Removing the tag releases a title.

## Recommendations: classic + local AI + matrix factorisation, fused (2026-11-26)

`recs` (`k8s/apps/recs`, namespace `media`) recommends films and series per Jellyfin user; Seerr
displays them. It combines SuggestArr's idea (what you watch → TMDb's similar/recommended titles)
with Recommendarr's (an AI that reasons over your taste) and **mixes their scores** with a third,
smaller one, matrix factorisation (MF: what people with a similar history liked, learned offline
from MovieLens), so no side decides alone. Everything runs in the lab: the AI is a small local model on host01, not the
DGX Spark or the HQ PC, and nothing is published.

```mermaid
flowchart LR
  jf["Jellyfin (LXC)<br/>plays, favourites, ratings"] --> recs
  seerr["Seerr<br/>users, OWN requests, watchlist,<br/>TMDb via its API"] --> recs
  arr["Radarr / Sonarr<br/>library + queue"] --> recs
  recs["recs (media ns, ClusterIP :8080)<br/>seeds → candidates → classic + AI + MF → fusion"] -- "JSON-schema prompts" --> llm["llm LXC on host01<br/>llama.cpp, Qwen3-4B Q4, CPU"]
  pvc[("recs-cache PVC<br/>results, TMDb cache,<br/>models/recs-mf-v2.rmf")] --- recs
  seerrpatch["Seerr (patched UI)"] -- "GET /v1/recs/{jellyfinUserId}" --> recs
  cron["CronJob recs-refresh 03:30"] -- "POST /v1/refresh" --> recs
```

**Inputs and weights** (per user; every weight is an env var `RECS_<NAME>`, defaults in
`recs_core.DEFAULTS`). A title keeps its strongest signal:

| Signal | Weight | Notes |
|---|---|---|
| Jellyfin favourite | 1.0 | decays at most to 0.75 |
| Completed watch, rating ≥ 8 or "like" | 0.8 | series: ≥ 80 % of episodes; +10 % per extra play, max +30 % |
| **Own Seerr request** | 0.6 | the user's OWN requests only (others' say nothing about this user); half-life 90 days, so recent requests weigh more; the requested title itself is never recommended |
| Seerr watchlist | 0.4 | |
| Partial watch | 0.25 | |
| Disliked (Jellyfin "dislike", rating ≤ 4) | −0.8 | never overridden by a later request |
| Abandoned (film stopped before 20 %, untouched 21 days) | −0.3 | |

Watches decay with a 180-day half-life, never below 35 %. Jellyfin's `Filters=Dislikes` is not
used: on Jellyfin 12 it matched every item; recs reads `UserData.Likes` itself.

**Candidates** (shared by all sides): page 1 of TMDb *recommendations* and *similar* (×0.5) of
every positive seed (`RECS_MAX_SEEDS` 200; it was the 40 strongest, which left the TV watchlist
seeds without lists; `RECS_LIST_PAGES=2` adds page 2, off), through Seerr's TMDb proxy (no TMDb key of our own), plus up to 10 titles
the model proposes by name + year, resolved with Seerr's search (same type, title match, year ±1;
unresolvable ones are dropped). **Excluded:** anything in Jellyfin, Radarr or Sonarr (owned or
queued), anything anyone requested (Seerr requests and media status), the user's own seeds
(watched, requested, watchlisted) and dislikes. The 120 most promising candidates go on, split
between films and series by their share of the seed weight (at least 25 % each). "Promising" was
seed score + 0.2 × prior, which favours what many seeds point at; **with MF it is
(that, min-max per media type, + MF + prior) / 3** (`RECS_CAP_MF` 1; MF here comes from the list
data alone, see below). Offline this kept 12-16 of 42 hidden favourites in the 120 instead of
9-10, at no extra LLM time (still 120 candidates).

**Classic score (0-1):** 0.45 × seed strength (seed weight × recency, earlier TMDb ranks count
more, summed over seeds) + 0.15 × frequency (how many seeds point at it) + 0.25 × genre/keyword
affinity with the user's profile + 0.15 × TMDb prior (Bayesian rating average, a little
popularity); seed strength and frequency are scaled per media type, then min-max per user.
AI-proposed titles the classic side never saw get the affinity alone.

**AI score (0-1):** the local model rates **every** candidate, 12 per request, 0-10 with a
one-line reason, constrained by a JSON schema (llama.cpp `response_format: json_schema`: candidate
ids as an `enum`, integer scores 0-10). Answers are validated again (unknown or repeated ids,
non-numeric or out-of-range scores are dropped), then min-max per user.

**MF score (0-1):** implicit ALS (128 factors, λ 1, α 10) on MovieLens 32M ratings ≥ 3.5★
(17,268 films, up to Oct 2023), plus a ridge map from TMDb content (genres, year, votes and
rating, language, keywords, cast, director/writers/creators, companies/networks, collection,
overview words) to the same factors, so **films MovieLens doesn't know (anything after 2023) and
series get predicted factors** (cold start). A **lite** map uses only what a TMDb list item
carries, for the cap. Per user: the positive film seeds (real factors, else predicted) are folded
in (the iALS user solve, confidence 1 + 10 × seed weight), every candidate is scored, and scores
become **percentiles within (media type, real vs predicted factors)**, so predicted titles neither
crowd out nor trail the MovieLens ones and series keep their share; no data = neutral 0.5. All
stdlib (`array`, `struct`): the image stays `python:alpine`; < 1 s and ~45 MB per run. Offline on
the operator's seeds MF ranked hidden favourites far better than classic deep in the pool (sign
tests p < 0.005) and new films became rankable (median rank 102 vs 938), but the visible top 20
gained only within noise (10 vs 7 of 42 hits), hence the low weight. Debiasing (MF minus
popularity) was worse on every offline split and is not used.

**Fusion:** `final = (0.4 × classic + 0.4 × ai + 0.2 × mf) / (weights present)` (`RECS_W_CLASSIC`,
`RECS_W_AI`, `RECS_W_MF`): a candidate the AI did not rate drops the AI term, and with the LLM down
classic : MF is 2 : 1. Ties (3 decimals) are broken by reciprocal-rank fusion of the rankings
(k = 60). Diversity: at most 3 titles
per seed or franchise (TMDb collection, or a shared-universe keyword like the MCU) in the top 20.
The reason shown is the model's, else a template ("Because you watched X" / "Because you requested
X" / "Because X is on your watchlist"). **If the LLM is down or times out, the run is classic only**
(logged as `fusion: classic only`, `mode: classic-only` in the debug output) and everything still works.
**Without the MF file** (missing, unreadable or truncated) MF is off: logged once
(`mf factors unusable, MF off`, or `mf_file=missing (MF off)` at start), `stats.mf.loaded: false`,
and the fusion is classic + AI alone (the two weights renormalise). An MF error during a run turns
MF off for that run only.

**The MF file and its licence:** `/cache/models/recs-mf-v2.rmf` on `recs-cache` (17.9 MB: item
factors with TMDb and IMDb ids, Gram matrix, both content maps). Recs reloads it when its mtime
changes. It is a transformation of MovieLens 32M, whose licence (GroupLens, University of
Minnesota) grants **research, non-commercial use, no endorsement, redistribution only under the
same terms**. A private household recommender is non-commercial but only arguably "research", a
grey zone the operator accepted (for certainty, ask GroupLens). So **the file and
anything derived from MovieLens is never committed** (this repo is public) or published; the
header carries the licence. It is regenerable, so it isn't backed up. **Rebuild** (only for a new
MovieLens release or new hyperparameters, no nightly training): the one-off Job in
`k8s/apps/recs/mf-build/` (not in any kustomization; steps in `job.yaml`): it downloads the zip
(md5-checked), trains (~25 s, 1.3 GB), reads ~2,500 TMDb details through Seerr and writes the file
atomically after re-reading it with the stdlib parser. The first file was built offline the same
way and copied in with `kubectl cp` (to `.tmp`, then `mv`). **Off switch:** `RECS_W_MF` and
`RECS_CAP_MF` "0", `RECS_W_CLASSIC`/`RECS_W_AI` "0.5" (or delete the file). Every MF value is in
`/debug` (`mf`, `mfSource` real/pred/lite, `mfRank`, `stats.mf`); keep `W_MF` only if, after
4-8 weeks, what the household goes on to watch or request ranks higher under the MF-fused order
than under classic + AI (≥ 20 titles).

**Running it:** results are cached per user on a small PVC (`recs-cache`, JSON, regenerable, not
backed up) and served from there. CronJob `recs-refresh` recomputes every user at 03:30 and its
Job lasts as long as the run. **Measured 2026-11-26** (one user, 58 seeds, 127 candidates, 11
batches): **18 min** (1087 s) with the model, of which 1080 s are LLM time; **6.4 s** classic only.
It grows roughly linearly with users (lower `RECS_MAX_CANDIDATES` to cap it). On demand:
`kubectl -n media exec deploy/recs -- wget -qO- --post-data= http://127.0.0.1:8080/v1/refresh/<jellyfinUserId>`; every user now:
`kubectl -n media create job recs-refresh-now --from=cronjob/recs-refresh`
(`?wait=1` blocks). Per-item component scores, seeds, profile and run stats:
`GET /v1/recs/<jellyfinUserId>/debug`; last runs: `GET /v1/status`. All cluster-internal only.

**The model and where it runs:** LXC `llm` on host01 (OpenTofu `tofu/host01_apps.tf`, role
`llm_server`, `make llm`): llama.cpp **v1.0.0** (build b12359, upstream's CPU tarball,
sha256-pinned) serving **Qwen3-4B-Instruct-2507 Q4_K_M** (unsloth GGUF, revision and sha256 pinned
in `ansible/roles/llm_server/defaults/main.yml`), on the lab address only, port 8080, API key
`/k8s/media/LLM_API_KEY`. **CPU, not the GPU:** host01's RTX 3050 Ti has 4 GB; the 4B model at Q4
(2.5 GB) plus KV cache and CUDA context would use most of it and leave no clear headroom for
Jellyfin's NVENC/NVDEC and tone mapping. On CPU it takes ~95 s per batch of 12 (prompt 54 tok/s,
generation 6.4 tok/s with 3 threads), fine for a nightly batch. **Jellyfin always wins:** the LXC
has `cpuunits 50` (Jellyfin: the default 100), `cpulimit 3`, 4 of the 8 threads, 6 GiB RAM, no
swap; llama-server runs at nice 10 with `MemoryMax=5G` and unloads the model after 15 idle
minutes; its host-memory prompt cache is capped (`--cache-ram 256`: upstream's 8 GiB default got it
OOM-killed in the first test run). The LXC is backed up nightly by vzdump like every guest (PBS deduplicates the model).

**Changing the model:** set `llm_server_model_file`, `_repo`, `_revision`, `_sha256` (Hugging Face:
the file's LFS sha256) and `llm_server_model_alias` in the role defaults, `LLM_MODEL` in
`k8s/apps/recs/recs.yaml` to the same alias, then `make llm` and push. Smaller and ~2.5× faster:
`Qwen/Qwen3-1.7B-GGUF` `Qwen3-1.7B-Q8_0.gguf` (a hybrid thinking model; the server runs with
`--reasoning off`). A GPU later: drop `--device none`, add the NVIDIA devices to the LXC like
Jellyfin's, and check VRAM with transcodes running first.

**Removing it:** delete `k8s/apps/recs`, its line in `k8s/apps/artzima/kustomization.yaml`,
`k8s/apps/external/llm.yaml` (+ its kustomization line) and `k8s/secrets/media/recs.yaml`, push
(Flux prunes them; the `recs-cache` PV and its NAS folder stay, `Retain`). Then the LXC:
remove `llm` from `ansible/hosts.yml` (public example and `.private/site`), the resource and
variable in `tofu/`, `make tofu-apply` (plan: 1 to destroy), the role, playbook, make target and
`LLM_API_KEY` (manifest + Infisical). Seerr's recommendation row then shows nothing (unknown
service = empty list).

## The NAS outlives the lab

- **Storage is independent of compute.** The NAS holds persistent app data, media and
  personal backup sources. Replacing compute hosts does not require replacing storage.
- **Writes stay inside the configured export.** `scripts/labdata.py` rejects paths that
  escape it, and manifest validation checks NFS storage paths. Media adoption verifies
  the actual NAS paths before writing library links.
- **Personal sources are read-only.** Media adoption reads the configured rip sources;
  Backrest mounts personal shares read-only. A source on another filesystem requires
  a verified copy or a separately reviewed move before hardlink adoption.
- **Persistent volumes use Retain.** Removing a PVC or namespace leaves its data on the
  NAS. Deterministic backing paths allow recovery, but also require inspection before
  reusing an existing volume for an application.
- **Deletion stays within documented app behaviour.** Vaultwarden rotates its own
  encrypted dumps; Paperless consumes import files and mirrors document deletions
  into its export folder. Other volume retirement requires an independent backup,
  a test restore and review of the exact backing directory. See
  [NAS volume lifecycle](manual-steps.md#11-nas-volume-lifecycle).

## Vaultwarden

- **Public, but never behind Cloudflare Access.** The Bitwarden mobile, desktop and extension
  clients talk to the server directly and can't complete a browser Access login. So
  `vault.<domain>` is a normal `/apps.yaml` entry with **`access: never`**, which
  `tofu/cloudflare` enforces: the plan fails if Access is configured for it (covered by `tofu test`).
  What protects it instead:
  - end-to-end encryption: the server only stores ciphertext;
  - closed signups, invitations only;
  - no password hints;
  - users' own 2FA.
- **The admin page is not on the internet.**
  - **Public host:** `/apps.yaml` `deny_paths: [/admin]` makes `make render` generate a
    higher-priority route for `Host(vault…) && PathPrefix(/admin)` with a Traefik `ipAllowList`
    that matches nobody, so every request gets **403**. Traefik sanitises paths (`//admin`,
    `/./admin`) before matching.
  - **Tailnet:** the same pod gets a second Service, `vaultwarden-admin`, exposed **only on the
    tailnet** by the Tailscale operator (`http://vault-admin/admin`). That is plain HTTP inside
    WireGuard. Vaultwarden marks its admin cookie `Secure` only when `X-Forwarded-Proto: https`,
    and its admin pages use relative URLs (`DOMAIN` has no path), so the login works there. This
    was checked in the 1.37.5 source.
  - **Why not a second Traefik entrypoint:** that would need a LAN/tailnet listener and an
    exception to the "every route is in /apps.yaml" lint (see Media stack, Exposure).
- **`ADMIN_TOKEN` is an Argon2id PHC hash** (Vaultwarden ≥ 1.28). The plaintext never
  enters Infisical, git, the cluster or `config.json`. It lives in the operator's password manager.
  gitleaks has an `argon2-phc-hash` rule.
- **Websocket notifications** are served on the main port since 1.29 (`/notifications/hub`,
  `ENABLE_WEBSOCKET` defaults to on). Traefik and cloudflared proxy the HTTP Upgrade unchanged,
  so no extra route, port or Service is needed.
- **Optional SMTP without blocking the cluster.** Every `ExternalSecret` key must exist, or the
  `secrets` Kustomization (and everything after it) stays not-Ready. So the `SMTP_*` keys must
  exist but may be empty. An ESO template (`templateFrom` literal) emits only the non-empty ones,
  so an unconfigured SMTP means *no* `SMTP_*` env, not empty values.
- **Postgres on CNPG: the repo's first `Cluster`.**
  - **Layout:** one instance on `nfs-artnas` (Retain), credentials generated by the operator.
  - **Backups follow the repo's documented CNPG approach:** a nightly `ScheduledBackup` with
    `method: volumeSnapshot` through `nfs-artnas-snapshot`. The snapshots are **hot**, with
    `waitForArchive: false`: there is no WAL archive, and `pg_wal` sits inside the snapshotted
    volume.
  - **barman-cloud plus S3** (off-NAS, PITR) is still the open TODO.
- **Plus an independent, encrypted NAS backup.** Snapshots live next to the data, depend on CNPG
  and the CSI driver to restore, and don't cover `/data` (RSA keys, attachments).
  - **What it is:** a nightly CronJob (pinned `postgres:18.7-trixie`, same major as the server)
    writes a `pg_dump -Fc` and a `/data` tarball to `/volume1/Artzima/backups/vaultwarden`.
  - **Encryption:** gpg AES256 with an Infisical passphrase.
  - **Checks and rotation:** it decrypt-verifies each file before renaming it into place, and keeps
    the newest `vaultwarden_backup_keep`.
  - **The one exception to "nothing deletes on the NAS":** it only rotates its own
    `vaultwarden-*.gpg` files.
  - **Restorable without Kubernetes**, using gpg, `pg_restore` and the image.
  - **`/data` is a RWX PVC** so the CronJob can read it from any node while Vaultwarden runs.
    With Postgres there is no SQLite file in `/data` to copy inconsistently.
- **Flux substitution and scripts.** The backup script is shipped as a ConfigMap, and Flux
  substitutes `${…}` in *everything*, including shell parameter expansions, which its envsubst
  evaluates. The script therefore uses no dollar-brace syntax, and `make lint` now fails on any
  non-plain `${…}` in what Flux substitutes.

## Lidarr metadata

Lidarr (music, `k8s/apps/media/lidarr.yaml`) is wired like Sonarr/Radarr: same `/data`
volume, qBittorrent category `music`, Prowlarr sync, Jellyfin Connect, renaming off, recycle bin.
Lidarr additionally has **audio-tag writing off**, enforced by the Job (`writeAudioTags: no`,
`scrubAudioTags: false`). Adopted rips share inodes with the originals, so a retag would change the
originals.

**The metadata service (state as of 2026-11-23).** Lidarr doesn't query MusicBrainz directly. It
uses the Lidarr team's hosted metadata API, `api.lidarr.audio` ("LMD"), built from MusicBrainz data.
- **From April 2025** that service was badly degraded: 500/503 errors, rate limiting, albums
  showing 0 tracks ([Lidarr#5498](https://github.com/Lidarr/Lidarr/issues/5498)).
- **Autumn 2025:** the team moved it to new servers and reported it "mostly back" in October 2025.
- **January 2026:** the issue was **re-opened**. Text searches were "functionally broken", while
  lookups by MusicBrainz id worked much better, and images were partly missing. It is still open.
- **Status page:** [status.lidarr.audio](https://status.lidarr.audio/) shows the production API
  operational, with some components (e.g. the testing API) not operational.
- **Our own spot check on 2026-11-23:** one artist text search and one artist-id lookup both
  answered 200 in about 1.5 s. That is one probe of a well-known (likely cached) artist, not proof of
  health.
- A November 2026 write-up, ["Self-Hosted Music Still Sucks in 2026"](https://www.joekarlsson.com/blog/self-hosted-music-still-sucks-in-2026/),
  reports the same unreliability (adding artists, library imports).
- **MusicBrainz itself is fine.** The bottleneck is Lidarr's own service.

**What this repo does:** stays on **official Lidarr stable** (home-operations image,
3.1.6.x) and the **official** metadata service. It recommends adding artists **by MusicBrainz id**
(`lidarr:<mbid>`), and the Job never touches the `metadataSource` setting.

**Workarounds, documented but NOT adopted.** Use one only if the official service fails for you.
1. **A community LMD mirror** (`api.musicinfo.pro`, from the
   [hearring-aid](https://github.com/blampe/hearring-aid) project). Set it in Lidarr's
   `metadataSource` config value, which upstream exposes as `/api/v1/config/metadataprovider`; the
   hearring-aid README shows the equivalent SQLite `Config` row. Reverting means clearing that value.
   - **Pros:** no plugins, works with official stable builds.
   - **Cons:** a third party sees which artists you look up, and its availability is its own. The
     project was last updated in June 2026: maintained, but slowly.
2. **Self-host a MusicBrainz mirror plus the open-source LMD** (hearring-aid's guide, based on
   `metabrainz/musicbrainz-docker`).
   - **Pros:** no third party.
   - **Cons:** the MusicBrainz database and its replication are far beyond what these mini PCs
     should carry. Not recommended here.
3. **Lidarr's `plugins` branch plus the Tubifarry plugin** ("Custom Metadata Sources").
   - **Plugins branch:** a separate pre-release line; its last commit was 2026-01-18, about 10
     months old at the time of writing.
   - **Tubifarry:** itself very active. Its main features, though, are YouTube and Soulseek
     download clients and Spotify-based indexing, which are out of scope here.
   - **Not adopted:** it would mean leaving official stable for a stale branch.

If the official service degrades badly again, prefer option 1 (a reversible config value) over
switching builds.

**Recyclarr / TRaSH:** Recyclarr supports **Sonarr and Radarr only** (checked 2026-11-23), so there is
no Lidarr sync. Lidarr keeps its built-in quality and metadata profiles, plus the Job's "Owned rip"
profile.

**Existing music:** `make media-adopt` supports `kind: music`, with the same hardlink-only and
inode-verified guarantees. Lidarr's API has no unmapped-folder list, and name matching depends on
the degraded text search, so the import into Lidarr is a documented manual step
([manual steps §10.8](manual-steps.md#108-existing-music-lidarr)). The Job then enforces the same
protections as for movies and TV, re-applied on every run for every `owned-rip` artist: the no-upgrade
profile, unmonitored albums that have files, the recycle bin, and no renaming or retagging.

## Paperless-ngx

- **Tailnet only, deliberately.** Scanned documents (IDs, contracts, tax papers) are the most
  sensitive data in the lab, so there is no public hostname, no tunnel rule and no Cloudflare in the path.
  The Tailscale operator exposes the Service as `http://paperless` (WireGuard-encrypted, ACL-governed).
  `PAPERLESS_URL` is that name, so Django's host and CSRF checks accept nothing else (plus
  `localhost`, which the probes use).
- **Upstream's own tested combination:** Paperless-ngx 3.5.1 with Tika **3.3.1.0** and Gotenberg
  **8.38**, as pinned in upstream's `docker-compose` at that tag (Tika 4.x and Gotenberg 9.x exist,
  but are not what Paperless tests). The broker is **Valkey** 9.2, ephemeral (only a task queue).
- **Database: its own CNPG cluster,** with the same backup layers as Vaultwarden (volume
  snapshot, plus off-site WAL and base backups).
- **Files on fixed NAS folders** (`/volume1/Artzima/paperless/{data,media,consume}`, static PVs,
  `Retain`), not dynamic PVCs. The documents must stay findable on the NAS by path, independent of
  any cluster. NFS has no inotify, so the consume folder is polled every 30 s.
- **Backup:** the nightly `document_exporter` is Paperless' own portable format (documents plus all
  metadata), restorable into any fresh install with `document_importer`. It runs inside the live
  container (its wrapper needs the s6 environment) through `kubectl exec`, from a CronJob whose
  ServiceAccount may only exec into that namespace's pods. It mirrors incrementally;
  history comes from the off-site restic copy of the export folder.
- **API access for Headquarters (G.A.R.T.H.):** a per-user token, created by the operator for a
  dedicated least-privilege user and kept in HQ's credential store. This repo never sees it, so
  rotating or revoking it is a Paperless action, not a deploy.
- **Trade-off:** the Paperless container starts as root (s6 init, then drops to uid 1000 and chowns
  its folders). It is the one app here that isn't non-root from the first process.

## Off-site backups: Backblaze B2

Details, schedules and restore runbooks: [backups](backups.md).

- **One provider, three buckets, three keys.**
  - **Buckets:** `tofu/backblaze` creates private, SSE-B2 encrypted buckets with lifecycle rules.
    B2 keeps every version, and a delete only hides a file, so purging hidden files is part of
    retention.
  - **Keys:** one application key per bucket, scoped to that bucket alone, with no key or bucket
    management. Each key is written into Infisical for its one consumer.
  - **The only manual Backblaze secret** is the key OpenTofu uses to manage buckets and keys. It is
    read ephemerally, never stored in state.
  - **Buckets have `prevent_destroy`.**
  - `tofu test` (mocked) asserts that buckets are private and encrypted, keys are single-bucket,
    and each key lands at the right Infisical path.
- **Postgres: the CNPG Barman Cloud plugin**, which is CNPG's current way to back up to object
  storage. The in-tree `barmanObjectStore` is deprecated and removed in CNPG 1.32.
  - **What it gives:** continuous WAL plus nightly base backups, so point-in-time recovery within
    `backup_pg_retention`.
  - **One `ObjectStore` per cluster;** credentials reach labelled namespaces through one
    ClusterExternalSecret.
  - **On B2:** the AWS checksum env vars are set on the sidecar, as the plugin docs recommend
    for non-AWS S3.
- **Volumes and NAS folders: VolSync with its restic mover, not hand-written restic/Kopia CronJobs.**
  - **Maintained:** VolSync is actively maintained (backube, 0.17.0 in October 2026), and restic is
    the most widely used open-source backup tool with S3 support.
  - **Declarative:** one small `ReplicationSource` per volume, generated from the same list in
    `backups.yml`. VolSync handles scheduling, `forget`/`prune`, the restic cache, status and
    metrics. It has a declarative restore (`ReplicationDestination`, including `restoreAsOf`).
  - **CronJobs would mean re-implementing that per volume:** a script, locking, repository init,
    cache and status.
  - **Why not Kopia:** it is a fine engine, but upstream VolSync has no Kopia mover. Its CRDs
    list rclone, restic, rsync, rsync-TLS and syncthing. Plain Kopia CronJobs have the same
    do-it-yourself cost.
  - **Restore without Kubernetes:** the restic CLI can still restore everything.
  - **Copy method:** `Direct`. The mover mounts the live NFS volume, which needs no snapshots and
    works for static PVs (Paperless).
- **PBS: an S3 datastore.** PBS 4.2 made S3-backed datastores fully supported. A local sync job copies
  the local datastore into the B2-backed one, which keeps its own prune/GC history, so local mistakes
  are not mirrored. The alternatives were a second PBS off-site (more hardware) or rclone of the
  datastore directory (not consistent, no dedup awareness).
- **NAS media and personal files: restic on the NAS (Backrest).**
  Ansible manages its configuration, schedules, checks and alert hooks.
  - **Why on the NAS:** restic runs **on the NAS itself**, not in the cluster, so the most
    irreplaceable data keeps being backed up while the compute hosts are unavailable. It needs
    nothing but Docker on the NAS and B2.
  - **Why Backrest:** it is a maintained restic front-end (v1.14, November 2026) with a scheduler,
    retention, prune and check policies, hooks (Shoutrrr, healthchecks.io) and a restore UI. Its
    config is plain JSON, so the repo templates it (Ansible role `nas_backup`).
  - **Why restic:** client-side encryption with its own password, deduplication, upload limits,
    and restores that work without Backrest or the NAS.
  - **Bucket:** a dedicated bucket with a single-bucket key (`tofu/backblaze`), separate from the
    cluster's restic bucket and password, so neither side's credentials open the other's backups.
  - **Shares are only ever read:** they are bind-mounted **read-only**. Backrest writes only inside
    `/volume1/Artzima/backrest`, and restores go to its `restore/` folder; copying files back is a
    human decision.
  - **Missed runs** are caught by healthchecks.io (a dead-man's switch, one check per plan), and
    errors by a Shoutrrr URL. Backrest 1.14 has no plain webhook action, so Headquarters is reached
    through Shoutrrr's `generic+http://…` with a body template in HQ's JSON format. The NAS is not
    on the tailnet: since 2026-11-27 it posts to `k8s/apps/nas-alert-relay`, an nginx on the k8s API
    VIP (lab LAN only, `externalIPs`) that forwards to HQ through `hq-egress`. Chosen over putting
    Tailscale on the NAS (UGOS changes, one more device key) and over a public route (the token
    would be the only guard). Cost: NAS failure alerts need the cluster up; healthchecks.io covers
    missed runs either way.
  - **The migration is manual and verified first:** upload to completion, `restic check`, test
    restores, and only then retire the UGOS job and delete its B2 data. The temporary double
    storage cost is accepted. `existing` (the UGOS job) and `off` stay as options.
  - **NAS retention in Backrest (2026-11-28; until then a separate `backrest-maint` container).**
    Backrest now forgets per plan (7 daily, 4 weekly, 12 monthly) after each successful backup and
    prunes weekly (Sat 06:00 NAS time), using the same B2 key as its backups.
    - **Why:** the container's weekly `restic forget --prune` failed on its first run
      ("repository is already locked by … backrest-artnas"): restic waits 0 s for a lock, and the
      multi-day first upload held it. Two schedulers on one repo always race like this. Backrest
      runs one operation per repo at a time, so its own prune queues behind a backup.
    - **The key question, checked before the change:** the old design said "a compromised Backrest
      can't delete". On B2 that was never what the key split did. The `artzima-nas-backup` and
      `artzima-nas-maint` keys have the **same** capabilities (checked live with
      `b2_authorize_account`: listBuckets, listAllBucketNames, readBuckets, listFiles, readFiles,
      writeFiles). Neither has `deleteFiles`, `bypassGovernance` or `writeFileRetentions`, so
      neither can remove a file version or shorten a lock. Both can **hide** files (restic's
      deletes), so the backup key, too, could always make snapshots disappear from restic's view.
      Bucket `artzima-nas` has Object Lock, governance mode, 30 days (also checked live).
    - **What that means for a compromised NAS (unchanged by this decision):** with the NAS key and
      the restic password, an attacker can forget every snapshot and hide every file. Nothing is
      destroyed at once: versions younger than 30 days stay until their lock ends, and the lifecycle
      rule purges a hidden version only `b2_days_hidden_to_deleted` (7) days after the hide (never
      during its lock). So the guaranteed window to notice and roll back (restore hidden versions,
      `restic check`) is **7 days**, or the rest of the lock for recent data. Moving retention into
      Backrest changes who *usually* hides (Backrest instead of a container next to it, on the
      same NAS, with the same password and an equivalent key), not what an attacker can do.
    - **What it costs:** the separation of duties is gone in name too. A forget/prune bug in
      Backrest now runs with the key it already had. The maintenance key is no longer on the NAS
      (one secret fewer there). It stays in Infisical and B2, so `tofu/backblaze` and its tests are
      unchanged.
    - **Rejected:** `--retry-lock` on the container (the first upload holds the lock for days, and
      it would still race normal backups); making the keys really differ (B2 has no capability
      that allows "hide" but not "upload", so a backup key can't be made weaker than this).
      Stronger protection would mean a longer Object Lock or a longer `b2_days_hidden_to_deleted`
      (more storage cost), or a second copy elsewhere. Those are options for later, not part of this change.

## Disaster recovery (total loss)

Runbook: [disaster recovery](disaster-recovery.md).

- **Everything needed to rebuild is off-site:** GitHub (code), Infisical (secrets), Backblaze B2
  (data), Cloudflare and Tailscale (edge, admin access). Plus a printed or offline **emergency
  kit** for what can't live in those: Infisical's own recovery, the restic passwords, a read-all
  B2 key, and the accounts' recovery codes. `emergency-kit.yaml` lists them by name, and
  `make emergency-kit` checks rotation dates, never values.
- **Pause switches, because the most dangerous moment of a restore is the first backup after
  it.** A rebuilt cluster or NAS would otherwise back up its still-empty volumes into the
  existing restic repositories, and retention would then gradually forget the last good
  snapshots. `backup_volsync_paused` (VolSync `spec.paused`) and `nas_backup_paused` (Backrest
  schedules disabled) are set before the rebuild and cleared after verification. Restores pick
  snapshots **before** the disaster (`restoreAsOf`, explicit snapshot IDs), never a blind "latest".
- **CNPG restores into a new `serverName`,** so a recovered cluster never writes into the
  archive it was restored from.
- **Lost OpenTofu state is expected:** it lived on the workstation. The Backblaze buckets are
  **imported**, never re-created. The Cloudflare objects are deleted or imported. Everything
  else is new hardware, so fresh state is correct.

## Few touch points, gates and guardrails

- **Five root credentials, everything else derived.** Each extra hand-made secret is one more
  thing to rotate, mistype or lose. The Infisical bootstrap identity, Cloudflare token, Tailscale
  OAuth client, Backblaze admin key and GitHub PAT are the only ones a person creates; OpenTofu
  derives the rest (`tofu/bootstrap`: Tailscale keys, the ESO identity; `tofu/backblaze`; the
  tunnel), and `make gen-secrets` creates random values directly in Infisical. Rejected: a
  password-generator step on the workstation (values would pass through a terminal or file), and
  Infisical's own secret generation (not available as code on the free plan).
- **Gates:** `make preflight` (keys, MACs, disk serials, NAS) before anything changes; every apply
  shows a plan and needs `yes` (`scripts/confirm.sh`, `AUTO_APPROVE=1` for automation). Ansible's
  "plan" is the host + task list; a real `--check` dry run is available but not the default,
  because many tasks depend on earlier ones (packages, users) and report misleading failures.
- **Guardrails:** the answer server installs only onto a disk selected by serial
  (`filter-match = "all"`), never "the first disk"; `prevent_destroy` on buckets, tunnel and DNS;
  PVs Retain (one documented scratch exception for restore tests); B2 keys without `deleteFiles`,
  Object Lock (governance) and separate maintenance keys, so a stolen backup key can hide but not
  destroy history. Governance, not compliance mode: a person with the account can still fix a
  mistake; compliance mode would lock even the owner out for the whole period.
- **Self-checks over trust:** monthly restore tests that actually restore (restic `--verify`, CNPG
  recovery into a scratch cluster) and alerts to ONE webhook, so Headquarters can be the single
  inbox later.


## Tripwire instead of a honeypot (2026-11-29)

- **Decision:** a quiet internal tripwire (decoy listeners on the lab LAN plus planted canary credentials), not a
  public honeypot. The home has no open ports and only the app names are in certificate logs, so a public
  honeypot would only invite traffic that does not exist today. The realistic threat is something already
  inside, and a tripwire sees exactly that with almost no false positives. See [tripwire](tripwire.md).
- **Tool:** about 150 lines of stdlib Python on the python image the cluster already runs (pinned by digest),
  chosen over OpenCanary/Cowrie: no new image to trust, no emulation code that parses attacker input, and the
  decoy needs no credentials. A medium-interaction honeypot (real SSH key exchange, to see which key was
  offered) would catch more but adds a large attack surface for little gain here.
- **Alert path:** HQ's existing lab webhook; the generic `{source,name,key,...}` format was already supported, so
  HQ did not change.
- **Known gap (closed 2026-11-30, see below):** NetworkPolicy was not enforced (flannel).

## Egress wall for the tripwire (2026-11-30)

- **Decision:** run `kube-network-policies` (SIG Network, v1.1.3, NFQUEUE + nftables, digest-pinned, Flux-managed)
  beside flannel to enforce NetworkPolicy, and tighten the tripwire policy to CoreDNS:53 + the hq-egress proxy pod:4800.
- **Why this:** it does not replace or restart the CNI, needs no Talos change or reboot, only diverts pods that a
  policy selects, and fails open (`--fail-open=true`), so a crash cannot take the network down. Alternatives:
  replacing flannel with Cilium/Calico (invasive, interrupts cluster networking: ruled out); Canal/Calico
  policy-only (more moving parts, a CNI-level change); moving the notifier out of the decoy pod (more parts and
  still no wall). The tool has no namespace scoping or dry-run, so the existing flux-system policies were reviewed
  first (all-egress, same-namespace/8080/9292 ingress: harmless) and the rollout was staged on one Flux-free node.
- **Cost:** any new NetworkPolicy is now really enforced; Flux Services on port 80 are no longer reachable from other
  namespaces (unused). The decoy and notifier share a network namespace, so the decoy also keeps the alert path.
- **Undo:** `kubectl -n kube-system delete ds kube-network-policies` (instant, tested); permanent removal in
  [tripwire](tripwire.md#the-egress-wall).

## AdGuard Home: tried and removed (2026-11-29 – 2026-12-01) — brought back the same evening, see below

AdGuard Home was added 2026-11-29 as an extra LAN resolver (Flux app, DNS on the k8s API VIP port 53, tailnet-only UI)
plus one DNS door on the Firewalla so home-side devices could reach it, and removed 2026-12-01 at the operator's
request: device-by-device DNS is not useful to him. What it taught: the Xfinity gateway cannot hand out DNS by DHCP, so
a household-wide switch would need his own DHCP server; without that, every device has to be pointed at it by hand, and
the Firewalla redirects routed port-53 traffic to itself, so only same-segment lab devices reach the VIP directly.
Removed: the app, namespace and secrets in the repo, and the Firewalla rules (script, cron fragment, six iptables
rules). Left on purpose: the NAS folder `k8s/adguard` (PVC was `Retain`) and the Infisical keys. Bring it back with
`git revert` of the removal commit; the Firewalla door is the script from commit `23eb183`.

## The Gameroom: public, its own accounts, no Access (2026-12-01)

- **Decision:** publish the operator's board-game site at `gameroom.<domain>` through the tunnel with **no
  Cloudflare Access**. The app (DevArtech/the-gameroom) now has its own accounts: one owner from the pod's
  environment, enrollment and open/closed switches that start closed, the developer console owner-only (checked
  per event, not by display name), per-IP/username sign-in backoff, socket and spectator caps, CSP. The first
  investigation recommended Access with email codes because the app then had no accounts at all; the operator
  chose the app's own sign-in once it existed, so friends need no email code.
- **Image:** built by the game repo's own Actions into a private GHCR package (no new credential; the cluster's
  `read:packages` PAT already reads it), pinned by `<sha>@sha256:<digest>`, bumped by hand at a quiet time:
  every restart ends the live games, and Renovate cannot read private GHCR packages here.
- **Owner secret:** the plain password stays in `/operator`; `make gen-secrets` derives the app's scrypt hash
  once (new recipe `gameroom-scrypt-of:`, unit-tested against the app's test vector) and a username copy
  (`copy-of:`), the same pattern as Vaultwarden's Argon2 token. Generated once because a changed hash signs
  the owner out everywhere.
- **State:** SQLite on an `nfs-artnas` PVC (Retain) with journal mode DELETE (NFSv3: no WAL), one replica,
  one connection; nightly VolSync/restic to B2 at a quiet hour. Not CNPG: the app only speaks SQLite.
- **Wall:** ingress only from Traefik, egress only DNS.
- **Undo:** [gameroom](gameroom.md#undo).

## Downtify as Lidarr's fallback (2026-12-01)

- **Decision:** run Downtify 3.14.0 (tailnet only) in `media`, plus a CronJob that files the songs Lidarr can't
  find into the music library: [downtify](downtify.md).
- **Why this shape:** Downtify gets **no** access to the library (staging emptyDir only), so a bug or a malicious
  page can't touch existing files. A separate, stdlib-only Job does the copy, with create-if-absent hard links
  (never overwrite), a sha256 manifest with undo, a per-run limit, a ConfigMap kill switch and a daily
  schedule that only acts on monitored Lidarr wants and skips anything the library has in any version. Deezer metadata, not YouTube titles, decides what a file is called and tagged.
- **Security controls** (from the review in [downtify](downtify.md#security-review-2026-12-01-release-3140)): the
  built-in `admin`/`downtify` login is replaced by a guard sidecar before the pod is Ready; non-root, read-only
  root filesystem, no capabilities; an egress wall allowing only DNS, its own DB and TCP 443 to public IPv4 (written
  as an allow-list of public blocks, because the public-repo guard rejects private literals; a lint test proves
  it equals "all IPv4 minus private, CGNAT, loopback, link-local, multicast"); its own CNPG cluster and role, not
  arr-db's.
- **Image:** upstream's GHCR build pinned by digest rather than our own build in artzima-images: same author,
  exact reviewed bytes, no extra CI to maintain (ours is not visible from the workstation).
- **Cost/limits:** lossy (YouTube Music AAC/Opus, kept unconverted); against YouTube's terms (accepted by the
  operator for his own library); Lidarr's wanted list only feeds it for **monitored** albums.
- **Undo:** [downtify](downtify.md#kill-switch-limits-undo).

## Budgeteer: tailnet only, SQLite on NFS with daily snapshots (2026-12-01)

- **Decision:** run the operator's household budget (DevArtech/budgeteer, real financial data) **tailnet only** at
  `http://budgeteer` (Tailscale operator), like Paperless: no `/apps.yaml` entry, no Traefik route, no tunnel.
  Image: private `ghcr.io/devartech/budgeteer` built by the app repo's own Actions (checks first, refuses to publish
  unless repo and package are private), pinned by `<sha>@sha256:<digest>`, bumped by hand.
- **First start:** the app has no setup token; the first visitor becomes admin. Accepted because only tailnet
  devices can reach it and a stranger winning the race gets an empty household (the operator would see "already set
  up" and reset it). The operator creates the household right after the deploy; nobody else did it for him.
- **State:** SQLite on an `nfs-artnas` PVC (Retain), one replica, journal mode DELETE (new app setting
  `BUDGETEER_DB_JOURNAL`; NFSv3 has no WAL shared memory). CNPG was not an option (the app is SQLite-only). Because
  VolSync copies a live file, the app now writes a consistent daily `VACUUM INTO` copy (`BUDGETEER_SNAPSHOTS=7`) that
  the nightly backup carries.
- **Sealing key:** `BUDGETEER_SECRET` from Infisical (`make gen-secrets`, base64:48), not a key file on the PVC, so
  a stolen backup cannot unseal the stored bank/mail/Paperless logins.
- **Paperless:** an ExternalName Service `paperless` in the budgeteer namespace makes `http://paperless` mean the
  in-cluster Paperless in the pod and the tailnet Paperless in the browser, so the server address and the receipt
  links agree, and Paperless's ALLOWED_HOSTS needs no change.
- **Wall:** in only from its Tailscale proxy; out only DNS, the Paperless pod on 8000, and public IPv4 on 443/993.
  NetworkPolicy cannot match SimpleFIN's or Gmail's host names, so 443/993 are open to the public internet (never
  LAN, NAS, nodes, pods, the API or the tailnet). Webhooks: https on the internet only until a rule is added.
- **Undo:** [budgeteer](budgeteer.md#undo).

## Budgeteer public, only behind Cloudflare Access (2026-12-01, later the same day) — SUPERSEDED, see below

- **Decision:** the operator's fiancée is not on the tailnet, so Budgeteer also gets `https://budgeteer.<domain>`
  through the tunnel, **only** behind Cloudflare Access (email one-time PIN) for exactly two addresses kept in
  Infisical `/settings/CLOUDFLARE_ACCESS_EMAILS_BUDGETEER`. Budgeteer's own login stays the second layer, and the
  tailnet Service stays the operator's own way in.
- **New `/apps.yaml` value `access: required`.** tofu/cloudflare publishes such an app (DNS record, tunnel rule)
  only together with its Access app and policy, and skips it with a warning while its email key is empty. It is in
  code because any task may run `make cf-apply` (the Gameroom task did, the same day): a process rule alone would
  not stop one of them from publishing a financial app with an open first-run page. Unit-tested (tofu tests:
  skipped without emails; published with exactly the key's addresses, no domains from the optional list).
- **First-run page:** `setup_paths: [/setup, /api/setup]` answers 403 through the tunnel, so even past Access the
  public host can never create the household; the operator creates it over the tailnet first.
- **https:** no fixed `ORIGIN`. Instead `PROTOCOL_HEADER=x-forwarded-proto`, and the app now sets the cookie's
  `Secure` flag from the real scheme (X-Forwarded-Proto, else ORIGIN's). A fixed https ORIGIN would have broken
  the tailnet's plain-http login, because browsers drop `Secure` cookies over http.
- **Not in code:** the One-time PIN login method. The API token lacks the "Access: Organizations, Identity
  Providers, and Groups" permission; turning it on is one dashboard click, as for any Access app here.
- **Undo:** [budgeteer](budgeteer.md#undo).

## Budgeteer public with its own login, admin pre-seeded (2026-12-01, final)

- **Decision (operator, 17:20):** `https://budgeteer.<domain>` through the tunnel with **no Cloudflare Access**
  ("the app's financial access is read only"); Budgeteer's own login is the gate. Replaces the Access plan above
  before it was applied: the `access: required` tofu logic was removed again (nothing used it), nothing was ever
  created at Cloudflare for it.
- **The first-run window is removed in the app, not raced:** Budgeteer `0889a8b` seeds the household and its admin
  at the first start of an empty database from `BUDGETEER_HOUSEHOLD_NAME`, `BUDGETEER_ADMIN_NAME` and
  `BUDGETEER_ADMIN_PASSWORD_HASH` (the app's own `scrypt$16384$<salt>$<key>`), and answers 404 for setup while
  any of them is set (503 if they are wrong). Same pattern as the Gameroom owner: the operator keeps the password
  in `/operator`; `make gen-secrets` stores name copies and a hash once (`budgeteer-scrypt-of:`, test vector shared
  with the app's tests). Unlike the Gameroom, an existing household is never re-seeded, so the password can be
  changed in the app.
- **Kept:** `setup_paths: [/setup, /api/setup]` (403 through the tunnel) as a second lock; the tailnet Service;
  the egress wall (ingress now from Traefik too).
- **Residual risk accepted:** online password guessing against a public login (per-name throttle only, no 2FA in
  the app). Mitigation if needed later: Cloudflare Access or a Cloudflare rate-limit rule on `/api/login`.
- **Undo:** [budgeteer](budgeteer.md#undo).

## AdGuard Home back, for the whole home network via the ASUS (2026-12-01, evening)

- **Decision (operator, 20:25):** bring AdGuard Home back now that an ASUS router runs the home network (the
  Xfinity gateway is in bridge mode, the Firewalla's WAN port is an ASUS client with a reserved address). The
  ASUS's WAN DNS 1 is the Firewalla's WAN address, which forwards DNS to AdGuard in the lab; WAN DNS 2 is
  AdGuard's public resolver, so the house **fails open** (still filtered, by AdGuard's public service) when the
  lab is down. One router setting covers every home device; the earlier per-device problem is gone.
- **How:** `git revert` of the removal (b99bf99), app unchanged: same PVC folder on the NAS, so the config,
  upstreams and lists are the 11-29 ones. Image pin now `v1.0.0@sha256:…` (tag + digest) so Renovate can
  propose stable releases; v1.0.0 is still the newest stable. The Firewalla door is the 11-29 script with the
  new WAN address, plus `--ctorigdst` (the forward allow matches only flows DNATed from the WAN address, so
  traffic routed straight at the lab VIP is still dropped) and an `off` that deletes by rule number.
- **Kept on purpose:** the Firewalla's own upstream DNS (Quad9/Cloudflare) and the lab's DHCP DNS: the lab never
  depends on AdGuard. The tripwire canaries and decoys are untouched; the egress wall policy is the 11-29 one.
- **Applied safely:** iptables backed up first; the door was first applied with a self-revert timer, tested from
  the home side (DNS works, other ports and direct lab routing closed), then made persistent (post_main.d +
  cron every minute and at boot).
- **Undo:** [adguard](adguard.md#roll-back-and-undo): the ASUS setting, then the door (`… off`), then `git revert`
  of the commits.

## The home router swap: ASUS and a bridged Xfinity (2026-12-01)

- **Decision (operator):** an ASUS RT-BE59 is the home router (home subnet, DHCP, Wi-Fi). The Xfinity XB8
  gateway is in bridge mode (modem only, Wi-Fi off). The Firewalla stays the lab router in router mode; its WAN
  port is cabled to an ASUS LAN port.
- **Why:** the Xfinity gateway cannot hand out DNS, so a whole-home DNS filter was impossible
  ([AdGuard](#adguard-home-back-for-the-whole-home-network-via-the-asus-2026-12-01-evening)).
- **Effects:** the Firewalla WAN address is now an ASUS reservation (the WireGuard endpoint and the AdGuard door
  depend on it); the old Xfinity reservations for lab machines are obsolete; the DGX Spark cable port and the
  Bambu printer are reserved in the ASUS. Public apps and the lab are unchanged: still no port forwards, double
  NAT (ASUS + Firewalla).
- **Cost:** one more device on the home path. If the ASUS dies the whole home loses internet until the
  rollback ([disaster recovery P6](disaster-recovery.md#p6-home-network-rollback-asus-down-or-replaced)).
- **Docs:** [home network](home-network.md). **Undo:** that rollback runbook, or `git revert` for the docs.

## AdGuard runs without the NAS because DNS must outlive it (2026-12-02)

- **Decision (operator, 22:22, before a NAS disk swap):** AdGuard Home keeps nothing on the NAS. Its PVC on
  `nfs-artnas` is gone; config, lists, stats and query log live in an `emptyDir` on the node, and the config is
  written from git at every pod start (the seed init container, now unconditional).
- **Why:** the whole house uses AdGuard as DNS 1 (ASUS → Firewalla door → VIP:53). With the NAS off, the pod hung
  on NFS I/O but kept port 53 open, so every home query waited for DNS 1 to time out before the ASUS tried DNS 2.
  The NAS has its own maintenance (disk swaps, rebuilds, reboots); home DNS must not follow it.
- **Trade-off:** stats, the query log (both now 24 h), UI logins and changes made in the UI are lost when the pod
  is replaced. Lasting changes go in `k8s/apps/adguard/AdGuardHome.yaml`. The live config was compared with git
  before the switch: no UI-only rules, clients or lists existed, so nothing was lost. Rollouts are now
  `RollingUpdate` with `maxUnavailable: 0` (the old pod answers until the new one is Ready); `replicas` stays 1.
- **Not changed:** Service, VIP, ports, NetworkPolicy, resources, the Firewalla door, the ASUS, Cloudflare. The old
  NAS folder `k8s/adguard/adguard` stays as a backup.
- **Undo:** [adguard](adguard.md#storage-no-nas-since-2026-12-02): one `git revert`, which re-attaches the same NAS folder.

## Tailscale 1.106 for the post-quantum handshake (2026-12-04)

- **Decision (operator, 15:42):** every Tailscale node we run moves to the newest stable release, 1.106.4.
  Tailscale 1.106.3 (stable, 2026-12-02) adds ML-KEM-768 (Noise IKhfs) to WireGuard handshakes, against
  "store now, decrypt later". 1.106.4 (2026-12-03) shows it. Both ends of a tunnel need 1.106 or later. Older
  peers fall back to the classic handshake, and no setting is needed.
- **Done:** the lab operator and all 13 proxies (chart 1.106.4: operator first with the proxy image held at
  v1.104.7 for one commit, then the proxies), ts-router-1 and ts-router-2 (`apt-get install --only-upgrade
  tailscale` inside the LXC; the package restarts `tailscaled`), and the admin Windows workstation
  (`tailscale update --yes`; MSI install). The DGX Spark needs the operator's sudo.
- **Chart note:** 1.106 drops the shared `proxies` Role. The operator now creates one ServiceAccount and Role per
  proxy, so every proxy restarted once on the operator bump. An operator older than 1.106 cannot update
  ProxyGroup StatefulSets that 1.106 created. We have no ProxyGroups.
- **How to see it:** `tailscale status --verbose` prints `hybrid-pq` on the peer's line. `tailscale status --json`
  shows `"Protocol": "wg-v1-ts-pqh-v1"` (the classic handshake shows `"wg-v1"`). The field is filled only after a
  WireGuard handshake. A plain `tailscale ping` (disco) is not enough; `tailscale ping --tsmp <peer>` or real
  traffic is. Observed on 2026-12-04: router ↔ proxy, proxy ↔ workstation, and workstation ↔ phone.
- **Undo:** `git revert` of the two chart commits (lab). Routers: `dpkg -i
  /root/ts-rollback/tailscale_1.104.7_amd64.deb` in the LXC. Workstation: the signed 1.104.7 MSI kept in its
  Downloads folder (`tailscale-rollback`).

## Minecraft Java on Paper (2026-12-06)

Run the upstream Paper stable build on the digest-pinned itzg Java 25 image. One JVM with
a 5 GiB G1 heap fits the shared Talos nodes and preserves the usual Paper plugin ecosystem.
Keep admission on the tailnet with online-mode authentication and an initially empty whitelist.
Use the retained NFS class available in the lab and make a coordinated RCON backup before
uploading each new archive to B2. [Minecraft operations and recovery](minecraft.md).

## Film series sort by release year through ForcedSortName (2026-12-24)

- **Decision (operator):** films of a series are listed by release year, not alphabetically.
- **How:** Jellyfin's ForcedSortName `<series> <year> <title>`, series membership from Radarr's TMDb
  collection, only for 2 or more films in the library; a nightly CronJob keeps it so.
- **Not collections:** a BoxSet is its own entry and does not reorder the Movies grid; folding films into it
  needs a server setting (off) and shows one tile per series.
- **Not locked:** Jellyfin has no lock for the sort title; the nightly run repairs it.
- **Gaps:** links TMDb does not make are not invented; the operator can add them (`ASSIGN`).
- **Undo:** [series-sort](series-sort.md#undo).

## Unfinished re-encodes live outside the Jellyfin library (2026-12-25)

- **Problem:** media-keyframe-compat built `<stem>.tmp-kf.<ext>` beside the original; a library scan during
  the encode listed it as a second copy of the film.
- **Decision:** temp and failed outputs go to `data/keyframe-compat/work/`: same NAS volume and pod mount as
  the library (the swap stays an atomic rename), not mounted in the Jellyfin LXC. No cross-volume copy
  (`mv --no-copy`), no fallback to the film's folder.
- **Not a Jellyfin ignore rule:** the library options of 12.4 have no ignore pattern, and with the files out
  of Jellyfin's reach none is needed.
- **Undo:** `git revert` of this commit. [keyframe-compat](keyframe-compat.md).

## Nations: public, invite code, released by its own script (2026-12-30)

- **Decision (operator):** the browser game moves from the workstation to the lab at `nations.<domain>`, with **no
  Cloudflare Access**, since friends join from outside. Its own accounts are the gate; a new account needs an
  invite code from Infisical. The app limits logins, sign-ups and all requests per client address
  (`CF-Connecting-IP`, trusted because only Traefik reaches the pod).
- **New accounts closed (operator, the same day):** `NATIONS_SIGNUP: closed`, until the operator says otherwise. The invite
  code stays, for when they open ([nations](nations.md#open-or-close-new-accounts)).
- **State:** two JSON files on an `nfs-artnas` PVC, each replaced whole; one replica, `Recreate`. Not a database: the
  server keeps the world in memory and is its only writer.
- **No start on an empty volume:** a lost or unmounted volume must not quietly become a new world that is then backed up.
- **Releases:** other apps' pins are changed by hand; this one changes several times a day, so the game's release script
  commits the one `tag:` line here, after its tests and a copy of the world, checks the public address and puts
  the old pin back if the new one does not answer. Git stays the only source of what runs.
- **Undo:** [nations](nations.md#undo).
