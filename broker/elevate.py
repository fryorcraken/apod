"""Privileged ssh targets: root (or as good as root) on a host, approved for one command or for a
limited time, never for a whole session.

config.toml's [elevate] targets says which logins those are ("ssh:root@q": root on q; "ssh:fatso":
every user on fatso). The scope never lets a pod log in to one: an entry that covers it only puts
the host within reach (the pod's ssh config, its connections). Getting in takes an approval:

  a run     the broker itself runs one command there over ssh, exactly the argument list shown
  a window  the pod's own logins, and runs, go through until a deadline

A window opens when the user approves one, or at the first login of a pod launched with
--elevate TARGET=TIME (once). It lives in this process only: it ends at its deadline, when it's
revoked, with its session, and with the broker. Its deadline counts time asleep (CLOCK_BOOTTIME).

Ending a window ends its connections, so a login is signed only when it travels over a connection
the broker carries itself (ssh:connect), straight to the target. The broker can tell: the server
signs each key exchange, that signature crosses the broker in the clear, and OpenSSH hands the
same one to the agent when it binds the session (session-bind@openssh.com, which the real agent
verifies). A login through a jump host, a forwarded agent or the pod's own network has a signature
the broker never carried, and is refused.

Every check reads config.toml again, and what it can't make sense of is refused."""
import base64
import fnmatch
import itertools
import json
import os
import queue
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

import core
import sshhost
from core import LOCK, BrokerError, Request
from sshhost import Reader

DEFAULT, MAX = 30 * 60, 4 * 3600    # [elevate] default and max, when config.toml doesn't say
LONGEST = 24 * 3600                 # the longest max: a window always ends within a day
RUN_TIMEOUT = 10 * 60               # a run's, unless it asks for another
LONGEST_COMMAND = 4000              # characters: more than that, nobody reads before approving
ACTION = "ssh:elevate"              # in an identity's or role's deny: never, not even asked


def boottime():
    """Seconds since boot, asleep or awake."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def parse_time(text, what="time"):
    """"30m", "1h30m", "45s" -> seconds. A number needs its unit; zero isn't a time."""
    m = re.fullmatch(r"(?:([0-9]{1,6})h)?(?:([0-9]{1,6})m)?(?:([0-9]{1,6})s)?", text) if isinstance(text, str) else None
    n = sum(int(v or 0) * u for v, u in zip(m.groups(), (3600, 60, 1))) if m else 0
    if n <= 0:
        raise BrokerError(f"{what} {text!r} isn't a time: 45s, 30m, 1h30m")
    return n


def fmt_secs(n):
    n = max(0, int(n))
    return "".join(f"{v}{u}" for v, u in ((n // 3600, "h"), (n % 3600 // 60, "m"), (n % 60, "s")) if v) or "0s"


# ---------------------------------------------------------------------------------------------
# config.toml's [elevate]

class Mark:
    """One of [elevate] targets: a user on a host, or every user (user "")."""

    def __init__(self, value):
        self.user, _, self.name = value.rpartition("@")

    def covers(self, user):
        """Whether a login as USER is privileged. Root always is, on a host with a marked user."""
        user = plain_user(user)
        return not self.user or user == "root" or user == self.user.lower()

    def __str__(self):
        return f"ssh:{self.user + '@' if self.user else ''}{self.name}"


def plain_user(user):
    """The account a login name means to sshd, which takes "root:STYLE" (and, on some systems,
    "root/ROLE") as root."""
    return re.split(r"[:/]", user, maxsplit=1)[0].strip().lower()


def spelled(user, marks):
    """USER as one of MARKS writes it: a login name's case counts on the host, though not for what's
    privileged. Root is root."""
    return next((m.user for m in marks if m.user.lower() == user.lower()),
                "root" if user.lower() == "root" else user)


def same(a, b):
    """Whether two targets (USER@NAME) are the same one."""
    return a.lower() == b.lower()


class Settings:
    def __init__(self, marks=(), default=DEFAULT, longest=MAX):
        self.marks, self.default, self.max = list(marks), default, longest


def settings():
    """[elevate] of config.toml, read now. Raises BrokerError for anything wrong with it: the
    caller refuses, rather than take a target for an ordinary one."""
    f = core.GLOBAL_CONFIG
    try:
        t = core.read_toml(f).get("elevate")
    except (OSError, ValueError) as e:
        raise BrokerError(f"{f}: {e}")
    if t is None:
        return Settings()
    where = f"{f}: [elevate]"
    if not isinstance(t, dict):
        raise BrokerError(f"{where} is a table")
    if bad := [k for k in t if k not in ("targets", "default", "max")]:
        raise BrokerError(f"{where} has no key {', '.join(bad)} (targets, default, max)")
    targets = t.get("targets", [])
    if not isinstance(targets, list) or not all(isinstance(x, str) for x in targets):
        raise BrokerError(f"{where} targets is a list: [\"ssh:root@HOST\"]")
    marks = []
    for x in targets:
        try:
            kind, v, _ = core.parse_scope(x)
        except BrokerError as e:
            raise BrokerError(f"{where} targets: {e}") from None
        name = v.rpartition("@")[2]
        if kind != "ssh" or any(c in v for c in "*?[") or name.lower().startswith("key:"):
            raise BrokerError(f"{where} targets: {x!r}: one host by its name in your ssh config, ssh:USER@HOST, or "
                              f"ssh:HOST for every user on it")
        marks.append(Mark(v))
    longest = parse_time(t["max"], f"{where} max") if "max" in t else MAX
    if longest > LONGEST:
        raise BrokerError(f"{where} max is {t['max']}: {fmt_secs(LONGEST)} at most")
    default = parse_time(t["default"], f"{where} default") if "default" in t else min(DEFAULT, longest)
    if default > longest:
        raise BrokerError(f"{where} default ({fmt_secs(default)}) is over max ({fmt_secs(longest)})")
    return Settings(marks, default, longest)


def window_time(text, s):
    """A window's length as asked for (None: the default), at most max."""
    n = s.default if text is None else parse_time(text)
    if n > s.max:
        raise BrokerError(f"{fmt_secs(n)} is over the longest a window can be, {fmt_secs(s.max)} ([elevate] max in "
                          f"config.toml)")
    return n


def find(value, s):
    """What USER@HOST or HOST, as a pod or --elevate names it, is among the targets: (target
    "USER@NAME", mark). HOST may be another name for a marked host, known by its host key.
    Raises BrokerError when it isn't one."""
    kind, v, _ = core.parse_scope(value if value.startswith("ssh:") else f"ssh:{value}")
    user, _, name = v.rpartition("@")
    marks = [m for m in s.marks if m.name.lower() == name.lower()]
    if not marks and s.marks and not any(c in name for c in "*?[") and not name.lower().startswith("key:"):
        keys = sshhost.lookup_keys(name)
        marks = [m for m in s.marks if keys & sshhost.lookup_keys(m.name)]
    if not user and marks:
        user = next((m.user for m in marks if m.user), "") or sshhost.ssh_conf(marks[0].name).get("user", "")
    mark = next((m for m in marks if m.covers(user)), None)
    if mark is None:
        raise BrokerError(f"ssh:{v} isn't a privileged target ([elevate] targets in config.toml: "
                          f"{', '.join(map(str, s.marks)) or 'none'})")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._+-]*", user):
        raise BrokerError(f"{user!r} can't be the user of a privileged login")
    return f"{spelled(user, marks)}@{mark.name}", mark


def covered(value, s):
    """The marked target a scope entry (USER@HOST, HOST, or a pattern) covers, or None."""
    user, _, name = value.lower().rpartition("@")
    for m in s.marks:
        if fnmatch.fnmatchcase(m.name.lower(), name) or (
                not any(c in name for c in "*?[") and not name.startswith("key:")
                and sshhost.lookup_keys(name) & sshhost.lookup_keys(m.name)):
            if any(c in user for c in "*?[") or m.covers(user or sshhost.config_user(m.name)):
                return m
    return None


def refuse_saved(kind, value):
    """Raises BrokerError for an approval that would be saved for an identity's later launches."""
    if kind == "ssh":
        m = covered(value, settings())
        if m:
            raise BrokerError(f"{m} is a privileged target ([elevate] in config.toml): nothing is saved for it. Its "
                              f"logins are approved one command, or a limited time, at once")


# ---------------------------------------------------------------------------------------------
# The connections the broker carries (ssh.py's handle_connect)

class KexWatch:
    """Reads the start of what an ssh server sends, up to its key exchange's reply: its host key and
    its signature of the exchange. The rest is encrypted."""

    def __init__(self):
        self.buf, self.banner, self.done, self.hostkey, self.sig = b"", False, False, None, None

    def feed(self, data):
        if self.done:
            return
        self.buf += data
        try:
            while not self.done and self.step():
                pass
        except (ValueError, IndexError, struct.error):
            self.done = True
        if len(self.buf) > 256 * 1024:
            self.done = True
        if self.done:
            self.buf = b""

    def step(self):
        if not self.banner:
            line, nl, rest = self.buf.partition(b"\n")
            if nl:
                self.buf, self.banner = rest, line.startswith(b"SSH-")
            return bool(nl)
        if len(self.buf) < 5:
            return False
        n = struct.unpack(">I", self.buf[:4])[0]
        if not 2 <= n <= 256 * 1024:
            raise ValueError("not an ssh packet")
        if len(self.buf) < 4 + n:
            return False
        payload, self.buf = self.buf[5:4 + n - self.buf[4]], self.buf[4 + n:]
        if payload[0] == 21:  # NEWKEYS
            self.done = True
        elif payload[0] in (31, 33):  # a key exchange's reply (31 is also a group exchange's group)
            r = Reader(payload[1:])
            hostkey, _ = r.string(), r.string()
            if r.i < len(r.d):
                sig = r.string()
                if r.i == len(r.d):
                    self.hostkey, self.sig, self.done = hostkey, sig, True
        return True


class Conn:
    """One connection from a pod to an ssh server, through the broker."""

    def __init__(self, sess, addr, port, pod, up):
        self.id = secrets.token_hex(8)
        self.session, self.addr, self.port, self.pod, self.up = sess.id, addr.lower(), port, pod, up
        self.peer = up.getpeername()[0]
        self.opened, self.kex, self.window = boottime(), KexWatch(), None
        self.login = False    # the broker signed a login over it
        self.checked = False  # past the time to log in, and not to a privileged host
        self.closed = False
        self.notices = queue.Queue()

    def tell(self, text):
        self.notices.put(text)

    def expired(self):
        w = self.window
        return w is not None and (w.over or boottime() >= w.end)

    def close(self, why=None):
        if self.closed:
            return
        self.closed = True
        if why:
            self.tell(why)
        self.notices.put(None)
        for s in (self.up, self.pod):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Run:
    """One command the broker runs on a privileged target."""

    def __init__(self, session, proc, end, window, tell):
        self.session, self.proc, self.end, self.window, self._tell = session, proc, end, window, tell
        self.why = None  # why the broker ended it

    def tell(self, text):
        """Called with LOCK held, and a pod that doesn't read its answer blocks the write: so in a
        thread of its own, or the pod could hold up the whole broker, and its window's end."""
        threading.Thread(target=self._tell, args=(text,), daemon=True).start()

    def close(self, why=None):
        if self.proc.poll() is None:
            self.why = self.why or why
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass


class Window:
    def __init__(self, sess, target, seconds, by):
        self.id = next(core.COUNTER)
        self.session, self.target, self.seconds, self.by = sess.id, target, seconds, by
        self.end = boottime() + seconds
        self.warn_at = self.end - min(60, seconds / 5)
        self.uses, self.warned, self.over = set(), False, False

    def left(self):
        return max(0, self.end - boottime())


CONNS = {}    # id -> Conn, open ones
RUNS = set()
WINDOWS = {}  # id -> Window, open ones
ADVANCE = {}  # session id -> {target: (id, seconds)}: approved at launch, not started
_busy = threading.Event()
_watcher = []


def watch():
    """Start watching deadlines, if that isn't on already."""
    with LOCK:
        if not _watcher:
            # Two threads: strays looks names up, and a slow DNS must not delay a window's end.
            for look in (deadlines, strays):
                _watcher.append(threading.Thread(target=watch_loop, args=(look,), daemon=True))
                _watcher[-1].start()
    _busy.set()


def watch_loop(look):
    # Short sleeps: a sleep's own clock stops while the machine is asleep, so after a resume this
    # looks again within a moment.
    while True:
        _busy.wait()
        try:
            look()
        except Exception as e:  # noqa: BLE001 (the watcher must go on)
            print(f"apod-broker: elevate: {e!r}", file=sys.stderr, flush=True)
        with LOCK:
            if not CONNS and not RUNS and not WINDOWS:
                _busy.clear()
        time.sleep(0.25)


def tick():
    deadlines()
    strays()


def deadlines():
    """End the windows and the runs whose time is up. Nothing here may wait."""
    t = boottime()
    with LOCK:
        for w in list(WINDOWS.values()):
            if t >= w.end:
                end_window(w, "ended", "its time is up")
            elif t >= w.warn_at and not w.warned:
                w.warned = True
                for u in w.uses:
                    u.tell(f"the approval for ssh:{w.target} ends in {fmt_secs(w.left())}: this connection then closes")
        for r in [r for r in RUNS if t >= r.end]:
            r.close("timed out")


def strays():
    """Close the connections to a privileged host that have had the time to log in and didn't."""
    t = boottime()
    with LOCK:
        stale = [c for c in CONNS.values() if not c.login and not c.checked and t - c.opened > core.ASK_TIMEOUT + 30]
    for c in stale:
        # A connection to a host with a privileged user on which the broker signed no login: the pod
        # may have got in with a key of its own (one a root session left there). Not for long.
        try:
            privileged = bool(marks_at(c, settings()))
        except BrokerError:
            privileged = True
        with LOCK:
            c.checked = True
            if privileged and not c.login:
                c.close("closed: no login through the broker's agent on it")


def marks_at(conn, s):
    """The marks of the host a connection goes to: by its address, or by the host key it showed."""
    out = []
    for m in s.marks:
        host, port, _, _ = sshhost.resolve(m.name)
        if same_place(conn, host, port) or (conn.kex.hostkey and conn.kex.hostkey in sshhost.lookup_keys(m.name)):
            out.append(m)
    return out


def same_place(conn, host, port):
    """Whether a connection goes to HOST:PORT (what the host's ssh config gives a name)."""
    if conn.port != port:
        return False
    if conn.addr == host.lower():
        return True
    try:
        return conn.peer in {a[4][0] for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except OSError:
        return False


def end_window(w, how, why, by=None):
    """End a window and everything open under it (with LOCK held)."""
    if w.over:
        return
    w.over = True
    WINDOWS.pop(w.id, None)
    n = len(w.uses)
    for u in list(w.uses):
        u.close(f"the approval for ssh:{w.target} is over ({why}): closed")
    w.uses.clear()
    note(w.session, f"window on ssh:{w.target}, {fmt_secs(w.seconds)}", w.target, how,
         f"{why}; {n} connection{'' if n == 1 else 's'} closed" if n else why)


def note(session, text, target, decision, reason=""):
    """An event of the broker's own (a window that starts or ends), in the log and the UI."""
    sess = core.SESSIONS.get(session)
    if sess is None:
        return
    req = Request("ssh", text)
    req.targets = [("ssh", target)]
    ev = core.new_event(sess, req)
    ev.update(decision=decision, reason=reason, elevate={"kind": "note", "target": target})
    core.log_event(ev)


def end_session(sid, why="the session ended"):
    """Everything a session has open or approved ends with it. core.unregister calls this first."""
    with LOCK:
        ADVANCE.pop(sid, None)
        for w in [w for w in WINDOWS.values() if w.session == sid]:
            end_window(w, "ended", why)
        for r in [r for r in RUNS if r.session == sid]:
            r.close(why)
        for c in [c for c in CONNS.values() if c.session == sid]:
            c.close(why)


def scope_removed(sid, value):
    """The user took an entry out of the session's scope: what's approved on it goes too."""
    kind = core.SCOPES.get("ssh")
    with LOCK:
        for w in report():
            if w["session"] == sid and (same(w["target"], value) or kind and kind.covers(value, w["target"])):
                revoke(w["id"])


def shutdown():
    """The broker is leaving: its sockets close with it, the commands it runs wouldn't."""
    for sid in list(core.SESSIONS):
        end_session(sid, "the broker stopped")


def revoke(wid):
    """The user ends a window, or takes back one approved at launch that hasn't started."""
    with LOCK:
        w = WINDOWS.get(wid)
        if w is not None:
            end_window(w, "revoked", "revoked by you")
            return w.target
        for sid, targets in ADVANCE.items():
            for target, (i, seconds) in list(targets.items()):
                if i == wid:
                    del targets[target]
                    note(sid, f"window on ssh:{target}, {fmt_secs(seconds)}", target, "revoked",
                         "revoked by you before it started")
                    return target
    raise BrokerError(f"no window {wid} (apod broker windows lists them)")


def report():
    """The open windows, and those approved at launch that haven't started, for /state."""
    with LOCK:
        return [{"id": w.id, "session": w.session, "target": w.target, "seconds": w.seconds, "left": int(w.left()),
                 "open": len(w.uses), "started": True} for w in WINDOWS.values()] + \
            [{"id": i, "session": sid, "target": t, "seconds": n, "left": n, "open": 0, "started": False}
             for sid, ts in ADVANCE.items() for t, (i, n) in ts.items()]


# ---------------------------------------------------------------------------------------------
# Approving

def launch(sess, entries, s):
    """--elevate TARGET[=TIME] at launch: each target goes in the scope (it may ask); returns
    {target: seconds} for those with a time."""
    advance = {}
    for e in entries:
        value, eq, t = e.partition("=")
        try:
            if not value.startswith("ssh:"):
                raise BrokerError("a target is ssh:USER@HOST or ssh:HOST")
            seconds = window_time(t, s) if eq else None
            target, mark = find(value, s)
            if not sshhost.lookup_keys(mark.name):
                raise BrokerError(f"your known_hosts has no host key for {mark.name}: connect to it once from the host")
        except BrokerError as ex:
            raise BrokerError(f"--elevate {e}: {ex}") from None
        sess.set_entry("ssh", target)
        if seconds:
            advance[target] = seconds
    return advance


def launched(sess, advance):
    """The session is up: what --elevate approved in advance waits for its first login."""
    if advance:
        with LOCK:
            ADVANCE[sess.id] = {t: (next(core.COUNTER), n) for t, n in advance.items()}
        for t, n in advance.items():
            note(sess.id, f"window on ssh:{t}, {fmt_secs(n)}", t, "approved at launch", "starts at the first login, once")


def open_window(sess, target, seconds, by):
    with LOCK:
        if core.SESSIONS.get(sess.id) is not sess:
            raise BrokerError("the session ended")
        w = Window(sess, target, seconds, by)
        WINDOWS[w.id] = w
        note(sess.id, f"window on ssh:{target}, {fmt_secs(seconds)}", target, "started", by)
    watch()
    return w


def current(sess, targets, start=True):
    """The session's open window on one of TARGETS, or (start) the one approved at launch, started
    now. None: it has to ask."""
    with LOCK:
        for w in WINDOWS.values():
            if w.session == sess.id and any(same(w.target, t) for t in targets) and boottime() < w.end:
                return w
        mine = ADVANCE.get(sess.id) or {}
        t = next((a for t in targets for a in mine if same(a, t)), None) if start else None
        return open_window(sess, t, mine.pop(t)[1], "approved at launch") if t else None


def attach(w, use):
    """Put a connection or a run under a window; False if it ended meanwhile."""
    with LOCK:
        if w.over or boottime() >= w.end:
            return False
        use.window = w
        w.uses.add(use)
        if w.warned:
            use.tell(f"the approval for ssh:{w.target} ends in {fmt_secs(w.left())}: this connection then closes")
        return True


def visible(text, limit=500):
    """Text from the pod, on one line, whatever can't be seen written as an escape."""
    out = "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in str(text or ""))
    return out if len(out) <= limit else out[:limit] + "…"


def plain_char(c):
    """Whether a character shows, in one terminal column. One that takes two (East Asian) or none
    (combining) would put the UI's lines out of step, and part of a command out of sight."""
    return c.isascii() and c.isprintable() or (
        c.isprintable() and unicodedata.category(c)[0] != "M" and unicodedata.east_asian_width(c) not in "WF"
        and c not in "\u1160\u2800\uffa0")  # printable, says Unicode, but blank


def show_arg(a):
    """An argument as a shell would take it, with nothing invisible in it."""
    if all(map(plain_char, a)):
        return shlex.quote(a)
    esc = {"\\": "\\\\", "'": "\\'"}
    return "$'" + "".join(esc.get(c) or (c if plain_char(c) else c.encode("unicode_escape").decode()) for c in a) + "'"


def quote_remote(argv):
    """The argument list as one command line for the remote user's login shell (sh, bash, zsh, ksh):
    every argument in single quotes, so none of it is a pattern, an alias or a keyword there."""
    return " ".join("'" + a.replace("'", "'\"'\"'") + "'" for a in argv)


def ask(sess, req, info, waiting=None):
    """Ask the user for a run ("once" or a window) or a window. Returns (decision, seconds, event):
    decision "once", "window", or None when it's refused."""
    ev = core.new_event(sess, req)
    ev["elevate"] = info
    in_scope = any(sess.in_scope(t) for t in req.targets)
    ev["reason"] = "a privileged target: approved each time" + ("" if in_scope else "; not in this session's scope")
    how = seconds = None
    if denied(sess):
        ev.update(decision="denied", reason=f"never allowed: {ACTION}")
    else:
        p = core.wait_for_user(sess, ev, waiting)
        if p is None:
            pass  # rejected or timed out: the event says so
        elif p.decision == "deny":
            ev["decision"] = "denied by you"
        else:
            how, seconds = p.decision, p.seconds
            ev["decision"] = "approved (once)" if how == "once" else f"approved ({fmt_secs(seconds)} window)"
    core.log_event(ev)
    return how, seconds, ev


def denied(sess):
    _, deny = sess.rules()
    return any(core.matches(a, core.HARD_DENY + deny) for a in (ACTION, "ssh:connect", "ssh:login"))


def check_decision(ev, how, text):
    """core.decide's rules for a request about a privileged target. Returns the window's seconds."""
    info = ev["elevate"]
    if how in ("session", "identity"):
        raise BrokerError(f"ssh:{info['target']} is a privileged target: it can't be allowed for the {how}, only "
                          + ("once or " if info["kind"] == "run" else "") + "for a limited time (--for TIME)")
    if how == "once" and info["kind"] != "run":
        raise BrokerError(f"request {ev['id']} is for a login, which can't be limited to one use: allow it for a "
                          f"limited time (--for {fmt_secs(info['seconds'])}), or deny it")
    if how == "window":
        s = settings()
        return window_time(text, s) if text is not None else min(info["seconds"], s.max)
    return None


def waiting_msg(ev):
    info = ev["elevate"]
    t = fmt_secs(info["seconds"])
    return (f"`{ev['request']}` needs the user's approval. Waiting up to {core.ASK_TIMEOUT}s. On the host: "
            + (f"apod broker allow {ev['id']} (this command) or " if info["kind"] == "run" else "")
            + f"apod broker allow {ev['id']} --for {t}, apod broker deny {ev['id']}, or apod broker ui")


def request_for(target, text, kind, s, seconds=None, **info):
    req = Request("ssh", text)
    req.actions, req.targets = [ACTION], [("ssh", target)]
    user, _, host = target.rpartition("@")
    return req, {"kind": kind, "target": target, "user": user, "host": host, "seconds": seconds or s.default,
                 "max": s.max, **info}


# ---------------------------------------------------------------------------------------------
# The pod's own logins (ssh.py's agent)

def login(sess, user, hops, sig):
    """Judge a login the pod asks the broker's agent to sign: as USER, over HOPS (the host keys bound
    to the agent connection, the destination's last), its session's key exchange signed SIG.
    None: not privileged, the scope decides; else whether to sign."""
    s = settings()
    if not s.marks:
        return None
    dest = hops[-1]
    keys = {m: sshhost.lookup_keys(m.name) for m in s.marks}
    with LOCK:
        conn = next((c for c in CONNS.values() if c.session == sess.id and not c.closed and c.kex.sig
                     and c.kex.sig == sig and c.kex.hostkey == dest), None)
    who = visible(user, 80)

    def refuse(where, why):
        req = Request("ssh", f"ssh login as {who} to {where}")
        req.actions, req.targets = [ACTION], [("ssh", f"{who}@{where}")]
        ev = core.new_event(sess, req)
        ev.update(decision="rejected", reason=why, elevate={"kind": "note", "target": f"{who}@{where}"})
        core.log_event(ev)
        return False

    for hop in hops[:-1]:
        m = next((m for m in s.marks if hop in keys[m] and m.covers(user)), None)
        if m:
            return refuse(m.name, f"through an agent forwarded to {m.name}, a privileged target ({m})")
    mine = [m for m in s.marks if m.covers(user)
            and (dest in keys[m] or (conn and same_place(conn, *sshhost.resolve(m.name)[:2])))]
    if not mine:
        fp = sshhost.fingerprint(dest)
        blind = next((m for m in s.marks if m.covers(user) and not keys[m]), None)
        if blind:
            return refuse(f"key:{fp}", f"your known_hosts has no host key for {blind.name}, so this could be the "
                                       f"privileged target {blind}: connect to {blind.name} once from the host")
        files = [f for m in s.marks for f in sshhost.resolve(m.name)[2]]
        named = any(e.rpartition("@")[2].lower() == f"key:{fp}".lower() for e in sess.entries("ssh"))
        if not named and not sshhost.known_blob(dest, files):
            return refuse(f"key:{fp}", "a host key your known_hosts doesn't have, which could be a privileged "
                                       "target's: connect to that host once from the host")
        return None
    if len(hops) > 1:
        return refuse(mine[0].name, f"through a forwarded agent, to a privileged target ({mine[0]})")
    here = [m for m in mine if conn and same_place(conn, *sshhost.resolve(m.name)[:2])]
    if not here:
        return refuse(mine[0].name, f"{mine[0]} is a privileged target, and this login isn't on a connection the broker "
                                    f"carries straight to it, which it could close in time (no ProxyJump, ControlMaster "
                                    f"on another host or [ssh] proxy = false). apod-elevate run works without one")
    account = re.split(r"[:/]", user, maxsplit=1)[0].strip()  # plain_user, its case kept
    targets = [f"{spelled(account, here)}@{m.name}" for m in here]
    if denied(sess):
        return refuse(here[0].name, f"never allowed: {ACTION}")
    if conn.window is not None and any(same(conn.window.target, t) for t in targets):
        return not conn.expired()  # another key, on a connection that's approved already
    w, text = current(sess, targets), f"ssh login as {who} to {here[0].name}"
    if w:
        req = Request("ssh", text)
        req.actions, req.targets = [ACTION], [("ssh", w.target)]
        ev = core.new_event(sess, req)
        ev.update(decision=f"allowed ({fmt_secs(w.left())} left)", elevate={"kind": "note", "target": w.target})
        core.log_event(ev)
    else:
        how, seconds, _ = ask(sess, *request_for(targets[0], text, "login", s))
        if how != "window":
            return False
        w = open_window(sess, targets[0], seconds, "approved by you")
    conn.login = True
    return attach(w, conn) and not conn.closed


def signed(sess, hostkey, sig):
    """The scope let an ordinary login through: note it on the connection it's on, if the broker
    carries that (not before: one that's refused is no login)."""
    with LOCK:
        for c in CONNS.values():
            if c.session == sess.id and c.kex.sig and c.kex.sig == sig and c.kex.hostkey == hostkey:
                c.login = True


def reachable(sess, host, port):
    """Where a connection to HOST:PORT (as the pod's ssh has them) goes when an open window is on
    that host, so that it needs no approval of its own: (address, port), else None."""
    with LOCK:
        names = {w.target.rpartition("@")[2] for w in WINDOWS.values() if w.session == sess.id}
    for n in names:
        addr, p, _, _ = sshhost.resolve(n)
        if host.lower() in (n.lower(), addr.lower()) and port in ("22", str(p)):
            return addr, p
    return None


def carry(sess, addr, port, pod, up):
    """Register a connection the broker carries for a pod."""
    c = Conn(sess, addr, port, pod, up)
    with LOCK:
        CONNS[c.id] = c
    watch()
    return c


def drop(conn):
    with LOCK:
        CONNS.pop(conn.id, None)
        for w in WINDOWS.values():
            w.uses.discard(conn)
        conn.close()


# ---------------------------------------------------------------------------------------------
# apod-elevate, in the pod

class Out:
    """The answer to apod-elevate: JSON lines, as gh's (stdout, stderr, the exit status)."""

    def __init__(self, h):
        self.h, self.lock, self.broken = h, threading.Lock(), False
        h.send_response(200)
        h.send_header("Content-Type", "application/x-ndjson")
        h.send_header("Connection", "close")
        h.end_headers()

    def send(self, obj):
        with self.lock:
            try:
                if not self.broken:
                    self.h.wfile.write((json.dumps(obj) + "\n").encode())
                    self.h.wfile.flush()
            except (OSError, ValueError):  # ValueError: a late notice, once the answer is closed
                self.broken = True
        return not self.broken

    def data(self, stream, b):
        return self.send({"t": stream, "d": base64.b64encode(b).decode()})

    def msg(self, text):
        return self.data("err", f"apod-elevate: {text}\n".encode())

    def done(self, code, text=None):
        if text:
            self.msg(text)
        self.send({"t": "exit", "code": code})

    def gone(self):
        """Whether the client hung up: it has nothing more to say, so what's readable is the end."""
        try:
            return self.broken or bool(select.select([self.h.connection], [], [], 0)[0]
                                       and self.h.connection.recv(1, socket.MSG_PEEK) == b"")
        except OSError:
            return True


def refusal(ev):
    return f"{ev['decision']}: `{ev['request']}`" + (f": {ev['reason']}" if ev["decision"] in ("denied", "rejected") else "")


def handle_request(h, sess, method):
    """POST /elevate/request {target, for, reason}: a window."""
    r = json.loads(core.read_body(h, 1 << 20))
    out = Out(h)
    try:
        s = settings()
        target, _ = find(str(r.get("target") or ""), s)
        seconds = window_time(r.get("for"), s)
        w = current(sess, [target], start=False)
        if w:
            return out.done(0, f"ssh:{target} is already approved, for another {fmt_secs(w.left())}")
        ahead = next((n for t, (_, n) in dict(ADVANCE.get(sess.id) or {}).items() if same(t, target)), None)
        if ahead:
            return out.done(0, f"ssh:{target} was approved at launch, for {fmt_secs(ahead)}: that "
                               f"starts at the first login or run")
        how, seconds, ev = ask(sess, *request_for(target, f"{fmt_secs(seconds)} as {target.rpartition('@')[0]} on "
                                                          f"{target.rpartition('@')[2]}, any command", "window", s,
                                                  seconds, why=visible(r.get("reason"))),
                               waiting=lambda ev: out.msg(waiting_msg(ev)))
        if how != "window":
            return out.done(1, refusal(ev))
        open_window(sess, target, seconds, "approved by you")
        out.done(0, f"ssh:{target} is approved for {fmt_secs(seconds)}, from now. Connections to it close then")
    except BrokerError as e:
        out.done(1, str(e))


def handle_status(h, sess, method):
    """GET /elevate/status: the targets, and what's approved now."""
    try:
        s = settings()
    except BrokerError as e:
        return core.send_text(h, str(e), 200)
    mine = [w for w in report() if w["session"] == sess.id]
    lines = [f"privileged targets: {', '.join(map(str, s.marks)) or 'none'} (a window: {fmt_secs(s.default)} unless you "
             f"say, {fmt_secs(s.max)} at most)"]
    lines += [f"ssh:{w['target']}: " + (f"approved, {fmt_secs(w['left'])} left" if w["started"] else
                                        f"approved at launch for {fmt_secs(w['seconds'])}, from the first login or run")
              for w in mine] or ["nothing approved now"]
    core.send_text(h, "\n".join(lines), 200)


def handle_run(h, sess, method):
    """POST /elevate/run {target, argv, timeout, reason}: one command, run by the broker."""
    r = json.loads(core.read_body(h, 1 << 20))
    out = Out(h)
    try:
        s = settings()
        target, mark = find(str(r.get("target") or ""), s)
        argv = r.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0]:
            raise BrokerError("no command to run")
        try:
            size = len(quote_remote(argv).encode())
        except UnicodeEncodeError:
            raise BrokerError("the command isn't valid UTF-8") from None
        if "\0" in "".join(argv):
            raise BrokerError("the command has a NUL character in it")
        if size > LONGEST_COMMAND:
            raise BrokerError(f"the command is too long to be read before it's approved ({size} bytes, "
                              f"{LONGEST_COMMAND} at most): put a script on the host")
        timeout = min(RUN_TIMEOUT, s.max) if r.get("timeout") is None else parse_time(r["timeout"], "timeout")
        if timeout > s.max:
            raise BrokerError(f"timeout {fmt_secs(timeout)} is over {fmt_secs(s.max)} ([elevate] max in config.toml)")
        keys = sshhost.lookup_keys(mark.name)
        if not keys:
            raise BrokerError(f"the host's known_hosts has no host key for {mark.name}: the user has to connect to it once "
                              f"from the host")
        user, _, host = target.rpartition("@")
        text = f"run as {user} on {host}: {' '.join(map(show_arg, argv))}"
        req, info = request_for(target, text, "run", s, command=" ".join(map(show_arg, argv)), timeout=timeout,
                                why=visible(r.get("reason")))
        if denied(sess):
            raise BrokerError(f"never allowed: {ACTION}")
        blobs = [base64.b64decode(b) for b in (sess.cfg.get("ssh") or {}).get("blobs", [])]
        if not {base64.b64encode(b).decode() for b in blobs} & core.agent_keys():
            ev = core.new_event(sess, req)
            ev.update(decision="not run", elevate=dict(info, kind="note"))
            core.log_event(ev)
            return out.done(1, core.outcome(sess, ev, {
                "by": "ssh", "refused": "key-not-loaded", "where": "host", "pod_can_fix": False,
                "cause": "the key isn't loaded in the broker's ssh-agent (its lifetime ended, or the broker restarted)",
                "fix": "apod broker keys", "then": "tell the agent to retry it"}))
        w = current(sess, [target])
        if w:
            ev = core.new_event(sess, req)
            ev.update(decision=f"allowed ({fmt_secs(w.left())} left)", elevate=dict(info, kind="note"))
            core.log_event(ev)
        else:
            how, seconds, ev = ask(sess, req, info, waiting=lambda ev: out.msg(waiting_msg(ev)))
            if how is None:
                return out.done(1, refusal(ev))
            if how == "window":
                w = open_window(sess, target, seconds, "approved by you")
        if out.gone():
            ended(ev, None, "not run: the pod stopped waiting")
            return
        code, why = execute(sess, target, mark, argv, blobs, keys, timeout, w, out)
        ended(ev, code, why)
        out.done(code, f"{why}: the connection was closed (what it started there may still be running)" if why else None)
    except BrokerError as e:
        out.done(1, str(e))


def ended(ev, code, why):
    """How a run went, on its event and as a record of its own in the log."""
    ev["exit"] = code
    if why:
        ev["reason"] = why
    try:
        with core.LOGF.open("a") as f:
            f.write(json.dumps({"id": ev["id"], "session": ev["session"], "ts": core.now(), "run": "ended",
                                "exit": code, "why": why or ""}) + "\n")
    except OSError:
        pass


def ssh_command(user, mark, blobs, keys, work):
    """The ssh command line for one run: nothing from any ssh config but where the target is, the
    session's keys only, the target's known host keys only, no forwarding, no shared connection."""
    host, port, _, _ = sshhost.resolve(mark.name)

    def line(blob):
        return f"{Reader(blob).string().decode()} {base64.b64encode(blob).decode()}\n"
    with open(f"{work}/known_hosts", "w") as f:
        f.writelines(f"target {line(b)}" for b in sorted(keys))
    ids = []
    for i, b in enumerate(blobs):
        with open(f"{work}/key{i}.pub", "w") as f:
            f.write(line(b))
        os.chmod(f"{work}/key{i}.pub", 0o600)
        ids += ["-i", f"{work}/key{i}.pub"]
    opts = {"BatchMode": "yes", "IdentityAgent": core.AGENT, "IdentitiesOnly": "yes",
            "PreferredAuthentications": "publickey", "StrictHostKeyChecking": "yes", "HostKeyAlias": "target",
            "UserKnownHostsFile": f"{work}/known_hosts", "GlobalKnownHostsFile": "/dev/null", "UpdateHostKeys": "no",
            "ControlMaster": "no", "ControlPath": "none", "ForwardAgent": "no", "ForwardX11": "no",
            "ClearAllForwardings": "yes", "PermitLocalCommand": "no", "ConnectTimeout": "20",
            "ServerAliveInterval": "15", "LogLevel": "ERROR"}
    return ["ssh", "-F", "none", "-T", "-n", *ids, *itertools.chain(*(("-o", f"{k}={v}") for k, v in opts.items())),
            "-p", str(port), "-l", user, "--", host]


def execute(sess, target, mark, argv, blobs, keys, timeout, w, out):
    """Run the command. Returns (exit status, why the broker ended it or None)."""
    (core.BDIR / "tmp").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=core.BDIR / "tmp") as work:
        cmd = [*ssh_command(target.rpartition("@")[0], mark, blobs, keys, work), quote_remote(argv)]
        if shutil.which("timeout"):  # so that it ends even if the broker is killed
            cmd = ["timeout", "--foreground", "-k", "5", str(timeout + 5), *cmd]
        env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}
        with LOCK:  # started and registered at once: a window that ends in between ends it too
            if core.SESSIONS.get(sess.id) is not sess:
                return 1, "the session ended"
            if w and (w.over or boottime() >= w.end):
                return 124, "the approval's time was up"
            try:
                p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=env, cwd=work, start_new_session=True)
            except OSError as e:
                raise BrokerError(f"can't run ssh: {e}") from None
            run = Run(sess.id, p, boottime() + timeout, w, out.msg)
            RUNS.add(run)
            if w and not attach(w, run):
                run.close("the approval's time was up")
        watch()

        def pump(src, name):
            for chunk in iter(lambda: src.read1(65536), b""):
                if not out.data(name, chunk):
                    run.close("the pod hung up")
                    break
        ts = [threading.Thread(target=pump, args=a, daemon=True) for a in ((p.stdout, "out"), (p.stderr, "err"))]
        try:
            for t in ts:
                t.start()
            while p.poll() is None:
                if out.gone():
                    run.close("the pod hung up")
                try:
                    p.wait(0.5)
                except subprocess.TimeoutExpired:
                    pass
            for t in ts:
                t.join(10)
        finally:
            with LOCK:
                RUNS.discard(run)
                if run.window:
                    run.window.uses.discard(run)
        if run.why:
            return 124, run.why
        return p.returncode if p.returncode >= 0 else 128 - p.returncode, None


def handle_notices(h, sess, method):
    """GET /ssh-conn/ID: what the broker has to say about a connection (its window's end), a line at
    a time, until it closes. apod-ssh-connect shows it on ssh's stderr."""
    c = CONNS.get(h.path.rpartition("/")[2])
    if c is None or c.session != sess.id:
        return core.send_text(h, "no such connection", 404)
    h.send_response(200)
    h.send_header("Content-Type", "text/plain; charset=utf-8")
    h.send_header("Connection", "close")
    h.end_headers()
    for text in iter(c.notices.get, None):
        h.wfile.write(f"apod broker: {text}\n".encode())
        h.wfile.flush()


ROUTES = [("POST", "/elevate/run", handle_run), ("POST", "/elevate/request", handle_request),
          ("GET", "/elevate/status", handle_status), ("GET", "/ssh-conn", handle_notices)]


def describe(sess):
    """For the agent: what this pod's privileged targets are and how to use them ("" for none)."""
    try:
        s = settings()
    except BrokerError as e:
        return f"ssh: every login is refused until this is fixed: {e}"
    if not s.marks:
        return ""
    text = (f"Privileged ssh targets ({', '.join(map(str, s.marks))}; root on those hosts too): being in scope only means "
            f"you may ask. `apod-elevate run ssh:USER@HOST --reason WHY -- COMMAND ARGS...` runs one command there once the "
            f"user approves it (no input; no shell, unless you run one: sh -c '...'). `apod-elevate request ssh:USER@HOST "
            f"--for {fmt_secs(s.default)} --reason WHY` asks for a time ({fmt_secs(s.max)} at most) during which ssh logs in; "
            f"at its end, open connections are closed. Prefer run. `apod-elevate status` shows what's approved. Leave nothing "
            f"there that would outlive the approval (keys, cron jobs, background processes).")
    for w in report():
        if w["session"] == sess.id:
            text += (f" Approved now: ssh:{w['target']}, {fmt_secs(w['left'])} left." if w["started"] else
                     f" Approved at launch: ssh:{w['target']} for {fmt_secs(w['seconds'])}, from your first login or run, "
                     f"once: start it when you're ready to use it.")
    return text
