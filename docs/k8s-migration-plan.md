# Moving Dutch Blitz from game-night EC2 to the homelab k3s cluster

Status: **draft plan**, not deployed. Nothing in this document has been applied to AWS or to the homelab cluster.
Branch: `k8s-migration`. Starter manifests: [`k8s/`](../k8s/).

Addresses, bucket names, and account ids below are placeholders. Real values stay in gitignored files or out-of-band secrets, the same way the rest of this repo already does it.

## 1. What runs today (audit)

| Piece | How it works on game night |
| --- | --- |
| App | FastAPI + Jinja + vanilla JS in `app/`. One uvicorn process: `python -m app`, port 8000. |
| Data | One SQLite file, `DUTCH_BLITZ_DB_PATH`, default `data/dutch_blitz.sqlite`. On EC2 it is `/var/lib/dutch-blitz/dutch_blitz.sqlite` on the instance's root volume. Rollback-journal mode (`journal_mode=delete`), `busy_timeout=5000`. The local copy is about 50 KB. |
| Image | `Dockerfile`, multi-stage, `python:3.11-slim` pinned by digest, runs as uid/gid **10001** (`dutchblitz`). Published to `ghcr.io/sixofone/dutch-blitz` by `.github/workflows/image.yml` with `sha-<short>` tags and a build-provenance attestation. Single architecture (the runner's, `linux/amd64`). The host tools in `src/dutch_blitz_host/` are inside the image at `/opt/dutch-blitz/hostpkg`. |
| Health | The Dockerfile `HEALTHCHECK` is a **TCP** connect to port 8000 on purpose. An HTTP request runs the app middleware, which writes `last-activity` and would reset the idle clock. |
| TLS / proxy | Caddy on the EC2 host gets a Let's Encrypt certificate for the hostname and proxies to `127.0.0.1:8000`. |
| DNS | `up` writes a Route 53 A record `blitz.sixofonedev.com` (TTL 60) to the instance's public IP. `down` deletes it. |
| Auth | Clerk production instance for `sixofonedev.com` (Frontend API `clerk.sixofonedev.com`). `https://blitz.sixofonedev.com` is an allowed origin in Clerk. `CLERK_AUTHORIZED_PARTIES` pins the token `azp` claim to that origin, and the controller refuses a non-`https` origin. |
| Config / secrets | `CLERK_PUBLISHABLE_KEY`, `CLERK_SECRET_KEY` come from the controller `.env` or GitHub environment secrets. They end up in EC2 user data and Terraform state (the state bucket is private). `CLERK_DEV_BYPASS` must be off for `up`. |
| Backups | The host uses the AWS CLI and the instance role: a consistent snapshot via Python's `sqlite3` backup API, uploaded to `s3://<backup-bucket>/dutch-blitz/<UTC timestamp>.sqlite` about every 15 minutes, plus a final upload on `down`. On boot, `restore` downloads the newest object and copies it into the local file. The backup bucket has its own Terraform state and `prevent_destroy`. |
| Cost guard | Idle timer (90 min idle) and uptime timer (8 h), SNS warning email, self-terminate. |
| Control | `dutch_blitz_host up/down/backup/status` from the Mac, or the **Game night** GitHub Actions button (OIDC deployer role). |
| Ansible | Removed in #16. `ansible/inventory/aws.yml` is an untracked leftover on the Mac and is not in git. |

## 2. What has to change for k3s

1. **No cloud-init, Caddy, or systemd timers.** Kubernetes objects replace them: a Deployment runs the container, an Ingress (Traefik) replaces Caddy, a CronJob replaces the backup timer. The idle and uptime shutdown exist only to stop paying for EC2. The homelab runs anyway, so they are not needed.
2. **The data directory must be writable by uid 10001.** On EC2, cloud-init does `chown -R 10001:10001 /var/lib/dutch-blitz`. In Kubernetes this is `securityContext.fsGroup: 10001` (or an init container).
3. **Proxy headers.** Invite links are built from `request.base_url` (`app/main.py`, `url = f"{str(request.base_url)...}/join/..."`). uvicorn trusts `X-Forwarded-Proto` only from `127.0.0.1` by default. On EC2, Caddy connects from loopback, so links come out `https://`. In k3s, Traefik is a different pod, so unless `FORWARDED_ALLOW_IPS` includes Traefik's address, invite links would be `http://`. Set `FORWARDED_ALLOW_IPS` to the pod network (k3s default `10.42.0.0/16`). It is better to scope it to Traefik's pod IPs later.
4. **SQLite wants one writer.** Exactly one replica, and the `Recreate` rollout strategy, so a new pod never starts while the old one still holds the file.
5. **Backups need AWS credentials in the cluster.** On EC2 the instance role provided them. In k3s there is no instance role. Options: a dedicated IAM user key with `s3:PutObject`/`s3:GetObject` on one prefix only, stored as a Secret; later, an OIDC identity provider for the cluster so pods get short-lived credentials.
6. **Image pull.** If the GHCR package is private, the cluster needs an `imagePullSecret`. Public packages pull anonymously.
7. **The host package cannot reach S3 as-is.** `dutch_blitz_host.host_backup` shells out to the `aws` CLI, which is not installed in the image. The backup CronJob needs either an image with the AWS CLI or a small boto3-based script.

## 3. Kubernetes objects, in plain words

| Object | What it is | Why Dutch Blitz needs it |
| --- | --- | --- |
| **Namespace** | A named folder inside the cluster. | Keeps Dutch Blitz apart from other lab apps; lets us delete or limit just this app. |
| **Deployment** | "Keep N copies of this pod running, from this image, with this config." It also handles rollouts. | Runs the scorekeeper container and restarts it if it crashes. |
| **Pod** | The smallest unit Kubernetes runs: one or more containers sharing a network and volumes. | The Deployment creates it; we rarely create pods by hand. |
| **Service** | A stable name and virtual IP for a set of pods, which come and go. | Traefik sends traffic to `dutch-blitz:8000` without caring which node the pod is on. |
| **Ingress** | HTTP routing rules from a hostname/path to a Service, handled by an ingress controller. k3s ships **Traefik**. | `blitz.<lab-domain>` → the Service. Traefik can also terminate TLS. |
| **PersistentVolumeClaim (PVC)** | A request for storage that survives pod restarts. A **StorageClass** decides where it comes from. | Holds the SQLite file. |
| **ConfigMap** | Non-secret settings as key/value pairs. | DB path, port, `FORWARDED_ALLOW_IPS`, `CLERK_AUTHORIZED_PARTIES`. |
| **Secret** | Same idea, for sensitive values. Base64 in etcd, not encrypted by default unless k3s secret encryption is on. | Clerk keys, AWS backup credentials. |
| **CronJob** | Runs a Job on a schedule. | The 15-minute S3 backup. |
| **Probes** (liveness/readiness) | Health checks Kubernetes runs on a container. | TCP on 8000, same reason as the Dockerfile: HTTP probes would touch `last-activity`. |
| **Kustomize** | Builds final YAML from a shared `base` plus per-environment `overlays` (patches, labels, name prefixes). Built into `kubectl kustomize`. | One base; a `homelab` overlay now, maybe an `aws` or `kind` overlay later. |

**Kustomize vs Helm:** use **Kustomize**. This app is a handful of plain objects with no third-party chart dependencies. Kustomize is built into kubectl and has no templating language to learn. Helm earns its keep for complex packaged software (cert-manager, an NFS provisioner), and we can still install those with Helm while our own app stays on Kustomize.

## 4. Decisions for Jeremy

### 4.1 How do friends reach it from the internet?

The AT&T BGW210 router has no public exposure set up today. The goal is friends opening `https://blitz.sixofonedev.com` on their phones with no extra software.

| Option | How | Opens a port on the router? | Friends install anything? | Clerk impact | Notes |
| --- | --- | --- | --- | --- | --- |
| **A. Cloudflare Tunnel** (recommended) | A `cloudflared` pod in k3s makes an **outbound** connection to Cloudflare. Cloudflare sends `blitz.sixofonedev.com` traffic down that tunnel. | No | No | None if the name stays `blitz.sixofonedev.com`. | Needs the `sixofonedev.com` zone on Cloudflare (move the nameservers, or delegate just the `blitz` name). Free tier. Cloudflare adds DDoS protection and can add WAF rules. Adds a third party that terminates TLS. |
| **B. Tailscale Funnel** | A Tailscale pod exposes a Service publicly through Tailscale's relays. | No | No | The public name becomes `*.ts.net` unless we front it with another name, so Clerk would need a new allowed origin. | Simple, but bandwidth is limited and the hostname is Tailscale's. Good for a private test with friends on a tailnet, weaker for a public game night. |
| **C. Router port-forward + dynamic DNS** | Forward 443 (and 80) on the BGW210 to a Traefik entry point. Update a Route 53 record when the home IP changes. | **Yes**, 443/80 to the home network | No | None if the name stays the same. | Exposes the home IP and the router directly. Residential ISPs sometimes block 80. Needs careful firewalling and patching of anything exposed. Not recommended. |
| **D. Tailscale / VPN only (private)** | Friends join a tailnet (or get invited to one). | No | **Yes**, Tailscale app | Origin can be a `*.ts.net` or lab name; add it in Clerk. | Most secure, but friends must install and sign in. Good first phase before any public exposure. |

**Recommendation:** D (private) for phases 1–2 while we learn, then A (Cloudflare Tunnel) for friends. Keep the name `blitz.sixofonedev.com` so Clerk's allowed origin and `CLERK_AUTHORIZED_PARTIES` do not change.

### 4.2 Where does the SQLite file live?

| Option | Pros | Cons |
| --- | --- | --- |
| **local-path (k3s default)** | Works today, no setup. Fast, local disk. | Pinned to one node. If that node is down, the pod cannot move. Node disk loss means restoring from backup. |
| **NFS on `pdata/k8s`** (later) | Pod can reschedule to any node. Lives on the spare-disk pool. | SQLite over NFS is fragile: file locking over NFS has known failure modes, and a network hiccup can corrupt the DB. Acceptable only for one writer with care, not ideal. |
| **Longhorn or similar replicated block storage** (later) | Replicated across nodes, moves with the pod, block-level so SQLite locking is fine. | More components to run and learn; uses disk and memory. |

**Recommendation:** start with **local-path**, one replica, `Recreate`, plus frequent S3 backups. Decide on Longhorn vs NFS once backups are proven by a restore drill. Never run more than one replica against one SQLite file.

### 4.3 Secrets in the cluster

- **Now:** create Secrets by hand with `kubectl create secret generic ... --from-env-file=<gitignored file>`. Nothing secret is committed.
- **Later (GitOps-friendly):** **SOPS** (encrypt files with age or a KMS key, commit the ciphertext) or **Sealed Secrets** (a controller decrypts `SealedSecret` objects in the cluster). SOPS works offline and with any tool; Sealed Secrets is Kubernetes-native. Pick one when we add automated deploys.

### 4.4 TLS

- Private/LAN phases: the homelab CA (`~/.config/homelab-ca`, root certificate only, never the key) with **cert-manager** issuing a certificate for the lab hostname.
- Public via Cloudflare Tunnel: Cloudflare terminates public TLS. The tunnel to the cluster can stay plain HTTP inside the cluster network, or use TLS to Traefik.
- Public via port-forward: cert-manager with Let's Encrypt, DNS-01 through Route 53.

## 5. Phases

**Phase 0: Audit and plan (tonight, no server needed).** Done in this document. Draft manifests in `k8s/`, validated locally with `kubectl kustomize`.

**Phase 1: LAN-only deploy on k3s.**
- Check k3s is healthy: 3 nodes Ready through the API VIP, Traefik running, `local-path` is the default StorageClass.
- Create the namespace and the Clerk Secret out of band.
- `kubectl kustomize k8s/overlays/homelab | kubectl apply -f -`.
- Add a lab DNS name (router or hosts file) for the Ingress host.
- Test: sign in with Clerk over the lab hostname, create a game, add rounds, check invite links are `https://`.
- App change if needed: none expected; `FORWARDED_ALLOW_IPS` is set in the ConfigMap.

**Phase 2: Backups to S3 from the cluster.**
- A backup image or script that takes a `sqlite3` backup-API snapshot and uploads it. Reuse the same bucket and object-name format so the AWS path and the homelab share history. Consider a separate prefix (for example `dutch-blitz/homelab/`) so a restore can tell where a snapshot came from.
- Least-privilege AWS credentials for that prefix only.
- **Restore drill:** restore a snapshot into a scratch PVC and open it with the app.
- Mount the PVC read-only in the backup CronJob if it only reads; the backup API needs to read the live file.

**Phase 3: Data migration.**
- Copy the newest S3 snapshot (from the last game night) into the PVC before the first real use. The app adds missing columns on open.
- Keep a copy of the old snapshot untouched.

**Phase 4: Private remote access (option D).**
- Tailscale operator or a Tailscale pod, friends invited to the tailnet. Add the tailnet origin in Clerk if we use a different hostname.

**Phase 5: Public access (option A, Cloudflare Tunnel).**
- Move or delegate `blitz.sixofonedev.com` to Cloudflare. Run `cloudflared` as a Deployment (2 replicas for resilience) with the tunnel token in a Secret.
- Point the tunnel at the in-cluster Service or Traefik.
- Make sure the AWS `up`/`down` scripts don't recreate a Route 53 A record that conflicts once DNS for that name lives elsewhere.

**Phase 6: AWS game-night path.**
- **Keep it as a fallback** at first. It is cheap per night and already works.
- Only one side should own `blitz.sixofonedev.com` at a time. If the homelab owns it, run AWS nights on the `sslip.io` name, or leave AWS stopped.
- Decide later whether to retire EC2, the idle timer, and the Game night button. The backup bucket and state bucket stay either way (`prevent_destroy`).

**Phase 7: Hardening and learning extras.**
- NetworkPolicy limiting traffic to the pod.
- Pod Security Standards (`restricted`) on the namespace.
- Resource requests/limits tuned from real usage.
- Monitoring (metrics, alerts on backup failures).
- Optional GitOps (Flux or Argo CD) deploying the `k8s/` overlay from git.

## 6. Starter manifests

`k8s/base`: Namespace, ConfigMap, PVC, Deployment (1 replica, `Recreate`, uid 10001, TCP probes, read-only root filesystem), Service, Ingress (Traefik).
`k8s/overlays/homelab`: sets the `homelab` label, pins the image tag, and sets the Ingress host to a placeholder.

Check them without a cluster:

```bash
kubectl kustomize k8s/overlays/homelab
```

The Clerk Secret is **not** in git. Create it from a gitignored file:

```bash
kubectl -n dutch-blitz create secret generic dutch-blitz-clerk --from-env-file=.env.k8s
```

## 7. Open questions

1. Internet exposure: private Tailscale first, then Cloudflare Tunnel? (recommended)
2. Storage: local-path now; Longhorn or NFS later?
3. Should the homelab share the existing S3 backup bucket and prefix, or use a separate prefix?
4. Keep AWS game night as a fallback indefinitely, or retire it after a trial period?
5. Is the GHCR package public? (Affects whether the cluster needs a pull secret.)
