# Cloudflare Tunnel for Dutch Blitz (prep notes)

Status: **live.** Cloudflare is authoritative for `sixofonedev.com`, the tunnel `homelab-k3s` is healthy, and `blitz.sixofonedev.com` is a proxied `CNAME` to the tunnel. Game-night `up`/`down` switch that record through the Cloudflare API (see the README section "Cloudflare DNS for game night").

## Cloudflare DNS (mirrored from Route 53)

Route 53 hosted zone `sixofonedev.com` holds only NS, SOA, and five Clerk CNAMEs. There is **no `blitz` record** (public lookup returns NXDOMAIN), so no stale game-night record exists.

| Name | Type | Cloudflare proxy |
| --- | --- | --- |
| `clerk` | CNAME | DNS only (grey) |
| `accounts` | CNAME | DNS only (grey) |
| `clkmail` | CNAME | DNS only (grey) |
| `clk._domainkey` | CNAME | DNS only (grey) |
| `clk2._domainkey` | CNAME | DNS only (grey) |

Created: `blitz` CNAME to the tunnel, **proxied** (orange).

## Tunnel

Ingress (remote config): `blitz.sixofonedev.com` -> `http://dutch-blitz.dutch-blitz.svc.cluster.local:8000`, catch-all `http_status:404`.

`k8s/cloudflared`: namespace, Deployment (2 replicas, pinned `cloudflare/cloudflared:2026.12.0` index digest, uid 65532, read-only root, `--no-autoupdate`, `/ready` probes on metrics port 2000), PodDisruptionBudget.

Token: Secret `cloudflared-token` in namespace `cloudflared`, created out of band. Never committed.

## Backups

`k8s/backup`: CronJob every 15 minutes. Init container (Dutch Blitz image) snapshots SQLite with the backup API from a read-only mount of the PVC; the AWS CLI container uploads to `s3://<backup-bucket>/dutch-blitz/homelab/<UTC timestamp>.sqlite`. Pod affinity keeps the Job on the app's node because local-path volumes are node-local.

`terraform/homelab-backup-user`: IAM user `dutch-blitz-homelab-backup` with ListBucket (prefix-conditioned) and Get/PutObject on `dutch-blitz/homelab/*` only. No access key resource. Owner applies and creates the key.
