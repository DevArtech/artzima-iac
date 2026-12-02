# Tripwire: a quiet internal alarm

Added 2026-11-29 at the operator's request. **Mechanism only**: where things are planted, their names, the
bait addresses and the ignore list are private (see [Private parts](#private-parts)).

## Why internal, not a public honeypot

The home network has no open ports and only the published app names appear in certificate logs, so there is
nothing for the internet to find. The risk worth watching is someone (or something) already *inside*: a
compromised laptop, container or tailnet device looking around. A tripwire costs little and has almost no false
positives, because nothing legitimate ever touches it.

## Parts

| Part | What | Where |
|---|---|---|
| Decoy | Three fake listeners (SSH banner, SMB port, a web "admin" page) in one stdlib Python container. It reads a few hundred bytes, never stores passwords or request bodies, never executes or forwards anything, and holds no credentials. | `k8s/apps/tripwire/decoy.py` |
| Notifier | Sidecar on `127.0.0.1` in the same pod. The only holder of the HQ webhook URL. De-duplicates, drops known scanners, posts to HQ. | `k8s/apps/tripwire/notifier.py` |
| Canaries | Fake credentials/URLs planted on machines. Each is unique and random, worthless on every real system, and points at the decoy's web port. Using one is an alert of a higher class than a plain connection. | private list |
| Alert path | The existing one: notifier → `hq-egress` (Tailscale proxy) → HQ `/hooks/lab/<token>`, the same webhook Alertmanager, Flux and Backrest use. HQ was not changed. | [`backups.md` "Alerts"](backups.md) |

The decoy pods run on every node; the Service answers on the **k8s API VIP** on the lab LAN only
(`externalIPs`, `externalTrafficPolicy: Local` so the connecting address is the real one), like `nas-alert-relay`
and [AdGuard Home](adguard.md) (port 53; since 2026-12-01 the home network reaches only that port 53 through a
DNS-only Firewalla door, never the decoy ports: tested from the home side).
No route, no tunnel, no Traefik rule, no tailnet publication, nothing on the Firewalla/WAN. The namespace and
every resource name come from the private cluster-vars (`tripwire_name`), so `kubectl get ns` does not say what
it is.

## What a touch does

A connection to a decoy port, a request to the web page, or use of a canary produces one HQ notification
(`warning`: it pushes) with source address, what was touched, and the time. Rules, in the notifier:

- one alert per source per 10 minutes, counted separately for plain touches and canary use (so a canary
  credential is never hidden behind an earlier port scan); HQ also de-duplicates on the same key;
- at most 10 alerts per hour from the whole tripwire, then one "many sources" alert and silence until the hour
  ends (a sweep cannot produce hundreds of pushes);
- sources in `tripwire_ignore` (known lab scanners, e.g. the firewall) are logged, not alerted;
- everything is also in the pod log (`kubectl -n <name> logs ds/<name> -c decoy`), unsuppressed.

Free text from the client (HTTP path, SSH banner) is reduced to a short `[A-Za-z0-9._/:=-]` string before it
reaches an alert, because alert text can be shown to other tools. Canary ids and fake access-key ids are public
identifiers, not secrets, and are shown; passwords, tokens and bodies are never read into an event.

## Limits (be honest about them)

- **The wall is policy, not isolation.** The decoy and notifier share one pod network namespace, so the egress
  wall (below) applies to both; the notifier needs the alert path, so the decoy has it too. A compromised decoy
  could still POST to the HQ proxy port (4800, which answers 401 without the token). Other containment: restricted
  Pod Security, non-root, read-only root filesystem, no capabilities, no service-account token, no secrets in the
  decoy container, a stdlib-only listener that executes nothing, tight resource limits.
- A canary only fires when someone *uses* it. Reading a file is not detected.
- It only sees traffic that reaches the VIP; an attacker who never touches it is not caught. It is a tripwire,
  not a detector.

## The egress wall

flannel does not enforce NetworkPolicy, so `egress-alert-only` was only documentation. Since 2026-11-30 it is
enforced by **kube-network-policies** (Kubernetes SIG Network, `sigs.k8s.io/kube-network-policies`, v1.1.3, image
pinned by digest): `k8s/infrastructure/controllers/kube-network-policies.yaml`, a DaemonSet in `kube-system`
managed by Flux. It runs *beside* flannel (no CNI change, no node or pod restarts, no Talos change): it adds its own
nftables table and answers NFQUEUE verdicts for pods that at least one policy selects; other pods are not
diverted. `--fail-open=true`: if the DaemonSet dies, traffic is accepted, so the failure mode is "wall down",
never "network down". The Talos kernel already has NFQUEUE built in.

The policy allows the decoy pod (and any pod in its namespace) to reach only CoreDNS pods on port 53 and the
`hq-egress` Tailscale proxy pod on TCP 4800. Everything else times out: other pods, Service ClusterIPs, the API
server, nodes, the LAN gateway, the internet. Ingress is not restricted (clients still reach 22/445/8080).

**What else is now enforced.** The tool cannot be scoped to one namespace, so the three `flux-system` policies
started working too. Reviewed beforehand: `allow-egress` allows all egress; ingress to Flux pods is allowed from
Flux's own namespace, from any namespace on port 8080 (Prometheus scraping) and on 9292 for
notification-controller (webhooks). Nothing else reaches Flux: only effect seen is that Flux Services on port 80
are no longer reachable from outside `flux-system` (nothing uses that). Kubelet probes and root-owned node traffic
bypass the queue. After rollout: all Kustomizations and HelmReleases Ready, Prometheus 42/42 targets up including
Flux, Sonarr, Radarr, Seerr, Vaultwarden, Grafana, Jellyfin Service and the NAS alert relay answering as before.

**Staged rollout used** (repeat for a new version): apply with `nodeSelector kubernetes.io/hostname: talos-2` (no
Flux pods there), prove the wall from a scratch pod in the tripwire namespace, then all nodes and re-check Flux and apps.

**Proof run (scratch pod in the tripwire namespace, from each node):** DNS resolved; hq-egress:4800 open; TCP to
another pod IP (same and other node), a Service ClusterIP, the API server ClusterIP and VIP:6443, all three node IPs
(kubelet 10250, Talos 50000), the lab gateway (80, 53), CoreDNS pod port 9153 and 1.1.1.1:443 all timed out. A
`[TEST]` event from the LAN to VIP:22 got the decoy's banner and reached HQ as info.

**Undo the wall** (under a minute, tested): `kubectl -n kube-system delete ds kube-network-policies` removes
enforcement immediately (policies stay in the cluster, unenforced as before; apps unaffected). Re-enable:
`flux reconcile ks infra-controllers` (or `kubectl apply -f k8s/infrastructure/controllers/kube-network-policies.yaml`).
Permanent: delete that file and its line in `k8s/infrastructure/controllers/kustomization.yaml`, push.
Note: a Flux-managed delete is reverted by Flux unless you also suspend `infra-controllers` or push the removal.

**Caveats.** New pods can bypass the queue for a moment until the enforcer learns their IP (upstream issue; NRI
mitigates it). A new NetworkPolicy anywhere is now real: test it. Upgrades: bump the tag and digest, stage on one node.

## Self-test

An optional Secret `test` (key `token`, created by hand in the tripwire namespace, never in git) makes an event
carry `[TEST]` in its title, skip the 10-minute suppression and go to HQ as `info` (recorded in HQ's notification log, no phone push). A test event carries the token as the SSH banner
`SSH-2.0-selftest-<token>` or the HTTP header `X-Selftest: <token>`. Without the Secret, nothing can be
marked as a test.

## Private parts

- cluster-vars (`tripwire_name`, `tripwire_ignore`): `.private/site/ansible/group_vars/all/lab.yml`, rendered by
  `scripts/render.py`; the public fixture uses `tripwire` and an empty list.
- Planted items, bait addresses, self-test token: `~/.local/share/hq-private/tripwire.md` on the HQ machine
  (outside every repo, mode 600). Back it up with the rest of the private material.

## Undo

0. The egress wall is separate: see [Undo the wall](#the-egress-wall); it can stay when the tripwire is removed.
1. Delete `k8s/apps/tripwire/` and its line in `k8s/apps/artzima/kustomization.yaml`, push; Flux prunes the
   namespace, pods, Service and ExternalSecret. (Or `flux suspend kustomization apps` and delete the namespace
   by hand to stop it immediately.)
2. Remove the planted items listed in the private file (each is a marked block or a single file).
3. Delete the hand-made decoy Secret in the cluster listed there, and the `test` Secret if present.
4. Optionally drop `tripwire_name` and `tripwire_ignore` from the private `lab.yml` and the two keys from the
   live `cluster-vars` ConfigMap (unused values are harmless).
