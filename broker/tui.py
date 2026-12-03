"""apod broker ui: a terminal UI over the broker's admin socket."""
import os
import re

import herdr
from core import BrokerError, client, fmt_scope, fmt_target, fmt_time, now

TUI_VIEWS = ["requests", "sessions", "grants"]


def notify_style():
    """How to ask the terminal for a desktop notification: APOD_BROKER_NOTIFY (osc9, osc99,
    osc777, bell, none), else from the terminal's environment; the bell inside a multiplexer
    (herdr, tmux, screen, zellij) and as the fallback."""
    v = os.environ.get("APOD_BROKER_NOTIFY", "").strip().lower()
    if v:
        return v
    tp, term = os.environ.get("TERM_PROGRAM", "").lower(), os.environ.get("TERM", "")
    # A multiplexer keeps notification sequences to itself (herdr reads OSC 9 as a progress
    # report), but passes the bell on. The outer terminal's variables can still be there (an older
    # herdr keeps TERM_PROGRAM, tmux keeps KITTY_WINDOW_ID and VTE_VERSION; the Herdr app's
    # terminals say TERM_PROGRAM=ghostty and show no OSC 9), so the guess below would be wrong, and
    # the broker would leave out notify-send for a notification nobody sees.
    if (tp in ("herdr", "tmux") or term.startswith(("tmux", "screen"))
            or any(os.environ.get(k) for k in ("HERDR_ENV", "HERDR_PANE_ID", "HC_TERMINAL_ID", "TMUX", "STY",
                                               "ZELLIJ"))):
        return "bell"
    if os.environ.get("KITTY_WINDOW_ID") or "kitty" in term:
        return "osc99"
    if tp in ("ghostty", "iterm.app", "wezterm") or "ghostty" in term:
        return "osc9"
    if term.startswith(("foot", "rxvt")) or os.environ.get("VTE_VERSION"):
        return "osc777"
    return "bell"


def notify_seq(style, title, body):
    """The escape sequence for a notification. The text is partly the agent's (the request), so
    control characters (ESC, BEL, ...) are dropped: they'd let it write to your terminal."""
    clean = lambda t: re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", t)[:200]
    title, body = clean(title), clean(body)
    if style == "osc9":
        return f"\x1b]9;{title}: {body}\x1b\\"
    if style == "osc99":
        return f"\x1b]99;;{title}: {body}\x1b\\"
    if style == "osc777":
        return f"\x1b]777;notify;{title.replace(';', ',')};{body.replace(';', ',')}\x1b\\"
    return ""


def desktop_notifies(style):
    """Whether the TUI's notification is a desktop one (not just the bell): then the broker leaves
    out its own notify-send while the TUI runs. If the terminal ignores the sequence (a wrong
    guess), you only get the bell: set APOD_BROKER_NOTIFY."""
    return style in ("osc9", "osc99", "osc777")


def shows_status():
    """Whether the TUI's terminal shows its program's status (OSC 7501): the Herdr app's do, not a
    multiplexer run inside one (it keeps the sequence; HC_TERMINAL_ID is still set there). Then the
    TUI says "needs you" there while a request waits, and the broker leaves out the agent's
    terminal. APOD_HERDR=0 turns it off."""
    tp, term = os.environ.get("TERM_PROGRAM", "").lower(), os.environ.get("TERM", "")
    nested = (tp in ("herdr", "tmux") or term.startswith(("tmux", "screen"))
              or any(os.environ.get(k) for k in ("HERDR_PANE_ID", "TMUX", "STY", "ZELLIJ")))
    return os.environ.get("APOD_HERDR", "1") != "0" and bool(os.environ.get("HC_TERMINAL_ID")) and not nested


STATUS_APP = {"app": "apod-broker"}
STATUS_CLEAR = b"\x1b]7501;state=clear\x1b\\"


def status_seq(pending):
    """The TUI's own status: blocked while requests wait (the newest as the message), else none.
    Not idle: the app takes blocked to idle, unseen, as done, and would alert for it."""
    if not pending:
        return STATUS_CLEAR
    e = max(pending, key=lambda e: e["ts"])
    more = f" (+{len(pending) - 1} more)" if len(pending) > 1 else ""
    msg = herdr._text(f"{e.get('name') or e['profile']} asks: {e['request']}{more}")[:200]
    return herdr.status_report(STATUS_APP, "blocked", kind="permission", msg=msg)


def write_terminal(seq):
    try:
        os.write(1, seq)
    except OSError:
        pass


def main():
    import curses
    try:
        curses.wrapper(run)
    finally:
        # Quitting hands desktop notifications and "needs you" back to the broker at once, not
        # after TUI_FRESH, and clears the TUI's status in its terminal.
        body = {}
        if desktop_notifies(notify_style()):
            body["tui_notifies"] = False
        if shows_status():
            body["tui_status"] = False
            write_terminal(STATUS_CLEAR)
        if body:
            try:
                client("/state", body, timeout=5)
            except (OSError, BrokerError, ValueError):
                pass


def notify_terminal(style, title, body):
    seq = notify_seq(style, title, body)
    if seq:
        try:
            os.write(1, seq.encode())
        except OSError:
            pass


def tui_rows(view, st):
    """Rows of a view: (key, text, style, item); key None for headings (not selectable)."""
    rows = []
    if st is None:
        return rows
    names = {x["id"]: x.get("name") for x in st["sessions"]}
    who = lambda e: (names.get(e["session"]) or e.get("name") or e["profile"])[:24]
    if view == "requests":
        pend = st["pending"]
        rows.append((None, f"Waiting for approval ({len(pend)})", "head", None))
        for e in pend:
            left = max(0, int(e["ts"] + st["ask_timeout"] - now()))
            rows.append((("ev", e["id"]), f"{e['id']:>5} {left:>3}s  {who(e):<24} {e['request']}", "pending", e))
        if not pend:
            rows.append((None, "      nothing waiting", "dim", None))
        rows.append((None, "", "dim", None))
        rows.append((None, "Recent requests", "head", None))
        for e in reversed([e for e in st["events"] if e["decision"] != "pending"]):
            rows.append((("ev", e["id"]), f"{e['id']:>5} {fmt_time(e['ts'])[6:]}  {who(e):<24} "
                         f"{e['decision']:<17} {e['request']}", tui_style(e["decision"]), e))
    elif view == "sessions":
        for s in st["sessions"]:
            login = ", ".join((s.get("accounts") or {}).values())
            rows.append((("s", s["id"]), (f"{s['name']}  ·  " if s.get("name") else "") + f"{s['profile']}" + (f"  ·  {s['role']}" if s.get("role") else "") + (f" as {login}" if login else "")
                         + f"  ·  {s['project']}  ·  {s['id']}", "head", s))
            lv = s.get("levels") or {}
            entries = [(k, fmt_scope(k, v) + (f"  {lv[k][v]}" if v in lv.get(k, {}) else ""), v)
                       for k, vs in s["scope"].items() for v in vs] + \
                [("granted", v, v) for v in s["grants"]["actions"] + s["grants"]["unscoped"]]
            for kind, label, value in entries:
                rows.append((("e", s["id"], kind, value), f"    {'granted' if kind == 'granted' else 'scope':<8} {label}",
                             "grant" if kind == "granted" else "", {"session": s["id"], "kind": kind, "value": value}))
            if not entries:
                rows.append((None, "    no scope", "dim", None))
            rows.append((None, "", "dim", None))
        if not st["sessions"]:
            rows.append((None, "No sessions (pods that use the broker show up here).", "dim", None))
    else:
        for p, saved in st["grants"].items():
            for what in ("scope", "allow"):
                for a in saved.get(what, []):
                    rows.append((("g", p, a), f"{p:<14} {what:<6} {a}", "", {"profile": p, "entry": a}))
        if not rows:
            rows.append((None, "Nothing approved for a profile (\"for profile\" adds it here, for its later launches).",
                         "dim", None))
    return rows


def tui_style(decision):
    if decision.startswith(("allowed", "approved")):
        return "ok"
    if decision == "pending":
        return "pending"
    return "bad"


def tui_detail(e, st, width, height=None):
    """The detail pane's lines, at most HEIGHT: each field is cut to fit, the request text first
    (y copies it all)."""
    import textwrap
    fields = [textwrap.wrap(line, max(20, width - 2), subsequent_indent="  ") or [""]
              for line in tui_detail_lines(e, st)]
    if height is not None:
        # Every field keeps its first line. The rest of the room goes to the actions, targets,
        # reason and status first, then to the request text; a cut field ends with "…".
        room = max(0, height - len(fields))
        keep = [1] * len(fields)
        for i in list(range(1, len(fields))) + [0]:
            keep[i] += min(len(fields[i]) - 1, room)
            room -= keep[i] - 1
        for i, f in enumerate(fields):
            if keep[i] < len(f):
                fields[i] = f[:keep[i] - 1] + [f[keep[i] - 1][:max(0, width - 4)] + " …"]
    return [line for f in fields for line in f]


def copy_seq(text):
    """OSC 52: put TEXT on the clipboard (most terminals; VTE ones such as GNOME Terminal ignore
    it). Base64, so nothing in TEXT reaches the terminal as a control sequence."""
    import base64
    return f"\x1b]52;c;{base64.b64encode(text.encode()).decode()}\x1b\\"


def tui_detail_lines(e, st):
    """A request's details, unwrapped: what the detail pane shows and y copies."""
    if e is None:
        return []
    name = next((x.get("name") for x in st["sessions"] if x["id"] == e["session"]), None) or e.get("name")
    lines = [f"#{e['id']}  {e['request']}",
             (f"{name} · " if name else "") + f"{e['profile']}" + (f" · role {e['role']}" if e.get("role") else "") + (f" as {', '.join(e['accounts'].values())}" if e.get("accounts") else "") + f" · {e['project']}",
             f"actions: {', '.join(e['actions']) or '-'}",
             f"targets: {', '.join(fmt_target(tuple(t)) for t in e['targets']) or '-'}"]
    if e.get("reason"):
        lines.append(f"why: {e['reason']}")
    if e["decision"] == "pending":
        left = max(0, int(e["ts"] + st["ask_timeout"] - now()))
        lines.append(f"waiting, {left}s left")
    else:
        d = e["decision"] + (f", exit {e['exit']}" if e.get("exit") not in (None, 0) else "")
        if d.startswith(("rejected", "timed out", "denied by")) and (e["missing"] or e["out"] or e.get("raise")):
            d += " · granting it lets the agent retry"
        lines.append(d)
    return lines


def can_grant(e):
    return e["decision"].startswith(("rejected", "timed out", "denied by")) and bool(e["missing"] or e["out"] or e.get("raise"))


def tui_buttons(view, item, mouse=True):
    """The footer's buttons for a view and its selected row: [(key, label)]; each is clickable and
    does what pressing its key does."""
    b = []
    if view == "requests" and item:
        if item["decision"] == "pending":
            b = [("a", "Allow once"), ("s", "For session"), ("p", f"For profile {item['profile']}"), ("d", "Deny")]
        elif can_grant(item):
            b = [("s", "Grant for session"), ("p", f"Grant for profile {item['profile']}")]
        b.append(("y", "Copy"))
    elif view == "sessions" and item and "value" in item:
        b = [("x", "Remove")]
    elif view == "grants" and item:
        b = [("x", "Remove")]
    return b + [("m", "Select text" if mouse else "Mouse on"), ("\t", "Next view"), ("q", "Quit")]


def run(scr):
    import curses
    curses.curs_set(0)
    scr.timeout(1000)
    scr.keypad(True)
    mouse = True
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    curses.mouseinterval(0)  # a press acts at once, no waiting to tell clicks from double clicks
    styles = {"": curses.A_NORMAL, "dim": curses.A_DIM, "head": curses.A_BOLD, "button": curses.A_REVERSE,
              "ok": curses.A_NORMAL, "bad": curses.A_NORMAL, "pending": curses.A_BOLD, "grant": curses.A_NORMAL}
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        for i, c in enumerate((curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_CYAN), 1):
            curses.init_pair(i, c, bg)
        styles.update(ok=curses.color_pair(1), bad=curses.color_pair(2),
                      pending=curses.color_pair(3) | curses.A_BOLD, grant=curses.color_pair(4),
                      head=curses.color_pair(4) | curses.A_BOLD)
    view, sel, top, msg, msg_t, seen, st, err = "requests", None, 0, "", 0, None, None, None
    notify = None if notify_style() == "none" else notify_style()
    poll = {"tui_notifies": True} if desktop_notifies(notify) else {}
    status = shows_status()
    if status:
        poll["tui_status"] = True
    shown = None  # the status last written to the terminal
    press = curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED
    wheel_up = getattr(curses, "BUTTON4_PRESSED", 0)
    wheel_down = getattr(curses, "BUTTON5_PRESSED", 0)

    def put(y, x, text, attr=0):
        h, w = scr.getmaxyx()
        if 0 <= y < h and x < w:
            try:
                scr.addnstr(y, x, text, w - x - (1 if y == h - 1 else 0), attr)
            except curses.error:
                pass

    while True:
        try:
            st, err = client("/state", poll, timeout=5), None
        except (OSError, BrokerError, ValueError) as e:
            err = f"broker not reachable: {e}"
        pend_ids = {e["id"] for e in st["pending"]} if st else set()
        if seen is not None and pend_ids - seen:
            if notify:
                curses.beep()
                e = next(e for e in st["pending"] if e["id"] == min(pend_ids - seen))
                notify_terminal(notify, f"apod broker: {e.get('name') or e['profile']} asks", e["request"])
            if view == "requests":
                sel = ("ev", min(pend_ids - seen))
        seen = pend_ids
        if status:
            # The broker gone: its requests are too, so no "needs you" for what was waiting.
            seq = status_seq(st["pending"] if st and not err else [])
            if seq != shown:
                write_terminal(seq)
                shown = seq
        rows = tui_rows(view, st)
        keys = [r[0] for r in rows if r[0] is not None]
        if sel not in keys:
            sel = keys[0] if keys else None
        idx = next((i for i, r in enumerate(rows) if r[0] == sel), 0)
        item = rows[idx][3] if rows and rows[idx][0] is not None else None

        hits = []  # (y, x0, x1, what): what's under the mouse
        scr.erase()
        h, w = scr.getmaxyx()
        title = " apod broker "
        if st:
            title += f"· {len(st['sessions'])} session(s) · {len(st['pending'])} waiting · requests wait {st['ask_timeout']}s "
        put(0, 0, title.ljust(w), curses.A_REVERSE)
        x = 1
        for i, v in enumerate(TUI_VIEWS):
            label = f" {i + 1} {v.capitalize()} "
            put(1, x, label, curses.A_REVERSE if v == view else curses.A_DIM)
            hits.append((1, x, x + len(label), ("view", v)))
            x += len(label) + 1
        if err:
            put(2, 1, err, styles["bad"])
        elif msg and now() - msg_t < 6:
            put(2, 1, msg, styles["grant"])
        # The detail pane gets at most half the room below the tabs, so the list always shows.
        detail = tui_detail(item, st, w, max(6, (h - 5) // 2)) if view == "requests" and item else []
        list_h = max(1, h - 5 - (len(detail) + 1 if detail else 0))
        if idx < top:
            top = idx
        elif idx >= top + list_h:
            top = idx - list_h + 1
        top = max(0, min(top, max(0, len(rows) - list_h)))
        for i, (key, text, style, _) in enumerate(rows[top:top + list_h]):
            attr = styles.get(style, 0)
            if key is not None and key == sel:
                attr |= curses.A_REVERSE
                text = text.ljust(w - 2)
            put(3 + i, 1, text, attr)
            if key is not None:
                hits.append((3 + i, 0, w, ("row", key)))
        if detail:
            y = h - 2 - len(detail)
            put(y - 1, 0, "─" * w, curses.A_DIM)
            for i, line in enumerate(detail):
                put(y + i, 1, line, curses.A_BOLD if i == 0 else 0)
        x = 1
        for key, label in tui_buttons(view, item, mouse):
            text = f" {'Tab' if key == chr(9) else key} {label} "
            if x + len(text) >= w:
                break
            put(h - 1, x, text, styles["button"] if key not in (chr(9), "q") else curses.A_DIM | curses.A_REVERSE)
            hits.append((h - 1, x, x + len(text), ("key", key)))
            x += len(text) + 1
        scr.refresh()

        k = scr.getch()
        if k == -1:
            continue
        if k == curses.KEY_MOUSE:
            try:
                _, mx, my, _, bstate = curses.getmouse()
            except curses.error:
                continue
            if bstate & wheel_up:
                k = curses.KEY_UP
            elif bstate & wheel_down:
                k = curses.KEY_DOWN
            elif bstate & press:
                what = next((t for y, x0, x1, t in hits if y == my and x0 <= mx < x1), None)
                if what is None:
                    continue
                if what[0] == "view":
                    view, sel, top = what[1], None, 0
                    continue
                if what[0] == "row":
                    sel = what[1]
                    continue
                k = ord(what[1])
            else:
                continue
        ch = chr(k) if 0 < k < 256 else ""
        try:
            if ch in ("q", "\x1b"):
                return
            if ch == "\t" or k == curses.KEY_BTAB:
                view = TUI_VIEWS[(TUI_VIEWS.index(view) + (1 if ch == "\t" else -1)) % len(TUI_VIEWS)]
                sel, top = None, 0
            elif ch in ("1", "2", "3"):
                view, sel, top = TUI_VIEWS[int(ch) - 1], None, 0
            elif k in (curses.KEY_DOWN, ord("j"), curses.KEY_UP, ord("k"), curses.KEY_NPAGE, curses.KEY_PPAGE,
                       curses.KEY_HOME, curses.KEY_END, ord("g"), ord("G")) and keys:
                i = keys.index(sel) if sel in keys else 0
                step = {curses.KEY_DOWN: 1, ord("j"): 1, curses.KEY_UP: -1, ord("k"): -1,
                        curses.KEY_NPAGE: list_h, curses.KEY_PPAGE: -list_h}.get(k)
                i = 0 if k in (curses.KEY_HOME, ord("g")) else len(keys) - 1 if k in (curses.KEY_END, ord("G")) else i + step
                sel = keys[max(0, min(len(keys) - 1, i))]
            elif ch == "m":
                # Mouse off: the terminal's own selection works again (so does Shift+drag, in most
                # terminals, with the mouse on).
                mouse = not mouse
                curses.mousemask(curses.ALL_MOUSE_EVENTS if mouse else 0)
                msg, msg_t = ("mouse on" if mouse else "mouse off: select text with the mouse; m to turn it back on"), now()
            elif view == "requests" and item and ch == "y":
                os.write(1, copy_seq("\n".join(tui_detail_lines(item, st)) + "\n").encode())
                msg, msg_t = f"copied #{item['id']} to the clipboard (if the terminal allows OSC 52)", now()
            elif view == "requests" and item and ch and ch in "aspd":
                how = {"a": "once", "s": "session", "p": "profile", "d": "deny"}[ch]
                ev = client("/decide", {"id": item["id"], "how": how})
                msg = f"{'denied' if how == 'deny' else 'allowed ' + how}: {ev['request']}"
                msg_t = now()
            elif view == "sessions" and item and ch == "x" and "value" in item:
                client("/scope/remove", item)
                msg, msg_t = f"removed {item['value']} from session {item['session']}", now()
            elif view == "grants" and item and ch == "x":
                client("/grants/remove", item)
                msg, msg_t = f"removed {item['entry']} from profile {item['profile']}", now()
        except (OSError, BrokerError, ValueError) as e:
            msg, msg_t = str(e), now()
