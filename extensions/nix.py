"""nix provider: the pod uses the host's Nix: its store, read-only, and its daemon, through the
broker, as an untrusted Nix user.

    # ~/.config/apod/config.toml (every identity) or an identity's identity.toml
    [nix]
    enabled = true

    # and, at the top of the identity's identity.toml (no level holds it: it has no target):
    allow = ["nix:store"]

What the pod gets: the host's /nix/store at the same path, read-only and not relabelled; the
host's nix (resolved to its store path) at /usr/local/bin/nix, with its classic names beside it
(nix-build, nix-shell, ...); NIX_REMOTE=unix:///run/apod-broker/nix.sock; NIX_CONFIG with
nix-command and flakes; NIX_SSL_CERT_FILE, a bundle of the host's CAs (and the gh-api CA when
gh-api is on for the pod, for github: flake inputs).

The broker serves nix.sock in the pod's folder. Each connection is checked (nix:store) without
asking: a Nix command opens several and holds them, so one that isn't allowed is refused at once
(logged; allow it for the identity after the fact, then retry). While it's allowed, it's logged
once per ten minutes. An allowed connection is relayed to `nix daemon --stdio --force-untrusted
--process-ops`, started on the host, as you, for that connection: it applies an untrusted user's
rules to what the pod sends and passes the rest to the host's daemon. The pod never gets the
daemon's own socket: to the daemon the pod is you (keep-id), and you may be a trusted user, whom
Nix treats as root.

Action: nix:store; no target, and in no level: the identity's allow. Needs a multi-user Nix (the
daemon's socket, /nix/var/nix/daemon-socket/socket) whose daemon takes --force-untrusted
(experimental feature daemon-trust-override) and --process-ops (mounted-ssh-store): the broker turns
both features on for that command only."""
import os
import socket
import socketserver
import ssl
import subprocess
import threading
from pathlib import Path

from api import (BDIR, POD_DIR, Provider, Request, allowed, check, evaluate, live_session, outcome, provider,
                 recently_allowed, unix_listen)

SOCK = "nix.sock"
CA_BUNDLE = "nix-ca.pem"
# The classic commands, which are links to nix: mounted beside it when they are.
CLASSIC = ("nix-build", "nix-shell", "nix-store", "nix-instantiate", "nix-env", "nix-hash", "nix-prefetch-url",
           "nix-channel", "nix-collect-garbage", "nix-copy-closure")
# What the host's daemon process for a connection gets of the broker's environment: where things
# are, and Nix's own locations. Not NIX_CONFIG or NIX_REMOTE (set below).
ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
            "XDG_DATA_HOME", "XDG_STATE_HOME", "NIX_CONF_DIR", "NIX_USER_CONF_FILES", "NIX_STORE_DIR",
            "NIX_STATE_DIR", "NIX_DAEMON_SOCKET_PATH", "NIX_SSL_CERT_FILE")
CA_FILES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem",
            "/etc/ssl/ca-bundle.pem", "/etc/pki/tls/cacert.pem")


def store_dir():
    """The host's store, where its paths say it is: /nix/store (NIX_STORE_DIR, as Nix reads it, for
    the tests). The pod gets it at this path, whatever it's a link to: every store path in it, the
    nix binary's interpreter and libraries included, names it so."""
    return os.path.normpath(os.environ.get("NIX_STORE_DIR") or "/nix/store")


def store_real():
    """Where the store's files are (/nix may be a link, to /var/nix say): the mount's source."""
    return os.path.realpath(store_dir())


def daemon_socket():
    return os.environ.get("NIX_DAEMON_SOCKET_PATH") or "/nix/var/nix/daemon-socket/socket"


PROFILES = ("/nix/var/nix/profiles/default/bin/nix", "/run/current-system/sw/bin/nix", "~/.nix-profile/bin/nix")


def nix_candidates():
    """Every nix the broker could use, in order: each on its PATH, then the usual profiles."""
    found = [os.path.join(d, "nix") for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    return [p for p in dict.fromkeys(found + [os.path.expanduser(p) for p in PROFILES])
            if os.path.isfile(p) and os.access(p, os.X_OK)]


def host_nix():
    """The host's nix, resolved to its path in the store: the first that is (a distribution's
    nix, /usr/bin/nix, can come first on the PATH and isn't: its libraries are the host's, not
    the store's, and wouldn't be in the pod). None when there's none there."""
    store = store_real() + "/"
    for p in nix_candidates():
        real = os.path.realpath(p)
        if real.startswith(store) and os.access(real, os.X_OK):
            return real
    return None


def single_user():
    """Whether the host's Nix is single-user: the store belongs to the broker's user (a
    multi-user store is root's)."""
    try:
        return os.stat(store_real()).st_uid == os.getuid() != 0
    except OSError:
        return False


def system_cas():
    """The host's bundle of trusted CAs, as its TLS clients find it."""
    paths = ssl.get_default_verify_paths()
    for f in (os.environ.get("NIX_SSL_CERT_FILE"), os.environ.get("SSL_CERT_FILE"), paths.cafile,
              paths.openssl_cafile, *CA_FILES):
        if f and os.path.isfile(f):
            return f
    return None


def write_new(path, data):
    """Write a file in the pod's folder (which the pod can write to): a fresh file, renamed over
    whatever is there, never followed if it's a link."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


_procs = {}  # session id -> the daemon processes of its open connections
_procs_lock = threading.Lock()


# --force-untrusted is behind the experimental feature daemon-trust-override, and --process-ops
# behind mounted-ssh-store (the flag was made for that store type): Nix 2.35 refuses the flag
# without it. Turning it on here only lets the flag through, for this process: the client opens no
# store of its own (the daemon's is NIX_REMOTE), and its trust is --force-untrusted's alone.
def daemon_cmd(nix):
    return [nix, "--extra-experimental-features", "nix-command daemon-trust-override mounted-ssh-store",
            "daemon", "--stdio", "--force-untrusted", "--process-ops"]


def daemon_env():
    env = {k: v for k, v in os.environ.items() if k in ENV_KEEP}
    env["NIX_REMOTE"] = "daemon"  # the host's daemon; never the store itself (a single-user Nix fails)
    return env


class NixRelay(socketserver.BaseRequestHandler):
    """One connection of the pod's Nix client: checked, then relayed to a host daemon process of
    its own that treats it as an untrusted user."""

    def handle(self):
        sess = live_session(self.server.session_id)
        cfg = (sess.cfg.get("nix") if sess else None) or {}
        if not cfg.get("nix"):
            return
        req = Request("nix", "nix: a connection to the host's Nix daemon, as an untrusted user")
        req.actions = ["nix:store"]
        ev = None
        # A build opens dozens of connections: checked each time, logged once per ten minutes.
        if not (evaluate(sess, req)[0] == "allow" and recently_allowed(sess, req)):
            ok, ev = check(sess, req, ask=False)
            if not ok:
                return
        try:
            p = subprocess.Popen(daemon_cmd(cfg["nix"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 env=daemon_env(), cwd=BDIR, bufsize=0, start_new_session=True)
        except OSError as e:
            if ev is not None:
                ev["exit"] = 127
                outcome(sess, ev, {"by": "nix", "detail": f"couldn't start {cfg['nix']}: {e}"})
            return
        with _procs_lock:
            _procs.setdefault(sess.id, set()).add(p)
        sock = self.request

        def to_daemon():
            fd = p.stdin.fileno()
            try:
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break
                    while data:
                        data = data[os.write(fd, data):]
            except (OSError, ValueError):
                pass
            finally:
                try:
                    p.stdin.close()
                except OSError:
                    pass

        t = threading.Thread(target=to_daemon, daemon=True)
        t.start()
        try:
            while True:
                data = p.stdout.read(65536)
                if not data:
                    break
                sock.sendall(data)
        except (OSError, ValueError):
            pass
        finally:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            with _procs_lock:
                _procs.get(sess.id, set()).discard(p)
            if ev is not None:
                ev["exit"] = p.returncode


class NixProvider(Provider):
    name = "nix"
    description = "the host's Nix store (read-only) and daemon, as an untrusted Nix user"
    guide = "docs/guides.md#nix"

    def configure(self, sess, cfg, reg, out):
        """[nix] enabled = true: the pod's nix uses the host's store and daemon through the broker."""
        if cfg.get("enabled") is not True:
            return False
        store, nix = store_dir(), host_nix()
        setup = "see apod's guide, Nix, Setting up the host"
        if not os.path.isdir(store) or not nix:
            others = nix_candidates()
            why = (f"the host's nix ({others[0]}) isn't from {store} (a distribution's package?): the pod needs "
                   f"one that is, with its libraries" if others and os.path.isdir(store)
                   else f"the host has no nix in {store} that the broker can find (on its PATH, or a profile's)")
            out["warnings"].append(f"[nix] is on, but {why}; nix is off for this pod ({setup})")
            return False
        if not os.path.exists(daemon_socket()):
            why = (f"the host's Nix is single-user ({store} is yours, and there's no daemon): the pod can't use it "
                   f"safely, as its builds would run as you on the host; pods need a multi-user Nix"
                   if single_user() else
                   f"the host's Nix daemon isn't running ({daemon_socket()} doesn't exist: sudo systemctl enable "
                   f"--now nix-daemon.socket); pods need a multi-user Nix")
            out["warnings"].append(f"[nix] is on, but {why}; nix is off for this pod ({setup})")
            return False
        sess.cfg["nix"] = {"nix": nix}
        out["mounts"].append([store_real(), store, "ro-nolabel"])  # at the path its files name
        out["mounts"].append([nix, "/usr/local/bin/nix", "ro-nolabel"])
        bindir = Path(nix).parent
        for name in CLASSIC:
            f = bindir / name
            if f.exists() and os.path.realpath(f) == nix:
                out["mounts"].append([nix, f"/usr/local/bin/{name}", "ro-nolabel"])
        out["env"]["NIX_REMOTE"] = f"unix://{POD_DIR}/{SOCK}"
        out["env"]["NIX_CONFIG"] = "experimental-features = nix-command flakes"
        # The pod's Nix downloads flake inputs itself: with gh-api on (configured before nix, which
        # loads after it), api.github.com is the broker, whose CA it must trust too.
        cas = system_cas()
        gh_api_ca = BDIR / "gh-api" / "ca.pem"
        bundle = Path(cas).read_bytes() if cas else b""
        if out["hosts"].get("api.github.com") and gh_api_ca.is_file():
            bundle = bundle.rstrip(b"\n") + b"\n" + gh_api_ca.read_bytes()
        if bundle.strip():
            sess.dir.mkdir(parents=True, exist_ok=True)
            write_new(sess.dir / CA_BUNDLE, bundle)
            out["env"]["NIX_SSL_CERT_FILE"] = f"{POD_DIR}/{CA_BUNDLE}"
        else:
            out["warnings"].append("nix: no CA bundle found on the host; the pod's Nix uses its own default")
        if not allowed(sess, "nix:store"):
            out["warnings"].append(f"[nix] is on, but this identity doesn't allow nix:store, so every connection to "
                                   f"the host's Nix will be refused: add allow = [\"nix:store\"] to "
                                   f"{reg.get('identity_file') or 'its identity.toml'}, or allow the first refused "
                                   f"one for the identity")
        out["context"].append(
            "nix is the host's Nix: /nix/store is the host's (read-only), and builds run in the host's daemon, "
            "through the broker, as an untrusted Nix user (no unsigned paths, no substituters or sandbox settings "
            "of your own; what you build lands in the host's store). Each connection needs nix:store: if Nix "
            "can't reach the daemon (unexpected end of file), the user hasn't allowed it; ask them.")
        return True

    def listen(self, sess):
        if not sess.cfg.get("nix"):
            return []
        return [unix_listen(sess.dir / SOCK, NixRelay, sess.id)]

    def close(self, session_id):
        with _procs_lock:
            procs = _procs.pop(session_id, set())
        for p in procs:
            try:
                p.kill()
            except OSError:
                pass


provider(NixProvider())
