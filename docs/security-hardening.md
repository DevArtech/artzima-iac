# Security hardening (phase 1, 2026-12-03)

Follow-up to the 2026-12-03 security audit (private report; finding IDs B-xx, fix IDs Fxx). One commit per
change, each verified live before the next. **Revert any one of them:** `git revert <commit>`, push, then let
Flux apply it (or apply it the way described in [Flux note](#flux-note-2026-12-03) while the source is broken).

| Fix | Finding | Change | Commit(s) | Check it still holds |
|---|---|---|---|---|
| F1 | B-K1 | Grafana's sidecars read **ConfigMaps in `monitoring` only**; the chart's Secret-reading ClusterRole is gone (namespaced Role `grafana-sidecar-configmaps`) | `72db0e5` | `kubectl auth can-i get secrets -A --as=system:serviceaccount:monitoring:kube-prometheus-stack-grafana` → `no`; Grafana shows its 33 dashboards, Prometheus datasource healthy |
| F2 | B-E1 | Cloudflare Access for **grafana**: prepared, **not applied** (see [Grafana Access](#grafana-access-pending)) | (Infisical only) | after the operator step: `curl -sI https://grafana.<domain>/` → 302 to `*.cloudflareaccess.com` |
| F5 | B-C1, B-K7 | Renovate: `minimumReleaseAge: 3 days`; **no automerge** for cloudflared, Traefik, Vaultwarden, ESO, Tailscale, Flux, CNPG; `pinDigests` for images in plain manifests and app-template values (not in generated files) | `8663425` | `npx --yes --package renovate -- renovate-config-validator --strict` in a temp copy |
| F14 | B-K13 | Traefik chart 42.4.3 = **v3.7.20** (GHSA-3rh5-223h-cpwr, GHSA-42x2-976f-ph52, GHSA-9657-c2gv-wjpj); cloudflared **2026.12.0** pinned by digest | `dfaca5e`, `b1fb8ac` | every public host answers as before; `kubectl -n cloudflared logs` shows 4 registered connections per pod |
| F19 alt. | B-E2 | Budgeteer **`/api/v1` = 403 on the public host** (Traefik, `deny_paths`); `deny_paths` now match case-insensitively and with `//` (also Vaultwarden `/admin`) | `d4c8652` | [docs/budgeteer.md](budgeteer.md#api-tokens-for-garth): public 403, tailnet 401 JSON |
| F25 | B-K4 | ClusterSecretStore `infisical` usable only from the 13 namespaces that sync keys (`conditions.namespaces`). Per-key limits are not expressible with one store | `7d6ade8` | all ExternalSecrets Ready; an ExternalSecret elsewhere fails with `denied by spec.condition` |
| F26 | B-K6, B-K8 | PodSecurity **warn + audit** labels (restricted; baseline where enforce is privileged; nothing newly enforced); `default` ServiceAccounts without a token in 11 app namespaces | `073abda` | `kubectl get ns --show-labels`; `kubectl -n media get sa default -o yaml` → `automountServiceAccountToken: false` |
| F26 | B-K5 | Admission policy `paperless-exporter-exec-scope`: the exporter may exec only into the Paperless **app** container (not Postgres, Tika, Valkey, Gotenberg). RBAC `resourceNames` cannot name Deployment pods | `19c98dd` | `kubectl -n paperless exec --as=system:serviceaccount:paperless:paperless-exporter paperless-db-1 -c postgres -- true` → denied |
| F26 | B-K8 | Restricted securityContext (non-root, read-only root, drop ALL, RuntimeDefault) for **wizarr** (uid 1000; no `fsGroup`, it would chgrp the NAS files), **pve-exporter** (uid 101), **restic-maintenance**, the CNPG **retention** and **restore-test** CronJobs. `restic-restore-test` stays root (restores owners/xattrs) | `03ed266` | pods Ready; first runs under it: retention/maintenance Sun 2026-12-06 09:00/09:30 UTC, restore tests 2027-01-02 |
| F29 | PQ-21 | **Post-quantum TLS to Postgres**: all 5 CNPG clusters set `ssl_groups: X25519MLKEM768:X25519:prime256v1` (PG 18.7 + OpenSSL 3.5.9 in `postgresql:18.7-standard-trixie`; CNPG 1.30.2 accepts the parameter, it is a reload, no restart). Hybrid ML-KEM first, classic X25519 / P-256 still accepted | `f7b32dd` downtify-db, `04071c3` seerr-db, `4ff60f4` arr-db, `88e5186` paperless-db, `d459add` vaultwarden-db | below |
| F39 | §3.10 | node-exporter listens on 127.0.0.1; **kube-rbac-proxy** serves :9100 (TLS + token review) | `7284c01` | Prometheus `node-exporter` targets up (https); `curl http://<node>:9100/metrics` → 400, https without token → 401 |
| F8a | B-K2 | Tailscale operator **API server proxy off** (`mode: "false"`): it could impersonate `system:masters`; nothing used it | `b9052b6` | `kubectl auth can-i impersonate groups/system:masters --as=system:serviceaccount:tailscale:operator` → `no`; tailnet app names answer |
| F24 | B-K3 | **Default-deny NetworkPolicies**: wizarr, backup, monitoring, paperless, vaultwarden (one commit each, then two monitoring fixes) | `a69e261`, `24ce2a1`, `47c3f16` + `3a9e100` + `6478ea5`, `d73e476`, `7b69991` | below |

## Post-quantum Postgres TLS (F29)

Why: PG 18 defaults `ssl_groups` to `X25519:prime256v1` (classical), so DB traffic between pods could be recorded now and decrypted later. OpenSSL 3.5 has ML-KEM; the parameter only has to list it.

- Needs PostgreSQL 18+ (`ssl_groups`; older majors only have the single-curve `ssl_ecdh_curve`) and OpenSSL 3.5+. Images `ghcr.io/cloudnative-pg/postgresql:18.7-standard-trixie` have both. A major or distro bump (Renovate) keeps this as long as the image stays PG 18+ on OpenSSL 3.5+.
- Proven first on a throwaway cluster (`pq-test`, deleted): `openssl s_client -starttls postgres -connect <svc>:5432` prints `Negotiated TLS1.3 group: X25519MLKEM768`; a client limited to `-groups X25519` or `-groups prime256v1` still connects (`Peer Temp Key: X25519` / `prime256v1`).
- Applied one cluster at a time, least critical first. Each is a config reload: no restart, no failover. Connections opened before the change stay classical until the app reconnects (pods restart or pools recycle); new ones are hybrid.
- Only the key exchange is post-quantum. The server certificate is still classical (CNPG self-signed CA, RSA/ECDSA), which is fine for harvest-now-decrypt-later; it is not authentication against a quantum attacker.

Check: `kubectl -n <ns> exec <cluster>-1 -c postgres -- sh -c 'psql -U postgres -Atc "show ssl_groups"; echo | openssl s_client -starttls postgres -connect <cluster>-rw.<ns>.svc:5432 2>&1 | grep Negotiated'` -> `Negotiated TLS1.3 group: X25519MLKEM768`. (`pg_stat_ssl` does not show the group.)

Revert: `git revert <commit>` for the cluster (or delete the `ssl_groups` line), push; Flux reloads Postgres to the default.

## NetworkPolicies (F24)

Enforced by kube-network-policies (fail-open; [tripwire](tripwire.md#the-egress-wall)). Style: one `default-deny`
per namespace (`podSelector: {}`, Ingress + Egress, DNS + in-namespace), plus small additive policies per
workload. Internet egress is always the **public-IPv4-only list** proven by `k8s/apps/budgeteer/test_wall.py`
(which now also checks every copy).

| Namespace | In | Out |
|---|---|---|
| wizarr | Traefik + own namespace → 5690 | DNS, own namespace, Jellyfin LXC (`${jellyfin_ip}:${jellyfin_port}`) |
| backup | nothing | DNS, public 443 (B2) |
| monitoring | own namespace; Traefik → Grafana 3000; relay 8080 and operator webhook 10250 by port | DNS, own namespace, API 6443; Prometheus: all pods + nodes 10250/9100/2381/6443; Alertmanager + relay → hq-egress 4800; pve-exporter → PVE 8006; nut-exporter → NUT 3493; Grafana + VolSync mover → public 443 |
| paperless | own namespace + Prometheus; app 8000 from its Tailscale proxy and Budgeteer; CNPG from the operator | DNS, own namespace; CNPG pods + Job pods → API 6443 and public 443 (B2). Paperless itself: no internet (0 mail accounts) |
| vaultwarden | own namespace + Prometheus; app 8080 from Traefik and the vault-admin Tailscale proxy; CNPG from the operator | DNS, own namespace; app → public 443/80 (icons), 587 (SMTP when set); CNPG pods + Job pods → API 6443 and public 443 |

Lessons (keep for the next namespaces):
- **Traffic that reaches a pod through a Service from a node or the VIP** (externalIPs, the API server calling a
  webhook) arrives masqueraded to the node's **flannel address (pod network)** when the pod is on another node. A
  `lab_subnet` source rule drops it; use a port-only rule (as AdGuard's DNS does). This broke the NAS alert relay
  for about 3 minutes (`3a9e100` fixed it).
- **A brand-new pod can pass for a few seconds** before the enforcer learns its IP (upstream caveat): test with
  a 15 s delay inside the probe pod, or the first probe lies.
- Probes used: a throwaway Job/pod per namespace doing TCP connects only (allowed: API, B2; denied: NAS 2049,
  other internet ports), `pg_stat_archiver` advancing after the policy (paperless WAL archived under it),
  Vaultwarden's own `/icons/` fetch, Prometheus 43/43 targets up.

**A missing policy is caught:** `make verify` fails for any namespace without a NetworkPolicy that is not in
its documented still-open list (cert-manager, cloudflared, cnpg-system, external, external-secrets, tailscale,
traefik, volsync-system and the Kubernetes system namespaces). Alert `NetworkPolicyEnforcerDown` fires when the
kube-network-policies DaemonSet is not available on every node (policies would silently not apply there).

## Grafana Access (pending)

Infisical `/settings/CLOUDFLARE_ACCESS_APPS` now lists `grafana` (allowed email = `/settings/ADMIN_EMAIL`), and
`make cf-plan` shows only `2 to add` (the Access application + its allow policy). **Not applied**, because the
Zero Trust account has **no login method** (identity providers: none), and the tofu token may not create one. Access
without a login method would lock everyone out of public Grafana. Operator, in this order:
1. Cloudflare dashboard → Zero Trust → Settings → Authentication → Login methods → **Add new → One-time PIN**.
2. `make cf-plan` (must still be only the 2 additions) and `make cf-apply`.
3. Check: `curl -sI https://grafana.<domain>/` → `302` to `…cloudflareaccess.com`.
Undo: delete the Infisical key and `make cf-apply`.

**Wizarr stays without Access** on purpose: its guest flow (`/j/<code>`, then the join and Jellyfin sign-up pages)
is what it is for, and `/setup` is already 403 through the tunnel. Grafana screenshots by HQ should use a
`kubectl port-forward` once Access is on.

## Flux note (2026-12-03)

From 18:38:55Z Flux could not fetch the repo (`ssh: unable to authenticate`: the GitHub deploy key was refused;
the `flux-system` Secret was unchanged since 2026-11-24). The stale Kustomizations kept re-applying commit
`72db0e5` and reverted pushed changes, so **all 7 Kustomizations were suspended** (~19:41Z) and every commit
above was applied from a clean `origin/main` worktree exactly as Flux would:
`flux build kustomization <name> --path <its path>` (in-cluster substitutions) → `kubectl apply --server-side
--field-manager=kustomize-controller`, after `flux diff` showed only the intended change. **To return to normal:**
fix the deploy key (`make flux-bootstrap`, or add the `flux-system` public key back as a read-only deploy key),
check `flux get sources git` shows the newest `main`, then `flux resume kustomization --all`.
