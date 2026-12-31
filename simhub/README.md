# SimHub dashboard for the EPLab RDP-X

`RDP-X Fuel and Standings.simhubdash`: two screens for a 4" VoCore display (800x480), iRacing only, no
extra SimHub plugins. It works on its own: no agent or hub needed.

> **Not tested in SimHub, iRacing or on the display yet.** The formulas are checked in made-up races
> (`tests/test_simhub.py`: laps, a pit stop, a driver swap, several classes), in a stand-in for SimHub.
> Try it in practice before a race.

![Both screens with sample data](preview.png)

**Fuel:** fuel in litres and laps left, fuel time (how long you can drive), the last clean lap's fuel, the
average of the last 5 clean laps, race time left.

**Standings:** your class; with more than 10 cars the top 3 and the 7 around you. Last lap and gap to the
class leader (best lap outside a race). A minus: ahead of the class leader on the road, but iRacing changes the
places only at the line. Your own row is in the team's orange, a car in the pit lane says *PIT* in yellow.

## Install

1. Double-click the `.simhubdash` file on the PC with SimHub.
2. Choose the dashboard for the RDP-X in SimHub.
3. Tap the display to change screen, or map SimHub's next-screen action to a button.

## How it calculates

- Only clean laps count: complete, no pit road, full-course caution or refuelling. History starts again each session.
- Fuel time = fuel / 5-lap average x the average time of those laps. Until the first clean lap: SimHub's own estimate.
- Fuel is yellow under 4 laps, red under 2. Fuel time is green, *to the finish*, when it covers the race time
  left plus two laps: the leader finishes the lap when the clock runs out, and then we finish ours.
- iRacing gives the fuel only to the PC of the driver in the car, so while a teammate drives, your fuel and fuel time show `--`
  and the last lap and the average stay your own.

## Change it

Edit it in SimHub's Dash Studio, or change `build_dash.py` and run `python simhub/build_dash.py`.
