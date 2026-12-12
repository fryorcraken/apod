"""display provider: a Wayland display in the pod, which you watch and use over VNC.

    # ~/.config/apod/config.toml (every profile) or a profile's profile.toml
    [display]
    enabled = true
    # size = "1600x1000"     # the display's size, in pixels

The pod runs a compositor of its own, headless (sway, drawing in software), and wayvnc, which
serves it on a unix socket in the pod's folder. Apps in the pod open their windows there
(WAYLAND_DISPLAY is set); nothing of the pod reaches your desktop, and the pod sees nothing of
it. `apod vnc` on the host opens a VNC viewer on the pod's display. The image needs sway and
wayvnc (and grim, for the agent's screenshots): see the guide.

The viewer never connects to the pod's folder, where the pod could put anything: it connects to
a socket the broker serves in apod's runtime folder, display/<session>.sock, and the broker relays
each connection to the pod's vnc.sock, once it's checked that the process listening there is in
the pod (its pid namespace is the pod's: SO_PEERCRED, and podman for the pod's pid).

No action: what the pod gets is its own display, and only you connect to it."""
import os
import re
import socket
import socketserver
import struct
import subprocess
import sys
import threading
from pathlib import Path

from api import POD_DIR, RUNTIME, Provider, provider, unix_listen

SOCK = "vnc.sock"  # wayvnc's, in the pod's folder
RUNTIME_DIR = "/tmp/apod-display"  # the pod's XDG_RUNTIME_DIR: the compositor's sockets
SIZE = re.compile(r"([1-9][0-9]{2,4})x([1-9][0-9]{2,4})")
DEFAULT_SIZE = "1600x1000"
STARTER = Path(__file__).resolve().parent / "apod-display"


def host_dir():
    """The broker's display sockets, for viewers: in apod's runtime folder (private), not the pod's."""
    return RUNTIME / "display"


def host_sock(session_id):
    return host_dir() / f"{session_id}.sock"


def pod_pid(session_id):
    """The pod's main process, as the host sees it (podman), or None."""
    try:
        r = subprocess.run(["podman", "ps", "--filter", f"label=apod.broker={session_id}", "--format", "{{.Pid}}"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    pids = r.stdout.split() if r.returncode == 0 else []
    return int(pids[0]) if len(pids) == 1 and pids[0].isdigit() and pids[0] != "0" else None


def pid_ns(pid):
    try:
        return os.stat(f"/proc/{pid}/ns/pid").st_ino
    except OSError:
        return None


def peer_pid(sock):
    pid, _uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    return pid


def in_pod(sock, session_id):
    """Whether what listens at the other end of sock is a process of the session's pod: the pod
    can put any socket (or a link to one) at its vnc.sock."""
    pod = pod_pid(session_id)
    want = pid_ns(pod) if pod else None
    if want is None:
        return False
    peer = peer_pid(sock)
    return peer > 0 and pid_ns(peer) == want


def pipe(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass


class ViewerRelay(socketserver.BaseRequestHandler):
    """A viewer's connection, on the host: relayed to the pod's wayvnc."""

    def handle(self):
        sid = self.server.session_id
        up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            try:
                up.connect(str(self.server.pod_sock))
            except OSError as e:  # the display isn't up, or went away: the viewer sees the connection closed
                print(f"apod-broker: display: {sid}: no display to show ({self.server.pod_sock}: {e.strerror})",
                      file=sys.stderr, flush=True)
                return
            if not in_pod(up, sid):
                print(f"apod-broker: display: {sid}: refused a viewer: what listens at {self.server.pod_sock} "
                      f"isn't the pod's", file=sys.stderr, flush=True)
                return
            t = threading.Thread(target=pipe, args=(self.request, up), daemon=True)
            t.start()
            pipe(up, self.request)
            t.join()
        except OSError:
            pass
        finally:
            up.close()


class DisplayProvider(Provider):
    name = "display"
    description = "a Wayland display in the pod (headless sway), which you watch and use with apod vnc"
    guide = "docs/guides.md#a-display"
    needs_target = False

    def configure(self, sess, cfg, reg, out):
        """[display] enabled = true: a compositor in the pod, served over VNC to apod vnc."""
        if cfg.get("enabled") is not True:
            return False
        size = cfg.get("size", DEFAULT_SIZE)
        if not isinstance(size, str) or not SIZE.fullmatch(size):
            out["warnings"].append(f"[display] size {size!r} isn't WIDTHxHEIGHT (like {DEFAULT_SIZE}): using {DEFAULT_SIZE}")
            size = DEFAULT_SIZE
        sess.cfg["display"] = {"on": True}
        out["mounts"].append([str(STARTER), "/usr/local/bin/apod-display", "ro"])
        out["env"].update({"XDG_RUNTIME_DIR": RUNTIME_DIR, "WAYLAND_DISPLAY": "wayland-0",
                           "QT_QPA_PLATFORM": "wayland", "APOD_DISPLAY_SIZE": size})
        out["start"].append(["/usr/local/bin/apod-display", f"{POD_DIR}/{SOCK}"])
        out["context"].append(
            f"A Wayland display runs in this pod (headless sway, {size}, software rendering; WAYLAND_DISPLAY is set): "
            "GUI apps you start open their windows there, and the user watches and uses it over VNC (apod vnc on "
            "the host). To see it, take a screenshot (grim /tmp/screen.png, then read the file). It isn't the "
            "user's desktop: nothing you open there reaches it. If no display came up (apod-display said why at "
            "the pod's start), the image lacks sway or wayvnc; the user adds them to the image.")
        return True

    def listen(self, sess):
        if not (sess.cfg.get("display") or {}).get("on"):
            return []
        d = host_dir()
        d.mkdir(mode=0o700, exist_ok=True)
        srv = unix_listen(host_sock(sess.id), ViewerRelay, sess.id)
        srv.pod_sock = sess.dir / SOCK
        return [srv]

    def close(self, session_id):
        host_sock(session_id).unlink(missing_ok=True)


provider(DisplayProvider())
