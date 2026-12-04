# Kubernetes manifests (draft)

Starter manifests for running the scorekeeper on the homelab k3s cluster. **Not deployed yet.** Plan and decisions: [docs/k8s-migration-plan.md](../docs/k8s-migration-plan.md).

```
k8s/
  base/                 shared objects: Namespace, ConfigMap, PVC, Deployment, Service, Ingress
  overlays/homelab/     homelab settings: environment label, image pin, Ingress host
```

Render and check without touching a cluster:

```bash
kubectl kustomize k8s/overlays/homelab
```

Placeholders to replace locally before applying: the image tag `sha-replace-me` and the Ingress host `blitz.lab.example`. Do not commit LAN addresses or secrets.

The Clerk keys are not in git. Create the Secret from a gitignored env file that holds only `CLERK_PUBLISHABLE_KEY` and `CLERK_SECRET_KEY`:

```bash
kubectl -n dutch-blitz create secret generic dutch-blitz-clerk --from-env-file=.env.k8s
```
