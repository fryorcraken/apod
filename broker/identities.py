"""An identity's configuration, read from one place.

An identity is one file, identities/NAME.toml in apod's config folder, with its home in the data
folder (paths.py says where).

Both `apod` (through `apod-broker identity`) and the broker (register) call load(), so they read
the same thing. This module imports nothing from the broker but paths.py and settings.py: it works without it
running, and `apod-broker identity` doesn't load extensions.

load(NAME, or an identity's file) returns a dict (`apod-broker identity --identity
NAME` prints it as JSON):

    name, home       the identity's name and its home folder (the pod's $HOME)
    file             the file the settings come from
    broker           whether the broker acts for the pod (broker = ..., default true)
    role, scope, allow, deny   the broker's, as in the file ("role" is None when not set)
    pod              image, network (None when not set), mounts [[mode, path], ...], volumes
                     {name: path}, connectors [...], env {NAME: value}, env_from [NAME, ...]
                     (host variables passed by name: their values are never in the file)
    git              name, email, committer_name, committer_email: the keys that are set
    token            identity: whose GitHub token (podman secret gh-<identity>) a launch without
                     the broker uses, None for the identity's own
    ssh_agent        key (None when not set), confirm, ttl (how long the key stays unlocked; None:
                     config.toml's)
    tables           the other tables of the file: the extensions'
    presets          the presets applied (--preset NAME), [{name, file, description, scope}]:
                     their pod settings are in pod, their scope in scope
    warnings         things to tell the user, as text

A preset (presets/NAME.toml in the config folder) is a [pod] table and a
scope that any identity can launch with: see load_preset. `apod-broker presets` lists them.
"""
import json
import os
import re
import sys
import tomllib
from pathlib import Path

import paths
import settings

TOP_KEYS = {"broker": bool, "role": str, "scope": list, "allow": list, "deny": list}
# Tables the identity owns; any other table belongs to a broker extension.
OWN_TABLES = {"pod": {"image", "network", "ro", "rw", "volumes", "connectors", "env", "env_from"},
              "git": {"name", "email", "committer_name", "committer_email"},
              "token": {"identity"},
              "ssh-agent": {"key", "confirm", "ttl"}}
IDENTITY_ENV = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")
GIT_KEYS = {"GIT_AUTHOR_NAME": "name", "GIT_AUTHOR_EMAIL": "email",
            "GIT_COMMITTER_NAME": "committer_name", "GIT_COMMITTER_EMAIL": "committer_email"}
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CHECKOUT = Path(__file__).resolve().parent.parent  # this apod checkout


class IdentityError(Exception):
    pass


def expand(p):
    """A leading ~ is the home folder, as apod has always read it."""
    home = os.environ.get("HOME") or str(Path.home())
    return home + p[1:] if p == "~" or p.startswith("~/") else p


def empty():
    return {"broker": True, "role": None, "scope": [], "allow": [], "deny": [],
            "pod": {"image": None, "network": None, "mounts": [], "volumes": {}, "connectors": [], "env": {},
                    "env_from": []},
            "git": {}, "token": {"identity": None}, "ssh_agent": {"key": None, "confirm": False, "ttl": None},
            "tables": {}, "warnings": []}


# ---------------------------------------------------------------------------------------------
# identity.toml

def check_list(where, key, v, actions=False):
    if not isinstance(v, list) or not all(isinstance(a, str) for a in v) or (actions and not all(":" in a for a in v)):
        raise IdentityError(f'{where}: {key} is a list of "PROVIDER:ACTION" patterns' if actions
                           else f"{where}: {key} is a list of strings")
    return list(v)


def check_str(where, key, v, nospace=False):
    if not isinstance(v, str) or not v.strip() or (nospace and re.search(r"\s", v)):
        raise IdentityError(f"{where}: {key} is a string" + (" without spaces" if nospace else "") + ", not empty")
    return v


def check_table(where, table, v, allowed):
    """The keys of one of the identity's own tables must be known."""
    if not isinstance(v, dict):
        raise IdentityError(f"{where}: [{table}] is a table")
    bad = sorted(set(v) - allowed)
    if bad:
        raise IdentityError(f"{where}: [{table}] has no key {', '.join(bad)} (it has {', '.join(sorted(allowed))})")


def pod_from_toml(pod, where):
    """The pod settings of a [pod] table (an identity's or a preset's), checked; its keys are known
    (check_table)."""
    out = empty()["pod"]
    for k in ("image", "network"):
        if k in pod:
            out[k] = check_str(f"{where}: [pod]", k, pod[k], nospace=True)
    for mode in ("ro", "rw"):
        if mode in pod:
            out["mounts"] += [[mode, expand(m)] for m in check_list(f"{where}: [pod]", mode, pod[mode])]
    if "connectors" in pod:
        out["connectors"] = check_list(f"{where}: [pod]", "connectors", pod["connectors"])
    if "volumes" in pod:
        vols = pod["volumes"]
        if not isinstance(vols, dict) or not all(isinstance(k, str) and isinstance(v, str) and k and v.startswith("/")
                                                 for k, v in vols.items()):
            raise IdentityError(f'{where}: [pod] volumes is a table of NAME = "/path in the pod"')
        out["volumes"] = dict(vols)
    if "env" in pod:
        env = pod["env"]
        if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
            raise IdentityError(f"{where}: [pod.env] is a table of NAME = \"value\" (values are strings: quote them)")
        for k in env:
            if not ENV_NAME.fullmatch(k):
                raise IdentityError(f"{where}: [pod.env] {k!r} isn't an environment variable name")
            if k in IDENTITY_ENV:
                raise IdentityError(f"{where}: [pod.env] {k}: the git identity is [git] name and email")
        out["env"] = dict(env)
    if "env_from" in pod:
        # Names of host variables, passed by name at launch: the file holds no value.
        names = check_list(f"{where}: [pod]", "env_from", pod["env_from"])
        for k in names:
            if not ENV_NAME.fullmatch(k):
                raise IdentityError(f"{where}: [pod] env_from: {k!r} isn't an environment variable name")
            if k in IDENTITY_ENV:
                raise IdentityError(f"{where}: [pod] env_from: {k}: the git identity is [git] name and email")
            if k in out["env"]:
                raise IdentityError(f"{where}: [pod] env_from: {k} is in [pod.env] too: one or the other")
        out["env_from"] = list(dict.fromkeys(names))
    return out


def from_toml(data, where):
    """The identity from a parsed identity.toml, checked."""
    p = empty()
    # A key written after the first [table] line belongs to that table, so role = ..., scope =
    # ... that ended up there were not meant to be.
    for t, v in data.items():
        if isinstance(v, dict):
            for k in TOP_KEYS:
                if k in v:
                    raise IdentityError(f"{where}: [{t}] has {k} = ...: move it above the first [table] "
                                       f"(a key written after a [table] line belongs to that table)")
    for k, v in data.items():
        if isinstance(v, dict):
            continue
        if k not in TOP_KEYS:
            raise IdentityError(f"{where}: unknown key {k} (top-level keys: {', '.join(TOP_KEYS)}; "
                               f"the rest is in tables: [pod], [git], [token], [ssh-agent], and the extensions')")
        if k == "broker":
            if not isinstance(v, bool):
                raise IdentityError(f"{where}: broker is true or false")
            p["broker"] = v
        elif k == "role":
            p["role"] = check_str(where, k, v, nospace=True)
        else:
            p[k] = check_list(where, k, v, actions=k in ("allow", "deny"))
    for t, allowed in OWN_TABLES.items():
        if t in data:
            check_table(where, t, data[t], allowed)
    p["pod"] = pod_from_toml(data.get("pod", {}), where)
    for k, v in data.get("git", {}).items():
        p["git"][k] = check_str(f"{where}: [git]", k, v)
        if k.endswith("email") and not re.fullmatch(r"[^@\s]+@[^@\s]+", v):
            raise IdentityError(f"{where}: [git] {k} isn't an email address")
    if "identity" in data.get("token", {}):
        t = data["token"]["identity"]
        if not isinstance(t, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", t):
            raise IdentityError(f"{where}: [token] identity is the name of an identity")
        p["token"]["identity"] = t
    ssh = data.get("ssh-agent", {})
    if "key" in ssh:
        p["ssh_agent"]["key"] = expand(check_str(f"{where}: [ssh-agent]", "key", ssh["key"]))
    if "confirm" in ssh:
        if not isinstance(ssh["confirm"], bool):
            raise IdentityError(f"{where}: [ssh-agent] confirm is true or false")
        p["ssh_agent"]["confirm"] = ssh["confirm"]
    if "ttl" in ssh:
        try:
            p["ssh_agent"]["ttl"] = paths.check_ttl(ssh["ttl"], f"{where}: [ssh-agent] ttl")
        except paths.PathError as e:
            raise IdentityError(str(e)) from None
    p["tables"] = {k: v for k, v in data.items() if isinstance(v, dict) and k not in OWN_TABLES}
    # The host user's settings (settings.py), the same for every identity.
    for t in [t for t in p["tables"] if t in settings.TABLES]:
        del p["tables"][t]
        p["warnings"].append(f"{where}: [{t}] is ignored there: it's for every identity, in "
                             f"{paths.layout().config_file}"
                             + (" (broker = false, above any [table] line, turns the broker off for this identity)"
                                if t == "broker" else ""))
    return p


# ---------------------------------------------------------------------------------------------
# The mount guard

def real(path):
    """Where a path really is, as realpath -m: symlinks followed, `..` resolved, may not exist."""
    return os.path.realpath(expand(path))


def inside(a, b):
    """Whether path a is b or inside it (both resolved)."""
    return a == b or a.startswith(b.rstrip("/") + "/")


# What each of apod's folders holds, for the mount guard's message.
GUARDED_WHY = {
    "apod's config folder": "holds the identities' settings (their [pod.env] may hold secrets), your roles and broker "
                            "extensions: a pod could read those secrets, or rewrite its own configuration",
    "apod's data folder": "holds every identity's home, with its logins: a pod could read another identity's",
    "apod's state folder": "holds the broker's state (its approvals, sessions and keys): a pod could read or change it",
    "apod's runtime folder": "holds the broker's sockets: a pod could approve its own requests",
    "the apod checkout": "is the code the broker runs on the host: a pod could change it",
}


# An identity's Claude transcripts, in <folder>/<identity>/ (paths.py: Layout.transcripts_in).
TRANSCRIPTS = ("home", ".claude", "projects")


def in_transcripts(p, folders):
    """Whether real path p is, or is inside, an identity's Claude transcripts: <identity>/home/.claude/projects
    in one of folders (Layout.transcripts_in, resolved)."""
    for x in folders:
        if p != x and inside(p, x):
            parts = os.path.relpath(p, x).split("/")
            if parts[1:4] == list(TRANSCRIPTS) and not paths.name_error(parts[0]):
                return True
    return False


def symlinks(path):
    """The symlinks that resolving path follows, each where it is (its folder resolved), as
    realpath -m follows them: missing parts are fine. None for a loop."""
    found = []

    def walk(base, rest):
        for name in rest.split("/"):
            if name in ("", "."):
                continue
            if name == "..":
                base = os.path.dirname(base)
                continue
            nxt = os.path.join(base, name)
            if not os.path.islink(nxt):
                base = nxt
                continue
            found.append(nxt)
            if len(found) > 40:
                raise RecursionError
            t = os.readlink(nxt)
            base = walk("/" if t.startswith("/") else base, t)
        return base
    p = expand(path)
    try:
        walk("/", p if p.startswith("/") else os.path.join(os.getcwd(), p))
    except RecursionError:
        return None
    return found


def check_mount(mode, path, where, lay=None):
    """Refuse a mount that would let a pod read or change apod's own configuration: one that is,
    contains or is inside one of apod's folders (paths.py: the identities' settings and logins, the
    broker's keys, state and sockets) or, read-write, this checkout (the code the host runs), one whose path
    goes through a symlink in them (a pod's, maybe: it writes its home and work log), and a
    read-write mount of your home folder. A read-only mount of the work logs (or one of them), the
    history, the broker's request log, the config folder but for its identities and presets (their
    [pod.env] may hold secrets) or an identity's Claude transcripts (or what's in them) is fine. `where` says what asked for it; `lay` is the layout (the current one by default)."""
    lay, p = lay or paths.layout(), real(path)
    guarded = [(label, real(str(x))) for label, x in lay.guarded + [("the apod checkout", CHECKOUT)]]
    links = symlinks(path)
    if links is None:
        raise IdentityError(f"{where}: {mode} mount {path} is refused: too many levels of symlinks (a loop?)")
    for link in links:
        for label, x in guarded:
            if inside(link, x):
                raise IdentityError(f"{where}: {mode} mount {path} is refused: it goes through {link}, a symlink in "
                                   f"{label} {x}, where pods write (their homes and work logs; the checkout, for "
                                   f"one that works on apod): one may have made it to give another pod whatever it "
                                   f"leads to. Mount where it leads instead, if that's what you mean")
    readable = [real(str(x)) for x in lay.readable]
    homes = [real(str(x)) for x in lay.transcripts_in]
    # Without regard to case: on a case-insensitive disk (macOS's, by default) config/Identities is
    # config/identities, and realpath keeps the case it's given.
    cp = p.casefold()
    secret = next((s for s in map(real, map(str, lay.secret))
                   if inside(cp, s.casefold()) or inside(s.casefold(), cp)), None)
    if mode == "ro" and secret and any(inside(p, x) for x in readable):
        cs = secret.casefold()
        rel = "is" if cp == cs else "is inside" if inside(cp, cs) else "contains"
        raise IdentityError(f"{where}: ro mount {path}{'' if p == expand(path) else f' ({p})'} is refused: it {rel} "
                           f"{secret}, whose files may hold secrets (the [pod.env] values of the identities and "
                           f"presets, the identities' Google clients). Mount what else of {os.path.dirname(secret)} "
                           f"the pod needs instead")
    # apod's other folders may be in the config folder (APOD_DATA_DIR=$APOD_CONFIG_DIR/data, say):
    # a readable folder doesn't make readable one of them that's in it, or what's in that.
    others = [real(str(x)) for _, x in lay.guarded if x is not lay.config]
    fine = [x for x in readable if not any(inside(o, x) and (inside(p, o) or inside(o, p)) for o in others)]
    if mode == "ro" and (any(inside(p, x) for x in fine) or in_transcripts(p, homes)):
        return
    kept = [real(str(s)) for s in lay.secret]
    but = " (but its " + " and ".join(os.path.basename(s) + "/" for s in kept) + ")" if kept else ""
    readable = [x + but if kept and x == os.path.dirname(kept[0]) else x for x in readable]
    readable += [f"{x}/<identity>/{'/'.join(TRANSCRIPTS)}" for x in homes]
    for label, x in guarded:
        if mode == "ro" and label == "the apod checkout":
            continue  # the code is only read, in a read-only mount
        rel = "is" if p == x else "is inside" if inside(p, x) else "contains" if inside(x, p) else None
        if rel:
            raise IdentityError(f"{where}: {mode} mount {path}{'' if p == expand(path) else f' ({p})'} is refused: it "
                               f"{rel} {label} {x}, which {GUARDED_WHY[label]}. (Only read-only mounts of "
                               f"{', '.join(readable[:-1])} and {readable[-1]} are allowed.)")
    home = real("~")
    if mode == "rw" and p == home:
        raise IdentityError(f"{where}: rw mount {path} is refused: it is your home folder, which gives the pod write "
                           f"access to everything of yours (ssh keys, shell startup files, apod's configuration). "
                           f"Mount the folders it needs")


def check_project(project, lay=None):
    """Refuse a launch's project folder (mounted read-write) that is, contains or is inside one of
    apod's folders: `cd ~/.config && apod dev` would give the pod apod's configuration (its role,
    the extensions the broker runs). Unlike a --ro/--rw mount, the project may be the apod
    checkout: a pod that works on apod itself (SECURITY.md says what that gives it)."""
    lay, p = lay or paths.layout(), real(project)
    for label, x in lay.guarded:
        x = real(str(x))
        rel = "is" if p == x else "is inside" if inside(p, x) else "contains" if inside(x, p) else None
        if rel:
            raise IdentityError(f"the project {project} is refused: it {rel} {label} {x}, which {GUARDED_WHY[label]}. "
                               f"Launch apod in another folder")


# ---------------------------------------------------------------------------------------------
# Presets: presets/NAME.toml in apod's config folder, a kind of job any identity can launch with
# (apod IDENTITY -p NAME). An identity is who acts; a preset is what the pod runs with (the image,
# mounts, network, volumes and environment) and, if it says so, the scope it works with, its
# entries with their levels. apod passes those to the broker as it does --scope (the broker reads
# the identity's own file, not the presets), so they are no more than what the command line can
# give. Who acts (git identity, GitHub account, keys), its role and what else the identity allows
# or denies stay the identity's. Connectors aren't in presets either: they act as the identity's own Claude
# and Google logins.

PRESET_POD = OWN_TABLES["pod"] - {"connectors"}
PRESET_KEYS = ("description", "scope")


def not_in_preset(f, k, v, pfile):
    """The error for a key or table `k` that a preset can't hold: where it goes instead."""
    holds = "a preset holds description, scope and [pod] only"
    if not (isinstance(v, dict) or k in TOP_KEYS):
        return f"{f}: {k} = ...: {holds}"
    table = isinstance(v, dict)
    what, move = (f"[{k}]", f"the [{k}] table") if table else (f"{k} = ...", "it")
    where = "" if table else ", above any [table] line"
    return (f"{f}: {what} can't be in a preset ({holds}). Move {move} to the identity's file, "
            f"{tilde(str(pfile))}{where}: it then applies to every launch of that identity")


def load_preset(name, lay=None, identity_file=None):
    """The preset NAME, checked: {name, file, description, scope, pod} (pod as an identity's). Raises IdentityError. `identity_file`, the file of the identity it's launched with, is where an error sends
    what a preset can't hold."""
    lay = lay or paths.layout()
    try:
        f = lay.preset_file(name)
    except paths.PathError as e:
        raise IdentityError(str(e))
    if not f.is_file():
        known = lay.preset_names()
        raise IdentityError(f"no preset {name}: {f} doesn't exist" + (f" (presets: {' '.join(known)})" if known else ""))
    try:
        data = tomllib.loads(f.read_text())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise IdentityError(f"{f}: {e}")
    for k, v in data.items():
        if k == "description":
            check_str(f, k, v)
        elif k == "scope":
            check_list(f, k, v)
        elif k == "role":
            raise IdentityError(f"{f}: a preset has no role: give its scope entries levels instead "
                               f'(scope = ["gh:OWNER/REPO:read"]); defaults are the identity\'s')
        elif k != "pod":
            raise IdentityError(not_in_preset(f, k, v, identity_file or (lay.identities / "IDENTITY" / "identity.toml")))
    pod = data.get("pod", {})
    if not isinstance(pod, dict):
        raise IdentityError(f"{f}: [pod] is a table")
    for k in PRESET_KEYS:
        if k in pod:
            raise IdentityError(f"{f}: [pod] has {k} = ...: move it above [pod] (a key written after a [table] "
                               f"line belongs to that table)")
    if "connectors" in pod:
        raise IdentityError(f"{f}: [pod] connectors: a preset has none, since connectors act as the identity's own "
                           f"Claude and Google logins: set them in the identity's [pod] connectors, or with -c")
    check_table(f, "pod", pod, PRESET_POD)
    return {"name": name, "file": str(f), "description": data.get("description"),
            "scope": list(data.get("scope", [])), "pod": pod_from_toml(pod, f)}


def check_collisions(pre, seen):
    """Presets are merged: what each one sets is added to the others'. Two that set the same thing
    differently collide, and that is an error, not one winning: the same mount mode,
    volume or variable value twice is no collision. (The image is the exception: the last preset's
    wins, with a warning on stderr.) `seen` is what the earlier presets set, as
    {what: (preset, value)}, and is updated with `pre`'s. (A preset over the identity's own
    settings is no collision: that is what a preset is for.) Raises IdentityError."""
    q = pre["pod"]
    modes = {}
    for mode, path in q["mounts"]:
        if modes.setdefault(real(path), mode) != mode:
            raise IdentityError(f"preset {pre['name']}: {path} is both ro and rw")
    sets = {k: repr(v) for k, v in (("image", q["image"]), ("network", q["network"])) if v}
    sets.update({f"the mount of {real(path)}": mode for mode, path in q["mounts"]})
    sets.update({f"the volume {vname}": f"at {vpath}" for vname, vpath in q["volumes"].items()})
    sets.update({f"the volume at {vpath}": f"named {vname}" for vname, vpath in q["volumes"].items()})
    sets.update({f"the variable {k}": f"the value {v!r}" for k, v in q["env"].items()})
    sets.update({f"the variable {k}": "its host value" for k in q["env_from"]})
    for what, v in sets.items():
        if what == "image" and what in seen and seen[what][1] != v:
            print(f"apod: warning: preset {pre['name']}'s image {v} replaces preset {seen[what][0]}'s "
                  f"{seen[what][1]}: the last preset listed decides the image", file=sys.stderr)
            seen[what] = (pre["name"], v)
            continue
        if what in seen and seen[what][1] != v:
            raise IdentityError(f"presets {seen[what][0]} and {pre['name']} collide on {what}: {seen[what][1]} and {v} "
                               f"(presets add to each other and don't override each other: change one, or leave one out)")
    for what, v in sets.items():
        seen.setdefault(what, (pre["name"], v))


def apply_preset(pod, pre):
    """Preset `pre`'s pod settings over `pod` (an identity's, or with earlier presets applied), in
    place: its image and network replace the ones set before; its mounts come after theirs (apod
    mounts a path once, with the last mode it's given); a volume replaces any volume at the same
    path in the pod; its environment replaces the same names, [pod.env] and env_from alike. (The
    presets' own settings don't collide: check_collisions; what is replaced is the identity's.)"""
    q = pre["pod"]
    for k in ("image", "network"):
        if q[k]:
            pod[k] = q[k]
    pod["mounts"] += q["mounts"]
    for vname, vpath in q["volumes"].items():
        for n in [n for n, p in pod["volumes"].items() if p == vpath]:
            del pod["volumes"][n]
        pod["volumes"][vname] = vpath
    for k, v in q["env"].items():
        pod["env"][k] = v
        if k in pod["env_from"]:
            pod["env_from"].remove(k)
    for k in q["env_from"]:
        pod["env"].pop(k, None)
        if k not in pod["env_from"]:
            pod["env_from"].append(k)


# ---------------------------------------------------------------------------------------------

def locate(spec):
    """(name, file, home) of an identity given by its name (paths.py says where it is) or its file
    (a path ending in .toml)."""
    s = str(spec)
    if "/" not in s:
        try:
            p = paths.layout().identity(s)
        except paths.PathError as e:
            raise IdentityError(str(e))
        return s, Path(p["file"]), Path(p["home"])
    path = Path(s)
    if not s.endswith(".toml"):
        raise IdentityError(f"{s}: an identity's file ends in .toml")
    name = path.name[:-5]
    return name, path, None if paths.name_error(name) else Path(paths.layout().identity(name)["home"])


def load(spec, project=None, guard=True, presets=()):
    """The identity `spec` (a name, or its file: see locate), checked, with the `presets` (names)
    merged (check_collisions: two that set the same thing differently are an error) and applied over
    it, in order: their pod settings over its pod (apply_preset), their scope after its scope. Raises IdentityError. A mount of the launch's
    `project` isn't checked: the project is mounted anyway. The broker (guard=False, no presets)
    doesn't mount anything: apod checks the mounts when it launches, and passes the presets'
    scope to the broker as --scope."""
    name, f, home = locate(spec)
    if not f.is_file():
        raise IdentityError(f"no identity {name}: {f} doesn't exist")
    try:
        data = tomllib.loads(f.read_text())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise IdentityError(f"{f}: {e}")
    p = from_toml(data, f)
    p["file"] = str(f)
    p["name"], p["home"] = name, home and str(home)
    where = f
    for mode, path in p["pod"]["mounts"] if guard else []:
        if not (project and real(path) == real(project)):
            check_mount(mode, path, where)
    p["presets"] = []
    seen = {}
    for n in presets:
        pre = load_preset(n, identity_file=f)
        check_collisions(pre, seen)
        for mode, path in pre["pod"]["mounts"] if guard else []:
            if not (project and real(path) == real(project)):
                check_mount(mode, path, pre["file"])
        apply_preset(p["pod"], pre)
        p["scope"] += [s for s in pre["scope"] if s not in p["scope"]]
        p["presets"].append({k: pre[k] for k in ("name", "file", "description", "scope")})
    return p


def names():
    """The identities there are, by name."""
    return paths.layout().identity_names()


# ---------------------------------------------------------------------------------------------
# apod-broker identity --identity NAME ...

USAGE = ("usage: apod-broker identity [--identity NAME | --identity-file FILE] [--preset NAME]... "
         "[--project DIR] [--ro PATH]... [--rw PATH]... [--json] [--quiet]\n"
         "(with no identity, it only checks the --ro and --rw mounts)")


def main(argv):
    spec, project, quiet, cli, presets, it = None, None, False, [], [], iter(argv)
    for a in it:
        if a == "--preset":
            n = next(it, None)
            if n is None:
                print(USAGE, file=sys.stderr)
                return 2
            presets.append(n)
            continue
        if a in ("--identity", "--identity-file"):
            spec = next(it, None)
            if a == "--identity-file" and spec and not spec.endswith(".toml"):
                print(f"apod: --identity-file {spec}: an identity's file ends in .toml", file=sys.stderr)
                return 2
            elif a == "--identity-file" and spec and "/" not in spec:
                spec = f"./{spec}"
        elif a == "--project":
            project = next(it, None)
        elif a in ("--ro", "--rw", "-m"):  # the launch's own mounts: checked like the identity's
            cli.append(("rw" if a == "--rw" else "ro", next(it, None)))
        elif a == "--json":
            pass  # the output is always JSON
        elif a in ("--quiet", "-q"):
            quiet = True
        else:
            print(USAGE, file=sys.stderr)
            return 2
    if not spec and (not cli or presets):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        if project:
            check_project(project)  # mounted read-write
        p = load(spec, project, presets=presets) if spec else {"warnings": []}
        for mode, path in cli:
            if path is None:
                raise IdentityError(USAGE)
            if not (project and real(path) == real(project)):
                check_mount(mode, path, f"--{mode}")
    except (IdentityError, paths.PathError) as e:
        print(f"apod: {e}", file=sys.stderr)
        return 2
    if not quiet:
        for w in p["warnings"]:
            print(f"apod: {w}", file=sys.stderr)
    print(json.dumps(p))
    return 0


def presets_main(argv):
    """apod presets (apod-broker presets): each preset, with its description and what it sets."""
    if argv:
        print("usage: apod presets", file=sys.stderr)
        return 2
    lay = paths.layout()
    names = lay.preset_names()
    if not names:
        print(f"apod: no presets: {tilde(str(lay.presets))}/NAME.toml makes one (docs/reference.md#presets)",
              file=sys.stderr)
        return 0
    for n in names:
        try:
            pre = load_preset(n, lay)
        except IdentityError as e:
            print(f"{n:<20} invalid: {e}")
            continue
        q = pre["pod"]
        sets = []
        sets += [f"scope {' '.join(pre['scope'])}"] if pre["scope"] else []
        sets += [f"image {q['image']}"] if q["image"] else []
        sets += [f"network {q['network']}"] if q["network"] else []
        for what, k in (("mount", "mounts"), ("volume", "volumes"), ("variable", "env")):
            c = len(q[k]) + (len(q["env_from"]) if k == "env" else 0)
            if c:
                sets.append(f"{c} {what}{'s' if c > 1 else ''}")
        print(f"{n:<20} {', '.join(sets) or 'nothing'}" + (f"  ({pre['description']})" if pre["description"] else ""))
    return 0


# ---------------------------------------------------------------------------------------------

def tilde(path):
    home = os.environ.get("HOME") or str(Path.home())
    return "~" + path[len(home):] if path.startswith(home + "/") else path
