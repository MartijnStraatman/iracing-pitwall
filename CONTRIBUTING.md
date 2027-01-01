# Working on teamdash

Welcome! You don't need iRacing or a Windows PC for most of this: a simulated race runs the real app.
You need [git](https://git-scm.com), [uv](https://docs.astral.sh/uv/) (it brings Python) and a GitHub account.

## Start

1. Press **Fork** on GitHub, then get your fork:
   ```
   git clone https://github.com/<you>/iracing-pitwall.git
   cd iracing-pitwall
   git remote add upstream https://github.com/MartijnStraatman/iracing-pitwall.git
   ```
2. Start a simulated race and open http://localhost:8765/ (log in as `demo`, password `demodemo`):
   ```
   uv run simulate_team.py --live --speed 20
   ```
   Add `--track vir` for a real track on the map, `--rain` for a wet race.
3. Click through every page of the menu while it runs. [README.md](README.md) says what they show.

## Make a change

1. Get the latest version and make a branch: `git fetch upstream`, then `git switch -c my-change upstream/main`.
2. Keep it small: one thing per pull request. `dashboard.html` is the whole page, just save and reload.
   After a change to a `.py` file, start the simulation again.
3. Run the tests (about 5 minutes):
   ```
   uv run --group hub --group pages playwright install --only-shell chromium     # once
   uv run --group hub --group pages python -m unittest discover -s tests
   ```
4. Push the branch to your fork and open a pull request. GitHub runs the same tests. The owner looks at it and
   merges it, or says what to change.

GitHub also builds [the demo](https://martijnstraatman.github.io/iracing-pitwall/) from your change and tries every page of it: the same `dashboard.html`,
playing a race it recorded from the hub (`demo/`). To see yours: `uv run demo/build_demo.py site`, then `uv run python -m http.server -d site 8000`.

**Merging is not harmless:** each teammate's agent gets the newest `main` when it starts, on the PC they race with. The hub
is updated separately, by the owner.

## Nothing disappears by accident

Teammates use every page during races. So:

- **Don't remove, rename or move a page, tile, column, button, setting, command option or address without asking first**, also when
  it looks unused or when a rewrite would be tidier.
- `tests/test_pages.py` lists what must be on every page. If it says something is gone and you didn't mean to remove it, put it back.
  Change the list only for something the owner agreed to. Put new parts on the list.
- Never delete or weaken a test to get it to pass.

## Ask first

Open an issue before you spend time on:

- removing or renaming anything (see above), or changing how a page looks or is ordered;
- the agent (`agent.py`, `fieldwatch.py`, `pitcore.py`, `ibt.py`, `ibtsync.py`, `start-agent.ps1`): it runs on the PC someone is racing with, and
  every teammate has to update;
- how data is saved, or the messages between agent and hub: old data and older agents must keep working;
- logins, keys, `Dockerfile`, `k8s/`, `.github/`;
- a new dependency: the hub and the agent use as few as possible, on purpose.

A bug fix, a test, a clearer text or a better explanation needs no asking.

## Already decided

These came up before. Please don't redo them:

- **The app only reads iRacing.** It doesn't set the fuel in the pit menu or anything else in the game.
- **Colours:** black with the team's orange (`#f73b00`), dark only. Drivers and laps are blue, orange, cream and sand: the blue stays in the
  charts and on the map, no pink. Red is only for BOX and problems.
- **Shapes:** round corners in three sizes, at the top of `dashboard.html`: `--r` for panels, `--r2` for what you press or fill in, `--r3` for
  labels. No hard edges.
- **Font:** Inter, for everything.
- **Setups:** the pages show the values of a setup and hand setup files on. A page that judged how the car handles was there for a day and went; no
  setup suggestions either. iRacing encrypts the values in a setup file (`.sto`): we don't try to read them.
- **One HTML file, plain JavaScript,** no framework or build step. The hub uses Python's own library.
- **Page addresses stay** (`#team`, `#race`, ...), even where the page has another name: notifications and bookmarks use them.

The reasons, and much more, are in [CLAUDE.md](CLAUDE.md) under *Design decisions*.

## This repository is public

No real names of drivers, no addresses, passwords, keys or bucket names, and no screenshots of real sessions: not in the code,
tests, issues or pull requests. Use the simulator's drivers, Jim and Bas.

## With Claude Code

Start it in this folder: it reads [CLAUDE.md](CLAUDE.md) by itself, with the rules above and how everything works. You're still the one who
sends the change: read it before you do, and try it in the simulated race.

By sending a change you agree that it's published under this project's licence ([GPL-3.0](LICENSE)).
