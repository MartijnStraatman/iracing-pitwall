"""Users and teams on the hub (stdlib only: sqlite3, hashlib.scrypt).

One hub, several teams. A user logs in with a name and a password and can be in several teams,
as owner or member. Agents send with an agent key (`agent.py --key`): a member's own or a
team-wide one; the hub's `--key` is team 1's. Teammates join with an invite link an owner makes;
a reset link sets a new password. The first team (the data that was on the hub before teams) is
set up once with the hub's key: whoever enters it first becomes its owner and the hub's admin,
who can add teams.

Passwords are kept as scrypt hashes; agent keys, links and logins are random and long, so a
sha256 of each is enough. Everything is in one SQLite file (`<data>/accounts.db`).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

ROLES = ("owner", "member")
NAME_RE = re.compile(r"^[\w][\w .'\-]{0,30}[\w.]$")      # 2-32: letters (any language), digits, . ' - space
MIN_PASSWORD = 8
INVITE_S = 7 * 86400          # an invite link works this long
RESET_S = 86400               # a password reset link
SESSION_IDLE_S = 180 * 86400  # a login ends when it hasn't been used this long
FAILS, FAIL_WINDOW_S = 5, 900  # wrong passwords for one name before it has to wait

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
  pw TEXT NOT NULL, admin INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS teams(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, dir TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS members(
  team INTEGER NOT NULL, user INTEGER NOT NULL, role TEXT NOT NULL, since REAL NOT NULL,
  PRIMARY KEY(team, user));
CREATE TABLE IF NOT EXISTS agent_keys(
  id INTEGER PRIMARY KEY, hash TEXT NOT NULL UNIQUE, team INTEGER NOT NULL, user INTEGER,
  label TEXT NOT NULL, hint TEXT NOT NULL, hub INTEGER NOT NULL DEFAULT 0,
  created REAL NOT NULL, used REAL);
CREATE TABLE IF NOT EXISTS links(
  id INTEGER PRIMARY KEY, hash TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, team INTEGER,
  user INTEGER, role TEXT, made_by INTEGER, created REAL NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  hash TEXT PRIMARY KEY, user INTEGER NOT NULL, created REAL NOT NULL, seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS profiles(
  user INTEGER PRIMARY KEY, email TEXT, iracing TEXT, url TEXT);
CREATE TABLE IF NOT EXISTS subs(
  user INTEGER NOT NULL, team INTEGER NOT NULL, event TEXT NOT NULL, channel TEXT NOT NULL,
  PRIMARY KEY(user, team, event, channel));
CREATE TABLE IF NOT EXISTS in_car(
  user INTEGER NOT NULL, team INTEGER NOT NULL, track TEXT NOT NULL, car TEXT NOT NULL, ref TEXT NOT NULL,
  PRIMARY KEY(user, team, track, car));
CREATE TABLE IF NOT EXISTS push_subs(
  id INTEGER PRIMARY KEY, user INTEGER NOT NULL, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL,
  auth TEXT NOT NULL, label TEXT NOT NULL, created REAL NOT NULL, used REAL);
"""
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:\d{1,5})?$")
MAX_PUSH = 10                 # browsers per user that get web push


class Throttled(Exception):
    """Too many wrong passwords for this name lately."""


def _h(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${2 ** 14}$8$1${salt.hex()}${dk.hex()}"


def check_password(password, stored):
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=int(n), r=int(r),
                             p=int(p), dklen=len(dk) // 2)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), dk)


_DUMMY = hash_password("not a password")      # checked when a name doesn't exist: same time taken


def clean_name(name, what="name"):
    name = " ".join(str(name or "").split())
    if not NAME_RE.match(name):
        raise ValueError(f"A {what} has 2 to 32 letters, digits, spaces, dots, dashes or apostrophes.")
    return name


def clean_password(password):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise ValueError(f"A password has at least {MIN_PASSWORD} characters.")
    if len(password) > 200:
        raise ValueError("That password is too long.")
    return password


def clean_team_name(name):
    name = " ".join(str(name or "").split())
    if not 1 <= len(name) <= 40:
        raise ValueError("A team name has 1 to 40 characters.")
    return name


class Accounts:
    def __init__(self, path, clock=time.time):
        self.clock = clock
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA temp_store = MEMORY")     # the cluster's root filesystem is read-only
        self.db.executescript(SCHEMA)
        self._fails = {}            # name_key -> times of wrong passwords
        self._key_used = {}         # key id -> when its `used` was last written

    def close(self):
        with self.lock:
            self.db.close()

    @contextmanager
    def _tx(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def _all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def _one(self, sql, args=()):
        rows = self._all(sql, args)
        return rows[0] if rows else None

    # ---- teams -----------------------------------------------------------------
    def ensure_first_team(self, key=None, name="Our team"):
        """Team 1: its data stays in the data folder itself (where a hub kept it before teams). The
        hub's --key is its agent key (replaced when the hub starts with another)."""
        with self._tx() as db:
            if db.execute("SELECT 1 FROM teams WHERE id = 1").fetchone() is None:
                db.execute("INSERT INTO teams(id, name, dir, created) VALUES (1, ?, '', ?)", (name, self.clock()))
            if key:
                old = db.execute("SELECT hash FROM agent_keys WHERE hub = 1").fetchone()
                if old is None or old["hash"] != _h(key):
                    db.execute("DELETE FROM agent_keys WHERE hub = 1")
                    db.execute("DELETE FROM agent_keys WHERE hash = ?", (_h(key),))
                    db.execute("INSERT INTO agent_keys(hash, team, user, label, hint, hub, created) "
                               "VALUES (?, 1, NULL, 'The hub''s team key', '', 1, ?)", (_h(key), self.clock()))
        return 1

    def create_team(self, name):
        name = clean_team_name(name)
        with self._tx() as db:
            tid = db.execute("INSERT INTO teams(name, dir, created) VALUES (?, '', ?)", (name, self.clock())).lastrowid
            db.execute("UPDATE teams SET dir = ? WHERE id = ?", (f"teams/{tid}", tid))
        return tid

    def team(self, tid):
        return self._one("SELECT id, name, dir FROM teams WHERE id = ?", (tid,))

    def teams(self):
        return self._all("SELECT t.id, t.name, t.created, "
                         "(SELECT COUNT(*) FROM members m WHERE m.team = t.id) AS members, "
                         "(SELECT GROUP_CONCAT(u.name, ', ') FROM members m JOIN users u ON u.id = m.user "
                         " WHERE m.team = t.id AND m.role = 'owner') AS owners "
                         "FROM teams t ORDER BY t.id")

    def rename_team(self, tid, name):
        name = clean_team_name(name)
        with self._tx() as db:
            db.execute("UPDATE teams SET name = ? WHERE id = ?", (name, tid))

    def has_hub_key(self):
        return self._one("SELECT 1 AS x FROM agent_keys WHERE hub = 1") is not None

    def needs_setup(self):
        """True while team 1 has nobody: the first one to enter the hub's key becomes its owner."""
        return self._one("SELECT 1 AS x FROM members WHERE team = 1") is None

    # ---- users and logins -----------------------------------------------------
    def create_user(self, name, password, admin=False, db=None):
        name, password = clean_name(name), clean_password(password)
        if db is None:
            with self._tx() as db:
                return self.create_user(name, password, admin, db)
        if db.execute("SELECT 1 FROM users WHERE name_key = ?", (name.casefold(),)).fetchone():
            raise ValueError("That name is taken.")
        return db.execute("INSERT INTO users(name, name_key, pw, admin, created) VALUES (?, ?, ?, ?, ?)",
                          (name, name.casefold(), hash_password(password), int(admin), self.clock())).lastrowid

    def user(self, uid):
        u = self._one("SELECT id, name, admin FROM users WHERE id = ?", (uid,))
        if u:
            u["admin"] = bool(u["admin"])
        return u

    def user_by_name(self, name):
        u = self._one("SELECT id FROM users WHERE name_key = ?", (" ".join(str(name or "").split()).casefold(),))
        return self.user(u["id"]) if u else None

    def may_reset(self, by, uid):
        """May `by` make a password reset link for `uid`? The hub's admin may; a team owner only for
        someone whose every team they own (else they could take over an account that reaches
        further, the admin's included)."""
        who, them = self.user(by), self.user(uid)
        if who is None or them is None:
            return False
        if who["admin"]:
            return True
        if them["admin"]:
            return False
        return all(self.role(t["id"], by) == "owner" for t in self.user_teams(uid))

    def login(self, name, password):
        """The user's id, or None for a wrong name or password; Throttled after FAILS wrong ones."""
        k, now = " ".join(str(name or "").split()).casefold(), self.clock()
        with self.lock:
            if len(self._fails) > 1000:           # made-up names: forget the old ones
                self._fails = {n: ts for n, ts in self._fails.items() if ts and now - ts[-1] < FAIL_WINDOW_S}
            fails = [t for t in self._fails.pop(k, []) if now - t < FAIL_WINDOW_S]
            if fails:
                self._fails[k] = fails
            if len(fails) >= FAILS:
                raise Throttled("Too many wrong passwords: wait a few minutes.")
        row = self._one("SELECT id, pw FROM users WHERE name_key = ?", (k,))
        ok = check_password(str(password or ""), row["pw"] if row else _DUMMY) and row is not None
        with self.lock:
            if ok:
                self._fails.pop(k, None)
            else:
                self._fails.setdefault(k, []).append(now)
        return row["id"] if ok else None

    def _password_ok(self, db, name, password):
        """(user id or None if the name is free): a taken name needs its password."""
        row = db.execute("SELECT id, pw FROM users WHERE name_key = ?",
                         (" ".join(str(name or "").split()).casefold(),)).fetchone()
        if row is None:
            return None
        if not check_password(str(password or ""), row["pw"]):
            raise PermissionError("That name is taken. If it's yours, enter its password.")
        return row["id"]

    def new_session(self, uid):
        token, now = secrets.token_urlsafe(32), self.clock()
        with self._tx() as db:
            db.execute("DELETE FROM sessions WHERE seen < ?", (now - SESSION_IDLE_S,))
            db.execute("INSERT INTO sessions(hash, user, created, seen) VALUES (?, ?, ?, ?)", (_h(token), uid, now, now))
        return token

    def session(self, token):
        """The logged-in user, or None."""
        if not token:
            return None
        now = self.clock()
        s = self._one("SELECT user, seen FROM sessions WHERE hash = ?", (_h(token),))
        if s is None or now - s["seen"] > SESSION_IDLE_S:
            return None
        if now - s["seen"] > 3600:
            with self._tx() as db:
                db.execute("UPDATE sessions SET seen = ? WHERE hash = ?", (now, _h(token)))
        return self.user(s["user"])

    def logout(self, token):
        with self._tx() as db:
            db.execute("DELETE FROM sessions WHERE hash = ?", (_h(token or ""),))

    def set_password(self, uid, password, keep=None, db=None):
        """A new password logs the user out everywhere but `keep` (the session that changed it)."""
        password = clean_password(password)
        if db is None:
            with self._tx() as db:
                return self.set_password(uid, password, keep, db)
        db.execute("UPDATE users SET pw = ? WHERE id = ?", (hash_password(password), uid))
        db.execute("DELETE FROM sessions WHERE user = ? AND hash != ?", (uid, _h(keep or "")))

    def change_password(self, uid, old, new, keep=None):
        row = self._one("SELECT pw FROM users WHERE id = ?", (uid,))
        if row is None or not check_password(str(old or ""), row["pw"]):
            raise PermissionError("Your current password is wrong.")
        self.set_password(uid, new, keep)

    # ---- members ----------------------------------------------------------------
    def role(self, tid, uid):
        r = self._one("SELECT role FROM members WHERE team = ? AND user = ?", (tid, uid))
        return r["role"] if r else None

    def user_teams(self, uid):
        return self._all("SELECT t.id, t.name, m.role FROM members m JOIN teams t ON t.id = m.team "
                         "WHERE m.user = ? ORDER BY t.name COLLATE NOCASE, t.id", (uid,))

    def members(self, tid):
        return self._all("SELECT u.id, u.name, m.role, m.since FROM members m JOIN users u ON u.id = m.user "
                         "WHERE m.team = ? ORDER BY m.role = 'member', u.name_key", (tid,))

    def add_member(self, tid, uid, role="member", db=None):
        if role not in ROLES:
            raise ValueError("unknown role")
        if db is None:
            with self._tx() as db:
                return self.add_member(tid, uid, role, db)
        old = db.execute("SELECT role FROM members WHERE team = ? AND user = ?", (tid, uid)).fetchone()
        if old is None:
            db.execute("INSERT INTO members(team, user, role, since) VALUES (?, ?, ?, ?)", (tid, uid, role, self.clock()))
        elif role == "owner":                     # an invite never makes an owner a member
            db.execute("UPDATE members SET role = 'owner' WHERE team = ? AND user = ?", (tid, uid))

    def _last_owner(self, db, tid, uid):
        owners = [r["user"] for r in db.execute("SELECT user FROM members WHERE team = ? AND role = 'owner'", (tid,))]
        return owners == [uid]

    def set_role(self, tid, uid, role):
        if role not in ROLES:
            raise ValueError("unknown role")
        with self._tx() as db:
            if db.execute("SELECT 1 FROM members WHERE team = ? AND user = ?", (tid, uid)).fetchone() is None:
                raise LookupError("not in this team")
            if role != "owner" and self._last_owner(db, tid, uid):
                raise PermissionError("A team needs an owner: make someone else owner first.")
            db.execute("UPDATE members SET role = ? WHERE team = ? AND user = ?", (role, tid, uid))

    def remove_member(self, tid, uid):
        """Out of the team, with the agent keys they made for it."""
        with self._tx() as db:
            if db.execute("SELECT 1 FROM members WHERE team = ? AND user = ?", (tid, uid)).fetchone() is None:
                raise LookupError("not in this team")
            if self._last_owner(db, tid, uid):
                raise PermissionError("A team needs an owner: make someone else owner first.")
            db.execute("DELETE FROM members WHERE team = ? AND user = ?", (tid, uid))
            db.execute("DELETE FROM agent_keys WHERE team = ? AND user = ?", (tid, uid))
            db.execute("DELETE FROM subs WHERE team = ? AND user = ?", (tid, uid))
            db.execute("DELETE FROM in_car WHERE team = ? AND user = ?", (tid, uid))

    # ---- agent keys -------------------------------------------------------------
    def new_key(self, tid, uid=None, label=""):
        """A new agent key (shown once: only its hash is kept). uid None: a team-wide key."""
        label = " ".join(str(label or "").split())[:40] or "Agent key"
        token = secrets.token_urlsafe(18)
        with self._tx() as db:
            db.execute("INSERT INTO agent_keys(hash, team, user, label, hint, created) VALUES (?, ?, ?, ?, ?, ?)",
                       (_h(token), tid, uid, label, token[:4], self.clock()))
        return token

    def key(self, token):
        """{id, team, user} for an agent key, or None."""
        if not token:
            return None
        k = self._one("SELECT id, team, user FROM agent_keys WHERE hash = ?", (_h(token),))
        if k is not None:
            now = self.clock()
            if now - self._key_used.get(k["id"], 0) > 60:      # agents send every second: write once a minute
                self._key_used[k["id"]] = now
                with self._tx() as db:
                    db.execute("UPDATE agent_keys SET used = ? WHERE id = ?", (now, k["id"]))
        return k

    def keys(self, tid):
        return self._all("SELECT k.id, k.user, u.name AS user_name, k.label, k.hint, k.hub, k.created, k.used "
                         "FROM agent_keys k LEFT JOIN users u ON u.id = k.user WHERE k.team = ? "
                         "ORDER BY k.user IS NOT NULL, u.name_key, k.created", (tid,))

    def key_info(self, tid, kid):
        return self._one("SELECT id, user, hub FROM agent_keys WHERE team = ? AND id = ?", (tid, kid))

    def delete_key(self, tid, kid):
        with self._tx() as db:
            if db.execute("DELETE FROM agent_keys WHERE team = ? AND id = ?", (tid, kid)).rowcount == 0:
                raise LookupError("no such key")

    # ---- links: invites and password resets -------------------------------------
    def new_link(self, kind, tid=None, uid=None, role="member", by=None):
        if kind not in ("invite", "reset") or role not in ROLES:
            raise ValueError("unknown link")
        token, now = secrets.token_urlsafe(24), self.clock()
        with self._tx() as db:
            db.execute("DELETE FROM links WHERE expires < ?", (now,))
            if kind == "reset":                       # only the newest reset link works
                db.execute("DELETE FROM links WHERE kind = 'reset' AND user = ?", (uid,))
            db.execute("INSERT INTO links(hash, kind, team, user, role, made_by, created, expires) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (_h(token), kind, tid, uid, role, by, now, now + (INVITE_S if kind == "invite" else RESET_S)))
        return token

    def link(self, token):
        """What a link is for (team and user names included), or None when it's used up or expired."""
        r = self._one("SELECT l.id, l.kind, l.team, t.name AS team_name, l.user, u.name AS user_name, l.role, l.expires "
                      "FROM links l LEFT JOIN teams t ON t.id = l.team LEFT JOIN users u ON u.id = l.user "
                      "WHERE l.hash = ?", (_h(token or ""),))
        return r if r and r["expires"] > self.clock() else None

    def invites(self, tid):
        return self._all("SELECT l.id, l.role, l.created, l.expires, u.name AS made_by FROM links l "
                         "LEFT JOIN users u ON u.id = l.made_by "
                         "WHERE l.kind = 'invite' AND l.team = ? AND l.expires > ? ORDER BY l.created",
                         (tid, self.clock()))

    def delete_invite(self, tid, lid):
        with self._tx() as db:
            if db.execute("DELETE FROM links WHERE kind = 'invite' AND team = ? AND id = ?", (tid, lid)).rowcount == 0:
                raise LookupError("no such invite")

    def redeem(self, token, name, password):
        """Use a link: an invite adds a new account (or an existing one, with its password) to the
        team; a reset sets the password. Returns the user's id."""
        link = self.link(token)
        if link is None:
            raise LookupError("This link has expired or was used already: ask for a new one.")
        with self._tx() as db:
            if db.execute("DELETE FROM links WHERE id = ?", (link["id"],)).rowcount == 0:
                raise LookupError("This link was used already.")
            if link["kind"] == "reset":
                self.set_password(link["user"], password, db=db)
                return link["user"]
            if link["team_name"] is None:
                raise LookupError("That team doesn't exist anymore.")
            uid = self._password_ok(db, name, password) or self.create_user(name, password, db=db)
            self.add_member(link["team"], uid, link["role"], db)
            return uid

    def claim(self, key, name, password):
        """Set up a team that has nobody yet (team 1, from before teams) with its agent key: the
        user becomes its owner, and the hub's admin if there is none."""
        k = self._one("SELECT team FROM agent_keys WHERE hash = ?", (_h(key or ""),))
        if k is None:
            raise PermissionError("Wrong team key.")
        with self._tx() as db:
            if db.execute("SELECT 1 FROM members WHERE team = ?", (k["team"],)).fetchone():
                raise PermissionError("This team is set up already: log in, or ask its owner for an invite link.")
            uid = self._password_ok(db, name, password) or self.create_user(name, password, db=db)
            self.add_member(k["team"], uid, "owner", db)
            if db.execute("SELECT 1 FROM users WHERE admin = 1").fetchone() is None:
                db.execute("UPDATE users SET admin = 1 WHERE id = ?", (uid,))
            return uid

    # ---- notifications (notify.py): who wants what, and where it goes ------------------------
    def profile(self, uid):
        """{email, iracing (the user's name in iRacing: no notification about their own driving),
        url (the dashboard's address as they open it, for the links in emails)}."""
        p = self._one("SELECT email, iracing, url FROM profiles WHERE user = ?", (uid,))
        return p or {"email": None, "iracing": None, "url": None}

    def set_profile(self, uid, **kw):
        """Change some of email, iracing, url ("" clears one)."""
        p = self.profile(uid)
        for k, v in kw.items():
            if k not in p:
                raise ValueError(f"unknown setting {k}")
            v = " ".join(str(v or "").split())
            if k == "email" and v and (len(v) > 200 or not EMAIL_RE.match(v)):
                raise ValueError("That isn't an email address.")
            if k == "iracing" and len(v) > 60:
                raise ValueError("An iRacing name has at most 60 characters.")
            if k == "url":
                v = v.rstrip("/")
                if v and (len(v) > 200 or not ORIGIN_RE.match(v)):
                    raise ValueError("bad address")
            p[k] = v or None
        with self._tx() as db:
            db.execute("INSERT INTO profiles(user, email, iracing, url) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT(user) DO UPDATE SET email = excluded.email, iracing = excluded.iracing, url = excluded.url",
                       (uid, p["email"], p["iracing"], p["url"]))

    def subs(self, uid, tid):
        """{event: [channels]} the user gets in this team."""
        out = {}
        for r in self._all("SELECT event, channel FROM subs WHERE user = ? AND team = ? ORDER BY event, channel", (uid, tid)):
            out.setdefault(r["event"], []).append(r["channel"])
        return out

    def set_subs(self, uid, tid, subs, events, channels):
        """Replace the user's subscriptions in this team with {event: [channels]}."""
        if not isinstance(subs, dict):
            raise ValueError("send {event: [channels]}")
        rows = set()
        for ev, chans in subs.items():
            if ev not in events or not isinstance(chans, list) or any(c not in channels for c in chans):
                raise ValueError(f"unknown notification {ev}")
            rows |= {(ev, c) for c in chans}
        with self._tx() as db:
            if db.execute("SELECT 1 FROM members WHERE team = ? AND user = ?", (tid, uid)).fetchone() is None:
                raise PermissionError("You're not in this team.")
            db.execute("DELETE FROM subs WHERE user = ? AND team = ?", (uid, tid))
            db.executemany("INSERT INTO subs(user, team, event, channel) VALUES (?, ?, ?, ?)",
                           [(uid, tid, ev, c) for ev, c in sorted(rows)])

    def subscribers(self, tid, event):
        """The team's members who want this event: [{user, name, email, iracing, url, channels}]."""
        out = {}
        for r in self._all("SELECT s.user, u.name, s.channel, p.email, p.iracing, p.url FROM subs s "
                           "JOIN members m ON m.team = s.team AND m.user = s.user JOIN users u ON u.id = s.user "
                           "LEFT JOIN profiles p ON p.user = s.user WHERE s.team = ? AND s.event = ? ORDER BY s.user",
                           (tid, event)):
            s = out.setdefault(r["user"], {k: r[k] for k in ("user", "name", "email", "iracing", "url")} | {"channels": set()})
            s["channels"].add(r["channel"])
        return list(out.values())

    def push_add(self, uid, endpoint, p256dh, auth, label=""):
        """A browser that gets this user's web push (the same browser again: its newest keys).
        The oldest go beyond MAX_PUSH."""
        label = " ".join(str(label or "").split())[:60] or "A browser"
        now = self.clock()
        with self._tx() as db:
            db.execute("DELETE FROM push_subs WHERE endpoint = ?", (endpoint,))
            pid = db.execute("INSERT INTO push_subs(user, endpoint, p256dh, auth, label, created) VALUES (?, ?, ?, ?, ?, ?)",
                             (uid, endpoint, p256dh, auth, label, now)).lastrowid
            db.execute("DELETE FROM push_subs WHERE user = ? AND id NOT IN "
                       "(SELECT id FROM push_subs WHERE user = ? ORDER BY created DESC, id DESC LIMIT ?)", (uid, uid, MAX_PUSH))
        return pid

    def push_subs(self, uid):
        return self._all("SELECT id, endpoint, p256dh, auth, label, created, used FROM push_subs WHERE user = ? "
                         "ORDER BY created", (uid,))

    def push_delete(self, uid, pid):
        with self._tx() as db:
            if db.execute("DELETE FROM push_subs WHERE user = ? AND id = ?", (uid, pid)).rowcount == 0:
                raise LookupError("no such device")

    def push_gone(self, pid):
        """The push service says this subscription is gone (the browser unsubscribed)."""
        with self._tx() as db:
            db.execute("DELETE FROM push_subs WHERE id = ?", (pid,))

    def push_used(self, pid):
        with self._tx() as db:
            db.execute("UPDATE push_subs SET used = ? WHERE id = ?", (self.clock(), pid))

    # ---- the practice overlay: what it compares a user with in the car, chosen on the Coach page --------
    def in_car(self, uid, tid, track, car):
        """The comparison (a `ref` of coach.py) this user chose for a track and car; None: none, the overlay chooses."""
        r = self._one("SELECT ref FROM in_car WHERE user = ? AND team = ? AND track = ? AND car = ?",
                      (uid, tid, str(track).strip().lower(), str(car).strip().lower()))
        return r["ref"] if r else None

    def set_in_car(self, uid, tid, track, car, ref=None):
        """ref None: no choice any more."""
        where = (uid, tid, str(track).strip().lower(), str(car).strip().lower())
        with self._tx() as db:
            db.execute("DELETE FROM in_car WHERE user = ? AND team = ? AND track = ? AND car = ?", where)
            if ref:
                db.execute("INSERT INTO in_car(user, team, track, car, ref) VALUES (?, ?, ?, ?, ?)", (*where, ref))

    def forget_in_car(self, uid, ref):
        """This comparison isn't there any more (the user deleted the lap file)."""
        with self._tx() as db:
            db.execute("DELETE FROM in_car WHERE user = ? AND ref = ?", (uid, ref))

    def member_named(self, tid, name):
        """The member who drives under this name in iRacing (the one they filled in, else their account's); None when nobody does,
        or more than one."""
        key = lambda s: " ".join(str(s or "").split()).casefold()
        found = [m["id"] for m in self._all("SELECT u.id, u.name, p.iracing FROM members m JOIN users u ON u.id = m.user "
                                            "LEFT JOIN profiles p ON p.user = u.id WHERE m.team = ?", (tid,))
                 if key(name) and key(m["iracing"] or m["name"]) == key(name)]
        return found[0] if len(found) == 1 else None
