"""rad provider: the pod's rad:// remotes point at the broker (through apod-git-forward), and its
rad is a shim for the commands that read issues, patches and CI results, and comment.

Fetches are served from the host's Radicle storage (read-only, git http-backend). A push goes
into a staging repository the broker owns (so nothing from the pod runs on the host), its ref
updates are checked, and the broker then pushes them on with the host's git-remote-rad as the
host's Radicle identity (its key loaded in the broker's agent). Push options (-o patch.message=...)
are passed on.

A rad command runs the host's rad, in a command line the broker builds from the words and flags it
knows (COMMANDS). It never edits or deletes a comment: one signed with your key may be yours. rad job
is the broker's own: it reads the jobs Radicle CI publishes (xyz.radworks.job) with rad cob log, and
prints what the rad-job tool would. rad issue list and show are written here too, from rad cob show:
the host's own need the signing key even to read.

Off unless identity.toml (or the global config.toml) turns it on: [rad] enabled = true, for the
Radicle repositories in the scope (rad:RID entries, and `rad` alone for the project's rad://
remotes); [rad] autodetect = true, also the project's rad:// remotes in every pod. Then on for a
pod with a Radicle repository in its scope. The identity's key is asked for at launch only when
the pod may push. Setup, levels, keys: the Radicle section of docs/guides.md.

Actions: rad:fetch, rad:push branch|default-branch|tag|delete|patch|other-ref, rad:push force
(a branch update that isn't a fast-forward), rad:issue list|show|comment, rad:patch
list|show|diff|comment, rad:cob show, rad:job list|show. Targets: ("rad", RID)."""
import base64
import datetime
import getopt
import json
import os
import re
import shlex
import shutil
import subprocess
import urllib.parse
from pathlib import Path

import gitwire
from api import (GIT_BODY_LIMIT, AGENT, BDIR, SHIM, BrokerError, Provider, Request, agent_refusal, check, evaluate, expand,
                 need_key, outcome, provider, read_body, recently_allowed, rejected_msg, run_quiet, scope_kind,
                 send_text, waiting_msg)

PUSHES = [f"rad:push {k}" for k in ("branch", "default-branch", "tag", "delete", "patch", "other-ref", "force")]
COMMENTS = ["rad:issue comment", "rad:patch comment"]
READS = ["rad:issue list", "rad:issue show", "rad:patch list", "rad:patch show", "rad:patch diff", "rad:cob show",
         "rad:job list", "rad:job show"]
ISSUE, JOB = "xyz.radicle.issue", "xyz.radworks.job"  # the types of issues, and of Radicle CI's results
# rad's commands in the pod: what the positional argument is ("" for none), and the flags, as getopt
# takes them (-r is the repository, but the revision in rad patch).
COMMANDS = {
    "issue list": ("", "r:", ["repo=", "all", "open", "closed", "solved"]),
    "issue show": ("issue ID", "r:", ["repo="]),
    "issue comment": ("issue ID", "r:m:q", ["repo=", "message=", "reply-to=", "quiet"]),
    "patch list": ("", "", ["repo=", "all", "draft", "open", "merged", "archived", "authored"]),
    "patch show": ("patch ID", "pv", ["repo=", "patch", "verbose"]),
    "patch diff": ("patch ID", "r:", ["repo=", "revision="]),
    "patch comment": ("patch or revision ID", "m:q", ["repo=", "message=", "reply-to=", "quiet"]),
    "cob show": ("", "r:t:o:", ["repo=", "type=", "object="]),
    "job list": ("", "r:", ["repo="]),
    "job show": ("commit", "r:", ["repo="]),
}
SHORT = {"-r": "--repo", "-m": "--message", "-q": "--quiet", "-p": "--patch", "-v": "--verbose", "-t": "--type",
         "-o": "--object"}
OID = re.compile(r"[0-9a-f]{7,40}")
VALUES = {"repo": re.compile(r"(?:rad:)?z[1-9A-HJ-NP-Za-km-z]+"), "reply-to": OID, "revision": OID,
          "object": OID, "type": re.compile(r"xyz\.radicle\.(?:issue|patch)"),
          "message": re.compile(r"[^\0]*\S[^\0]*")}
USAGE = """rad in an apod pod runs these commands on the host, through the apod broker:
  rad issue list [--all|--open|--closed|--solved]
  rad issue show ISSUE
  rad issue comment ISSUE -m TEXT [--reply-to COMMENT]
  rad patch list [--all|--draft|--open|--merged|--archived] [--authored]
  rad patch show PATCH [-v] [-p]     -v: with the comments on the latest revision; -p: with the diff
  rad patch diff PATCH [-r REVISION]
  rad patch comment PATCH|REVISION -m TEXT [--reply-to COMMENT]
  rad cob show -t xyz.radicle.issue|xyz.radicle.patch -o ID     everything in it, reviews too, as JSON
  rad job list                       the CI results of every commit
  rad job show COMMIT                the CI results of one (HEAD, or a patch's head)
Each takes --repo RID (default: the rad:// remote of the current folder). To open or update a patch:
git push rad HEAD:refs/patches -o patch.message=TEXT"""
RAD_URL = re.compile(r"^rad://(z[1-9A-HJ-NP-Za-km-z]+)(?:/(z[1-9A-HJ-NP-Za-km-z]+))?/?$")


def git(*args, cwd=None, env=None):
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", **extra)
    return env


def backend(h, root, path_info, body, extra_env=None):
    """Answer with git http-backend (CGI) over ROOT."""
    u = urllib.parse.urlparse(h.path)
    env = clean_env(GIT_PROJECT_ROOT=str(root), GIT_HTTP_EXPORT_ALL="1", PATH_INFO=path_info,
                    QUERY_STRING=u.query, REQUEST_METHOD=h.command, REMOTE_USER="apod",
                    CONTENT_TYPE=h.headers.get("Content-Type", ""), CONTENT_LENGTH=str(len(body or b"")),
                    HTTP_CONTENT_ENCODING=h.headers.get("Content-Encoding", ""),
                    GIT_PROTOCOL=h.headers.get("Git-Protocol", ""), **(extra_env or {}))
    p = subprocess.run(["git", "http-backend"], input=body or b"", env=env, capture_output=True)
    head, _, out = p.stdout.partition(b"\r\n\r\n")
    status, headers = 200, []
    for line in head.decode("latin-1").split("\r\n"):
        k, _, v = line.partition(": ")
        if k.lower() == "status":
            status = int(v.split()[0])
        elif k:
            headers.append((k, v))
    if not head:
        return send_text(h, f"git http-backend failed: {p.stderr.decode(errors='replace').strip()}", 500)
    return status, headers, out


def send_backend(h, res):
    if not isinstance(res, tuple):
        return
    status, headers, out = res
    h.send_response(status)
    for k, v in headers:
        if k.lower() not in ("connection", "content-length"):
            h.send_header(k, v)
    h.send_header("Content-Length", str(len(out)))
    h.send_header("Connection", "close")
    h.end_headers()
    h.wfile.write(out)


def staging(sess, rid):
    """The session's staging repository for RID, its branches and tags synced from the host's
    namespace in storage (and the canonical refs, as bases for the pod's packs)."""
    cfg = sess.cfg["rad"]
    root = BDIR / "staging" / sess.id
    repo = root / f"{rid}.git"
    if not repo.exists():
        root.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", str(repo), env=clean_env())
        git("config", "receive.advertisePushOptions", "true", cwd=repo, env=clean_env())
        git("config", "core.hooksPath", os.devnull, cwd=repo, env=clean_env())
    store = Path(cfg["storage"]) / rid
    nid = cfg["nid"]
    git("fetch", "-q", "--prune", "--no-tags", str(store),
        f"+refs/namespaces/{nid}/refs/heads/*:refs/heads/*", f"+refs/namespaces/{nid}/refs/tags/*:refs/tags/*",
        "+refs/heads/*:refs/canonical/*", cwd=repo, env=clean_env())
    return root, repo


def default_branch(sess, rid):
    r = git("symbolic-ref", "--short", "HEAD", cwd=Path(sess.cfg["rad"]["storage"]) / rid, env=clean_env())
    return r.stdout.strip() or None


def not_stored(sess, rid):
    """What to tell the pod when the identity's storage doesn't have a repository of its scope, or ""."""
    cfg = sess.cfg["rad"]
    if (Path(cfg["storage"]) / rid).is_dir() or not sess.in_scope(("rad", rid)):
        return ""
    return (f"rad:{rid} isn't in the Radicle storage of the pod's identity ({cfg['home']} on the host). The user can "
            f"add it there, with its node running: RAD_HOME={shlex.quote(cfg['home'])} rad seed rad:{rid}")


def handle(h, sess, method):
    u = urllib.parse.urlparse(h.path)
    m = re.match(r"^/git/rad/(z\w+)(?:/(z\w+))?/(info/refs|git-upload-pack|git-receive-pack)$", u.path)
    if not m or "rad" not in sess.cfg:
        return send_text(h, f"not a Radicle request the broker handles: {u.path}", 404)
    rid, nid, endpoint = m.groups()
    service = urllib.parse.parse_qs(u.query).get("service", [""])[0] if endpoint == "info/refs" else endpoint
    if service not in ("git-upload-pack", "git-receive-pack") or (endpoint == "info/refs") != (method == "GET"):
        return send_text(h, "unsupported git request", 400)
    body = read_body(h, GIT_BODY_LIMIT) if method == "POST" else None
    cfg = sess.cfg["rad"]
    push = service == "git-receive-pack"
    req = Request("rad", f"git {'push' if push else 'fetch'} rad:{rid}" + (f"/{nid}" if nid else ""))
    req.targets = [("rad", rid)]
    if not_stored(sess, rid):
        return send_text(h, not_stored(sess, rid), 404)
    if not push:
        req.actions = ["rad:fetch"]
        if method == "GET":
            ok, ev = check(sess, req)
            if not ok:
                return send_text(h, rejected_msg(req, ev))
        elif evaluate(sess, req)[0] != "allow" and not recently_allowed(sess, req):
            return send_text(h, f"fetch of rad:{rid} not allowed")
        hide = ["refs/rad", "refs/cobs"] + ([] if nid else ["refs/namespaces"])
        extra = {"GIT_CONFIG_COUNT": str(len(hide))}
        for i, r in enumerate(hide):
            extra[f"GIT_CONFIG_KEY_{i}"], extra[f"GIT_CONFIG_VALUE_{i}"] = "uploadpack.hideRefs", r
        if nid:
            extra["GIT_NAMESPACE"] = nid
        return send_backend(h, backend(h, cfg["storage"], f"/{rid}/{endpoint}", body, extra))
    # A clone the user made pushes to their own namespace (its pushurl is rad://RID/NID). With a
    # separate [rad] home that isn't the pods': what the pod pushes there goes to the pods' namespace.
    if nid and nid not in (cfg["nid"], cfg.get("user_nid")):
        return send_text(h, f"can't push to another peer's namespace ({nid}); push to rad://{rid}")
    if method == "GET":
        if not sess.in_scope(("rad", rid)):
            req.display += " (before a push)"
            ok, ev = check(sess, req, extra={"once_window": 120})
            if not ok:
                return send_text(h, rejected_msg(req, ev))
        root, _ = staging(sess, rid)
        return send_backend(h, backend(h, root, f"/{rid}.git/info/refs", None))
    return handle_push(h, sess, req, rid, body)


def kind(old, new, ref, default):
    if ref == "refs/patches" or ref.startswith(("refs/patches/", "refs/heads/patches/")):
        return "push patch"
    return gitwire.ref_kind(old, new, ref, default)


def handle_push(h, sess, req, rid, body):
    cfg = sess.cfg["rad"]
    try:
        cmds, caps, opts, offset = gitwire.parse_push(body)
    except (BrokerError, ValueError) as e:
        return send_text(h, f"couldn't read the push: {e}")
    default = default_branch(sess, rid)
    req.actions = list(dict.fromkeys("rad:" + kind(o, n, r, default) for o, n, r in cmds)) or ["rad:push"]
    req.display = f"git push rad:{rid} " + " ".join(r for _, _, r in cmds) + "".join(f" -o {o}" for o in opts)
    reply = gitwire.PushReply(h, caps)

    def refuse(msg):
        if not reply.band and not reply.started:
            return send_text(h, msg)
        reply.message(msg)
        reply.report([(r, msg) for _, _, r in cmds])

    ok, ev = check(sess, req, reply.waiting)
    if not ok:
        return refuse(f"push rejected ({ev['decision']}): {ev['reason']}")
    evs = [ev]
    # Into staging first: the pack lands in a repository the broker owns. receive-pack refuses
    # refs/patches (one level under refs/), which git-remote-rad takes, so it goes in as
    # refs/apod/patches.
    root, repo = staging(sess, rid)
    local = {r: ("refs/apod/patches" if r == "refs/patches" else r) for _, _, r in cmds}
    body = gitwire.encode_push([(o, n, local[r]) for o, n, r in cmds], caps, opts, body, offset)
    res = backend(h, root, f"/{rid}.git/git-receive-pack", body)
    for old, new, ref in cmds:
        if new != gitwire.ZERO and git("rev-parse", "--verify", "-q", local[ref], cwd=repo,
                                       env=clean_env()).stdout.strip() != new:
            return refuse(f"the push didn't arrive in the broker's staging repository ({ref})"
                          + (f": {res[2][-300:]!r}" if isinstance(res, tuple) else ""))
    force = [r for o, n, r in cmds if o != gitwire.ZERO and n != gitwire.ZERO and r.startswith("refs/heads/")
             and git("merge-base", "--is-ancestor", o, n, cwd=repo, env=clean_env()).returncode != 0]
    if force:
        freq = Request("rad", f"git push --force rad:{rid} " + " ".join(force))
        freq.actions, freq.targets = ["rad:push force"], [("rad", rid)]
        ok, ev = check(sess, freq, reply.waiting)
        if not ok:
            return refuse(f"force push rejected ({ev['decision']}): {ev['reason']}")
        evs.append(ev)
    # Then on to Radicle, as the host's identity.
    specs = [f"{'+' if r in force else ''}{n}:{r}" if n != gitwire.ZERO else f":{r}" for o, n, r in cmds]
    env = clean_env(RAD_HOME=cfg["home"], SSH_AUTH_SOCK=str(AGENT))
    p = subprocess.run(["git", "push", "--porcelain", *[a for o in opts for a in ("-o", o)],
                        f"rad://{rid}/{cfg['nid']}", *specs], cwd=repo, env=env, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=600)
    for line in p.stderr.splitlines():
        if line.strip():
            reply.message(f"rad: {line}")
    results, seen = [], {}
    for line in p.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and ":" in parts[1]:
            seen[parts[1].split(":", 1)[1]] = None if parts[0].strip() != "!" else parts[2]
    for _, _, r in cmds:
        err = seen.get(r, None if p.returncode == 0 else "push to Radicle failed")
        results.append((r, err))
    ev["exit"] = p.returncode
    failed = [f"{r}: {e}" for r, e in results if e]
    if failed:
        said = "\n".join(failed + [p.stderr])
        up = agent_refusal(said, "Radicle") or {"by": "Radicle", "detail": said}
    told = outcome(sess, evs[0], up if failed else None, also=evs[1:])
    if failed and told:
        reply.message(told)
    for _, _, r in cmds:
        if r == "refs/patches" or r.startswith("refs/patches/"):
            git("update-ref", "-d", local[r], cwd=repo, env=clean_env())
    reply.report(results)


def parse_rad(argv):
    """rad's command line -> (command, positional argument or None, [(--flag, value)])."""
    name = " ".join(argv[:2]) if argv[1:2] and not argv[1].startswith("-") else f"{argv[0] if argv else ''} list"
    if name not in COMMANDS:
        raise BrokerError(f"rad {' '.join(argv[:2])} isn't available in this pod.\n{USAGE}")
    what, short, long = COMMANDS[name]
    try:
        opts, pos = getopt.gnu_getopt(argv[2 if name == " ".join(argv[:2]) else 1:], short, long)
    except getopt.GetoptError as e:
        raise BrokerError(f"rad {name}: {e.msg}, or the broker doesn't pass it on.\n{USAGE}")
    opts = [("--revision" if name == "patch diff" and k == "-r" else SHORT.get(k, k), v) for k, v in opts]
    for k, v in opts:
        if k[2:] in VALUES and not VALUES[k[2:]].fullmatch(v):
            raise BrokerError(f"rad {name}: {v!r} isn't a value the broker takes for {k}")
    if len(pos) != bool(what):
        raise BrokerError(f"rad {name}: " + (f"give one {what}" if what else f"unexpected argument {pos[0]!r}"))
    if pos and not OID.fullmatch(pos[0]):
        raise BrokerError(f"rad {name}: {pos[0]!r} isn't the {what} (7 to 40 hex digits)")
    given = {k for k, _ in opts}
    for k in [k for k in ("--message", "--type", "--object") if k[2:] + "=" in long and k not in given]:
        raise BrokerError(f"rad {name}: {k} is missing")
    return name, pos[0] if pos else None, opts


def run_rad(sess, *argv):
    """Run the host's rad as the pod's Radicle identity, outside any repository."""
    env = clean_env(RAD_HOME=sess.cfg["rad"]["home"], SSH_AUTH_SOCK=str(AGENT))
    try:
        return subprocess.run(["rad", *argv], cwd=BDIR, env=env, capture_output=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, timeout=120)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 1, "", "rad took more than two minutes, and was stopped. A comment "
                                           "may have been posted: look before you retry.\n")
    except OSError as e:
        return subprocess.CompletedProcess(argv, 1, "", f"rad didn't run on the host: {e}\n")


def read_cob(sess, rid, command, cob_type, *args):
    """What rad cob COMMAND prints, as lines."""
    r = run_rad(sess, "cob", command, f"--repo=rad:{rid}", f"--type={cob_type}", *args)
    if r.returncode:
        raise BrokerError((r.stdout + r.stderr).strip())
    return r.stdout.splitlines()


def read_issues(sess, rid, ids):
    """Issues by ID, as rad cob show has them, with the comments in order: the first is the issue's text."""
    issues = [json.loads(line) for line in read_cob(sess, rid, "show", ISSUE, *[f"--object={i}" for i in ids])]
    for i in issues:
        i["comments"] = [dict(i["thread"]["comments"][c], id=c) for c in i["thread"]["timeline"]
                         if i["thread"]["comments"].get(c)]
    return issues


def issue_line(i):
    """One issue in rad issue list."""
    first, *rest = i["comments"]
    labels = f" [{', '.join(i['labels'])}]" if i["labels"] else ""
    return f"{first['id'][:7]}  {issue_state(i)}  {i['title']}{labels}  (comments: {len(rest)}, by {first['author']})"


def issue_state(i):
    """open, closed or solved."""
    return "solved" if i["state"].get("reason") == "solved" else i["state"]["status"]


def issue_text(i):
    """rad issue show."""
    first, *rest = i["comments"]
    out = [i["title"], f"issue {first['id']}, {issue_state(i)}, by {first['author']} {when(first)}"]
    out += [f"{k}: {', '.join(i[k])}" for k in ("labels", "assignees") if i[k]] + ["", first["body"]]
    for c in rest:
        to = c.get("replyTo")
        reply = f", in reply to {to}" if to and to != first["id"] else ""
        out += ["", f"--- comment {c['id']} by {c['author']} {when(c)}{reply}", c["body"]]
    return "\n".join(out)


def when(comment):
    """When a comment was written, in UTC."""
    t = datetime.datetime.fromtimestamp(comment["edits"][0]["timestamp"] / 1000, datetime.timezone.utc)
    return t.strftime("%Y-%m-%d %H:%M UTC")


def job_state(job, ops):
    """What a job's operations, oldest first, add up to: the JSON of the rad-job tool, with started,
    succeeded or failed as a run's status. A run belongs to the node that signed it, and only that
    node can finish it."""
    oid, nodes = None, {}
    for op in ops:
        runs = nodes.setdefault(op["author"], {})
        for action in op["actions"]:
            [(kind, a)] = action.items()
            if kind == "Request":
                oid = oid or a["oid"]
            elif kind == "Run":
                runs.setdefault(a["uuid"], {"run_id": a["uuid"], "status": "started", "log": a["log"],
                                            "timestamp": op["timestamp"]})
            elif kind == "Finished" and a["uuid"] in runs:
                runs[a["uuid"]].update(status=a["reason"].lower(), timestamp=op["timestamp"])
    if not isinstance(oid, str):
        raise ValueError("a job without a commit")
    return {"job_id": job, "oid": oid,
            "runs": [{"node_id": n, "runs": list(runs.values())} for n, runs in nodes.items() if runs]}


def read_jobs(sess, rid, commit=None):
    """The CI jobs of a repository, or of one commit (full or abbreviated). A job's first change has
    its commit as a parent, so git finds a commit's jobs without rad reading every one."""
    store = Path(sess.cfg["rad"]["storage"]) / rid
    refs = git("for-each-ref", "--format=%(refname:lstrip=-1)", f"refs/namespaces/*/refs/cobs/{JOB}/*", cwd=store,
               env=clean_env()).stdout.split()
    if not refs:
        return []
    parents = git("rev-list", "--no-walk", "--parents", *dict.fromkeys(refs), "--", cwd=store, env=clean_env()).stdout
    jobs = []
    for job, *of in map(str.split, parents.splitlines()):
        if commit and not any(c.startswith(commit) for c in of):
            continue
        ops = read_cob(sess, rid, "log", JOB, f"--object={job}", "--format=json")  # newest first
        try:
            jobs.append(job_state(job, [json.loads(line) for line in reversed(ops)]))
        except (ValueError, LookupError, TypeError, AttributeError):
            pass  # not what CI writes: any node that this one follows can publish a job
    return [j for j in jobs if not commit or j["oid"].startswith(commit)]


def run_command(sess, rid, name, arg, opts):
    """Run a checked command: (exit status, stdout, stderr). rad issue list and show would need the key
    to read: theirs come from rad cob, which doesn't."""
    given = {k for k, _ in opts}
    if name.startswith("job "):
        jobs = read_jobs(sess, rid, arg)
        note = "" if jobs else "rad job: no CI job here. CI may not have picked the commit up yet.\n"
        return 0, json.dumps({"count": len(jobs), "jobs": jobs}, indent=2) + "\n", note
    if name == "issue show":
        return 0, issue_text(read_issues(sess, rid, [arg])[0]) + "\n", ""
    if name == "issue list":
        ids = read_cob(sess, rid, "list", ISSUE)
        want = next((s for s in ("closed", "solved") if f"--{s}" in given), "open")
        lines = [issue_line(i) + "\n" for i in (read_issues(sess, rid, ids) if ids else [])
                 if "--all" in given or issue_state(i) == want]
        return 0, "".join(lines), "" if lines else "no issues\n"
    flags = [f"{k}={v}" if k[2:] in VALUES else k for k, v in opts if k != "--repo"]
    r = run_rad(sess, *name.split(), *([arg] if arg else []), *flags, f"--repo=rad:{rid}")
    return r.returncode, r.stdout, r.stderr


def handle_rad(h, sess, method):
    try:
        r = json.loads(read_body(h, limit=1 << 20))
        argv, here = [str(a) for a in r["argv"]], r.get("repo")
    except (BrokerError, ValueError, TypeError, KeyError) as e:
        return send_text(h, f"not a rad command line: {e}", 400)
    h.send_response(200)
    h.send_header("Content-Type", "application/x-ndjson")
    h.send_header("Connection", "close")
    h.end_headers()

    def send(**msg):
        try:
            h.wfile.write(json.dumps(msg).encode() + b"\n")
            h.wfile.flush()
        except OSError:
            pass  # the pod's rad is gone

    def data(stream, text):
        if text:
            send(t=stream, d=base64.b64encode(text.encode()).decode())

    def refuse(text):
        data("err", f"apod broker: {text}\n")
        send(t="exit", code=1)

    if not argv or {"-h", "--help", "help"} & set(argv[:3]):
        data("out", USAGE + "\n")
        return send(t="exit", code=0)
    try:
        name, arg, opts = parse_rad(argv)
    except BrokerError as e:
        return refuse(str(e))
    repo = dict(opts).get("--repo") or here
    if not isinstance(repo, str) or not VALUES["repo"].fullmatch(repo):
        return refuse("no rad:// remote in this folder: name the repository with --repo RID")
    rid = repo.removeprefix("rad:")
    req = Request("rad", shlex.join(["rad", *argv]) + ("" if "--repo" in dict(opts) else f" --repo rad:{rid}"))
    req.actions, req.targets = [f"rad:{name}"], [("rad", rid)]
    ok, ev = check(sess, req, lambda ev: data("err", f"apod broker: {waiting_msg(req, ev)}\n"))
    if not ok:
        return refuse(rejected_msg(req, ev))
    if not_stored(sess, rid):
        return refuse(not_stored(sess, rid))
    try:
        code, out, err = run_command(sess, rid, name, arg, opts)
    except (BrokerError, ValueError, LookupError) as e:
        code, out, err = 1, "", f"rad {name}: {e}\n"
    ev["exit"] = code
    data("out", out)
    data("err", err)
    said = out + err  # rad prints its errors on stdout
    told = outcome(sess, ev, None if code == 0 else agent_refusal(said, "Radicle") or {"by": "rad", "detail": said})
    if told:
        data("err", f"apod broker: {told}\n")
    send(t="exit", code=code)


def node_id(home):
    """The node ID of the Radicle identity in a home, or ""."""
    return run_quiet(["rad", "self", "--nid"], env=dict(os.environ, RAD_HOME=home)).stdout.strip()


class RadProvider(Provider):
    name = "rad"
    description = "git fetch and push to rad:// remotes, rad for issues, patches and CI results, as the host's Radicle identity"
    guide = "docs/guides.md#radicle"
    routes = [("GET", "/git/rad/", handle), ("POST", "/git/rad/", handle), ("POST", "/rad", handle_rad)]

    def keys(self, cfg):
        """The key pushes are signed with: [rad] key, else the identity's key in RAD_HOME."""
        if not (cfg.get("enabled") or cfg.get("autodetect")):
            return []
        home = expand(cfg.get("home") or os.environ.get("RAD_HOME") or "~/.radicle")
        key = cfg.get("key") or (str(home / "keys/radicle") if (home / "keys/radicle.pub").exists() else None)
        return [(key, cfg.get("confirm", False))] if key else []

    def configure(self, sess, cfg, reg, out):
        # Opt-in ([rad] enabled or autodetect); the core already checked a Radicle repository is in scope.
        if not (cfg.get("enabled") or cfg.get("autodetect")):
            return False
        home = str(expand(cfg.get("home") or os.environ.get("RAD_HOME") or "~/.radicle"))
        nid = cfg.get("nid")
        if not nid:
            if not shutil.which("rad"):
                out["context"].append("Radicle remotes are unavailable: rad isn't installed on the host.")
                return False
            nid = node_id(home)
            if not nid:
                out["context"].append(f"Radicle remotes are unavailable: no Radicle identity in {home}.")
                return False
        storage = str(expand(cfg.get("storage") or Path(home) / "storage"))
        sess.cfg["rad"] = {"home": home, "nid": nid, "storage": storage}
        own = str(expand(os.environ.get("RAD_HOME") or "~/.radicle"))
        if home != own and shutil.which("rad"):
            sess.cfg["rad"]["user_nid"] = node_id(own)
        key = cfg.get("key") or (str(Path(home) / "keys/radicle") if (Path(home) / "keys/radicle.pub").exists() else None)
        if key:
            try:
                need_key(sess, out, key, cfg.get("confirm", False),
                         "Radicle pushes and comments (the passphrase you gave rad auth)", actions=PUSHES + COMMENTS)
            except BrokerError as e:
                out["context"].append(f"Radicle pushes and comments may fail: {e}.")
        out["git_config"].append(["url.{forward}rad/.insteadOf", "rad://"])
        out["context"].append(f"git fetch and push to rad:// remotes go through the broker: pushes land as the host's "
                              f"Radicle identity ({nid}); HEAD:refs/patches opens a patch (-o patch.message=...).")
        if shutil.which("rad"):
            out["mounts"].append([str(SHIM), "/usr/local/bin/rad", "ro"])
            out["context"].append("rad is a shim: it lists, shows and comments on issues and patches, and shows CI "
                                  "results (rad job show COMMIT); rad --help has the commands. Check the "
                                  "node_id of a CI result: any node that the host's node follows can publish one.")
        return True


provider(RadProvider())
def project_rids(cfg, reg):
    """rad alone: the project's rad:// remotes."""
    return list(dict.fromkeys(m.group(1) for m in (RAD_URL.match(u) for u in reg.get("remotes", [])) if m))


def _rid_value(v):
    """rad:RID as written: a Radicle repository id, z and base58 (or a shell-style pattern)."""
    v = v.strip()
    if not re.fullmatch(r"[z*?\[][1-9A-HJ-NP-Za-km-z*?\[\]!]*", v):
        raise BrokerError(f"{v!r} isn't a Radicle repository id (RID: z and base58, as rad . shows it, "
                          f"without rad://)")
    return v


scope_kind("rad", provider="rad", parse=_rid_value, remote=lambda u: (RAD_URL.match(u) or [None, None])[1],
           levels=[("read", "fetch (any entry: it only reads into the pod's own clone), read issues, patches and CI results",
                    ["rad:fetch", *READS]),
                   ("write", "push branches and patches, force pushes, comment, sign commits",
                    ["rad:push branch", "rad:push patch", "rad:push force", *COMMENTS]),
                   ("maintain", "push the default branch and tags, delete refs",
                    ["rad:push default-branch", "rad:push tag", "rad:push delete"])],
           default="write", project=project_rids, implied=lambda cfg: bool(cfg.get("autodetect")),
           help="rad:RID (a Radicle repository); rad alone: the project's rad:// remotes "
                "(in every pod with [rad] autodetect)")
