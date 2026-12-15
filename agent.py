"""Team agent: runs on every teammate's PC next to iRacing and feeds the team hub.

    uv run agent.py --hub http://100.101.102.103:8765 --key OURSECRET --name Bas

Only the PC of the driver who is currently in the car can read the car's fuel. This agent
works out from iRacing's session info whether that's you (your user ID = the car's current
driver), and then also sends the car's private data. When you hand the car over, your PC
goes quiet on fuel and your teammate's PC takes over automatically - nothing to switch.

Every agent (driving or not) also sends what everyone can see: position, laps, pit road,
lap times and the race clock, so the dashboard keeps working if one PC drops out.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import queue
import secrets
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request

FLAG_CAUTION = 0x4000 | 0x8000
STATE_RACING = 4
LAPS_UNLIMITED = 32767


def parse_num(v, default=None):
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().split()[0])
    except (ValueError, IndexError):
        return default


def norm_pct(v):
    p = parse_num(v)
    if p is None:
        return None
    return p / 100.0 if p > 1.0001 else p


def _get(ir, key, default=None):
    try:
        v = ir[key]
    except Exception:
        return default
    return default if v is None else v


class TeamAgent:
    """Turns iRacing telemetry into hub messages. tick() is called ~10x per second."""

    def __init__(self, name, snap_every=0.5):
        self.name = name
        self.agent_id = secrets.token_hex(4)
        self.snap_every = snap_every
        self.last_snap = -1e9
        self.session = None            # (sub, session_num, car)
        self._reset_laps()
        self.recent = {}               # car idx -> recent distinct lap times (public)
        self.last_seen_lap = {}
        self.green_t = None

    def _reset_laps(self):
        self.prev_lc = None
        self.cross_t = None
        self.lap_fuel0 = None
        self.lap_inc0 = None
        self.lap_pit = False
        self.lap_caution = False
        self.pending = []
        self.was_driver = False
        self.prev_pit = None
        self.stall_s = 0.0
        self.prev_t = None

    # ---- helpers ----------------------------------------------------------------
    def _track_lap_times(self, lastlap):
        for i, v in enumerate(lastlap):
            if v and v > 0 and self.last_seen_lap.get(i) != v:
                self.last_seen_lap[i] = v
                self.recent.setdefault(i, []).append(v)
                del self.recent[i][:-6]

    def _avg_lap(self, idx):
        vals = self.recent.get(idx) or []
        if not vals:
            return None
        best = min(vals)
        vals = [v for v in vals if v < best * 1.10][-5:]
        return statistics.median(vals)

    # ---- main -------------------------------------------------------------------
    def tick(self, ir, wall):
        di, wi, si = _get(ir, "DriverInfo"), _get(ir, "WeekendInfo"), _get(ir, "SessionInfo")
        t = _get(ir, "SessionTime")
        lcs = _get(ir, "CarIdxLapCompleted")
        if not di or not wi or t is None or lcs is None:
            return []
        car = int(di.get("DriverCarIdx", -1))
        if car < 0:
            return []
        snum = int(_get(ir, "SessionNum", 0))
        sub = int(wi.get("SubSessionID") or 0)
        if (sub, snum, car) != self.session:
            self.session = (sub, snum, car)
            self._reset_laps()
            self.green_t = None
        stype = "?"
        for s in (si or {}).get("Sessions", []) or []:
            if s.get("SessionNum") == snum:
                stype = s.get("SessionType", "?")
        drivers = {int(d["CarIdx"]): d for d in di.get("Drivers", []) or []}
        me = drivers.get(car, {})
        my_id = di.get("DriverUserID")
        fuel = _get(ir, "FuelLevel")
        on_track = bool(_get(ir, "IsOnTrack", False))
        # you drive when the car's current driver is you; "in the car with fuel" as a safety net,
        # because a crew member's PC reads 0 fuel and is never on track
        ids_match = my_id is not None and me.get("UserID") is not None and me.get("UserID") == my_id
        driving = ids_match or (on_track and (fuel or 0) > 0)
        role = "driver" if driving else "crew"

        pct = _get(ir, "CarIdxLapDistPct")
        onpit = _get(ir, "CarIdxOnPitRoad")
        pos = _get(ir, "CarIdxPosition")
        cpos = _get(ir, "CarIdxClassPosition")
        lastlap = _get(ir, "CarIdxLastLapTime")
        best = _get(ir, "CarIdxBestLapTime")
        self._track_lap_times(lastlap or [])
        state = int(_get(ir, "SessionState", 0))
        caution = bool(int(_get(ir, "SessionFlags", 0)) & FLAG_CAUTION)
        if self.green_t is None and state >= STATE_RACING and stype.lower().startswith("race"):
            self.green_t = t

        lc = lcs[car]
        our_prog = lc + pct[car] if lc is not None and lc >= 0 and pct and pct[car] >= 0 else None
        car_on_pit = bool(onpit[car]) if onpit else False
        msgs = []

        # ---- pit road in/out: explicit events, so a dropped snapshot can't lose a stop ----
        dt = t - self.prev_t if self.prev_t is not None else 0.0
        self.prev_t = t
        # only while racing: not the drive from the pits to the grid, nor into the pits after the flag
        if self.prev_pit is not None and car_on_pit != self.prev_pit and state == STATE_RACING:
            ev = {"type": "pit", "phase": "in" if car_on_pit else "out", "t": t,
                  "progress": round(our_prog, 4) if our_prog is not None else None,
                  "driver": me.get("UserName"), "fuel": round(fuel, 3) if driving and fuel is not None else None}
            if not car_on_pit:
                ev["stall_s"] = round(self.stall_s, 1)
            else:
                self.stall_s = 0.0
            msgs.append(self._stamp(ev, role, sub, snum, car, wall))
        self.prev_pit = car_on_pit
        if car_on_pit and driving and bool(_get(ir, "PlayerCarInPitStall", False)) and 0 < dt < 2:
            self.stall_s += dt

        # ---- laps ---------------------------------------------------------------
        team_inc = _get(ir, "PlayerCarTeamIncidentCount") if driving else None
        if driving != self.was_driver:          # handed over / took over mid-lap: this lap is partial
            self.lap_fuel0 = None
            self.lap_inc0 = None
            self.was_driver = driving
        if lc is not None and lc >= 0:
            if self.prev_lc is None:
                self.prev_lc, self.cross_t = lc, None
            elif lc == self.prev_lc + 1:
                rec = {"type": "lap", "lap": lc, "driver": me.get("UserName"), "t": t,
                       "pit": self.lap_pit or car_on_pit, "caution": self.lap_caution or caution,
                       "_cross_dt": (t - self.cross_t) if self.cross_t is not None else None,
                       "_last_at_cross": lastlap[car] if lastlap else None}
                if driving:
                    if self.lap_fuel0 is not None and fuel is not None:
                        rec.update(fuel_start=round(self.lap_fuel0, 3), fuel_end=round(fuel, 3),
                                   fuel_used=round(self.lap_fuel0 - fuel, 3), partial=False)
                    else:
                        rec["partial"] = True
                    if self.lap_inc0 is not None and team_inc is not None:
                        rec["incidents"] = int(team_inc) - int(self.lap_inc0)
                self.pending.append((t + 1.0, rec))
                self.prev_lc, self.cross_t = lc, t
                self.lap_pit, self.lap_caution = car_on_pit, caution
                self.lap_fuel0 = fuel if driving else None
                self.lap_inc0 = team_inc if driving else None
            elif lc != self.prev_lc:            # jumped (reset, tow, rejoin): start clean
                self.prev_lc, self.cross_t = lc, None
                self.lap_fuel0, self.lap_inc0 = None, None
        self.lap_pit = self.lap_pit or car_on_pit
        self.lap_caution = self.lap_caution or caution
        # finalize lap times ~1 s after the line (iRacing updates the lap time a moment later)
        keep = []
        for due, rec in self.pending:
            if t < due:
                keep.append((due, rec))
                continue
            cross_dt = rec.pop("_cross_dt")
            rec.pop("_last_at_cross")
            v = lastlap[car] if lastlap else None
            if v and v > 0 and (cross_dt is None or abs(v - cross_dt) < 1.0):
                rec["lap_time"] = round(v, 3)
            elif cross_dt:
                rec["lap_time"] = round(cross_dt, 3)
            msgs.append(self._stamp(rec, role, sub, snum, car, wall))
        self.pending = keep

        # ---- snapshot -------------------------------------------------------------
        if wall - self.last_snap >= self.snap_every:
            self.last_snap = wall
            msgs.append(self._snap(ir, di, wi, stype, me, drivers, role, driving, t, our_prog, car, car_on_pit,
                                   pos, cpos, lastlap, best, lcs, pct, state, caution, fuel, sub, snum, wall))
        return msgs

    def _stamp(self, m, role, sub, snum, car, wall):
        m.update({"from": self.name, "agent_id": self.agent_id, "role": role, "sub": sub,
                  "session_num": snum, "car": car, "wall": wall})
        return m

    def _finish(self, ir, car, our_prog, lcs, pct, pos):
        """When the race ends for us: our lap count at the chequered flag, the leader's, how many
        seconds until the leader takes the flag, and whether time or laps decide the end."""
        prog = {i: lcs[i] + pct[i] for i in range(len(lcs)) if lcs[i] is not None and lcs[i] >= 0 and pct[i] >= 0}
        if not prog or our_prog is None:
            return {}
        leader = next((i for i in prog if pos and pos[i] == 1), None)
        if leader is None:
            leader = max(prog, key=prog.get)
        lprog = prog[leader]
        lavg = self._avg_lap(leader)
        lf, kind = None, None
        laps_rem = _get(ir, "SessionLapsRemainEx")
        if laps_rem is not None and 0 <= laps_rem < LAPS_UNLIMITED:
            lf, kind = int(lcs[leader]) + int(laps_rem), "laps"
        trem = _get(ir, "SessionTimeRemain")
        if trem is not None and 0 <= trem < 86400 * 2 and lavg:
            tf = math.ceil(lprog + trem / lavg)
            if lf is None or tf < lf:
                lf, kind = tf, "time"
        if lf is None:
            return {}
        out = {"leader_finish": float(lf), "finish_kind": kind}
        ttf = (lf - lprog) * lavg if lavg else None
        if ttf is not None:
            out["finish_in_s"] = round(ttf, 1)
        if leader == car:
            out["finish"] = float(lf)
            return out
        oavg = self._avg_lap(car) or lavg
        if ttf is not None and oavg:
            out["finish"] = float(min(lf, math.ceil(our_prog + ttf / oavg)))
        return out

    def _snap(self, ir, di, wi, stype, me, drivers, role, driving, t, our_prog, car, car_on_pit,
              pos, cpos, lastlap, best, lcs, pct, state, caution, fuel, sub, snum, wall):
        fin = self._finish(ir, car, our_prog, lcs, pct, pos)
        trem = _get(ir, "SessionTimeRemain")
        laps_rem = _get(ir, "SessionLapsRemainEx")
        m = {"type": "snap", "t": t,
             "meta": {"track": " - ".join(x for x in (wi.get("TrackDisplayName"), wi.get("TrackConfigName")) if x),
                      "track_len_m": (parse_num(wi.get("TrackLength"), 0) or 0) * 1000,
                      "car_name": me.get("CarScreenName"), "car_number": me.get("CarNumber"),
                      "team": me.get("TeamName"), "car_class": me.get("CarClassShortName"),
                      "current_driver": me.get("UserName"), "session_type": stype},
             "race": {"state": state, "caution": caution,
                      "time_remain": trem if trem is not None and 0 <= trem < 86400 * 2 else None,
                      "laps_remain": laps_rem if laps_rem is not None and 0 <= laps_rem < LAPS_UNLIMITED else None,
                      "our_prog": round(our_prog, 4) if our_prog is not None else None,
                      "pos": pos[car] if pos else None, "class_pos": cpos[car] if cpos else None,
                      "on_pit_road": car_on_pit,
                      "last_lap": lastlap[car] if lastlap and lastlap[car] > 0 else None,
                      "best_lap": best[car] if best and best[car] > 0 else None,
                      "avg_lap": self._avg_lap(car), "finish": fin.get("finish"),
                      "leader_finish": fin.get("leader_finish"), "finish_in_s": fin.get("finish_in_s"),
                      "finish_kind": fin.get("finish_kind"), "green_t": self.green_t}}
        if driving:
            tank = parse_num(di.get("DriverCarFuelMaxLtr"))
            pctl = norm_pct(di.get("DriverCarMaxFuelPct"))
            m["priv"] = {"fuel": round(fuel, 3) if fuel is not None else None,
                         "tank_l": tank, "fuel_limit": pctl,
                         "usable": round(tank * (pctl if pctl is not None else 1.0), 2) if tank else None,
                         "in_stall": bool(_get(ir, "PlayerCarInPitStall", False)),
                         "on_track": bool(_get(ir, "IsOnTrack", False)),
                         "incidents_team": _get(ir, "PlayerCarTeamIncidentCount"),
                         "incidents_me": _get(ir, "PlayerCarMyIncidentCount"),
                         "repair_s": _get(ir, "PitRepairLeft"), "opt_repair_s": _get(ir, "PitOptRepairLeft"),
                         "fast_repairs_used": _get(ir, "FastRepairUsed"),
                         "pit_sv_fuel": _get(ir, "PitSvFuel"), "speed": _get(ir, "Speed")}
        return self._stamp(m, role, int(wi.get("SubSessionID") or 0), int(_get(ir, "SessionNum", 0)), car, wall)


class HubClient:
    """Sends messages to the hub from a background thread; never blocks the telemetry loop.
    If the hub is unreachable, lap records are kept and resent; old snapshots are dropped."""

    def __init__(self, hub_url, key, timeout=3.0):
        self.url = hub_url.rstrip("/") + "/api/push"
        self.key = key
        self.timeout = timeout
        self.q = queue.Queue()
        self.ok = None
        self.sent = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def close(self, timeout=2.0):
        """Stop sending; whatever is still queued is dropped."""
        self._stop.set()
        self._thread.join(timeout)

    def send(self, msgs):
        for m in msgs:
            self.q.put(m)

    def _post(self, msgs):
        data = json.dumps({"messages": msgs}).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "X-Team-Key": self.key})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return r.status == 200

    def _run(self):
        backlog = []
        while not self._stop.is_set():
            try:
                backlog.append(self.q.get(timeout=0.5))
            except queue.Empty:
                pass
            while not self.q.empty():
                backlog.append(self.q.get_nowait())
            if not backlog:
                continue
            laps = [m for m in backlog if m["type"] in ("lap", "pit")]      # never dropped
            snaps = [m for m in backlog if m["type"] == "snap"][-2:]     # only the newest matter
            batch = laps + snaps
            try:
                ok = self._post(batch)
            except urllib.error.HTTPError as e:
                ok = False
                if e.code == 401 and self.ok is not False:
                    print("hub says: wrong team key", file=sys.stderr)
            except (urllib.error.URLError, OSError, TimeoutError):
                ok = False
            if ok != self.ok:
                print("hub: connected" if ok else f"hub: can't reach {self.url} - retrying", flush=True)
                self.ok = ok
            if ok:
                self.sent += len(batch)
                backlog = []
            else:
                backlog = laps[-500:] + snaps
                self._stop.wait(1.0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hub", required=True, help="hub address, e.g. http://100.101.102.103:8765")
    ap.add_argument("--key", required=True, help="team key the hub was started with")
    ap.add_argument("--name", default=os.environ.get("USERNAME") or os.environ.get("USER") or "me",
                    help="your name on the dashboard")
    ap.add_argument("--hz", type=float, default=10.0, help="telemetry reads per second")
    args = ap.parse_args()
    try:
        import irsdk
    except ImportError:
        sys.exit("pyirsdk is not installed: uv sync")
    client = HubClient(args.hub, args.key)
    agent = TeamAgent(args.name)
    ir = irsdk.IRSDK()
    connected = False
    last_role = None
    print(f"agent '{args.name}' -> {args.hub}  (Ctrl+C to stop)\nwaiting for iRacing…")
    try:
        while True:
            if not (ir.is_initialized and ir.is_connected):
                if connected:
                    print("iRacing closed, waiting…")
                    connected = False
                    ir.shutdown()
                ir.startup()
                time.sleep(1)
                continue
            if not connected:
                print("connected to iRacing")
                connected = True
            ir.freeze_var_buffer_latest()
            try:
                msgs = agent.tick(ir, time.time())
            finally:
                ir.unfreeze_var_buffer_latest()
            client.send(msgs)
            for m in msgs:
                if m["type"] == "snap" and m["role"] != last_role:
                    last_role = m["role"]
                    print("you are DRIVING - sending the car's fuel data" if last_role == "driver"
                          else "you are crew - your teammate's PC sends the car's fuel data")
            time.sleep(1.0 / args.hz)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
