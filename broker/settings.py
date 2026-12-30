"""Your settings, which are the same for every identity: read in one place.

Each is set, from the first that says: by an environment variable, in config.toml (apod's config
folder, paths.py), or by default. (A command-line option, where there is one, is over these: its
command sees to that.) An empty variable counts as not set. Like paths.py, this module uses the
standard library only, and imports nothing of apod's but paths.py.

The broker reads its settings when it starts, with the environment of whichever launch started it;
apod and the TUI read theirs as they run, with their own. apod gets them with its paths (apod-broker
paths --json), as text: Settings.as_json.

The tables here are config.toml's only: an identity that has one is warned about it
(identities.py), and no extension can have their names (core.py, RESERVED_NAMES).

[keys] ttl isn't here: a key's lifetime also depends on its type and identity (paths.py,
key_ttl_from).
"""
import collections
import math
import os
import re

import paths


def bad(where, v, want):
    return paths.PathError(f"{where} is {v!r}: use {want}")


def ask_timeout(v, where):
    """Seconds (a number, or one in a string) or a time as [keys] ttl takes it ("5m"); 0 rejects at
    once. An int when it's whole."""
    secs = None
    if isinstance(v, str):
        try:
            secs = float(v)
        except ValueError:
            try:
                secs = paths.ttl_seconds(v) if v and paths.TTL.fullmatch(v) else None
            except ValueError:  # thousands of digits
                pass
    elif isinstance(v, (int, float)) and not isinstance(v, bool):
        secs = v
    if secs is None or not 0 <= secs <= paths.MAX_TTL:
        raise bad(where, v, f"seconds or a time like 90, 5m or 1h30m, up to {paths.MAX_TTL} seconds "
                            f"(0 rejects at once)")
    return int(secs) if secs == int(secs) else secs


def ask_timeout_env(v, where):
    """As ask_timeout; a negative number has always meant 0 in the variable."""
    try:
        if float(v) < 0 and math.isfinite(float(v)):
            return 0
    except ValueError:
        pass
    return ask_timeout(v, where)


# How apod broker ui asks its terminal for a notification (tui.py).
NOTIFY_STYLES = ("osc9", "osc99", "osc777", "bell", "none")


def tui_notify(v, where):
    if isinstance(v, str) and v.strip().lower() in NOTIFY_STYLES:
        return v.strip().lower()
    raise bad(where, v, f"one of {', '.join(NOTIFY_STYLES)}")


def text(v, where, want="a string, not empty"):
    if not isinstance(v, str) or not v.strip() or not v.isprintable():
        raise bad(where, v, want)
    return v


def image(v, where):
    want = "an image's name, without spaces"
    if re.search(r"\s", text(v, where, want)):
        raise bad(where, v, want)
    return v


def path(v, where):
    """A folder, ~ being your home. Not a relative one: it would depend on where apod runs."""
    want = "an absolute path (~ is your home)"
    p = os.path.expanduser(text(v, where, want))
    if not os.path.isabs(p):
        raise bad(where, v, want)
    return p


def program(v, where):
    """A program: its name, for PATH, or its path."""
    return path(v, where) if "/" in text(v, where, "a program's name or path") else v


def port(v, where):
    if isinstance(v, bool) or not isinstance(v, int) or not 1024 <= v <= 65535:
        raise paths.PathError(f"{where} takes a port from 1024 to 65535, not {v!r}")
    return v


def true_false(v, where):
    if not isinstance(v, bool):
        raise bad(where, v, "true or false")
    return v


def names(pattern, want):
    """A list of strings that match a pattern."""
    def check(v, where):
        if not isinstance(v, list) or not all(isinstance(x, str) and re.fullmatch(pattern, x) for x in v):
            raise bad(where, v, want)
        return v
    return check


pane_env = names(r"[A-Za-z_][A-Za-z0-9_]*", 'names of environment variables, a list in config.toml: ["TMUX_PANE"]')


def gdocs_scopes(v, where):
    """google-docs-mcp takes them as one text, as the variable has them."""
    want = 'a list of Google scopes: ["docs", "sheets"]'
    if v == []:
        raise bad(where, v, want)
    return ",".join(names(r"[^\s,]+", want)(v, where))


# What the variables take where that isn't what config.toml does: as they always have.
def as_is(v, where):
    return v


def not_0(v, where):
    return v != "0"


def port_env(v, where):
    if not re.fullmatch(r"[0-9]{1,9}", v):
        raise paths.PathError(f"{where} takes a port from 1024 to 65535, not {v}")
    return port(int(v), where)


def pane_env_env(v, where):
    return pane_env(v.split(), where)


# A setting: its environment variable, its default, and what checks and converts the variable's
# text and config.toml's value: (value, where it was set) -> value, or PathError.
Setting = collections.namedtuple("Setting", "env default from_env from_toml")

SETTINGS = {  # (table, key) -> Setting
    ("broker", "ask_timeout"): Setting("APOD_BROKER_ASK_TIMEOUT", 90, ask_timeout_env, ask_timeout),
    ("broker", "tui_notify"): Setting("APOD_BROKER_NOTIFY", None, tui_notify, tui_notify),  # None: guessed (tui.py)
    ("terminal", "herdr"): Setting("APOD_HERDR", True, not_0, true_false),
    ("terminal", "osc7577"): Setting("APOD_OSC7577", True, not_0, true_false),
    ("terminal", "pane_env"): Setting("APOD_PANE_ENV", ["HERDR_PANE_ID", "HC_SCOPE"], pane_env_env, pane_env),
    ("vnc", "viewer"): Setting("APOD_VNC_VIEWER", "vncviewer", as_is, program),
    ("vnc", "port"): Setting("APOD_VNC_PORT", 5901, port_env, port),
    ("gdocs", "mcp"): Setting("APOD_GDOCS_MCP", os.path.expanduser("~/src/fryorcraken/google-docs-mcp"), as_is, path),
    ("gdocs", "scopes"): Setting("APOD_GDOCS_SCOPES", "docs,sheets,slides,drive", as_is, gdocs_scopes),
    # Under -i, a preset's image and the identity's own [pod] image. The rest of [pod] is an
    # identity's or a preset's: what a pod gets isn't said for all of them at once.
    ("pod", "image"): Setting("APOD_IMAGE", "apod", as_is, image),
}
TABLES = {}  # table -> its keys
for _t, _k in SETTINGS:
    TABLES.setdefault(_t, []).append(_k)


class Settings:
    """The settings of a layout (paths.Layout), read from its environment (or `env`) and config.toml."""

    def __init__(self, lay, env=None):
        self.env = lay.env if env is None else env
        self.file = lay.config_file
        try:
            self.data, self.error = lay.read_config(), None
        except paths.PathError as e:  # only a problem for a setting the environment doesn't say
            self.data, self.error = {}, e

    def get(self, table, key):
        """The setting [table] key. PathError, saying where it's set, for a value it can't have."""
        s = SETTINGS[table, key]
        v = self.env.get(s.env)
        if v:
            return s.from_env(v, f"${s.env}")
        if self.error:
            raise self.error
        t = self.data.get(table)
        if isinstance(t, dict) and key in t:
            return s.from_toml(t[key], f"{self.file}: [{table}] {key}")
        return s.default

    def get_or_default(self, table, key):
        """(the setting, None), or (its default, what's wrong with the value it was given)."""
        try:
            return self.get(table, key), None
        except paths.PathError as e:
            return SETTINGS[table, key].default, str(e)

    def as_json(self):
        """For apod: {"values": {"TABLE.KEY": text}, "errors": {"TABLE.KEY": what's wrong}, "warnings":
        [...]}. True is "1" and false "", a list is its items with spaces between. The value of a
        setting in errors is its default."""
        values, errors = {}, {}
        for t, k in SETTINGS:
            v, e = self.get_or_default(t, k)
            values[f"{t}.{k}"] = ("1" if v else "") if v is None or isinstance(v, bool) else \
                " ".join(v) if isinstance(v, list) else str(v)
            if e:
                errors[f"{t}.{k}"] = e
        return {"values": values, "errors": errors, "warnings": take_tables(dict(self.data), self.file)}


def take_tables(data, where):
    """Take this module's tables out of `data`, config.toml's, which then holds the extensions' (and
    [keys]); returns warnings about the keys in them that aren't settings."""
    out = []
    for t, keys in TABLES.items():
        if isinstance(data.get(t), dict):
            out += [f"{where}: [{t}] {k} is ignored: [{t}] has only {', '.join(keys)} there"
                    + (" (the rest is an identity's or a preset's)" if t == "pod" else "")
                    for k in data.pop(t) if k not in keys]
    return out
