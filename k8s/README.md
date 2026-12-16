# Run the hub on a Kubernetes home lab (Talos)

The hub runs in the cluster day and night and shows up in your tailnet as its own device,
`teamdash`, with its own 100.x address. You share that one device with your teammates. Your
gaming PC only runs the agent, so a reboot or crash there doesn't take the dashboard down.

```
  your PC    iRacing + agent ──┐
  Bas's PC   iRacing + agent ──┼── tailnet ──> teamdash  100.x.y.z:8765
  browsers / phones ───────────┘               (Tailscale proxy pod)
                                                   │
                                             Service teamdash-hub :8765
                                                   │
                                             hub pod + 1 Gi volume
                                             (3 NUCs, Talos)
```

What's here:

| file | |
|---|---|
| `../kustomization.yaml` | puts it together; turns the hub's files (`hub.py`, `teamcore.py`, `fieldstore.py`, `fieldreport.py`, `pitcore.py`, `dashboard.html`) into a ConfigMap (no image to build) |
| `namespace.yaml` | namespace `teamdash`, Pod Security `restricted` |
| `pvc.yaml` | 1 Gi volume for the saved laps, stops, predictions and fuel data (default StorageClass) |
| `deployment.yaml` | one hub pod, stock `python:3.13-slim`, non-root, read-only root filesystem |
| `service.yaml` | Service on port 8765 with the annotations that put it on your tailnet |

You need `kubectl` (and `helm` for step 1) pointed at the cluster, a default StorageClass
(or set `storageClassName` in `pvc.yaml`), and the Tailscale Kubernetes operator.

## 1. Tailscale Kubernetes operator (once per cluster; skip if you run it already)

1. In the Tailscale admin console, **Access controls**, add to `tagOwners`:
   ```json
   "tagOwners": {
     "tag:k8s-operator": [],
     "tag:k8s": ["tag:k8s-operator"],
   }
   ```
2. **Settings → Trust credentials**: create an OAuth client with *write* scope for
   General/Services, Devices/Core and Keys/Auth Keys, each with tag `tag:k8s-operator`.
   Keep the client ID and secret.
3. Talos enforces the `baseline` Pod Security profile in every namespace, and the operator's
   proxy pods run privileged. Allow that in the operator's namespace only:
   ```
   kubectl create namespace tailscale
   kubectl label namespace tailscale pod-security.kubernetes.io/enforce=privileged
   ```
4. Install:
   ```
   helm repo add tailscale https://pkgs.tailscale.com/helmcharts
   helm repo update
   helm upgrade --install tailscale-operator tailscale/tailscale-operator --namespace=tailscale --set-string oauth.clientId=<client id> --set-string oauth.clientSecret=<client secret> --wait
   ```
5. **Cilium with kube-proxy replacement?** (common on Talos) Set the Cilium Helm value
   `socketLB.hostNamespaceOnly=true`. Without it, traffic from the Tailscale proxy to the
   Service skips the proxy's forwarding rules and the hub can't be reached.

## 2. Deploy the hub

From the repo root (where `kustomization.yaml` is):
```
kubectl apply -k .
kubectl -n teamdash create secret generic teamdash-key --from-literal=key=<team key>
kubectl -n teamdash rollout status deploy/teamdash-hub
kubectl -n teamdash logs deploy/teamdash-hub
```
The pod waits until the secret exists, then starts. The log shows `team hub running on port 8765`
(the key is not printed).

The operator now creates a proxy pod in the `tailscale` namespace, and a device **teamdash**
appears on the Machines page of the admin console. Note its 100.x address. From your own PC
(in your tailnet): `http://teamdash:8765/api/health` should show `{"ok": true}`.

## 3. Let your teammates in

1. Admin console → **Machines** → `teamdash` → **Share** → copy the invite link and send it.
2. The teammate installs Tailscale, signs in with his own account and opens the link. The
   device has the same 100.x address in his Tailscale as in yours, and it can't open
   connections into his network.
3. His test: `http://100.x.y.z:8765/api/health`. Then:
   ```
   uv run agent.py --hub http://100.x.y.z:8765 --key <team key> --name Bas
   ```
   Dashboard: `http://100.x.y.z:8765/?key=<team key>` (on a phone: install Tailscale there
   and sign in with the same account).

Everyone uses the same address, you included (`http://teamdash:8765` also works for you).

**If you changed your tailnet policy** from the default "allow all", add a rule that lets
shared users reach the hub:
```json
"grants": [
  {"src": ["autogroup:shared"], "dst": ["tag:k8s"], "ip": ["tcp:8765"]},
]
```
If the admin console doesn't offer **Share** for the operator's (tagged) device, invite the
teammate into your tailnet instead (**Users → Invite external users**) and limit him with a
grant to `tag:k8s` port 8765.

## Day to day

| task | how |
|---|---|
| logs | `kubectl -n teamdash logs deploy/teamdash-hub -f` |
| new version of the code | `git pull`, `kubectl apply -k .` – the new ConfigMap restarts the hub. Not during a race. |
| hub settings (`--reserve`, `--margin`, `--pit-loss`) | add them to `command` in `deployment.yaml`, `kubectl apply -k .` |
| new team key | `kubectl -n teamdash delete secret teamdash-key`, create it again (step 2), `kubectl -n teamdash rollout restart deploy/teamdash-hub` |
| race data to your PC | `kubectl -n teamdash get pods` (pod name), then `kubectl -n teamdash cp <pod>:/data ./hub_data` |
| old sessions | the dashboard shows only the last 12 hours; the files are tiny. To delete: `kubectl -n teamdash exec deploy/teamdash-hub -- rm /data/<file>.jsonl`, then restart the hub |
| GitOps (Flux / Argo CD) | point it at the repo root; keep the key out of Git (SOPS, sealed secrets, external secrets) |

**If the hub is down for a while** (restart, node reboot): the agents keep every lap and pit
stop they couldn't deliver and send them as soon as the hub is back, so nothing is lost;
the live view pauses. If the NUC running the hub dies, the pod can only move to another NUC
when its volume can follow (replicated storage such as Longhorn or Rook-Ceph). With
node-local storage it waits for that NUC.

## When it doesn't work

| symptom | cause / fix |
|---|---|
| pod `CreateContainerConfigError` | the `teamdash-key` secret is missing (step 2) |
| PVC `Pending` | no default StorageClass: set `storageClassName` in `pvc.yaml` |
| no `teamdash` device in the admin console | `kubectl -n tailscale get pods`, `kubectl -n tailscale logs deploy/operator`; proxy pod rejected by Pod Security → step 1.3; OAuth scopes or `tagOwners` wrong → step 1.1–1.2 |
| device is there, health check times out | Cilium socket load balancing (step 1.5); your tailnet policy (step 3) |
| `401` / dashboard asks for the key | wrong team key |

**Already running Tailscale on the Talos nodes** (the `siderolabs/tailscale` system extension)
instead of the operator? Then make the Service a `NodePort` (drop the two annotations) and use
any node's Tailscale address with the node port. The operator way is cleaner: one fixed
address that doesn't depend on which NUC the hub runs on.
