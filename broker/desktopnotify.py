"""Desktop notifications on the host: notify() sends one, for the broker and its extensions.

Over D-Bus, on one connection kept for the broker's life: without a .desktop file to go by, GNOME
groups notifications by the process that sent them, so those of a notify-send each (a new process,
a new connection) never stack. PyGObject (gi) does the D-Bus part. It's optional: without it, without
a session bus, or when the call fails, notify-send sends the notification.
"""
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

APP = "apod"
TIMEOUT = 3  # seconds, for each D-Bus call and for connecting
TITLE_MAX, TEXT_MAX = 200, 1000  # characters: a pod's request can be megabytes, too much for a desktop to lay out
BUS = ("org.freedesktop.Notifications", "/org/freedesktop/Notifications", "org.freedesktop.Notifications")

# The connection. The lock is for making it, never held during a notification's own calls (nor the
# broker's LOCK with it).
_lock = threading.Lock()
_conn = None


class Unanswered(Exception):
    """The notification went to the server, which didn't answer in time: it may still show it."""


def _gio():
    """(Gio, GLib) from PyGObject; raises when it isn't there (apod-broker's python3 may not be the
    one the system's PyGObject is for)."""
    import gi
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    return Gio, GLib


def _address():
    """The session bus's address, "" without one. Not GLib's own lookup, which goes on to start a
    bus with dbus-launch: nobody would see a notification sent there."""
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    run = os.environ.get("XDG_RUNTIME_DIR", "")
    if not addr and run and (Path(run) / "bus").is_socket():
        addr = f"unix:path={run}/bus"
    return addr


def _call(Gio, conn, method, args):
    return conn.call_sync(*BUS, method, args, None, Gio.DBusCallFlags.NONE, TIMEOUT * 1000, None).unpack()


def _connect(Gio):
    """The connection there is, or a new one if there's none or it closed (you logged out and in
    again)."""
    global _conn
    if not _lock.acquire(timeout=TIMEOUT):
        raise TimeoutError("the session bus doesn't answer")
    try:
        if _conn is None or _conn.is_closed():
            _conn = None
            addr = _address()
            if not addr:
                raise OSError("no session bus")
            # A connection of our own, not Gio.bus_get_sync's: that one is shared, and ends the
            # process when the bus goes away.
            cancel = Gio.Cancellable()
            timer = threading.Timer(TIMEOUT, cancel.cancel)
            timer.daemon = True
            timer.start()
            try:
                conn = Gio.DBusConnection.new_for_address_sync(
                    addr, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                    None, cancel)
            finally:
                timer.cancel()
            conn.set_exit_on_close(False)
            _conn = conn
        return _conn
    finally:
        _lock.release()


def _send(title, text, urgent):
    """Send it over D-Bus; raises when that fails."""
    Gio, GLib = _gio()
    hints = {"urgency": GLib.Variant("y", 2)} if urgent else {}
    for again in (True, False):
        conn = _connect(Gio)
        try:
            # Asked each time: another notification server can take over while the connection lasts.
            markup = "body-markup" in _call(Gio, conn, "GetCapabilities", None)[0]
            body = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") if markup else text
            args = GLib.Variant("(susssasa{sv}i)", (APP, 0, "", title, body, [], hints, -1))
            try:
                _call(Gio, conn, "Notify", args)
            except GLib.Error as e:
                if e.matches(Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT):
                    raise Unanswered(f"the notification server didn't answer in {TIMEOUT} seconds "
                                     "(it may still show the notification)") from e
                raise
            return
        except Unanswered:
            raise
        except Exception:
            if not (again and conn.is_closed()):  # closed under us: once more, on a new one
                raise


def _clean(text, limit):
    """Text as D-Bus and a command line can carry it: valid UTF-8, no control characters; cut to limit."""
    text = str(text)
    text = text if len(text) <= limit else text[:limit - 1] + "…"
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", text).encode("utf-8", "replace").decode()


def notify(title, text, urgent=False):
    """Send the user a desktop notification, as plain text (from a pod, say: a server that reads markup
    gets it escaped; notify-send, the fallback, passes it on as it is), cut when very long. Waits until it's sent, some
    seconds at worst. Returns a CompletedProcess like run_quiet's, and never raises: returncode 0 when
    it was sent, else stderr says why not and args[0] what failed."""
    title, text = _clean(title, TITLE_MAX), _clean(text, TEXT_MAX)
    try:
        _send(title, text, urgent)
        return subprocess.CompletedProcess(["D-Bus"], 0, "", "")
    except Unanswered as e:  # not with notify-send too: you'd get it twice
        return subprocess.CompletedProcess(["D-Bus"], 1, "", str(e))
    except Exception as e:  # noqa: BLE001 (no gi, no bus, GLib.Error: notify-send, whatever it was)
        why = str(e) or repr(e)
    # --: a title or text that starts with - isn't an option.
    cmd = ["notify-send", "-a", APP, *(["-u", "critical"] if urgent else []), "--", title, text]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        r = subprocess.CompletedProcess(cmd, 127, "", str(e))
    if r.returncode:
        r.stderr = f"{r.stderr.strip()} (and over D-Bus: {why})"
    return r


def available():
    """Whether notify() has a way to send: notify-send, or PyGObject and a session bus."""
    if shutil.which("notify-send"):
        return True
    try:
        _gio()
    except Exception:  # noqa: BLE001 (not installed, or broken)
        return False
    return bool(_address())
