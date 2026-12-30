"""Where apod keeps its files, decided in one place.

apod (through `apod-broker paths --json`), identities.py, the broker, its extensions and the tests ask
here; nothing else builds a path in apod's folders by hand. Like identities.py, this module uses the
standard library only and imports nothing of apod's.

The layout follows the XDG Base Directory specification, on macOS too:

    config   $APOD_CONFIG_DIR, else ${XDG_CONFIG_HOME:-~/.config}/apod       what you write; versionable
             config.toml, roles.toml, extensions/, identities/NAME.toml,
             identities/NAME.google-credentials.json, presets/NAME.toml,
             images/Containerfile.NAME (apod images)
    data     $APOD_DATA_DIR, else ${XDG_DATA_HOME:-~/.local/share}/apod      what you'd back up
             identities/NAME/home/ (a pod's $HOME), worklog/<session>/
    state    $APOD_STATE_DIR, else ${XDG_STATE_HOME:-~/.local/state}/apod    what the tools write
             history.jsonl, broker/ (log.jsonl, grants.json, sessions/<id>.json, broker.log,
             gh-api/, home/, tmp/), selinux
    runtime  $APOD_RUNTIME_DIR, else $XDG_RUNTIME_DIR/apod, else $TMPDIR/apod-$UID: sockets only,
             mode 0700, gone at logout: admin.sock, agent.sock, sessions/<id>/ (what a pod
             mounts: broker.sock...), ssh-NAME-PID.sock
"""
import json
import os
import re
import stat
import tomllib
import sys
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# ssh-add -t: seconds, or 30m, 4h, 1h30m...; its largest is INT_MAX seconds
TTL = re.compile(r"(?:[0-9]+[smhdwSMHDW])*[0-9]*", re.ASCII)
TTL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
MAX_TTL = 2**31 - 1


def check_ttl(ttl, where):
    """A TTL setting as ssh-add -t takes it (a bare number of seconds gets "s"); PathError,
    naming `where`, for one it wouldn't take."""
    if isinstance(ttl, int) and not isinstance(ttl, bool):
        ttl = str(ttl)  # seconds
    secs = ttl_seconds(ttl) if isinstance(ttl, str) else 0
    if not 0 < secs <= MAX_TTL:
        raise PathError(f"{where} is {ttl!r}: use seconds or a time like 30m, 4h, 1d or 1h30m, "
                        f"from 1 second to {MAX_TTL} seconds (ssh-add -t; 0 would never expire)")
    return ttl + "s" if ttl.isdigit() else ttl


def ttl_seconds(ttl):
    """A time as ssh-add -t reads it, in seconds; 0 for one it wouldn't take."""
    if not ttl or not TTL.fullmatch(ttl):
        return 0
    return sum(int(n) * TTL_UNITS[u.lower()] for n, u in re.findall(r"([0-9]+)([smhdwSMHDW])", ttl)) + \
        int(re.search(r"[0-9]*$", ttl).group() or 0)
COMMANDS = ("new", "resume", "history", "ps", "vnc", "identities", "presets", "token", "google-auth", "selinux",
            "broker", "gh", "images")


class PathError(Exception):
    pass


def _home(env):
    return Path(env.get("HOME") or Path.home())


def _dir(env, own, xdg, default):
    """$own, else $xdg/apod (only an absolute one counts, as the XDG specification says), else
    ~/default/apod."""
    if env.get(own):
        if not os.path.isabs(env[own]):
            raise PathError(f"{own} is a relative path ({env[own]}): give an absolute one")
        return Path(env[own])
    x = env.get(xdg, "")
    return (Path(x) if os.path.isabs(x) else _home(env) / default) / "apod"


def runtime_dir(env):
    """$APOD_RUNTIME_DIR, else $XDG_RUNTIME_DIR/apod, else $TMPDIR/apod-$UID (see ensure_private)."""
    if env.get("APOD_RUNTIME_DIR"):
        return _dir(env, "APOD_RUNTIME_DIR", "", "")
    if os.path.isabs(env.get("XDG_RUNTIME_DIR", "")):
        return Path(env["XDG_RUNTIME_DIR"]) / "apod"
    return Path(env.get("TMPDIR") or "/tmp") / f"apod-{os.getuid()}"


def ensure_private(d):
    """Create folder d (mode 0700) if it's missing, and refuse one that isn't a folder of yours
    with mode 0700: in a shared $TMPDIR, another user could have made it first."""
    d = Path(d)
    if not os.path.lexists(d):
        d.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode):
        raise PathError(f"apod's runtime folder {d} isn't a folder (a symlink, or a file): remove it, or set "
                        f"APOD_RUNTIME_DIR")
    if st.st_uid != os.getuid():
        raise PathError(f"apod's runtime folder {d} belongs to someone else (uid {st.st_uid}): set APOD_RUNTIME_DIR "
                        f"(or XDG_RUNTIME_DIR) to a folder of yours")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise PathError(f"apod's runtime folder {d} has mode {stat.S_IMODE(st.st_mode):04o}, not 0700: chmod 700 {d}")
    return d


def name_error(name):
    """Why NAME can't be an identity's name, or None."""
    if not NAME.fullmatch(name or ""):
        return f"{name!r} isn't an identity name: letters, digits, '.', '_' and '-', starting with a letter or digit"
    if name in COMMANDS:
        return f"'{name}' is an apod command, not an identity name"
    if name.endswith(".google-credentials"):
        return f"'{name}' ends in .google-credentials, which names an identity's Google OAuth client"
    return None


class Layout:
    """apod's folders and files for an environment (os.environ by default)."""

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.env = env
        self.config = _dir(env, "APOD_CONFIG_DIR", "XDG_CONFIG_HOME", ".config")
        self.data = _dir(env, "APOD_DATA_DIR", "XDG_DATA_HOME", ".local/share")
        self.state = _dir(env, "APOD_STATE_DIR", "XDG_STATE_HOME", ".local/state")
        self.runtime = runtime_dir(env)
        self.config_file = self.config / "config.toml"
        self.extensions = self.config / "extensions"
        self.worklog = self.data / "worklog"
        self.history = self.state / "history.jsonl"
        self.broker = self.state / "broker"
        self.selinux = self.state / "selinux"
        self.identities = self.config / "identities"
        self.homes = self.data / "identities"  # <identity>/home: each identity's
        self.presets = self.config / "presets"
        self.images = self.config / "images"
        self.guarded = [("apod's config folder", self.config), ("apod's data folder", self.data),
                        ("apod's state folder", self.state), ("apod's runtime folder", self.runtime)]
        self.roles = self.config / "roles.toml"
        self.log = self.broker / "log.jsonl"              # every request the broker decided
        self.daemon_log = self.broker / "broker.log"       # the broker's own output
        self.grants = self.broker / "grants.json"          # approvals saved for identities
        self.sessions_state = self.broker / "sessions"     # <id>.json: each session's saved state
        self.sessions_run = self.runtime / "sessions"      # <id>/: each session's folder, mounted in its pod
        self.admin_sock = self.runtime / "admin.sock"
        self.agent_sock = self.runtime / "agent.sock"      # the broker's ssh-agent
        # Read-only mounts that are fine although they're in a guarded folder: these, and an
        # identity's Claude transcripts (<identity>/home/.claude/projects in a folder of
        # transcripts_in). The config folder is, but for what's in `secret`: the identities and
        # presets, whose [pod.env] may hold tokens, and the identities' Google clients.
        self.readable = [self.worklog, self.history, self.log, self.config]
        self.secret = [self.identities, self.presets]
        self.transcripts_in = [self.homes]

    def ensure_runtime(self):
        """The runtime folder, made (mode 0700) if it's missing; PathError if it isn't private
        (ensure_private)."""
        return ensure_private(self.runtime)

    def identity_names(self):
        """The identities there are, by name."""
        p = self.identities
        names = [f.name[:-5] for f in sorted(p.glob("*.toml")) if f.is_file()]
        return [n for n in names if not name_error(n)]

    def identity(self, name, pid=None):
        """An identity's paths (whether or not it exists): its settings file, its home, its Google
        OAuth client, its per-run ssh-agent socket (with pid). Raises PathError for a name that
        can't be an identity's."""
        why = name_error(name)
        if why:
            raise PathError(why)
        p = self.identities
        return {"name": name, "file": p / f"{name}.toml", "home": self.homes / name / "home",
                "google_credentials": p / f"{name}.google-credentials.json",
                "exists": (p / f"{name}.toml").is_file(), "ssh_agent_dir": self.runtime,
                **({"ssh_agent_sock": self.runtime / f"ssh-{name}-{pid}.sock",
                    "ssh_agent_mount": self.runtime / f"ssh-{name}-{pid}.sock"} if pid else {})}

    def preset_names(self):
        """The presets there are, by name."""
        if not self.presets.is_dir():
            return []
        return [f.name[:-5] for f in sorted(self.presets.glob("*.toml")) if f.is_file() and NAME.fullmatch(f.name[:-5])]

    def preset_file(self, name):
        """A preset's file, presets/NAME.toml in the config folder, whether or not it exists.
        Raises PathError for a name that can't be a preset's."""
        if not NAME.fullmatch(name or ""):
            raise PathError(f"{name!r} isn't a preset name: letters, digits, '.', '_' and '-', starting with a "
                            f"letter or digit")
        return self.presets / f"{name}.toml"

    def read_config(self):
        """config.toml's tables, {} without the file. PathError for one that can't be read."""
        try:
            return tomllib.loads(self.config_file.read_text()) if self.config_file.is_file() else {}
        except (OSError, ValueError) as e:  # ValueError: TOMLDecodeError, UnicodeDecodeError
            raise PathError(f"{self.config_file}: {e}")

    def key_ttl(self, kind=None, ttl=None, where=None):
        """How long a key stays in an ssh-agent (ssh-add -t); see key_ttl_from."""
        return self.key_ttl_from(kind, ttl, where)[0]

    def key_ttl_from(self, kind=None, ttl=None, where=None, use_env=True):
        """(ttl, where it was set) for a key of type `kind` (an extension's table name, such as
        git-sign, or ssh-agent): $APOD_SSH_TTL (unless not use_env: the broker, whose environment
        is that of whichever run started it, leaves it to the run), else `ttl` (the identity's own
        [KIND] ttl, set at `where`), else ttl in config.toml's [KIND] table, else in its [keys]
        table, else 4h. A bare number is seconds ("600s" is returned). Raises PathError for a
        value ssh-add wouldn't take."""
        env = self.env.get("APOD_SSH_TTL") if use_env else None
        if env:
            return check_ttl(env, "$APOD_SSH_TTL"), "$APOD_SSH_TTL"
        if ttl is not None and ttl != "":
            return check_ttl(ttl, where or f"[{kind}] ttl"), where or f"[{kind}] ttl"
        data = self.read_config()
        for table in ([kind] if kind else []) + ["keys"]:
            t = data.get(table)
            if isinstance(t, dict) and "ttl" in t:
                w = f"{self.config_file}: [{table}] ttl"
                return check_ttl(t["ttl"], w), w
        return "4h", "default"

    def as_json(self, identity=None, pid=None):
        def s(v):
            return {k: s(x) for k, x in v.items()} if isinstance(v, dict) else str(v) if isinstance(v, Path) else v
        out = {k: getattr(self, k) for k in (
            "config", "data", "state", "runtime", "config_file", "roles", "extensions",
            "identities", "presets", "images", "worklog", "history", "broker", "selinux", "log", "grants", "sessions_state",
            "sessions_run", "admin_sock", "agent_sock")}
        out["all_identities"] = {n: self.identity(n) for n in self.identity_names()}
        out["all_presets"] = {n: self.preset_file(n) for n in self.preset_names()}
        if identity is not None:
            out["identity"] = self.identity(identity, pid)
        return s(out)


def layout(env=None):
    return Layout(env)


USAGE = ("usage: apod-broker paths [--json] [--identity NAME [--pid PID]]\n"
         "       apod-broker paths --check-name NAME | --ensure-runtime | --key-ttl [--type KIND] [--ttl TTL --from WHERE]")


def main(argv):
    """apod-broker paths: where apod's files are. --json for apod, with your settings (settings.py); --check-name NAME says why NAME
    can't be an identity's (exit 2); --ensure-runtime makes the runtime folder (exit 2 if it isn't
    private); --key-ttl prints how long keys stay in an agent (exit 2 if the setting is invalid):
    those of type KIND (--type), with the identity's own setting TTL, set at WHERE (an empty TTL:
    none). --key-ttl-from prints, after a tab, where the value was set."""
    js, identity, pid, it = False, None, None, iter(argv)
    ttlq = None
    try:
        for a in it:
            if a == "--json":
                js = True
            elif a == "--identity":
                identity = next(it)
            elif a == "--pid":
                pid = next(it)
            elif a == "--check-name":
                why = name_error(next(it))
                if why:
                    print(f"apod: {why}", file=sys.stderr)
                    return 2
                return 0
            elif a in ("--key-ttl", "--key-ttl-from"):
                ttlq = {"from": a == "--key-ttl-from"}
            elif a == "--type" and ttlq is not None:
                ttlq["kind"] = next(it)
            elif a == "--ttl" and ttlq is not None:
                ttlq["ttl"] = next(it)
            elif a == "--from" and ttlq is not None:
                ttlq["where"] = next(it)
            elif a == "--ensure-runtime":
                layout().ensure_runtime()
                return 0
            else:
                raise StopIteration
        if ttlq is not None:
            ttl, where = layout().key_ttl_from(ttlq.get("kind"), ttlq.get("ttl"), ttlq.get("where"))
            print(f"{ttl}\t{where}" if ttlq["from"] else ttl)
            return 0
    except StopIteration:
        print(USAGE, file=sys.stderr)
        return 2
    except PathError as e:
        print(f"apod: {e}", file=sys.stderr)
        return 2
    try:
        lay = layout()
        out = lay.as_json(identity, pid)
    except PathError as e:
        print(f"apod: {e}", file=sys.stderr)
        return 2
    if js:
        import settings  # here: it imports this module
        print(json.dumps(dict(out, settings=settings.Settings(lay).as_json())))
        return 0
    for k in ("config", "data", "state", "runtime"):
        print(f"{k:<8} {out[k]}")
    for k in ("config_file", "roles", "extensions", "identities", "presets", "worklog", "history", "broker", "admin_sock"):
        if out[k] is not None:
            print(f"  {k:<12} {out[k]}")
    for n, p in out["all_identities"].items():
        print(f"  identity {n}: {p['file']}, home {p['home']}")
    if identity is not None:
        print(f"  identity {identity}: {out['identity']['file']}, home {out['identity']['home']}"
              + ("" if out["identity"]["exists"] else " (doesn't exist)"))
    return 0
