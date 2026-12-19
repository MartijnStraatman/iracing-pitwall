# Monza race 2026-12-19 (wet): what the data says, what to improve

Race session 90863785 (session 2), BP-Racing #7, Porsche 911 GT3 R (992), 3 h, drivers Maurice Griet
and Martijn Straatman2. Analysed live at ~22:00 UTC (lap 73–79 of ~83) from the hub's
`90863785_2_6.jsonl` and both agents' field logs (`333a4734` Martijn, `d8ad4aca` Maurice). Nothing was
changed or deployed (race day).

## Conditions

- Wet all race, drying towards the end. Field median lap: 131 s (laps 2–6), 124 s (laps 32–41),
  121 s (laps 62–76); a dry GT3 lap at Monza is ~1:47–1:49.
- Every car started on wets (`CarIdxTireCompound` 1). Changes to slicks (1 → 0) from lap 54, ours at lap 60.
- No caution all race.

## Our car (Team car tab): held up

- Fuel per lap from the gauge: Maurice 3.17 L (stint 1, 129 s laps), Martijn 3.40 L (stint 2, 124.5 s),
  Maurice 3.22 L (stint 3). The fuel data's (dry) value is 3.40 L.
- Box advice was right. First stop: box lap 30 advised, came in lap 29 with 7.2 L. Second stop: box lap 59
  advised with +88 L to the finish, came in lap 59 with 1.7 L.
- The finish lap stayed at 82–86 all race. The agent uses the leader's last 6 laps, so the slow pace was
  no problem.
- What was "off the chart" was the opponents' predictions on the Field and Report tabs (the user
  confirmed this), not the team plan.
- The extra stop at lap 31 (63.5 s stationary, +2.9 L top-up, Martijn stayed in) was a **penalty**.
  The hub counts it as an ordinary stop: it is in the pit-loss median, starts a new "stint", and was
  notified as a plain "Pit stop".

## Opponents' predictor (Field, Report): what went wrong

Fuel-stop predictions: **2.69 laps mean error, bias −1.40 laps (too early), 39 % within one lap**
(800 predictions, ~29 fuel stops). In the dry 3 h race pitcore was tuned on it was 0.82 laps.

1. **The dry fuel per lap was too high in the wet.** Cars that ran their first stint to empty used about
   0.88× their fuel-data value (0.83–0.97; ours 0.93). The model had them empty 3–6 laps before they
   stopped: 474 of the 800 predictions were too early, by 3.45 laps on average.
2. **Overdue cars said "box now" lap after lap.** 83 predictions said "stop now" for a car that kept
   going (#23: 8 laps in a row). Once its estimate hits zero, `_predict` clamps the stop to the car's
   current progress.
3. **Per-car learning made things worse** (2.69, against 2.55 with the plain fuel data). Learning
   *down* worked: after the first stint the wet cars had 3.05–3.32 L/lap. Learning *up* misfired every
   time, always on an early (strategy) stop:
   - `_learn_fpl` read early stops of 28–41 s as fill-ups and got 6.3–8.4 L/lap. That is physically
     impossible, but it was clamped to +12 % rather than thrown away: #19, #23, and #24 (from a correct
     3.16 to 3.94).
   - `_learn_from_stint` took stops with 18–23 L estimated left (under 25 % of the tank) as "came in
     empty": #25, #36, #26 and #8 went to +12 %.
   - Stall times are fuel plus ~21 s of other work, not one or the other. Ours: 58.3 s = 37 s for 92.7 L
     + 21 s, and 60.4 s = 39 s for 98.2 L + 21 s. So "longer than `tire_change_s` means refuel-limited"
     doesn't hold.
4. **Retired cars keep their last prediction** in the Field tab (e.g. #13 still at lap 1).

What would have helped. These are the logged predictions re-scored with a different fuel per lap
(approximate: no raw frames):

| variant | mean error | bias | within 1 lap |
|---|---|---|---|
| as logged (fuel data + per-car learning) | 2.69 | −1.40 | 39 % |
| plain fuel data (the report's shadow) | 2.55 | −1.29 | 39 % |
| learning only downwards | 2.60 | −1.24 | 39 % |
| fuel data × 0.95 for everyone | 2.45 | +0.07 | 30 % |
| fuel data × our car's measured/fuel-data ratio (live) | 2.34 | +0.21 | 32 % |
| fuel data × field median of clean stops (live) | 3.01 | −1.10 | 30 % |

A wet correction removes the bias, but it doesn't make predictions more often right. What dominates
is the per-car spread (±8 %, and only weakly linked to pace: r = −0.21) and the strategy stops
(early swaps, tyres). In a wet race, two laps of noise is about what a fuel model can do. The aim is
no bias, plus a display that is honest about how uncertain the prediction is.

## Bug: a driver swap is recorded as two stops (not rain)

- At laps 29/30 and 59/60 the handover ended the visit. The outgoing PC sent "out" with no progress
  (the car left that PC's world). 0.8 s later the incoming PC, now driving, sent a new "in". That was
  20.3 s and 27.7 s after the first "in", just over the hub's 20 s merge window (`TeamCar._pit`).
- Effects:
  - 5 stops instead of 3 (two swaps plus the lap-31 penalty).
  - The fuel added is wrong: +71.4 L recorded for a real +92.7 L (7.2 → 99.9 L), and +56.1 L for +98.2 L.
  - Lane times and pit loss are wrong: 19.5 s + 64.1 s instead of 84.4 s. The pit loss median is 59 s;
    a swap stop really costs ~75–78 s. The penalty (~80 s lost) shouldn't count in that median at all.
  - Each swap adds a phantom one-lap stint, so notifications said "stint 3" and "stint 6" for stints 2
    and 3.
  - Each swap sent two "Pit stop" notifications. The first said "Maurice stays in"; the second had the
    wrong litres.
- Fix: in `TeamCar._pit`, continue the open stop when an "in" arrives a few seconds after its "out",
  at the same place (progress within ~0.1 lap), and that "out" had no progress (the car left the
  world). Stall times already sum per agent; fuel in comes from the first driving reading, fuel out
  from the last. Add a test: `simulate_team` swaps with the world blink on both PCs.

## Not hit today: rain arriving mid-race would freeze the Team car's fuel per lap and lap time

- `TeamCar.lap_list` counts a lap as green only if it is ≤ 1.07 × the 25th-percentile lap of the
  *whole race*. I replayed today's laps with a dry first 30 laps (15 % faster, 8 % more fuel). From
  lap 31 to lap 73 not one wet lap counted, so fuel per lap stayed at 3.42 L and the lap time at
  113.6 s for the rest of the race. The result: box lap too early, too much fuel added, maybe an extra
  stop advised.
- pitcore's `CarState.avg_lap` (best of the whole race × 1.07) has the same problem going from dry to
  wet: the opponents' finish lap comes out too many laps.
- The agent's `_avg_lap` uses only the last 6 laps, so it adapts within ~6 laps. That's fine.
- Fix: measure the reference over the last ~10 laps, or start it again when the tyre compound or track
  wetness changes. Test with a rain shower in `simulate_team` (deterministic: lap times +18 % and
  fuel −10 % from lap N).

## To do, in order

Done 2026-12-20, uncommitted and not deployed (tests in `tests/test_rain_race.py`):

1. **Done.** One swap = one stop. `TeamCar._pit` carries a visit on when an "in" comes back at the same
   place after an "out" without progress (`_same_visit`); the earliest "in" and the first driving reading
   set the entry, the last driving reading the fuel out. A hub file from before joins on load
   (`loaded()`): today's race gives 3 stops, +92.66 L and +98.18 L, pit loss 77.8 s. `simulate_team` now
   swaps 8 s into the stall with the car out of both PCs' world for 1 s; the old teamcore splits every swap
   there. Notifications wait 120 s after such an "out" before they call the stop done.
2. **Done.** Rolling green reference: teamcore against the 25th percentile of the last 8 laps, pitcore's
   `avg_lap` over the last 8. A dry-to-wet test re-bases by lap 38 of a shower from lap 32.
3. **Done.** Upward learning only when the car came in on its last 2 laps by the estimate and ≤ 25 % over
   its base, in `_learn_from_stint` and `_learn_fpl`; a compound change takes `tire_change_s` off the fill
   time. Learning down unchanged. The dry simulators score exactly as before.
4. **Done.** Wet factor: on wets in a session declared wet a car's base is its fuel data ×
   `wet_fuel_factor` (0.95, a Fuel data setting). The hub replaces it with our own car's ratio: wet laps ÷
   dry laps this session, else ÷ our fuel data (Monza: 0.93), in 0.02 steps, sent with the fuel data. In
   `simulate_team --field --rain` the wet predictions' bias is −3.2 laps without a factor, −1.4 with 0.95
   for everyone, −0.5 with the measured 0.92.
5. **Done.** The Field tab says "overdue N laps" for a car past its fuel by our numbers (≥ 0.5 lap) and
   tags cars on wets. Retired cars already showed "out".
6. **Done, the opponents' part unverified.** Penalty: the agent adds `penalty` to a pit event when the car
   had the black flag (driving PC's `SessionFlags`, or `CarIdxSessionFlags` on any PC) within 120 s before
   or during the visit; the hub keeps such a stop out of the stints and the pit loss, notifies "Penalty,
   lap N" and tags it. pitcore does the same for opponents from `CarIdxSessionFlags`: own kind, no
   learning, not scored. Whether iRacing sets that for other cars is still to check live.
7. **Done.** Conditions: the agent sends `wetness`, `precip`, `declared_wet` and our tyre compound with
   every snapshot, `compound` and `wet` with every lap. Team car shows them as a chip, the Field tab the
   wet factor and a banner, the Report a dry/wet table (fuel and final stops).
8. **Not done: bigger than today's changes.** pitpredict's repo is still at its first commit (2026-11-21),
   so none of five weeks of model changes went back, today's included. Our `pitcore.py` drops in and runs,
   but on pitpredict's fake race it scores 26 predictions instead of 345 (true before today too). A sync of
   its own, see CLAUDE.md's open items.

## Race tab: the map worked, the dots sometimes stuttered back and forth

The user's verdict: "map worked good, sometimes dots went back and forth like stuttering, but overall
good". I couldn't measure the stutter: the hub saves the positions only once per lap. These are the
likely causes, from the code:

1. **Extrapolating at the average pace.** Between polls `raceFrame` moves each dot at 1 / (its average
   lap) for up to 3 s, then eases it toward the next real position. At Monza a car does ~80 m/s on the
   straights and ~22 m/s in the chicanes, against an average of ~46 m/s. So after 1 s in a chicane the
   real position is ~25 m *behind* the dot, and the dot slides back. Most likely the main cause.
2. **Two PCs' views of the field take turns.** Every agent sends the board (1 Hz each), and
   `Board.set_pos` takes any board that is at most 0.25 s older (session time) than the last. Each PC's
   sim places the other cars a little differently, and its `SessionTime` isn't exactly the other PC's.
   With two agents the board alternates between the two views, about twice a second.
3. **Arrival time stands for when the board was taken.** `board_age` comes from when the board reached
   the hub, so a PC with more lag sends positions that are older than they look.

Fixes, in order (the first two done 2026-12-20: in a real-time simulator run all five dots moved
forward every frame; the third is left for later):
- **Dashboard only:** don't extrapolate. Keep the last two positions per car with their times, draw the
  dots ~1 s in the past, and interpolate between them. Never move a dot backwards unless the jump is
  reset-sized (> 0.08 lap, as now). The dots lag about a second behind, which a strategy screen doesn't
  mind.
- **Hub:** take the board from one agent at a time, kept while it's fresh (< 3 s), like the field's
  primary source, so two PCs' views don't alternate.
- **Later, needs the agent:** the outline recorder already integrates the driving car's speed. Save the
  speed per outline point, so the page can move a dot at the track's real pace profile, scaled to each
  car's lap time.

To check: the simulator's cars run at a steady speed, so they won't show it. Give `simulate_team` a
speed profile (slow corners) and two agents, or log `/api/race` for a few minutes in the next live
session.

## Still to check

- The crew chief's pit menu: does it reach the driver's PC? Not checked in this race. The stops recorded
  100 L in the menu, which is iRacing's default. Check it in the next practice, before the auto pit fuel
  work.
- `CarIdxSessionFlags`: does it show other cars' black flags? Look at a penalty in the next race (Field
  tab: the stop should be tagged "penalty").
- The dots on the Race tab in a live session: still smooth at real speed with real corners?
- The wet factor in a live wet session: the Field tab's header should show "wet ×0.9x our car" after our
  car's third green lap on wets.
