# Reaching the hub through Tailscale (optional)

teamdash doesn't need Tailscale. It is one way to let a teammate in another house reach your hub;
the [README](README.md#connect-your-pcs) lists the others (same house, port forwarding, a
Cloudflare tunnel).

Agents and browsers need to reach the hub on port 8765. Your teammate is behind another router,
and home routers don't let connections in from outside. Tailscale gives your PCs an encrypted
private network (WireGuard). Every PC gets a fixed address like `100.101.102.103` that works from
anywhere, as if you were on the same home network. No router settings, and nothing is opened to
the internet. It only carries traffic to those 100.x addresses, so iRacing's own connection isn't
touched (don't turn on an "exit node"). The free Personal plan covers up to 6 users
(non-commercial).

## A hub on a PC

Two ways to let a teammate in:
- **Share only the hub PC (recommended).** Each of you keeps your own Tailscale account; you
  share the one PC that runs the hub. Your teammate sees only that PC, and the shared PC can't
  open connections into their network. That's all the dashboard needs.
- **Invite them into your tailnet.** They can then reach all your devices by default. Handy if
  you take turns running the hub, but more access than the dashboard needs.

**Hub owner (you)**
1. Install Tailscale for Windows (tailscale.com/download) and sign in, e.g. with your
   Google or Microsoft account.
2. Find the PC's 100.x address in the Tailscale menu (system tray) or on the **Machines**
   page of the admin console.
3. Share it: admin console → **Machines** → the hub PC → **Share** → send the invite by
   e-mail or copy the link (unused links expire after 30 days).
4. Start the hub. When Windows Firewall asks whether Python may accept connections, allow it
   on **private** networks (Tailscale puts its own network adapter in that category).

**Teammate**
1. Install Tailscale and sign in with your own account.
2. Open the invite link and accept. The hub PC shows up in your Tailscale with the same 100.x
   address.
3. Test in a browser: `http://100.x.y.z:8765/api/health` → `{"ok": true}`.
4. Use `http://100.x.y.z:8765` as the hub's address for the agent and the dashboard (see
   *Race day* in the [README](README.md#race-day)). For the dashboard on a phone or tablet:
   install Tailscale there too and sign in with the same account.

**Test page doesn't load?**
- Both PCs show *Connected* in Tailscale, and the hub is running.
- On the hub PC, Tailscale's *Allow incoming connections* setting is ticked (unticked =
  "shields up", which blocks your teammate).
- Windows Firewall blocked Python: allow port 8765 from Tailscale addresses only
  (PowerShell as administrator):
  ```
  New-NetFirewallRule -DisplayName "teamdash hub" -Direction Inbound -Protocol TCP -LocalPort 8765 -RemoteAddress 100.64.0.0/10 -Action Allow
  ```

## A hub on a Kubernetes cluster

This is how our team runs it. The Tailscale Kubernetes operator and `k8s/ingress.yaml` put the
hub on your tailnet as its own device, with HTTPS: `https://teamdash-hub.<your tailnet>.ts.net`.
You share that one device with your teammates, as above. The steps, from the operator to letting
your teammates in, are in [`k8s/README.md`](k8s/README.md).

## Logins still matter

Tailscale decides who can reach the hub; the team key and everyone's own login decide who can
use it.
