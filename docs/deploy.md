# Deploying to the homelab

Since Phase 3 of the GitOps plan, **the homelab deployment lives in the homelab repos**,
not here. This repo builds the image; Argo CD deploys it.

| What | Where |
|---|---|
| Base manifests (placeholders) | `sixOfOne/homelab-k8s` → `workloads/dutch-blitz/base`, `workloads/dutch-blitz/backup`, `workloads/cloudflared` |
| Real values + **the image tag** | `sixOfOne/homelab-k8s-private` (private) → `dutch-blitz/overlay/app/kustomization.yaml` (`newTag`) |
| Argo CD Applications | `sixOfOne/homelab-k8s` → `clusters/homelab/apps/dutch-blitz.yaml`, `cloudflared.yaml` |
| Secrets | SealedSecrets in `sixOfOne/homelab-k8s` → `secrets/dutch-blitz/`, `secrets/cloudflared/` |

`k8s/` in this repo is kept for reference until the Argo CD apps have been
synced and have run a few deploys; it is no longer applied.

## The deploy flow

1. Merge a PR here that changes the app. The **Image** workflow publishes
   `ghcr.io/sixofone/dutch-blitz:sha-xxxxxxx`.
2. The **Deploy bump** workflow (`.github/workflows/deploy-bump.yml`) opens
   a PR in `homelab-k8s-private` titled **"Deploy dutch-blitz sha-xxxxxxx"**
   that changes `newTag`.

### Which tag does Deploy bump propose?

| How it started | Tag it proposes |
|---|---|
| Automatically, after **Image** succeeds on main | `sha-` + the commit Image built |
| Manual "Run workflow", `tag` filled in | that tag |
| Manual "Run workflow", `tag` empty | `sha-` + the commit of the latest successful **Image** run on main (not the current head of main, which may be a docs-only commit) |

Before opening anything it checks that `ghcr.io/sixofone/dutch-blitz:<tag>`
exists (`docker manifest inspect`; the image is public, so no credentials).
If it does not exist, the run ends with a notice and stays green, and no PR is
opened. It also does nothing if `newTag` already has that tag, or a PR for that
tag is already open. The workflow token only has `contents: read` and
`actions: read`; writing to the private repo uses the App token.
3. Review and merge that PR. That is the approval.
4. In Argo CD, the `dutch-blitz` app turns OutOfSync. Sync it by hand
   (UI "Sync", or `argocd app sync dutch-blitz --prune=false`). The Deployment
   uses `Recreate`, so the old pod stops before the new one starts: a short
   outage. Sync between games.

Rollback: revert the bump PR in `homelab-k8s-private` (or open one that sets
the previous tag) and sync again.

## One-time setup for the deploy bot

The workflow skips itself (and stays green) until these exist. Do this in a
browser while signed in as sixOfOne:

1. **Create a GitHub App**: <https://github.com/settings/apps/new>
   - Name: `sixofone-deploy-bot` (any unique name).
   - Homepage URL: `https://github.com/sixOfOne/dutch-blitz`.
   - Webhook: **untick "Active"** (no webhook needed).
   - Repository permissions: **Contents: Read and write**, **Pull requests: Read and write**.
     (Metadata: Read-only is added automatically.) Nothing else.
   - Where can this App be installed: **Only on this account**.
   - Create it. On the next page note the **Client ID**.
   - Scroll to "Private keys" and click **Generate a private key**. A `.pem` file downloads.
2. **Install the App on one repo only**: on the App page, **Install App** → sixOfOne →
   **Only select repositories** → `homelab-k8s-private` → Install.
3. **Add the variable and secret to this repo** (from a terminal in `~/Developer/dutch-blitz`):
   ```bash
   # Replace the placeholder below with the App's Client ID. It starts with "Iv"
   # (for example Iv23li...). Do not paste the angle brackets or the words.
   gh variable set DEPLOY_BOT_CLIENT_ID --body "Iv_paste_the_client_id_here"
   gh secret set DEPLOY_BOT_PRIVATE_KEY < ~/Downloads/<app-name>.<date>.private-key.pem
   rm ~/Downloads/<app-name>.<date>.private-key.pem   # GitHub keeps no copy; this was the only one besides the secret
   ```
4. Test: Actions → **Deploy bump** → **Run workflow** (leave the tag empty).
   It should open a PR in `homelab-k8s-private`, or say "Already at sha-…", or
   say the image does not exist (then no PR is opened).

Why an App and not a personal token: the token is minted per run, expires
after an hour, and is limited by the workflow to `homelab-k8s-private` with
only contents and pull-requests write. Nothing long-lived with access to your
other repos is stored.
