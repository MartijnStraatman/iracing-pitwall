# Race day checklist

For everyone in the team, drivers and crew. The hub runs on our home-lab server; you only run
the agent on your PC and open the dashboard.

- Hub: `https://teamdash-hub.<tailnet>.ts.net` (the full name and the team key are in the team chat)
- Agent: the *teamdash agent* shortcut on your desktop (`start-agent.ps1`: `git pull`, then the
  agent with your settings). By hand, in the `iracing-pitwall` folder:
  ```
  uv run agent.py --hub https://teamdash-hub.<tailnet>.ts.net --key <team key> --name <your name>
  ```
- Dashboard (any browser, phone too): `https://teamdash-hub.<tailnet>.ts.net`, log in with your name
  and password; it stays logged in, so bookmark it. No account yet? Ask a team owner for an invite
  link. Instead of the team key, the agent can use your own key (your name in the menu).

Never post the team key anywhere public.

## Once, before your first race

- [ ] Tailscale installed, signed in, the hub's invite accepted ([k8s/README.md](k8s/README.md), *Let your teammates in*).
- [ ] `https://teamdash-hub.<tailnet>.ts.net/api/health` opens in your browser and says `{"ok": true}`.
- [ ] Optional: your name in the menu → *Notifications*: tick what you want (e.g. *Someone
      gets in the car*, *You drive next* and *Drive report*), enter your iRacing name, turn push on for your phone
      (iPhone: Share → *Add to Home Screen* first, then from the Home Screen) and send a test.
- [ ] [uv](https://docs.astral.sh/uv/) installed, this repo cloned, `uv sync` done in its folder.
- [ ] In that folder, once: `powershell -ExecutionPolicy Bypass -File .\start-agent.ps1 -Shortcut`
      (the hub's address, your agent key and your name; a *teamdash agent* shortcut on the desktop).
- [ ] On your phone: Tailscale signed in with the same account, the dashboard opens.

## Rehearsal (the days before, about 30 minutes, at least two of us)

Join a team practice session together, everyone with the agent running.

- [ ] Stint plan: make the race's plan (pick its start from the season on top, check the green flag, who can drive when) and agree on it. Look again
      after the practice: by then its lap times and fuel per lap come from your own laps. To have the *Car*
      page show who's next during the race, turn on *Follow in the race*; under it you see who gets a message
      before their stint.
- [ ] Start the agent (the shortcut pulls first). Its window says `you are DRIVING ...` on the driver's PC
      and `you are crew ...` on the others. No line starting with `!! this agent`.
- [ ] Car page: a chip per PC, "· driving" for the driver and "· watching" for the others;
      none says "old agent".
- [ ] After 3 clean laps: *Fuel per lap* has a number and *Fuel* counts down every lap.
- [ ] Crew chief: a teammate who isn't driving joins as spotter and clicks *Become Crew Chief*
      in the black box. They set the fuel for the next stop, and the driver checks that
      their own pit menu shows the same amount. Every PC's dashboard shows it too, within a
      second or two: in a practice session as the *Pit menu* panel, in a race under *Next stop*
      (*pit menu: X L*). Change it once more and see the dashboard follow.
- [ ] Pit with fuel and a driver swap. Then: the chips change roles, *Pit stops* shows the stop
      with "driver swap" and about the fuel you added, and the line at the bottom says the fuel
      data now comes from the new driver's PC.
- [ ] Rival stops: our car is marked "(us)" on every PC's dashboard.
- [ ] Trackmap: the leaderboard shows every car in the session at once, with the makes' logos,
      and iRacing's map of the track (with turn numbers). After the driver's first clean lap
      (no pit lane, not off track) every car moves round it, on the track. Hover or tap a car:
      its team, drivers and pit stops. A plain grey outline instead of iRacing's map, or the
      dots beside the track: tell the hub owner (the race works without it).
- [ ] Driver stats: the practice laps show under *All sessions*.
- [ ] Car page, *incidents (team)*: the same count on every PC's dashboard, also after the
      swap (it comes from the driver's PC and, on the others, from iRacing's session info), and
      the session's limit if it has one (a practice often has none: then the count alone).
- [ ] Telemetry files: record your practice run (**Alt+L** in the car), then get out of the car.
      Within a minute the agent's window says `ibt: … laps of … on the hub` (and, when the hub
      has a bucket, `… in the bucket`). *Driver stats* → *Practice* → *Compare laps* on the track's
      card: your best against a teammate's. Nothing in the agent's window: tell the hub owner.
- [ ] Anything odd: note the time and what you saw, and tell the hub owner. The hub keeps
      everything, so it can be looked at afterwards.

## The day before the race

- [ ] Fuel data: Saturday's track has a fuel per lap (from VRS) for every car in our class,
      and every car has its tank. In a session at that track, its card lists the cars that
      still need a number ("no fuel per lap yet", in yellow).
- [ ] No more changes to the hub from the evening before (every update restarts it).

## 30 minutes before the start

- [ ] Tailscale connected.
- [ ] Double-click *teamdash agent* (it runs `git pull` first). Leave its window open for the
      whole race (minimised is fine).
- [ ] The agent says `!! this agent ... is not the version the hub runs`? Stop it (Ctrl+C),
      close the window and double-click the shortcut again.
- [ ] Join the session in iRacing (before or after starting the agent, both work).
- [ ] Agree who is crew chief (never the driver). They join as spotter and click
      *Become Crew Chief* in the black box.
- [ ] Dashboard open on a second screen or phone; your chip is there.
- [ ] Each driver: press **Alt+L** when you get in the car (every stint), so your laps can be
      compared after the race. The agents send nothing of it during the race: only after the flag.

## During the race

- **Crew** watch the Car page and call it on voice:
  - *Box in N laps*, at the end of lap N: when to come in. On that lap a red bar says **BOX THIS LAP**.
  - *Next stop*: how much fuel to add (`+42 L`). The dashboard doesn't set it:
    the crew chief puts it in iRacing's pit menu before the stop (the driver, if nobody is
    crew chief). Under it, *pit menu: 42 L* is what the menu is set to now. It turns yellow
    when that's *too little*, *more than needed* or *fuel not ticked*: fix it in the menu
    before the stop. After every stop iRacing sets the menu back to a full tank, so on the
    last stop it says *more than needed* until the crew chief sets it.
  - *If you stop now*: what to add if we pit early (damage, caution).
  - *One stop fewer* / *Skip the last stop*: the fuel per lap from now on that drops a stop. Tell
    the driver the number; worth it if lifting costs them less than the seconds a lap it says.
    Yellow above 10 % less: probably too much. When they're under it for a few laps, *Fuel to
    finish* shows a stop fewer.
  - *Where we come out of a stop*: the position and the cars around us if we stopped now or at
    the box lap (*Trackmap* shows it as a dashed *pit* ghost). An estimate: the pit loss is
    the hub's setting until our first stop, and the others' own stops aren't in it.
  - *incidents (team)*: how many to the next penalty or the race's limit; yellow when one
    contact would reach it. Tell the driver.
- **Driver swap**: nothing to do; the new driver's PC takes over the fuel data by itself.
- Banner *No fuel data from the car ... is X's agent running?*: the driver's agent isn't
  sending. The plan carries on with an estimate (`~`); the driver checks the agent window at
  the next safe moment.
- Everything grey, *No data from any teammate since ...*: the agents can't reach the hub.
  Check Tailscale and that the agent windows are still running.
- An agent closed or the PC restarted: start it again. Laps and stops the other PCs saw are
  not lost.

## If the hub can't be reached at all

Race on: iRacing's own fuel numbers still work, and the dashboard is a helper. A hub on one of
our PCs (`uv run hub.py --key <team key>`, agents then use `http://<that PC's address>:8765`)
only works if that PC was shared with the team in Tailscale beforehand
([README](README.md), *Connect your PCs*).

## After the race

- [ ] Leave the agents running until a minute after the chequered flag and until you're out of
      the car: the agent then sends your telemetry file's laps to the hub and the file to the
      bucket (`ibt: … in the bucket` in its window, a minute or two). Then Ctrl+C. Stopped too
      early: the next start sends it.
- [ ] Car page (the race, from *Sessions* once it's over): *How the advice held up*: the box
      lap, the fuel and where we came out of each stop against what the dashboard said, and the
      fuel left at the flag. Also in the session report email.
- [ ] Rival stops, *How accurate*: how good the predictions of the opponents' stops were.
- [ ] *Driver stats* → *Races* → *Compare laps* on the track's card: the laps from the race are there.
- [ ] Tell the hub owner what worked and what didn't.
