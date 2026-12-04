# Cloudflare Tunnel for Dutch Blitz (prep notes)

Status: **prepared, not live.** The Cloudflare zone `sixofonedev.com` exists (Free, status *pending*). The tunnel `homelab-k3s` exists (remotely managed, no connectors yet). Route 53 still serves the domain. Nothing here changes nameservers.

## Cloudflare DNS (mirrored from Route 53)

Route 53 hosted zone `sixofonedev.com` holds only NS, SOA, and five Clerk CNAMEs. There is **no `blitz` record** (public lookup returns NXDOMAIN), so no stale game-night record exists.

| Name | Type | Cloudflare proxy |
| --- | --- | --- |
| `clerk` | CNAME | DNS only (grey) |
| `accounts` | CNAME | DNS only (grey) |
| `clkmail` | CNAME | DNS only (grey) |
| `clk._domainkey` | CNAME | DNS only (grey) |
| `clk2._domainkey` | CNAME | DNS only (grey) |

Planned, not created: `blitz` CNAME `<tunnel-id>.cfargotunnel.com`, **proxied** (orange).

## Tunnel

Ingress (remote config): `blitz.sixofonedev.com` -> `http://dutch-blitz.dutch-blitz.svc.cluster.local:8000`, catch-all `http_status:404`.

`k8s/cloudflared`: namespace, Deployment (2 replicas, pinned `cloudflare/cloudflared:2026.12.0` index digest, uid 65532, read-only root, `--no-autoupdate`, `/ready` probes on metrics port 2000), PodDisruptionBudget.

Token: Secret `cloudflared-token` in namespace `cloudflared`, created out of band. Never committed.

## Backups

`k8s/backup`: CronJob every 15 minutes. Init container (Dutch Blitz image) snapshots SQLite with the backup API from a read-only mount of the PVC; the AWS CLI container uploads to `s3://<backup-bucket>/dutch-blitz/homelab/<UTC timestamp>.sqlite`. Pod affinity keeps the Job on the app's node because local-path volumes are node-local.

`terraform/homelab-backup-user`: IAM user `dutch-blitz-homelab-backup` with ListBucket (prefix-conditioned) and Get/PutObject on `dutch-blitz/homelab/*` only. No access key resource. Owner applies and creates the key.
