# iracing-pitwall – iRacing team dashboard

> **Experimental.** This is an experimental app for now. One team uses it in its own races, and it
> has been through one real race so far (Monza, December 2026). Some of what it reads from iRacing
> hasn't been checked in a live race yet (see [Notes and limits](#notes-and-limits)), and the numbers
> are estimates. Use it as a helper next to iRacing's own information, not instead of it, and
> expect things to change.

**[Try it in your browser](https://martijnstraatman.github.io/iracing-pitwall/)**: a recorded, made-up race that's about to need a pit
stop. Nothing to install, no account, and nothing you do in it is saved.

A live view of your team car for every teammate: who's driving, fuel, fuel per lap, when to
box, how much to add, stints, pit stops and lap times per driver. And of the opponents: when
every other car will pit, worked out from its fuel, with a report that scores every prediction
against the real stop. After practice, a Coach page shows each driver where they lose time against
a teammate or a top driver's lap, and what to change.

Built for driver swaps. iRacing only gives the car's fuel to the PC of the driver who is in
the car, so whoever is driving feeds the fuel data. The moment you hand over, your teammate's
PC takes over by itself, and everyone keeps seeing the same picture.

## Screenshots

These come from the simulated race (`uv run simulate_team.py --live --track vir`), about an hour before
the end. Jim and Bas share the Ferrari, and four other cars make their own stops.

**Home**, when nothing is running: the coming race and who drives when, the last session, what to work on,
the drivers' times at that track and the sessions before it. When a session starts, the page goes over to the car by itself.

![Home: the next race at Paul Ricard with its start, laps, stops and stints, the last session at VIR with the track's outline, the corner to work on, the drivers' best laps and recent sessions, with the menu on the left](docs/screenshots/home.png)

**Car**: who's driving, the fuel, when to box (red: this lap) and how much to add, how much fuel
to save to drop a stop, where we'd come out of a stop, the team's incidents against the race's limit, the rivals' next stops, fuel per
lap and lap times per driver, stints and pit stops.

![Car page: the red Box this lap bar with the fuel to add, fuel, incidents against the limit, where we come out of a stop, rivals in our class, lap charts, stints and pit stops](docs/screenshots/team.png)

**On a phone** the same page is one column, with the menu at the bottom:

<img src="docs/screenshots/phone.png" width="300" alt="The Car page on a phone, with the red Box this lap bar">

**Trackmap**: the leaderboard, and every car on iRacing's own map of the track, with a ghost of us
after a stop now.

![Trackmap: the leaderboard with gaps, best and average laps and a row for us after a stop now, beside iRacing's map of VIR with the cars and our pit ghost on it](docs/screenshots/race.png)

**Rival stops**: every opponent's next pit stop, worked out from its fuel, and how good the predictions have
been so far.

![Rival stops: the field with each car's fuel estimate, next stop and window, and the latest stops scored](docs/screenshots/field.png)

**Rival stops, How accurate**: every prediction scored against the real stop.

![Rival stops, How accurate: mean error, bias and accuracy per type of stop](docs/screenshots/report.png)

**Stint plan**, before the race: pick the next race from the season, and see who drives when, how many
laps, and the fuel at each stop, from the drivers' own laps at the track. In this example Bas can only be there from 21:00.

![Stint plan: the season's next race at Paul Ricard with its three starts, and the plan for the one picked: the laps, the stops, and each stint's time, driver, laps and fuel](docs/screenshots/plan.png)

**Driver stats**: each driver's laps, time driven and incidents, with the best and average lap per track.

![Driver stats: a card per driver and the best lap per track with every green lap as a dot](docs/screenshots/drivers.png)

**Coach**: what to work on first, where it is on the track, and speed, throttle and brake in the corners
that cost most. In this example, Bas's laps are copies of a real lap at VIR, and Jim's were made slower
in three corners.

![Coach: what the practice overlay compares Jim with in the car, corner 8 that costs Jim 0.59 s a lap, a track map with the three costliest corners in yellow, and speed, throttle and brake through each of them against Bas](docs/screenshots/coach.png)

**Compare laps**: two laps from iRacing's telemetry files, which the agents send by themselves. It
shows where one lap loses time, corner by corner on iRacing's map, and along the lap: gap, speed,
throttle, brake and gear. In this example, a real lap at VIR is compared with a copy of it made
slower in three corners.

![Compare laps: Jim is 1.9 s slower than Bas, the three corners where he loses most, and the track coloured by who is faster where](docs/screenshots/compare.png)

![Compare laps along the lap: gap, speed, speed difference, throttle, brake, acceleration and gear of both laps](docs/screenshots/compare-charts.png)

## How it works

```
  Jim's PC                       Bas's PC
  iRacing + agent.py             iRacing + agent.py
         \                          /
          \   laps, pit stops,     /
           \  fuel (driver only)  /
            v                    v
       hub.py  (a server that stays on: ours runs on the home-lab cluster;
                      |     or one PC that stays on for the race)
       dashboard in any browser: https://<hub address>/  (everyone logs in)
       (second screen, tablet, phone - for everyone on the team)
```

- **agent.py** runs on every teammate's PC next to iRacing. It works out from the session info
  whether you are the one in the car; if so it also sends the fuel, incidents and damage.
  Everything else (position, lap times, pit lane, race clock) every agent sends, so the
  dashboard keeps going if one PC drops out. Every agent also runs the opponents' pit-stop
  predictor (below) and sends its predictions.
- **hub.py** runs on one PC. It merges what the agents send into one picture of the car,
  works out the fuel plan, saves laps, stops and predictions to `hub_data/` (a restarted hub
  carries on where it was), keeps the fuel data and serves the dashboard. Plain Python, no
  extra packages, almost no CPU.
- The **dashboard** refreshes by itself: the team car and the race every second, the field
  every 2 seconds, the report and the drivers every 10 seconds. The menu (on the left; on a phone at
  the bottom) has *Home*; under *Race*: *Car*, *Trackmap*, *Rival stops*, *Stint plan*; under *Improve*: *Coach*,
  *Compare laps*, *Driver stats*; under *Setup* (experimental): *Setups*, *Setup files*; under *Team*: *Sessions*, *Fuel data*;
  and your name, for the team and your account.

## Install (every teammate)

With [uv](https://docs.astral.sh/uv/), in the repo folder:
```
uv sync
```
Without uv: `pip install pyirsdk` and use `python` instead of `uv run`.

On the Windows PC with iRacing, `start-agent.ps1` starts the agent for you. Once, in a
PowerShell window in the repo folder:
```
powershell -ExecutionPolicy Bypass -File .\start-agent.ps1 -Shortcut
```
It asks for the hub's address, your agent key and your name (kept in
`%APPDATA%\teamdash\agent.json`, outside the repo) and puts a *teamdash agent* shortcut on the
desktop. Before each race, double-click it: it runs `git pull`, checks that the hub answers and
starts the agent. `-Setup` enters the settings again (e.g. a new key).

## Connect your PCs

Agents and browsers need to reach the hub. A hub on a PC answers on port 8765, so its address is
`http://<that PC's address>:8765`. Your teammate is in another house, behind another router, and
home routers don't let connections in from outside. Some ways:

- **Same house**: the hub PC's local IP, e.g. `http://192.168.1.20:8765`.
- **A private network** between your PCs, e.g. Tailscale (optional): nothing is opened to the
  internet and no router settings are needed. How to set it up: [`TAILSCALE.md`](TAILSCALE.md).
- **Port forwarding**: forward TCP 8765 on the hub owner's router to the hub PC and use the
  public IP. Works, but then the hub is on the internet with only the logins and keys in front
  of it, over plain http.
- **Cloudflare quick tunnel**: `cloudflared tunnel --url http://localhost:8765` on the hub PC
  prints an `https://….trycloudflare.com` address; use that as the hub address (it changes
  every time you start the tunnel).

### Hub on a home server / Kubernetes

The hub doesn't have to run on a racing PC: anything that stays on works. For a Kubernetes
cluster (manifests for Talos included) see [`k8s/README.md`](k8s/README.md).

## Race day

The step-by-step checklist for the team (rehearsal, before the start, during the race, what to
do when something breaks) is in [`RACE_DAY.md`](RACE_DAY.md).

1. **Hub** - on a server or cluster that stays on (ours runs on a home-lab cluster), there's
   nothing to start: ask whoever runs it for its address and the team key. Else on one PC (see
   *Connect your PCs*):
   ```
   uv run hub.py --key bp10-misano
   ```
   Pick any key and give it to your teammates; it keeps strangers out. Use the same key when
   you restart the hub. Its address is then `http://<that PC's address>:8765`.
2. **Agent** - on every teammate's PC: double-click the *teamdash agent* shortcut
   (`start-agent.ps1`, see *Install*), which pulls first. By hand: `git pull` in the repo
   folder, then:
   ```
   uv run agent.py --hub <hub address> --key <team key> --name Jim
   ```
   It prints `you are DRIVING - sending the car's fuel data` or `you are crew ...` and
   switches by itself at every driver swap. Starting late is fine. If it prints
   `!! this agent (...) is not the version the hub runs`, stop it (Ctrl+C) and start it again
   with the shortcut (by hand: `git pull` first); until then the dashboard shows that PC as *old agent*.
3. **Dashboard** - open the hub's address in any browser, a phone too, and log in with your
   name and password. The browser stays logged in (until you press *Log out*, change your
   password, or don't open it for 180 days), so bookmark the address. Accounts:
   - **The first time** nobody has one: the dashboard asks for the team key, your name and a
     password. That account owns the team and is the hub's admin.
   - **Teammates** get an invite link from a team owner (your name in the menu → *Make an
     invite link*, send it in the team chat). They choose their name and password with it.
     Someone who already has an account (in another team) enters its name and password, and is
     then in both teams: a picker above your name in the menu switches between them.
   - **Forgotten password**: a team owner makes a *Password link* next to the name. If nobody
     can, on the hub: `uv run hub.py --data <folder> --reset-link <name>` (on the cluster: see
     [k8s/README.md](k8s/README.md)).
   - **Own agent key**: on the same page, *New key* makes a key for your PC's agent
     (`--key <your key>`), so the hub knows whose PC sent what and a teammate who leaves takes
     his key with him. The team key keeps working for every agent.
   - **More teams** on the same hub: the admin adds one under *Teams on this hub* and sends its
     owner the link. Every team sees only its own sessions, laps, fuel data and agents.
   - **Notifications**: under *Notifications* on the same page, tick what you want to hear
     about, by email and/or push: a session starts, someone gets in the car, a pit stop is done,
     *You drive next* (about 15 minutes before your stint, when the team follows a stint plan), box this lap,
     the driving PC goes quiet, an incident, close to the incident limit (a
     penalty or the limit one contact away, or reached), a drive report when a driver gets out,
     a session report at the end. Enter your email address, and your name as it shows in iRacing (then
     you aren't told when you get in the car yourself). *Turn on notifications on this device*
     on every phone or PC that should get push; on an iPhone or iPad first Share → *Add to Home
     Screen*, then open teamdash from the Home Screen and turn them on there. *Send me a test*
     shows that it works.
4. **Fuel data** - open *Fuel data*, pick the **track** and the **car** from the lists
   (iRacing's own names; type a few letters, e.g. `spa` or `296`), enter the car's **fuel per
   lap** from its VRS datapack for that track, and *Add*. The tank goes with the car and counts
   at every track, so after a few races only the fuel per lap is new. It is saved at once (with
   *Undo*) and the agents pick it up within 30 seconds, also during the race. Below, the
   overview has a card per track; the latest session's track is on top and lists its cars
   that still need a number. Works without a session too, e.g. the week before the race.

Practice, qualifying and race are kept apart. The dashboard follows the newest session by
itself; the strip above the *Race* pages says which one you see, and lists the other sessions of the
last 12 hours. The page you are on is
in the address (`#field`, `#report`), so a second screen can stay on the field.

## What you see

- **Home** (when nothing is running, or from the menu): the next race, the last session (a race with where
  you finished), what to work on, the drivers' times at that track, recent sessions. *Car* shows the same until a session starts. The next race is the
  first one you made a stint plan for: when the session opens and the green flag comes, the laps, the stops and who
  drives when. Without a plan it's *Next in the season* (see *Stint plan*) with its starts: pick yours to make the plan.
- **Header**: time left, lap / estimated finish lap, position (and class position), live dot.
- **Driver row**: who's driving now, this stint (laps, time), team incidents (with the race's
  limits: how many to the next penalty or the limit, yellow when one contact would reach it; and
  the driver's own), damage (repair time left), and which teammates' agents are online and who's
  driving.
- **The big panels**: *Fuel* (the bar: how full the usable tank is, BoP fuel limit included) with the
  laps it lasts · **Box in N laps**, with the lap and the pit window, or *To the finish OK* · *Next
  stop*: *+X L* (a full tank, or fuel to the finish + 1 lap), with what iRacing's pit menu is set to
  now (yellow when it's too little, more than needed or fuel isn't ticked; without a planned stop,
  e.g. in practice, a *Pit menu* panel of its own). On the last lap the fuel allows, a red bar over
  the full width: **BOX THIS LAP**, with the fuel to add; under it where we'd come out.
- **The small figures**: fuel per lap · lap time · fuel to finish with the stops left · *If you stop
  now* (caution, damage) · *One stop fewer* / *Skip the last stop*: the fuel per lap from now on that drops a stop, how
  much less that is (yellow above 10 %), what it gains and the lap time it may cost a lap and
  still pay.
- **Where we come out of a stop** (in a race): stopping now and at the planned box lap, each
  with what the stop costs, the position it gives (overall and in our class) and the cars of
  our class just ahead and behind, with the gaps; traffic on the road (any class, within 2 s)
  under it.
- **How the advice held up** (after a race): for each stop what the dashboard said as the car came
  in against what happened: the box lap and the fuel left then, the fuel advised, set in the pit
  menu and added, what the stop was predicted to cost and what it cost, and where we were
  predicted to come out against where we did (5 s after the pit exit). At the flag: the fuel left
  against the spare lap the last stop aimed for. The session report email has it in a few lines.
- **Charts**: fuel per lap and lap time for every green lap, coloured by driver, pit stops dashed;
  laps on rain tyres are open circles.
- **Tables**: stints (driver, laps, average/best lap, L/lap, incidents), drivers, pit stops
  (pit lane time, stationary time, fuel added, driver swap), last laps.

How the numbers are made:
- **Fuel per lap**: average of the last 5 green laps: no pit, caution or swap lap, no lap
  more than 7% slower than a typical lap, no odd fuel reading. Damage that makes the car
  thirstier shows up within 5 laps.
- **Box lap**: the last lap you can complete with 0.3 lap of fuel spare (`--reserve`).
- **Finish lap**: from the race clock and the leader's pace, minus the time your remaining
  stops will cost (measured from your own stops; `--pit-loss` until the first one). A caution
  can't be predicted; the finish lap moves when it happens.
- **Last stop**: fuel to the finish + 1 lap (`--margin`).
- **Saving fuel**: the fuel per lap that gets to the finish with one stop fewer (every stop left a
  full tank, 0.3 lap spare at the flag; in a timed race one stop fewer can mean a lap more). It
  gains what a stop costs without its fuel (measured from our stops; `--pit-loss` before the
  first) plus the fuel that no longer goes in. Divided by the laps left, that's the most a lap may
  get slower for it to pay. Saving that drops no stop doesn't pay: a litre less at the stop is
  only 0.4 s.
- **What a stop costs**: each of our stops' pit lane time minus that stretch at race pace,
  moved by the fuel it added against this stop's at our fill rate (measured in the stall; fuel
  goes in first, then the rest, as iRacing did at Monza), the median; `--pit-loss` until our
  first stop. The other cars carry on at their pace of the last 5 green laps (their own stops
  aren't in it: see *Rivals in our class*).
- **Driving PC goes quiet** (agent closed, crash, network): the plan carries on with an
  estimate from the last fuel reading (shown as `~`) until the next pit stop, and a red banner
  names whose agent to check.

## Opponents' pit stops

iRacing doesn't show other cars' fuel. The agents estimate it for every car: from its fuel per
lap (the VRS number in the fuel data), how far it has driven, and how long it stood in its pit
box (stall time × refuel speed = fuel added). From that they predict each car's next stop and
its window, and score every prediction against the real stop. This is pitpredict's model,
now part of teamdash.

Stall times must be timed to a tenth of a second, which only works next to iRacing, so every
agent runs the model itself and sends its results to the hub. The dashboard shows one agent's
picture (one that saw the green flag); when that PC goes quiet, it switches to another.

- **Rival stops** (*Now*, refreshes every 2 s): how good the predictions have been so far, and the field:
  each car's fuel estimate, next stop, window and laps to go, and how far off the predictions
  of its last stop were 10, 5 and 1 laps before. Our class is shown by default; the buttons
  switch class. A car marked *known after a stop* could not be estimated yet, e.g.
  because the agents started after the green flag. Below: the latest stops.
- **Rival stops**, *How accurate* (every 10 s): the scoring in full: per type of stop, per how far ahead,
  per car, every stop, a fuel check on our own car (estimated against real fuel at the line,
  over every driver's laps) and per car a chart of the predicted stop lap and window. It
  grows during the race; after the flag it is the final report. *download the events* gives
  the raw events for pitpredict's `analyze.py`.
- **Car**: *Rivals in our class*, two positions ahead and two behind, with their next stop.
- **Trackmap** (every second): the leaderboard and the track map. Per car: position, gap to
  the leader and the car ahead (overall or in our class), last, best, average and last-5
  average lap, top speed and pit stops, with the make's logo, the driver and car model under
  the team. The map is iRacing's own (turn numbers, pit road, start/finish), with every car on
  the track, hollow in the pit lane; hover a car (tap on a phone) for its team, drivers,
  position, pit stops, laps and top speed. The cars appear after our driver's first clean lap
  at a track: iRacing sends no positions on a map, so the driving PC's agent draws the track
  from the car's speed and heading, and the dashboard lays that over iRacing's map to place
  the cars by their lap progress. The hub keeps the outline for next time. iRacing's map and
  the logos come from iRacing's public servers straight to the browser (no login; the hub
  needs no internet). Without iRacing's map (none for the track, or the outline doesn't fit
  it) the dashboard draws the agent's outline, north up. On a wide screen the map takes most of
  the room, beside a compact leaderboard; *Smaller map* (under the map) gives the board its
  full width back, and the browser remembers it. In a race a dashed *pit* ghost on the map and
  a row *us after a stop now* in the board show where we'd be had we stopped this moment.
- **Stint plan**: the race worked out beforehand. On top is your next race in the GT Endurance Series (the one you planned, else the season's next), with the whole
  season under it: pick a start and the track, the time and the length are filled in. It comes from iRacing's own
  schedule, which the hub fetches once a day. For any other race: fill in the track, the car, the start and the length, and
  tick the drivers. The hub takes each driver's average lap and fuel per lap at that track from the
  sessions it has (without any: the team's average, else the fuel data), the tank from the fuel data and
  what a stop costs from your own races. It then makes as few stops as the fuel allows, shares the driving
  time out and keeps to the hours each driver can be there. Every grey number is worked out: type your
  own over it, pick a driver for a stint or fix its laps, and the rest moves around it; empty the field
  to go back. Yellow says what doesn't fit: a stint longer than the tank, a driver who isn't there, too
  many stints in a row or too few laps (limits you set). *One stop fewer* is the fuel per lap that would
  save a stop when everyone keeps to it all race. *Dry* and *Wet* are two plans; without wet laps at the
  track, the wet one estimates from the dry (laps 17 % slower, 5 % less fuel). The whole team sees and
  edits the same plans.
  *Follow in the race* is a switch, off until someone turns it on (on the plan or on the *Car* page). On, in
  a race at the plan's track and in its car, from 3 hours before the plan's start to 3 hours after its end,
  the *Car* page shows who's next, after which lap and in how many minutes, and the stints after that,
  worked out all the time from the car's fuel, the pace and the time left. The box lap on the *Car* page
  always wins. If a driver stays in at an extra stop (damage, a caution), the one whose turn it was is still
  next. About 15 minutes before a swap the next driver gets a message, if they ticked *You drive next*; if
  the plan changes after that, both drivers hear it.
- **Driver stats** (every 10 s): every team race on the hub (or every session, practice
  included): a card per driver (laps, races, time driven, stints, team's fastest lap,
  incidents), each driver's best and average lap per track side by side with the gaps and
  every green lap as a dot, and per race each driver's laps, fastest and average lap. Laps on rain
  tyres are apart: open circles instead of dots, with their own best, average, gaps and sectors
  (*Dry* / *Wet*), so a rainy practice doesn't make anyone look slower. Slow laps on slicks in the
  rain are counted, not timed. The agents send the tyres since 20 December 2026; laps from before
  count as dry.
- **Coach**: what to work on, from the same clean laps. It
  sets your typical lap (your 5 fastest) against a teammate's, against your own best run through
  each corner, or against a lap file of your own (*Compare with*). You see:
  - the one thing to fix first, with a small track map: every corner numbered from the
    start/finish line (not the official numbers), the ones that cost you most in yellow; tap a
    number to go to that corner;
  - the three corners that cost most: what to do there, and both drivers' speed, throttle and
    brake along the same metres;
  - where you're faster, grades, habits (throttle still on while braking, braking too softly),
    every corner in a table and your sessions one by one;
  - *Advice* (fold it away by its title): *Write my analysis* has Claude write what to work on
    and a plan for the next practice. This needs an Anthropic API key on the hub
    (`ANTHROPIC_API_KEY`). Claude gets the page's numbers, no names and no telemetry, and every
    number it writes is checked against the measurements. `TEAMDASH_AI_MONTHLY` limits the
    reports per team per month (60).

  **A top driver's lap, for example from a VRS datapack:** open *My lap files* at the bottom of the
  page, click *Add a lap file* (or drop the file on the page) and pick the ghost lap, a `.blap` or
  `.olap` file (`.sto` files are car setups: for *Setup files*). The page compares you with it at once; later it's
  under *Compare with*. It has to be the same car and track layout as clean laps of your own. Only
  you see your lap files. They have throttle, brake and times, but no steering or driving line, and
  the fuel in that car isn't known. The page works out the speeds from the times, for your laps too,
  so they can be a few km/h off your speedometer.

  **In the car (a trial):** a small window over iRacing that coaches you while you practise, with this
  page's numbers. In the pits it shows what to work on: at most three corners, one change in each.
  Before such a corner it says what to do and counts down with beeps: two short ones, then a longer one
  at the point itself, where to brake or to be back at full throttle. On the next straight it shows how
  the corner went, with your speed and that pedal against the other driver's. Do it right twice in a row
  and the next corner gets its turn. The rest of the lap you only see the time difference. It works in
  practice and testing, and keeps quiet in qualifying, in races and when the track is declared wet.

  To get it, run this once in the repo folder:
  ```
  powershell -ExecutionPolicy Bypass -File .\start-agent.ps1 -Overlay -Shortcut
  ```
  It puts *teamdash agent and overlay* on the desktop, which starts both. iRacing has to run in borderless
  window mode. Drag the window where you want it; the mouse wheel changes its size, the right button
  closes it.

  It compares you with your fastest teammate. To change that, pick someone or something else under
  *Compare with* and click *Show this in the car*: a teammate, your own best corners, or a lap file of
  yours. The overlay gets it within about 10 seconds while you're in the pits or the garage, else the next
  time you're there; *Back to automatic* undoes it. Your choice is only yours, and only for that track and
  car. For your lap files the agent needs a key of your own (*Team and account* > *New key*, then
  `-Setup -Overlay` instead of `-Overlay -Shortcut` above): the team's key is everyone's, and your lap
  files are not.
- **Compare laps**: your lap against a teammate's,
  from iRacing's telemetry files. Record with **Alt+L** in the car (the files go to
  `Documents\iRacing\telemetry`). Once you're out of the car (in a race: after the flag), the
  agent sends the clean laps of each new file to the hub, a minute later they're here, and the
  whole file goes to the team's S3 bucket, gzipped (*Telemetry files*, with a download link).
  In *Driver stats*, a track with such laps has a *Compare laps* button. A file the agent
  didn't send (an older one): *Add .ibt files* (or drop them on the page); the page reads it on
  your PC and uploads only the laps you tick (the clean ones are ticked). Pick a track and two
  laps (each driver's best by default) to see:
  - where you lose most: the 3 corners, with the time and what you do differently (brake
    point, speed into the braking, at the apex, on exit and at the end of the straight, full
    throttle);
  - the track (iRacing's map where it has one): every 50 m in the colour of the lap that's
    faster there, by time or by speed; click a corner to zoom in on both racing lines with
    each lap's brake point, apex and full throttle and the speeds there;
  - along the lap: the gap, speed, speed difference, throttle, brake, acceleration and gear of
    both laps, with a crosshair that shows both laps' values and where both cars are;
  - every corner in a table. *Laps on the hub* lists the laps, to delete a wrong one.
- **Setups** (experimental): the setup each clean lap was driven on, from the same telemetry files, so there's
  nothing to upload. It's a sheet laid out like iRacing's garage: tyres and aero, chassis and dampers, the front beside
  the rear, and what was on the wheel (brake bias, ABS, traction control) as it was driven. Pick a second setup and its
  values show wherever they differ; *Only what differs* hides the rest. Under it the lap times of who drove both, and
  every setup on that track with who drove it, their best and typical lap, the fuel and the track temperature. Everyone in
  the team sees every setup, also one somebody bought: check whether its seller allows that. A faster lap doesn't prove a
  better setup, and the app can't change anything in the garage: you do. Laps added by hand have no setup.
- **Setup files** (experimental): hand each other your setups. Choose the setup files (`.sto`, iRacing keeps them in
  `Documents\iRacing\setups`) or drop them on the page, say which car and track they're for, add a note and share them.
  Everyone in the team can download them; who shared a file, or an owner of the team, can delete it. Each car's list says
  which folder a download goes into and how to load it in iRacing. iRacing encrypts the values in a setup file, so the
  app can't show them from the file: once somebody has driven it, with the agent running, they're on *Setups*, and the
  download is there too. Did you buy a setup? Check first whether its seller allows sharing.
- **Sessions**: every session on the hub, newest first (the other pages list only the last
  12 hours): when, where, car, drivers, laps, stops and best lap. Open one (or *open* on a race
  in *Driver stats*) to see it on the three *Race* pages as it ended; the strip above them says
  *REVIEW* and has *Back to now*.
- **Fuel data**: add fuel per lap by picking a track and a car (see *Race day*); a card per
  track with each car's fuel per lap, tank and laps per tank (change a number in place, × to
  remove it); the tanks per car model (tank, usable, fill rate); and the
  model's settings (reserve, fill rate, caution burn, formation lap, last stop: middle or
  latest of the window, and *Track practice* to predict in practice and warm-up too;
  qualifying never). Car models without fuel data get their stops recorded but not
  predicted; the agents print `field: no fuel data for ...`.

Old pitpredict config files can be loaded into the hub once:
```
uv run agent.py --hub <hub address> --key <team key> --import-fuel spa_gt3.yaml --track "Circuit de Spa-Francorchamps - Grand Prix Pits"
```
Tanks go to the car models, fuel per lap to that track (without `--track`: the track of the
hub's current session). `--no-field` turns the predictor off on that PC.

The lists of cars and tracks come from iRacing's support pages ("Filepath for active iRacing
cars/tracks"), saved in `iracing_catalog.json`. When iRacing adds cars or tracks, refresh it
with `uv run make_catalog.py` and commit it (until then, a new car shows up in the list once an
agent has been in a session with it). The fuel data is stored under the name the sim uses
internally (`ferrari296gt3`, `spa 2024 up`), which is spelled the same everywhere; iRacing's
display names differ now and then (the list writes *Huracán*, the sim *Huracan*).

## Try it without iRacing

The quickest way is [the demo in your browser](https://martijnstraatman.github.io/iracing-pitwall/): every page of the app with nine
minutes of a made-up race, on a phone too. `uv run demo/build_demo.py site` makes it from the code you have (then
`uv run python -m http.server -d site 8000` and open `http://localhost:8000/`).

To run the app itself, with a whole race:
```
uv run simulate_team.py --live --speed 20
```
and open `http://localhost:8765/` (log in as `demo`, password `demodemo`): a 3-hour race at Misano, two drivers who swap at
every stop, and a collision on lap 15 that makes the car thirstier. Four opponents make their
own fuel stops (one is a car model without fuel data), so *Rival stops* fills too.
Without `--live` it runs the whole race in a few seconds and checks the hub's laps, stops and
fuel against the simulated truth (`--field` adds the opponents); `--http` does the same with
the agents talking to the hub over HTTP.

Misano's track is a made-up shape there, so *Trackmap* draws it on its own. To see iRacing's
own map with the cars on it, run the same race on Virginia International Raceway (the track as
the agent drew it from a real lap there; the browser loads iRacing's map, so it needs internet):
```
uv run simulate_team.py --live --track vir
```

```
uv run simulate_field.py
```
runs pitpredict's own test race through the predictor and the hub: a 110-minute multiclass
race with a caution, a fuel saver, a thirsty car, a retirement and a car model without fuel
data. It prints how good the predictions were.

## Settings (hub.py)

| option | default | |
|---|---|---|
| `--key` | `$TEAMDASH_KEY`, else the last one, else random (printed) | team 1's agent key; it also sets the team up in the dashboard the first time |
| `--reset-link NAME` | | print a link that sets a new password for that user, then exit |
| `--port` | 8765 | |
| `--data` | `hub_data` | where laps and stops are saved |
| `--reserve` | 0.3 | laps of fuel spare when boxing |
| `--margin` | 1.0 | extra laps of fuel on the last stop |
| `--pit-loss` | 55 | seconds a stop costs, until your first stop is measured |

Email goes out only when the hub has a mail account, from the environment: `TEAMDASH_SMTP_HOST`,
`TEAMDASH_SMTP_PORT` (587, STARTTLS), `TEAMDASH_SMTP_USER`, `TEAMDASH_SMTP_PASSWORD` (for Gmail
an app password) and optionally `TEAMDASH_MAIL_FROM` (default `teamdash <user>`). Web push needs
the `cryptography` package (`uv run --group hub hub.py`; it's in the image) and the hub's HTTPS
address (a browser allows push only there, and on localhost); its key is made once in
`<data>/vapid.pem`. The hub prints at start which of the two are on.

The Coach page's written advice needs an Anthropic API key, from the environment too:
`ANTHROPIC_API_KEY` (or `TEAMDASH_AI_KEY`), and the `anthropic` package (in the same `hub` group and
in the image). Make the key in the Claude Console: a service account's key for one workspace, with a
spend limit. Optional: `TEAMDASH_AI_MONTHLY` (60 reports per team per month) and `TEAMDASH_AI_MODEL`
(`claude-opus-5-6`). Without a key the page shows only what the hub calculates. On Kubernetes:
`k8s/README.md`.

## Notes and limits

- **One live race so far**: Monza, 19 December 2026, wet all race, two drivers. Both PCs found who
  was driving and switched at every swap, and the box advice and the finish lap held up. The
  driver check compares your iRacing user ID with the car's current driver in the session info
  ("in the car with fuel" also counts). In a new team's first session, check that the agent says
  `you are DRIVING` when you're in the car and `you are crew` when your teammate is.
- Everyone who drives must run the agent: iRacing gives the fuel only to the driver's PC.
- **The opponents' pit stops are the least certain numbers.** In the dry race the model was tuned
  on they were 0.8 lap off on average; in the Monza rain, 2.7 laps. Since then the field's fuel
  per lap in the wet comes from our own car, and the model learns more carefully. Re-scored on
  that race's logs, they are no longer too early on average (they were by 1.4 laps), but each is
  still about 2.3 laps off on average, because cars differ by about 8 % either way: in the wet,
  take them as a rough guide. Check in *Rival stops* that our car is marked *(us)* on every PC.
- **Not checked in a live race yet**:
  - the rain changes above;
  - whether iRacing shows other cars' black flags on every PC (penalties in *Rival stops*);
  - whether the crew chief's pit-menu fuel shows on the driver's PC (the *Pit menu* tile);
  - the incident limits: whether a hosted race's session info has the penalty steps, what a
    penalty costs, and whether a crew PC sees the team's count (the driving PC's always counts);
  - where we come out of a stop: so far checked against the simulator only.
- **The practice overlay is a trial.** It has only run next to a pretend iRacing so far (on Windows, with
  its window, mouse and keyboard), never over the real one: whether the beeps come at the right moment in
  a headset, for example, is still to be seen.
- The telemetry files go up only after you leave the car (in a race, after the flag), and only
  when iRacing records them (Alt+L in the car).
- `hub_data/` keeps every session (the predictions take a few MB per race); delete old files
  whenever you like.

## Development

Want to help? Start with [CONTRIBUTING.md](CONTRIBUTING.md): how to run it without iRacing, send a change, and what to ask first.

```
uv sync
uv run --group hub python -m unittest discover -s tests -v
```
The tests run a simulated 3-hour team race through the real agents and hub and check laps,
fuel, pit stops, the fuel plan, the team key, restarts, a driver's PC dropping out and the
HTTP path. For the opponents' predictor they check that the hub stores exactly what
pitpredict's model logs, the report's numbers, two agents and switching between them, fuel
data edited during the race, and the endpoints. Where we come out of a stop: the prediction
as the car comes in against where it came out in the simulated race. For the notifications: every event of the
simulated race once and in order, nothing twice after a restart, who gets what, and web push's
encryption against the example in its standard (RFC 8291). The dashboard in a real browser (`tests/test_pages.py`, needs
Playwright: see CONTRIBUTING.md): what every page must show, every screen size, the updates, no data and the review. For the Coach page: drivers with known
differences, lap files, and Claude's advice against a stand-in for Anthropic's API. The practice overlay: what it says and when, on
laps driven again at 60 frames a second, and on Windows the real window next to a pretend iRacing. The demo is built and tried in a
browser for every pull request (`tests/test_demo.py`). `CLAUDE.md` has the design notes for working
on the code with Claude Code.

## Files

| file | |
|---|---|
| `agent.py` | runs next to iRacing on every teammate's PC |
| `hub.py` | collects, saves, serves the dashboard |
| `accounts.py` | on the hub: users, teams, invites, agent keys, notification settings |
| `notify.py` | on the hub: the team's events, sent by email and web push |
| `static/` | the dashboard's service worker (push), app manifest and icons |
| `teamcore.py` | merges the agents' data: laps, stints, stops, fuel plan |
| `pitcore.py` | pitpredict's model of the opponents' fuel and stops |
| `fieldwatch.py` | runs that model in the agent and sends its results |
| `fieldstore.py` | on the hub: the predictions per agent, the fuel data, iRacing's car and track names |
| `iracing_catalog.json`, `make_catalog.py` | iRacing's cars and tracks for the picklists, and the script that makes it |
| `fieldreport.py` | on the hub: the report's numbers |
| `board.py` | on the hub: the leaderboard (*Trackmap*) and track outlines |
| `planner.py` | on the hub: the stint plans, before a race and followed during it |
| `season.py` | on the hub: reads iRacing's season schedule (a PDF), to plan from |
| `laps.py` | on the hub: laps from telemetry files, and comparing two |
| `setups.py` | on the hub: the setup a lap was driven on as a sheet, and where another differs; the setup files the team shares (experimental) |
| `coach.py` | on the hub: the Coach page's numbers |
| `advisor.py` | on the hub: has Claude write the Coach page's advice, and checks its numbers |
| `olap.py` | on the hub: reads iRacing's lap files (`.blap`, `.olap`) and keeps each user's own |
| `ibt.py` | laps from an .ibt file, read the same way as the dashboard does |
| `ibtcar.py` | in the agent: the car's setup from a telemetry file |
| `ibtsync.py` | in the agent: sends each new telemetry file's laps to the hub and the file to S3 |
| `s3.py` | on the hub: signs the links the agents upload the files with (the S3 key stays on the hub) |
| `overlay.py` | the practice overlay (a trial): its window, its beeps and iRacing's telemetry; a program of its own next to the agent |
| `livecoach.py` | in the overlay: what it says about your driving, and when |
| `dashboard.html` | the dashboard page |
| `simulate_team.py` | fake team race for testing |
| `simulate_field.py` | pitpredict's fake multiclass race for testing the predictor |
| `demo/`, `.github/workflows/demo.yml` | the demo in the browser: the dashboard with a recorded, made-up race, built for every commit on main |
| `Dockerfile`, `.github/workflows/image.yml` | the hub's image, built for every commit on main |
| `kustomization.yaml`, `k8s/` | run the hub on Kubernetes (`k8s/README.md`) |
| `TAILSCALE.md` | optional: reaching the hub through Tailscale |
| `tests/` | simulation-based tests |
| `docs/screenshots/` | the screenshots above |
| `CONTRIBUTING.md` | how to work on it, and what to ask first |
| `CLAUDE.md` | design notes for Claude Code |

## License

GPL-3.0, see `LICENSE`.
