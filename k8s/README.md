# Run the hub on a Kubernetes home lab (Talos)

The hub runs in the cluster day and night and shows up in your tailnet as its own device,
`teamdash-hub`, with HTTPS: `https://teamdash-hub.<your tailnet>.ts.net`. You share that one
device with your teammates. Agents and browsers check its certificate before they send the
team key, so the key never travels unencrypted. Your gaming PC only runs the agent, so a
reboot or crash there doesn't take the dashboard down.

```
  your PC    iRacing + agent ──┐
  Bas's PC   iRacing + agent ──┼── tailnet ──> teamdash-hub  (HTTPS, port 443)
  browsers / phones ───────────┘               (Tailscale proxy pod)
                                                   │
                                             Service teamdash-hub :8765
                                                   │
                                             hub pod + 2 Gi volume
                                             (3 NUCs, Talos)
```

What's here:

| file | |
|---|---|
| `../kustomization.yaml` | puts it together; the hub's image `ghcr.io/martijnstraatman/iracing-pitwall` (built by GitHub Actions for every commit on main, `../Dockerfile`) with the tag `main`, or set a commit's |
| `namespace.yaml` | namespace `teamdash`, Pod Security `restricted` |
| `pvc.yaml` | 2 Gi volume for the saved laps, stops, predictions and fuel data (default StorageClass) |
| `deployment.yaml` | one hub pod from the image, non-root, read-only root filesystem; the mail account from the optional Secret `teamdash-mail`, the bucket for the telemetry files from the optional Secret `teamdash-s3`, the key for Claude's advice from the optional Secret `teamdash-ai` |
| `service.yaml` | Service on port 8765, inside the cluster |
| `ingress.yaml` | Tailscale Ingress: the device `teamdash-hub` with HTTPS. Not in `kustomization.yaml`: applied on its own (step 2) |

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
5. Admin console → **DNS**: MagicDNS on, and **HTTPS Certificates** → **Enable**. The
   device's certificate comes from Let's Encrypt; its name (`teamdash-hub.<your
   tailnet>.ts.net`) then shows up in the public Certificate Transparency logs, as every
   Let's Encrypt certificate does.

## 2. Deploy the hub

From the repo root (where `kustomization.yaml` is):
```
kubectl apply -k .
kubectl -n teamdash create secret generic teamdash-key --from-literal=key=<team key>
kubectl -n teamdash rollout status deploy/teamdash-hub
kubectl -n teamdash logs deploy/teamdash-hub
kubectl apply -f k8s/ingress.yaml
```
The pod waits until the secret exists, then starts. The log shows `team hub running on port 8765`
(the key is not printed). The accounts (users, teams, agent keys, logins) are in
`/data/accounts.db` on the volume, next to the race data: back it up with it.

The first time, open the dashboard and enter the team key, your name and a password: that account
owns the team (and the data that was on the hub before accounts) and is the hub's admin. Then
invite your teammates from *Team and account* (your name in the menu).

**Notifications** (optional). Web push works as it is (the hub makes its key in `/data/vapid.pem`
once). Email needs an SMTP account, e.g. Gmail with an app password (Google Account → Security
→ 2-Step Verification → App passwords), as the Secret the pod reads its environment from:
```
kubectl -n teamdash create secret generic teamdash-mail \
  --from-literal=TEAMDASH_SMTP_HOST=smtp.gmail.com --from-literal=TEAMDASH_SMTP_PORT=587 \
  --from-literal=TEAMDASH_SMTP_USER=<address> --from-literal=TEAMDASH_SMTP_PASSWORD=<app password>
kubectl -n teamdash delete pod -l app=teamdash-hub          # it reads the Secret at start
```
The log then says `notifications: email through smtp.gmail.com, web push on`. With a network
policy (egress), the hub has to reach the mail server (smtp.gmail.com:587) and the browsers' push
services on 443: `fcm.googleapis.com`, `updates.push.services.mozilla.com`, `web.push.apple.com`,
`*.notify.windows.com`.

**Telemetry files** (optional). The agents send their laps from iRacing's .ibt files to the hub
whatever happens; the files themselves go to an S3 bucket when the hub has one. Give them a bucket
of their own and an S3 user that reaches only that bucket (OVHcloud: *Object Storage → Users*, no
role, import a policy allowing `s3:PutObject` and `s3:GetObject` on `arn:aws:s3:::<bucket>` and
`arn:aws:s3:::<bucket>/*`). Not a folder in a bucket that holds anything else, such as backups:
OVH's policy for a folder denied everything, and a role reaches every bucket. Then:
```
kubectl -n teamdash create secret generic teamdash-s3 \
  --from-literal=TEAMDASH_S3_ENDPOINT=https://s3.de.io.cloud.ovh.net --from-literal=TEAMDASH_S3_REGION=de \
  --from-literal=TEAMDASH_S3_BUCKET=<bucket> --from-literal=TEAMDASH_S3_PREFIX=teamdash/ \
  --from-literal=TEAMDASH_S3_ACCESS_KEY=<access key> --from-literal=TEAMDASH_S3_SECRET_KEY=<secret key>
kubectl -n teamdash delete pod -l app=teamdash-hub          # it reads the Secret at start
```
The log then says `telemetry files: bucket <bucket> at s3.de.io.cloud.ovh.net, under teamdash/`.
The hub only signs links (the agents upload to the bucket, a browser downloads from it): it needs
no way out to the bucket, so the network policy stays as it is.

**Claude's advice** (optional). The Coach page calculates by itself; with an API key from
Anthropic's Console, Claude also writes advice from its numbers:
```
kubectl -n teamdash create secret generic teamdash-ai --from-literal=ANTHROPIC_API_KEY=<key>
kubectl -n teamdash delete pod -l app=teamdash-hub          # it reads the Secret at start
```
The log then says `Coach page: advice written by claude-opus-5-6, 60 reports a month per team`. With
a network policy, the hub has to reach `api.anthropic.com` on 443. Set a spend limit in the Console.

**The season's schedule** (nothing to set up). Once a day the hub fetches the schedule iRacing publishes
as a PDF, for the Stint plan page. The log then says `season schedule: GT Endurance Series …: 12 weeks`.
With a network policy, the hub has to reach `members-assets.iracing.com` on 443; without it the page
says so and a race is filled in by hand.

The operator now creates a proxy pod in the `tailscale` namespace, and a device
**teamdash-hub** appears on the Machines page of the admin console. `kubectl -n teamdash get
ingress teamdash-tailnet` shows its full name. From your own PC (in your tailnet):
`https://teamdash-hub.<your tailnet>.ts.net/api/health` should show `{"ok": true}`. The
first request takes a few seconds: the proxy gets its certificate then.

## 3. Let your teammates in

1. Admin console → **Machines** → `teamdash-hub` → **Share** → copy the invite link and send
   it (one per teammate: an invite is single-use).
2. The teammate installs Tailscale, signs in with his own account and opens the link. He
   reaches the device by its full name, and it can't open connections into his network.
3. His test: `https://teamdash-hub.<your tailnet>.ts.net/api/health`. Then:
   ```
   uv run agent.py --hub https://teamdash-hub.<your tailnet>.ts.net --key <team key> --name Bas
   ```
   Dashboard: `https://teamdash-hub.<your tailnet>.ts.net`, with the invite link you made for him
   (your name in the menu → *Team and account*); after that he logs in with his name and password (on a phone:
   install Tailscale there and sign in with the same account).

Everyone uses the same address, you included. Always `https://`: over plain HTTP the key
would travel unencrypted.

**If you changed your tailnet policy** from the default "allow all", add a rule that lets
shared users reach the hub:
```json
"grants": [
  {"src": ["autogroup:shared"], "dst": ["tag:k8s"], "ip": ["tcp:443"]},
]
```
If the admin console doesn't offer **Share** for the operator's (tagged) device, invite the
teammate into your tailnet instead (**Users → Invite external users**) and limit him with a
grant to `tag:k8s` port 443.

## Day to day

| task | how |
|---|---|
| logs | `kubectl -n teamdash logs deploy/teamdash-hub -f` |
| new version of the code | set the commit's tag in `kustomization.yaml` (`images:`; its image is on ghcr.io once the commit's GitHub Actions run is green), `kubectl apply -k .` restarts the hub. Not during a race. |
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
| no `teamdash-hub` device in the admin console | `kubectl -n tailscale get pods`, `kubectl -n tailscale logs deploy/operator`; proxy pod rejected by Pod Security → step 1.3; OAuth scopes or `tagOwners` wrong → step 1.1–1.2; `ingress.yaml` not applied → step 2 |
| device is there, HTTPS fails | HTTPS Certificates off (step 1.5; `kubectl -n teamdash describe ingress teamdash-tailnet` shows `HTTPSNotEnabled`) |
| device is there, health check times out | your tailnet policy (step 3) |
| `401` from an agent | wrong key (the team key or the member's own); a deleted key, or a member taken out of the team |
| no email | the log's `notifications:` line at start says `email off`: the `teamdash-mail` Secret is missing (restart after creating it). `email for … not sent` in the log: the mail server refused (wrong app password) or the network policy blocks it. *Send me a test email* on the account page shows the reason |
| no push | the device must use the hub's HTTPS address; on an iPhone only teamdash opened from the Home Screen; `push service answered 403` in the log: the hub's `/data/vapid.pem` changed, turn notifications on again on each device |
| forgotten password, no owner to make a link | `kubectl -n teamdash exec deploy/teamdash-hub -- python /app/hub.py --data /data --reset-link <name>` prints a link (`<hub address>/#reset=…`, 24 hours) |

**Already running Tailscale on the Talos nodes** (the `siderolabs/tailscale` system extension)
instead of the operator? Then skip `ingress.yaml`, make the Service a `NodePort` and use any
node's Tailscale address with the node port. That is plain HTTP (encrypted by Tailscale, but
not if a teammate's Tailscale is off), and it depends on the node being up. The operator way
is cleaner: one fixed HTTPS address, wherever the hub runs.
