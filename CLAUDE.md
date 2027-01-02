# CLAUDE.md – iracing-pitwall (teamdash)

Live team dashboard for iRacing endurance races with driver swaps: who's driving, fuel, fuel
per lap, box lap, fuel to the finish, next-stop amount, fuel to save to drop a stop, where we'd come out of a stop, the team's
incidents against the race's limit, stints, pit stops, lap times per driver.
Also the opponents' pit stops: pitpredict's model runs in every agent, the hub shows the field
and a live report that scores every prediction (dashboard pages: Home; Race: Car, Trackmap, Rival stops, Stint plan; Improve: Coach, Compare laps, Driver stats; Setup (experimental): Setups, Setup files; Team: Sessions, Fuel data), and the drivers'
laps from iRacing's telemetry files compared (Compare laps; the agents send each new
.ibt's laps to the hub and the file to the team's S3 bucket by themselves). Teammates log in with
their own accounts, and get the team's events (who's driving, stops, box this lap, drive and
session reports) by email and web push.
Owner: team BP-Racing, car #10, Ferrari 296 GT3, 3-hour races. Races on Windows with Python + uv.
The hub is meant to run on a home-lab Kubernetes cluster (3× NUC, Talos Linux) behind Tailscale.

## Rules for every change

For everyone who works on this with Claude; people read `CONTRIBUTING.md`.

- **Never remove, rename or move a feature unasked:** a page, tile, column, button, setting, command option, endpoint, message field or address, also
  not as a side effect of a rewrite or because it looks unused. Ask the user first; for a contributor, the owner decides (an issue).
  Before a rewrite, list what's there now; afterwards check it's all still there.
- `tests/test_pages.py` lists what every page must show (`PARTS`, `WORDS`, `CHARTS`, `TABLES`). Take something off the list only when its removal was
  agreed; put new parts on it. Never delete, skip or loosen a test to get it to pass.
- Say in the pull request what was removed, renamed or moved, or that nothing was.
- Contributors work on a branch in their fork and open a pull request; only the owner merges, releases and deploys. `main` reaches
  every teammate's PC when their agent starts (`start-agent.ps1` pulls it), so a change to the agent's files is never small.
- Look at *Design decisions* before proposing something: much was tried or refused, with the reason.
- The repo is public: no real names, hosts, buckets, keys or race data.

## Layout

| path | what |
|---|---|
| `agent.py` | Runs next to iRacing on every teammate's PC (pyirsdk). Works out whether this PC's user drives the team car; sends `snap`, `lap` and `pit` messages to the hub (a pit event carries `penalty` when the car had the black flag (`SessionFlags` on the driving PC, `CarIdxSessionFlags` on any) within 120 s before or during the visit; the snapshot's `race` has the weather: `wetness`, `precip`, `declared_wet`, our `compound`; each lap its `compound` and `wet`; its `meta` the session's incident limits `inc_limit`, `inc_warn`, `inc_warn_every` (`WeekendOptions` `IncidentLimit`, `IncidentWarningInitialLimit`, `IncidentWarningSubsequentLimit`; `inc_limit()`: "unlimited" or 0 is None) and `team_racing`; its `race` our car's `team_inc`/`drv_inc` from the session info (`TeamIncidentCount`, `CurDriverIncidentCount`, any PC)), and the `FieldWatcher`'s `fev`/`field`/`cars`. `HubClient` posts from a background thread: `lap`/`pit`/`fev` messages are never dropped (kept and resent while the hub is unreachable; caps 500 team, 50 000 `fev`; at most 500 per post), only the newest snapshots and the newest `field`/`cars` are sent. For the Trackmap page (`FieldBoard`, `TrackRecorder`): every car's position in every other snapshot (`board`, 1 Hz) and who drives which car (`lineup`, every 10 s), every car's laps as reliable `olap` (pit, stall, caution, top speed; under the 50 000 cap with `fev`), and from the driving PC the track's outline (`trackmap`, up to 3 clean laps per session; north from `YawNorth`, else `TrackNorthOffset` − `Yaw`); `track_id` (`WeekendInfo.TrackID`) in the snapshot's meta, for iRacing's map; a failure there warns once and never stops the rest. Every car's sector times (`FieldBoard._sectors`: iRacing's sectors from `SplitTimeInfo`, `sector_starts`, also in the snapshot's meta as `sectors`; each crossing interpolated between two frames; a lap counts only if seen line to line without a gap > 0.5 s or a jump, and adding up to its time within 0.25 s) in each `olap` as `sec`, for the driving PC's own car also each sector's lowest/highest `Speed` (`smin`/`smax`, km/h); the team's `lap` gets `sec`, `smin`, `smax`, `vmax` from the board (`lap_info`). An offline session (Offline Testing, AI; `SubSessionID` 0) gets its own ID (`session_sub`: minus its start's wall-clock second, in 10 s steps, new when the session time goes back or the track/car/session changes; `own_session` puts the predictor's messages under it): before, every one was `0_0_0` on the hub. It also fetches the fuel data for the session's track (`GET /api/fuel-config?track=`, every 30 s, ETag). `--import-fuel YAML [--track]` loads a pitpredict config into the hub; `--no-field` turns the predictor off. Every team message carries `ver`, a hash of its code (`code_version`: agent.py, fieldwatch.py, pitcore.py, ibt.py, ibtcar.py, ibtsync.py, CRLF ignored); the push answer has the hub's, and the agent warns once if they differ. The telemetry files: an `IbtUploader` (ibtsync.py) in a thread of its own, its gate set every tick from `TeamAgent.in_car` (`IsOnTrack`) and `race_running` (a Race session in states 1–4), open while iRacing is closed; it says once when `IsDiskLoggingEnabled` is false in the car (Alt+L). `--no-ibt`, `--ibt-dir`, `--ibt-rate` (MB/s, default 2), `--ibt-since YYYY-MM-DD`. |
| `ibt.py` | Stdlib: laps from an .ibt as the dashboard's Compare laps reads them: a port of the page's `ibtInfo`, `ibtRead` and `cmpGrid` with the same rules and the page's rounding (`_fixed` = `toFixed`, a tie away from zero; `_round` = `Math.round`), so a lap the agent sends and the same lap added by hand have one `lap_id`. `read(path)` → (info, laps), reading the records in 16 MB slices with one `struct` per record; `closed(path)` (iRacing wrote the record count); `clean(lap)` (off the track ≤ 0.5 s, no incident: what the page ticks). `IbtError` says why a file can't be read. |
| `ibtcar.py` | Agent side, stdlib, for the Setups page (experimental): `add(path, laps)` gives each lap of `ibt.read` its `rig` (a lap's `car` is the car's name): `{v, setup, name, modified, dc, air, track_temp, fuel}`: the garage from the session info's `CarSetup` as `{"Chassis/LeftFront/Camber": "-4.0 deg"}` (`setup`, iRacing's own names, other ones per car), `DriverSetupName` without folder and `.sto`, and per lap what was on the wheel (`dcBrakeBias`, `dcABS`, `dcTractionControl`: the median). Apart from ibt.py, which must stay equal to the page's reader. `RIG_V` goes up when a `rig` says more: the agents then send it again. Version 2 (v0.7.0, v0.7.1) also had how the car behaved, for the Handling page that's gone: the hub leaves that out, and the next version is 3. |
| `ibtsync.py` | Agent side, stdlib: `IbtUploader`, the agent's telemetry files. A thread scans `Documents\iRacing\telemetry` (the registry's Documents, OneDrive too) every 15 s while the gate is open: a file from `since` on (the first start's time, kept in `%APPDATA%\teamdash\ibt.json` with what was done per file), the same size for 30 s and closed by iRacing (or unchanged 15 min). Each is cut in a process of its own at below-normal priority (`ibtsync.py --cut`: `file.ibt.gz` (gzip -1, ~⅓), `laps.json`, `meta.json` with the sha256), its clean laps posted to `/api/laps` one by one (with `ibt` = the file's id), then `POST /api/ibt` and a throttled PUT (`_Throttled`: `--ibt-rate`, the gate checked every 64 KB; a closed gate drops the PUT, tried again later) to the signed link, then `/done`. Errors: said once, again after 1, 5, then every 30 minutes; 503 (no bucket): laps only, the file an hour later; 507: the laps are skipped, the file still goes. Never moves or deletes a file. Each lap goes with its `rig` (ibtcar.py; without one if that fails). A file that was done before its laps had one (`rig_v` in ibt.json under `RIG_V`) and is still on the PC is cut once more and only the `rig`s sent (`_complete`, `POST /api/laps/rig`; no upload). The hub's answer says which version it kept (`rig_v`): an older hub (that, or a 404) gets it again after an hour. |
| `livecoach.py` | The practice overlay's head (a trial), stdlib; no window, sound or iRacing in it: `LiveCoach(plan).update(frame)` → beeps, each corner's result, laps; `view`: what to show. At the 3 corners that cost the most (`FOCUS`): what to change (`tip`: the Coach's first `todo`, short) `LEAD_S` 5 s before the braking, a bar for the last 2.5 s with beeps at 1.0 and 0.5 s and at the point itself (where the other brakes, or is back at full throttle; moved with our speed, at most 40 m; it stops when we're on the brake sooner), on the next straight how it went, with a graph (speed and the pedal the advice is about). A corner is measured with the Coach's own code (`coach._through`, on the 2 m grid); good twice in a row makes room for the next one. Quiet on the way out of the pits; off the track, with an incident, 25 % slow, reset in the middle or with over half a second of telemetry missing (a busy PC; `holes`: the lap itself goes on) it doesn't count. `Plan.kind`: `advice`; `learn` (no laps of your own here: it counts down to where the teammate brakes, at every corner); `gap` (only the gap to the lap). Against a lap file (`other` is `FILE`) our speeds are measured as that file's are, metres of track over time (`_measured`, `_speed`; the car's own meter was 4-6 km/h off in two corners of VIR). `note`: a line for in the pits. |
| `overlay.py` | The practice overlay (a trial), stdlib + `pyirsdk`, a process of its own next to the agent: `Hub.plan` (only GETs, with the agent's key: `/api/coach`, `/api/laps`, `/api/coach/ghosts/<id>`; against what the answer's `overlay` names: the driver's choice on the Coach page, else what the hub picks; a hub from before doesn't say), `Fetcher` (a thread: every 10 s in the pits and the garage, on the track only as long as it has nothing yet, never outside a practice), `Sim` (every frame, 60 Hz; `where` is None outside Practice and Offline Testing), `Sound` (winsound), `graph` (a PNG made in Python: Tk's own lines are jagged on Windows), `Window` (tkinter: borderless, on top, takes no focus; drag, mouse wheel for its size, right button closes it), `Overlay`. The hub and key come from the agent's `agent.json`; beside that file its own `overlay.json` (place, size) and `overlay-log.jsonl` (every corner's result and lap, never sent). `--against NAME` or `self` (goes before the page's choice), `--no-beeps`, `--volume`, `--no-graph`, `--size`, `--try` (without iRacing: your best lap on the hub driven again). Neither file is in `hub.AGENT_FILES` or the image. |
| `s3.py` | Hub side, stdlib: `Bucket` (`from_env`: `TEAMDASH_S3_ENDPOINT`, `_REGION`, `_BUCKET`, `_PREFIX`, `_ACCESS_KEY`, `_SECRET_KEY`), `presign(method, key, expires, query)`: SigV4 in the query string, host signed only, `UNSIGNED-PAYLOAD`, path style (as Longhorn reaches OVH). Local arithmetic: the hub never talks to the bucket. |
| `hub.py` | Stdlib-only HTTP server. `Teams`: the accounts and one `Hub` per team (loaded on first use; team 1's data in the data folder itself, as before teams; others in `teams/<id>/`); `serve(Hub)` makes a one-team `Teams` around it (tests, simulators). Every `/api/` but health, me, link and the login ones is a team's: an agent key (`X-Team-Key` header or `?key=`) is its team's; else the login cookie `teamdash_session` and the team in `X-Team` (or `?team=`; one of the user's, else their first; not theirs: 403 with `team: true`). Every POST/PUT/DELETE without an agent key needs the header `X-Teamdash: 1` (403). Logins: `POST /api/login` (`{name, password}`; 401, 429 after 5 wrong in 15 min), `/api/logout`, `/api/setup` (`{key, name, password}`: team 1 while it has nobody), `GET`/`POST /api/link` (`?token=` / `{token, name, password}`: an invite or reset link), `GET /api/me`, `POST /api/password`; the team (account page): `GET /api/team`, `POST /api/team` (rename), `/api/team/invites`, `/api/team/keys` (`team_wide` for owners), `/api/team/members/<id>` (`{role}`), `/api/team/members/<id>/reset`, `DELETE /api/team/{members,keys,invites}/<id>`; the admin: `GET`/`POST /api/admin/teams`; notifications (account page): `GET`/`POST /api/notify` (`{email, iracing, url, subs: {event: [channels]}}`), `POST /api/notify/push` (`{subscription, label}`: this browser), `DELETE /api/notify/push/<id>`, `POST /api/notify/test` (`{channel}`; 503 without a notifier); without a login `/sw.js`, `/manifest.webmanifest`, `/icon-192.png`, `/icon-512.png` (`STATIC`, from `static/`). `--reset-link NAME` prints a reset link and exits. `main` starts the `Notifier` (`Teams.notifier`; mail from `TEAMDASH_SMTP_*`, push with `<data>/vapid.pem`). `POST /api/push`, `GET /api/state` (`?session=` adds an older session), `GET /api/sessions` (every session on the hub, for the Sessions page), `GET /api/health`, `GET /` (dashboard). Field: `GET /api/field`, `/api/field/report` (ETag, 304), `/api/field/events` (ndjson download), `GET`/`PUT /api/fuel-config` (PUT `{doc, base}`: 400 invalid, 409 stale base; agents `GET ?track=&path=`: in the wet with `wet_fuel_factor` = our car's fuel/lap on wets ÷ its dry laps this session, else ÷ its fuel data (`Hub.wet_factor`: newest team car on the track, 0.7–1.1, moves in 0.02 steps), `wet_fuel_factor_from: "our car"`, part of the version), `GET /api/catalog` (ETag). Trackmap page: `GET /api/race?session=` (leaderboard; `rejoin`: `TeamCar.rejoin`; `art`: the folders where iRacing's map of the track can be), `/api/trackmap?path=` (ETag); Driver stats page: `GET /api/drivers?kind=race|practice|all`; Compare laps: `GET /api/laps` (every lap, ETag), `POST /api/laps` (`{lap}`, one lap the page read from an .ibt; own 4 MB limit; 413 too big, 507 hub full), `GET`/`DELETE /api/laps/<id>`, `POST /api/laps/rig` (`{lap, rig}`: the setup of a lap that's here, by what `lap_id` needs; 404 with `no_lap` when it was deleted), `GET /api/laps/compare?a=&b=` (ETag; with `art`); the lap answers gzipped when the browser accepts it. Setups: `GET /api/setup?track=&car=&driver=&a=&b=` (`Hub.setup_view`, ETag; `b=none`: only A). Setup files: `GET /api/setup/files` (`Hub.setup_files`, ETag: each file with `mine` and `driven`; `drove` and `names` to fill the form in with), `POST /api/setup/files?name=&car=&track=&note=` (the file's bytes, a login only; 400 no .sto, 413, 507 no room), `GET /api/setup/files/<id>` (the download), `DELETE /api/setup/files/<id>` (who shared it or an owner, else 403). Coach: `GET /api/coach?track=&car=&driver=&ref=` (`ref` = `driver:<name>`, `self`, `ghost:<id>`; ETag; `advice` with its state, only for a login; `overlay`: a login gets what the practice overlay compares them with there (`ref`, `chosen` or by itself, `can`: it can have what's shown, `seen`: whether it has it; None while a teammate's laps are shown), an agent key without `ref=` what it is to use (`Hub.for_overlay`: one place for both), with a `note`), `POST /api/coach/overlay` (`{track, car, ref}`; null: automatic), `POST /api/coach/ghosts?name=` (a lap file's bytes, 4 MB), `GET /api/coach/ghosts/<id>` (the lap, for the overlay: with the team's key 403), `DELETE /api/coach/ghosts/<id>`, `POST /api/coach/advice` (202, written in the background; 503 no key, 409 still writing, 429 month used up). Telemetry files (`Teams.bucket`, `s3.Bucket.from_env()`; none: 503): `POST /api/ibt` (agent key or login: the file's description → `{id, key, url}`, a PUT link for 30 min, or `{id, have: true}`), `POST /api/ibt/<id>/done`, `GET /api/ibt` (`{files, bucket}`, ETag), `GET /api/ibt/<id>/download` (302 to a 5-minute GET link, `response-content-disposition`: `<name>.ibt.gz`). Persists (per team folder) to `<data>/<sub>_<session>_<car>.jsonl` (on load `TeamCar.loaded()` joins a swap that a hub from before split in two), `<data>/field/<sub>_<session>_<agent>.jsonl`, `<data>/fuel_config.json`, `<data>/track_maps.json`, `<data>/laps/`; reloads on start. Key from `--key` or `$TEAMDASH_KEY` (never printed when it comes from the env). `agent_version`: the same hash over its copies of the agent's files (they're in the image for that), in `/api/state` and every push answer; the Car page marks other agents as *old agent*. |
| `accounts.py` | Hub side, stdlib (`sqlite3`, `hashlib.scrypt`): `Accounts` in `<data>/accounts.db`: users (name unique in any case, scrypt password, `admin`), teams (`dir`: '' for team 1), members (owner / member; never no owner), agent keys (sha256; `hub` = the hub's `--key`, team 1's, replaced when the hub starts with another; a member's go when they leave), links (invite 7 days, reset 24 h, once; only the newest reset), logins (sha256 of the cookie's token; end 180 days unused). `claim`: team 1 with its key while nobody's in it (that user becomes the admin); `redeem`: a new account or an existing one with its password; `may_reset`: the admin, else an owner for someone whose every team they own. Notifications: `profiles` (email, iRacing name, `url`: the dashboard's address as the user opens it, for the links in emails), `subs` (user, team, event, channel; only members get them, gone when they leave), `push_subs` (a browser's endpoint and keys; at most 10 per user, the same endpoint again replaces it; deleted when the push service answers 404/410). Practice overlay: `in_car` (user, team, track, car → `ref`: what they chose on the Coach page; gone when they leave or delete that lap file), `member_named` (who drives under an iRacing name, for an agent with the team's key). Errors: ValueError 400, PermissionError 403, LookupError 404, `Throttled` 429. |
| `notify.py` | Hub side, stdlib + `cryptography` (only for web push, imported when used). `Detector` (per team): every 2 s over the hub's cars with data < 6 h old, events with keys that are the same each time (`session`, `driving:<stops>:<driver>`, `stop:<id>` 8 s after the pit exit (a visit that ended out of the world, as at a swap's blink, waits 120 s; a penalty is "Penalty, lap N"), `box:<lap>`, `silent:<priv_wall>` after 20 s, in a race `incident:<count>` (each count the team reaches; `@inc` keeps the last, so the title says `+4x`), `inc_near:<step>` (`TeamCar.incidents` `near`) and `inc_step:<step or limit>` (only the highest when the hub first sees several passed), `drive_report:<first stint>:<driver>` once the swap's stop is over or the session ended; stints by `TeamCar.stint_stops`, `session_report` (with *How the advice held up* in a race: `_review_lines`)); sent keys in `<team>/notified.json`, a session already ended when first seen sends nothing, a stop or drive older than 15 min (session time) is marked silently. `Notifier`: a scan thread and a send thread; recipients from `Accounts.subscribers` (not to the driver it's about for driving/box/silent/incident/incident_limit, by iRacing name); the feed `<team>/events.jsonl` (account page: the latest 30). `Mailer` (SMTP STARTTLS, one connection per batch), `Pusher` (VAPID ES256 JWT, `sub` = the repo's URL; `encrypt`: RFC 8291 aes128gcm), `push_endpoint_ok` (`PUSH_HOSTS`: FCM, Mozilla, Apple, `*.notify.windows.com`, HTTPS, port 443). |
| `static/` | `sw.js` (the service worker: shows each push, a click opens the dashboard at its tab), `manifest.webmanifest` and the icons (`icon-192.png`, `icon-512.png`: a chequered flag on `--accent`; an iPhone gets web push only from a Home Screen app), and Inter (`inter.woff2`, latin, every weight in one file, with its OFL licence): the dashboard's only font, no font CDN. |
| `teamcore.py` | `TeamCar`: merges all agents' messages into laps, stints, pit stops, per-driver stats and the fuel plan (`plan()`; its `save` (`_saving`): the fuel per lap from now that drops a stop (every stop left a full tank, the reserve at the flag, `finish_for` one stop fewer), how much less, `gain_s` (`stop_loss` of 0 L plus the fuel that no longer goes in), `pays_s` (gain ÷ laps left)); a swap's blink out of the world is one stop (`_same_visit`), a penalty without a swap starts no stint (`stint_stops`, `view()["stint_idx"]`) and stays out of the pit loss; `wet_fpl()`/`dry_fpl()` for the hub's wet factor; `fill_rate()` (our fill rate: the fuel rising between two readings of the driving PC in the stall, kept with each stop as `fill_lps`; else 2.5 L/s), `stop_loss(add, lap_t)` (each stop's loss (`_losses`, as `pit_loss`) moved by its fuel against `add` at that rate, the median; the setting before our first stop), `rejoin(plan, now)` (in a live race, not in the pits: `board.rejoin` now with `add_now` and at the box lap with `add_at_box`; as the car comes in a stop keeps it as `rejoin` (with `loss_stops`: 0 = the setting) and the plan as `advice` (box lap, fuel, `finish`, `fpl`, `lap_time`)), `_came_out` (the board `CAME_OUT_S` 5 s after a real pit exit, in a race, off pit road, once, ≤ 60 s: `board.rejoin` with no loss, kept as the stop's `came_out`), `review()` (*How the advice held up*: per stop the box lap against the lap it came in and the fuel then, the fuel advised / in the menu / added, the stop's cost (`_lap_t_before`: the 5 green laps before it) against `loss_pred`, `came_out` against `rejoin` (`cpos_ok`, `ahead_ok`, `gap_err`); penalties not scored; `summary`; `_finish_check`: after the flag the last lap's fuel against `finish_margin_laps`), `incidents()` (the team's count, the highest any reading said (`_count_incidents`: the driving PC's `incidents_team`, the session info's `team_inc`), against the meta's limits: `next` penalty or limit, `near` within `INC_NEAR` 4, `reached`); `freshness()` says live / frozen / ended; `result()` where we ended a race that's over (the last position saved, overall and in class, of how many cars, `flag`: seen by the agents, else only the last known; in `/api/sessions`); `view()` is what the dashboard gets (with `rejoin`, `incidents` and `review`); its `board` (every car, saved as `olap`/`lineup`/`board` records). `driver_stats(cars, kind)`: the Driver stats page over every session on the hub (`kind` race, practice = every other session, or all; `fastest_in`: sessions with the team's fastest lap; laps on rain tyres apart, under `wet` per race and per track, `cond` says which are on top: `_weather`, `wet_lap`); per track and car its `sessions` (newest first, `first`/`last`; practice: the track practised last first) and `track_compare`: per driver the best time in each sector (laps without pit lane or caution), the `ideal` lap (their sum, never over the best lap), the average per sector (green laps), each sector's typical lowest/highest speed, top speed (best, median; the board's for laps from before) and the spread of green laps (`sd`). |
| `laps.py` | Hub side, stdlib: laps from .ibt files (as the dashboard sends them: every 2 m of the lap, `ch` t/v/thr/brk/gear/steer/ax/ay/lat/lon). `validate`, `LapStore` (`<data>/laps/<id>.json.gz` + `index.json`, rebuilt from the files if it doesn't match; id = hash of driver, session, lap and its start, so an upload again changes nothing; at most 4000 laps / 500 MB), `brake_zones` (brakecoach's, zones that share an apex merged), `compare(a, b)`: the gap along the lap, the corners (where either lap brakes, `_corner_zones`: at Watkins Glen's Outer Loop one driver only lifts; a brake point is the start of the main braking, not a later touch of the brake, `_brake_point`; each from halfway along the straight before to halfway along the one after, so they add up to the gap) with each lap's brake point and speed there, peak brake, apex speed, full throttle, exit speed, top speed to the next corner and the differences in words (`reasons`), the 3 corners where A loses most, 50 m segments (time, speed difference), both racing lines from the GPS in metres. A lap may carry its `rig` (setups.py; a bad one is dropped, not the lap), `complete` adds it to a lap that came without, the index keeps `setup_id`, `setup_name`, `fuel`, `track_temp`, `dc`. A lap may carry `ibt`, its file's id (16 hex digits); when the store is full, an agent's lap first makes room (`_make_room`: the oldest laps with a file in the bucket that aren't among their driver's `KEEP_BEST` (5) fastest on that track and car; laps added by hand stay). `IbtFiles`: the files in the team's bucket (`<data>/ibt.json`; id = the sha256's first 16 digits; `announce` gives the key `<prefix>team-<id>/<track path>/<day>/<driver id>-<start>-<sha8>.ibt.gz`, `done`, `list`). |
| `setups.py` | Hub side, stdlib: the Setup pages (experimental; the whole team sees every setup). Setups: `validate` a lap's `rig` (kept as at most version `KNOWN_V`, so a newer agent sends it again once the hub knows more; what the hub doesn't know is left out); `kind` of a garage value: `set`, `follows` (corner weights, splitter height; ride height where the car has spring perches), `wheel`, or None (last temperatures, wear, fuel, lights, the aero calculator); `setup_id`: a hash of what's `set` only, so fuel or the brake bias don't make another setup; `sheet(a, b)`: the garage laid out as iRacing's, without a list of options per car: its tabs (`TABS`), in each first what the front and the rear both have or every wheel (one line, `front` and `rear`; `[left, right]` when those differ), then the other options by iRacing's box (`BOXES`, `only`), last what `follows`; a line's `unit` apart, `differs` with two setups, iRacing's names in `words`; two options with one name for the same place get a line each, so none falls off; `wheel`: the sheet's last part, what was on the wheel in those laps (`WHEEL`), else as it left the garage (`garage`); `groups` (the setups of these laps with who drove them, best and typical laps; one name for several is numbered), in the order they were driven (`_when`). Setup files: `SetupFiles` (`<data>/setups/<id>.json.gz`: the .sto as it came, with its name, car, track (None: any), note, who and when; id = hash of the bytes, car and track, so the same file again changes nothing; at most 1000 files / 100 MB, 500 kB each), `check_file` (is it a .sto, by its header), `file_name` (nothing Windows refuses in a name), `driven` and `file_of`: a file and the laps on it find each other by the name iRacing writes into the telemetry, in the file's car and track, never a lap on a setup that was changed since it was saved. |
| `planner.py` | Hub side, stdlib: the Stint plan page, and the plan followed in the race (`follow`: what's left of it from the car's fuel plan, `TeamCar.plan`: the stint being driven ends at its box lap or earlier if the plan says so; `place`: which stint of the plan the car is in, a driver who stays in where the plan has a swap keeps their place; `schedule(now=)`; automatic drivers as the plan had them before the race, so they don't change every lap). `doc.live` is the switch (`set_live`, `POST /api/plans/<id>/live` `{on}`; on turns another plan for the same race off); `Hub.follow` finds the plan (`_plan_for`: a race at its track and car within `LIVE_AROUND` 3 h) and gives each car's `stint_plan` in `/api/state`; in the pits it stays as the car came in. `PlanStore` (`<data>/plans.json`: what people chose, None = automatic; `version`, one put on top of the version it was made on, at most 50), `validate`, `numbers(cars, same)` (each driver's green laps and valid fuel at the plan's track and car, dry and wet apart; laps from before the agents sent the weather count as dry only within 7 % of a quick one; what our stops cost in races, here or else elsewhere), `fill_in` (every number with where it comes from: you, own laps, team average, fuel data, estimated from dry), `schedule(doc, nums, cond)` (stint by stint: the tank with `reserve`, full tanks but the last fill (to the flag + `margin`), a stop's loss moved by its fuel at `FILL_LPS`; automatic drivers: there, not over `max_row`, least driven so far, leaves first; `split` even = the same number of stops with equal stints; `issues`, `skip`: the fuel per lap for one stop fewer, whole laps per tank). Endpoints: `GET /api/plans` (`{plans, names, season}`), `POST /api/plans` (`{doc}`), `GET`/`PUT` (`{doc, base}`, 409)`/DELETE /api/plans/<id>`; `Hub.plan_view`. |
| `season.py` | Hub side, stdlib: iRacing's season schedule for the Stint plan page, one series (`SERIES`, the GT Endurance Series). `read(pdf)` → `{series, season, when, weeks: [{week, date, track, minutes, starts}]}` from the public PDF at `URL` (iText, 14 pt headings, a 9 pt table in 4 columns; `starts()` from "Races Saturdays 9 and 19 GMT and Sundays 17 GMT"), ValueError rather than a wrong schedule; `SeasonStore` (`<data>/season.json`, one for every team, `Teams.season`; `start()`: a thread that fetches the PDF when it's `due`, a day old, and tries again after 15 min; after a failure the old schedule stays and `error` says why); `PATHS` (tracks it names otherwise than iRacing's list). `Hub.season_view` (in `GET /api/plans` as `season`): each week's track key and starts with `green`, `over` and the `plan` made for it; `_green_after`: session start to green flag, measured in our own races (else `GREEN_S` 20 min). `Hub.next_race` (`GET /api/next-race`, for Home): the first race we made a plan for (a season's start or our own), with its plan's laps, stops and stints; without one the season's next with its starts; once a planned race has started its week is done. |
| `coach.py` | Hub side, stdlib: the Coach page's numbers. `pick` (a driver's clean laps within 3 % of their best, at most 30), `options`, `option` (one track and car of them), `against` (who a driver is compared with: what's asked as far as it's there, else their fastest teammate, else themselves), `choose` (what the page starts with: the user's iRacing name, else their account's name, and their fastest teammate), `fits` (a lap file: same track and car), `sessions`, `analyze(mine, ref, kind, fuel)`: the typical lap of each (`TYPICAL` 5 fastest: per corner the mean time, the median driving) over Compare laps' corners; `kind` driver, self (per corner their own best run) or ghost (one lap file); per corner the loss, its half before and after the slowest point, `sure` (more than 0.03 s and than its own wobble), `diffs`, `todo` (instructions, the costlier half first); `main`, `worst`, `better`, `grades` (A–E by % of the lap lost), `habits` (throttle while braking, hardest braking, coasting, full throttle), `traces` (speed, throttle, brake) for the 3 worst; against a ghost our speeds are measured as a lap file's are (`_along`: metres of track over time; the car's own meter counts the metres driven, up to 5 km/h more or less in a corner, and then the speeds didn't explain the time lost: 0.25 s off over a lap of Watkins Glen, now 0.01 s), `map` (the track's shape every 10 m from the fastest lap's GPS, for the small maps; not in Claude's facts). `COACH_V` goes up when it changes. |
| `advisor.py` | Hub side: Claude's written advice on the Coach page. `facts(analysis)` (all Claude gets: the page's numbers, no names, no telemetry), `Claude` (the `anthropic` SDK, imported only with a key: `ANTHROPIC_API_KEY` or `TEAMDASH_AI_KEY`, `TEAMDASH_AI_MODEL`; `claude-opus-5-6`, effort medium, a JSON schema, server-side `fallbacks`), `strange_numbers` (numbers in the text that aren't in the facts: one chance to correct, what's left is shown), `Reports` (per team `<data>/coach/`: `usage.json`, `TEAMDASH_AI_MONTHLY` 60 a month, given back when nothing was paid; per user the last report per comparison, `basis` says whether it's still about these numbers; written in a thread). `ADVICE_V` goes up when the prompt changes. |
| `olap.py` | Hub side, stdlib: `read` (iRacing's .olap/.blap, as in a VRS datapack: time, throttle and brake every ~2 m, speed from the times; no GPS or steering) onto the 2 m grid, its layout in the docstring (the number of sectors comes after a 3 that's in every file: until v0.8.6 that 3 was taken for it, as the first two files were of Misano, which has 3, and so every track with another number was refused; an error says the file's version and what didn't fit, so a picture of the page is enough to go on with), `GhostStore` (`<data>/ghosts/<user id>/`, only the uploader's: VRS allows personal use only; at most 200). |
| `board.py` | Hub side, stdlib: `Board` (one session's line-up, newest positions from one agent at a time while its board is < 3 s old, every car's laps merged from all agents; `rows()`: the leaderboard with gaps overall and in class, last/best/average/last-5 average lap, top speed, pit stops, drivers seen), `rejoin(rows, loss_s, lap_s, ahead_s)` (where we come out: every car moved on `ahead_s` at its last-5 pace, our ghost `loss_s` behind us; position overall and in class before and after, the class cars just ahead and behind (`after`: the rows the Trackmap page's ghost row goes under), traffic within `TRAFFIC_S` 2 s on the road, any class and lap), `car_make` (from the sim's car name), `car_logo` (iRacing's public logo for a make, only the ones checked to exist), `TrackMaps` (outlines per track path; a north-up one wins, else the best-closed), `art_folders` (where iRacing's map of a track can be, from its ID and path). |
| `pitcore.py` | pitpredict's model (`Tracker`, `evaluate`, `summarize`), copied from pitpredict with these additions: `EventLog(sink=)`, `Tracker.update_config` (+ `_assume_start_fuel`), and the paths the sim reports (`SessionMeta.track_path` = `WeekendInfo.TrackName`, `CarState.car_path` = `CarPath`, both in the `meta` event), and our car's fuel only from a real reading (`_own_fuel`: not 0, not in the garage; seen at Monza 2026-12-18: an agent started with the car in the garage counted it from 0 L and "learned" 3.4 → 2.72 L/lap), taken from the gauge once the car is on track when its start was missed; since the Monza rain race (2026-12-19): on wets in a session declared wet a car's base fuel/lap is VRS × `wet_fuel_factor` (0.95, or the hub's measured one; `_conditions`, event `fpl_wet`, a tyre change between wets and slicks drops what it learned); a black flag in `CarIdxSessionFlags` (`black_flag`: unsigned, > 0) shortly before or during a stop makes it a `penalty` (no learning, own kind); learning upwards only when the car came in on its last 2 laps by the estimate and ≤ 25 % over its base, a compound change takes `tire_change_s` off the fill time; `avg_lap` over the last 8 laps; a prediction past the fuel says `overdue` laps. **pitpredict's own copy is still its first commit (2026-11-21): none of the changes here went back yet.** |
| `fieldwatch.py` | `FieldWatcher`: pitpredict's `App` without files, in the agent. One `Tracker` per race session (practice/warm-up when `defaults.practice`), `fev` per logged event (`seq` per agent), `field` table every 2 s (rows with `overdue`, `wet`; the session's `declared_wet`, `wetness`, `wet_factor` and where it came from), `cars` (track + car models) every 10 s while a session is not tracked. |
| `fieldstore.py` | Hub side, stdlib: `FieldStore` (per session one `Source` per agent, events deduplicated by `seq`, the primary source, accuracy summary; an offline session's files start with a minus), `Catalog` (iRacing's cars and tracks from `iracing_catalog.json`; `car_key`/`track_key`: name or path -> path, without accents or case), `FuelConfig` (validate, keys made canonical, atomic write, `resolve(track, path, defaults)` to pitcore's config format with the hub's additions, version = content hash). |
| `iracing_catalog.json`, `make_catalog.py` | iRacing's cars (name, path, group) and track layouts (name, venue, layout, path), parsed from iRacing's support pages "Filepath for active iRacing cars/tracks" (`uv run make_catalog.py` to refresh; the json is committed and goes into the image). |
| `fieldreport.py` | `report_data(events, team_fuel)`: pitpredict's report as JSON (summaries, per kind/horizon/car, dry vs wet (`conditions`: fuel and final stops), every stop, prediction history arrays, own-car fuel check). |
| `dashboard.html` | Single-file vanilla JS page, no build step. **Names since the redesign of 2026-12-29** (the addresses stayed; the dated notes below may use the old names): Team car = *Car* (`#team`), Race = *Trackmap* (`#race`), Field and Report = *Rival stops*, *Now* and *How accurate* (`#field`, `#report`), Drivers = *Driver stats* (`#drivers`), Coach and Compare laps pages of their own. The shell: `MENU`/`PAGE`, `navDraw` (sidebar `#side`; below 900 px the bar `#bar` and the sheet `#sheet`), `navOn`, `navLive` (green dot at Car while a session runs); `#strip` above the Race pages (`sessStrip`, `STRIP_TABS`: LIVE / NO DATA / ENDED / REVIEW, the list of the last 12 hours' sessions, *Back to now*; rewritten only when it changes, else its list would close). Home (`#home`, and `#team` while nothing runs: `homeFetch` every 30 s from `/api/next-race`, `/api/sessions`, `/api/drivers?kind=all`, `/api/coach`, `/api/trackmap`; `homeHtml`, `outlineSvg`; on top our coming race, `nextHtml`: the planned one's times and stints, else the season's next with its starts to pick from (`planWant`: opens the new plan with it); the last session's card starts with a race's result, `resultNum`: *P5 of 30, finished*, with more classes the place in ours). Car (`livePart`): the panels `.keyp` (fuel, box in, next stop; at *BOX THIS LAP* the red `.boxbar`, fuel and where we come out), the driver row, the small `.facts`. `boot()`: `#invite=`/`#reset=` links (the token in the fragment, never sent in a URL), else `/api/me`, else the login form (with *Set up this hub* while team 1 has nobody; an old `?key=` link fills in its key and leaves the address bar). `TEAM` goes as `X-Team` on every request; with several teams a picker above the user's name in the menu (`.teamsel`, also on the account page) reloads the page. *Team and account* (`#account`, the user's name in the menu, 30 s): you (password, log out), your agent keys, the team's members, roles, invites, password links, keys, name; for the admin every team. A new key or link is shown once. *Notifications in <team>* (`notifyCard`): a tick per event and channel (saved at once), email address and iRacing name, *Turn on notifications on this device* (`pushOn`: permission first, while it's still the click; `/sw.js`; subscribe with the hub's key; the hub's id of it in `teamdash.pushid`), the devices, test email/push, the team's latest events. Pages (hash routing, only the visible one polls): Car 1 s (the weather as a chip, penalties tagged in the stops; `incCell`: the team's incidents, the next penalty or the limit (orange when `near`), the driver's own; `rejoinCard` *Where we come out of a stop*: now and at the box lap, pit loss, position, the class cars around us, traffic; a tile *One stop fewer* / *Skip the last stop* from `plan.save`, orange above 10 %; after a race (`reviewPart`) `reviewCard` *How the advice held up* from `review`), Trackmap 1 s (leaderboard with logos + track map, beside it from 1200 px: a big map with the board as the narrow, compact column, or with *Smaller map* (remembered in the browser, `teamdash.racemap`) the map as the narrow one; iRacing's map with our outline fitted onto it (`artFit`), else the outline alone; built once per session and map, the dots drawn 1.2 s in the past between the board's positions (`raceTarget`; never backwards unless it jumped > 0.08 lap: moving them at the average lap pace stuttered at Monza), ringed in the card's colour; in a live race our ghost after a stop now (`raceGhost`: a dashed *pit* ring the stop's loss behind our dot, moved with it in `raceFrame`) and a row *us after a stop now* under `rejoin.now.after`; the leader and the car right behind us (as the board lists them: in our class while it shows our class) in colours of their own (`raceMarks`: the first of a list that's far from every class colour; purple and red next to iRacing's yellow GT3), named in the legend, drawn above the others, ours on top, their dots on the board the same (`markColor`); a class colour that's white, grey or missing (a one-class session's is white, unreadable on the track tinted light grey in dark mode) becomes a bright one no other class has (`raceColors`), on the board too; hover or tap a car for its card; the board's columns hide by the card's width, container queries `.c9`/`.c7`/`.c5`), Rival stops 2 s (an empty car `overdue N laps`, a `wets` tag, the wet factor in the header and a banner while declared wet), Driver stats 10 s (redrawn only when the data changed; Races / Practice / All sessions: a card per driver, best lap per track side by side with a strip chart of green laps and, once there are sector times, *Sectors* (`sectorPart`: Best / Average per sector and driver, the gap to the fastest, the speed range under each time, ideal or average lap, top speed, spread; beside it the track's outline (`/api/trackmap`) with each sector in the colour of the driver fastest there, `sectorMap`; laps on rain tyres as open circles, *Dry* and *Wet* rows (`weather`, `condRow`) and a *Dry* / *Wet* switch at the sectors), in Practice also the sessions it rolls up (`trackSessions`) instead of a card per session, else per race; a switch to Compare laps, `#compare`, 30 s: the agents' laps come by themselves (ibtsync.py); .ibt files read in the page (`ibtRead`, in 16 MB slices; laps line to line, no pit road, reset or time gap; on a 2 m grid, `cmpGrid`; ibt.py is its port, tested against it), the laps ticked uploaded one by one; two laps picked per track (A = `--d1`, B = `--d2`); the comparison: where A loses most, iRacing's map with the cleaner lap's GPS line fitted onto it (`artFit`, its `tf` maps the other line), 50 m coloured by time or speed, a corner zoomed with both lines, brake point, apex and full throttle (`artPaint` draws iRacing's layers again at that scale); charts along the lap (gap, speed, speed difference, throttle, brake, acceleration, gear; a shared crosshair that also puts a dot per lap on the map); the corner table), How accurate 10 s (ETag; dry vs wet once a wet stop is scored), Sessions 30 s (every session on the hub; practice, qualifying and testing at one track are one row when there are several (`sessGroupRow`: *Compare the drivers* opens Drivers, Practice at that track, `drvFocus`; its sessions in a `<details>` kept open over the redraws, `sessOpen`); opening one points Team car, Race, Field and Report at it, `archived`, with a *Back to now* banner on each), Fuel data 5 s (pick track + car, enter fuel/lap; overview card per track; tanks; settings, the wet factor among them; every change saved at once with undo). Coach (`#coach`, under Drivers, 30 s, 3 s while Claude writes; `loadCoach`, `coBody`, `coAiHtml`): the one thing to work on with a small track map (`coMap`: north up, every corner numbered, the costliest orange; a tap goes to the corner's card or row; `coMini`: a thumbnail at each corner card and in Claude's advice), best and typical laps, *Advice*, written by Claude (a `<details>`, open or closed remembered in the browser; a button; hidden without a key), the 3 worst corners with speed, throttle and brake under each other (`coTrace`), grades, habits, every corner, sessions, the user's lap files; *In your car* (`coCarHtml`, `coCar`; tag `trial`): what the practice overlay compares this user with on this track and why, *Show this in the car*, *Back to automatic*, whether the overlay has it by now, how to get one. Compare laps also lists the bucket's files (*Telemetry files*, `cmpIbtDraw`, `/api/ibt`, a download each) and links each compared lap's file (`.ibt`); a Drivers track card with .ibt laps of its track has *Compare laps* (`cmpGo`: the fastest driver's best clean lap as B, the next driver's as A). Setup (experimental, a menu group of its own with a tag, `MENU`'s third field): Setups (`#setups`, 30 s, `loadSetups`, `su…`): a setup as a sheet (`suSheet`: a card per tab of iRacing's garage, the front beside the rear, then what was on the wheel; two columns from 770 px), a second one (*Setup B*, or *None: only A*) with its value under A's only where it differs (`.dif`), *Every option* / *Only what differs (n)* (the page's own, kept with what was picked in `teamdash.setups`), the lap times of who drove both (`suTimes`), and the setups driven on that track (`suTable`; a name there shows it as A); *Download its file* where the team shares it; without any setup it says to restart the agent. Setup files (`#setupfiles`, 30 s, `loadSetupFiles`, `sf…`): the form (`sfForm`: car and track for all of them, filled in from the laps driven under that name, else our car; a note each), left alone by the polls; the list (`sfList`: a card per car with its folder and how to load one, a track filter, *Driven by …, best …, see its values*: that setup on Setups). Files dropped on a page: `dropZone` (Compare laps, Coach, Setup files). Requests time out (4 s; report 15 s); when the hub doesn't answer, Team car and Field redraw their last data, older. |
| `start-agent.ps1` | The agent's starter on a teammate's Windows PC (PowerShell 5.1 and 7, plain ASCII: 5.1 reads a script without BOM as ANSI). The first time it asks for the hub, the agent key (hidden) and the name, kept in `%APPDATA%\teamdash\agent.json` (never in the repo); `-Setup` asks again, `-Shortcut` puts *teamdash agent* on the desktop (`-NoExit -ExecutionPolicy Bypass -File`, so Windows' default policy doesn't block it), `-AgentArgs '--no-field'` passes options on (e.g. `'--no-ibt'`, `'--ibt-rate=1'`; several with commas). `-Overlay` (and `-OverlayArgs`, as `-AgentArgs`; a trial) also starts `overlay.py`, in the same window, so Ctrl+C stops both; the agent starts whatever happens to it. `-Shortcut -Overlay` makes a second shortcut, *teamdash agent and overlay*: on a branch without the overlay that one fails, the agent's own doesn't. Each start: `git pull --ff-only` (a failure only warns), `GET /api/health` (warns: Tailscale?), `uv run agent.py --hub --key --name`. |
| `simulate_team.py` | Deterministic fake 3 h Misano race (seed 3): two drivers swapping at every stop (8 s into the stall, the car out of both PCs' world for 1 s, as at Monza; `TeamRace(blink=False)` without; since 2026-12-24 the team car's stop is the fuel and then `TEAM_WORK_S` 21 s, as at Monza; the opponents' still max(fuel, 22 s) + 1 s), a lap's time shown 1.6 s after the line (`LAST_LAP_S`), collision on lap 15 (+5 % fuel), incidents +4x/+2x/+4x on laps 15/40/66 against `INC_LIMITS` (a penalty at 10x and every 5x, the limit 17x), a caution. Drives real `TeamAgent`s through a fake irsdk view per teammate. `--live` serves the dashboard (with the field), `--http` goes through `HubClient`, `--field` adds four opponents that make fuel stops (one car model without fuel data) and `FieldWatcher`s. `--rain` (`run(rain=True)`): rain from about lap 30, declared wet; every car on wets at its next stop (tyres after the fuel, 25 s), laps × 1.15 and fuel × 0.92 (ours) / 0.90 (the field) on wets, × 1.30 / 0.85 on slicks. A made-up track shape (`track_point`) gives the driving PC `VelocityX`/`Yaw` for the outline. Each track has iRacing's sectors (`SplitTimeInfo`; VIR's from the .ibt). `--track vir` (`use_track`): the same race on VIR (path `virginia 2022 full`, ID 465), shaped by `simulate_vir.json` (the outline the agent drew from a real .ibt), so the Trackmap page shows iRacing's map with the cars on it; the agent's outline from the simulated laps is the .ibt's within 1.1 m RMS. |
| `demo/` | The demo in the browser (GitHub Pages; no hub, nothing to install): this commit's `dashboard.html` playing a recorded, made-up race. `build_demo.py FOLDER` (~1 min, stdlib) writes the site: `race.py` runs the simulated race on VIR through the real agents into a real hub and keeps the hub's answers over HTTP, what the page asks over and over (`LIVE`: state and race every second, field every 2, report every 10) from 165 s before to 375 s after our second stop, everything else once with every choice the pages offer (`everything_else`); `rows` writes the first answer and then only what changed (`diff`, checked with `changed`: 9 minutes are ~0.4 MB gzipped), an answer over 60 kB in a file of its own; `page` puts `player.js` into the page's head (it replaces `fetch` and shifts `Date`, starts again at the end; anything but a GET answers 403 *This is a demo: nothing is saved.*; an unknown choice 404 and a console warning), a security policy that lets the page reach only its own files, the tags for links to it with `preview.png` (the call to box, 1200x630, taken by hand from the built site), and `card.html` (what you're looking at, with jumps to the call, the stop and the way out: `moments`, found in the recording). It stops when the lines it changes in `dashboard.html` are gone. `race.py`: `DemoRace` (`TeamRace` with sixteen made-up rivals and a GT3's speed along the lap, through the hook `speed`), `DemoView`, the sessions of the days before (`EARLIER`, each in a process of its own), laps, setups, plans; the clock is the race's (last Saturday 14:05 UTC). `lapmodel.py`: a lap of a GT3 from the track's shape alone (`Line.drive`: cornering, braking and power limits), a driver is that car with a little less in some corners (`JIM`), so no real telemetry is in it. No iRacing map, logos or calendar. `.github/workflows/demo.yml`: built and tested for every pull request and commit on main, from main online when Pages is on in the repository's settings. |
| `simulate_field.py` | pitpredict's `simulate.py` FakeIR (110-min multiclass race, seed 7, practice and qualifying first) through `FieldWatcher` and the hub. |
| `tests/` | `unittest` suite on top of the simulators (`test_pages.py` with `pagerace.py` (2026-12-30): the dashboard in Playwright's Chromium, which reaches only the test's hub: the simulated race from 1:01 in real time, what every page must show, the menu, 360–1280 px (no sideways scrolling, no label broken over two lines), each smooth update against the same HTML from scratch, the plan switch, what the practice overlay compares with (chosen on the page, asked as the overlay does), log out and in, then no data, the review, an empty hub and a race with rain; skipped without the `pages` group or its browser, unless `PAGES_REQUIRED`; `test_season.py` with `schedpdf.py`: a made-up season PDF laid out as iRacing's (iRacing's own stays out of the repo) read, refused when damaged or different, the next race and its plan, the green flag from our own race, a track iRacing's list lacks, our coming race for Home, and the hub fetching it from a stand-in server (once a day, for every team, what goes wrong); `test_planner.py`: the plan followed through the simulated race (box lap, who's next, the messages 15 minutes ahead), changes during it, the switch; the stints on made-up and 1500 random races (laps join up, no stint runs dry, the clock runs out), what is set stays, who is there, the hub's own laps, the store and its endpoints; `test_coach.py`: made-up drivers with known differences, lap files written by `tests/olapfile.py` (any number of sectors; five unless told otherwise, as with three the wrong 3 passes too), each user's own files, the advice through the real SDK against a stand-in for Anthropic's API, the endpoints; full race vs truth, fuel plan (the saving that skips the last stop against what the car burned, and on made-up numbers), key, logins and teams over HTTP (`Logins`), restart, PC drop-out, pit-event gating, HTTP path; `test_accounts.py`: passwords, links, idle logins, the hub key, who may reset whom, team 1's old data; `test_laps.py`: lap validation, store, compare on made-up laps with known brake points and speeds, endpoints; `test_field.py`: parity with a plain pitcore loop, report, two agents, primary failover, fuel data during the race, our car after a start in the garage, endpoints; `test_rain_race.py`: what the Monza rain race taught (a swap with the agents' real timings is one stop, also loaded from a hub file that split it; penalties; rain re-bases the green laps; the agent's black flag and weather; pitcore's learning guards, penalty, overdue and wet factor; the board from one agent; the rain race end to end: our wet factor reaches the field's predictions); `test_rejoin.py`: where we come out of a stop on made-up rows (traffic across laps, the others at their pace), the stop's loss and fill rate, the incident steps, where we came out (`came_out`: 5 s after the exit, once, not on pit road, in practice or late; kept) and the review on made-up stops, and the simulated race (the prediction as the car comes in against where it came out: class position and the car ahead within 2.5 s once a stop was measured; the hub's `came_out` against the sim's truth within 1.5 s, the review; the incidents and limits through the agent); `test_practice.py`: Offline Testing on three days by two drivers as three sessions (the 2026-12-23 mix-up), the same ID after an agent restart, sector times (gap, jump, own speed), the Driver stats page's comparison; `test_ibt.py`: .ibt files written as iRacing's (`tests/ibtfile.py`: a drive with an out-lap, off-track, incidents, resets, gaps, drive-throughs and its truth) cut into laps, and the page's own code run under node on the same files and numbers (skipped without node); `test_ibtsync.py`: a recording's laps on the hub and its file in a fake S3 that checks each link's signature, the gate (in the car, a race, an upload stopped half way), restarts, `since`, unfinished files, no bucket, a refusing bucket or key, a full hub, pruning, the hub's endpoints and other teams, and the simulated race's telemetry all through while a file is cut and its upload hangs; `test_setups.py`: the setup read from a made-up .ibt, what makes another setup and what doesn't, the sheet of one garage and of two (and that no value falls off it, on 300 random garages), the page's view and endpoint, the order setups were driven in; setup files: back as they were shared, what's refused, who may delete one, which laps were driven on one; `test_demo.py`: an answer's changes and back on random documents, the made-up laps' limits, and with `DEMO_SITE` (the built site, from a plain file server in a folder as on GitHub Pages): every page, choice and screen width, the buttons, the recording as the page plays it (also back in time) against the same worked out in Python, nothing private in it and no request elsewhere; `test_overlay.py`: what the practice overlay says and when, on made-up laps driven again at 60 frames a second (every moment; resets, spins, traffic, missing and doubled frames), what it makes of the hub's answers, what's chosen on the Coach page (through a real hub: each kind, whose key, what's gone since, a hub from before), a lap file's corners against the page's own numbers, silence in a race, pyirsdk itself on memory laid out as iRacing's (`tests/fakesim.py`), the window's drawing on a stand-in for tkinter; `test_overlay_windows.py`: only on Windows with `OVERLAY_WINDOWS` set (`.github/workflows/windows.yml`: for a pull request that changes the overlay or the starter, or by hand): `start-agent.ps1 -Overlay` for real next to a pretend iRacing, with the window, the mouse, a choice on the Coach page and Ctrl+C; `test_s3.py`: AWS's presigned example byte for byte, OVH's path style as botocore signs it; `test_notify.py`: the simulated race's events each once and in order (the incidents too; the session report's advice lines), nothing again after a restart or for a session from before, a quiet driving PC, who gets what by which channel, the SMTP conversation, RFC 8291's example message byte for byte, the VAPID token, push endpoints, the endpoints). |
| `Dockerfile`, `.github/workflows/image.yml` | The hub's image (decided 2026-12-18: the whole app in an image, no ConfigMap): `python:3.13-slim` + `cryptography` (web push) + `anthropic` (Coach advice), the hub's modules, the dashboard, `static/`, the catalog and the agent's files (agent.py, fieldwatch.py, ibt.py, ibtcar.py, ibtsync.py; hashed: `agent_version`), user 65534. CI on every push to main and every pull request: the job `pages` (test_pages.py) and the job `image`: the tests (`uv run --group hub`), build, a smoke test; only from main: push `ghcr.io/martijnstraatman/iracing-pitwall:<commit>`, and `:main` if that's still main's newest commit (two pushes 13 s apart on 2027-01-01 left it on the older one); a version tag (`v*`, a GitHub release; v0.1.0 on 2026-12-23, v0.2.0 on 2026-12-24, v0.3.0, v0.3.1, v0.4.1, v0.5.0, v0.5.1 and v0.5.2 on 2026-12-29, v0.5.3 and v0.5.4 on 2026-12-30, v0.6.0, v0.6.1, v0.6.2, v0.6.3, v0.6.4 and v0.6.5 on 2026-12-31, v0.7.0, v0.7.1, v0.8.0, v0.8.5 and v0.8.6 on 2027-01-01, v0.9.0 on 2027-01-02) builds nothing since 2026-12-29: its `release` job waits for main's image of that commit (at most 15 min) and names it `:<tag>` too, the same digest. |
| `kustomization.yaml`, `k8s/` | Kubernetes deployment: the image (`images:` tag `main`; Flux on the home-lab sets the pinned commit's), optional Secrets `teamdash-mail` (`TEAMDASH_SMTP_*`, `TEAMDASH_MAIL_FROM`) and `teamdash-s3` (`TEAMDASH_S3_*`: the bucket for the .ibt files) and `teamdash-ai` (`ANTHROPIC_API_KEY`) as env, PVC, Service; `k8s/ingress.yaml` (applied on its own, not in the kustomization) puts it on the tailnet as the HTTPS device `teamdash-hub` (Tailscale Ingress). Runbook: `k8s/README.md`. |
| `simhub/` | A standalone SimHub dashboard for the EPLab RDP-X (800x480): fuel and class standings, from SimHub's iRacing data, not the hub's. `build_dash.py` (stdlib) writes the `.simhubdash`; its fuel average counts clean laps in SimHub dashboard variables, by simpler rules than `teamcore.py`'s. `tests/test_simhub.py` runs its formulas through made-up races in `tests/ncalc.py`, a stand-in for SimHub's formula engine by the rules two open-source projects found (OpenDash, simhub-dash-editor), and checks that the file is what the script builds. Colours (2026-12-31, the user's wish): the dashboard's orange for our own row, the line under the top 3 and the top edge of the two fuel panels, never for a number; warnings in the dashboard's yellow and red (the row was amber, as the warnings). Not in the image. Not tested in SimHub yet (2026-12-31). |
| `docs/screenshots/` | The README's screenshots (all taken again 2026-12-29 for the redesign, 1280 px wide with the menu, Race 1440; Home and Driver stats from made-up older sessions; Home and Stint plan again 2026-12-31 with the season: the race at Paul Ricard, made-up laps there; all once more that day in the new orange, the compare charts and the second driver with v0.6.5; all again 2027-01-01 for the soft shapes, and twice more that day, without *Handling* and with *Setup files* in the menu; before: 2026-12-23; Team car, phone and Race again 2026-12-24 for the rejoin and incidents, the race at about 1:57 then; the repo is public: only the simulator's names). Chrome through Playwright, dark mode, 1280 px wide (Race 1440, Drivers 700, phone 390 at 2x): `simulate_team.py`'s VIR race with the field, fast-forwarded to about 1:56 and then in real time, the Team car and the phone on the lap of *BOX THIS LAP*; Compare laps from the Drivers card's button with two laps posted to the hub: the VIR .ibt's lap 2 as Bas, and a copy made slower in three corners as Jim. Coach (2026-12-29): six made-up laps each from that same lap, Jim's braking earlier and softer and on the throttle later in three corners; the *Advice* card shows its button, no made-up report; again 2027-01-02, for *In your car*, after `overlay.Hub.plan` had asked that hub. The Drivers shot leaves the sector table out (the simulator's speeds are the same on every lap). |
| `CONTRIBUTING.md`, `.github/pull_request_template.md`, `.github/CODEOWNERS` | For who helps out (2026-12-30): how to run and test it, what to ask first, what's decided already. GitHub's rules (repository settings): `main` only through a pull request with the owner's approval and green `pages` and `image` (the owner may push directly), never rewritten or deleted by anyone; `v*` tags only by the owner. |
| `RACE_DAY.md` | The team's checklist: rehearsal, before the start, during the race, when something breaks. |
| `TAILSCALE.md` | Optional: reaching the hub through Tailscale (a hub on a PC shared with teammates; on the cluster it points to `k8s/README.md`). The README only links it (2026-12-24: the user wanted Tailscale out of the README, as optional). |

## Commands

```
uv sync
uv run --group hub python -m unittest discover -s tests -v   # run before every commit (--group hub: web push's tests too)
uv run --group hub --group pages python -m unittest discover -s tests -p test_pages.py -v   # the dashboard in a browser, ~90 s, after a change to it
uv run --group hub --group pages playwright install --only-shell chromium   # its browser, once (PAGES_BROWSER=firefox or webkit: that one)
uv run simulate_team.py                             # prints hub vs truth
uv run simulate_team.py --live --speed 20           # http://localhost:8765/, log in as demo / demodemo
uv run simulate_team.py --live --track vir          # the same on VIR: iRacing's map with the cars
uv run simulate_team.py --field                     # with opponents' fuel stops, prints accuracy
uv run simulate_field.py                            # pitpredict's fake race through the predictor
uv run demo/build_demo.py site                      # the demo as plain files, ~1 min; uv run python -m http.server -d site 8000
DEMO_SITE=site uv run --group hub --group pages python -m unittest discover -s tests -p test_demo.py -v   # its tests, ~40 s
uv run hub.py --key K
uv run agent.py --hub https://teamdash-hub.<tailnet>.ts.net --key K --name X   # a hub on a PC: http://<pc>:8765
powershell -ExecutionPolicy Bypass -File .\start-agent.ps1 -Shortcut   # Windows: settings once + desktop shortcut (git pull + agent)
powershell -ExecutionPolicy Bypass -File .\start-agent.ps1 -Overlay    # Windows: the agent and the practice overlay (a trial)
uv run overlay.py --try                             # the overlay without iRacing: your best lap on the hub, driven again
uv run agent.py --hub ... --key K --import-fuel spa.yaml --track "<iRacing track name>"
kubectl apply -k .                                  # cluster, see k8s/README.md
```

## iRacing facts this relies on

- `FuelLevel` and the other `Player*`/private vars are only valid on the PC of the driver in the
  car; a teammate spectating reads 0.0 (seen in a real race log).
- Driving detection: `DriverInfo.DriverUserID == Drivers[DriverCarIdx].UserID`, or `IsOnTrack`
  and fuel > 0. Verified in the Monza race (2026-12-19): both PCs found the driving one, also after each swap.
- `CarIdx*` arrays (LapCompleted, LapDistPct, OnPitRoad, Position, LastLapTime, TrackSurface,
  ClassPosition, TireCompound) are public on every PC.
- The predictor takes the team car from `DriverInfo.DriverCarIdx` (as `TeamAgent` does), not
  `PlayerCarIdx` (unverified on a crew PC). On a PC that isn't driving it gets no player fuel
  (`snap.player_fuel = None`): a crew PC's 0.0 would set our car's fuel to 0 when joining late
  and spoil the own-car fuel check.
- Offline sessions (Offline Testing, AI) have `WeekendInfo.SubSessionID` 0 (and `SessionID` 0; the ibt library's
  test files too), and the player's car is index 0: every one has the same (sub, session, car). `SessionTime`
  starts at 0 with the session.
- `SplitTimeInfo.Sectors` (session info): iRacing's sectors per track, `SectorStartPct` from 0.0 (VIR 6,
  Monza 5, Spielberg 3). On the VIR .ibt, sector times from `LapDistPct` crossings sampled at 10 Hz agreed
  with 60 Hz within 1 ms and added up to `LapLastLapTime` within 9 ms.
- `SessionState` 4 = racing. Pit events are only emitted while racing (no "stops" on the way to
  the grid or after the flag).
- `CarIdxLastLapTime` updates ~1.6 s after the line (until then it's the lap before's), so a lap is sent once
  the value changed since the line (`new_lap_time`; at most 4 s, then the sectors' sum, `own_lap_time`). Read
  after a fixed 1 s, 27 laps at Watkins Glen (2026-12-28) got the time of the lap before; laps stored
  before the fix keep their wrong times.
- Live telemetry has no car positions on a map (no X/Y, no lat/lon; those are only in .ibt files,
  for the player's car). The driving car's `VelocityX`/`VelocityY` (car frame) turned by `Yaw` and
  integrated over a lap gives the track: on a real VIR .ibt at 10 Hz, 1.3 m RMS (2.3 m max) off
  the GPS on the flying lap. Its out-lap was 10 s off track (`CarIdxTrackSurface` 0; 1 stall,
  2 approaching the pits, 3 on track) and 51 m off the racing line: a lap counts if it was off
  track for at most 1 s. Cars are placed on the outline by `CarIdxLapDistPct`, which follows the
  driven distance (checked on the .ibt). The outline is a plain rotation of the GPS track (not a
  mirror: draw it with y flipped). `YawNorth` is a compass heading: `YawNorth + Yaw` stays the same
  all lap, so the agent turns the outline to x east, y north (on the .ibt: 0.0 deg off the GPS).
  That constant is `WeekendInfo.TrackNorthOffset` (VIR: 4.27 rad = −115.3°, as measured), the
  fallback when `YawNorth` is missing.
- iRacing's track maps are public files (no login): `https://members-assets.iracing.com/public/
  track-maps/tracks_<venue>/<TrackID>-<path, spaces and _ as ->/<layer>.svg`, layers background,
  inactive (other layouts), active (the layout: one filled white ribbon, no centre line), pitroad,
  start-finish, turns; viewBox 0 0 1920 1080; a missing file answers 403. CORS: any origin
  (`access-control-allow-origin: *` when the request has an Origin). The venue is the path's
  first word(s) joined by `_` (`tracks_daytona_2011`), except 9 Nürburgring layouts
  (`board.ART_VENUES`); that fits all 313 maps in a 2022 list. Not north-up (VIR is turned 274°).
  Make logos: `https://images-static.iracing.com/img/logos/partners/<make>-logo.png` (Porsche's is
  2 MB). The data API (`car/assets`, `track/assets`) needs OAuth: the legacy login was retired
  2025-12-09 and new OAuth clients are paused, so the app uses only the public files.
- No other car's speed live: lap progress x track length over 1 s gives the top speed within
  ~2 km/h (.ibt: 239.1 vs 239.8 km/h); shorter windows spike. `CarIdxF2Time`: race time behind the
  leader.
- The pit menu: `PitSvFuel` ("Pit service fuel add amount", l) and `PitSvFlags` (fuel ticked =
  0x10), private (driving PC). In a real .ibt iRacing set it back to 100 L, everything ticked, as
  the car left the pit lane. In a team race the crew chief (a spotter who clicked *Become Crew
  Chief*) sets it; that it shows on the driver's PC is **not yet verified** (not checked in the
  Monza race either: every stop recorded 100 L, iRacing's default).
- A driver swap (Monza race 2026-12-19, both PCs' agents): ~20 s into the stop the car leaves the
  outgoing driver's world (`CarIdxTrackSurface` -1, not on pit road, no lap position) and is back
  on pit road, in its stall, on the incoming driver's PC 0.8 s later. Stall time is fuel + ~21 s of
  other work, one after the other (58.3 s = 37 s for 92.7 L + 21 s).
- Weather (in our own .ibt and the live test file): `TrackWetness` (irsdk_TrackWetness: 0 unknown,
  1 dry .. 7 extremely wet), `Precipitation` (0..1 at the start/finish line), `WeatherDeclaredWet`
  (rain tyres allowed), `CarIdxTireCompound` (public; GT3 at Monza: 0 slicks, 1 wets),
  `PlayerTireCompound`. In the wet race the field burned ~0.88x its dry fuel data (0.83–0.97), our
  car 0.93.
- `SessionFlags` black = 0x010000 (bitfields are unsigned in pyirsdk); `CarIdxSessionFlags` exists
  live (the ibt library's live test file, not our .ibt). Whether it shows *other* cars' black
  flags is **not yet verified**.
- Incidents (2026-12-24): `WeekendInfo.WeekendOptions.IncidentLimit` is the count that removes a driver
  from the session (iRacing's 2016 S3 release notes; "unlimited" in every file we have) and
  `WeekendInfo.TeamRacing` is 1 in a team event (our VIR practice .ibt). `IncidentWarningInitialLimit`
  and `IncidentWarningSubsequentLimit` (a hosted session's "penalty at x, then every y") come from other
  tools' notes, not from our files: that they exist, what a warning costs and whether a team race
  counts the team's or the driver's incidents is **not yet verified**. `DriverInfo.Drivers[]` has
  `TeamIncidentCount` and `CurDriverIncidentCount` per car (the ibt library's test files); whether a
  crew PC sees them for our car live is **not yet verified** (the driving PC's
  `PlayerCarTeamIncidentCount` counts too, the higher wins).
- Setup files (`.sto`; three looked at, 2027-01-01): four u32 (version 3, the size of what follows, the length of the values, of the
  notes), the values (encrypted), the garage's notes (UTF-16), 40 bytes, a VRS file 24 more; 18 KB. In `Documents\iRacing\setups\<car path>`;
  one that was just put there shows once the garage is closed and opened again (iRacing's support pages).
- .ibt files (Alt+L in the car; `Documents\iRacing\telemetry`): a 144-byte header (variable headers
  at 28, the session YAML at 20/16, records at 52, record length 36; the record count at 140 in the
  disk header from 112, 0 or too many when iRacing didn't close the file; the date at 112 is when the *file* began (13 files' names
  say so), while `SessionTime` counts from the session's start: laps go in order by both, not by their sum), 144 bytes per variable
  (type, offset, count, name at 16), then one record per 1/60 s (~1 KB: ~230 MB per hour). On
  VIR's: `LapDist` = `LapDistPct` x the track length exactly; Throttle/Brake 0..1 (unit says %);
  `Lat`/`Lon` doubles (only in .ibt); `LapLastLapTime` updates ~1.6 s after the line and agrees with
  the crossing interpolated from `LapDistPct` (123.16 s both). The YAML's `DriverInfo.DriverUserID`
  is the PC's driver (the one in the car while it records). gzip -1 takes a file to about a third
  (34 % on VIR's, 190 MB/s on a Mac). iRacing starts a file when you get in the car and closes it (writes
  the record count) when you leave it, with the sim still running (2026-12-23, Offline Testing at Watkins
  Glen: the agent had the laps on the hub ~1 min after the last lap; the 15-min fallback wasn't needed).
  The live variables `IsDiskLoggingEnabled`/`IsDiskLoggingActive` aren't in the .ibt files; `IsDiskLoggingEnabled`
  exists live and goes false when Alt+L turns recording off in the car (2026-12-23: the agent said so).

## Design decisions

- Pit stops come from explicit `pit` in/out events sent by every agent, not from snapshot
  transitions (snapshots get dropped when the hub is slow or down, which lost stops over HTTP).
  The hub merges reports of the same moment (within 20 s): fuel in from the outgoing driver's
  PC, fuel out from the incoming one, stall time summed per agent.
  Only while racing (`SessionState` 4). A car that appears in its stall (from the garage, a reset;
  `CarIdxTrackSurface` -1 before, or 1 at once) didn't drive in: outside a race that's no stop, in a
  race a tow is one (repairs). A visit ends when the car leaves pit road or the world (the
  garage: no fuel reading, the sim reads 0 there); an agent started mid-stop sends that stop's end
  (in a race). Seen at Monza 2026-12-18: a join from the garage and a reset into the stall followed
  by the garage were stops of 12 s and 282 s with 0.0 L out.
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
- Dashboard follows the newest session that hasn't ended unless one is picked (the one it
  followed stays, as a review, when it ends); lists sessions active in the last 12 h, without
  the ones that ended without a lap. Opened with nothing running, it shows that list ("Waiting
  for agents"), never an old session on its own. Older sessions (decided 2026-12-17): only through
  the Sessions page, which lists every one on the hub; opened from there, a session is a review
  with a banner on each tab, and *Back to now* returns to following the newest.
- Stale data (`TeamCar.freshness`): a session is `live` (a snapshot from some agent < 10 s old),
  `frozen` (none since, but it may still be running: the dashboard keeps the last values, greyed
  out, with their time; no red BOX tile, no caution) or `ended` (after the flag once the agents
  stop, or in the cool-down; in a race, the race clock (`finish_in_s`) + 10 min after the last
  snapshot; else 15 min quiet): a review layout without the live tiles. Ages come from the hub
  (arrival times, so PC clocks don't matter) and the page adds the time since the hub last
  answered, so a dead connection can't look live. The race context is saved once per lap and on
  every session state change (`race` records), so a hub restarted mid-race keeps the clock.
- Charts: text always in text colours (never series colours), driver colours `--d1..--d4` in
  fixed order, dot charts, one y-axis, legend for ≥ 2 series, dark only. A chart in a
  full-width card gets `max-width` = its viewBox width, else its text scales up.
- Users and teams (decided 2026-12-17/18; the shared team key in `?key=` was cumbersome and the
  hub is to be multi-tenant): a user logs in with a name and password (own accounts first, social
  logins maybe later) and can be in several teams as owner or member; the hub's admin adds teams.
  Private first (the tailnet decides who reaches the hub), maybe public later: then login limits
  per IP, quotas per team and a proper web server in front. Agents are unchanged: `--key` is an
  agent key, a member's own or a team-wide one; the hub's `--key` stays team 1's, so the agents of
  before keep working (the agent's code and its version hash didn't change). Team 1's data stays
  where it was (an older hub finds it after a rollback). No email needed: invites and password
  resets are links an owner sends in the team chat (the hub reaches nothing outside); for nobody
  left to make one, `hub.py --reset-link`. Logins are server-side (a random token, hashed), so a
  new password ends the others; cookie 400 days, HttpOnly, SameSite=Strict, `Secure` when
  `X-Forwarded-Proto` is https. A form with a user name, so browsers offer to save the password.
  An owner can reset only a member whose every team they own, never the admin's: else the owner
  of one team could take over an account that reaches further.
- Notifications (decided 2026-12-18; the user: email and web push first, a Gmail app password, live
  before the race on 2026-12-19 if ready): the hub looks at its own state every 2 s rather than
  hooking into `push`: a quiet PC and a session's end are about time passing, and the state is
  what the dashboard shows anyway. Each event has a fixed key, kept once sent (`notified.json`), so
  a restarted hub repeats nothing; what was already over when the hub first looked sends nothing
  (the first deploy, a restart after the flag). Each subscriber picks events × channels per team.
  Push messages carry no more than a title, a line and a tab; the email has the report and a link
  to the dashboard at the address the subscriber's browser uses (the hub has two: the house
  network's and the tailnet's). The VAPID `sub` is the repo's URL, so push services never get
  anyone's email address. The hub reaches only the mail server and the push services the
  homelab's network policy names (`toFQDNs`); `push_endpoint_ok` refuses any other, which also
  keeps a subscription from making the hub call into the cluster. Checked: the encryption gives
  RFC 8291's example byte for byte and Mozilla's `http_ece` decrypts it; PyJWT verifies the token;
  a real Chrome (headed: headless Chrome refuses push registration) subscribed through FCM and
  showed the hub's test push. Email is checked only against a stand-in server until the
  homelab has the Gmail account.
- Agent version check (2026-12-16): a hash of the agent's code rather than a version number, so
  nothing has to be bumped by hand; it differs too when the hub is pinned to an older commit
  than a teammate pulled (deploy every change), or when someone edited a file locally.
- Tables on a phone (decided 2026-12-16): no sideways scrolling down to 360 px. The menu is a bar
  at the bottom there. What describes a
  row (car model, notes, stop type, a setting's help) goes in grey under its name at every width;
  columns get `.np` (hidden ≤ 560 px) or `.nm` (hidden ≤ 1110 px, the menu takes 212), `.po` shows only on a phone
  (e.g. the window under the next stop); names wrap, a class dot stays beside its name
  (`carLabel`). Wide report charts are drawn at the screen's width (`chartW`) so their text
  isn't scaled down, and redrawn when that changes.
- Opponents' predictor in the agents, not the hub (decided 2026-12-16): fuel added = stall time
  × fill rate, and stall times need local 10 Hz frames; snapshots over HTTP get dropped (the
  pit-event lesson above). Every agent runs a full `Tracker`; the hub keeps every agent's events
  and shows one: the primary is sticky while its `field` is < 10 s old, otherwise the hub picks
  a source that saw the green flag (`joined_late` false), then the longest log. Report and own-car
  check are computed on the hub from the primary's events; the own-car check uses the hub's
  team laps (`fuel_end` from whichever PC drove), so it covers every driver.
- Fuel data lives on the hub (`fuel_config.json`: defaults, tanks per car model, fuel/lap per
  track per model), edited in the Fuel data page, fetched by the agents. A change during the race
  goes through `Tracker.update_config` (event `config_change`); a car that gets data after the
  green flag assumes a full tank at the start (`_assume_start_fuel`), unless the tracker joined late.
- `cars` messages (untracked sessions) are kept in memory only and never create a field session:
  the Fuel data page uses whichever is newer, the line-up or the predicted session's `meta` event
  (only if active in the last 12 h: an old race is no current session).
- Fuel data keys = the paths the sim reports (`ferrari296gt3`, `spa 2024 up`; decided
  2026-12-16): iRacing's display names differ between its list and the sim ("Huracán" vs
  "Huracan" in a real .ibt) and the list has typos ("24 Heures du Man"), paths are identical
  (checked against real .ibt files). `FuelConfig.canonical` turns names into paths on load and
  save (files from before, `--import-fuel`); names iRacing's list doesn't know stay as given and
  are matched by name. `resolve` lists each car under its path and iRacing's name, so pitcore's
  unchanged lookup (CarScreenName, CarPath, short name) finds it; the track by the agent's
  `path`, else by name without accents or case (agents from before the catalog send no path).
- A car is shown under the name the sim reported last, not iRacing's list's: the list lags behind
  (seen at Monza 2026-12-16: list "BMW M4 GT3", sim "BMW M4 GT3 EVO", same path; the Lamborghini
  Temerario GT3 is newer than the list). The hub's `Catalog.learn` adds the agents' names, so
  such a name is turned into the path too (a key saved before an agent reported it moves then).
  The list's name and older ones stay searchable; a car the list lacks gets its class mates' group.
- Fuel data page (redesigned 2026-12-16; a car × track grid with typed names was rejected):
  two searchable picklists (track grouped by venue, car grouped by `make_catalog.GROUPS`; the
  latest session's first) from the catalog + `FieldStore.known()` (tracks and cars seen in
  sessions, with paths from agents since the catalog), the VRS fuel per lap, Add. Every change is
  one PUT on top of the version it was made on; a 409 reloads and applies it again (up to 3x).
  Polls don't redraw while an input has focus.
- No HTML files: Field and Report are JSON drawn by the dashboard, refreshing during the race.
- Trackmap page (decided 2026-12-17): every car's laps are explicit reliable `olap` events from every
  agent, merged per car and lap on the hub (the one that saw the whole lap wins its flags), not
  derived from the 1 Hz board: snapshots get dropped (the pit-event lesson). Averages use green
  laps as the team's (no pit lane, caution or lap 1, <= 1.07x a quick lap); a pit stop = laps in
  the stall in a row. The outline is drawn by the agent from its own driver's laps, so it needs no
  .ibt or iRacing account; the hub keeps a north-up one, else the one that closed best. The map
  is drawn north-up (as track maps are) even when that leaves it short on a phone; an outline
  without north is turned to fill the card.
- iRacing's map on the Trackmap page (2026-12-17): the browser loads the layers from iRacing's CDN
  (CORS `*`, so a canvas can read them; drawn from blob URLs), not the hub: on the cluster the hub
  reaches nothing (the homelab's network policy: DNS only), and it needs no change for this. The
  hub only says which folders to try (`art_folders`; the rule is tested in Python). The page sends
  no referrer (`<meta name="referrer">`), so iRacing doesn't see the hub's address. The dashboard
  fits our outline (metres) onto the active layer's ribbon: a depth map
  (distance to the ribbon's edge), then per ½° the scale and shift that put the outline's box on
  the ribbon's, the best 3 refined (turn, scale, shift) for the deepest mean. Refused unless
  >= 97 % of points are on the track (inside the ribbon or within half its width of it) and the
  mean depth >= a quarter of the ribbon's width; then the outline is drawn alone. On VIR's .ibt
  outline: every point inside, 3.3 of ~4 px deep, 20 ms. Monza (2026-12-17, the agent's outline from
  a practice) was refused while it had to be 97 % inside: 91 % were, because the racing line runs
  along the kerbs (up to 2.7 px out of an 8 px ribbon) and iRacing's ribbon has a gap where the old
  oval's bridge crosses it; on the track 99 %. A wrong track or a mirrored outline: at most 32 %.
  The layers become one picture in the page's colours (white layers tinted, pit road and
  start/finish their own); the cars move on top. Without internet in the browser it tries again
  after a minute. Logos come straight from iRacing's image server, loaded on the side and shown
  once whole (some are MB-sized). iRacing's SVGs have only a viewBox: the page writes its width and height
  into each before drawing, else Firefox draws them wrong into the canvas and the fit fails. Checked in
  Chrome, WebKit and Firefox.
- Compare laps (decided 2026-12-17): the user wanted to compare their laps with a teammate's from
  .ibt files, uploaded by hand for now (the agent does since 2026-12-23, below). The page reads the file (an hour is
  ~230 MB, over the hub's limit and slow over Tailscale; 250 MB reads in 0.5 s) and sends only
  complete laps on a 2 m grid (~150 KB each); the raw file stays on the PC. The comparison is
  computed on the hub (`laps.compare`, tested) and only drawn in the page. Under the Driver stats page as
  a switch, not an 8th tab (no room on a phone). Along-the-lap charts are lines (continuous signals),
  not dots. Laps off the track (> 0.5 s) or with an incident aren't ticked for upload by default.
- Offline sessions and sectors (decided 2026-12-23, after Offline Testing at Watkins Glen on 21, 22 and
  23 Dec by two drivers became one session `0_0_0`: laps overwritten by number, the 23rd's snapshots refused
  as older than the 22nd's session time): the agent gives a session without a subsession ID one of its own,
  from the wall-clock second the session started (negative, so it can't be iRacing's); the hub's keys and
  files stay `<sub>_<session>_<car>`. The mixed file was split by hand (one-off; lost: the stops, and the
  22nd's and 23rd's per-lap top speed). For practice the user wanted sectors, speed and lap times compared:
  sector times come from every agent's 10 Hz lap progress (no .ibt needed, every car), speeds per sector only
  from the driving PC; compared per track and car over every session on the hub (practice is usually each
  driver's own offline session), in the Driver stats page, not per session. Then (same day) the user wanted the
  practice sessions rolled up per track to compare more easily: one row per track in Sessions, and a Practice
  choice in Drivers (every non-race session, all dates together). Wet and dry laps were not told
  apart then; since 2026-12-30 they are (*Wet laps*, below).
- Wet laps (decided 2026-12-30; the user picked open circles from four marks, over a light blue ring, a white
  one and a shaded background, and "can't you just read the tyre compound?"): a wet lap is one on rain tyres
  (`teamcore.wet_lap`: declared wet and compound ≥ 1, as the stint plan's numbers), an open circle in its driver's
  colour on the Car page's lap charts and in Driver stats (`lapMark`), where dry and wet have their own best,
  average, gaps, sectors and per-race rows. A lap on slicks in a session declared wet is a dry one, and
  `untimed` when it's over 7 % slower than a quick dry lap (one such lap made a dry average 1 s slower); the
  stint plan leaves those out too. Laps from before 2026-12-20 don't say and count as dry: in the Monza race of
  19 Dec only the field log has our tyres (wets until the stop on lap 60, slicks after it).
- Telemetry files to S3 (decided 2026-12-23; the user: upload our .ibt files to the OVH bucket, compare right
  away, never in the way of the telemetry; a thread or another program): the agent does it, in a thread of
  its own with its own connections, the heavy work (laps, gzip, sha256) in a child process at below-normal
  priority (a pure-Python cut in the agent's process would take the GIL from its 10 Hz loop, and a lap's
  sectors drop on a frame gap > 0.5 s). Nothing while this PC's driver is in the car or a race session runs
  (the user chose: wait for the flag), and at most 2 MB/s. The laps go to the hub first (Compare works
  within a minute of leaving the car, also without a bucket), then the file. The agent cuts them, not the
  hub from S3: no way out for the hub, no 256 Mi pod reading 700 MB files. The hub holds the bucket's key
  and signs links (SigV4, local): no S3 key on the teammates' PCs, and the hub needs no egress. The bucket
  is one of its own (its name in the homelab's `lab.yaml`; files under `teamdash/`), with an S3 user without a role whose policy reaches
  only it. First the user chose a folder `teamdash/` in the backups' bucket: OVH's policy on
  that folder denied everything (also the folder), and the role that replaced it reached the whole bucket
  (read, write, delete the backups); so a bucket of its own (2026-12-23), and the homelab's render refuses
  the backups' bucket and key for it. Only files recorded after the agent's first
  start (`--ibt-since` for older). Clean laps only to the hub (as the page ticks them); the whole file is in
  the bucket, so the hub may prune old laps that aren't anyone's best when it's full.
- Where we come out of a stop, and incidents against the limit (decided 2026-12-24; the user picked
  these two from a list of ideas): the rejoin is computed on the hub from the board (`board.rejoin`,
  tested against the simulator), not in the page. "Now" is as if the stop's time were lost this moment
  (the ghost: the common pit-exit prediction), not projected to the pit entry; the box lap is projected
  at each car's last-5 pace. The others' own stops aren't foreseen (the Rivals table has them). A stop's
  cost moves with its fuel: at Monza the fuel went in and then ~21 s of other work, one after the other,
  so a short last fill costs less (the simulator's team car stops the same way since). The fill rate is
  learned from the driving PC's fuel in the stall (2 Hz snapshots), not taken from the fuel data. Each
  stop keeps the prediction as the car came in (`rejoin`, as `advice`), to check it afterwards.
  Incidents: the limits are in the session info, so the agent changed (teammates pull); the count is
  the team's, the highest any PC read; notified only in a race and not to the driver: each new count,
  one contact (4x) from a penalty or the limit, a step reached.
- Fuel saving (decided 2026-12-24, with the rejoin): the plan says what fuel per lap from now drops a
  stop, not a lap time: how much lifting costs is the driver's and the car's, so the tile gives the
  break-even (`pays_s`) instead of a verdict. Only dropping a stop counts: a litre less at the stop is
  0.4 s, which no lift pays for.
- How the advice held up (decided 2026-12-24; the user picked it to make the next race a test of what
  isn't verified): each stop already kept what the dashboard said as the car came in; now the hub also
  records where the car came out (the board 5 s after the pit exit, the same `board.rejoin` with no
  loss, so prediction and outcome are measured alike) and puts them side by side after the race, on the
  Car page and in the session report. Facts, not grades: coming in early is the team's choice. On the
  Monza race's file it showed the last stop got 10.1 L over the advice (the menu left at 100 L), so the
  car finished with ~6 laps of fuel instead of 1.
- Coach (decided 2026-12-28; the user wanted an analysis tool with AI in our own app, not GO Fast or
  Track Titan, and pro laps from the VRS datapacks they download): typical laps rather than two laps, since
  one lap shows what went right once. The hub calculates, Claude writes: numbers from a model can't be
  trusted, so it only gets ours and every number in its text is checked against them. A button, not
  automatic: it costs money and sends driving numbers outside. Reports and lap files are their user's
  alone. No fuel correction: its effect isn't measured, so the page says both fuel loads (from the
  team's laps on the hub, `Hub.lap_fuel`). Not built yet: ghost replay on the map, the track's own corner names,
  follow-up questions (a live overlay: *Practice overlay*).
- Pit menu check (2026-12-16): the app only reads the pit menu, never sets it (the crew chief
  does). Setting it from the agent was planned for after the first live race and dropped by the user on 2026-12-29: don't propose it again. `plan()["pit_menu"]` compares
  it with the next stop: *low* under the advice − 1 L, *high* over it + one lap of fuel (≥ 3 L,
  not when the stop fills the tank), *off* fuel not ticked. Without a planned stop (practice, no
  stop needed) it's the reading alone (`check` None) in a *Pit menu* tile, so a practice session
  can show that the crew chief's setting reaches the driver's PC. Every stop keeps what the
  dashboard advised as the car came in (`advice`) and the menu (`pit_menu`), to check the advice
  afterwards.
- Rain and the Monza race (decided 2026-12-19, from the first live race, wet all race; analysis in
  `notes/2026-12-19-monza-rain-race.md`, on the owner's PC only: `notes/` is ignored, the repo is public): the team car's plan held up, the opponents' predictions
  were 2.7 laps off (bias −1.4). The field's fuel per lap on wets comes from our own car: our wet laps
  ÷ our dry laps this session (else ÷ our fuel data), sent with the fuel data; re-scored on the race's
  logs the bias went from −1.4 to about +0.2, but per-car spread (±8 %) stays, so the Rival stops page says
  to expect a lap or two. Learning a car's fuel per lap upwards only on hard evidence (early stops for
  tyres or swaps were read as empty), down as before. Green laps (team car) and pitcore's lap time
  against the last 8 laps, so rain or a drying track re-bases within a few laps. A penalty is its own
  kind of stop: no stint, no pit loss, no learning. A swap's blink out of the world doesn't end the
  stop. The Trackmap page draws the dots a moment in the past between real positions, and takes the board
  from one agent at a time.
- Redesign (decided 2026-12-29; the user: the navigation wasn't clear and the page was ugly with nothing
  running): a menu with every page in three groups (Race, Improve, Team) instead of seven equal tabs with
  Coach and Compare laps hidden under Drivers and the account under Sessions. Addresses unchanged:
  notifications and bookmarks use them (`tests/test_hub.py` checks every link has its page). The team's
  colours, black and orange (`--accent` #f73b00, the user's own pick on 2026-12-31; before it #d9631e, as #ff6a00
  was too bright), only for the menu,
  buttons and the small bar beside a panel's label (its whole edge until 2027-01-01, *Soft shapes*). Drivers and laps
  (`--d1..--d4`): blue, the accent's orange, cream, sand (since 2026-12-31: the user wanted the one orange here too; the sand
  came with it, as rust was too close to it, for red-blind eyes the same; before: a lighter orange and rust) (the user: no pink; a set without blue was
  tagged as v0.4.0 but never released or deployed: the user wanted the blue in the graphs and on the map back);
  every pair is far enough apart in the dataviz validator, also colour-blind. Warnings are yellow and always in words, red is only
  BOX and problems. Dark only: one look to keep right. Font (same day): Inter for the whole
  page; Barlow Condensed for headings and figures looked off to the user, who picked Inter from four on real pages.
- Soft shapes (decided 2027-01-01; the user: the buttons and rectangles are "a hard shape"; picked *Soft* from five on the real pages, over no
  outlines with pill buttons, panels with two of their corners round, slanted buttons, and no boxes at all). Corners come from three sizes in
  `:root`: `--r` (12 px: cards and bars), `--r2` (8: what you press or fill in), `--r3` (5: labels); only dots, thin bars and the switch have their
  own. The straight orange edges became short bars with round ends (beside a panel's label, under the team's name, above the phone's menu item),
  a picked button is tinted orange instead of ringed. A coloured table row has round ends (`tr:is(.sel,.miss,.next,.bad)`), and a label in a table goes to
  the next line as a whole (`:where(td) .tag`): before, its box fell apart over two lines. Nothing moved: a panel's side padding stays 15 px, as with
  18 the map on Driver stats dropped below its table.

- Smooth updates (2026-12-29; the user asked about websockets or htmx, and picked this first, on the Car page): `draw(root,
  html, animate)` changes the page into its new HTML and touches only what differs (`morphKids`: `data-key`
  elements by key, the rest by the longest common order of kinds). `numEl` (`data-n`) glides to its new value in 0.9 s,
  `clockEl` (`data-t`) runs on by itself and is steered to the hub's (`setClock`), `lit` (`data-f`) lights up
  when its value changes (green: a position gained); new rows and dots fade in, moved rows slide. No animation with
  "reduce motion", after a pause of 5 s or while greyed out. The Trackmap's leaderboard, header and legend the same way since later that day
  (`data-soft`: faint for cars that aren't next to us, `data-loud`: a new fastest lap; a dot pulses green on the map when its car
  gained a place, not on lap 1, at most every 10 s). Rival stops too (2026-12-30), *Now* and *How accurate*: a car's next stop
  lights up when it pits, leaves or its predicted lap changes (`nextStopEl`, also in the Car page's rivals), a new stop's row
  fades in (`stopKeys`), the report keeps its place on the page. The other pages still replace their HTML. No htmx (the hub
  sends data, the page draws) and no websockets (stdlib hub, nothing to send up); maybe Server-Sent Events later.
- Stint plan (decided 2026-12-29; the user dropped automatic pit fuel and picked this): step 1 is the plan
  before the race, on the hub only (no agent change). Every number is automatic until someone types one,
  so practice laps after the plan was made still improve it. No tyre wear, forecasts or choices by itself:
  no reliable data. iRacing's rule for the least a driver must drive isn't checked: the limit is the user's.
  Step 2 (built 2026-12-29, right after; the user: "make sure you can toggle it"): the plan follows the live race when its switch
  *Follow in the race* is on (off by default; also on the Car page), the Car page says who's next and when
  (`stintCard`), and the next driver gets a message ~15 minutes before (`next_driver`, only to them, opt-in as
  every event; told again if the plan changes, `Detector._next_driver`, `@next` in `notified.json`). The Car
  page's box lap wins over the plan. While the race runs the plan page leaves its laps out, so the plan
  stays as it was made. Not seen in a real race yet.

- Season schedule (decided 2026-12-31; the user wanted the GT Endurance Series' schedule in the app, to pick the next
  race and plan from): from the PDF iRacing publishes at a fixed address and renews each Tuesday 00:00 UTC, not the data
  API: that needs an OAuth client and iRacing has paused giving those out (401 without; checked 2026-12-31). The series'
  page on iracing.com has only the start times, no tracks; other sites' lists agree with the PDF but aren't the source.
  The hub fetches it itself, so it's there without anyone opening the page (first built with the browser fetching and posting
  it, for the network policy; the user: the hub may reach iRacing): the homelab's policy has to name
  `members-assets.iracing.com`. Everything about the PDF is in `season.read`, so the API can take its place. The times in it are when the session
  opens: a plan starts at the green flag, some minutes later. A track newer than iRacing's list (Paul Ricard, St.
  Petersburg; the support page was last changed 2025-12-09) is only a name in a plan until someone drives there:
  `Catalog.learn` then knows its path, and `Hub._plan_same` also compares the names. On Home since the same day (the
  user: "i want on the home screen our coming race!"). Which one (v0.6.1 had the next on the calendar; the user: "the next race
  must be the race we created a plan for"): the first planned one, also when the season has one before it, which the team then
  isn't driving; without a plan the season's next, called *Next in the season*. The Stint plan page's top card goes by the same rule.

- Setups (decided 2027-01-01; the user: iRacing has so many setup options that it's hard to know what to adjust; "make sure this is noted as
  experimental, make a separate setup menu"): the tag and the warning stay until the user says so, and nothing of it shows on other pages or in
  notifications. The whole team sees every setup, also a bought one (the user's choice; lap files stay private). The app can't write a setup: `.sto` files
  look encrypted. It was to be three steps, each a page: Setups, Handling (how the car behaves per corner) and Try a change (one suggestion, its test
  laps, the verdict). Handling was live for a few hours (v0.7.0, v0.7.1); then the user: "I think we should remove the handling, but focus on showing the
  setup parameters". So the page went, with `/api/handling` and the driving data the agents sent only for it, and step 3, which needed its numbers: ask
  before bringing either back (the code is in 546ac04; understeer per corner on one setup varied 5-10 % in some fast corners and often 30-50 %
  on slow exits). Setups became a sheet instead of a list of 40 options: laid out like the garage, so you can hold them next to each other, front beside
  rear, as left and right are nearly always the same; every car's own options, in iRacing's order and names, so there's no list per car to keep
  (tried on a Porsche 992 GT3 R, a Mercedes-AMG GT3 and a W13).

- Setup files (decided 2027-01-01; the user: "We also want to be able to share setup files. So we can upload and download"): iRacing only loads its
  own `.sto` files, and the telemetry only gives the values to read. They're on the hub, not in the bucket (18 KB each, and then it works without one).
  The values in one are encrypted and we leave them so: what's in a file shows once somebody drove it, found by the file's name, which iRacing
  writes into the telemetry. It's only a name, so a lap counts for a file only in its car, on its track, and when the setup wasn't changed since
  it was saved. A page of its own: Setups is about laps, this one about files, also ones nobody drove yet. A bought setup: the hub can't tell, so
  the page asks to check with its seller. Not built, and not asked for: the agent putting shared files into iRacing's folder by itself.

- Demo in the browser (decided 2027-01-01; the user wanted to share the app on Reddit for feedback, "but is very hard to run, it requires technical
  knowledge"): a link that shows the app at work, not an easier installation first: who likes it can still install it, and what people say decides what's
  next. A recorded race instead of a hub on the internet: nobody can send it anything, there's nothing to keep running or to secure, and a busy
  thread can't take it down. Recorded from the real hub at every commit on main, so it can't fall behind, and `dashboard.html` knows nothing of it.
  Always on a real track's shape (VIR), never the simulator's made-up Misano (the user finds it strange looking). Nothing from iRacing's servers,
  so a crowd on our page doesn't land on theirs.

- Practice overlay (2027-01-01; the user: "an overlay which points out what you should do and see the telemetry comparison"; on a screen, no VR;
  "beeps are useful"). A trial: tagged so, and nothing of it starts unless asked (`-Overlay`). A program of
  its own that the agent's starter starts along (the user asked why): a hang, or drawing 60 times a second, must never touch the race's data, and
  agent.py stays as it is, so no agent turns into an *old agent* a week before a race. One thing at a time: three corners, one change each, words only
  on the straights, beeps at the point. It measures with the Coach's code, so it can't say something else than the page. tkinter, as it comes with
  uv's Python: nothing to install. Nothing in the wet: the laps to compare with are dry ones.
  Step 2, the same weekend (the user: "build the integration with the hub so we can pick a lap there"): *Show this in the car* on the Coach page. A
  button, as looking at another comparison shouldn't change what's in the car. What can be picked is what's in *Compare with*, so the page shows
  beforehand what the overlay will work on; a teammate stays picked when you get faster than they are. Kept per track and car: a choice for
  Watkins Glen says nothing about VIR. The hub works out what the overlay gets, for the page too (`for_overlay`), so they can't differ. Whose choice:
  the key's owner, with the team's key whoever drives under that name; a lap file only with its owner's key (personal use only, *Coach*). The
  overlay asks, every 10 s in the pits; what it works on never changes while you drive.

## Conventions

- Python ≥ 3.12 (`requires-python`; raised from 3.10 on 2026-12-24, so no separate run on the oldest
  Python: the local `.venv` is 3.12, the image 3.13, CI 3.14). `hub.py`,
  `accounts.py`, `teamcore.py`, `fieldstore.py`, `fieldreport.py` and `pitcore.py` stay stdlib-only (pitcore
  imports PyYAML only in `Config.load`); the agent needs only `pyirsdk`. The hub's two
  dependencies (`cryptography`, web push; `anthropic`, Coach advice) are in the image and the `hub`
  dependency group; `notify.py` and `advisor.py` import them only where they need them, so a hub
  without them runs without web push or written advice (and those tests skip, `uv run --group hub`
  runs them). A new hub module goes into the Dockerfile's COPY, a file
  it serves into `static/` (`tests/test_hub.py` `ImageFiles` checks both).
- `pitcore.py` stays as close to pitpredict's as possible, so fixes can be carried both ways;
  `tests/test_field.py` checks that the hub stores exactly what a plain pitcore loop logs.
- Keep the simulator deterministic; tests assert against its truth (`race.truth_laps`,
  `race.truth_stops`).
- Plain-language UI text for drivers; laps are "lap N" = the lap being driven (progress 23.97 → lap 24).

## Open items

- Practice overlay (2027-01-02, a trial): it hasn't run with iRacing yet. Check the window over iRacing (borderless), that a click on it leaves the
  keyboard with iRacing, the beeps in a headset and whether they come at the right moment (`SOON_S`), Active Reset, a driver swap in a team
  practice, and its results against the Coach page afterwards. Choose a lap on the page and see it get there (the card says so). After some
  sessions `overlay-log.jsonl` says whether it helps, and with `hole` lines that the PC couldn't keep up. Once the hub has `overlay` in its answer, `overlay.Hub.plan` can do without its lines for a hub from
  before (`ask("self")`, and its test).
- Demo (2027-01-01): once it's online, look at it on a phone, and at how a link to it shows on Reddit (`preview.png`, the `og:` tags).
- Setups (2027-01-01): check on a practice run that the values on the page are the garage's, and on two files with other fuel loads that the
  Porsche's `RideHeight` stays the same (it has no spring perches, so it counts as an option: else one setup becomes two). No lap on the hub had
  a setup that day: each agent sends them after its next start.
- Setup files (2027-01-01): on a PC, load a downloaded file in iRacing, and see that the laps driven on it show at the file. The folder per car is the
  path in iRacing's own list (two of its support pages' examples agree).
- Season schedule (2026-12-31): check after a race that the green flag is measured (the *New plan* form says so), and at
  the change of season (March 2027) that the new PDF still reads.
- Coach (2026-12-29): needs an Anthropic API key (Secret `teamdash-ai`) and `api.anthropic.com:443` in the
  homelab's network policy for the written advice, and a first real report to judge the prompt by. The
  first lap file from a VRS datapack (Watkins Glen, 2027-01-01) was refused; since v0.8.6 it's read.
- Telemetry files (2026-12-23): the hub has its bucket since 2026-12-23 (a bucket of its own, Secret
  `teamdash-s3`; checked: its user reads and writes there, and is refused listing, reading and writing in
  the backups' bucket; links the pod signs work from outside). The first real file came from the owner's PC on
  2026-12-23 (Offline Testing, Watkins Glen: 2 clean laps on the hub, the file in the bucket, 1 min after
  the last lap; a lap with incidents stayed off the hub). Recording turned off with Alt+L: the agent said
  so. Still to check on a PC: the child at below normal (it runs < 1 s on a short file: look on a race's file).
- First live race 2026-12-19 (Monza, wet): the driving PC was found on both PCs, the box advice and
  the finish lap held up; a swap was split in two stops (fixed and deployed 2026-12-20, ae6d7eb). Still to
  verify: the rain fixes in a live session, `CarIdxSessionFlags` for other cars' penalties, the crew
  chief's pit menu on the driver's PC.
- Rejoin, incidents and fuel saving (deployed 2026-12-24, 5f5e6ac; v0.2.0): in the next live race check the session info's
  limits (are `IncidentWarning*` there, which values), the incident count on a crew PC (`team_inc`),
  what a warning costs, and each stop's `rejoin` against where we came out.
- pitpredict's own copy of the model is still its first commit (2026-11-21): bring it up to
  `pitcore.py` here (a drop-in runs, but on pitpredict's fake race it scores 26 predictions instead
  of 345: check why before changing its defaults).
- Deployed on the home-lab cluster since 2026-12-15 (Flux applies this repo's kustomization at
  a commit pinned in the homelab repo, with this repo's image of that commit since 2026-12-18; the
  hub may reach the mail server and the push services).
- Users and teams deployed 2026-12-18 (0a2375d); notifications next to it. Email waits for the
  Gmail app password in the homelab's secrets folder (`teamdash-mail-user`, `-password`). Later:
  social logins; public (login limits per IP, quotas per team); linking iRacing drivers to users
  by `DriverUserID` instead of the name typed on the account page.
- Related tools that live outside this repo: pitpredict (standalone, for solo races; its model
  is `pitcore.py` here) and brakecoach (brake-point coach from `.olap`/`.blap` reference laps).
