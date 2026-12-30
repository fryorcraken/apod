"""Example apod broker extension: the agent sends you a desktop notification on the host.

In the pod: apod-notify [--urgent] TEXT. The broker checks the request (action notify:send or
notify:urgent; no target, so no scope level holds it: the identity's allow does), then sends
the notification on the host, titled with the agent session's name: over D-Bus, on the broker's one
connection, so that GNOME stacks them (with PyGObject; otherwise with notify-send), or with the
command you set.

It's shipped, so it's always loaded; it's active for identities that turn it on:

    # ~/.config/apod/identities/<identity>.toml (or ~/.config/apod/config.toml for every identity;
    # `apod broker paths` says where they are)
    [notify]
    enabled = true
    # command = ["my-notifier"]                   # run this instead, with TITLE TEXT
    # urgent = ["-u", "critical"]                 # added to the command for --urgent (this is the default)

    # and, at the top of identity.toml, to send them without asking:
    allow = ["notify:send"]

Without that, each notification waits for your approval like any other request (approve "for
the identity" once to stop being asked). See EXTENSIONS.md for the API this uses.
"""
import json
import shutil
from pathlib import Path

from api import Provider, Request, can_notify, check, notify, outcome, provider, read_body, rejected_msg, run_quiet

CLIENT = Path(__file__).resolve().parent / "apod-notify"
COMMAND, URGENT = ["notify-send", "-a", "apod"], ["-u", "critical"]  # where only the other one is set


def handle(h, sess, method):
    # 1. Read and validate what the pod sent. Everything from the pod is untrusted.
    try:
        body = json.loads(read_body(h))
        text = str(body["text"]).strip()[:500]
        urgent = bool(body.get("urgent", False))
    except (ValueError, KeyError, TypeError):
        return h.send_json({"error": "bad request: expected {\"text\": ..., \"urgent\": false}"}, 400)
    if not text:
        return h.send_json({"error": "empty notification"}, 400)

    # 2. Classify it: what it does (actions) and what it touches (targets; none here).
    req = Request("notify", f"notify{' (urgent)' if urgent else ''}: {text[:60]}")
    req.actions = ["notify:urgent" if urgent else "notify:send"]

    # 3. Check it: allowed by the identity's allow, or approved by the user while it waits.
    ok, ev = check(sess, req)
    if not ok:
        return h.send_json({"error": rejected_msg(req, ev)}, 403)

    # 4. Act on the host: the broker's own notification, or the user's command, fixed and with no
    #    shell: the text is an argument.
    title, cfg = sess.title() or f"apod {sess.identity}", sess.cfg["notify"]
    # A session saved by an older broker doesn't say whether the user set the command.
    if cfg.get("custom", (cfg["command"], cfg["urgent"]) != (COMMAND, URGENT)):
        # --, for notify-send: a title or text that starts with - isn't an option. Your own command may
        # not know --, so it doesn't get one.
        end = ["--"] if cfg["command"] == COMMAND else []
        r = run_quiet([*cfg["command"], *(cfg["urgent"] if urgent else []), *end, title, text])
    else:
        r = notify(title, text, urgent)
    ev["exit"] = r.returncode
    # 5. Say how it went: a failure shows in the TUI (and, if the pod can't fix it, under "Needs you").
    if r.returncode:
        outcome(sess, ev, {"by": r.args[0], "detail": r.stderr})
        return h.send_json({"error": f"{r.args[0]} failed on the host: {r.stderr.strip()}"}, 500)
    outcome(sess, ev, None)
    return h.send_json({"ok": True})


class NotifyProvider(Provider):
    name = "notify"  # the [notify] table in identity.toml, notify:* actions
    description = "desktop notifications on the host (apod-notify)"
    guide = "docs/guides.md#notifications"
    routes = [("POST", "/notify", handle)]

    def configure(self, sess, cfg, reg, out):
        """Called when a pod registers, with identity.toml's [notify] table. Returns whether the
        provider is active for this pod."""
        if not cfg.get("enabled"):
            return False
        custom = bool(cfg.get("command")) or "urgent" in cfg
        cmd = list(cfg.get("command") or COMMAND)
        if not (shutil.which(cmd[0]) if custom else can_notify()):
            out["context"].append(f"apod-notify is unavailable: {cmd[0]} isn't installed on the host"
                                  + ("." if custom else ", nor PyGObject with a session bus."))
            return False
        # sess.cfg is saved with the session, so this survives a broker restart.
        sess.cfg["notify"] = {"command": cmd, "urgent": list(cfg.get("urgent", URGENT)), "custom": custom}
        out["mounts"].append([str(CLIENT), "/usr/local/bin/apod-notify", "ro"])
        out["context"].append("apod-notify [--urgent] TEXT sends the user a desktop notification on the host: "
                              "use it when you finish a long task or need their input.")
        return True


provider(NotifyProvider())
