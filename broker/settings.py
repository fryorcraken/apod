"""Your settings, which are the same for every identity: read in one place.

Each is set, from the first that says: by an environment variable, in config.toml (apod's config
folder, paths.py), or by default. (A command-line option, where there is one, is over these: its
command sees to that.) An empty variable counts as not set. Like paths.py, this module uses the
standard library only, and imports nothing of apod's but paths.py.

The broker reads its settings when it starts, with the environment of whichever launch started it.

The tables here are config.toml's only: an identity that has one is warned about it
(identities.py), and no extension can have their names (core.py, RESERVED_NAMES).

[keys] ttl isn't here: a key's lifetime also depends on its type and identity (paths.py,
key_ttl_from).
"""
import collections
import math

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


# A setting: its environment variable, its default, and what checks and converts the variable's
# text and config.toml's value: (value, where it was set) -> value, or PathError.
Setting = collections.namedtuple("Setting", "env default from_env from_toml")

SETTINGS = {  # (table, key) -> Setting
    ("broker", "ask_timeout"): Setting("APOD_BROKER_ASK_TIMEOUT", 90, ask_timeout_env, ask_timeout),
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


def take_tables(data, where):
    """Take this module's tables out of `data`, config.toml's, which then holds the extensions' (and
    [keys]); returns warnings about the keys in them that aren't settings."""
    out = []
    for t, keys in TABLES.items():
        if isinstance(data.get(t), dict):
            out += [f"{where}: [{t}] {k} is ignored: [{t}] has only {', '.join(keys)} there"
                    for k in data.pop(t) if k not in keys]
    return out
