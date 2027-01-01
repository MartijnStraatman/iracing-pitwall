"""The agent's telemetry files: iRacing's .ibt files to the team's bucket, their laps to the hub.

After you leave the car, iRacing closes its .ibt (Documents\\iRacing\\telemetry). The uploader, a
thread of the agent's own, then:

1. cuts it in a process of its own at low priority (`ibtsync.py --cut FILE --out DIR`): every lap,
   as the dashboard's Compare laps reads them (ibt.py), the file gzipped and its sha256;
2. posts the clean laps (as the page ticks them: off the track at most 0.5 s, no incident), each with
   the car's setup (ibtcar.py), to the hub one by one (POST /api/laps): from then on Compare laps has them;
3. uploads the gzipped file to the bucket with a link the hub signs (POST /api/ibt), at most
   `rate` bytes a second, and tells the hub it's there (POST /api/ibt/<id>/done).

It never gets in the way of the telemetry:
- its own thread and connections: HubClient's queue and thread aren't touched;
- the heavy work runs in another process, so the agent's 10 Hz loop keeps its frames;
- nothing while you're in the car or while a race session runs (gate(), set by the agent's loop,
  checked between laps and on every 64 KB of an upload; an upload the gate stops starts over later);
- every error is caught, said once and tried again later.

Files it sent before it read setups (or before ibtcar.RIG_V went up) and that are still here are read
once more: only what's new about their laps goes to the hub (POST /api/laps/rig), which completes the laps
it still has. The file isn't uploaded again.

What it did is kept in %APPDATA%\\teamdash\\ibt.json: each file is done once, and files from before
its first start (`since`) are left alone (--ibt-since sends older ones). It never moves or deletes
your files. Standard library only.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import ibt
import ibtcar

HERE = os.path.dirname(os.path.abspath(__file__))
SCAN_S = 15                 # how often the folder is looked at while the gate is open
SETTLE_S = 30               # a file counts once its size hasn't changed for this long, and iRacing
STALE_S = 900               # closed it (or it hasn't changed for this long: iRacing crashed)
RETRY_S = (60, 300, 1800)   # after a failure: again after 1 minute, 5, then every 30
NO_BUCKET_S = 3600          # the hub has no bucket: ask again after an hour
OLD_HUB_S = 3600            # the hub doesn't take a lap's setup yet, or not all of it: the same
CUT_TIMEOUT_S = 600
PUT_BLOCK = 64 * 1024       # bytes sent between looks at the gate
LAP_PAUSE_S = 0.2           # at least this between two laps to the hub (each ~150 KB)
HUB_TIMEOUT_S = 30
PUT_TIMEOUT_S = 60
DEFAULT_RATE = 2_000_000    # bytes a second to the bucket (16 Mbit/s): an hour of driving (~80 MB) in ~40 s
INFO = ("driver", "driver_id", "team", "car", "car_path", "track", "track_path", "track_id", "sub", "start")
LAP_ID = ("driver", "driver_id", "sub", "session_num", "start", "lap", "t_start")      # what the hub knows a lap by (laps.lap_id)
DESCRIBE = ("id", "sha256", "name", "size", "raw_size", "session_types") + INFO


class Paused(Exception):
    """The gate closed (you got in the car, a race started) or the agent stops: later."""


class Refused(Exception):
    """The hub refuses this agent's key: nothing to retry until that's fixed."""


# ---- where things are --------------------------------------------------------------------------------
def documents_dir():
    """Windows' Documents folder, where the user (or OneDrive) put it; else ~/Documents."""
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                for name in ("Personal", "{F42EE2D3-909F-4907-8871-4C22FC0BF756}"):
                    try:
                        p = os.path.expandvars(winreg.QueryValueEx(k, name)[0])
                    except OSError:
                        continue
                    if os.path.isdir(p):
                        return p
        except OSError:
            pass
    return os.path.join(os.path.expanduser("~"), "Documents")


def telemetry_dir():
    return os.path.join(documents_dir(), "iRacing", "telemetry")


def config_dir():
    """Where start-agent.ps1 keeps agent.json: %APPDATA%\\teamdash."""
    base = os.environ.get("APPDATA")
    return os.path.join(base, "teamdash") if base else os.path.join(os.path.expanduser("~"), ".config", "teamdash")


def work_dir():
    base = os.environ.get("LOCALAPPDATA")
    return (os.path.join(base, "teamdash", "ibt") if base
            else os.path.join(os.path.expanduser("~"), ".cache", "teamdash", "ibt"))


# ---- cutting a file (in a process of its own) -----------------------------------------------------
def cut(path, out):
    """One file into the folder `out`: file.ibt.gz, laps.json (every complete lap, each with the
    file's id) and, last, meta.json: the file's id (its sha256's first 16 digits), sizes, driver,
    car and track, or `error` when it can't be read as an .ibt. Returns meta."""
    os.makedirs(out, exist_ok=True)
    h, raw = hashlib.sha256(), 0
    gz = os.path.join(out, "file.ibt.gz")
    with open(path, "rb") as f, open(gz, "wb") as dst:
        with gzip.GzipFile(filename="", mode="wb", compresslevel=1, fileobj=dst, mtime=0) as z:
            while True:
                b = f.read(1 << 20)
                if not b:
                    break
                h.update(b)
                z.write(b)
                raw += len(b)
    sha = h.hexdigest()
    meta = {"id": sha[:16], "sha256": sha, "name": os.path.basename(path), "raw_size": raw,
            "size": os.path.getsize(gz)}
    laps = []
    try:
        info, laps = ibt.read(path)
    except Exception as e:                  # whatever the file holds, the agent carries on
        meta["error"] = str(e) if isinstance(e, ibt.IbtError) else f"{type(e).__name__}: {e}"
    else:
        meta.update({k: info.get(k) for k in INFO})
        meta["session_types"] = sorted({lap["session_type"] for lap in laps if lap.get("session_type")})
        try:
            ibtcar.add(path, laps)
        except Exception as e:              # the laps are worth sending without it too
            meta["no_rig"] = f"{type(e).__name__}: {e}"
    for lap in laps:
        lap["ibt"] = sha[:16]
    meta["laps"] = len(laps)
    with open(os.path.join(out, "laps.json"), "w", encoding="utf-8") as f:
        json.dump(laps, f, separators=(",", ":"))
    tmp = os.path.join(out, "meta.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    os.replace(tmp, os.path.join(out, "meta.json"))
    return meta


def cut_in_child(path, out, timeout=CUT_TIMEOUT_S):
    """cut() in a process of its own at below-normal priority: the agent's own process does no
    heavy work, so its telemetry loop keeps its pace."""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW
    r = subprocess.run([sys.executable, os.path.join(HERE, "ibtsync.py"), "--cut", path, "--out", out],
                       cwd=HERE, capture_output=True, text=True, timeout=timeout, **kw)
    if r.returncode != 0:
        lines = (r.stderr or "").strip().splitlines()
        raise RuntimeError("cutting it failed: " + (lines[-1] if lines else f"exit code {r.returncode}"))
    with open(os.path.join(out, "meta.json"), encoding="utf-8") as f:
        return json.load(f)


class _Throttled:
    """A file to PUT: at most `rate` bytes a second, and Paused as soon as go() says no."""

    def __init__(self, f, rate, go, wait):
        self.f, self.rate, self.go, self.wait = f, rate, go, wait
        self.sent, self.t0 = 0, time.monotonic()

    def read(self, n=-1):
        if not self.go():
            raise Paused()
        b = self.f.read(PUT_BLOCK if n is None or n < 0 else min(n, PUT_BLOCK))
        self.sent += len(b)
        if self.rate:
            ahead = self.sent / self.rate - (time.monotonic() - self.t0)
            if ahead > 0:
                self.wait(ahead)
        return b


# ---- the uploader ----------------------------------------------------------------------------------
class IbtUploader:
    """iRacing's telemetry files to the bucket and their laps to the hub, in a thread of its own.

    The agent's loop calls gate(in_car, race_running) every tick (gate(False, False) while iRacing
    is closed); the gate starts closed. notices() returns what to print."""

    def __init__(self, hub_url, key, folder=None, rate=DEFAULT_RATE, since=None, state_path=None, work=None,
                 cut=cut_in_child, scan_s=SCAN_S, settle_s=SETTLE_S, stale_s=STALE_S, clock=time.time):
        self.base, self.key = hub_url.rstrip("/"), key
        self.folder = folder or telemetry_dir()
        self.rate = rate
        self.state_path = state_path or os.path.join(config_dir(), "ibt.json")
        self.work = work or work_dir()
        self.cut, self.scan_s, self.settle_s, self.stale_s, self.clock = cut, scan_s, settle_s, stale_s, clock
        self.state = self._load_state()
        if since is not None:
            self.state["since"] = since
        self.state.setdefault("since", clock())       # the first start: files from before it stay put
        self._go = threading.Event()                   # the gate: closed until the agent's loop opens it
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._notices, self._said = [], set()
        self._seen = {}                                # file name -> ((size, mtime), first seen like that)
        self._thread = None

    # -- what the agent's loop calls
    def gate(self, in_car, race_running):
        if in_car or race_running:
            self._go.clear()
        else:
            self._go.set()

    def start(self):
        self._save_state()
        self._thread = threading.Thread(target=self._run, name="ibt-uploader", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def notices(self):
        with self._lock:
            out, self._notices = self._notices, []
        return out

    # -- inside
    def _ok(self):
        return self._go.is_set() and not self._stop.is_set()

    def _say(self, msg, once=None):
        with self._lock:
            if once is not None:
                if once in self._said:
                    return
                self._said.add(once)
            self._notices.append(msg)

    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("files"), dict):
                return d
        except (OSError, ValueError):
            pass
        return {"files": {}}

    def _save_state(self):
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, separators=(",", ":"))
        os.replace(tmp, self.state_path)

    def _run(self):
        shutil.rmtree(self.work, ignore_errors=True)   # what a crash left
        while not self._stop.is_set():
            try:
                self.scan()
            except Exception as e:                      # never stops the agent: said once, tried again
                self._say(f"ibt: {type(e).__name__}: {e}", once=f"scan:{type(e).__name__}")
            self._stop.wait(self.scan_s)

    def scan(self):
        """One look at the folder: every finished file that's due, oldest first, while the gate is
        open. The number of files worked on."""
        if not self._ok():
            return 0
        n = 0
        for name, path, size, mtime in self._finished():
            if not self._ok():
                break
            st = self._entry(name, size, mtime)
            if self._over(st) or st.get("next_try", 0) > self.clock():
                continue
            n += 1
            try:
                self._process(name, path, st)
            except Paused:
                break
            except Refused as e:
                self._say(f"ibt: {e}", once="refused")
                st["next_try"] = self.clock() + RETRY_S[-1]
                break
            except Exception as e:
                st["tries"] = st.get("tries", 0) + 1
                st["next_try"] = self.clock() + RETRY_S[min(st["tries"], len(RETRY_S)) - 1]
                self._say(f"ibt: {name}: {e} (trying again later)", once=f"err:{name}")
            finally:
                self._save_state()
        return n

    @staticmethod
    def _over(e):
        """Nothing left to do for this file."""
        return bool(e.get("skip") or (e.get("done") and e.get("rig_v", 0) >= ibtcar.RIG_V))

    def _finished(self):
        """The files iRacing is done with: .ibt, from `since` on, the same size for settle_s, and
        closed by iRacing (or not changed for stale_s)."""
        try:
            names = os.listdir(self.folder)
        except OSError:
            self._say(f"ibt: no telemetry folder {self.folder} (iRacing makes it the first time it records)",
                      once="nofolder")
            return []
        now, out = self.clock(), []
        for name in names:
            if not name.lower().endswith(".ibt"):
                continue
            path = os.path.join(self.folder, name)
            try:
                s = os.stat(path)
            except OSError:
                continue
            if s.st_mtime < self.state["since"]:
                continue
            e = self.state["files"].get(name)
            if e and e.get("size") == s.st_size and e.get("mtime") == s.st_mtime and self._over(e):
                continue
            sig = (s.st_size, s.st_mtime)
            seen = self._seen.get(name)
            if seen is None or seen[0] != sig:
                seen = self._seen[name] = (sig, now)
            quiet = now - seen[1]
            if quiet < self.settle_s or (quiet < self.stale_s and not ibt.closed(path)):
                continue
            out.append((s.st_mtime, name, path, s.st_size))
        return [(name, path, size, mtime) for mtime, name, path, size in sorted(out)]

    def _entry(self, name, size, mtime):
        e = self.state["files"].get(name)
        if e is None or e.get("size") != size or e.get("mtime") != mtime:
            e = self.state["files"][name] = {"size": size, "mtime": mtime}
        return e

    def _process(self, name, path, st):
        out = os.path.join(self.work, hashlib.sha1(name.encode("utf-8")).hexdigest()[:12])
        shutil.rmtree(out, ignore_errors=True)
        try:
            meta = self.cut(path, out)               # a few seconds an hour of driving: each try cuts anew
            if meta.get("error"):
                st["skip"] = meta["error"]
                self._say(f"ibt: {name} isn't sent: {meta['error']}")
                return
            if st.get("done"):
                self._complete(name, out, st)
                return
            st["id"] = meta["id"]
            if not st.get("laps_done"):
                self._post_laps(name, out, st)
            if not st.get("uploaded") and not self._upload(name, out, meta, st):
                return
            st["done"] = True
            st.pop("next_try", None)
            st.pop("tries", None)
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def _hub(self, path, body):
        """POST to the hub with this agent's key: (status, the answer's JSON, bytes sent)."""
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST",
                                     headers={"X-Team-Key": self.key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=HUB_TIMEOUT_S) as r:
                return r.status, json.loads(r.read() or b"{}"), len(data)
        except urllib.error.HTTPError as e:
            try:
                answer = json.loads(e.read() or b"{}")
            except ValueError:
                answer = {}
            return e.code, answer if isinstance(answer, dict) else {}, len(data)

    def _post_laps(self, name, out, st):
        with open(os.path.join(out, "laps.json"), encoding="utf-8") as f:
            laps = json.load(f)
        ids, new = st.setdefault("lap_ids", []), 0
        for i in range(st.get("laps_sent", 0), len(laps)):
            lap = laps[i]
            if ibt.clean(lap):
                if not self._ok():
                    raise Paused()
                code, answer, sent = self._hub("/api/laps", {"lap": lap})
                if code == 200:
                    ids.append(answer["id"])
                    new += bool(answer.get("new"))
                    if "rig" in lap:
                        st["hub_v"] = min(st.get("hub_v", ibtcar.RIG_V), self._kept(answer))
                elif code == 507:
                    self._say("ibt: the hub is full of laps: delete some in Compare laps", once="full")
                    break
                elif code == 400:
                    self._say(f"ibt: the hub refused lap {lap.get('lap')} of {name}: {answer.get('error')}",
                              once=f"bad:{name}")
                elif code in (401, 403):
                    raise Refused(f"the hub refuses this agent's key ({answer.get('error') or code})")
                else:
                    raise RuntimeError(f"the hub answered {code} for a lap")
                self._stop.wait(max(LAP_PAUSE_S, sent / self.rate if self.rate else 0))
            st["laps_sent"] = i + 1
        st["laps_done"] = True
        st["rig_v"] = st.pop("hub_v", ibtcar.RIG_V)           # an older hub dropped (some of) it: _complete, later
        if new:
            self._say(f"ibt: {new} lap{'s' if new != 1 else ''} of {name} on the hub (Compare laps)")

    @staticmethod
    def _kept(answer):
        """The version of a lap's "rig" the hub has now: an older hub drops what it doesn't know. (The first ones with
        setups only said "rig": true.)"""
        return answer.get("rig_v", 1 if answer.get("rig") else 0)

    def _complete(self, name, out, st):
        """A file that was sent before: what its laps don't have on the hub yet (their setup, how the car behaved)."""
        with open(os.path.join(out, "laps.json"), encoding="utf-8") as f:
            laps = [lap for lap in json.load(f) if ibt.clean(lap) and lap.get("rig")]
        new, v = 0, ibtcar.RIG_V
        for lap in laps:
            if not self._ok():
                raise Paused()
            code, answer, sent = self._hub("/api/laps/rig", {"lap": {k: lap.get(k) for k in LAP_ID}, "rig": lap["rig"]})
            if code == 404 and not answer.get("no_lap"):     # a hub from before this: later
                st["next_try"] = self.clock() + OLD_HUB_S
                return
            if code in (401, 403):
                raise Refused(f"the hub refuses this agent's key ({answer.get('error') or code})")
            if code not in (200, 400, 404):                   # 404: deleted there, and it stays deleted
                raise RuntimeError(f"the hub answered {code} for a lap's setup")
            new += bool(answer.get("new"))
            if code == 200:
                v = min(v, answer.get("rig_v", 1))
                if v <= st.get("rig_v", 0):                   # still the hub that keeps no more than it has
                    break
            self._stop.wait(max(LAP_PAUSE_S, sent / self.rate if self.rate else 0))
        st["rig_v"] = v
        for k in ("next_try", "tries"):
            st.pop(k, None)
        if v < ibtcar.RIG_V:
            st["next_try"] = self.clock() + OLD_HUB_S
        if new:
            self._say(f"ibt: the setup of {new} lap{'s' if new != 1 else ''} of {name} on the hub")

    def _upload(self, name, out, meta, st):
        """The gzipped file to the bucket; False when the hub has no bucket (laps only, ask later)."""
        desc = {k: meta.get(k) for k in DESCRIBE}
        desc["laps"] = st.get("lap_ids", [])
        code, answer, _ = self._hub("/api/ibt", desc)
        if code == 503:
            self._say("ibt: the hub has no bucket set up: only the laps go to the hub", once="nobucket")
            st["next_try"] = self.clock() + NO_BUCKET_S
            return False
        if code in (401, 403):
            raise Refused(f"the hub refuses this agent's key ({answer.get('error') or code})")
        if code != 200:
            raise RuntimeError(f"the hub answered {code}: {answer.get('error') or 'no reason given'}")
        if not answer.get("have"):
            etag = self._put(answer["url"], os.path.join(out, "file.ibt.gz"), meta["size"])
            code, answer2, _ = self._hub(f"/api/ibt/{answer['id']}/done", {"etag": etag})
            if code != 200:
                raise RuntimeError(f"the hub answered {code} to the upload's end")
            self._say(f"ibt: {name} in the bucket ({meta['size'] / 1e6:.0f} MB)")
        st["uploaded"] = True
        return True

    def _put(self, url, path, size):
        """PUT the file to the signed link, throttled; the bucket's ETag."""
        u = urllib.parse.urlsplit(url)
        if u.scheme == "https":
            conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=PUT_TIMEOUT_S, blocksize=PUT_BLOCK,
                                               context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(u.hostname, u.port, timeout=PUT_TIMEOUT_S, blocksize=PUT_BLOCK)
        try:
            with open(path, "rb") as f:
                body = _Throttled(f, self.rate, self._ok, self._stop.wait)
                conn.request("PUT", u.path + ("?" + u.query if u.query else ""), body=body,
                             headers={"Content-Length": str(size), "Content-Type": "application/gzip"})
                r = conn.getresponse()
                text = r.read(2000)
            if r.status != 200:
                raise RuntimeError(f"the bucket answered {r.status}: {text.decode('utf-8', 'replace')[:300]}")
            return r.getheader("ETag")
        finally:
            conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Cut one .ibt into laps.json, file.ibt.gz and meta.json "
                                             "(the agent runs this in a process of its own).")
    ap.add_argument("--cut", required=True, metavar="FILE")
    ap.add_argument("--out", required=True, metavar="DIR")
    args = ap.parse_args(argv)
    if hasattr(os, "nice"):
        try:
            os.nice(10)
        except OSError:
            pass
    cut(args.cut, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
