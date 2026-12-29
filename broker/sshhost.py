"""What the host's ssh knows: its config for a name (ssh -G), the host keys in known_hosts, and the
bits of the ssh wire format the broker reads. Used by the ssh extension and by elevate.py."""
import base64
import hashlib
import os
import struct
from pathlib import Path


def fingerprint(blob):
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


class Reader:
    def __init__(self, data):
        self.d, self.i = data, 0

    def u8(self):
        self.i += 1
        return self.d[self.i - 1]

    def u32(self):
        self.i += 4
        return struct.unpack(">I", self.d[self.i - 4:self.i])[0]

    def string(self):
        n = self.u32()
        if self.i + n > len(self.d):
            raise ValueError("truncated")
        self.i += n
        return self.d[self.i - n:self.i]


def sshstr(b):
    return struct.pack(">I", len(b)) + b


def _run(cmd):
    from core import run_quiet
    return run_quiet(cmd)


def ssh_conf(name):
    """The host's ssh config for NAME (ssh -G), as a dict of lowercase keys."""
    r = _run(["ssh", "-G", *(["-F", os.environ["APOD_SSH_CONFIG"]] if os.environ.get("APOD_SSH_CONFIG") else []), "--", name])
    conf = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        conf.setdefault(k, v)
    return conf


def config_user(name):
    """The user the host's ssh config logs in to NAME as (its User, else your user name)."""
    return ssh_conf(name).get("user", "").lower()


def resolve(name):
    """What the host's ssh config makes of NAME: (hostname, port, known_hosts files, alias)."""
    conf = ssh_conf(name)
    files = (conf.get("userknownhostsfile", "~/.ssh/known_hosts") + " " +
             conf.get("globalknownhostsfile", "/etc/ssh/ssh_known_hosts")).split()
    return (conf.get("hostname", name), int(conf.get("port", 22)),
            [os.path.expanduser(f) for f in files if f != "none"], conf.get("hostkeyalias"))


def lookup_keys(name):
    """Host key blobs the host's known_hosts has for NAME (an ssh config name), read now."""
    hostname, port, files, alias = resolve(name)
    lookups = {alias or hostname, name}
    if port != 22:
        lookups |= {f"[{alias or hostname}]:{port}", f"[{name}]:{port}"}
    blobs = set()
    for f in files:
        if not os.path.exists(f):
            continue
        for lk in lookups:
            for line in _run(["ssh-keygen", "-F", lk, "-f", f]).stdout.splitlines():
                parts = line.split()
                if len(parts) >= 3 and not line.startswith("#"):
                    try:
                        blobs.add(base64.b64decode(parts[2]))
                    except ValueError:
                        pass
    return blobs


_known = {}


def host_keys(name):
    """lookup_keys, remembered while the broker runs (none found: looked up again next time)."""
    if not _known.get(name):
        _known[name] = lookup_keys(name)
    return _known[name]


def known_blob(blob, files=()):
    """Whether the host's known_hosts files (and FILES) have this host key, under any name (hashed
    ones too)."""
    b64 = base64.b64encode(blob).decode()
    for f in {*resolve("localhost")[2], *files}:
        try:
            for line in Path(f).read_text(errors="replace").splitlines():
                parts = line.split()
                if parts and not parts[0].startswith(("#", "@")) and b64 in parts[2:3]:
                    return True
        except OSError:
            pass
    return False
