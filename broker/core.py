"""apod broker core: sessions, scope and levels, approvals, the audit log and the servers.

The broker runs on the host and does things for apod pods that would otherwise need credentials
in the pod. Each pod gets a session (an identity, a scope whose entries each have a level, and the
identity's allow and deny) and a socket directory mounted at /run/apod-broker. Providers (gh,
github, rad, git-sign, ssh, notify: all extensions) turn what a pod asks for into actions
("gh:pr create", "github:push branch", "git-sign:commit", "ssh:login") and targets (a repository,
a project, a host, a git identity). A request goes ahead when every target is in the session's
scope and each action is allowed by the level of the targets whose kind lists it (or by allow);
anything else waits for the user's approval (apod broker ui, apod broker allow) until it times
out. A role is a named set of default levels.
"""
import collections
import fcntl
import fnmatch
import http.client
import importlib
import importlib.util
import itertools
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import termios
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import desktopnotify
import herdr
import paths
import identities
import settings

# Where everything is: paths.py.
try:
    PATHS = paths.layout()
except paths.PathError as e:
    sys.exit(f"apod-broker: {e}")
CONFIG_DIR = PATHS.config      # config.toml, roles.toml, extensions/, identities/
ROOT = PATHS.state              # the folder that holds broker/, for older extensions
BDIR = PATHS.broker             # the broker's state: log, approvals, sessions' state, its home, tmp/
SDIR = PATHS.sessions_state     # <id>.json: each session's saved state, never in a pod's folder
RDIR = PATHS.sessions_run       # <id>/: each session's folder, mounted in its pod
RUNTIME = PATHS.runtime        # apod's runtime folder (private): sockets
ADMIN = PATHS.admin_sock
AGENT = PATHS.agent_sock        # the broker's own ssh-agent: keys for ssh, signing and rad
GRANTS = PATHS.grants
LOGF = PATHS.log
HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parent
ROLE_FILES = [CHECKOUT / "roles.toml", PATHS.roles]  # built-in, then yours (added to them)
SHIM = HERE / "pod-shim"
POD_DIR = "/run/apod-broker"
# How long a request waits for approval, in seconds (0: refused at once), as of the broker's start. A
# bad value doesn't keep the broker from starting: the default then, and each launch says so.
ASK_TIMEOUT, ASK_TIMEOUT_ERROR = settings.Settings(PATHS).get_or_default("broker", "ask_timeout")
if ASK_TIMEOUT_ERROR:
    ASK_TIMEOUT_ERROR += f"; requests wait {ASK_TIMEOUT}s until you fix it and run apod broker restart"
# An open apod broker ui that asks its terminal for desktop notifications says so each time it
# polls /state (about once a second); for this long after its last poll it counts as open.
TUI_FRESH = 5

# Scope kinds, keyed by prefix: an entry is written PREFIX:VALUE in an identity's scope list and
# --scope, a target is (PREFIX, VALUE). Core knows none; extensions declare theirs with
# scope_kind() (gh:, gh-project:, rad:, ssh:, git-local: are the shipped extensions'). "unscoped"
# targets are core's: they're in scope only once the user approves them for the session.
SCOPES = {}
GLOBAL_CONFIG = PATHS.config_file  # the extension tables shared by every identity
EXTENSIONS = PATHS.extensions      # the user's own extensions, *.py; a name here replaces a shipped one
SHIPPED_EXTENSIONS = CHECKOUT / "extensions"


class BrokerError(Exception):
    pass


class UnknownKind(BrokerError):
    """A scope entry of a kind no extension provides (not installed, or it failed to load)."""


LOCK = threading.RLock()
SESSIONS = {}   # id -> Session
SERVERS = {}    # id -> [servers]
PENDING = {}    # event id -> Pending
# Requests the broker let through that then failed for a reason only the user can fix (an
# outcome with pod_can_fix False): (session id, cause) -> the event. "Needs you" in the TUI.
NEEDS = {}
# When a TUI that sends desktop notifications ("seen"), or that shows "needs you" in its own
# Herdr app terminal ("status"), last polled (time.monotonic()); 0 once it quit.
TUI = {"seen": 0.0, "status": 0.0}
EVENTS = collections.deque(maxlen=500)
COUNTER = itertools.count(1)
PROVIDERS = {}  # name -> provider
ROUTES = []     # (method, path prefix, handler(h, sess, method), provider name)


def now():
    return time.time()


class Provider:
    """What a provider is (subclass it, or give an object the same attributes). See EXTENSIONS.md.

    name       the identity.toml table and the action prefix ("hello" -> hello:...)
    routes     [(method, path, handler(h, sess, method))]: requests from the pod's broker socket
               (GET, POST or CONNECT); path matches the request's path or a "/"-separated prefix
    requires   names of providers this one needs: configured after them, and only if they're on
    renamed_from  its earlier names: their identity.toml tables and actions still work
    needs_target  False for a provider that's on without a target of its own kinds in scope (gh:
               it acts on what isn't known up front, and asks for what's out of scope)
    description  one line for apod broker extensions: what it gives pods
    guide      where its guide is, "docs/guides.md#anchor" in the apod checkout (the shipped ones);
               else apod broker extensions NAME shows the extension's module docstring
    """
    name = ""
    routes = []
    requires = []
    needs_target = True
    description = ""
    guide = ""

    def configure(self, sess, cfg, reg, out):
        """At each pod's registration, once the core's rules let the provider on (see
        provider_off): set the pod up (out) and say whether it's on, False when its identity.toml
        table lacks what it needs."""
        return False

    def account(self, sess):
        """The account it acts as for this pod, shown to the agent and in the TUI ("" for none)."""
        return ""

    def listen(self, sess):
        """Sockets of the provider's own in the pod's folder, at registration and broker start."""
        return []

    def close(self, session_id):
        """The session ended."""

    def keys(self, cfg):
        """[(key path, confirm)] for apod broker keys, from the provider's identity.toml table."""
        return []


# roles.toml keys, core's targets, and the tables of an identity.toml or config.toml that aren't an extension's
RESERVED_NAMES = {"allow", "deny", "default_level", "description", "unscoped", "keys", "elevate", *identities.OWN_TABLES,
                  *settings.TABLES}


def provider(p):
    """Register a provider (see Provider). Returns it."""
    name = getattr(p, "name", "")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name) or name in RESERVED_NAMES:
        raise BrokerError(f"provider name {name!r}: lowercase letters, digits and -, not {sorted(RESERVED_NAMES)}")
    if name in PROVIDERS:
        raise BrokerError(f"a provider named {name} is already registered")
    if not callable(getattr(p, "configure", None)):
        raise BrokerError(f"provider {name} has no configure(sess, cfg, reg, out)")
    routes = list(getattr(p, "routes", []) or [])
    for r in routes:
        if len(r) != 3 or r[0] not in ("GET", "POST", "CONNECT") or not callable(r[2]) or \
                not isinstance(r[1], str) or not (r[1].startswith("/") or (r[0] == "CONNECT" and r[1] == "")):
            raise BrokerError(f"provider {name}: bad route {r!r} (method GET/POST/CONNECT, path /..., handler)")
        for m, path, _, other in ROUTES:
            if m == r[0] and (route_matches(path, r[1]) or route_matches(r[1], path)):
                raise BrokerError(f"provider {name}: route {r[0]} {r[1]!r} overlaps {other}'s {path!r}")
    PROVIDERS[name] = p
    ROUTES.extend((m, path, fn, name) for m, path, fn in routes)
    return p


def route_matches(prefix, path):
    """A route's path matches the request's path, or a prefix of it ending at a "/" or "?"."""
    if prefix == "" or path == prefix or prefix.endswith("/") and path.startswith(prefix):
        return True
    return path.startswith(prefix) and path[len(prefix)] in "/?"


def own_kinds(name):
    """The scope kinds a provider declares that are written in the scope (entry=True)."""
    return [k.prefix for k in SCOPES.values() if k.provider == name and k.entry]


def provider_off(p, sess, pcfg, on):
    """Why the core keeps a provider off for a pod, or None to let it configure. The rules, in
    order: not turned off ([NAME] enabled = false); every provider it requires is on; and, when
    it declares scope kinds (and needs_target isn't False), the pod's scope has an entry of one
    of them (nothing to act on otherwise). Whether it's configured (its key, its account) is configure's to say."""
    if isinstance(pcfg, dict) and pcfg.get("enabled") is False:
        return f"turned off ({p.name}.enabled = false in identity.toml)"
    missing = [n for n in getattr(p, "requires", []) or [] if n not in on]
    if missing:
        return f"it needs {', '.join(missing)}, which is off"
    kinds = own_kinds(p.name) if getattr(p, "needs_target", True) else []
    if kinds and not any(sess.scope.get(k) for k in kinds):
        return f"nothing in scope to act on (no {' or '.join(k + ':' for k in kinds)} entry)"
    return None


def configure_order():
    """Providers in registration order, each after the ones it requires."""
    done, order = set(), []

    def visit(n, stack=()):
        if n in done or n not in PROVIDERS:
            return
        if n in stack:
            raise BrokerError(f"providers require each other: {' -> '.join(stack + (n,))}")
        for r in getattr(PROVIDERS[n], "requires", []) or []:
            visit(r, stack + (n,))
        done.add(n)
        order.append(PROVIDERS[n])
    for n in list(PROVIDERS):
        visit(n)
    return order


class ScopeKind:
    """A scope kind an extension declares (see scope_kind)."""

    def __init__(self, prefix, provider="", parse=None, covers=None, grant=None, label=None, entry=True, help="",
                 remote=None, levels=None, actions=None, default=None, setting=True, project=None, implied=None,
                 levels_of=None, level=None, former_levels=(), fixed=None):
        self.prefix, self.provider, self.entry, self.help, self.remote = prefix, provider, entry, help, remote
        self._parse, self._covers, self._grant, self._label = parse, covers, grant, label
        # A kind without levels has one, unnamed: in scope allows its actions.
        self.leveled = bool(levels)
        self.levels = [lv[0] for lv in levels] if levels else [""]
        self.level_help = {lv[0]: lv[1] for lv in levels or []}
        self.acts = {lv[0]: list(lv[2]) for lv in levels} if levels else {"": list(actions or [])}
        self.default = default or self.levels[0]
        self.setting, self.project, self.implied = setting, project, implied
        self.levels_of, self.level = levels_of, level
        self.former_levels = [lv.lower() for lv in former_levels]
        self.fixed = dict(fixed or {})

    @property
    def table(self):
        """The kind whose levels this one has: itself, or the kind it shares them with (levels_of)."""
        return SCOPES.get(self.levels_of, self) if self.levels_of else self

    def rank(self, level):
        return self.table.levels.index(level)

    def need(self, action):
        """The lowest level that allows the action, or None when no level of the kind lists it."""
        t = self.table
        return next((lv for lv in t.levels if matches(action, t.acts[lv])), None)

    def parse(self, v):
        """An entry's value as the user wrote it -> as stored."""
        return self._parse(v) if self._parse else v.strip()

    def covers(self, entry, v):
        """Does the entry (a value or a pattern) cover the target value V?"""
        if self._covers:
            return bool(self._covers(entry, v))
        return fnmatch.fnmatchcase(v.lower(), entry.lower())

    def grant(self, v):
        """The entry (prefix, value) that approving target value V for the session adds."""
        return self._grant(v) if self._grant else (self.prefix, v)

    def label(self, v):
        return self._label(v) if self._label else f"{self.prefix}:{v}"


LEVEL_ADDS = collections.defaultdict(list)  # prefix -> [(level, actions)], added before the kind was declared


def scope_kind(prefix, *, parse=None, covers=None, grant=None, label=None, entry=True, help="", provider="",
               remote=None, levels=None, actions=None, default=None, setting=True, project=None, implied=None,
               levels_of=None, level=None, former_levels=(), fixed=None):
    """Declare a scope kind, written PREFIX:VALUE[:LEVEL] in an identity's scope list and --scope. A
    request's target (PREFIX, value) is in scope when an entry covers it: covers(entry, value),
    by default a shell-style pattern match, case-insensitive.

    levels: [(name, help, [actions])], in order, each including the ones before it; default: the
    level of an entry written without one (required with levels); setting=False: users can't
    change it ([PROVIDER] default_level = {PREFIX = LEVEL} in identity.toml otherwise). A kind
    without levels lists its actions=[...] instead: being in scope allows them. An action of a
    kind's lowest level with no target at all (gh api /rate_limit) needs no entry.
    project(cfg, reg) -> [values]: what
    the entry PREFIX alone (the project entry) covers for this launch; implied(cfg): whether
    every pod has it. levels_of: share another kind's levels (for entry=False kinds);
    level(sess, value) -> a level or None: a target's level besides what the entries give (the
    only one for entry=False kinds, which aren't written in the scope). former_levels: levels the
    kind no longer has, still accepted in an entry and ignored (it then gets the kind's default),
    so that identities and saved approvals written with them keep working. fixed: {value: level},
    entries always at that level, whatever level they're written with (gh:@public, at read).

    parse(value) normalizes an entry as written; grant(value) -> (prefix, value) is the entry
    that approving a target for the session adds (default: the target itself); label(value) is
    how the target is shown (default PREFIX:value); help is shown in apod broker scopes;
    remote(url) -> value or None says which repository a git remote URL names, for kinds that
    are repositories (see remote_target). A prefix declared twice is an error, like a provider
    name."""
    if not re.fullmatch(r"[a-z][a-z0-9-]*", prefix) or prefix == "unscoped":
        raise BrokerError(f"bad scope prefix {prefix!r}: lowercase letters, digits and -")
    if prefix in SCOPES:
        raise BrokerError(f"scope kind {prefix}: is already declared (by {SCOPES[prefix].provider or 'another extension'})")
    names = [lv[0] for lv in levels or []]
    if levels and default not in names:
        raise BrokerError(f"scope kind {prefix}: default {default!r} isn't one of its levels ({', '.join(names)})")
    if len(set(names)) != len(names) or not all(re.fullmatch(r"[a-z][a-z-]*", n) for n in names):
        raise BrokerError(f"scope kind {prefix}: its levels' names must differ, and be words")
    if levels and actions:
        raise BrokerError(f"scope kind {prefix}: a kind with levels lists its actions in them")
    SCOPES[prefix] = k = ScopeKind(prefix, provider, parse, covers, grant, label, entry, help, remote, levels,
                                   actions, default, setting, project, implied, levels_of, level, former_levels,
                                   fixed)
    for lv, acts in LEVEL_ADDS.pop(prefix, []):
        level_actions(prefix, lv, acts)
    return k


def level_actions(prefix, level, actions):
    """Add actions (another extension's own, "github:push branch") to a level of a scope kind, so
    that a target of that kind at that level allows them. The kind may be declared later."""
    k = SCOPES.get(prefix)
    if k is None:
        LEVEL_ADDS[prefix].append((level, list(actions)))
    elif level not in k.acts:
        print(f"apod-broker: level_actions: {prefix}: has no level {level}", file=sys.stderr, flush=True)
    else:
        k.acts[level] += [a for a in actions if a not in k.acts[level]]


def remote_target(url):
    """The repository a git remote URL names, as a target (gh:OWNER/REPO, rad:RID, or an
    extension's kind), else None."""
    for k in SCOPES.values():
        v = k.remote(url) if k.remote else None
        if v:
            return k.prefix, v
    return None


def extension_files():
    """name -> file of every extension to load: the shipped ones (extensions/ in the checkout),
    then yours (EXTENSIONS: extensions/ in apod's config folder), which replace a shipped one of the same name. An
    empty file of that name turns a shipped extension off."""
    files = {}
    for d in (SHIPPED_EXTENSIONS, EXTENSIONS):
        for f in sorted(d.glob("*.py")) if d.is_dir() else []:
            # Extensions are imported by name, so one can't take the name of a module the broker
            # or Python uses (json.py would replace json for everything).
            if f.stem in sys.stdlib_module_names or f.stem in ("api", "core", "desktopnotify", "elevate", "gitwire", "herdr", "sshhost", "tui") or not f.stem.isidentifier():
                print(f"apod-broker: extension {f} not loaded: {f.stem} is the name of a Python or broker module",
                      file=sys.stderr, flush=True)
                continue
            files[f.stem] = f
    return files


class _ExtensionFinder:
    """`import gh` in one extension gets the gh extension that's loaded (shipped or yours)."""

    def __init__(self, files):
        self.files = files

    def find_spec(self, name, path=None, target=None):
        if name in self.files:
            return importlib.util.spec_from_file_location(name, self.files[name])
        return None


def load_extensions(only=None):
    """Import the extensions (extension_files), each under its own name: the shipped names first
    (yours, where you replace one), then the rest, each in name order (one that imports another
    loads it first). Each registers its providers and scope kinds. One that fails
    is skipped, with what it registered undone and the error on stderr (the broker's log)."""
    files = extension_files()
    if only is not None:
        files = {k: v for k, v in files.items() if k in only}
    finder = _ExtensionFinder(files)
    sys.meta_path.insert(0, finder)
    loaded = []
    shipped = {f.stem for f in SHIPPED_EXTENSIONS.glob("*.py")} if SHIPPED_EXTENSIONS.is_dir() else set()
    for name in sorted(files, key=lambda n: (n not in shipped, n)):
        if name in sys.modules:  # imported already, by an extension that needs it
            loaded.append(name)
            continue
        before = (dict(PROVIDERS), list(ROUTES), dict(SCOPES), list(HARD_DENY), set(sys.modules))
        try:
            importlib.import_module(name)
            loaded.append(name)
        except Exception as e:  # noqa: BLE001 (a broken extension mustn't stop the broker)
            # Undo what it registered before it failed (and what it imported, e.g. its dependencies).
            provs, routes, scopes, deny, mods = before
            PROVIDERS.clear(), PROVIDERS.update(provs)
            ROUTES[:], HARD_DENY[:] = routes, deny
            SCOPES.clear(), SCOPES.update(scopes)
            for m in set(sys.modules) - mods:
                if m in files:
                    sys.modules.pop(m, None)
            print(f"apod-broker: extension {files[name]} not loaded: {e!r}", file=sys.stderr, flush=True)
    return loaded


def expand(path):
    return Path(os.path.expanduser(str(path)))


def run_quiet(cmd, **kw):
    kw.setdefault("stdin", subprocess.DEVNULL)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=kw.pop("timeout", 30), **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


# ---------------------------------------------------------------------------------------------
# Roles, grants, scope

ROLE_KEYS = ("description", "default_level", "allow", "deny")


def merge_role(base, more):
    """A role from your roles.toml over the built-in one of the same name: its allow and deny are
    added, its default_level is over the built-in one's, kind by kind, and its description
    replaces the built-in one."""
    out = dict(base)
    for k, v in more.items():
        if k in ("allow", "deny"):
            out[k] = list(out.get(k, [])) + [x for x in v if x not in out.get(k, [])]
        elif k == "default_level":
            out[k] = {**out.get(k, {}), **v}
        else:
            out[k] = v
    return out


def load_roles():
    """name -> {description, default_level, allow, deny}: roles.toml's, yours added to them."""
    raw = {}
    for f in ROLE_FILES:
        if not f.exists():
            continue
        try:
            data = tomllib.loads(f.read_text())
        except tomllib.TOMLDecodeError as e:
            raise BrokerError(f"{f}: {e}")
        for name, role in data.get("roles", {}).items():
            # A role that isn't right is an error where it's used, not for every launch.
            bad = [k for k in role if k not in ROLE_KEYS]
            if bad:
                role = {"error": f"{f}: role {name}: {', '.join(bad)}: a role has {', '.join(ROLE_KEYS)} only "
                                 f"(default levels for the scope's kinds, and actions on anything in scope)"}
            elif not isinstance(role.get("default_level", {}), dict) or \
                    not all(isinstance(role.get(k, []), list) for k in ("allow", "deny")):
                role = {"error": f"{f}: role {name}: default_level is a table (gh = \"write\"), allow and deny lists"}
            raw[name] = role if "error" in role or "error" in raw.get(name, {}) or name not in raw \
                else merge_role(raw[name], role)
    return raw


def role_of(name, raw=None):
    raw = load_roles() if raw is None else raw
    if name not in raw:
        raise BrokerError(f"no role {name} (known: {', '.join(sorted(raw)) or 'none'})")
    if "error" in raw[name]:
        raise BrokerError(raw[name]["error"])
    return raw[name]


def load_grants():
    """grants.json: what the user approved for an identity, {"identities": {NAME: {"allow": [actions],
    "scope": [entries]}}}."""
    try:
        g = json.loads(GRANTS.read_text())
    except (OSError, ValueError):
        g = {}
    old = g.get("profiles")  # from before profiles became identities
    g = {"identities": g.get("identities") if isinstance(g.get("identities"), dict)
         else old if isinstance(old, dict) else {}}
    for p in g["identities"].values():
        p.setdefault("allow", [])
        p.setdefault("scope", [])
    return g


def save_grants(g):
    tmp = GRANTS.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(g, indent=2) + "\n")
    tmp.replace(GRANTS)


def matches(action, patterns):
    return any(fnmatch.fnmatchcase(action, p) for p in patterns)


def parse_scope(entry):
    """A scope entry as the user wrote it, KIND[:VALUE][:LEVEL] -> (prefix, value, level or None);
    value "" is the kind's project entry. The text after the last ":" is the level when it's a
    word: one of the kind's levels (or a former one, dropped), else an error. The kind checks the
    value (its parse). Raises BrokerError: UnknownKind for a kind no extension provides."""
    e = entry.strip()
    prefix, _, rest = e.partition(":")
    k = SCOPES.get(prefix.lower())
    if not k or not k.entry:
        known = ", ".join(f"{p}:" for p, x in SCOPES.items() if x.entry)
        raise UnknownKind(f"scope entry {e!r}: no extension provides {prefix + ':' if prefix else 'a kind'} "
                          f"(known: {known})")
    level = None
    head, colon, tail = rest.rpartition(":")
    levels = f"{k.prefix} ({', '.join(k.levels)})"
    if colon and k.leveled and ":" not in head:
        # A level with punctuation attached (maintain, as a shell completion may leave it), or none.
        m = re.fullmatch(r"([^a-z]*)([a-z][a-z-]*?)([^a-z]*)", tail.lower())
        if not tail:
            raise BrokerError(f"scope entry {e!r}: no level after the last ':' (the levels of {levels})")
        if m and (m[1] or m[3]) and (m[2] in k.levels or m[2] in k.former_levels):
            raise BrokerError(f"scope entry {e!r}: {tail!r} isn't a level of {levels}: a stray {m[1] + m[3]!r}?")
    # A word after the last ":" is a level, unless what's before has a ":" too (an IPv6 address).
    if colon and tail and (tail.lower() in k.levels or tail.lower() in k.former_levels or
                           re.fullmatch(r"[a-z][a-z-]*", tail.lower()) and ":" not in head):
        if tail.lower() in k.former_levels and tail.lower() not in k.levels:
            rest = head  # a level the kind no longer has: dropped
        elif tail.lower() not in k.levels:
            raise BrokerError(f"scope entry {e!r}: {k.prefix} has no level {tail}" +
                              (f" (its levels: {', '.join(k.levels)})" if k.leveled else " (it has no levels)"))
        else:
            rest, level = head, tail.lower()
    if not rest.strip():
        if not k.project:
            raise BrokerError(f"scope entry {e!r}: {k.prefix} needs a value ({k.help or k.prefix + ':VALUE'})")
        return k.prefix, "", level
    try:
        return k.prefix, k.parse(rest), level
    except BrokerError as ex:
        raise BrokerError(f"scope entry {e!r}: {ex}") from None


def fmt_target(t):
    """A target as it's written in the scope, so what you see is what you'd add."""
    kind, v = t[0], t[1]
    if kind == "unscoped":
        return f"unscoped: {v}"
    return SCOPES[kind].label(v) if kind in SCOPES else f"{kind}:{v}"


def fmt_scope(kind, v):
    return f"{kind}:{v}"


class Session:
    FIELDS = ("id", "identity", "role", "project", "scope", "levels", "implied", "defaults", "grants", "cfg",
              "git_identity", "created", "extra")

    def __init__(self, d):
        if "profile" in d:  # saved before profiles became identities: "profile" was the name, "identity" the git author
            d = dict(d, identity=d["profile"], git_identity=d.get("git_identity") or d.get("identity"))
        for k in self.FIELDS:
            setattr(self, k, d.get(k))
        self.role = self.role or ""
        self.scope = {k: list(vs) for k, vs in (self.scope or {}).items()}
        # Each entry's level ({prefix: {value: level}}; one without, the session's default for its
        # kind), the project entries the pod got without asking for them ("prefix:value"), and the
        # session's default level per kind.
        self.levels = {k: dict(v) for k, v in (self.levels or {}).items()}
        self.implied = list(self.implied or [])
        self.defaults = dict(self.defaults or {})
        if d.get("defaults") is None and self.role:  # saved before levels: its role's, never more
            try:
                self.defaults = session_defaults({}, self.role, True, [])
            except BrokerError:
                pass
        self.grants = {k: list((self.grants or {}).get(k, [])) for k in ("actions", "unscoped")}
        self.cfg = self.cfg or {}
        self.git_identity = self.git_identity or {}
        # The identity's additions to its role (identity.toml allow, deny).
        self.extra = {k: list((self.extra or {}).get(k, [])) for k in ("allow", "deny")}
        self.temp = {}  # (kind, value) -> (expiry, level), from a one-off approval that spans two requests
        self.withdrawn = []  # (time, covers(target)) of entries removed or lowered (withdraw)

    def data(self):
        return {k: getattr(self, k) for k in self.FIELDS}

    @property
    def dir(self):
        """The pod's folder, mounted read-write at POD_DIR: nothing in it can be trusted."""
        return RDIR / self.id

    @property
    def state(self):
        """The session's saved state, outside the pod's folder."""
        return SDIR / f"{self.id}.json"

    def save(self):
        tmp = self.state.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(self.data(), indent=2) + "\n")
        tmp.replace(self.state)

    def default_of(self, prefix):
        """The level of this session's entries of a kind written without one."""
        k = SCOPES.get(prefix)
        lv = self.defaults.get(prefix)
        # A level the kind no longer has (saved before it changed): the kind's own default.
        return lv if lv and (not k or lv in k.table.levels) else (k.default if k else "")

    def entry_level(self, prefix, v):
        k = SCOPES.get(prefix)
        lv = self.levels.get(prefix, {}).get(v)
        return lv if lv and (not k or lv in k.table.levels) else self.default_of(prefix)

    def level_of(self, t):
        """Target t's level in this session, None when it's out of scope. Of the entries that
        cover it, an exact name wins over a pattern, then an entry written (or approved) over a
        project entry the pod got without asking, then the highest level. A kind's level hook
        and a one-off approval can raise it."""
        kind, v = t[0], t[1]
        k = SCOPES.get(kind)
        best = None
        if kind == "unscoped":
            best = "" if v in self.grants["unscoped"] else None
        elif k:
            found = [(not any(c in p for c in "*?["), f"{kind}:{p}" not in self.implied,
                      k.rank(self.entry_level(kind, p)))
                     for p in (self.scope.get(kind, []) if k.entry else []) if k.covers(p, v)]
            if found:
                best = k.table.levels[max(found)[2]]
            more = k.level(self, v) if k.level else None
            if more is not None and (best is None or k.rank(more) > k.rank(best)):
                best = more
        exp, lv = self.temp.get((kind, v), (0, None))
        if exp > now() and (best is None or (k and k.rank(lv) > k.rank(best))):
            best = lv
        return best

    def in_scope(self, t):
        return self.level_of(t) is not None

    def at_least(self, t, level):
        """Whether target t is in scope at LEVEL (a level of its kind) or above."""
        have = self.level_of(t)
        return have is not None and SCOPES[t[0]].rank(have) >= SCOPES[t[0]].rank(level)

    def set_entry(self, prefix, v, level=None, implied=False):
        """Add a scope entry at a level (None: the session's default for its kind). An entry
        written (or approved) replaces a project entry the pod got without asking for it;
        otherwise the higher level stays."""
        k = SCOPES.get(prefix)
        level = (k.fixed.get(v) if k else None) or level or self.default_of(prefix)
        lst, key = self.scope.setdefault(prefix, []), f"{prefix}:{v}"
        if v in lst:
            was = key in self.implied
            if (implied and not was) or (was == implied and k and k.rank(self.entry_level(prefix, v)) >= k.rank(level)):
                return
        else:
            lst.append(v)
        self.levels.setdefault(prefix, {})[v] = level
        if implied and key not in self.implied:
            self.implied.append(key)
        elif not implied and key in self.implied:
            self.implied.remove(key)

    def put_entry(self, prefix, v, level=None, replace=None):
        """What the user writes for the running session: the entry at exactly that level (None: the
        session's default for its kind), lower than it was too, in place of the entry REPLACE
        ((prefix, value)) if given. Requests are judged without LOCK, meanwhile: the entry is never
        missing (a broader one would count) nor at another level than the old or the new one."""
        k = SCOPES.get(prefix)
        old = replace if replace and replace[1] in self.scope.get(replace[0], []) else None
        if old == (prefix, v):
            old = None
        lst = list(self.scope.get(prefix, []))
        level = (k.fixed.get(v) if k else None) or level or self.default_of(prefix)
        lowered = v in lst and k and k.rank(level) < k.rank(self.entry_level(prefix, v))
        self.levels.setdefault(prefix, {})[v] = level
        if f"{prefix}:{v}" in self.implied:
            self.implied.remove(f"{prefix}:{v}")
        if v in lst:
            if old and old[0] == prefix:
                lst.remove(old[1])
        elif old and old[0] == prefix:
            lst[lst.index(old[1])] = v  # in its place, so it doesn't move in the TUI
        else:
            lst.append(v)
        self.scope[prefix] = lst
        if lowered:
            self.withdraw(prefix, v)
        if old:
            self.remove_entry(*old)

    def add_scope(self, t, level=None):
        """What approving target t for the session adds: its entry (the kind's grant), at a level."""
        kind, v = t[0], t[1]
        if kind == "unscoped":
            if v not in self.grants["unscoped"]:
                self.grants["unscoped"].append(v)
            return
        if kind in SCOPES:
            kind, v = SCOPES[kind].grant(v)
        self.set_entry(kind, v, level)

    def malformed(self):
        """The entries, (prefix, value), that their kind can't mean: saved before the kinds checked
        their values (gh:o/r:maintain, was a repository named o/r:maintain,)."""
        bad = []
        for prefix, vs in self.scope.items():
            k = SCOPES.get(prefix)
            for v in vs if k and k.entry else []:
                try:
                    k.parse(v)
                except BrokerError:
                    bad.append((prefix, v))
                except Exception:  # an extension's parse that fails on a value it stored: keep it
                    pass
        return bad

    def remove_entry(self, prefix, v):
        if v in self.scope.get(prefix, []):
            self.scope[prefix].remove(v)
        self.levels.get(prefix, {}).pop(v, None)
        if f"{prefix}:{v}" in self.implied:
            self.implied.remove(f"{prefix}:{v}")
        self.withdraw(prefix, v)

    def withdraw(self, prefix, v):
        """The user removed or lowered an entry: what earlier requests on its targets left open for
        the ones that follow them (temp, recently_allowed) ends too."""
        k = SCOPES.get(prefix)

        def covers(t):
            return t[0] == prefix and (t[1] == v or k is not None and k.covers(v, t[1]))
        self.temp = {t: x for t, x in self.temp.items() if not covers(t)}
        self.withdrawn.append((now(), covers))

    def entries(self, prefix):
        """The session's scope entries of one kind."""
        return self.scope.get(prefix, [])

    def scope_list(self, levels=False):
        """The entries ("gh:o/r"); with levels, as written with them ("gh:o/r:write"; no level for
        a kind without levels)."""
        out = []
        for k, vs in self.scope.items():
            leveled = levels and k in SCOPES and SCOPES[k].leveled
            out += [fmt_scope(k, v) + (f":{self.entry_level(k, v)}" if leveled else "") for v in vs]
        return out

    def rules(self):
        """(allow, deny): the role's, the identity's own (identity.toml allow and deny), and what the
        user approved for the identity."""
        role = role_of(self.role) if self.role else {}
        saved = load_grants()["identities"].get(self.identity, {}).get("allow", [])
        return ([renamed_action(a) for a in role.get("allow", [])] + self.extra["allow"] + list(saved),
                [renamed_action(a) for a in role.get("deny", [])] + self.extra["deny"])

    def holds(self, action):
        """For a request with no target: whether an entry of a kind that lists the action is at a
        level that has it. An action of a kind's lowest level (gh api /rate_limit)
        needs no entry at all; one of a kind without levels, any entry of the kind."""
        for k in SCOPES.values():
            need = k.need(action) if k.entry else None
            if need is None:
                continue
            if k.leveled and need == k.levels[0] or any(k.rank(self.entry_level(k.prefix, v)) >= k.rank(need)
                                                           for v in self.scope.get(k.prefix, [])):
                return True
        return False

    def summary(self):
        allow, _ = self.rules()
        return {"role": self.role, "accounts": self.accounts(), "scope": self.scope_list(),
                "allowed": sorted(set(allow)), "git_identity": self.git_identity, "grants": self.grants,
                "name": self.title(), "text": self.describe()}

    def describe(self):
        """What this pod may do, for the agent: its system prompt at launch, gh auth status later
        (which also shows what the user approved since)."""
        allow, deny = self.rules()
        acc = ", ".join(f"{a} ({n})" for n, a in self.accounts().items())
        lines = [f"apod broker:" + (f" role {self.role}," if self.role else "") +
                 (f" acting as {acc}." if acc else " no account.")]
        entries = []
        for kind, vs in self.scope.items():
            for v in vs:
                lv = f" {self.entry_level(kind, v)}" if kind in SCOPES and SCOPES[kind].leveled else ""
                entries.append(fmt_scope(kind, v) + lv + (" (implied)" if f"{kind}:{v}" in self.implied else ""))
        lines.append("Scope (the repositories, projects, hosts and identities it may touch), each entry at its level "
                     f"(what it allows without asking; a level includes the ones before it): {', '.join(entries) or 'none'}.")
        used = [k for k in SCOPES.values() if k.entry and self.scope.get(k.prefix)]
        if used:
            lines.append("What each level allows:")
        for k in used:
            top = max(k.rank(self.entry_level(k.prefix, v)) for v in self.scope[k.prefix])
            for lv in k.levels[:top + 1]:
                if k.acts[lv]:
                    lines.append(f"  {k.prefix}{' ' + lv if lv else ''}: {', '.join(k.acts[lv])}")
        if allow:
            lines.append(f"On anything in scope (allow): {', '.join(dict.fromkeys(allow))}")
        if deny:
            lines.append(f"Never, whatever the level (deny): {', '.join(dict.fromkeys(deny))}")
        granted = self.grants["actions"] + [f"unscoped: {u}" for u in self.grants["unscoped"]]
        if granted:
            lines.append(f"Approved by the user for this session: {', '.join(granted)}.")
        lines.append(f"Anything else, or outside the scope, waits up to {ASK_TIMEOUT}s for the user to approve it on "
                     f"the host, then fails. Before such a step, tell the user what you need and why; if it fails, "
                     f"ask them to approve it (or widen the scope) and retry once they say it is allowed. "
                     f"gh auth status shows the current permissions, including approvals made since launch.")
        if "ssh" in (self.cfg.get("_providers") or []):
            lines += [t for t in [elevate().describe(self)] if t]
        return "\n".join(lines)

    def accounts(self):
        """{provider: the account it acts as for this pod}, from the providers on for it that
        say (a provider's account(sess))."""
        out = {}
        for name in self.cfg.get("_providers") or []:
            p = PROVIDERS.get(name)
            a = p.account(self) if p is not None and hasattr(p, "account") else ""
            if a:
                out[name] = a
        return out

    def title(self):
        """The agent session's name (Claude Code's /rename), from the newest transcript for the
        project in the identity's home that's been written since this pod started. The pod writes that
        file, so the name may be anything: one that isn't text is ignored, and control characters
        (and half characters, which can't be printed) are spaces."""
        home, proj = self.cfg.get("_home"), self.project
        if not home or not proj:
            return ""
        d = Path(home) / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", proj)
        try:
            files = [(f.stat().st_mtime, f) for f in d.glob("*.jsonl")]
        except OSError:
            return ""
        files = sorted((m, f) for m, f in files if m >= (self.created or 0) - 5)
        if not files:
            return ""
        f = files[-1][1]
        cache = self.__dict__.setdefault("_titles", {})
        off, name = cache.get(str(f), (0, ""))
        try:
            with f.open("rb") as fh:
                fh.seek(off)
                data = fh.read()
        except OSError:
            return name
        end = data.rfind(b"\n") + 1  # only whole lines; the rest is read next time
        for line in data[:end].splitlines():
            if b'"custom-title"' in line:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                title = r.get("customTitle") if isinstance(r, dict) and r.get("type") == "custom-title" else None
                if isinstance(title, str) and title:
                    name = "".join(c if c.isprintable() else " " for c in title).strip()
        cache[str(f)] = (off + end, name)
        return name


class Request:
    """A classified request: what it does (actions) and what it touches (targets)."""

    def __init__(self, kind, display):
        self.kind, self.display = kind, display
        self.actions, self.targets = [], []
        self.argv, self.repo, self.created, self.notes, self.stdin = None, None, None, [], None
        self.help = False
        self.bound = {}  # action -> the targets it's checked against (bind)

    def bind(self, action, targets):
        """Check ACTION against these targets only, not every target of the request whose kind
        lists it; they're added to the request's targets, so they're in its scope check too."""
        targets = [tuple(t) for t in targets]
        self.bound.setdefault(action, [])
        self.bound[action] += [t for t in targets if t not in self.bound[action]]
        self.targets += [t for t in targets if t not in [tuple(x) for x in self.targets]]


def new_event(sess, req):
    ev = {"id": next(COUNTER), "ts": now(), "session": sess.id, "name": sess.title(), "identity": sess.identity,
          "role": sess.role, "accounts": sess.accounts(), "project": sess.project, "kind": req.kind,
          "request": req.display, "actions": req.actions, "targets": [list(t) for t in req.targets],
          "missing": [], "out": [], "raise": [], "decision": "pending", "reason": "", "exit": None}
    with LOCK:
        EVENTS.append(ev)
    return ev


def log_event(ev):
    try:
        with LOGF.open("a") as f:
            f.write(json.dumps(ev) + "\n")
    except OSError:
        pass


class Pending:
    def __init__(self, ev):
        self.ev, self.done, self.decision = ev, threading.Event(), None
        self.seconds = None  # how long, for a decision "window" (elevate.py)


def elevate():
    """elevate.py: privileged ssh targets. (It imports this module, so not at the top.)"""
    import elevate as m
    return m


HARD_DENY = []  # extended by providers: never allowed, whatever the role or grants say


def judge(sess, req):
    """What the session's scope, levels and rules say of a request: {verdict: allow, ask or deny;
    missing: actions no level of its targets holds (approving adds them to the session's allow);
    out: targets out of scope; raise: [kind, value, level], the levels approving gives the
    targets; reason}. An action is checked against each target (or each it's bound to) whose
    kind lists it, at the level the kind lists it at; the other targets need only be in scope. A
    request without targets takes the levels of any entry (Session.holds)."""
    allow, deny = sess.rules()
    allow = allow + sess.grants["actions"]
    hard = [a for a in req.actions if matches(a, HARD_DENY + deny)]
    if hard:
        return {"verdict": "deny", "missing": [], "out": [], "raise": [], "reason": f"never allowed: {', '.join(hard)}"}
    targets = [tuple(t) for t in req.targets]
    out = [t for t in targets if not sess.in_scope(t)]
    missing, short, need = [], [], {}
    for a in req.actions:
        if matches(a, allow):
            continue
        mine = req.bound.get(a, targets)  # bound to none: an action with no target (rateLimit)
        bound = [(t, SCOPES[t[0]].need(a)) for t in mine if t[0] in SCOPES]
        bound = [(t, lv) for t, lv in bound if lv is not None]
        if not bound:
            # Only targets the broker can't place (unscoped): approving them is enough, not the
            # action everywhere.
            if any(t[0] in SCOPES for t in mine) or not mine and not sess.holds(a):
                missing.append(a)
            continue
        for t, lv in bound:
            k = SCOPES[t[0]]
            if t not in need or k.rank(lv) > k.rank(need[t]):
                need[t] = lv
            have = sess.level_of(t)
            if have is not None and k.rank(have) < k.rank(lv):
                short.append((a, t, lv, have))
    reasons = [f"{a} needs {lv} on {fmt_target(t)}, which is {have}" for a, t, lv, have in short]
    if missing:
        reasons.append(f"not allowed by any level of what it acts on: {', '.join(missing)} "
                       f"(allow = [...] in the identity allows it)")
    if out:
        reasons.append(f"out of this session's scope: {', '.join(fmt_target(t) for t in out)}")
    raised = list(dict.fromkeys(out + [t for _, t, _, _ in short]))
    return {"verdict": "ask" if reasons else "allow", "missing": missing, "out": [list(t) for t in out],
            "raise": [[t[0], t[1], need.get(t) or lowest(t[0])] for t in raised], "reason": "; ".join(reasons)}


def lowest(kind):
    """A kind's lowest level ("" for a kind without levels, or core's unscoped)."""
    return SCOPES[kind].table.levels[0] if kind in SCOPES else ""


def evaluate(sess, req):
    """(verdict, missing, out, reason): see judge."""
    j = judge(sess, req)
    return j["verdict"], j["missing"], j["out"], j["reason"]


def allowed(sess, action, target=None):
    """Whether the session allows an action outright, e.g. to set the pod up to use it: on the
    target, at its level; without one, on anything in scope. The request itself still goes
    through check()."""
    req = Request("", "")
    req.actions = [action]
    req.targets = [tuple(target)] if target else []
    return evaluate(sess, req)[0] == "allow"


def recently_allowed(sess, req, within=600):
    """Whether the same request (by its display) went through for this session in the last
    `within` seconds: for the follow-up rounds of one operation, checked and logged once. Not
    one from before the user withdrew the entry its targets were in scope by."""
    with LOCK:
        events, withdrawn = list(EVENTS), list(sess.withdrawn)
    return any(e["session"] == sess.id and e["request"] == req.display and now() - e["ts"] < within
               and e["decision"].startswith(("allowed", "approved"))
               and not any(e["ts"] <= at and any(covers(t) for t in e["targets"]) for at, covers in withdrawn)
               for e in events)


def live_session(session_id):
    """The session, while it lasts (None once it ended): for a provider's own sockets (listen)."""
    return SESSIONS.get(session_id)


def desktop_notify(ev, title=None, body=None):
    # An open TUI notifies you through its terminal, which takes you to the TUI when you click;
    # the broker's would be a second notification, one a click can't take anywhere.
    if time.monotonic() - TUI["seen"] < TUI_FRESH:
        return
    # Cut here (and not only by notify), so that a long request keeps the line on how to allow it.
    req = ev["request"] if len(ev["request"]) <= 500 else ev["request"][:499] + "…"
    # In a thread: the request never waits for the notification server.
    try:
        threading.Thread(target=desktopnotify.notify, daemon=True, args=(
            title or f"apod broker: {ev.get('name') or ev['identity']} asks",
            body or f"{req}\napod broker allow {ev['id']}")).start()
    except RuntimeError:  # no more threads
        pass


def authorize(sess, req, ev, waiting=None, ask=True):
    """True if the request may go ahead: allowed outright, or approved while it waits (only
    when ask: otherwise what isn't allowed outright is rejected at once)."""
    j = judge(sess, req)
    verdict = j.pop("verdict")
    ev.update(j)
    if verdict == "allow":
        ev["decision"] = "allowed"
        return True
    if verdict == "deny" or not ask:
        ev["decision"] = "denied" if verdict == "deny" else "rejected"
        return False
    p = wait_for_user(sess, ev, waiting)
    if p is None:
        return False
    if p.decision == "deny":
        ev["decision"] = "denied by you"
        return False
    ev["decision"] = f"approved ({p.decision})"
    return True


def wait_for_user(sess, ev, waiting=None):
    """Show a request to the user and wait for the answer: the Pending with its decision, or None
    (with the event's decision set) when there's none in time."""
    if ASK_TIMEOUT <= 0:
        ev["decision"] = "rejected"
        return None
    p = Pending(ev)
    with LOCK:
        PENDING[ev["id"]] = p
    if waiting:
        waiting(ev)
    desktop_notify(ev)
    try:
        # The agent's herdr pane shows "needs you" while this waits, and its Herdr app terminal
        # unless an open TUI shows it in its own (where you approve).
        herdr.blocked(sess, ev, terminal=time.monotonic() - TUI["status"] >= TUI_FRESH)
        got = p.done.wait(ASK_TIMEOUT)
    finally:
        herdr.unblocked(sess, ev)
    with LOCK:
        PENDING.pop(ev["id"], None)
    if not got:
        ev["decision"] = "timed out"
        return None
    return p


def check(sess, req, waiting=None, extra=None, ask=True):
    """authorize() with the event logged: (ok, event). ask=False: never wait for the user (for
    requests a tool makes on its own, which nobody would be there to approve)."""
    # The same action or target twice (a GraphQL request with 20 identical mutations) is one.
    req.actions = list(dict.fromkeys(req.actions))
    req.targets = list(dict.fromkeys(tuple(t) for t in req.targets))
    ev = new_event(sess, req)
    ev.update(extra or {})
    try:
        ok = authorize(sess, req, ev, waiting, ask)
    except BrokerError as e:
        ev.update(decision="error", reason=str(e))
        ok = False
    log_event(ev)
    return ok, ev


def rejected_msg(req, ev):
    return (f"rejected ({ev['decision']}): `{req.display}`: {ev['reason']}. "
            f"The user can allow it (apod broker allow {ev['id']} --session) and you can retry.")


def waiting_msg(req, ev):
    return (f"`{req.display}` needs your approval ({ev['reason']}). Waiting up to {ASK_TIMEOUT}s. "
            f"On the host: apod broker allow {ev['id']} [--session|--identity], apod broker deny {ev['id']}, "
            f"or apod broker ui")


# ---------------------------------------------------------------------------------------------
# What happened after a request went ahead

UPSTREAM_KEYS = ("by", "refused", "cause", "detail", "fix", "where", "then", "pod_can_fix")


def clean_text(text, limit=600):
    """What an upstream said, for the log, the TUI and herdr: no colours or control characters,
    blank lines dropped, its end kept (where tools say what went wrong)."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text or "")
    lines = [re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", ln).rstrip() for ln in text.replace("\r", "\n").split("\n")]
    text = "\n".join(ln for ln in lines if ln.strip())
    return text if len(text) <= limit else "…" + text[-limit:]


def outcome(sess, ev, up=None, also=()):
    """What happened once the broker let a request through and ran it (or sent it on), for the
    agent, the TUI and the log. up=None: it worked. Otherwise, it failed there, as a dict:

      by           who failed or refused it ("GitHub", "Radicle", "gh", "ssh-keygen")
      refused      a short name for a cause the extension recognised ("workflow-scope"); "" when not
      cause        that cause, in a sentence
      detail       what the upstream said (cut to its end)
      fix          the command or step that resolves it
      where        where that's done: "host", "pod", "github"
      then         what to do once it's fixed
      pod_can_fix  False: only the user can fix it; True: the agent can; None: not known

    The event gets it as "upstream" and log.jsonl a record {"id", "session", "ts", "upstream"}
    after the request's (the log stays append-only). One the pod can't fix waits under "Needs
    you" (the TUI, apod broker log, the agent's herdr pane and terminal) until the user
    dismisses it, the same session's next request of the same kind on the same target works, or
    the session ends. Returns what to tell the agent ("" for a failure nobody recognised: what
    the upstream said is enough). also: the request's other events (a push and its force push),
    which get the same, without waiting under "Needs you" again."""
    if up is None:
        for e in (ev, *also):
            clear_needs(sess.id, e)
        return ""
    up = {k: up.get(k) for k in UPSTREAM_KEYS if up.get(k) not in (None, "")} | \
        {"pod_can_fix": up.get("pod_can_fix"), "by": up.get("by") or "the upstream"}
    if "detail" in up:
        up["detail"] = clean_text(up["detail"])
    with LOCK:
        for e in (ev, *also):
            e["upstream"] = up
    try:
        with LOGF.open("a") as f:
            for e in (ev, *also):
                f.write(json.dumps({"id": e["id"], "session": e["session"], "ts": now(), "upstream": up}) + "\n")
    except OSError:
        pass
    if up["pod_can_fix"] is False:
        # By cause, not its short name: "no-access" to two repositories is two things to fix.
        key = (sess.id, up.get("cause") or up.get("refused") or up.get("detail") or "failed")
        with LOCK:
            old = NEEDS.get(key)
            NEEDS[key] = ev
        if old is not None and old is not ev:
            herdr.unblocked(sess, old)
        herdr.blocked(sess, ev, terminal=time.monotonic() - TUI["status"] >= TUI_FRESH, msg=needs_msg(ev))
        desktop_notify(ev, f"apod broker: {ev.get('name') or ev['identity']} is blocked by {up['by']}",
                       f"{up.get('cause', '')}\nfix: {up.get('fix', '')}")
    return upstream_msg(up)


def needs_msg(ev):
    up = ev.get("upstream") or {}
    return f"apod broker: BLOCKED by {up.get('by')}: {up.get('cause') or up.get('detail') or ev['request']}"


def upstream_msg(up):
    """What the agent is told of a recognised failure."""
    if not up.get("cause"):
        return ""
    msg = f"allowed by your scope, refused by {up['by']}: {up['cause'].rstrip('.')}."
    if up["pod_can_fix"] is False:
        msg += (" This can't be fixed from the pod: the user has to fix it" + (" on the host" if up.get("where") == "host"
                else " on GitHub" if up.get("where") == "github" else "") +
                "; don't retry it, or work around it (other remotes or accounts, rebasing, rewriting history); "
                "tell the user." + (f" Ask them to {'run, on the host,' if up.get('where') == 'host' else 'do this:'} "
                                    f"`{up['fix']}`" if up.get("fix") else "") +
                (f", then {up['then']}." if up.get("then") else "."))
    elif up.get("fix"):
        msg += f" To fix it: {up['fix']}."
    return msg


def clear_needs(sid, ev=None):
    """Take out of "Needs you" a session's entries: all of them (ev None: the session ended), or
    those a request that worked shows are fixed: the same kind and action (any, for an entry
    whose request had none: a push's ref advertisement), on a target of theirs."""
    with LOCK:
        gone = []
        for key, old in list(NEEDS.items()):
            if key[0] != sid:
                continue
            if ev is not None:
                if old["kind"] != ev["kind"] or old["id"] == ev["id"]:
                    continue
                if not {tuple(t) for t in old["targets"]} & {tuple(t) for t in ev["targets"]}:
                    continue
                # The same action, not just the same command: gh pr view working says nothing of
                # gh pr create, nor a GET of the API of a POST.
                if old["actions"] and not set(old["actions"]) & set(ev["actions"]):
                    continue
            gone.append(NEEDS.pop(key))
    sess = SESSIONS.get(sid)
    for old in gone:
        if sess is not None:
            herdr.unblocked(sess, old)
    return gone


def dismiss(eid):
    """The user dismissed a "Needs you" entry."""
    with LOCK:
        gone = [(k, e) for k, e in NEEDS.items() if e["id"] == eid]
        for k, _ in gone:
            NEEDS.pop(k)
    if not gone:
        raise BrokerError(f"request {eid} isn't waiting on you")
    for (sid, _), e in gone:
        if SESSIONS.get(sid) is not None:
            herdr.unblocked(SESSIONS[sid], e)
    return gone[0][1]


def agent_refusal(text, by):
    """A failure to sign with a key of the broker's ssh-agent because it isn't loaded (its lifetime
    ended, or the broker started again): an outcome only the user can fix, or None."""
    if re.search(r"[Cc]ouldn't find key in agent|[Cc]ouldn't get agent socket|communication with agent failed|"
                 r"(?:key|Identity \S+) (?:was )?not (?:found|loaded) in (?:the )?(?:ssh-)?agent", text or ""):
        return {"by": by, "refused": "key-not-loaded", "where": "host", "pod_can_fix": False,
                "cause": "the key isn't loaded in the broker's ssh-agent (its lifetime ended, or the broker restarted)",
                "fix": "apod broker keys", "then": "tell the agent to retry it"}
    return None


def event_for(sess, req, within=600, again=True, decision="allowed", reason=""):
    """The event of a request the broker let through without checking it again, to hang an
    outcome on: for a later round of one operation (a fetch's negotiation, again=True), the
    newest allowed one of this session with the same display; else (a push's ref advertisement
    in scope, again=False) a new one, allowed (or another decision, with its reason) and logged."""
    with LOCK:
        events = list(EVENTS) if again else []
    for e in reversed(events):
        if e["session"] == sess.id and e["request"] == req.display and now() - e["ts"] < within \
                and e["decision"].startswith(("allowed", "approved")):
            return e
    ev = new_event(sess, req)
    ev.update(decision=decision, reason=reason)
    log_event(ev)
    return ev


def decide(eid, how, time=None):
    """Approve (once, for the session, or for the identity) or deny a request. Approving for the
    session raises the levels of the request's targets (adding each target's own entry, never
    the pattern's) and adds the actions no level holds to the session's allow; for the identity,
    the same, also saved in grants.json for the identity's later launches. Approving a past
    request that way lets a retry through. A request about a privileged target (elevate.py) is
    approved once or for a "window" (of TIME, "30m"; None: as long as it asked) only."""
    if how not in ("once", "session", "identity", "deny", "window"):
        raise BrokerError(f"unknown decision {how}")
    with LOCK:
        p = PENDING.get(eid)
        ev = p.ev if p else next((e for e in EVENTS if e["id"] == eid), None)
        if ev is None:
            raise BrokerError(f"no request {eid}")
        if ev.get("elevate"):
            if not p:
                raise BrokerError(f"request {eid} is no longer waiting, and what's privileged can't be allowed "
                                  f"afterwards: the agent has to ask again")
            p.seconds = elevate().check_decision(ev, how, time)
            p.decision = how
            p.done.set()
            return ev
        if how == "window":
            raise BrokerError(f"request {eid} isn't about a privileged target: --for doesn't apply")
        if not p and how in ("once", "deny"):
            raise BrokerError(f"request {eid} is no longer waiting; use --session or --identity to allow a retry")
        sess = SESSIONS.get(ev["session"])
        raised = ev.get("raise", [[t[0], t[1], lowest(t[0])] for t in ev.get("out", [])])
        if how in ("session", "identity"):
            if how == "identity":
                for kind, v, _ in raised:
                    if kind in SCOPES:
                        elevate().refuse_saved(*SCOPES[kind].grant(v))
                g = load_grants()
                saved = g["identities"].setdefault(ev["identity"], {"allow": [], "scope": []})
                saved["allow"] += [a for a in ev["missing"] if a not in saved["allow"]]
                for kind, v, lv in raised:
                    if kind != "unscoped" and kind in SCOPES:
                        gk, gv = SCOPES[kind].grant(v)
                        e = f"{gk}:{gv}" + (f":{lv}" if SCOPES[gk].leveled else "")
                        if e not in saved["scope"]:
                            saved["scope"].append(e)
                save_grants(g)
            if sess:
                sess.grants["actions"] += [a for a in ev["missing"] if a not in sess.grants["actions"]]
                for kind, v, lv in raised:
                    sess.add_scope((kind, v), lv)
                sess.save()
        elif how == "once" and sess and ev.get("once_window"):
            # This approval also covers the request that follows (e.g. a push after its ref
            # advertisement), at the session's default level at least.
            for kind, v, lv in raised:
                k = SCOPES.get(kind)
                if k and k.rank(sess.default_of(k.table.prefix)) > k.rank(lv):
                    lv = sess.default_of(k.table.prefix)
                sess.temp[(kind, v)] = (now() + ev["once_window"], lv)
        if p:
            p.decision = how
            p.done.set()
        return ev


def set_scope(sid, entry, replace=None):
    """Add a scope entry, as the user writes it (KIND:VALUE[:LEVEL]), to a running session, or change
    its level; REPLACE ([kind, value]): the entry it takes the place of. For the session only, like
    an approval for it. Returns the entry as stored. Refused: the kind alone (its project entry is
    worked out at launch, from the checkout), and a kind whose extension is off for the pod, which
    is only set up at launch (its mounts, git config, keys): the entry would do nothing."""
    prefix, v, level = parse_scope(entry)
    if not v:
        raise BrokerError(f"scope entry {entry.strip()!r}: {prefix} alone is worked out at launch; name what to add "
                          f"({SCOPES[prefix].help or prefix + ':VALUE'})")
    with LOCK:
        sess = SESSIONS.get(sid)
        if sess is None:
            raise BrokerError(f"no session {sid} (it ended?)")
        name = SCOPES[prefix].provider
        if name in PROVIDERS and name not in (sess.cfg.get("_providers") or []):
            why = (sess.cfg.get("_off") or {}).get(name)
            raise BrokerError(f"the {name} extension is off for this pod" + (f": {why}" if why else "") +
                              f". It's set up at launch: relaunch, or apod resume, with --scope {entry.strip()}")
        if replace and replace[1] not in sess.scope.get(replace[0], []):
            raise BrokerError(f"{fmt_scope(*replace)} is no longer in this session's scope")
        sess.put_entry(prefix, v, level, tuple(replace) if replace else None)
        if replace and replace[0] == "ssh" and list(replace) != [prefix, v]:
            elevate().scope_removed(sess.id, replace[1])  # its windows on a privileged target end, as with x
        sess.save()
        lv = f":{sess.entry_level(prefix, v)}" if SCOPES[prefix].leveled else ""
    return {"kind": prefix, "value": v, "entry": fmt_scope(prefix, v) + lv}


# ---------------------------------------------------------------------------------------------
# HTTP on unix sockets

BODY_LIMIT = 64 << 20   # a request from a pod; git pushes may be larger (GIT_BODY_LIMIT)
GIT_BODY_LIMIT = 2 << 30


def read_body(h, limit=BODY_LIMIT):
    """A request's body, at most limit bytes (BrokerError beyond that)."""
    if h.headers.get("Transfer-Encoding", "").lower() == "chunked":
        chunks, total = [], 0
        while True:
            n = int(h.rfile.readline(64).split(b";")[0].strip() or b"0", 16)
            if n == 0:
                while h.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                    pass
                break
            total += n
            if total > limit:
                raise BrokerError(f"request body over {limit >> 20} MiB")
            chunks.append(h.rfile.read(n))
            h.rfile.readline(64)
        return b"".join(chunks)
    n = int(h.headers.get("Content-Length") or 0)
    if n > limit or n < 0:
        raise BrokerError(f"request body over {limit >> 20} MiB")
    return h.rfile.read(n)


def send_text(h, text, status=403):
    data = f"apod broker: {text}\n".encode()
    h.send_response(status)
    h.send_header("Content-Type", "text/plain; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Connection", "close")
    h.end_headers()
    h.wfile.write(data)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def address_string(self):
        return "local"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, status=200):
        data = (json.dumps(obj) + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True


class SessionHandler(Handler):
    """A pod's requests: routed to the provider that registered the path."""

    def route(self, method):
        self.close_connection = True
        sess = SESSIONS.get(self.server.session_id)
        if not sess:
            return self.send_json({"error": "session closed"}, 410)
        if method == "GET" and self.path == "/whoami":
            return self.send_json(sess.summary())
        for m, prefix, fn, pname in ROUTES:
            if m == method and route_matches(prefix, self.path):
                if pname not in (sess.cfg.get("_providers") or []):
                    # Only the providers set up for this pod answer it: one the identity doesn't
                    # configure (no [gh] user, no [ssh]...) must not act with the host's defaults.
                    return send_text(self, f"{pname} isn't set up for this pod", 403)
                try:
                    return fn(self, sess, method)
                except (BrokenPipeError, ConnectionResetError):
                    return
                except Exception as e:  # keep the broker up; tell the client if we still can
                    print(f"apod-broker: {fn.__module__}.{fn.__name__}: {e!r}", file=sys.stderr, flush=True)
                    try:
                        send_text(self, f"internal error: {e}", 500)
                    except OSError:
                        pass
                    return
        self.send_json({"error": "not found"}, 404)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_CONNECT(self):
        self.route("CONNECT")


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def unix_listen(path, handler, session_id=None):
    """Serve a unix socket (mode 0600) in a thread; handlers see self.server.session_id."""
    if len(os.fsencode(path)) > 107:
        raise BrokerError(f"socket path too long for a unix socket: {path} (apod's runtime folder is too deep: set "
                          f"APOD_RUNTIME_DIR to a shorter one)")
    if os.path.lexists(path):
        os.unlink(path)
    srv = UnixServer(str(path), handler)
    os.chmod(path, 0o600)
    srv.session_id = session_id
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def listen_session(sess):
    sess.dir.mkdir(parents=True, exist_ok=True)
    srv = unix_listen(sess.dir / "broker.sock", SessionHandler, sess.id)
    servers = [srv]
    for p in PROVIDERS.values():
        if hasattr(p, "listen"):
            servers += p.listen(sess) or []
    SERVERS[sess.id] = servers


# ---------------------------------------------------------------------------------------------
# The broker's ssh-agent

AGENT_PROC = {}


def start_agent():
    if AGENT_PROC.get("p") and AGENT_PROC["p"].poll() is None:
        return
    if AGENT.exists():
        AGENT.unlink()
    AGENT_PROC["p"] = subprocess.Popen(["ssh-agent", "-D", "-a", str(AGENT)], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        if AGENT.exists():
            return
        time.sleep(0.05)


def agent_keys():
    """Public key blobs (base64) loaded in the broker's agent."""
    r = run_quiet(["ssh-add", "-L"], env=dict(os.environ, SSH_AUTH_SOCK=str(AGENT)))
    return {line.split()[1] for line in r.stdout.splitlines() if len(line.split()) >= 2}


def pubkey_of(path):
    """(public key line, base64 blob) for a private key path, from its .pub file."""
    p = expand(path)
    pub = Path(str(p) + ".pub")
    if not pub.exists():
        raise BrokerError(f"{pub} is missing (needed next to {p}; ssh-keygen -y -f {p} > {pub})")
    line = pub.read_text().strip()
    return line, line.split()[1]


def need_key(sess, out, path, confirm=False, purpose="", actions=None, target=None, kind=None):
    """Note a key the session uses, held in the broker's agent; apod loads it if it's missing
    (ssh-add asks for the passphrase on the user's terminal, after showing `purpose`). With
    `actions` (the actions that use the key), only when the session allows one of them outright
    (on `target`, else on anything in scope): otherwise the launch doesn't ask, and apod broker
    keys loads it if you approve such a request. `kind`, the key's type (its extension's table,
    whose ttl says how long it stays unlocked), is by default the extension being set up."""
    line, blob = pubkey_of(path)
    kind = kind or getattr(sess, "configuring", None)
    k = {"path": str(expand(path)), "confirm": bool(confirm)}
    keys = sess.cfg.setdefault("_keys", [])
    have = next((x for x in keys if x["path"] == k["path"] and x["confirm"] == k["confirm"]), None)
    if have is None:
        have = dict(k, types=[])
        keys.append(have)
    if kind and kind not in have.setdefault("types", []):
        have["types"].append(kind)
    if actions and not any(allowed(sess, a, target) for a in actions):
        return line, blob
    if blob not in agent_keys():
        e = next((e for e in out["need_keys"] if e["path"] == k["path"] and e["confirm"] == k["confirm"]), None)
        if e is None:
            e = dict(k, purpose=[], types=[])
            out["need_keys"].append(e)
        if purpose and purpose not in e["purpose"]:
            e["purpose"].append(purpose)
        if kind and kind not in e["types"]:
            e["types"].append(kind)
    return line, blob


def key_ttl(types, own=None, own_file=None):
    """(ttl, where it was set) for a key of these types (extension tables): the shortest of their
    TTLs (PATHS.key_ttl_from), with `own`, the identity's own tables (from `own_file`), over
    config.toml's. Raises BrokerError for a setting ssh-add wouldn't take."""
    best = None
    for kind in types or [None]:
        t = (own or {}).get(kind) if kind else None
        mine = t.get("ttl") if isinstance(t, dict) else None
        try:
            ttl, where = PATHS.key_ttl_from(kind, mine, f"{own_file}: [{kind}] ttl" if mine is not None else None,
                                            use_env=False)  # $APOD_SSH_TTL: the run's, not the broker's
        except paths.PathError as e:
            raise BrokerError(str(e)) from None
        if best is None or paths.ttl_seconds(ttl) < paths.ttl_seconds(best[0]):
            best = (ttl, where)
    return best


def short_where(where):
    """A TTL's source (key_ttl), with the home folder as ~."""
    home = os.path.expanduser("~")
    return where.replace(home + "/", "~/")


def short_home(p):
    home = os.path.expanduser("~")
    return "~" + p[len(home):] if p.startswith(home + "/") else p


# ---------------------------------------------------------------------------------------------
# Sessions

def git_identity(prof):
    """The identity's git identity, as apod gives it to the pod: its [git] (name, email,
    committer_*), else the host's global git config. Never the project's .git/config, which pods
    can edit."""
    git = prof["git"]

    def glob(key):
        return run_quiet(["git", "config", "--global", "--get", key]).stdout.strip()
    name = git.get("name") or glob("user.name")
    email = git.get("email") or glob("user.email")
    return {"name": git.get("committer_name") or name,
            "emails": sorted({e for e in (email, git.get("committer_email")) if e})}


def read_toml(f):
    try:
        return tomllib.loads(f.read_text()) if f.exists() else {}
    except tomllib.TOMLDecodeError as e:
        raise BrokerError(f"{f}: {e}")


def merge_config(base, over):
    """An identity's tables over the global config.toml's: tables merge key by key, and any other value
    (a table's key or hosts) in the identity replaces the global one."""
    out = dict(base)
    for k, v in over.items():
        out[k] = merge_config(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def renamed():
    """{old name: name} of the extensions' earlier names (a provider's renamed_from): their
    tables and actions still work, with a warning."""
    return {o: p.name for p in PROVIDERS.values() for o in getattr(p, "renamed_from", []) or []}


def renamed_tables(cfg, where, warnings):
    """Old extension names' tables under their new names (a table with the new name wins)."""
    for old, new in renamed().items():
        if isinstance(cfg.get(old), dict):
            t = cfg.pop(old)
            cfg.setdefault(new, t)
            if warnings is not None:
                warnings.append(f"{where}: [{old}] is now [{new}] (it still works for now)")
    return cfg


def renamed_action(a):
    p, sep, rest = a.partition(":")
    return f"{renamed()[p]}:{rest}" if sep and p in renamed() else a


def read_identity(spec):
    """The identity `spec` (a name, or its file), as identities.load
    reads it."""
    try:
        return identities.load(spec, guard=False)  # the broker mounts nothing; apod checks mounts at launch
    except identities.IdentityError as e:
        raise BrokerError(str(e))


def identity_file(prof):
    """The file an identity's settings are in, or would be."""
    return prof["file"]


def load_config(spec, warnings=None, prof=None):
    """The global config.toml's tables (settings shared by every identity: keys, the Radicle
    home, ...) under the identity's: its extension tables, and its role, scope, allow and deny
    from the top of the file. What a pod may do (role, scope) comes only from the identity and
    the launch."""
    prof = prof or read_identity(spec)
    glob = read_toml(GLOBAL_CONFIG)
    unknown = settings.take_tables(glob, GLOBAL_CONFIG)  # apod's and the broker's own: no extension's
    if warnings is not None:
        warnings += unknown
    for k in [k for k, v in glob.items() if not isinstance(v, dict)]:
        glob.pop(k)
        if warnings is not None:
            warnings.append(f"{GLOBAL_CONFIG}: {k} is ignored there (set it in an identity's identity.toml "
                            f"or at launch); it holds only settings shared by every identity")
    renamed_tables(glob, GLOBAL_CONFIG, warnings)
    cfg = renamed_tables(dict(prof["tables"]), identity_file(prof), warnings)
    if cfg.pop("elevate", None) is not None and warnings is not None:
        warnings.append(f"{identity_file(prof)}: [elevate] is ignored there: privileged targets are set for every "
                        f"identity, in {GLOBAL_CONFIG}")
    if "keys" in cfg and warnings is not None:
        warnings.append(f"{identity_file(prof)}: [keys] is ignored there: set a key's lifetime in its own table "
                        f"([ssh], [git-sign], [rad]: ttl = \"30m\"), or for every key in {GLOBAL_CONFIG}'s [keys]")
    for k in ("role", "scope", "allow", "deny"):
        if prof[k]:
            cfg[k] = prof[k]
    return merge_config(glob, cfg)


def session_defaults(cfg, role, launched, warnings):
    """{prefix: level}: the level of a pod's entries of each kind written without one, kind by
    kind: --role's (launched), else the extension's setting ([EXT] default_level = {KIND =
    LEVEL}), else the identity's role's, else the kind's own default."""
    bundle = role_of(role).get("default_level", {}) if role else {}
    out = {}
    for k in SCOPES.values():
        if not k.entry or not k.leveled:
            continue
        setting = (cfg.get(k.provider) or {}).get("default_level") if k.setting else None
        setting = setting if isinstance(setting, dict) else {}
        for where, lv in ((f"role {role}", bundle.get(k.prefix) if launched else None),
                          (f"[{k.provider}] default_level", setting.get(k.prefix)),
                          (f"role {role}", bundle.get(k.prefix)), ("", k.default)):
            if lv in k.levels:
                out[k.prefix] = lv
                break
            msg = f"{where}: {k.prefix} = {lv!r}: no such level (its levels: {', '.join(k.levels)})"
            if lv is not None and msg not in warnings:
                warnings.append(msg)
    return out


def register(r):
    sid = r.get("id") or secrets.token_hex(6)
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", sid):
        raise BrokerError("bad session id")
    # The identity: the file apod found, else the identity's name.
    spec = r.get("identity_file")
    if spec and "/" not in spec:
        raise BrokerError("--identity-file takes a path")
    prof = read_identity(spec or r.get("identity", ""))
    warnings = list(prof["warnings"]) + ([ASK_TIMEOUT_ERROR] if ASK_TIMEOUT_ERROR else [])
    cfg = load_config(None, warnings, prof)
    toml = identity_file(prof)
    r["identity_file"] = toml  # for the extensions' messages
    role = r.get("role") or cfg.get("role") or ""
    if role:
        role_of(role)  # fails on an unknown role
    git_id = git_identity(prof)
    sess = Session({"id": sid, "identity": r.get("identity", ""), "role": role,
                    "project": r.get("project", ""), "created": now(), "git_identity": git_id,
                    "cfg": {"_home": prof["home"]}})
    sess.defaults = session_defaults(cfg, role, bool(r.get("role")), warnings)
    # Launched from a herdr pane: requests waiting for approval show that pane as blocked.
    hz = herdr.target(r.get("herdr_pane"), r.get("herdr_socket"), r.get("herdr_agent"))
    if hz:
        sess.cfg["_herdr"] = hz
    # Launched from a Herdr app terminal: the broker writes that terminal's status while they wait.
    st = herdr.tty_target(r.get("status_tty"), r.get("status_agent"))
    if st:
        sess.cfg["_status_tty"] = st
    # The identity's additions to its role: allow = [...], deny = [...], as in roles.toml.
    for k in ("allow", "deny"):
        sess.extra[k] = [renamed_action(a) for a in cfg.get(k, [])]
        for prov in {a.split(":")[0] for a in sess.extra[k]}:
            if prov not in PROVIDERS and not any(c in prov for c in "*?["):
                warnings.append(f"{toml}: {k}: no extension {prov} is loaded")
    # The scope: the identity's entries, the launch's (--scope, and its presets' from the file each
    # names), those approved for the identity, then the project entries (the kind alone: gh, rad),
    # written or implied. A malformed entry the user wrote stops the launch; one the broker saved
    # is left out, with a warning, so as not to block every launch of the identity. An entry of a
    # kind no extension provides is left out, with a warning.
    project = {}  # prefix -> the level of a project entry written (None: the default)
    privileged = elevate().settings()  # config.toml's [elevate]: wrong, it stops the launch
    saved = load_grants()["identities"].get(sess.identity, {}).get("scope", [])
    files = r.get("scope_files") or []  # aligned with scope: a preset's file, "" for --scope
    launch = [(e, files[i] if i < len(files) else "") for i, e in enumerate(r.get("scope", []))]
    for e, where in [(e, toml) for e in cfg.get("scope", [])] + launch + [(e, None) for e in saved]:
        if e.strip():
            try:
                prefix, v, lv = parse_scope(e)
            except UnknownKind as ex:
                warnings.append(f"{ex}; ignored")
                continue
            except BrokerError as ex:
                if where is None:
                    warnings.append(f"ignoring saved entry in {GRANTS} (approved for identity {sess.identity}): {ex} "
                                    f"(apod broker grants rm {shlex.quote(sess.identity)} {shlex.quote(e)} removes it)")
                    continue
                raise BrokerError(f"{where}: {ex}" if where else str(ex)) from None
            if where is None and prefix == "ssh" and v and (m := elevate().covered(v, privileged)):
                warnings.append(f"ignoring saved entry in {GRANTS} (approved for identity {sess.identity}): {e}: {m} is a "
                                f"privileged target, approved each time or for a limited time only "
                                f"(apod broker grants rm {shlex.quote(sess.identity)} {shlex.quote(e)} removes it)")
                continue
            if v == "":
                project[prefix] = lv or project.get(prefix)
            else:
                sess.set_entry(prefix, v, lv)
    advance = elevate().launch(sess, r.get("elevate") or [], privileged)
    for k in list(SCOPES.values()):
        pcfg = cfg.get(k.provider) or {}
        if not k.project or not isinstance(pcfg, dict) or pcfg.get("enabled") is False or \
                (k.prefix not in project and not (k.implied and k.implied(pcfg))):
            continue
        try:
            values = k.project(pcfg, r) or []
        except Exception as e:  # one broken extension doesn't stop every pod
            print(f"apod-broker: {k.prefix}: project entry: {e!r}", file=sys.stderr, flush=True)
            continue
        for v in values:
            sess.set_entry(k.prefix, v, project.get(k.prefix), implied=k.prefix not in project)
    out = {"env": {"APOD_BROKER_SOCK": f"{POD_DIR}/broker.sock"}, "git_config": [], "mounts": [],
           "hosts": {}, "sysctls": {}, "start": [],
           "context": [], "need_keys": [], "providers": [], "warnings": warnings}
    start_agent()
    order = configure_order()
    off = {}
    for p in order:
        pcfg = cfg.get(p.name) or {}
        why = provider_off(p, sess, pcfg, out["providers"])
        if why:
            off[p.name] = why
            # A remote of the folder that this extension handles, left alone: say so at launch.
            urls = [u for u in r.get("remotes", []) for k in own_kinds(p.name)
                    if SCOPES[k].remote and SCOPES[k].remote(u)]
            if urls and why.startswith("nothing in scope"):
                out["warnings"].append(f"{urls[0]} is a {p.name} remote, but the broker's {p.name} extension "
                                       f"is off for this pod: see apod broker extensions {p.name}")
            continue
        try:
            sess.configuring = p.name  # the type of the keys it needs (need_key)
            if p.configure(sess, pcfg, r, out):
                out["providers"].append(p.name)
            else:
                off[p.name] = "not set up for this identity (see apod broker extensions " + p.name + ")"
        except BrokerError:
            raise
        except Exception as e:  # one broken extension doesn't stop every pod
            print(f"apod-broker: {p.name}.configure: {e!r}", file=sys.stderr, flush=True)
            out["warnings"].append(f"broker extension {p.name} failed ({e}); it's off for this pod")
            off[p.name] = "failed to set up"
        finally:
            sess.configuring = None
    # How long each key stays unlocked: the identity's own [TYPE] ttl, over config.toml's.
    own = renamed_tables(dict(prof["tables"]), toml, None)
    for k in sess.cfg.get("_keys", []) + out["need_keys"]:
        k["ttl"], k["ttl_from"] = key_ttl(k.get("types"), own, toml)
    # The agent holds a key once, for every pod: the shortest of the TTLs it's named with
    # elsewhere (other identities, running pods), as apod broker keys loads it.
    if out["need_keys"]:
        try:
            others = {k["path"]: k for k in key_report(skip=sid) if k.get("ttl")}
        except Exception as e:  # the launch's own TTL then
            print(f"apod-broker: key_report: {e!r}", file=sys.stderr, flush=True)
            others = {}
        for k in out["need_keys"]:
            o = others.get(k["path"])
            if o and paths.ttl_seconds(o["ttl"]) < paths.ttl_seconds(k["ttl"]):
                k["ttl"], k["ttl_from"] = o["ttl"], o.get("ttl_from", "")
    if r.get("elevate") and "ssh" not in out["providers"]:
        raise BrokerError(f"--elevate needs the broker's ssh extension, which is off for this pod: "
                          f"{off.get('ssh', 'not loaded')} (an [ssh] key in the identity or config.toml)")
    check_pod_setup(out)
    sess.cfg["_providers"] = out["providers"]
    sess.cfg["_off"] = off
    for name in off:  # the scope lists only what the pod can act on
        for k in own_kinds(name):
            sess.scope.pop(k, None)
    if off:
        out["context"].append("Broker extensions off for this pod: "
                              + "; ".join(f"{n} ({why})" for n, why in off.items()) + ".")
    with LOCK:
        if sid in SESSIONS:
            unregister(sid)
        SESSIONS[sid] = sess
        listen_session(sess)
        sess.save()
        elevate().launched(sess, advance)
    head = "The host's apod broker acts for this pod.\n" + sess.describe()
    return {"id": sid, "dir": str(sess.dir), "pod_dir": POD_DIR, "ask_timeout": ASK_TIMEOUT,
            "agent": str(AGENT), **out, "context": "\n".join([head] + out["context"]), **sess.summary(),
            "warnings": out["warnings"]}


# How an extension's mount is made: read-only or read-write, relabelled for the pod (:z); or
# read-only as the host labelled it, for the host's own files (the Nix store: relabelling it would
# change every file in it on the host).
MOUNT_MODES = ("ro", "rw", "ro-nolabel")


def check_pod_setup(out):
    """What extensions ask of the pod, before apod passes it to podman: mounts (their mode, no
    ':' or line breaks in their paths), host names (--add-host), network sysctls (--sysctl, net.*
    only: the pod's own network namespace) and commands the pod runs before the agent."""
    line = re.compile(r"[^\t\n\r]+")
    for m in out["mounts"]:
        if not isinstance(m, (list, tuple)) or len(m) != 3 or m[2] not in MOUNT_MODES or \
                not all(isinstance(x, str) and line.fullmatch(x) and ":" not in x for x in m[:2]):
            raise BrokerError(f"bad pod mount {m!r} (host path, pod path, mode: {', '.join(MOUNT_MODES)})")
    for name, addr in out["hosts"].items():
        if not re.fullmatch(r"[A-Za-z0-9.-]+", name) or not re.fullmatch(r"[0-9.]+|[0-9A-Fa-f:]+", addr):
            raise BrokerError(f"bad pod host entry {name} {addr}")
    for k, v in out["sysctls"].items():
        if not re.fullmatch(r"net\.[a-z0-9_.]+", k) or not re.fullmatch(r"[0-9 ]+", str(v)):
            raise BrokerError(f"bad pod sysctl {k}={v}")
    for argv in out["start"]:
        if not argv or not all(isinstance(a, str) and line.fullmatch(a) for a in argv):
            raise BrokerError(f"bad pod start command {argv!r}")


def unregister(sid):
    clear_needs(sid)
    with LOCK:
        elevate().end_session(sid)  # with the lock kept until it's out of SESSIONS: no window opens in between
        SESSIONS.pop(sid, None)
        for srv in SERVERS.pop(sid, []):
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(RDIR / sid, ignore_errors=True)
        (SDIR / f"{sid}.json").unlink(missing_ok=True)
        for p in PROVIDERS.values():
            if hasattr(p, "close"):
                p.close(sid)


# What apod and a running broker agree on: the names in registrations, sessions and events. A broker
# started by an apod that disagrees is told to restart (ensure). 2: "identity" for "profile". 3: gh
# secret set sealed in the pod (a broker before it would drop the sealed values and store an empty one).
# 4: privileged ssh targets, which an older broker would treat as any other host.
PROTOCOL = 4


def state():
    recheck_key_needs()
    with LOCK:
        return {"protocol": PROTOCOL,
                "sessions": [dict(s.data(), scope_list=s.scope_list(levels=True), name=s.title(), accounts=s.accounts())
                             for s in SESSIONS.values()],
                "pending": [p.ev for p in PENDING.values()],
                "needs": sorted(NEEDS.values(), key=lambda e: e["ts"]),
                "events": list(EVENTS)[-200:],
                "windows": elevate().report(),
                "grants": load_grants()["identities"],
                "ask_timeout": ASK_TIMEOUT}


def needed_keys():
    """Keys sessions use that the broker's agent doesn't hold (after a broker restart, a TTL)."""
    have, need = agent_keys(), []
    for s in SESSIONS.values():
        for k in s.cfg.get("_keys", []):
            try:
                if pubkey_of(k["path"])[1] not in have and k not in need:
                    need.append(k)
            except BrokerError:
                pass
    return need


def key_report(skip=None):
    """Every key the broker's agent should hold: those named in an identity's identity.toml (by each
    provider's keys(cfg)) and those running pods use. [{path, confirm, users, loaded, error, ttl,
    ttl_from}]: ttl, how long it stays unlocked, is the shortest of those it's named with (a
    identity's own [TYPE] ttl, else config.toml's: key_ttl)."""
    have, keys = agent_keys(), {}

    def note(path, confirm, user, ttl=None):
        p = str(expand(path))
        k = keys.setdefault(p, {"path": p, "confirm": False, "users": []})
        k["confirm"] = k["confirm"] or bool(confirm)
        if user and user not in k["users"]:
            k["users"].append(user)
        if isinstance(ttl, BrokerError):
            k.setdefault("ttl_error", str(ttl))
        elif ttl and ("ttl" not in k or paths.ttl_seconds(ttl[0]) < paths.ttl_seconds(k["ttl"])):
            k["ttl"], k["ttl_from"] = ttl
    for f in [None] + identities.names():  # None: the global config.toml
        try:
            if f is None:
                cfg = read_toml(GLOBAL_CONFIG)
            else:
                prof = read_identity(f)
                if not prof["broker"]:
                    continue  # no settings, or no broker: nothing here the broker would use
                cfg = load_config(f, prof=prof)
        except (OSError, BrokerError):
            continue
        who = "all identities" if f is None else f
        own = None if f is None else renamed_tables(dict(prof["tables"]), identity_file(prof), None)
        for p in PROVIDERS.values():
            if hasattr(p, "keys") and isinstance(cfg.get(p.name), dict) and cfg[p.name].get("enabled") is not False:
                for path, confirm in p.keys(cfg[p.name]):
                    path = str(expand(path))
                    try:
                        ttl = key_ttl([p.name], own, None if f is None else identity_file(prof))
                    except BrokerError as e:
                        ttl = e
                    if f is not None and any(u.startswith("all identities [")
                                                  for u in keys.get(path, {}).get("users", [])):
                        note(path, confirm, None, ttl)  # inherited from the global file, perhaps with its own ttl
                        continue
                    note(path, confirm, f"{who} [{p.name}]", ttl)
    for s in list(SESSIONS.values()):
        if s.id == skip:  # registering again: its old keys' TTLs are out of date
            continue
        for k in s.cfg.get("_keys", []):
            listed = keys.get(k["path"], {}).get("users", [])
            ttl = (k["ttl"], k.get("ttl_from", "")) if k.get("ttl") else None
            if not any(u.startswith((f"{s.identity} [", "all identities [")) for u in listed):
                kinds = ", ".join(k.get("types") or [])
                note(k["path"], k["confirm"], f"{s.identity} (running pod{': ' + kinds if kinds else ''})", ttl)
            else:
                note(k["path"], k["confirm"], None, ttl)
    for k in keys.values():
        try:
            k["loaded"] = pubkey_of(k["path"])[1] in have
        except BrokerError as e:
            k["loaded"], k["error"] = False, str(e)
        if "ttl" not in k and "ttl_error" in k:
            k.setdefault("error", k["ttl_error"])  # only named with a setting ssh-add wouldn't take
        if "ttl" not in k and "error" not in k:
            try:
                k["ttl"], k["ttl_from"] = key_ttl([])
            except BrokerError as e:
                k["error"] = str(e)
    return list(keys.values())


KEY_RECHECK = {"at": 0.0}


def recheck_key_needs(force=False):
    """Take out of "Needs you" the entries of keys that weren't loaded (agent_refusal) once the
    broker's agent holds the session's keys of that type again (apod broker keys, a launch, or
    ssh-add): every few seconds at most, unless forced."""
    with LOCK:
        waiting = [(key, e) for key, e in NEEDS.items()
                   if (e.get("upstream") or {}).get("refused") == "key-not-loaded"]
    if not waiting or (not force and time.monotonic() - KEY_RECHECK["at"] < 5):
        return []
    KEY_RECHECK["at"] = time.monotonic()
    have, gone = agent_keys(), []
    for key, e in waiting:
        sess = SESSIONS.get(key[0])
        if sess is None:
            continue
        mine = sess.cfg.get("_keys", [])
        # The keys of the request's type; a session saved before keys had types: all of them.
        typed = any(k.get("types") for k in mine)
        used = [k for k in mine if e.get("kind") in (k.get("types") or [])] if typed else mine
        try:
            if not used or any(pubkey_of(k["path"])[1] not in have for k in used):
                continue
        except (BrokerError, OSError, IndexError):  # IndexError: an empty .pub
            continue
        with LOCK:
            if NEEDS.get(key) is e:
                gone.append(NEEDS.pop(key))
        herdr.unblocked(sess, e)
    return gone


def admin_call(path, body):
    if path == "/register":
        return register(body)
    if path == "/unregister":
        unregister(body["id"])
        return {"ok": True}
    if path == "/decide":
        return decide(int(body["id"]), body["how"], body.get("time"))
    if path == "/windows/revoke":
        return {"target": elevate().revoke(int(body["id"]))}
    if path == "/dismiss":
        return dismiss(int(body["id"]))
    if path == "/grants/remove":
        with LOCK:
            g = load_grants()
            saved = g["identities"].get(body["identity"], {})
            for k in ("allow", "scope"):
                if body["entry"] in saved.get(k, []):
                    saved[k].remove(body["entry"])
            if saved and not saved["allow"] and not saved["scope"]:
                g["identities"].pop(body["identity"])
            save_grants(g)
        return {"ok": True}
    if path == "/scope/set":  # {session, entry, replace: [kind, value] or none}
        return set_scope(body["session"], body["entry"], body.get("replace"))
    if path == "/scope/remove":
        with LOCK:
            sess = SESSIONS[body["session"]]
            kind, v = body.get("kind"), body["value"]
            sess.remove_entry(kind, v)
            if kind == "ssh":
                elevate().scope_removed(sess.id, v)
            for k in ("actions", "unscoped"):
                if v in sess.grants[k]:
                    sess.grants[k].remove(v)
            sess.save()
        return {"ok": True}
    if path == "/state":
        if "tui_notifies" in body:  # apod broker ui: True while it runs, False as it quits
            TUI["seen"] = time.monotonic() if body["tui_notifies"] is True else 0.0
        if "tui_status" in body:  # apod broker ui in a Herdr app terminal: the same for "needs you"
            if body["tui_status"] is True:
                TUI["status"] = time.monotonic()
            elif TUI["status"]:
                # It quit: the requests still waiting show in their agents' terminals from now on.
                TUI["status"] = 0.0
                with LOCK:
                    pend = [p.ev for p in PENDING.values()]
                    needs = list(NEEDS.values())
                for ev in pend:
                    herdr.blocked(SESSIONS.get(ev["session"]), ev, pane=False)
                for ev in needs:
                    herdr.blocked(SESSIONS.get(ev["session"]), ev, pane=False, msg=needs_msg(ev))
        return state()
    if path == "/keys":
        return {"keys": key_report(), "need_keys": needed_keys(), "agent": str(AGENT)}
    if path == "/keys/loaded":  # apod broker keys and apod loaded keys: what they fixed
        return {"cleared": [e["id"] for e in recheck_key_needs(force=True)]}
    if path == "/stop":
        def stop():
            time.sleep(0.2)
            elevate().shutdown()
            p = AGENT_PROC.get("p")
            if p:
                p.terminate()
            os._exit(0)
        threading.Thread(target=stop, daemon=True).start()
        return {"ok": True}
    raise BrokerError(f"unknown admin call {path}")


class AdminHandler(Handler):
    def do_POST(self):
        self.close_connection = True
        try:
            body = json.loads(read_body(self) or b"{}")
            self.send_json(admin_call(self.path, body))
        except (BrokerError, KeyError, ValueError, TypeError, AttributeError) as e:
            self.send_json({"error": str(e)}, 400)


def live_pods():
    """The broker session ids of the pods podman has (running or not), or None if podman can't say."""
    try:
        r = subprocess.run(["podman", "ps", "-a", "--filter", "label=apod.broker",
                            "--format", '{{index .Labels "apod.broker"}}'],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return set(r.stdout.split()) if r.returncode == 0 else None


def prune_loop(every=300, grace=600):
    """Ends sessions whose pod is gone (apod killed before it could unregister): their sockets,
    approvals and scope shouldn't outlive the pod. A session younger than grace may still be
    launching its pod."""
    while True:
        live = live_pods()
        if live is not None:
            for sid, sess in list(SESSIONS.items()):
                if sid not in live and now() - sess.created > grace:
                    print(f"apod-broker: session {sid} ({sess.identity}): its pod is gone; ending it",
                          file=sys.stderr, flush=True)
                    unregister(sid)
        time.sleep(every)


def watch_admin(leave, every=2):
    """Ends this broker once its admin socket is gone, or is another broker's: at logout, systemd
    removes $XDG_RUNTIME_DIR and the sockets in it. No apod could reach this broker any more, and
    the next launch starts another one, which would share its state files with this one."""
    def ident():
        try:
            st = os.stat(ADMIN)
            return st.st_dev, st.st_ino
        except OSError:
            return None
    mine = ident()
    while True:
        time.sleep(every)
        if ident() != mine:
            print(f"apod-broker: my admin socket {ADMIN} is gone (its folder removed at logout?) or another "
                  f"broker's: exiting", file=sys.stderr, flush=True)
            leave()


def serve():
    for d in (BDIR, SDIR, BDIR / "home", BDIR / "tmp"):
        d.mkdir(parents=True, exist_ok=True)
    os.chmod(BDIR, 0o700)
    try:
        PATHS.ensure_runtime()  # the sockets' folder: yours, mode 0700
    except paths.PathError as e:
        sys.exit(f"apod-broker: {e}")
    RDIR.mkdir(exist_ok=True)
    shutil.rmtree(BDIR / "tmp", ignore_errors=True)
    (BDIR / "tmp").mkdir()
    (BDIR / "ui.json").unlink(missing_ok=True)  # left by the web page earlier versions had
    global COUNTER
    last = 0
    try:
        with LOGF.open() as f:
            for line in f:
                try:
                    last = max(last, json.loads(line).get("id", 0))
                except ValueError:
                    pass
    except OSError:
        pass
    COUNTER = itertools.count(last + 1)
    if ADMIN.exists():
        try:
            client("/state", {})
            sys.exit("apod-broker: already running")
        except (OSError, BrokerError):
            ADMIN.unlink()
    start_agent()
    for d in RDIR.iterdir():
        if d.is_dir() and not (SDIR / f"{d.name}.json").is_file():
            # A pod's folder without saved state, or from before the state moved out of it (a pod could
            # have edited that one): the session is gone.
            shutil.rmtree(d, ignore_errors=True)
    for f in SDIR.glob("*.json"):
        try:
            raw = json.loads(f.read_text())
            sess = Session(raw)
            if "profile" in raw:  # saved by an apod from before the rename: rewrite it in the new form
                sess.save()
        except (OSError, ValueError):
            f.unlink(missing_ok=True)
            shutil.rmtree(RDIR / f.stem, ignore_errors=True)
            continue
        bad = sess.malformed()
        for prefix, v in bad:
            print(f"apod-broker: session {sess.id}: ignoring saved entry {prefix}:{v}, which {prefix} can't mean",
                  file=sys.stderr)
            sess.remove_entry(prefix, v)
        if bad:
            sess.save()
        try:
            SESSIONS[sess.id] = sess
            listen_session(sess)
        except (OSError, BrokerError) as e:
            SESSIONS.pop(sess.id, None)
            print(f"apod-broker: dropping session {sess.id}: {e}", file=sys.stderr)
            f.unlink(missing_ok=True)
            shutil.rmtree(RDIR / f.stem, ignore_errors=True)

    herdr.release_all(SESSIONS.values())
    threading.Thread(target=prune_loop, daemon=True).start()

    def term(*_):
        elevate().shutdown()
        p = AGENT_PROC.get("p")
        if p:
            p.terminate()
        os._exit(0)

    def orphaned():
        elevate().shutdown()
        p = AGENT_PROC.get("p")
        if p:
            p.kill()  # not terminate: ssh-agent would remove its socket, which may be a new broker's now
        os._exit(0)
    signal.signal(signal.SIGTERM, term)
    admin = UnixServer(str(ADMIN), AdminHandler)
    os.chmod(ADMIN, 0o600)
    threading.Thread(target=watch_admin, args=(orphaned,), daemon=True).start()
    if ASK_TIMEOUT_ERROR:
        print(f"apod-broker: {ASK_TIMEOUT_ERROR}", file=sys.stderr, flush=True)
    print(f"apod-broker: up ({len(SESSIONS)} sessions; providers: {', '.join(PROVIDERS)})", file=sys.stderr, flush=True)
    admin.serve_forever()


# ---------------------------------------------------------------------------------------------
# Client side (apod and apod broker ...)

class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout=None):
        super().__init__("localhost", timeout=timeout)
        self.sock_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(self.sock_path))


def client(path, body, timeout=120):
    c = UnixHTTP(ADMIN, timeout)
    c.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
    r = c.getresponse()
    out = json.loads(r.read() or b"{}")
    if r.status != 200:
        raise BrokerError(out.get("error", f"broker answered {r.status}"))
    return out


def broker_state():
    """The running broker's /state, refused if the broker is from another version of apod (it names
    sessions and events differently: print_event and `apod broker sessions` would fail on them)."""
    st = client("/state", {})
    check_protocol(st)
    return st


def check_protocol(st):
    if st.get("protocol") != PROTOCOL:
        sys.exit("apod-broker: the running broker is from another version of apod (it names sessions and "
                 "approvals, or reads requests, differently): run `apod broker restart`, or `apod broker stop` first. Pods "
                 "already running keep their sessions across a restart.")


def ensure(script, quiet=False):
    """Start the broker if it isn't running. What's wrong with its settings goes to stderr, unless
    quiet (a launch: register says it)."""
    try:
        st = client("/state", {}, timeout=5)
    except (OSError, BrokerError, ValueError):
        pass
    else:
        check_protocol(st)
        return
    BDIR.mkdir(parents=True, exist_ok=True)
    try:
        PATHS.ensure_runtime()  # here too, to say what's wrong with it
    except paths.PathError as e:
        sys.exit(f"apod-broker: {e}")
    cmd = [sys.executable, str(script), "serve"]
    if PATHS.selinux.exists() and shutil.which("runcon") and shutil.which("selinuxenabled") \
            and subprocess.run(["selinuxenabled"]).returncode == 0:
        # apod selinux install: pods may connect to the broker's sockets if it runs at s0 (MCS:
        # a container can only reach a peer its categories dominate).
        cmd = ["runcon", "-l", "s0", *cmd]
    with PATHS.daemon_log.open("a") as log:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=log, start_new_session=True, cwd=str(BDIR))
    for _ in range(50):
        time.sleep(0.1)
        try:
            client("/state", {}, timeout=5)
            if ASK_TIMEOUT_ERROR and not quiet:  # the new broker's too: it has this environment
                print(f"apod broker: {ASK_TIMEOUT_ERROR}", file=sys.stderr)
            return
        except (OSError, BrokerError, ValueError):
            pass
    sys.exit(f"apod-broker: didn't start; see {PATHS.daemon_log}")


def key_held(path, agent):
    """Whether the agent at `agent` holds the key at `path` (by its .pub file)."""
    try:
        blob = pubkey_of(path)[1]
    except (BrokerError, OSError, IndexError):
        return False
    r = run_quiet(["ssh-add", "-L"], env=dict(os.environ, SSH_AUTH_SOCK=agent))
    return any(len(line.split()) >= 2 and line.split()[1] == blob for line in r.stdout.splitlines())


def keys_lock(keys, agent):
    """Take the lock that launches asking for keys share (apod: keys.lock next to the agent's
    socket), so that two terminals don't ask for the same passphrases: while another holds it,
    wait until it's free or every key is loaded; Enter stops waiting. Returns the open lock file
    (closing it releases the lock), or None."""
    try:
        f = open(Path(agent).parent / "keys.lock", "w")
    except OSError:
        return None

    def locked():
        """Whether the lock is taken here, or can't be (go on without it rather than wait)."""
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        except OSError:
            pass
        return True
    if locked():
        return f
    tty = sys.stdin.isatty()
    print("apod broker: another apod is asking for these keys, in another terminal: waiting for it."
          + ("\nPress Enter to ask here instead." if tty else ""), file=sys.stderr)
    # A passphrase typed here by mistake isn't shown (and isn't used).
    echo = None
    if tty:
        try:
            echo = termios.tcgetattr(sys.stdin)
            quiet = termios.tcgetattr(sys.stdin)
            quiet[3] &= ~termios.ECHO
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, quiet)
        except termios.error:
            echo = None
    try:
        while True:
            if locked() or all(key_held(k["path"], agent) for k in keys):
                return f
            if not tty:
                time.sleep(1)
            elif select.select([sys.stdin], [], [], 1)[0]:
                sys.stdin.readline()
                return f
    finally:
        if echo is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, echo)


def add_keys(keys, agent, ttl):
    """Load keys into the broker's agent, each for its own ttl (key_report), else `ttl` (ssh-add
    -t); ssh-add asks for passphrases on this terminal, unless another apod loads a key meanwhile
    (keys_lock). Returns how many loaded."""
    n = 0
    lock = keys_lock(keys, agent)
    try:
        for k in keys:
            if key_held(k["path"], agent):
                print(f"apod broker: {k['path']}: already unlocked (by another apod)", file=sys.stderr)
                n += 1
                continue
            print(f"\napod broker: {short_home(k['path'])}: for {', '.join(k.get('users') or ['-'])}; "
                  f"stays unlocked for {k.get('ttl') or ttl}" + (f" ({short_where(k['ttl_from'])})" if k.get("ttl_from") else ""),
                  file=sys.stderr)
            n += add_key(k, agent, k.get("ttl") or ttl)
    finally:
        if lock:
            lock.close()
    return n


def add_key(k, agent, ttl):
    """Load one key (add_keys); 1 if loaded, else 0."""
    cmd = ["ssh-add", "-q", "-t", ttl] + (["-c"] if k.get("confirm") else []) + [k["path"]]
    if subprocess.call(cmd, env=dict(os.environ, SSH_AUTH_SOCK=agent)):
        print(f"apod broker: couldn't load {k['path']}", file=sys.stderr)
        return 0
    return 1


def cleared():
    """Take out of "Needs you" what loading keys fixed (/keys/loaded), and say so. (A broker
    started before /keys/loaded clears them on its own, or never: nothing to say then.)"""
    try:
        ids = client("/keys/loaded", {}).get("cleared") or []
    except (OSError, BrokerError, ValueError):
        return
    if ids:
        print(f"apod broker: no longer blocked on a key: request{'s' if len(ids) > 1 else ''} "
              f"{', '.join(map(str, ids))} (tell the agent to retry)", file=sys.stderr)


def fmt_time(ts):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts))


def fmt_window(w):
    """An open window (elevate.report), in a few words."""
    fmt = elevate().fmt_secs
    return f"ssh:{w['target']}  " + (f"{fmt(w['left'])} left of {fmt(w['seconds'])}, {w['open']} open" if w["started"]
                                     else f"{fmt(w['seconds'])}, approved at launch, not started")


def print_event(e):
    tg = ", ".join(fmt_target(tuple(t)) for t in e.get("targets", []))
    line = f"{e['id']:>5}  {fmt_time(e['ts'])}  {e['identity']:<14} {e['decision']:<20} {e['request']}"
    if tg:
        line += f"  [{tg}]"
    if e.get("reason") and not e["decision"].startswith("allowed"):
        line += f"\n       {e['reason']}"
    up = e.get("upstream")
    if up:
        what = up.get("cause") or ((up.get("detail") or "").splitlines() or [""])[-1]
        head = (f"BLOCKED by {up['by']}" if up.get("pod_can_fix") is False else
                f"refused by {up['by']}" if up.get("cause") else f"failed ({up['by']})")
        line += f"\n       {head}: {what or '-'}" + (f" · fix: {up['fix']}" if up.get("fix") else "")
    print(line)


def provider_source(p):
    """The file a provider was loaded from, and whether it's one of the shipped extensions."""
    f = getattr(sys.modules.get(type(p).__module__), "__file__", None)
    return f, bool(f) and Path(f).resolve().parent == SHIPPED_EXTENSIONS.resolve()


def md_section(text, anchor):
    """The section of a Markdown text under the heading whose GitHub anchor is ANCHOR."""
    lines, out, level, fence = text.splitlines(), None, 0, False
    for line in lines:
        if line.lstrip().startswith("```"):
            fence = not fence
        m = None if fence else re.match(r"(#+) (.*)", line)
        if m and out is not None and len(m.group(1)) <= level:
            break
        if m and out is None:
            slug = re.sub(r"[^\w\- ]", "", m.group(2).strip().lower()).replace(" ", "-")
            if slug == anchor:
                out, level = [line], len(m.group(1))
                continue
        if out is not None:
            out.append(line)
    return "\n".join(out).strip() + "\n" if out else ""


def wrap(text, indent="  "):
    import textwrap
    return textwrap.fill(text, 100, initial_indent=indent, subsequent_indent=indent + "    ",
                         break_on_hyphens=False, break_long_words=False)


def extension_list():
    rows = []
    for name, p in PROVIDERS.items():
        f, shipped = provider_source(p)
        rows.append(f"{name:<12} {getattr(p, 'description', '') or '(no description)'}"
                    + ("" if shipped else f"  [{f}]"))
    return "\n".join(rows) + "\n\napod broker extensions NAME: its guide, what each role may do with it, its scope kinds.\n"


def extension_info(name):
    p = PROVIDERS.get(name)
    if p is None:
        raise BrokerError(f"no extension {name!r} (loaded: {', '.join(PROVIDERS)})")
    f, shipped = provider_source(p)
    out = [f"{name}: {getattr(p, 'description', '') or '(no description)'}",
           f"loaded from {f}" + ("" if shipped else " (yours)")]
    if getattr(p, "requires", None):
        out.append(f"needs: {', '.join(p.requires)} (on only when they are)")
    guide, where = getattr(p, "guide", ""), ""
    if guide:
        path, _, anchor = guide.partition("#")
        try:
            where = md_section((CHECKOUT / path).read_text(), anchor)
        except OSError:
            where = ""
        where = where and where + f"\n(from {path}; links are relative to it)\n"
    if not where:
        where = (getattr(sys.modules.get(type(p).__module__), "__doc__", None) or "").strip() + "\n"
    out += ["", where.rstrip(), ""]
    prefix = name + ":"
    mine = [k for k in SCOPES.values() if k.provider == name and k.entry]
    if mine:
        out.append("Levels (what a target at each level allows without asking; each includes the ones before it):")
        for k in mine:
            out += levels_lines(k)
    other = [(k, lv, [a for a in k.acts[lv] if a.startswith(prefix)]) for k in SCOPES.values()
             if k.provider != name and k.entry for lv in k.levels]
    other = [x for x in other if x[2]]
    if other:
        out.append("Its actions in other kinds' levels:")
        out += [wrap(f"{k.prefix} {lv}: {', '.join(acts)}") for k, lv, acts in other]
    if not mine and not other:
        out.append(f"No level holds its actions: allow = [\"{name}:ACTION\"] in an identity allows them.")
    never = [a[len(prefix):] for a in HARD_DENY if a.startswith(prefix)]
    if never:
        out.append(wrap(f"Never allowed: {', '.join(never)}", ""))
    kinds = [k for k in SCOPES.values() if k.provider == name and k.entry]
    if kinds:
        out.append("Scope kinds:")
        out += [f"  {k.prefix + ':':<12} {k.help}" for k in kinds]
    own = own_kinds(name) if getattr(p, "needs_target", True) else []
    req = getattr(p, "requires", []) or []
    out.append(f"On for a pod when: it's set up in identity.toml (its guide says how)"
               + (f", {', '.join(req)} is on" if req else "")
               + (f", and the pod's scope has an entry of kind {' or '.join(k + ':' for k in own)}" if own else "")
               + ". Its keys are asked for only when the pod's levels or allow use them.")
    out.append(f"Off for an identity: [{name}] enabled = false in its identity.toml.")
    return "\n".join(out) + "\n"


def group_actions(actions):
    """["gh:pr list", "gh:pr view", "github:fetch"] -> {"gh": [("pr", ["list", "view"])], "github":
    [("", ["fetch"])]}: by provider, then by command (two words for api and graphql: "api GET",
    "graphql query"); actions alone in their group go together, under "", at the end."""
    by = {}
    for a in dict.fromkeys(actions):
        prov, _, act = a.partition(":")
        words = act.split(" ")
        n = 2 if words[0] in ("api", "graphql") and len(words) > 2 else 1
        by.setdefault(prov, {}).setdefault(" ".join(words[:n]), []).append(" ".join(words[n:]))
    out = {}
    for prov, groups in by.items():
        lines, solo = [], []
        for key, rests in groups.items():
            if "" in rests or len(rests) == 1:  # "fetch, fetch public"; a command on its own
                solo += [f"{key} {r}".strip() for r in rests]
            else:
                lines.append((key, rests))
        out[prov] = lines + ([("", solo)] if solo else [])
    return out


def pack(items, first, rest, width):
    """Lines of items joined by ", ", starting with first, then rest; an item is never split."""
    lines, cur = [], first
    for i, it in enumerate(items):
        piece = it + ("," if i < len(items) - 1 else "")
        if cur.strip() and len(cur) + 1 + len(piece) > width and cur not in (first, rest):
            lines.append(cur)
            cur = rest
        cur += ("" if cur in (first, rest) else " ") + piece
    return lines + [cur]


def levels_lines(k, indent="  ", upto=None):
    """A kind's levels and their actions (up to a level), for apod broker scopes KIND, roles NAME
    and extensions NAME."""
    lines = []
    for lv in k.levels[:k.rank(upto) + 1 if upto else None]:
        name = lv or "in scope"
        tag = " (default)" if lv == k.default and k.leveled else ""
        lines.append(wrap(f"{k.prefix} {name}{tag}: " + (", ".join(k.acts[lv]) or "-"), indent))
    return lines


def kind_summary(k):
    """A kind's levels and default, in a line."""
    bits = []
    if k.leveled:
        bits.append(f"levels {', '.join(k.levels)}; default {k.default}"
                    + (f" ([{k.provider}] default_level changes it)" if k.setting else ""))
    else:
        bits.append("no levels: in scope allows its actions")
    return "; ".join(bits)


def role_actions(name, raw=None):
    """What a role allows on its project: the actions of the levels it gives each kind (the
    kind's own default where it says nothing), and its allow. For apod new."""
    r = role_of(name, raw)
    acts = []
    for k in SCOPES.values():
        if k.entry:
            lv = r.get("default_level", {}).get(k.prefix, k.default)
            lv = lv if lv in k.levels or lv not in k.former_levels else k.default
            if lv in k.levels:
                acts += [a for x in k.levels[:k.rank(lv) + 1] for a in k.acts[x]]
    return list(dict.fromkeys(acts + list(r.get("allow", []))))


def roles_text(only=None, width=None):
    """apod broker roles: each role's default levels, and what it allows on anything in scope."""
    import textwrap
    raw = load_roles()
    if only is not None:
        role_of(only, raw)
    width = width or min(shutil.get_terminal_size((100, 24)).columns, 110)
    tty = sys.stdout.isatty()
    bold = (lambda t: f"\x1b[1m{t}\x1b[0m") if tty else (lambda t: t)
    dim = (lambda t: f"\x1b[2m{t}\x1b[0m") if tty else (lambda t: t)
    out = []
    for name in ([only] if only else raw):
        r = raw[name]
        if "error" in r:
            out += [bold(name), f"  {r['error']}", ""]
            continue
        out += [bold(name)] + textwrap.wrap(r.get("description", ""), width, initial_indent="  ", subsequent_indent="  ")
        lv = {k: v for k, v in r.get("default_level", {}).items()
              if k not in SCOPES or SCOPES[k].leveled}  # not a kind that has no levels (any more)
        out += pack([f"{k} {v}" for k, v in lv.items()], dim("  default levels: "), "    ", width) if lv else \
            [dim("  default levels: each kind's own")]
        for key, label in (("allow", "on anything in scope (allow): "), ("deny", "never (deny): ")):
            if r.get(key):
                out += pack(list(r[key]), dim(f"  {label}"), "    ", width)
        if only:
            out.append(dim("  what its levels allow (apod broker scopes KIND):"))
            for k in SCOPES.values():
                if k.entry and k.leveled:
                    out += levels_lines(k, "    ", lv[k.prefix] if lv.get(k.prefix) in k.levels else k.default)
        out.append("")
    if not only:
        out.append(dim("A kind a role doesn't name takes its own default: apod broker scopes lists them."))
    return "\n".join(out).rstrip() + "\n"


def roles_plain():
    """For scripts (apod's wizard and completion): NAME<TAB>description<TAB>what it allows on its
    project (its levels' actions and its allow), comma-separated."""
    raw = load_roles()
    return "".join(f"{n}\t{raw[n].get('description', '')}\t{','.join(role_actions(n, raw))}\n" for n in raw
                   if "error" not in raw[n])


USAGE = """usage: apod broker [ui]                      approve requests in a terminal UI
       apod broker log [-f] [-n N] | pending | sessions | roles [NAME] | scopes [KIND] | extensions [NAME]
       apod broker allow ID [--session|--identity|--for TIME] | deny ID | dismiss ID
       apod broker windows | revoke ID
       apod broker grants [rm IDENTITY ENTRY] | keys | restart | stop"""


def main(argv, script):
    cmd, args = (argv[0], argv[1:]) if argv else ("help", [])
    if cmd == "serve":
        serve()
        return 0
    try:
        if cmd == "register":
            # register --id ID --identity P [--identity-file F] --project DIR [--role R] [--gh-user U] [--scope S]... [--scope-in FILE S]... [--remote URL]... [--origin URL] [--repo DIR ORIGIN]...
            # --scope-in: a preset's entry, and its file, which an error names. Both go in scope,
            # so that a broker started before scope_files still gets the presets' entries.
            # --repo: a repository mounted read-write, and its origin's URL (empty: none).
            # --elevate: a privileged target, ssh:USER@HOST[=TIME] (elevate.py).
            r = {"scope": [], "scope_files": [], "remotes": [], "repos": [], "elevate": []}
            it = iter(args)
            for a in it:
                k = a.lstrip("-").replace("-", "_")
                if k == "scope":
                    r["scope"].append(next(it))
                    r["scope_files"].append("")
                elif k == "scope_in":
                    r["scope_files"].append(next(it))
                    r["scope"].append(next(it))
                elif k == "remote":
                    r["remotes"].append(next(it))
                elif k == "elevate":
                    r["elevate"].append(next(it))
                elif k == "repo":
                    r["repos"].append([next(it), next(it)])
                else:
                    r[k] = next(it)
            ensure(script, quiet=True)
            out = client("/register", r)
            for w in out.get("warnings", []):
                print(f"apod broker: {w}", file=sys.stderr)
            print(json.dumps(out))
        elif cmd == "check-scope":
            # check-scope ENTRY...: for apod (resume drops a recorded entry that's malformed), a
            # line "INDEX<TAB>ERROR" for each malformed entry, counted from 0. A kind no extension
            # provides isn't malformed: registering leaves it out with a warning.
            for i, e in enumerate(args):
                try:
                    parse_scope(e)
                except UnknownKind:
                    pass
                except BrokerError as ex:
                    print(f"{i}\t{' '.join(str(ex).split())}")
        elif cmd == "check-elevate":
            # check-elevate TARGET...: the same for a recorded --elevate that's no longer one of
            # config.toml's targets. A mistake in [elevate] is for the launch to say.
            try:
                s = elevate().settings()
            except BrokerError:
                return 0
            for i, e in enumerate(args):
                try:
                    elevate().find(e, s)
                except BrokerError as ex:
                    print(f"{i}\t{' '.join(str(ex).split())}")
        elif cmd == "unregister":
            client("/unregister", {"id": args[0]}, timeout=10)
        elif cmd == "ensure":
            ensure(script)
        elif cmd == "keys":
            ensure(script)
            r = client("/keys", {})
            if PATHS.env.get("APOD_SSH_TTL"):  # for this run: over every key's own TTL
                try:
                    envttl = PATHS.key_ttl()
                except paths.PathError as e:
                    sys.exit(f"apod broker: {e}")
                for k in r["keys"]:
                    k["ttl"], k["ttl_from"] = envttl, "$APOD_SSH_TTL"
            if not r["keys"]:
                tables = ", ".join(f"[{n}]" for n, p in PROVIDERS.items() if hasattr(p, "keys"))
                print(f"apod broker: no keys to load: neither {GLOBAL_CONFIG} nor an identity's identity.toml names one "
                      f"(in {tables}), and no running pod uses one", file=sys.stderr)
                return 0
            width = max(len(short_home(k["path"])) for k in r["keys"])
            twidth = max(len(k.get("ttl") or "") for k in r["keys"])
            print(f"apod broker: keys for the broker's agent ({short_home(r['agent'])}); TTL: how long one "
                  f"stays unlocked once loaded")
            for k in r["keys"]:
                status = "loaded" if k["loaded"] else "error" if k.get("error") else "to load"
                print(f"  {status:<8} {short_home(k['path']):<{width}}  {k.get('ttl') or '-':<{twidth}}  "
                      f"{', '.join(k['users'])}" + (f"\n           {k['error']}" if k.get("error") else "")
                      + (f"\n           (ignored: {k['ttl_error']})" if k.get("ttl_error") and not k.get("error") else ""))
            sys.stdout.flush()
            todo = [k for k in r["keys"] if not k["loaded"] and not k.get("error")]
            if not todo:
                print("apod broker: every key is already loaded, nothing to do", file=sys.stderr)
                cleared()
                return 0
            try:
                ttl = PATHS.key_ttl()
            except paths.PathError as e:
                sys.exit(f"apod broker: {e}")
            n = add_keys(todo, r["agent"], ttl)
            print(f"apod broker: loaded {n} of {len(todo)} key(s)", file=sys.stderr)
            if n:
                cleared()
        elif cmd == "keys-loaded":
            # for apod, once it loaded keys at launch: the "Needs you" entries they fix
            cleared()
        elif cmd in ("allow", "deny"):
            if not args or "--role" in args:
                sys.exit(f"usage: apod broker {cmd} ID" + (" [--session|--identity] (approvals are saved "
                                                            "for the identity now, not the role)" if cmd == "allow" else ""))
            window = None
            if cmd == "allow" and "--for" in args[1:]:
                i = args.index("--for")
                window = args[i + 1]
                args = args[:i] + args[i + 2:]
                if len(args) > 1:
                    sys.exit("apod broker allow: --for goes alone: a privileged target is allowed for a limited time only")
            if bad := [a for a in args[1:] if a not in ("--session", "--identity")]:
                sys.exit(f"apod broker {cmd}: unknown option {bad[0]} (usage: apod broker {cmd} ID"
                         + (" [--session|--identity|--for TIME]" if cmd == "allow" else "") + ")")
            how = ("window" if window is not None else "deny" if cmd == "deny" else "identity" if "--identity" in args else
                   "session" if "--session" in args else "once")
            ev = client("/decide", {"id": int(args[0]), "how": how, "time": window})
            print(f"apod broker: {'denied' if how == 'deny' else 'allowed (' + (window or how) + ')'}: {ev['request']}")
        elif cmd == "elevate-targets":  # for completion: config.toml's [elevate] targets
            print("".join(f"{m}\n" for m in elevate().settings().marks), end="")
        elif cmd == "windows":
            st = broker_state()
            who = {s["id"]: s for s in st["sessions"]}
            for w in st["windows"]:
                s = who.get(w["session"], {})
                print(f"{w['id']:>5}  {fmt_window(w):<60}  {s.get('identity', '')}  {s.get('project', '')}")
            if not st["windows"]:
                print("apod broker: no window open on a privileged target", file=sys.stderr)
        elif cmd == "revoke":
            if len(args) != 1:
                sys.exit("usage: apod broker revoke ID (a window: apod broker windows lists them)")
            print(f"apod broker: revoked: ssh:{client('/windows/revoke', {'id': int(args[0])})['target']}")
        elif cmd == "dismiss":
            if len(args) != 1:
                sys.exit("usage: apod broker dismiss ID (a request under \"Needs you\")")
            ev = client("/dismiss", {"id": int(args[0])})
            print(f"apod broker: dismissed: {ev['request']}")
        elif cmd == "pending":
            st = broker_state()
            for e in st.get("needs", []):
                print_event(e)
            for e in st["pending"]:
                print_event(e)
            if not st["pending"] and not st.get("needs"):
                print("apod broker: nothing waiting for approval", file=sys.stderr)
        elif cmd == "log":
            n = int(args[args.index("-n") + 1]) if "-n" in args else 30
            shown, first = {}, True
            while True:
                st = broker_state()
                for e in st["events"][-n:] if first else st["events"]:
                    # Again once what happened upstream is known.
                    if shown.get(e["id"]) != (e["decision"], bool(e.get("upstream"))):
                        print_event(e)
                        shown[e["id"]] = (e["decision"], bool(e.get("upstream")))
                sys.stdout.flush()
                if "-f" not in args:
                    break
                first = False
                time.sleep(1)
        elif cmd == "sessions":
            for s in broker_state()["sessions"]:
                granted = s["grants"]["actions"] + s["grants"]["unscoped"]
                print(f"{s['id']}  {s['identity']:<14} {s['role'] or '-':<11} {s['project']}\n"
                      f"    scope: {', '.join(s['scope_list']) or '-'}"
                      + (f"\n    granted: {', '.join(granted)}" if granted else ""))
        elif cmd == "grants":
            if args[:1] == ["rm"]:
                client("/grants/remove", {"identity": args[1], "entry": " ".join(args[2:])})
            for p, saved in load_grants()["identities"].items():
                for a in saved["allow"]:
                    print(f"{p:<14} allow  {a}")
                for e in saved["scope"]:
                    print(f"{p:<14} scope  {e}")
        elif cmd == "roles":
            if args[:1] == ["--plain"]:
                print(roles_plain(), end="")
            else:
                if len(args) > 1:
                    raise IndexError
                print(roles_text(args[0] if args else None), end="")
        elif cmd == "scopes":
            # The scope kinds the extensions declare (this process loads the same ones as the broker).
            if args[:1] == ["--plain"]:
                # For completion: KIND<TAB>levels (space-separated, - if none)<TAB>description
                for k in SCOPES.values():
                    if k.entry:
                        desc = ' '.join((k.help or '').split(' (')[0].split())  # one line, no tabs
                        print(f"{k.prefix}\t{' '.join(k.levels) if k.leveled else '-'}\t{desc}")
                return 0
            if args:
                k = SCOPES.get(args[0].rstrip(":"))
                if not k or not k.entry:
                    raise BrokerError(f"no scope kind {args[0]} (apod broker scopes lists them)")
                print(f"{k.prefix}: {k.help or '(no description)'}  [{k.provider or '?'}]\n{kind_summary(k)}")
                print("\n".join(levels_lines(k)))
                return 0
            for p, k in SCOPES.items():
                if k.entry:
                    print(f"{p + ':':<12} {k.help or '(no description)'}  [{k.provider or '?'}]\n"
                          f"{'':<12} {kind_summary(k)}")
            for name, f in extension_files().items():
                print(f"extension {name}: {f}", file=sys.stderr)
        elif cmd == "extensions":
            if len(args) > 1:
                raise IndexError
            out = extension_info(args[0]) if args else extension_list()
            if sys.stdout.isatty() and out.count("\n") > 40:
                import pydoc
                pydoc.pager(out)
            else:
                print(out, end="")
        elif cmd == "ui":
            import tui
            ensure(script)
            tui.main()
        elif cmd == "stop":
            client("/stop", {}, timeout=5)
        elif cmd == "restart":
            try:
                client("/stop", {}, timeout=5)
                time.sleep(0.5)
            except (OSError, BrokerError):
                pass
            ensure(script)
        else:
            print(USAGE, file=sys.stderr)
            return 2
    except (OSError, BrokerError) as e:
        if isinstance(e, (FileNotFoundError, ConnectionRefusedError)):
            sys.exit("apod broker: the broker isn't running (it starts with the first pod that uses it)")
        sys.exit(f"apod broker: {e}")
    except (StopIteration, IndexError, ValueError) as e:  # a missing or malformed argument
        sys.exit(f"apod broker {cmd}: bad arguments ({e or 'missing value'})\n{USAGE}")
    return 0
