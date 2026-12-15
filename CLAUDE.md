# CLAUDE.md – iracing-pitwall (teamdash)

Live team dashboard for iRacing endurance races with driver swaps: who's driving, fuel, fuel
per lap, box lap, fuel to the finish, next-stop amount, stints, pit stops, lap times per driver.
Owner: team BP-Racing, car #10, Ferrari 296 GT3, 3-hour races. Races on Windows with Python + uv.
The hub is meant to run on a home-lab Kubernetes cluster (3× NUC, Talos Linux) behind Tailscale.

## Layout

| path | what |
|---|---|
| `agent.py` | Runs next to iRacing on every teammate's PC (pyirsdk). Works out whether this PC's user drives the team car; sends `snap`, `lap` and `pit` messages to the hub. `HubClient` posts from a background thread: `lap`/`pit` messages are never dropped (kept and resent while the hub is unreachable), only the newest snapshots are sent. |
| `hub.py` | Stdlib-only HTTP server. `POST /api/push`, `GET /api/state` (team key via `X-Team-Key` header or `?key=`), `GET /api/health`, `GET /` (dashboard). Persists to `<data>/<sub>_<session>_<car>.jsonl`, reloads on start. Key from `--key` or `$TEAMDASH_KEY` (never printed when it comes from the env). |
| `teamcore.py` | `TeamCar`: merges all agents' messages into laps, stints, pit stops, per-driver stats and the fuel plan (`plan()`); `view()` is what the dashboard gets. |
| `dashboard.html` | Single-file vanilla JS page, no build step. Polls `/api/state` every second. |
| `simulate_team.py` | Deterministic fake 3 h Misano race (seed 3): two drivers swapping at every stop, collision on lap 15 (+5 % fuel), a caution. Drives real `TeamAgent`s through a fake irsdk view per teammate. `--live` serves the dashboard, `--http` goes through `HubClient`. |
| `tests/` | `unittest` suite on top of the simulator (full race vs truth, fuel plan, key, restart, PC drop-out, pit-event gating, HTTP path). |
| `kustomization.yaml`, `k8s/` | Kubernetes deployment: kustomize-generated ConfigMap with the three hub files, stock `python:3.13-slim`, PVC, Service annotated for the Tailscale operator. Runbook: `k8s/README.md`. |

## Commands

```
uv sync
uv run python -m unittest discover -s tests -v      # run before every commit
uv run simulate_team.py                             # prints hub vs truth
uv run simulate_team.py --live --speed 20           # http://localhost:8765/?key=demo
uv run hub.py --key K
uv run agent.py --hub http://<hub>:8765 --key K --name X
kubectl apply -k .                                  # cluster, see k8s/README.md
```

## iRacing facts this relies on

- `FuelLevel` and the other `Player*`/private vars are only valid on the PC of the driver in the
  car; a teammate spectating reads 0.0 (seen in a real race log).
- Driving detection: `DriverInfo.DriverUserID == Drivers[DriverCarIdx].UserID`, or `IsOnTrack`
  and fuel > 0. **Not yet verified in a live team session** – the first thing to check.
- `CarIdx*` arrays (LapCompleted, LapDistPct, OnPitRoad, Position, LastLapTime) are public on every PC.
- `SessionState` 4 = racing. Pit events are only emitted while racing (no "stops" on the way to
  the grid or after the flag).
- `CarIdxLastLapTime` updates a moment after the line, so lap records are finalized 1 s later.

## Design decisions

- Pit stops come from explicit `pit` in/out events sent by every agent, not from snapshot
  transitions (snapshots get dropped when the hub is slow or down, which lost stops over HTTP).
  The hub merges reports of the same moment (within 20 s): fuel in from the outgoing driver's
  PC, fuel out from the incoming one, stall time summed per agent.
- Fuel per lap = mean of the last 5 *valid* laps: green (no pit/caution, ≤ 1.07× the
  25th-percentile lap time), full fuel reading (not a swap lap), within 0.7–1.3× the median.
  Lap-time stats use green laps and need no fuel reading.
- A lap's stint = number of stops that started before the lap's line crossing (the in-lap
  belongs to the next stint).
- Box lap = floor(progress + fuel/fpl − reserve 0.3). Last stop adds fuel to the finish + 1 lap.
- Finish lap: the agent estimates it from the race clock and the leader's pace; in a timed race
  the hub subtracts our remaining stops × pit loss (median of measured lane time minus that
  stretch at race pace; default 55 s), iterated with stops-needed until consistent.
- Driving PC silent > 6 s: the plan continues on an estimate (last fuel − laps since × fpl)
  until the next pit stop; the dashboard shows `~` and a banner naming whose agent to check.
- Dashboard follows the most recently active session unless one is picked; shows sessions
  active in the last 12 h.
- Charts: text always in text colours (never series colours), driver colours `--d1..--d4` in
  fixed order, dot charts, one y-axis, legend for ≥ 2 series, light and dark mode.

## Conventions

- Python ≥ 3.10: no 3.12-only syntax (e.g. nested same-quote f-strings). `hub.py` and
  `teamcore.py` stay stdlib-only; the agent needs only `pyirsdk`.
- Keep the simulator deterministic; tests assert against its truth (`race.truth_laps`,
  `race.truth_stops`).
- Plain-language UI text for drivers; laps are "lap N" = the lap being driven (progress 23.97 → lap 24).

## Open items

- First live team session: verify DRIVING/crew detection, stop detection across a real swap,
  and the finish-lap estimate.
- Not yet deployed to the cluster: check the default StorageClass; with Cilium kube-proxy
  replacement the Tailscale proxy needs `socketLB.hostNamespaceOnly=true`.
- Related tools that live outside this repo: pitpredict (opponents' stops from VRS fuel data,
  live/report HTML) and brakecoach (brake-point coach from `.olap`/`.blap` reference laps).
