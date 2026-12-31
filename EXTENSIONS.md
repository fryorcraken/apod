# Writing a broker extension

The broker's core (`broker/`) handles sessions, scope and levels, approvals and the log. Everything a
pod can do through it (`gh`, git to GitHub and Radicle, commit signing, ssh, notifications) is an
**extension**: one Python file on the host. This guide builds one, explains what each part does
(comparing with `gh`, which works the same way), then has the details. For using the shipped
extensions, see the [guides](docs/guides.md#the-broker).

- [Tutorial: restart a host service](#tutorial-restart-a-host-service)
- [What just happened](#what-just-happened)
- [How the broker decides](#how-the-broker-decides)
- [Where extensions live](#where-extensions-live)
- [Testing](#testing)
- [Reference](#reference)
- [Security rules](#security-rules)
- [Debugging](#debugging)

## Tutorial: restart a host service

The goal: an agent working on a web app can check on, or restart, the app's dev server, which
runs on the host as a systemd user service. In the pod, the agent uses `systemctl` as it always
would:

```sh
systemctl --user status web     # runs systemctl --user status web.service on the host
systemctl --user restart web
```

You decide which units a pod may touch (`web`, not your others) and, unit by unit, what it may
do to them: check on it, or restart it too. Three pieces:

1. **The extension**, on the host: it reads the pod's `systemctl` command line, decides, and runs
   the host's `systemctl`.
2. **A client** in the pod, named `systemctl` like the command it stands for: it hands its
   arguments to the broker and prints the answer. The agent needs nothing new to learn, only
   what's different (user services only, four commands).
3. **Settings:** which units an identity's pods may touch, and at which level (its `identity.toml`).

### 1. The extension

```python
# ~/.config/apod/extensions/systemctl.py
"""systemctl: pods run the host's systemctl --user, for a few commands on the units in scope.
Actions: systemctl:status, systemctl:start, systemctl:stop, systemctl:restart. Targets:
unit:NAME.service."""
import json
import re
import subprocess
from pathlib import Path

from api import BrokerError, Provider, Request, check, outcome, provider, read_body, rejected_msg, scope_kind, send_text

CLIENT = Path(__file__).resolve().with_name("systemctl")  # the pod's client, next to this file
UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._-]{0,99}")
COMMANDS = {"status": ["status", "--no-pager"], "start": ["start"], "stop": ["stop"], "restart": ["restart"]}
FLAGS = {"--user", "--no-pager"}  # accepted, and implied: it's always the user's services


def unit_name(v):
    """web -> web.service; patterns in scope entries (dev-*) stay as written."""
    v = v.strip()
    return v if v.endswith(".service") or "*" in v else v + ".service"


def parse(argv):
    """The part of systemctl's command line this extension handles: [--user] COMMAND UNIT..."""
    if not isinstance(argv, list) or len(argv) > 32 or not all(isinstance(a, str) for a in argv):
        raise ValueError("expected a command line")
    flags = [a for a in argv if a.startswith("-")]
    words = [a for a in argv if not a.startswith("-")]
    for f in flags:
        if f not in FLAGS:
            raise ValueError(f"{f} isn't available through the apod broker")
    if not words or words[0] not in COMMANDS:
        raise ValueError(f"only {', '.join(COMMANDS)} are available through the apod broker")
    if len(words) < 2 or not all(UNIT.fullmatch(u) for u in words[1:]):
        raise ValueError(f"name the units to {words[0]}")
    return words[0], [unit_name(u) for u in words[1:]]


def handle(h, sess, method):
    # 1. What the pod sent: small, the shape we expect, words we'd pass to systemctl.
    try:
        command, units = parse(json.loads(read_body(h, limit=4096)).get("argv"))
    except BrokerError as e:
        return send_text(h, str(e), 400)
    except (ValueError, AttributeError) as e:
        return send_text(h, f"systemctl: {e}", 400)
    # 2. What it does, and what it touches.
    req = Request("systemctl", f"systemctl --user {command} {' '.join(units)}")
    req.actions = [f"systemctl:{command}"]
    req.targets = [("unit", u) for u in units]
    # 3. Allowed, approved, or refused.
    ok, ev = check(sess, req)
    if not ok:
        return send_text(h, rejected_msg(req, ev))
    # 4. Act: a fixed command, no shell, and "--" before the pod's words.
    try:
        r = subprocess.run(["systemctl", "--user", *COMMANDS[command], "--", *units], capture_output=True,
                           text=True, timeout=60, stdin=subprocess.DEVNULL)
        code, output = r.returncode, r.stdout + r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        code, output = 1, str(e)
    ev["exit"] = code  # the TUI shows it
    # 5. How it went: a failure shows in the TUI as systemctl's, with what it said.
    outcome(sess, ev, None if code == 0 else {"by": "systemctl", "detail": output})
    return h.send_json({"exit": code, "output": output[-4000:]})


class Systemctl(Provider):
    name = "systemctl"   # [systemctl] in identity.toml, systemctl:... actions
    description = "systemctl --user on the host, for the units in scope"   # apod broker extensions
    routes = [("POST", "/systemctl", handle)]

    def configure(self, sess, cfg, reg, out):
        if not cfg.get("enabled"):   # opt-in: [systemctl] enabled = true
            return False
        out["mounts"].append([str(CLIENT), "/usr/local/bin/systemctl", "ro"])
        out["context"].append("systemctl reaches the host's user services: use it as usual, with --user, for "
                              f"{', '.join(COMMANDS)} (other commands aren't available). Units outside "
                              "this pod's scope wait for the user's approval.")
        return True


# A unit at "status" may be checked on; at "control", also started, stopped and restarted. An entry
# without a level (unit:web) is at the default, status.
scope_kind("unit", provider="systemctl", parse=unit_name,
           levels=[("status", "check on it", ["systemctl:status"]),
                   ("control", "start, stop and restart it", ["systemctl:start", "systemctl:stop", "systemctl:restart"])],
           default="status",
           help="unit:NAME (a systemd user service on the host, e.g. unit:web or unit:dev-*)")
provider(Systemctl())
```

The handler follows the same four steps as every extension: read what the pod sent (and
distrust it), describe it as a request, check it, act. [What just happened](#what-just-happened)
goes through them after you've tried it.

### 2. The pod's client

Next to the extension (`chmod +x` it). `configure` mounts it in the pod as `systemctl`. It
doesn't parse anything: it sends its arguments to the pod's broker socket, which decides what
they mean, and prints the answer.

```python
#!/usr/bin/env python3
# ~/.config/apod/extensions/systemctl
"""systemctl in the pod: the arguments go to the host's apod broker, which runs systemctl --user."""
import http.client
import json
import os
import socket
import sys


class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(os.environ["APOD_BROKER_SOCK"])


c = UnixHTTP("localhost", timeout=300)  # long enough to wait for the user's approval
c.request("POST", "/systemctl", json.dumps({"argv": sys.argv[1:]}), {"Content-Type": "application/json"})
r = c.getresponse()
body = r.read().decode()
if r.status != 200:
    sys.exit(body.strip())
out = json.loads(body)
print(out["output"], end="")
sys.exit(out["exit"])
```

### 3. Turn it on

For an identity, and say which services its pods may touch, and at which level:

```toml
# ~/.config/apod/identities/work.toml
scope = ["unit:web:control"]   # web: status, start, stop, restart; --scope unit:db adds db, at status
[systemctl]
enabled = true
```

### 4. Try it

`apod broker restart` (it loads extensions when it starts), launch a pod of that identity, and in
the pod:

```sh
systemctl --user restart web   # runs: web is in scope at control
systemctl --user restart db    # waits for you in apod broker: db isn't in scope
systemctl --user daemon-reload # refused: not one of the four commands
apod broker log -n 5           # on the host: the requests, with their actions and targets
```

## What just happened

**`systemctl --user restart web`** sent its arguments, `{"argv": ["--user", "restart", "web"]}`, to
the broker. The handler's `parse` checked that they're a command it handles and plausible unit
names, then described the request:

```python
req = Request("systemctl", "systemctl --user restart web.service")   # what the TUI and log show
req.actions = ["systemctl:restart"]                                  # what it does
req.targets = [("unit", "web.service")]                              # what it touches
```

`gh` does the same with every command it gets: `gh pr create -R acme/widget` becomes

```python
req.actions = ["gh:pr create"]
req.targets = [("gh", "acme/widget")]
```

These are the README's [concepts](README.md#concepts), seen from the extension's side.

**The action** is what the request does: your provider's name, a colon, then words you choose
(`systemctl:restart`, `gh:pr create`).

**The target** is what the request touches: a pair of a **kind** and a **value**. The kind says
what sort of thing it is, and which extension it belongs to; the value says which one.

| Kind         | Value                                           | Declared by      |
| ------------ | ----------------------------------------------- | ---------------- |
| `gh`         | a GitHub repository: `acme/widget`              | `gh`             |
| `gh-project` | a GitHub project board: `acme/18`               | `gh`             |
| `rad`        | a Radicle repository id                         | `rad`            |
| `ssh`        | a host, maybe with a user: `devbox`, `root@nas` | `ssh`            |
| `unit`       | a systemd user service: `web.service`           | your `systemctl` |

**The scope** is the list of targets a pod may touch, written `kind:value`, each at a **level**:
`gh:acme/widget:write`, `unit:web:control`. A target is in scope when an entry of its kind covers
its value, with patterns (`gh:acme` covers every repository of `acme`, `unit:dev-*` every
service starting with `dev-`), and its level is that entry's (of several: an exact name over a
pattern, then the highest level). Entries come from the host's side only: the user writes them
(`scope =` in `identity.toml`, `--scope unit:db`), and `gh` adds the project's own repository, its
**project entry** (the kind alone, `gh`).

**The levels** say which actions go through without asking on a target. `scope_kind("unit", ...)`
declares the kind, so that users can write `unit:`, and its levels, in order, each including the
ones before it: a unit at `status` allows `systemctl:status`; at `control`, also `start`, `stop`
and `restart`. An entry without a level (`unit:db`) is at the default, `status`. `gh` works the
same way: a repository at `write` allows `gh:pr create`, at `read` only reads. Its `parse` turns
`unit:web` into `web.service`, the form the handler's targets use.

A command can touch several targets: `systemctl --user restart web db` has two, and goes through
only if both are in scope at `control`.

**The check:** `restart web` went through because `web.service` is in scope at `control`, which
allows `systemctl:restart`. `restart db` waited, because `db.service` isn't in scope; with
`--scope unit:db`, it would still wait, as `db` would be at `status`. You can approve a waiting
request once, for the session (it then adds `unit:db.service` to that pod's scope, at the level
the request needed, `control`), or for the identity (the same, for its later launches too).

**Loaded, then on per pod.** The broker loaded your file when it started: `provider()` and
`scope_kind()` registered the extension, its routes and its kind, and nothing more. Whether it's
on for a pod is decided at each launch, the same way for every extension:

1. `[systemctl] enabled = false` would have kept it off, without calling your code.
2. **The scope** was built first: the identity's entries and the launch's, then the project
   entries of the kinds that have one (`gh`: the project's own repository). Since the extension
   declares a kind (`unit`), the broker keeps it off for a pod whose scope has no `unit:` entry:
   there's nothing for it to act on.
3. **`configure`** ran next, before any request. It said whether the extension is set up for
   this identity (only with `enabled = true`: nothing is on by surprise), and told `apod` what the
   pod needs: the client mounted at `/usr/local/bin/systemctl`, and a sentence for the agent's
   system prompt. That sentence says only what's different from the `systemctl` the agent
   knows (user services, four commands, approval outside the scope), so it can rely on what it
   already knows of the command. `gh` does the same: it puts its own `gh` in the pod.
4. **Keys**, if it had any (`need_key(..., actions=[...])`), are asked for at launch only when
   an entry's level (or the identity's `allow`) allows an action that uses them.

The agent is told which extensions are off for its pod, and why, and their kinds' entries are
dropped from its scope.

## How the broker decides

```
pod: a client (your script, a shim like gh, git config, ssh)
  │  HTTP over $APOD_BROKER_SOCK (/run/apod-broker/broker.sock, one socket per pod)
  ▼
broker: the route (method, path) → your handler(h, sess, method)
  1. read and validate what the pod sent: it's untrusted
  2. describe it: a Request with actions and targets
  3. check(sess, req):
       - an action is never allowed (HARD_DENY, deny)                    → refused
       - every target is in scope, and each action is allowed by the level
         of the targets whose kind lists it (or by allow)                → go ahead
       - otherwise it waits for the user (apod broker, or apod broker allow ID) for up to
         ASK_TIMEOUT (90 s, or your [broker] ask_timeout), then it's refused
  4. act on the host, reply to the pod
  5. outcome(sess, ev, ...): how it went (a failure shows in the TUI; one only the user
     can fix waits under "Needs you")
```

With `gh`, for a pod working in a clone of `acme/widget` (so its scope has `gh`, the project
entry: `acme/widget`, at `write`):

| In the pod                   | Action                   | Target             | Outcome                                                 |
| ---------------------------- | ------------------------ | ------------------ | ------------------------------------------------------- |
| `gh pr create`               | `gh:pr create`           | `gh` `acme/widget` | goes through: `write` allows it                         |
| `gh pr create -R acme/other` | `gh:pr create`           | `gh` `acme/other`  | waits: not in scope                                     |
| `gh pr merge 12`             | `gh:pr merge`            | `gh` `acme/widget` | waits: merging needs `maintain`                         |
| `gh api /rate_limit`         | `gh:api GET /rate_limit` | none               | goes through: an entry at `read` or above allows it     |
| `gh search repos broker`     | `gh:search repos`        | `gh-search` `*`    | waits: not in scope (an identity can add `gh-search:*`) |

**A request with no target** touches nothing the scope could name: your own rate limit isn't any
repository's. It goes through when any entry's level allows its action, or the identity's `allow`
does. In this extension, a `systemctl:list` action that lists every service might be one: put in
`status`, it would let any pod with a unit at `status` list them all; give it no target only if
that's fine.

**A request you can't scope** is different: it does touch things, but you can't tell which. A
search across all of GitHub reaches any repository. Give it the target `("unscoped", "what it
is")`: that kind is the core's, never in scope, so the request always waits, whatever the levels.
Approving it for the session remembers that one, so the same request goes through for the rest
of the session. If users will want to allow such a request up front, declare a scope kind for it
instead, as `gh` does: a search across GitHub targets `gh-search` `*`, which an identity's
`gh-search:*` entry puts in scope.

**Name the extension after the command it stands for.** An extension gives pods limited access
to a command line tool on the host, so call it what the agent would type: `gh` for `gh`,
`systemctl` for `systemctl`. Put a client by that name in the pod that passes its command line to the broker
unchanged (as `gh` and this tutorial do), and parse it on the host as the real command would.
The agent then uses the command as it already knows it, and the note for its system prompt only
says what's different: what's missing, what waits for approval. The actions (`gh:pr create`,
`systemctl:restart`) then read like the command's own.
Extensions that don't stand for one command (`github` for git's traffic to GitHub, `git-sign`,
`notify`) are named for what they do.

The pod side needs no changes to `apod`: at registration a provider says what to set up in the pod
(mounts, environment, git config, a note for the agent), and `apod` applies it.

## Where extensions live

- **Shipped:** [`extensions/`](extensions/) in the apod checkout: `gh`, `github`, `rad`,
  `git-sign`, `ssh`, `notify`, `gh-api`, `clipboard` and `nix`. They're defaults, loaded like any other extension. A file's
  name is a Python module name, so `git-sign` is in `git_sign.py`.
- **Yours:** `~/.config/apod/extensions/*.py`.
  - A file with a shipped extension's name (`ssh.py`) replaces it.
  - An empty file with that name turns it off.
  - A name can't be one of Python's own modules (`json.py`) or the broker's (`api`, `core`,
    `elevate`, `gitwire`, `herdr`, `sshhost`, `tui`).

The shipped names load first (your file, where you replace one), then the rest, each in name
order. Extensions import each other by name: `github` does `from gh import gh_query`, so a
replacement `gh.py` is the one `github` gets, and it has to keep those functions.

An extension that fails to load is skipped. What it registered before failing is undone, and the
error goes to `~/.local/state/apod/broker/broker.log`. Run `apod broker restart` after adding or
changing one; `apod broker scopes` lists the scope kinds and which file each extension came from.

Import from `api` (the [reference](#reference) lists every name). `api.API_VERSION` (2: levels
per scope entry) changes when one of them changes in a way that breaks extensions. Anything else in `core` is the
broker's own and may change at any time.

## Testing

[`tests/test_broker.py`](tests/test_broker.py) runs a real broker in throwaway folders
(`APOD_CONFIG_DIR`, `APOD_DATA_DIR`, `APOD_STATE_DIR`, and `XDG_RUNTIME_DIR` or
`APOD_RUNTIME_DIR` for its sockets), with stub programs first on `PATH`. The tutorial's extension
is one of its tests (`test_extensions_md_tutorial`, which loads the code above from this file).
The pattern:

1. Write your extension into `$APOD_CONFIG_DIR/extensions/`, and a stub for what it runs on the
   host (`systemctl` here) that records its arguments.
2. Start `apod-broker serve` with those variables set, and `APOD_BROKER_ASK_TIMEOUT=4` so that
   requests that wait fail quickly.
3. `apod-broker register --identity test --identity-file FILE --project /p --role ROLE`, with the
   identity in `FILE` (`NAME.toml`; `apod-broker identity --identity-file FILE` shows how it's read). It prints the registration as JSON: `dir` holds the pod's
   `broker.sock`, plus `env`, `mounts`, `context`, `providers`.
4. Call the socket, or run your client with `APOD_BROKER_SOCK` pointing at it. Cover what's
   allowed, what's out of scope, what the target's level doesn't allow, and input that's malformed.

```sh
python3 tests/test_broker.py            # all of them, about two minutes
KEEP=1 python3 tests/test_broker.py     # keep the temporary folders (the broker's broker.log, log.jsonl)
```

## Reference

Everything here is imported from `api`.

### Providers

**`provider(p)`** registers a provider and returns it. Subclass **`Provider`**, or give any
object the same attributes:

| Attribute                        |                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`                           | Required: lowercase letters, digits and `-`, unique, not a `roles.toml` key (`allow`, `deny`, `default_level`, `description`), `unscoped`, `keys`, one of the identity's own tables (`pod`, `git`, `token`, `ssh-agent`) or of `config.toml`'s [settings](docs/reference.md#your-settings-configtoml) (`broker`, `terminal`, `vnc`, `gdocs`). It names the `identity.toml` table and the action prefix.                                           |
| `routes`                         | `[(method, path, handler)]`. `method` is `GET`, `POST` or `CONNECT`. `path` matches a request's path exactly, or as a prefix that ends at a `/` or `?` (`/systemctl` takes `/systemctl` and `/systemctl/x`, not `/systemctlx`); `CONNECT` may use `""` for every CONNECT. A route that overlaps another provider's is refused. `/whoami` is the core's.                                                                                           |
| `description`                    | One line for `apod broker extensions`: what the extension gives pods.                                                                                                                                                                                                                                                                                                                                                                             |
| `guide`                          | Where its guide is, `"docs/guides.md#anchor"` in the apod checkout (the shipped extensions). Without one, `apod broker extensions NAME` shows your module's docstring, so write it as the extension's guide: what it does, its `identity.toml` settings, its actions.                                                                                                                                                                             |
| `requires`                       | Names of providers this one needs. It's configured after them, and only when they're on for the pod (`github` requires `gh`).                                                                                                                                                                                                                                                                                                                     |
| `needs_target`                   | Default `True`: when you declare scope kinds, you're off for a pod whose scope has no entry of them. `False` to be on without one, if you act on what isn't known up front (`gh`: `gh repo create`, `gh search`).                                                                                                                                                                                                                                 |
| `configure(sess, cfg, reg, out)` | Required. Runs when a pod registers, before its socket exists, and only when the rules let you on: not `enabled = false`, what you `require` on, and a target of your kinds in scope (unless `needs_target` is `False`). Returns whether you're set up for this pod: return `False` when your table lacks what you need; nothing should be on just because it could be. Requests to your routes from a pod you're off for are refused. See below. |
| `listen(sess)`                   | Optional. Start sockets of your own in `sess.dir`, e.g. one that doesn't speak HTTP (`ssh` serves its agent this way). Called for every provider, on or off, at registration and when the broker starts again, so check `sess.cfg` first. Return the servers; the core stops them when the session ends.                                                                                                                                          |
| `close(session_id)`              | Optional. The session ended.                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `account(sess)`                  | Optional. The account it acts as for this pod (`gh`: the GitHub login), shown to the agent, in the TUI and in `/whoami`'s `accounts`.                                                                                                                                                                                                                                                                                                             |
| `renamed_from`                   | Optional. The extension's earlier names: their `identity.toml` tables and actions keep working, with a warning (`git-sign` has `["sign"]`).                                                                                                                                                                                                                                                                                                       |
| `keys(cfg)`                      | Optional. `[(key path, confirm)]` named by your `identity.toml` table, for `apod broker keys` to list and load before any pod starts.                                                                                                                                                                                                                                                                                                             |

**`configure(sess, cfg, reg, out)`:**

- `cfg` is your table: `~/.config/apod/config.toml`'s, overridden key by key by the identity's
  `identity.toml` table (`{}` if neither has one). `[pod]`, `[git]`, `[token]` and `[ssh-agent]`
  are the identity's own tables, so don't name an extension that. A table with `enabled = false` never reaches you: the broker
  leaves your extension off for that identity and tells the agent so. Its `default_level` key is
  the core's (your kinds' defaults).
- `reg` is the registration: `id`, `identity`, `identity_file` (the file the settings came from, or
  would be, for messages: `identities/NAME.toml`), `project` (the host path), `role` and
  `gh_user` (when given at launch), `scope` (the launch's `--scope` entries), `remotes` (the
  project's git remote URLs), `origin` (its `origin` remote's URL, when it has one).
- `configure` runs once per pod: after a broker restart, sessions come back from disk and only
  `listen` runs again. Keep what your handlers need in `sess.cfg[name]`.
- What you add to `out` is applied even if you return False.
- A `BrokerError` fails the registration (the pod doesn't start), with its message. Any other
  exception turns your provider off for that pod, with a warning.

What `configure` can add to `out`, which `apod` applies to the pod:

| Key                                                                               |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| --------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `out["mounts"]`                                                                   | `[host path, pod path, mode]`, mode `"ro"` or `"rw"`, relabelled for the pod (`:z`) when it runs with SELinux labelling, or `"ro-nolabel"`: read-only, as the host labelled it, for the host's own files that relabelling would change for everyone (`nix` mounts the Nix store so). Paths can't contain `:`, tabs or newlines, and the host path must exist; another mode fails the registration.                                                                                                                                                              |
| `out["env"]`                                                                      | `{name: value}` for the pod's environment, single-line values. `APOD_BROKER_SOCK` is set already.                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `out["git_config"]`                                                               | `[[key, value]]`, passed as `GIT_CONFIG_*`, so they override the pod's git config files. `{forward}` in a key becomes the pod's git forwarder URL (`github`, `rad`).                                                                                                                                                                                                                                                                                                                                                                                            |
| `out["hosts"]`                                                                    | `{name: address}`: names the pod resolves to an address (`--add-host`), such as `{"api.github.com": "127.0.0.1"}` for a relay in the pod.                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `out["sysctls"]`                                                                  | `{key: value}`: `net.*` sysctls of the pod's own network namespace (`--sysctl`), such as `net.ipv4.ip_unprivileged_port_start`.                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `out["start"]`                                                                    | `[[argv...]]`: commands the pod runs before the agent, in order. Each must return once it's ready (a server forks to the background); one that fails is reported and the agent starts anyway. Mount the program with `out["mounts"]`.                                                                                                                                                                                                                                                                                                                           |
| `out["context"]`                                                                  | Sentences for the agent's system prompt: what's available and how to use it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `out["warnings"]`                                                                 | Lines `apod` prints at launch, for the user.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `need_key(sess, out, path, confirm=False, purpose="", actions=None, target=None)` | A function, not a key: the broker's ssh-agent must hold this key, and `apod` runs `ssh-add` at launch if it doesn't, after telling the user what it's for (`purpose`, such as `"signing commits"`). With `actions` (those that use the key, such as `["ssh:login"]`), only when an entry's level (or the identity's `allow`) allows one of them, on `target` if given: otherwise the launch doesn't ask, and `apod broker keys` loads it if the user approves such a request. Returns `(public key line, blob)`; raises `BrokerError` if `path.pub` is missing. |

### Handlers

A route's handler is `handler(h, sess, method)`:

- `h` is the request (`http.server.BaseHTTPRequestHandler`): `h.path`, `h.headers`, `h.rfile`,
  `h.wfile`.
- `sess` is the pod's session (below).
- An exception is logged to `broker.log`, and the pod gets a 500.

| Name                             |                                                                                                                                                                                     |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `read_body(h, limit=BODY_LIMIT)` | The request's body (Content-Length or chunked), at most `limit` bytes: `BrokerError` beyond. `BODY_LIMIT` is 64 MiB, `GIT_BODY_LIMIT` 2 GiB. Pass a small limit for small requests. |
| `h.send_json(obj, status=200)`   | Reply with JSON.                                                                                                                                                                    |
| `send_text(h, text, status=403)` | Reply with a line of text, prefixed `apod broker: `.                                                                                                                                |

### Requests and decisions

| Name                                                   |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Request(kind, display)`                               | `kind` is your provider's name; `display` is how the TUI and log show the request, so make it say what will happen. Fill in `.actions` and `.targets`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `req.bind(action, targets)`                            | Check `action` against these targets only, not every target whose kind lists it; they're added to `.targets` too, so they're scope-checked as well. For a request whose actions each act on some of its targets: `gh` binds each GraphQL field's action to the targets found for that field. Without a binding, the rule errs strict: it can ask for too much, never allow too much.                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `check(sess, req, waiting=None, extra=None, ask=True)` | `(ok, event)`. Removes duplicate actions and targets, decides, and logs. With `ask=False`, what isn't allowed outright is rejected at once, for requests a tool makes on its own (`gh-api`). If the request has to wait, `waiting(event)` is called first (to tell the pod), then it blocks until the user answers or `ASK_TIMEOUT`. `extra` is merged into the event; `{"once_window": N}` makes approving it once also cover the same targets for `N` seconds (a git push's ref advertisement, then the push). Set `event["exit"]` after acting, for the TUI, and call `outcome`.                                                                                                                                                                                                                  |
| `evaluate(sess, req)`                                  | `(verdict, missing, out, reason)` without logging or waiting: `verdict` `"allow"`, `"ask"` or `"deny"`; `missing`, the actions no level of their targets holds (nor `allow`); `out`, the targets out of scope; `reason`, as the user sees it (`gh:issue edit needs triage on gh:acme/widget, which is read`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `allowed(sess, action, target=None)`                   | Whether the session allows an action outright: on `target`, at its level; without one, when an entry's level anywhere in scope (or `allow`) holds it. For setting a pod up (`git-sign` turns on `commit.gpgsign` only in the repositories whose level signs); the request itself still goes through `check`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `recently_allowed(sess, req, within=600)`              | Whether the same request (by `display`) went through for this session in the last `within` seconds: for the later rounds of one operation (a git fetch's negotiation), checked and logged once.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome(sess, ev, up=None, also=())`                  | After acting on an allowed request: how it went. `None`: it worked (it takes out of "Needs you" what the same action on the same target failed for). Otherwise a dict: `by` (who failed it: `"GitHub"`, `"systemctl"`), `detail` (what it said), and when you recognise the cause, `refused` (a short name), `cause` (a sentence), `fix`, `where` (`"host"`, `"github"`, `"pod"`), `then`, `pod_can_fix`. The event gets it as `upstream` (the TUI shows the request as failed, with all that), and `log.jsonl` a record of it. With `pod_can_fix: False` it waits under "Needs you" and marks the agent's herdr pane. `also`: the request's other events (a push and its force push), given the same without a second "Needs you" row. Returns the line to tell the agent (`""` without a `cause`). |
| `event_for(sess, req, again=True)`                     | An event to call `outcome` with for a request you let through without `check` (a later round of one operation: the last allowed one with the same `display`; `again=False`: a new one).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `agent_refusal(text, by)`                              | An `outcome` for a signature that failed because the key isn't loaded in the broker's ssh-agent (`apod broker keys` fixes it), or `None`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `rejected_msg(req, ev)`, `waiting_msg(req, ev)`        | Messages for the pod, telling the agent how the user can approve.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `HARD_DENY`                                            | A list of action patterns that are never allowed, whatever the levels or approvals say. Append your provider's; don't add patterns that cover other providers' actions.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |

### Scope kinds

**`scope_kind(prefix, *, provider="", parse=None, covers=None, grant=None, label=None, entry=True,
help="", remote=None, levels=None, actions=None, default=None, setting=True, project=None,
implied=None, levels_of=None, level=None, former_levels=(), fixed=None)`** declares a kind, written
`PREFIX:VALUE[:LEVEL]` in a scope. `prefix` is lowercase letters, digits and `-`, declared once (a second declaration fails
that extension's load). Declare kinds before calling `provider()`.

By default, a target `(prefix, value)` is in scope when one of the session's `prefix:` entries
covers it, with shell-style patterns, case-insensitive (`*` also matches `/`). Its level is that
entry's: of several, an exact name beats a pattern, then an entry written (or approved) beats an
implied project entry, then the highest level wins. The arguments change that:

| Argument               |                                                                                                                                                                                                                                                                                                   |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `provider`             | The provider the kind belongs to, shown by `apod broker scopes`; its table holds `default_level`.                                                                                                                                                                                                 |
| `levels`               | `[(name, help, [actions])]`, in order, each including the ones before it; actions may be patterns. An action of the lowest level with no target at all (`gh api /rate_limit`) needs no entry.                                                                                                     |
| `default`              | The level of an entry written without one, and of the project entry. Required with `levels`. Users change it with `[PROVIDER] default_level = { PREFIX = "LEVEL" }`, and a role with its `default_level`.                                                                                         |
| `setting=False`        | `[PROVIDER] default_level` doesn't change the default (a role still does).                                                                                                                                                                                                                        |
| `actions`              | A kind without levels lists its actions here: being in scope allows them (`gh-search:`).                                                                                                                                                                                                          |
| `project(cfg, reg)`    | `[values]`: what the kind alone, its project entry, covers for this launch, from your table (`cfg`) and the registration (`reg`: `project`, `remotes`, `origin`). Without it, an entry needs a value.                                                                                             |
| `implied(cfg)`         | Whether every pod has the project entry without the user writing it (`gh`: always; `rad`: with `[rad] autodetect`). Otherwise it's added when written (`--scope rad`).                                                                                                                            |
| `parse(value)`         | Normalizes an entry as written (`gh:` lowercases, drops `.git`, and makes `OWNER` into `OWNER/*`), and checks it: raise `BrokerError` for a value the kind can't mean (`gh:` refuses anything but `OWNER` or `OWNER/REPO`), which stops a launch that has it. Values may be shell-style patterns. |
| `covers(entry, value)` | Whether an entry (a value or a pattern, as stored) covers a target's value. `ssh:` uses it so that `ssh:nas` covers only the user the host's ssh config gives nas, and `ssh:root@nas` only root.                                                                                                  |
| `level(sess, value)`   | A target's level besides what the entries give, or `None`; the higher of the two counts. `gh-owner:` uses it to give OWNER `read` when `gh:OWNER` is at `read` or above, and `gh:` to give a public repository `read` with `gh:@public` in scope.                                                 |
| `grant(value)`         | The entry `(prefix, value)` that approving a target "for the session" adds. Default: the target itself.                                                                                                                                                                                           |
| `label(value)`         | How the TUI and log show a target. Default `prefix:value`.                                                                                                                                                                                                                                        |
| `entry=False`          | A target kind users don't write. Give it `levels_of` and a `level` hook, which looks at other kinds' entries: gh's `gh-projects-of:OWNER` (`project list`) takes the level of `gh-project:OWNER`.                                                                                                 |
| `levels_of`            | Another kind whose levels this one shares (for `entry=False` kinds).                                                                                                                                                                                                                              |
| `former_levels`        | Levels the kind no longer has: an entry written with one still parses, at the kind's default (ssh's `connect`, `login`), which may allow more than the level it named.                                                                                                                            |
| `fixed`                | `{value: level}`: entries always at that level, whatever level they're written with (`gh:@public`, at `read`).                                                                                                                                                                                    |
| `help`                 | The line `apod broker scopes` shows.                                                                                                                                                                                                                                                              |
| `remote(url)`          | The value this kind gives a git remote URL, or `None` if it's not one of its own. `gh:` turns `git@github.com:acme/widget.git` into `acme/widget`.                                                                                                                                                |

**`level_actions(prefix, level, actions)`** adds your actions to a level of another extension's
kind, so that a target of that kind at that level allows them: `github` puts
`github:push branch` in `gh`'s `write` and its fetches in `gh`'s `read`, and `git-sign` puts
`git-sign:commit` in `gh`'s and `rad`'s `write`. Only to existing levels: you can't add or reorder
them. The kind may be declared later (the core keeps the additions until it is, so load order
doesn't matter); an addition to a level the kind lacks is dropped, with a line in `broker.log`.
`apod broker extensions NAME` lists them under "Its actions in other kinds' levels".

**`remote_target(url)`** asks every kind's `remote` and returns the first `(prefix, value)`, or
`None`. `git-sign` uses it to scope a signature by the repository it's for.

### The session

`sess` is one pod's session:

| Member                                         |                                                                                                                                                                                                                                                                              |
| ---------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `id`, `identity`, `role`, `project`, `created` | The registration; `role` is `""` without one.                                                                                                                                                                                                                                |
| `sess.rules()`                                 | `(allow, deny)` patterns: the role's, the identity's own `allow` and `deny` (`sess.extra`), and what the user approved for the identity. `check` and `allowed` use them.                                                                                                     |
| `git_identity`                                 | `{"name", "emails"}`: the identity's git identity: the host's global git config, unless the identity's `[git]` overrides it.                                                                                                                                                 |
| `scope`, `entries(prefix)`                     | The scope entries, `{prefix: [values]}` (a project entry as the values it covers); one kind's list.                                                                                                                                                                          |
| `in_scope(target)`                             | Whether a `(kind, value)` target is in scope, at any level.                                                                                                                                                                                                                  |
| `level_of(target)`, `at_least(target, level)`  | A target's level, `None` when it's out of scope; whether it's in scope at `level` or above.                                                                                                                                                                                  |
| `add_scope(target, level=None)`                | Add an entry for the target (through the kind's `grant`), at `level` (`None`: the session's default for its kind); an entry that's there already keeps the higher level. Only from host-side facts: your `identity.toml` table, or something the broker created for the pod. |
| `grants`                                       | What the user approved for the session: `{"actions": [...], "unscoped": [...]}`.                                                                                                                                                                                             |
| `cfg[name]`                                    | Yours, for per-session state; saved with the session, so it survives a broker restart. Keys starting with `_` are the core's.                                                                                                                                                |
| `accounts()`                                   | `{provider: account}`: who each extension that's on acts as for this pod (its `account(sess)`), such as `{"gh": "my-bot"}`.                                                                                                                                                  |
| `title()`                                      | The agent session's name, when there is one.                                                                                                                                                                                                                                 |
| `dir`                                          | The pod's folder on the host, mounted read-write at `POD_DIR` (`/run/apod-broker`) in the pod. The pod can change anything in it: write files there for tools in the pod, never read back from it.                                                                           |
| `save()`                                       | Write the session to disk, after changing it.                                                                                                                                                                                                                                |

Hold **`LOCK`** while changing the scope, `grants` or `cfg` from a handler, then call `save()`;
other requests of the same pod run at the same time, in other threads.

### Sockets, keys, files and utilities

| Name                                          |                                                                                                                                                                                                                                                                                                                                                                     |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `unix_listen(path, handler, session_id=None)` | Serve a unix socket (mode 0600) in a thread, with a `socketserver` handler class; the handler sees `self.server.session_id`. For `listen`.                                                                                                                                                                                                                          |
| `live_session(session_id)`                    | The session while it lasts, `None` once it ended: look it up on each connection.                                                                                                                                                                                                                                                                                    |
| `pubkey_of(path)`                             | `(public key line, base64 blob)` for a private key, from its `.pub` file (`BrokerError` if missing).                                                                                                                                                                                                                                                                |
| `AGENT`                                       | The broker's ssh-agent socket (for `SSH_AUTH_SOCK` when you sign with a key it holds).                                                                                                                                                                                                                                                                              |
| `BDIR`                                        | The broker's state folder (`~/.local/state/apod/broker`). Use `BDIR / "tmp"` for scratch files; it's emptied when the broker starts.                                                                                                                                                                                                                                |
| `CONFIG_DIR`                                  | apod's config folder (`~/.config/apod`: `config.toml`, `roles.toml`, `extensions/`). Read it; don't keep state there.                                                                                                                                                                                                                                               |
| `ROOT`                                        | The folder that holds `BDIR` (`~/.local/state/apod`), for extensions written before the new layout: `ROOT / "broker"` is still `BDIR`.                                                                                                                                                                                                                              |
| `POD_DIR`, `SHIM`                             | Where `sess.dir` is in the pod; the shipped pod-side script (`broker/pod-shim`).                                                                                                                                                                                                                                                                                    |
| `RUNTIME`                                     | apod's runtime folder (`$XDG_RUNTIME_DIR/apod`), private: for sockets on the host that only you should reach (`display` serves `display/<id>.sock` there). Pods mount only their own folders from it (`sess.dir`, and a per-run ssh-agent's socket).                                                                                                                |
| `ASK_TIMEOUT`                                 | How long a request waits for approval, in seconds, a number (`0`: refused at once): `APOD_BROKER_ASK_TIMEOUT`, else `[broker] ask_timeout` in `config.toml`, else 90, as of the broker's start.                                                                                                                                                                     |
| `BrokerError`                                 | The error to raise for anything the pod or the user should see as a message.                                                                                                                                                                                                                                                                                        |
| `run_quiet(cmd, timeout=30, **kw)`            | `subprocess.run` with output captured, stdin closed and a timeout; failures to start return exit code 127.                                                                                                                                                                                                                                                          |
| `notify(title, text, urgent=False)`           | Send the user a desktop notification on the host, as plain text: over D-Bus on the broker's one connection (GNOME stacks what comes from one), else with `notify-send`. Returns a `CompletedProcess` like `run_quiet`'s and never raises: on failure, `returncode` isn't 0, `args[0]` is what failed and `stderr` why. It can take some seconds: don't hold `LOCK`. |
| `can_notify()`                                | Whether `notify` has a way to send (`notify-send`, or PyGObject and a session bus): for `configure`.                                                                                                                                                                                                                                                                |
| `expand(path)`                                | `~` expanded, as a `Path`.                                                                                                                                                                                                                                                                                                                                          |
| `now()`                                       | `time.time()`.                                                                                                                                                                                                                                                                                                                                                      |

`gitwire` (in `broker/`) has the git smart-HTTP pieces `github` and `rad` share: pkt-lines,
parsing a push's ref updates, reading the commits in its pack, and replying to git while a push
waits. It isn't part of the versioned API.

The `gh` extension's helpers, for extensions that act on GitHub with the pod's account:
`gh_user(sess)` (the host `gh` account), `gh_query(sess, args)` (run `gh` for a lookup; stdout or
`None`), `token_for(user)` and `github_repo(url)`.

## Security rules

An extension runs on the host, as you, and handles requests from pods that may be hostile.
These are the rules for writing one; [SECURITY.md](SECURITY.md) has apod's threat model, which
an extension must not weaken.

- **Treat everything from the pod as hostile.** Cap its size (`read_body(h, limit=...)`), check
  its shape, and validate every value before you use it. Run commands as an argument list, never
  through a shell, with `--` before anything the pod chose. Never let the pod name a path on the
  host: take file contents in the request instead, like `gh` does.
- **Classify by what the request does, not what it says.** Actions and targets must describe the
  real effect. `gh` resolves GraphQL node ids on GitHub to find the repository; text in an issue
  body is not a target. If you can't tell what a request touches, use an `unscoped` target, so
  that it asks.
- **Widen the scope only from the host's side:** your `identity.toml` table, or something the
  broker itself created (a fork it made). Never from the pod's request, from `sess.dir`, or from
  the project folder (`reg["remotes"]` comes from the project's `.git/config`, which the pod can
  edit; the shipped extensions accept that for the user's own remotes).
- **Fail closed.** When a lookup fails or input is ambiguous, ask or refuse; don't guess "allowed".
- **Don't trust `sess.dir`.** The pod can write there and replace files with symlinks. Write what
  tools in the pod need; never read it back.
- **Keep requests short.** An agent's command usually times out at 2 minutes and the approval
  wait is 90 seconds by default; don't stack a long action on top.
- **Leave the core's state alone:** the `_` keys in `sess.cfg`, other providers' actions in
  `HARD_DENY`, and anything in `core` that `api` doesn't export.

## Debugging

- `~/.local/state/apod/broker/broker.log`: extensions that didn't load, and the tracebacks of handlers
  that failed.
- `apod broker extensions`: the extensions that loaded, and from where; `apod broker extensions
  NAME`: its guide (your module's docstring), its kinds' levels, its actions in other kinds'
  levels, its scope kinds.
- `apod broker scopes`: the scope kinds with their levels and defaults, and which file each
  extension loaded from; `apod broker scopes KIND`: what each level allows.
- `apod broker log -f`, or `apod broker` (the TUI; `h` lists the allowed ones too): requests as
  they come, with their actions, targets and decision.
- `apod broker pending`, `apod broker sessions`, `apod broker roles`.
- In the pod, `curl --unix-socket "$APOD_BROKER_SOCK" http://x/whoami` (or `gh auth status`):
  the session's scope, each entry at its level, and providers, as the broker sees them.
- `apod broker restart` after every change to an extension.
