"""apod broker ui: a terminal UI over the broker's admin socket."""
import os
import re
import time

import elevate
import herdr
import settings
from core import (PATHS, SCOPES, BrokerError, client, fmt_scope, fmt_target, fmt_time, fmt_window, now,
                  parse_scope)

TUI_VIEWS = ["requests", "sessions", "grants"]
NARROW = 80  # columns: below it, the lists' own columns shrink and the footer takes several rows


def setting(table, key):
    """(value, what's wrong with it or None): one of your settings (settings.py), with this
    terminal's environment."""
    return settings.Settings(PATHS, os.environ).get_or_default(table, key)


def notify_style():
    """How to ask the terminal for a desktop notification: [broker] tui_notify (osc9, osc99,
    osc777, bell, none; the bell for anything else), else from the terminal's environment; the bell
    inside a multiplexer (herdr, tmux, screen, zellij) and as the fallback."""
    v, error = setting("broker", "tui_notify")
    if v or error:
        return v or "bell"
    tp, term = os.environ.get("TERM_PROGRAM", "").lower(), os.environ.get("TERM", "")
    # A multiplexer keeps notification sequences to itself (herdr reads OSC 9 as a progress
    # report), but passes the bell on. The outer terminal's variables can still be there (an older
    # herdr keeps TERM_PROGRAM, tmux keeps KITTY_WINDOW_ID and VTE_VERSION; the Herdr app's
    # terminals say TERM_PROGRAM=ghostty and show no OSC 9), so the guess below would be wrong, and
    # the broker would leave out its own notification for one nobody sees.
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
    out its own notification while the TUI runs. If the terminal ignores the sequence (a wrong
    guess), you only get the bell: set [broker] tui_notify."""
    return style in ("osc9", "osc99", "osc777")


def shows_status():
    """Whether the TUI's terminal shows its program's status (OSC 7501): the Herdr app's do, not a
    multiplexer run inside one (it keeps the sequence; HC_TERMINAL_ID is still set there). Then the
    TUI says "needs you" there while a request waits, and the broker leaves out the agent's
    terminal. [terminal] herdr = false turns it off."""
    tp, term = os.environ.get("TERM_PROGRAM", "").lower(), os.environ.get("TERM", "")
    nested = (tp in ("herdr", "tmux") or term.startswith(("tmux", "screen"))
              or any(os.environ.get(k) for k in ("HERDR_PANE_ID", "TMUX", "STY", "ZELLIJ")))
    return setting("terminal", "herdr")[0] and bool(os.environ.get("HC_TERMINAL_ID")) and not nested


STATUS_APP = {"app": "apod-broker"}
STATUS_CLEAR = b"\x1b]7501;state=clear\x1b\\"


def status_seq(pending, needs=(), named=None):
    """The TUI's own status. While requests wait: blocked on your permission, its message the one a
    and d decide (NAMED, its id; else the first). Else, while something needs you (a request GitHub
    refused for a reason only you can fix): error, with the newest; not blocked, there's nothing to
    allow or deny. Else none. Not idle: the app takes blocked to idle, unseen, as done, and would
    alert for it."""
    if not pending and not needs:
        return STATUS_CLEAR
    n = len(pending or needs)
    more = f" (+{n - 1} more)" if n > 1 else ""
    if pending:
        e = next((e for e in pending if e["id"] == named), pending[0])
        state, kind, msg = "blocked", "permission", f"asks: {e['request']}"
    else:
        e = max(needs, key=lambda e: e["ts"])
        up = e.get("upstream") or {}
        state, kind, msg = "error", None, f"is blocked by {up.get('by')}: {up.get('cause') or e['request']}"
    msg = f"{e.get('name') or e['identity']} {msg}{more}"
    return herdr.status_report(STATUS_APP, state, kind=kind, msg=herdr._text(msg)[:200])


def write_terminal(seq):
    try:
        os.write(1, seq)
    except OSError:
        pass


def main():
    import curses
    style, status = notify_style(), shows_status()
    wrong = dict.fromkeys(setting(*s)[1] for s in (("broker", "tui_notify"), ("terminal", "herdr")))
    # How long curses waits for the rest of an arrow key after its Esc, in ms: a slow connection's isn't
    # an Esc, which denies. (Its default, a second, makes Esc itself slow.)
    os.environ.setdefault("ESCDELAY", "500")
    try:
        curses.wrapper(run, style, status, "; ".join(w for w in wrong if w))
    finally:
        # Quitting hands desktop notifications and "needs you" back to the broker at once, not
        # after TUI_FRESH, and clears the TUI's status in its terminal.
        body = {}
        if desktop_notifies(style):
            body["tui_notifies"] = False
        if status:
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


WORKED = {None, 0, *range(200, 255), *range(300, 400)}  # a request's exit: a command's, or (gh-api) an HTTP status


def by_scope(e):
    """Whether the scope let a request through and, as far as the broker knows, it worked."""
    return e["decision"] == "allowed" and not e.get("upstream") and e.get("exit") in WORKED


def tui_decided(events, waiting, history, sel):
    """The decided requests to list, of EVENTS, the newest first, and their heading. Those the scope
    allowed are only counted, and while something is WAITING only the last three show; with HISTORY, all
    of them. The selected one (SEL, its key) stays."""
    decided = [e for e in reversed(events) if e["decision"] != "pending"]
    if history:
        return decided, "Decisions · all shown (h)"
    asked = [e for e in decided if not by_scope(e)]
    shown = [e for n, e in enumerate(asked) if n < 3 or not waiting or ("ev", e["id"]) == sel]
    scope, older = len(decided) - len(asked), len(asked) - len(shown)
    hidden = [f"{older} older"] * bool(older) + [f"{scope} {'by' if older else 'allowed by'} scope"] * bool(scope)
    return shown, "Decisions" + (f" · {', '.join(hidden)} hidden (h)" if hidden else "")


def cut(text, width):
    """TEXT in WIDTH columns at most, with a … if some of it is missing."""
    return text if len(text) <= width else text[:max(0, width - 1)] + "…"


def tui_title(st, marked, width):
    """The top line: how many sessions, requests that wait... In a narrow terminal the sessions come last:
    what waits has to show."""
    parts = [f"{len(st['sessions'])} session(s)", f"{len(st['pending'])} waiting"] + \
        ([f"{len(st['needs'])} blocked"] if st.get("needs") else []) + \
        ([f"{len(st['windows'])} privileged window(s)"] if st.get("windows") else []) + \
        ([f"{len(marked)} marked"] if marked else []) + [f"requests wait {st['ask_timeout']}s"]
    if width < NARROW:
        parts.append(parts.pop(0))
    return " apod broker " + "".join(f"· {p} " for p in parts)


def session_matches(s, query):
    """Whether a session's name (its identity if it has none, as its requests show) has every word of QUERY,
    in any letter case."""
    name = (s.get("name") or s["identity"]).casefold()
    return all(word in name for word in query.casefold().split())


def tui_sections(view, st, marked=(), history=False, sel=None, width=NARROW, query="", typing=False):
    """A view's sections, each scrolled on its own under a heading that stays: [(heading, rows)];
    a row is (key, text, style, item), key None if it can't be selected. A waiting request in
    MARKED (ids) shows a *. HISTORY and SEL: see tui_decided. In a narrow terminal (WIDTH) a request's
    row leaves out what its details say too, for its text to show. QUERY: only the sessions it matches
    (session_matches), under a heading that says so, with a cursor while you're TYPING it."""
    rows = []
    if st is None:
        return [(None, rows)]
    names = {x["id"]: x.get("name") for x in st["sessions"]}
    who = lambda e: (names.get(e["session"]) or e.get("name") or e.get("identity") or e.get("profile") or "")[:24]
    narrow, short = width < NARROW, max(6, (width - 32) // 2)  # a narrow terminal's columns for who asks
    if view == "requests":
        needs = st.get("needs") or []
        ids = {e["id"] for e in needs}
        blocked = [(("need", e["id"]), (f" {e['id']:>3} {cut('BLOCKED by ' + e['upstream']['by'], 17):<17} " if narrow else
                                        f" {e['id']:>5}  {who(e):<24} {'BLOCKED by ' + e['upstream']['by']:<20} ")
                    + e["request"], "bad", dict(e, needs=True)) for e in needs]
        pend, recent = st["pending"], []
        for e in pend:
            left = max(0, int(e["ts"] + st["ask_timeout"] - now()))
            mark = "*" if e["id"] in marked else " "
            rows.append((("ev", e["id"]), (f"{mark}{e['id']:>3} {left:>3}s {cut(who(e), short):<{short}} " if narrow else
                                           f"{mark}{e['id']:>5} {left:>3}s  {who(e):<24} ") + e["request"], "pending", e))
        if not pend:
            rows.append((None, "       nothing waiting", "dim", None))
        decided, head = tui_decided(st["events"], pend, history, sel)
        for e in decided:
            label, style = tui_status(e)
            recent.append((("ev", e["id"]), (f" {e['id']:>3} {cut(label, 14):<14} " if narrow else
                                             f" {e['id']:>5} {fmt_time(e['ts'])[6:]}  {who(e):<24} {label:<17} ")
                           + e["request"], style, dict(e, needs=True) if e["id"] in ids else e))
        return ([(f"Needs you ({len(needs)})", blocked)] if needs else []) + \
            [(f"Waiting for approval ({len(pend)})", rows), (head, recent)]
    elif view == "sessions":
        sessions = [s for s in st["sessions"] if session_matches(s, query)]
        for s in sessions:
            login = ", ".join((s.get("accounts") or {}).values())
            rows.append((("s", s["id"]), (f"{s['name']}  ·  " if s.get("name") else "") + f"{s['identity']}" + (f"  ·  {s['role']}" if s.get("role") else "") + (f" as {login}" if login else "")
                         + f"  ·  {s['project']}  ·  {s['id']}", "head", s))
            lv = s.get("levels") or {}
            entries = [(k, fmt_scope(k, v) + (f"  {lv[k][v]}" if v in lv.get(k, {}) else ""), v)
                       for k, vs in s["scope"].items() for v in vs] + \
                [("granted", v, v) for v in s["grants"]["actions"] + s["grants"]["unscoped"]]
            for kind, label, value in entries:
                rows.append((("e", s["id"], kind, value), f"    {'granted' if kind == 'granted' else 'scope':<8} {label}",
                             "grant" if kind == "granted" else "", {"session": s["id"], "kind": kind, "value": value}))
            for w in st.get("windows") or []:
                if w["session"] == s["id"]:
                    rows.append((("w", w["id"]), f"    {'window':<8} {fmt_window(w)}", "pending", dict(w, window=True)))
            if not entries:
                rows.append((None, "    no scope", "dim", None))
            rows.append((None, "", "dim", None))
        if not st["sessions"]:
            rows.append((None, "No sessions (pods that use the broker show up here).", "dim", None))
        elif not sessions:
            rows.append((None, "No session has a name like that.", "dim", None))
        if query or typing:
            room = max(8, width - 45)  # a long one shows its end, where you type
            text = query if len(query) <= room else "…" + query[1 - room:]
            return [(f"Filter: {text}{'_' if typing else ''} · {len(sessions)} of {len(st['sessions'])} sessions"
                     + ("" if typing else " · Esc shows all"), rows)]
    else:
        for p, saved in st["grants"].items():
            for what in ("scope", "allow"):
                for a in saved.get(what, []):
                    rows.append((("g", p, a), f"{p:<14} {what:<6} {a}", "", {"identity": p, "entry": a}))
        if not rows:
            rows.append((None, "Nothing approved for an identity (\"for identity\" adds it here, for its later launches).",
                         "dim", None))
    return [(None, rows)]


def tui_style(decision):
    if decision == "approved at launch":
        return "grant"
    if decision.startswith(("allowed", "approved")):
        return "ok"
    if decision == "pending":
        return "pending"
    if decision in ("started", "ended"):  # a window's (elevate.py)
        return "grant"
    return "bad"


def tui_status(e):
    """A request's status column and style: its decision, unless it went ahead and then failed
    (GitHub refused it, gh failed...)."""
    up = e.get("upstream")
    if up:
        return (f"{up['by']} refused" if up.get("cause") else f"{up['by']} failed")[:17], "bad"
    return e["decision"], tui_style(e["decision"])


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
    return [line for f in fields for line in f][:height]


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
             (f"{name} · " if name else "") + f"{e['identity']}" + (f" · role {e['role']}" if e.get("role") else "") + (f" as {', '.join(e['accounts'].values())}" if e.get("accounts") else "") + f" · {e['project']}",
             f"actions: {', '.join(e['actions']) or '-'}",
             f"targets: {', '.join(fmt_target(tuple(t)) for t in e['targets']) or '-'}"]
    el = e.get("elevate") or {}
    if "command" in el:
        lines[2:4] = [f"PRIVILEGED, one command: as {el['user']} on {el['host']}, for {elevate.fmt_secs(el['timeout'])} "
                      f"at most (it can't be limited in what it does)", f"command: {el['command']}"]
    elif "host" in el:
        lines[2:4] = [f"PRIVILEGED, any command: as {el['user']} on {el['host']}, for {elevate.fmt_secs(el['seconds'])} "
                      f"from when you approve (at most {elevate.fmt_secs(el['max'])})"]
    if "host" in el and el["kind"] != "login":
        lines.append(f"the agent says: {el.get('why') or '(no reason given)'}")
    if e.get("reason"):
        lines.append(f"why: {e['reason']}")
    if e["decision"] == "pending":
        left = max(0, int(e["ts"] + st["ask_timeout"] - now()))
        lines.append(f"waiting, {left}s left")
    else:
        d = e["decision"] + (f", exit {e['exit']}" if e.get("exit") not in (None, 0) else "")
        if d.startswith(("rejected", "timed out", "denied by")) and (e["missing"] or e["out"] or e.get("raise")):
            d += " · granting it lets the agent retry"
        up = e.get("upstream")
        if not up:
            lines.append(d)
            return lines
        d = d.replace("allowed", "allowed by the scope", 1)
        if up.get("pod_can_fix") is False:
            lines.append(f"{d} · BLOCKED: {up['by']} refused it")
        elif up.get("cause"):
            lines.append(f"{d} · {up['by']} refused it")
        else:
            lines.append(f"{d} · then it failed ({up['by']})")
        if up.get("cause"):
            lines.append(f"cause: {up['cause']}")
        if up.get("fix"):
            where = {"host": "on the host", "github": "on GitHub", "pod": "in the pod"}.get(up.get("where"), "")
            lines.append(f"fix{' (' + where + ')' if where else ''}: {up['fix']}")
        if up.get("then"):
            lines.append(f"then: {up['then']}")
        if up.get("cause"):
            lines.append("the agent was told: " + ("it can't fix this from the pod" if up.get("pod_can_fix") is False
                                                  else "the cause" + (" and the fix" if up.get("fix") else "")))
        if up.get("detail"):
            lines.append(f"{up['by']} said: " + " | ".join(up["detail"].splitlines()))
    return lines


def can_grant(e):
    return e["decision"].startswith(("rejected", "timed out", "denied by")) and bool(e["missing"] or e["out"] or e.get("raise"))


def tui_decisions(item, marked=()):
    """The buttons that decide the selected request while it waits, or the MARKED ones (their events),
    whichever row is selected: [(key, label)], and which one Enter presses until you move the
    highlight: Deny for a privileged request."""
    if marked:
        n, identities = len(marked), sorted({e.get("identity") or e.get("profile") or "" for e in marked})
        return [("a", f"Allow {n} once"), ("s", f"{n} for session"),
                ("p", f"{n} for identity {identities[0]}" if len(identities) == 1 else f"{n} for their identities"),
                ("d", f"Deny {n}")], "a"
    if not item or item["decision"] != "pending":
        return [], None
    if item.get("elevate"):
        return ([("a", "This command only")] if item["elevate"]["kind"] == "run" else []) + \
            [("w", f"Any, for {elevate.fmt_secs(item['elevate']['seconds'])}…"), ("d", "Deny")], "d"
    return [("a", "Allow once"), ("s", "For session"), ("p", f"For identity {item['identity']}"), ("d", "Deny")], "a"


def tui_buttons(view, item, mouse=True, marked=()):
    """The footer's buttons for a view and its selected row: [(key, label)]; each is clickable and
    does what pressing its key does. First what decides (tui_decisions)."""
    b = []
    if view == "requests" and marked:
        b, _ = tui_decisions(item, marked)
        if item and item["decision"] == "pending":
            b.append((" ", "Unmark" if item["id"] in {e["id"] for e in marked} else "Mark"))
        b.append(("*", "None"))
        if item:
            b.append(("y", "Copy"))
    elif view == "requests" and item:
        b, _ = tui_decisions(item)
        if b and not item.get("elevate"):
            b += [(" ", "Mark"), ("*", "All")]
        elif can_grant(item):
            b = [("s", "Grant for session"), ("p", f"Grant for identity {item['identity']}")]
        if (item.get("upstream") or {}).get("fix"):
            b.append(("c", "Copy fix"))
        if item.get("needs"):
            b.append(("x", "Dismiss"))
        b.append(("y", "Copy"))
    elif view == "sessions" and item and item.get("window"):
        b = [("x", "Revoke"), ("a", "Add scope")]
    elif view == "sessions" and item:
        b = [("a", "Add scope")]
        if "value" in item:
            b += ([("e", "Change")] if item["kind"] != "granted" else []) + [("x", "Remove")]
    elif view == "grants" and item:
        b = [("x", "Remove")]
    if view == "sessions":
        b.append(("/", "Filter"))
    return b + [("m", "Select text" if mouse else "Mouse on"), ("\t", "Next view"), ("q", "Quit")]


PROMPT_BUTTONS = [("\n", "Save"), ("\x1b", "Cancel")]  # the footer's while you write a scope entry
TOO_SMALL = "it doesn't fit: make this terminal larger to see all of it before you allow it"
EDIT_BUTTONS = [("\n", "Approve"), ("\x1b", "Go back")]  # and while you write a window's time
FILTER_BUTTONS = [("\n", "Done"), ("\x1b", "Show all")]  # and while you write the sessions' filter
FOOTER_FIRST = "\n\x1bawspdqexc/ *y\tm"  # which footer buttons stay when not all fit, the first first


def button_text(key, label, chosen, width):
    """A footer button, in WIDTH at most; the highlighted one (CHOSEN) is in brackets, which show without
    colours too."""
    text = cut({"\t": "Tab", " ": "Space", "\n": "Enter", "\x1b": "Esc"}.get(key, key) + " " + label, width - 2)
    return f"[{text}]" if chosen else f" {text} "


def footer_rows(buttons, width):
    """The footer's buttons, [(key, text)], on as many rows of WIDTH as they take (with a space after each)."""
    rows, room = [], 0
    for b in buttons:
        if not rows or len(b[1]) + 1 > room:
            rows.append([])
            room = width
        rows[-1].append(b)
        room -= len(b[1]) + 1
    return rows


def footer_fit(buttons, width, rows=1):
    """The footer's rows, ROWS at most: the buttons that fit in them, the decisions first, then Quit,
    then the rest; in their order."""
    keep = []
    for n in sorted(range(len(buttons)), key=lambda n: FOOTER_FIRST.index(buttons[n][0])):
        fit = footer_rows([buttons[i] for i in sorted(keep + [n])], width)
        if len(fit) <= rows and all(sum(len(text) + 1 for _, text in row) <= width for row in fit):
            keep.append(n)
    return footer_rows([buttons[i] for i in sorted(keep)], width)


ROOMY = 20  # lines for the list and the details, from which on the footer's rows have a blank one between them


def tui_layout(height, width, buttons, need, whole, privileged=False):
    """How a terminal's lines are shared: (the footer's rows, how far apart they are, the list's lines, the
    detail pane's). The list NEEDs so many to show whole, the details WHOLE. Three lines are the title's,
    the tabs' and the message's, one is blank above the footer: a row at NARROW columns and more, else as
    many as the buttons take, while 7 lines are left for the rest (two for the decisions, in any case).
    The details get at most half the room, more if the list doesn't need it, so the list always shows. A
    PRIVILEGED request's get more, and the footer's rows if it takes them: what's approved has to show
    whole."""
    most = 1 if width >= NARROW or height < 7 else max(2, height - 11)
    for rows, gap in ((most, 2), (most, 1), (min(2, most), 1)):
        footer = footer_fit(buttons, width - 2, rows)
        body = height - 5 - (len(footer) - 1) * gap
        room = min(max(6, body - 4 if privileged else body // 2, body - 1 - need), body - 2)
        if (gap == 1 or body >= ROOMY) and (room >= whole or not privileged):
            break
    shown = min(whole, room) if room >= 3 else 0
    return footer, gap, max(1, body - (shown + 1 if shown else 0)), shown


def section_heights(sections, height):
    """How many rows of each section show in HEIGHT lines, besides their headings and the blank
    line between sections. Of two (waiting, recent), the first gets the room it needs up to half,
    more if the second needs less; the first a line at least (for "nothing waiting"). Of three
    ("Needs you" above them), it gets the room it needs up to a third, and they share the rest."""
    room = height - sum(1 for head, _ in sections if head) - (len(sections) - 1)
    if len(sections) == 1:
        return [max(1, room)]
    if len(sections) == 3:
        first = max(1, min(len(sections[0][1]), room // 3))
        return [first] + section_heights(sections[1:], height - first - 2)  # its heading, the blank line
    first = max(1, min(len(sections[0][1]), max(room // 2, room - len(sections[1][1]))))
    return [first, max(0, room - first)]


def tui_lines(sections, sel, tops, height):
    """The list's HEIGHT lines at most, (key, text, style): each section's heading and the part of
    it that shows, scrolled so the selected row (SEL) does. TOPS: each section's first row shown,
    by its heading's name (or its index), updated. Too short for all sections, a heading and a row each: without
    the last ones the selected row isn't in; for its heading and a row: no heading."""
    shown = list(enumerate(sections))
    while len(shown) > 1 and height < 3 * len(shown) - 1:
        other = [x for x in shown if not any(r[0] is not None and r[0] == sel for r in x[1][1])]
        shown.remove(other[-1])
    if height < 2:
        shown = [(n, (None, rows)) for n, (_, rows) in shown]
    lines = []
    for (n, (head, rows)), size in zip(shown, section_heights([x for _, x in shown], height)):
        if lines:
            lines.append((None, "", "dim"))
        i = next((i for i, r in enumerate(rows) if r[0] is not None and r[0] == sel), None)
        k = re.split(r" \(| · ", head)[0] if head else n  # "Needs you" coming and going moves the others
        top = tops[k] = scroll(len(rows), i, tops.get(k, 0), size)
        if head:
            more = f"  · {top + 1}–{top + size} of {len(rows)}" if len(rows) > size else ""
            lines.append((None, head + more, "head"))
        lines += [r[:3] for r in rows[top:top + size]]
    return lines[:height]


def scroll(n, idx, top, height):
    """The first of N rows to show, from TOP, so row IDX (None: no row in particular) shows in
    HEIGHT."""
    if idx is not None and idx < top:
        top = idx
    elif idx is not None and idx >= top + height:
        top = idx - height + 1
    return max(0, min(top, n - height))


def next_waiting(waiting, current, decided):
    """The request to select once DECIDED (ids) are decided: CURRENT if it is still waiting, else of
    WAITING (ids, in the list's order) the first after it that is, else the nearest before it;
    None if none is left, or CURRENT wasn't waiting (a recent request, granted: it stays)."""
    if current not in waiting:
        return None
    if current not in decided:
        return current
    i = waiting.index(current)
    left = [x for x in waiting[i + 1:] if x not in decided] + [x for x in reversed(waiting[:i]) if x not in decided]
    return left[0] if left else None


SETTLE = 0.5  # how long, in seconds, what Enter and Esc decide has to be on the screen before they do


class Cursor:
    """Where you are in a view: the selected ROW's key; BROWSING: you moved it off the waiting requests
    yourself; the ids that WAIT and that GitHub REFUSED at the last poll, in the list's order (None
    before the first). And what Enter does there: the SUBJECT it decides (ids; None: nothing), the
    highlighted button's key (CHOICE), and SINCE when they're on the screen (None: not drawn yet)."""

    def __init__(self):
        self.row, self.browsing, self.waiting, self.refused = None, False, None, None
        self.subject = self.choice = self.since = None

    def on_waiting(self):
        return bool(self.row) and self.row[0] == "ev" and self.row[1] in (self.waiting or [])

    def move(self, row):
        """You selected ROW (None: the view's first)."""
        self.row = row
        self.browsing = row is not None and not self.on_waiting()

    def poll(self, waiting, refused, follow):
        """What waits and what's refused now; the ids of each that are new. FOLLOW (the requests view
        is open): a waiting request keeps the selection. Otherwise it goes to the next one that
        waits, or, if you're browsing, only to a new one; to a refused one while none waits."""
        new = [i for i in waiting if i not in self.waiting] if self.waiting is not None else []
        new_refused = [i for i in refused if i not in self.refused] if self.refused is not None else []
        before, self.waiting, self.refused = self.waiting or [], waiting, refused
        if follow and not self.on_waiting():
            if waiting and self.browsing and new:
                self.move(("ev", min(new)))
            elif waiting and not self.browsing:
                gone = set(before) - set(waiting)
                self.move(("ev", next_waiting(before, self.row[1] if self.row else None, gone) or waiting[0]))
            elif not waiting and new_refused:
                self.row, self.browsing = ("need", min(new_refused)), False
        return new, new_refused

    def settle(self, rows):
        """The selected row is one of ROWS (the view's keys): if it's gone, a waiting request, else the first."""
        if self.row not in rows:
            self.row = next((r for r in rows if r[0] == "ev" and r[1] in self.waiting), rows[0] if rows else None)
            self.browsing = False

    def decided(self, ids):
        """You decided IDS: on to the next one waiting, so you can work down the list; with none left,
        or after a grant on a recent request, the decided one stays selected, to show how it went."""
        nxt = next_waiting(self.waiting, self.row[1] if self.on_waiting() else None, ids)
        if nxt is not None:
            self.move(("ev", nxt))

    def named(self, marked=()):
        """The id of the request a and d decide first: a MARKED one, else the selected one if it
        waits, else the one selected next."""
        return next((i for i in self.waiting if i in marked),
                    self.row[1] if self.on_waiting() else next(iter(self.waiting), None))

    def look(self, subject, default):
        """What Enter and Esc decide now. Something else than before: its DEFAULT button, from when it's drawn."""
        if subject != self.subject:
            self.subject, self.choice, self.since = subject, default, None

    def turn(self, keys, step):
        """Move the highlight among the buttons KEYS."""
        self.choice = keys[max(0, min(len(keys) - 1, keys.index(self.choice) + step))]

    def drawn(self, at):
        if self.since is None:
            self.since = at

    def unsettled(self, at):
        """The seconds, at AT, until Enter and Esc decide: a key read before may have been for what was
        there before."""
        return max(0.0, self.since + SETTLE - at) if self.since is not None else SETTLE


def with_more(getch):
    """Whether the Esc just read is the start of Alt+a key or of a sequence curses doesn't know: takes the
    rest of it (GETCH gives -1 at its end), so it isn't read as keys. Esc again is still Esc."""
    return any([k != 27 for k in iter(getch, -1)])


def scope_prompt(st, item, change=False):
    """The prompt for a scope entry of the selected row's session: a new one, or (change) the
    selected entry, to edit. None if the session is gone."""
    sid = item.get("session") or item["id"]
    s = next((s for s in st["sessions"] if s["id"] == sid), None)
    if s is None:
        return None
    text, replace = "", None
    if change:
        kind, v = item["kind"], item["value"]
        lv = (s.get("levels") or {}).get(kind, {}).get(v) if kind in SCOPES and SCOPES[kind].leveled else None
        text, replace = fmt_scope(kind, v) + (f":{lv}" if lv else ""), [kind, v]
    return {"session": sid, "name": s.get("name") or s["identity"], "project": s["project"],
            "defaults": s.get("defaults") or {}, "replace": replace, "text": text, "pos": len(text), "error": ""}


def edit_text(text, pos, k):
    """TEXT and the cursor's place in it after key K (a curses key code, or a character that isn't
    ASCII, see read_char): the usual line editing. Ctrl+W deletes back to the last separator, so a
    level or a name at a time."""
    import curses
    if isinstance(k, str):
        return text[:pos] + k + text[pos:], pos + len(k)
    if k in (curses.KEY_LEFT, 2):
        return text, max(0, pos - 1)
    if k in (curses.KEY_RIGHT, 6):
        return text, min(len(text), pos + 1)
    if k in (curses.KEY_HOME, 1):
        return text, 0
    if k in (curses.KEY_END, 5):
        return text, len(text)
    if k in (curses.KEY_BACKSPACE, 8, 127):
        return text[:max(0, pos - 1)] + text[pos:], max(0, pos - 1)
    if k in (curses.KEY_DC, 4):
        return text[:pos] + text[pos + 1:], pos
    if k == 21:  # Ctrl+U
        return text[pos:], 0
    if k == 23:  # Ctrl+W
        keep = re.sub(r"[^:/ ]*[:/ ]*$", "", text[:pos]) if text[:pos][-1:] in (":", "/", " ") else \
            re.sub(r"[^:/ ]+$", "", text[:pos])
        return keep + text[pos:], len(keep)
    if 32 <= k < 127:
        return text[:pos] + chr(k) + text[pos:], pos + 1
    return text, pos


def read_char(k, getch):
    """Key K, or the character it starts: getch gives one that isn't ASCII (in a folder's name) as
    its UTF-8 bytes, one at a time."""
    more = 1 if 0xc2 <= k <= 0xdf else 2 if 0xe0 <= k <= 0xef else 3 if 0xf0 <= k <= 0xf4 else 0
    if not more:
        return k
    c = bytes(b for b in [k] + [getch() for _ in range(more)] if 0 <= b < 256).decode(errors="replace")
    return c if c.isprintable() else "\ufffd"


def scope_hint(text, defaults):
    """What to write next, or what the entry written so far means: the kinds, then the kind's values
    and levels, the level it would be at marked. DEFAULTS: the session's level per kind."""
    prefix = text.strip().partition(":")[0].lower()
    k = SCOPES.get(prefix)
    if ":" not in text or not k or not k.entry:
        kinds = [p for p, x in SCOPES.items() if x.entry]
        return "KIND:VALUE[:LEVEL], kinds: " + ", ".join([p for p in kinds if p.startswith(prefix)] or kinds)
    if not k.leveled:
        return f"{k.help or prefix + ':VALUE'} · no levels"
    try:
        _, v, lv = parse_scope(text)
    except Exception:  # noqa: BLE001 (half written: an extension's parse may fail on it any way it likes)
        v, lv = "", None
    lv = k.fixed.get(v) or lv or defaults.get(prefix) or k.default
    return "levels: " + ", ".join(f"[{x}]" if x == lv else x for x in k.levels) + f" · {k.help or prefix + ':VALUE'}"


def prompt_lines(prompt, width):
    """The prompt's lines, [(text, style)], and the cursor's (line, column). A long entry scrolls
    sideways to keep the cursor in view."""
    head = f"{'Change ' + fmt_scope(*prompt['replace']) + ' in' if prompt['replace'] else 'Add to the scope of'} " \
           f"{prompt['name']} · {prompt['project']} (until its pod exits)"
    room = max(1, width - 3)  # "> ", and the cursor after the last character
    left = max(0, prompt["pos"] - room + 1)
    last = (prompt["error"], "bad") if prompt["error"] else (scope_hint(prompt["text"], prompt["defaults"]), "dim")
    import textwrap
    more = textwrap.wrap(last[0], max(20, width - 2))[:3] or [""]
    return [(head, "head"), ("> " + prompt["text"][left:left + room], "")] + [(x, last[1]) for x in more], \
        (1, 2 + prompt["pos"] - left)


def run(scr, style, status, wrong=""):
    """The TUI: `style` how it notifies (notify_style), `status` whether its terminal shows "needs
    you" (shows_status), `wrong` what's wrong with its settings, shown while nothing else is said."""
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
    view, cur, msg, msg_t, st, err = "requests", Cursor(), "", 0, None, None
    tops = {}  # each section's first row shown, by its heading's name or its index in the view
    history = False  # list every decision (tui_decided)
    marked = set()  # waiting requests' ids, which a, s, p and d decide together
    edit = None  # [request id, text]: the time being typed for a window on a privileged target; keys go to it
    notify = None if style == "none" else style
    poll = {"tui_notifies": True} if desktop_notifies(notify) else {}
    if status:
        poll["tui_status"] = True
    shown = None  # the status last written to the terminal
    prompt = None  # the scope entry being written (scope_prompt): keys go to it
    query, typing = "", False  # the sessions view's filter (session_matches); typing: keys go to it
    press = curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED
    wheel_up = getattr(curses, "BUTTON4_PRESSED", 0)
    wheel_down = getattr(curses, "BUTTON5_PRESSED", 0)

    def put(y, x, text, attr=0):
        # The text is partly the pod's: curses fails on a NUL or half a character, and others move the cursor.
        text = "".join(c if c.isprintable() else " " for c in text)
        h, w = scr.getmaxyx()
        if 0 <= y < h and x < w:
            try:
                scr.addnstr(y, x, text, w - x - (1 if y == h - 1 else 0), attr)
            except curses.error:
                pass

    while True:
        asked = time.monotonic()  # a key read below may be this old: typed while the broker was asked
        try:
            st, err = client("/state", poll, timeout=5), None
        except (OSError, BrokerError, ValueError) as e:
            err = f"broker not reachable: {e}"
        pend_ids = {e["id"] for e in st["pending"]} if st else set()
        needs = (st.get("needs") or []) if st else []
        new, new_needs = cur.poll([e["id"] for e in st["pending"]] if st else [], [e["id"] for e in needs],
                                  view == "requests")
        if notify and new:
            curses.beep()
            e = next(e for e in st["pending"] if e["id"] == min(new))
            notify_terminal(notify, f"apod broker: {e.get('name') or e['identity']} asks", e["request"])
        # Its own notification even when a request starts waiting at the same time.
        if notify and new_needs:
            curses.beep()
            e = next(e for e in needs if e["id"] == min(new_needs))
            up = e["upstream"]
            notify_terminal(notify, f"apod broker: {e.get('name') or e['identity']} is blocked by {up['by']}",
                            up.get("cause") or e["request"])
        marked &= pend_ids
        # A privileged target's request is decided on its own, with its command in view.
        plain_ids = {e["id"] for e in st["pending"] if not e.get("elevate")} if st else set()
        editing = next((e for e in st["pending"] if e["id"] == edit[0]), None) if edit else None
        if status:
            # The broker gone: its requests are too, so no "needs you" for what was waiting.
            seq = status_seq(st["pending"] if st and not err else [], needs if not err else [], cur.named(marked))
            if seq != shown:
                write_terminal(seq)
                shown = seq
        h, w = scr.getmaxyx()
        sections = tui_sections(view, st, marked, history, cur.row, w, query, typing)
        keys = [r[0] for _, rows in sections for r in rows if r[0] is not None]
        cur.settle(keys)
        item = next((r[3] for _, rows in sections for r in rows if r[0] is not None and r[0] == cur.row), None)

        marked_evs = [e for e in st["pending"] if e["id"] in marked] if st else []
        decisions, default = tui_decisions(item, marked_evs) if view == "requests" and not edit else ([], None)
        cur.look(([e["id"] for e in marked_evs] or [item["id"]]) if decisions else None, default)

        hits = []  # (y, x0, x1, what): what's under the mouse
        scr.erase()
        put(0, 0, (tui_title(st, marked, w) if st else " apod broker ").ljust(w), curses.A_REVERSE)
        x = 1
        for i, v in enumerate(TUI_VIEWS):
            label = f" {i + 1} {v.capitalize()} "
            put(1, x, label, curses.A_REVERSE if v == view else curses.A_DIM)
            hits.append((1, x, x + len(label), ("view", v)))
            x += len(label) + 1
        if err:
            put(2, 1, err, styles["bad"])
        elif editing and w < NARROW:
            put(2, 1, f"any command for: {edit[1]}_ (at most {elevate.fmt_secs(editing['elevate']['max'])})", styles["pending"])
        elif editing:
            put(2, 1, f"any command on ssh:{editing['elevate']['target']} for: {edit[1]}_   "
                      f"(Enter approves, at most {elevate.fmt_secs(editing['elevate']['max'])}; Esc goes back)",
                styles["pending"])
        elif edit:  # the prompt stays, so what you're typing isn't keys for the next request
            put(2, 1, "that request is no longer waiting: Esc goes back", styles["bad"])
        elif msg and now() - msg_t < 6:
            put(2, 1, msg, styles["grant"])
        elif not mouse:  # for as long as it is: clicks do nothing, on the buttons either
            put(2, 1, "mouse off (select text): m turns it back on", styles["grant"])
        elif wrong:
            put(2, 1, wrong, styles["bad"])
        elif decisions:
            put(2, 1, f"Enter: {dict(decisions)[cur.choice]} · Esc: {dict(decisions)['d']} · ←/→ choose", curses.A_DIM)
        chosen = cur.choice if decisions else None
        buttons = [(key, button_text(key, label, key == chosen, w - 3)) for key, label in
                   (PROMPT_BUTTONS if prompt else EDIT_BUTTONS if edit else FILTER_BUTTONS if typing else
                    tui_buttons(view, item, mouse, marked_evs))]
        privileged = view == "requests" and item and item["decision"] == "pending" and item.get("elevate")
        detail, cursor = tui_detail(item, st, w) if view == "requests" and item else [], None
        if prompt:
            detail, cursor = prompt_lines(prompt, w - 2)
        need = sum(len(rows) + bool(head) for head, rows in sections) + len(sections) - 1
        footer, gap, list_h, room = tui_layout(h, w, buttons, need, len(detail), privileged)
        whole = not privileged or (room == len(detail) and w >= 22)  # tui_detail's lines are 20 wide at least
        if room < len(detail):
            detail = detail[:max(2, room)] if prompt else tui_detail(item, st, w, room)
        below = (len(footer) - 1) * gap + 1  # the footer's lines
        for i, (key, text, style) in enumerate(tui_lines(sections, cur.row, tops, list_h)):
            attr = styles.get(style, 0)
            if key is not None and key == cur.row:
                attr |= curses.A_REVERSE
                text = text.ljust(w - 2)
            put(3 + i, 1, text, attr)
            if key is not None:
                hits.append((3 + i, 0, w, ("row", key)))
            elif view == "requests" and "(h)" in text:
                hits.append((3 + i, 0, w, ("key", "h")))
        if detail:
            y = h - below - 1 - len(detail)
            put(y - 1, 0, "─" * w, curses.A_DIM)
            for i, line in enumerate(detail):
                if prompt:
                    put(y + i, 1, line[0], styles[line[1]])
                else:
                    put(y + i, 1, line, curses.A_BOLD if i == 0 else 0)
            if cursor:
                at = prompt["text"][prompt["pos"]:prompt["pos"] + 1] or " "
                put(y + cursor[0], 1 + cursor[1], at, curses.A_REVERSE)
        for y, row in zip(range(h - below, h, gap), footer):
            x = 1
            for key, text in row:
                put(y, x, text, curses.A_DIM | curses.A_REVERSE if key in (chr(9), "q") else
                    styles["button"] | (curses.A_BOLD if key == chosen else 0))
                hits.append((y, x, x + len(text), ("key", key)))
                x += len(text) + 1
        scr.refresh()
        cur.drawn(time.monotonic())

        left = cur.unsettled(time.monotonic()) if decisions else 0
        scr.timeout(int(left * 1000) + 1 if left else 1000)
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
                if what is None or ((prompt or edit) and what[0] != "key"):
                    continue
                if what[0] == "view":
                    view, tops, typing = what[1], {}, False
                    cur.move(None)
                    continue
                if what[0] == "row":
                    cur.move(what[1])
                    # Ctrl+click marks a waiting request, or unmarks it.
                    if bstate & getattr(curses, "BUTTON_CTRL", 0) and what[1][0] == "ev" and what[1][1] in plain_ids:
                        marked ^= {what[1][1]}
                    continue
                k = ord(what[1])
            else:
                continue
        enter, esc = k in (10, 13, curses.KEY_ENTER), False
        if k == 27:  # Alt+a key leaves a prompt as Esc does, but it doesn't deny
            scr.timeout(50)
            esc = not with_more(scr.getch)
        if prompt:
            # Everything typed or pasted meanwhile, without a poll and a redraw for each character.
            scr.timeout(0)
            while k not in (-1, 10, 13, 27, curses.KEY_ENTER, curses.KEY_MOUSE, curses.KEY_RESIZE):
                prompt["text"], prompt["pos"] = edit_text(prompt["text"], prompt["pos"], read_char(k, scr.getch))
                prompt["error"] = ""
                k = scr.getch()
            scr.timeout(1000)
            if k in (10, 13, 27, curses.KEY_ENTER):
                # The rest of a paste of several lines, or of Alt+a key (Esc, then the key): not keys
                # for the list (x removes, q quits).
                curses.flushinp()
            if k == 27:
                prompt = None
            elif k in (10, 13, curses.KEY_ENTER) and prompt["text"].strip():
                try:
                    r = client("/scope/set", {"session": prompt["session"], "entry": prompt["text"],
                                              "replace": prompt["replace"]})
                    cur.move(("e", prompt["session"], r["kind"], r["value"]))
                    msg, msg_t = f"{r['entry']} is in the scope of {prompt['name']}", now()
                    prompt = None
                except (OSError, BrokerError, ValueError) as e:  # what you wrote stays, to correct it
                    prompt["error"] = str(e)
                    if prompt["error"].startswith("unknown admin call"):
                        prompt["error"] = "the running broker is from an older apod: run apod broker restart"
            continue
        if typing:
            if enter or esc:
                curses.flushinp()  # the rest of a paste: not keys for the list
                query, typing = query if enter else "", False
                continue
            # Everything typed or pasted meanwhile at once, as above. What moves in the list, or to
            # another view, still does.
            scr.timeout(0)
            typed = False
            while k not in (-1, 9, 10, 13, 27, curses.KEY_ENTER, curses.KEY_MOUSE, curses.KEY_RESIZE, curses.KEY_BTAB,
                            curses.KEY_DOWN, curses.KEY_UP, curses.KEY_NPAGE, curses.KEY_PPAGE, curses.KEY_HOME,
                            curses.KEY_END):
                query, typed = edit_text(query, len(query), read_char(k, scr.getch))[0], True
                k = scr.getch()
            if typed and k != -1:
                curses.ungetch(k)  # for the list as the filter leaves it
                continue
            if k in (-1, 27):
                continue
            if k in (9, curses.KEY_BTAB):
                curses.flushinp()  # the rest of a paste: not keys for the other view
                typing = False
        ch = chr(k) if 0 < k < 256 else ""
        try:
            if edit:
                if enter or k == 27:
                    curses.flushinp()  # the rest of a paste: not keys for the list
                    (i, text), edit = edit, None
                    if enter and editing:  # it showed whole when w opened this, and it can't change
                        ev = client("/decide", {"id": i, "how": "window", "time": text})
                        msg, msg_t = f"allowed for {text}: {ev['request']}", now()
                        cur.decided({i})
                elif k in (curses.KEY_BACKSPACE, 127, 8):
                    edit[1] = edit[1][:-1]
                elif ch.isalnum() and len(edit[1]) < 12:
                    edit[1] += ch
                continue
            if decisions and (enter or esc):
                if cur.unsettled(asked):
                    msg, msg_t = "not decided: that was only just selected. Look, then press it again", now()
                    continue
                ch = cur.choice if enter else "d"
            elif esc and view == "sessions" and query:
                query = ""
            elif esc:
                msg, msg_t = "Esc denies the selected request while it waits; q quits", now()
            if ch == "q":
                return
            if ch == "\t" or k == curses.KEY_BTAB:
                view, tops = TUI_VIEWS[(TUI_VIEWS.index(view) + (1 if ch == "\t" else -1)) % len(TUI_VIEWS)], {}
                cur.move(None)
            elif ch in ("1", "2", "3"):
                view, tops = TUI_VIEWS[int(ch) - 1], {}
                cur.move(None)
            elif k in (curses.KEY_DOWN, ord("j"), curses.KEY_UP, ord("k"), curses.KEY_NPAGE, curses.KEY_PPAGE,
                       curses.KEY_HOME, curses.KEY_END, ord("g"), ord("G")) and keys:
                i = keys.index(cur.row)
                step = {curses.KEY_DOWN: 1, ord("j"): 1, curses.KEY_UP: -1, ord("k"): -1,
                        curses.KEY_NPAGE: list_h, curses.KEY_PPAGE: -list_h}.get(k)
                i = 0 if k in (curses.KEY_HOME, ord("g")) else len(keys) - 1 if k in (curses.KEY_END, ord("G")) else i + step
                cur.move(keys[max(0, min(len(keys) - 1, i))])
            elif k in (curses.KEY_LEFT, curses.KEY_RIGHT) and decisions:
                cur.turn([key for key, _ in decisions], 1 if k == curses.KEY_RIGHT else -1)
            elif ch == "m":
                # Mouse off: the terminal's own selection works again (so does Shift+drag, in most
                # terminals, with the mouse on).
                mouse = not mouse
                curses.mousemask(curses.ALL_MOUSE_EVENTS if mouse else 0)
                msg, msg_t = "mouse on" if mouse else "", now()
            elif view == "requests" and ch == "h":
                history = not history
            elif view == "requests" and item and ch == "c" and (item.get("upstream") or {}).get("fix"):
                os.write(1, copy_seq(item["upstream"]["fix"]).encode())
                msg, msg_t = "copied the fix to the clipboard (if the terminal allows OSC 52)", now()
            elif view == "requests" and item and ch == "x" and item.get("needs"):
                client("/dismiss", {"id": item["id"]})
                msg, msg_t = f"dismissed #{item['id']}", now()
            elif view == "requests" and item and ch == "y":
                os.write(1, copy_seq("\n".join(tui_detail_lines(item, st)) + "\n").encode())
                msg, msg_t = f"copied #{item['id']} to the clipboard (if the terminal allows OSC 52)", now()
            elif view == "requests" and ch == " " and item and item["id"] in plain_ids:
                marked ^= {item["id"]}
                nxt = keys[min(keys.index(cur.row) + 1, len(keys) - 1)]
                if nxt[1] in pend_ids:  # down to the next one waiting, to mark several in a row
                    cur.move(nxt)
            elif view == "requests" and ch == "*" and plain_ids:
                marked = set() if marked else set(plain_ids)
            elif privileged and not marked and ch and ch in "aw" and not whole:
                msg, msg_t = TOO_SMALL, now()
            elif privileged and not marked and ch == "w":
                edit = [item["id"], elevate.fmt_secs(item["elevate"]["seconds"])]
            elif view == "requests" and ch and ch in "aspd" and (marked or item):
                how = {"a": "once", "s": "session", "p": "identity", "d": "deny"}[ch]
                ids = [i for i in cur.waiting if i in marked] if marked else [item["id"]]
                done, errors = [], []
                for i in ids:
                    try:
                        done.append(client("/decide", {"id": i, "how": how}))
                    except BrokerError as e:  # it timed out, or someone decided it, meanwhile
                        errors.append(f"#{i}: {e}")
                    except (OSError, ValueError) as e:  # the broker gone: the rest would fail too
                        errors.append(f"#{i}: {e}; stopped there")
                        break
                verb = "denied" if how == "deny" else "allowed " + how
                if len(ids) == 1:
                    msg = f"{verb}: {done[0]['request']}" if done else errors[0].split(": ", 1)[1]
                else:
                    msg = f"{verb}: {len(done)} of {len(ids)} requests" + (f"; {'; '.join(errors)}" if errors else "")
                msg_t = now()
                decided = {e["id"] for e in done}
                marked -= decided
                cur.decided(decided)
            elif view == "sessions" and ch == "/":
                typing = True
            elif view == "sessions" and item and ch == "x" and item.get("window"):
                client("/windows/revoke", {"id": item["id"]})
                msg, msg_t = f"revoked ssh:{item['target']}: its connections are closed", now()
            elif view == "sessions" and item and (ch == "a" or ch == "e" and item.get("kind", "granted") != "granted"):
                prompt = scope_prompt(st, item, change=ch == "e")
            elif view == "sessions" and item and ch == "x" and "value" in item:
                client("/scope/remove", item)
                msg, msg_t = f"removed {item['value']} from session {item['session']}", now()
            elif view == "grants" and item and ch == "x":
                client("/grants/remove", item)
                msg, msg_t = f"removed {item['entry']} from identity {item['identity']}", now()
        except (OSError, BrokerError, ValueError) as e:
            msg, msg_t = str(e), now()
