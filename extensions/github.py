"""github provider: the pod's github.com remotes point at the broker (through apod-git-forward
in the pod), which checks each fetch and each pushed ref and forwards the request to GitHub with
the host gh account's token. Actions: github:fetch, github:fetch public (a public repository
outside the scope), github:push branch|default-branch|tag|delete|other-ref, and github:push force
for a branch update that isn't a fast-forward (with or without a lease: the broker can't tell).
A fetch of a repository outside the scope that GitHub answers 404 for (no such repository, or
the account can't see it) is refused at once: approving it would only lead to a failed fetch.
GitHub's answer to a push is read as it's relayed: a refusal of what the scope allowed (the
token lacks the workflow scope, the account can't write there, ...) gets a line of the broker's
saying why and whether the pod can fix it, and shows in the TUI ("Needs you" when it can't)."""
import base64
import http.client
import json
import os
import re
import urllib.parse
import zlib
from pathlib import Path

import gitwire
from api import (GIT_BODY_LIMIT, BrokerError, Provider, Request, check, evaluate, event_for, level_actions, now,
                 outcome, provider, read_body, recently_allowed, rejected_msg, send_text)
from gh import github_refusal, gh_login_of, gh_query, gh_run, gh_user, login_problem, token_for, token_scopes

UPSTREAM = os.environ.get("APOD_GH_GIT_UPSTREAM", "https://github.com")
_repo_info = {}


def repo_info(sess, repo):
    """A repository's default branch and visibility, as the session's account sees it; cached for
    five minutes, so a repository made private or a renamed default branch is seen soon.
    {"missing": True} when GitHub answers 404 (no such repository, or the account can't see it;
    not cached, so one created since is seen at once); {} when GitHub couldn't be asked."""
    key = (gh_user(sess), repo)
    info, ts = _repo_info.get(key, (None, 0))
    if info is None or now() - ts > 300:
        r = gh_run(sess, ["api", f"repos/{repo}", "--jq", "{default_branch, private}"])
        if r is None or r.returncode:
            # gh: "gh: Not Found (HTTP 404)", or "gh: HTTP 404" when the body has no message
            return {"missing": True} if r is not None and re.search(r"\bHTTP 404\b", r.stderr) else {}
        try:
            info = json.loads(r.stdout)
        except ValueError:
            return {}
        _repo_info[key] = (info, now())
    return info


def upstream_request(sess, method, path, body, h, gzip_ok=True):
    u = urllib.parse.urlparse(UPSTREAM)
    conn = (http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection)(
        u.hostname, u.port, timeout=600)
    names = ("Content-Type", "Accept", "Content-Encoding", "Git-Protocol", "User-Agent") + \
        (("Accept-Encoding",) if gzip_ok else ())
    headers = {k: h.headers[k] for k in names if h.headers.get(k)}
    tok = token_for(gh_user(sess))
    headers["Authorization"] = "Basic " + base64.b64encode(f"x-access-token:{tok}".encode()).decode()
    conn.request(method, path, body=body, headers=headers)
    return conn, conn.getresponse()


def relay_head(h, resp, drop=()):
    h.send_response(resp.status)
    for k, v in resp.getheaders():
        if k.lower() not in ("connection", "transfer-encoding", "keep-alive", *drop):
            h.send_header(k, v)
    h.send_header("Connection", "close")
    h.end_headers()


def relay_response(h, resp, started=False):
    if not started:
        relay_head(h, resp)
    for chunk in iter(lambda: resp.read(65536), b""):
        h.wfile.write(chunk)
    h.wfile.flush()


def relay_error(h, sess, resp, ev, started=False):
    """GitHub answered a git request with an HTTP error (403: the account can't write there, 401:
    the token isn't taken): relayed, with what it means after GitHub's text (git shows a text/plain
    body as remote: lines), and recorded on the request's event."""
    data = resp.read(65536)
    gzipped = resp.getheader("Content-Encoding", "").lower() == "gzip"  # a fetch asks for it
    try:
        text = (zlib.decompress(data, 16 + zlib.MAX_WBITS) if gzipped else data).decode(errors="replace")
    except zlib.error:
        text = ""
    up = github_refusal(sess, text, resp.getheaders(), resp.status) or \
        {"by": "GitHub", "detail": f"HTTP {resp.status} {resp.reason}" + (f": {text}" if text.strip() else "")}
    up.setdefault("detail", f"HTTP {resp.status} {resp.reason}: {text}")
    told = outcome(sess, ev, up)
    if started:
        # The broker's line first: git stops reading at a band-3 (fatal) message.
        if told:
            h.wfile.write(gitwire.sideband(2, f"apod broker: {told}\n".encode()))
        h.wfile.write(gitwire.sideband(3, f"GitHub answered {resp.status} {resp.reason}"
                                          f"{': ' + text.strip() if text.strip() else ''}\n".encode()))
        return
    if told and not gzipped and resp.getheader("Content-Type", "").startswith("text/plain"):
        data = data.rstrip(b"\n") + (b"\n" if data.strip() else b"") + f"apod broker: {told}\n".encode()
    relay_head(h, resp, ("content-length",))
    h.wfile.write(data)
    h.wfile.flush()


def read_pkt(resp):
    """One pkt-line from GitHub's answer: (raw bytes, payload or None for a flush), None at its end."""
    head = resp.read(4)
    if len(head) < 4:
        return None
    try:
        n = int(head, 16)
    except ValueError:
        return head + resp.read(), b""  # not pkt-lines: relayed as it is
    if n < 4:
        return head, None
    data = resp.read(n - 4)
    return head + data, data


def relay_push(h, sess, ev, resp, reply):
    """GitHub's answer to a push, relayed a pkt-line at a time while the broker reads it: the ref
    results (ok/ng) and the messages (side-band 2, 3). A refusal it recognises gets a line of the
    broker's own, on the side-band, before the answer's final flush; the push's event gets the
    outcome either way."""
    if not reply.started:
        relay_head(h, resp, ("content-length",))  # the broker may add a line: the end is the connection's
    report, said, held = b"", [], b""
    while True:
        p = read_pkt(resp)
        if p is None:
            break
        raw, data = p
        if data is None and reply.band:
            held += raw  # the final flush: after the broker's line
            continue
        h.wfile.write(held + raw)
        held = b""
        if not reply.band:
            report += raw
        elif data:
            if data[0] == 1:
                report += data[1:]
            elif data[0] in (2, 3) and len(said) < 200:
                said.append(data[1:].decode(errors="replace"))
        h.wfile.flush()
    results, i = [], 0
    while i + 4 <= len(report):
        try:
            n = int(report[i:i + 4], 16)
        except ValueError:
            break
        line = report[i + 4:i + n].decode(errors="replace").rstrip("\n") if n >= 4 else ""
        i += max(n, 4)
        if line.startswith(("unpack ", "ok ", "ng ")):
            results.append(line)
    bad = [r for r in results if r.startswith("ng ") or r.startswith("unpack ") and r != "unpack ok"]
    # What's recognised: GitHub's reasons, not the refs' names (the pod's), and its messages.
    text = "\n".join([(r.split(" ", 2) + [""])[2] if r.startswith("ng ") else r for r in bad] + ["".join(said)])
    if bad or not results:
        said = "\n".join(bad + ["".join(said)]).strip()
        up = github_refusal(sess, text) or {"by": "GitHub"}
        up.setdefault("detail", said or "GitHub's answer ended early")
        told = outcome(sess, ev, up)
        if told and reply.band:
            h.wfile.write(gitwire.sideband(2, f"apod broker: {told}\n".encode()))
    else:
        outcome(sess, ev, None)
    h.wfile.write(held)
    h.wfile.flush()


def handle(h, sess, method):
    u = urllib.parse.urlparse(h.path)
    m = re.match(r"^/git/github/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/(info/refs|git-upload-pack|git-receive-pack)$", u.path)
    if not m or m.group(1).strip(".") == "" or m.group(2).strip(".") == "":
        return send_text(h, f"not a git request the broker handles: {u.path}", 404)
    repo = f"{m.group(1)}/{m.group(2)}".lower()
    endpoint = m.group(3)
    service = urllib.parse.parse_qs(u.query).get("service", [""])[0] if endpoint == "info/refs" else endpoint
    if service not in ("git-upload-pack", "git-receive-pack") or (endpoint == "info/refs") != (method == "GET"):
        return send_text(h, "unsupported git request", 400)
    body = read_body(h, GIT_BODY_LIMIT) if method == "POST" else None
    upath = f"/{m.group(1)}/{m.group(2)}.git/{endpoint}" + (f"?{u.query}" if u.query else "")
    push = service == "git-receive-pack"
    req = Request("github", f"git {'push' if push else 'fetch'} github.com/{repo}")
    req.targets = [("gh", repo)]

    def forward(ev=None):
        try:
            conn, resp = upstream_request(sess, method, upath, body, h, gzip_ok=not push)
        except BrokerError as e:
            outcome(sess, ev or event_for(sess, req, again=not push), login_problem(sess, e))
            return send_text(h, f"{e}", 502)
        if resp.status >= 400:
            # A fetch's later rounds: the fetch's event. A push's ref advertisement in scope: one of its own.
            return relay_error(h, sess, resp, ev or event_for(sess, req, again=not push))
        relay_response(h, resp)

    if not push:
        req.actions = ["github:fetch"]
        info = {} if sess.in_scope(("gh", repo)) else repo_info(sess, repo)
        if info.get("missing"):
            # GitHub would answer "not found" whatever the user said, so nobody is asked.
            who = gh_login_of(sess)
            req.display += f" (not found as {who})"
            if check(sess, req, ask=False)[0]:  # in scope since the lookup: GitHub says it
                return forward()
            return send_text(h, f"github.com/{repo}: not found as {who} (GitHub answers 404: no such repository, "
                                "or the account can't see it), so the user wasn't asked. Check the name.", 404)
        if info.get("private") is False:
            req.actions, req.targets = ["github:fetch public"], []
        if method == "POST":
            # Checked (and logged) at the ref advertisement; the negotiation rounds follow it.
            if evaluate(sess, req)[0] != "allow" and not recently_allowed(sess, req):
                return send_text(h, f"fetch of {repo} not allowed")
            return forward()
    elif method == "GET":
        # The ref advertisement before a push: only the repository's scope matters here; the ref
        # updates themselves are checked when they come (POST).
        if sess.in_scope(("gh", repo)):
            return forward()
        req.display += " (before a push)"
    else:
        return handle_push(h, sess, req, repo, upath, body)
    # Approved once, a push's ref advertisement also lets the push itself through.
    ok, ev = check(sess, req, extra={"once_window": 120} if push else None)
    if not ok:
        return send_text(h, rejected_msg(req, ev))
    forward(ev)


def handle_push(h, sess, req, repo, upath, body):
    try:
        data = gitwire.push_data(body, h.headers.get("Content-Encoding", "").lower() == "gzip")
        cmds, caps, _, offset = gitwire.parse_push(data)
    except (BrokerError, ValueError, zlib.error) as e:
        return send_text(h, f"couldn't read the push: {e}")
    default = repo_info(sess, repo).get("default_branch")
    kinds = [gitwire.ref_kind(o, n, r, default) for o, n, r in cmds]
    asked = []

    def is_ancestor(a, b):
        if len(asked) >= 20:
            return False
        asked.append(b)
        return gh_query(sess, ["api", f"repos/{repo}/compare/{a}...{b}", "--jq", ".status"]) in ("ahead\n", "identical\n")

    # A branch update that isn't a fast-forward (git push --force or --force-with-lease) is its own action.
    # The pack is read only when there's such an update to check: it holds every object, inflated.
    updates = [(o, n, r) for o, n, r in cmds if o != gitwire.ZERO and n != gitwire.ZERO and r.startswith("refs/heads/")]
    commits = None
    if updates:
        try:
            commits = gitwire.pack_commits(data[offset:])
        except (IndexError, ValueError, zlib.error):
            pass
    force = [r for o, n, r in updates if not gitwire.fast_forward(o, n, commits, is_ancestor)]
    if force:
        kinds.append("push force")
    req.actions = list(dict.fromkeys("github:" + k for k in kinds)) or ["github:push"]
    req.display = f"git push {'--force ' if force else ''}github.com/{repo} " + " ".join(r for _, _, r in cmds)
    reply = gitwire.PushReply(h, caps)
    ok, ev = check(sess, req, reply.waiting)
    if not ok:
        msg = f"push rejected ({ev['decision']}): {ev['reason']}"
        if not reply.band and not reply.started:
            return send_text(h, msg)
        reply.message(msg)
        return reply.report([(r, msg) for _, _, r in cmds])
    try:
        conn, resp = upstream_request(sess, "POST", upath, body, h, gzip_ok=False)
    except BrokerError as e:
        msg = f"{e}. " + outcome(sess, ev, login_problem(sess, e))
        if not reply.band and not reply.started:
            return send_text(h, msg, 502)
        reply.message(msg)
        return reply.report([(r, "the broker has no token for the account") for _, _, r in cmds])
    if resp.status != 200:
        return relay_error(h, sess, resp, ev, reply.started)
    relay_push(h, sess, ev, resp, reply)


def ssh_aliases():
    """github-* host aliases in the host's ~/.ssh/config (remotes like github-work:org/repo)."""
    try:
        text = (Path.home() / ".ssh/config").read_text()
    except OSError:
        return []
    return [a for line in text.splitlines() if line.strip().lower().startswith("host ")
            for a in line.split()[1:] if a.startswith("github-")]


class GithubProvider(Provider):
    name = "github"
    description = "git fetch and push to github.com remotes, with the gh account's token"
    guide = "docs/guides.md#github"
    routes = [("GET", "/git/github/", handle), ("POST", "/git/github/", handle)]
    requires = ["gh"]  # the token is the gh account's: no account, no GitHub remotes

    def configure(self, sess, cfg, reg, out):
        prefixes = ["https://github.com/", "git@github.com:", "github.com:", "ssh://git@github.com/"]
        for a in ssh_aliases():
            prefixes += [f"git@{a}:", f"{a}:", f"ssh://git@{a}/"]
        out["git_config"] += [["url.{forward}github/.insteadOf", p] for p in prefixes]
        out["context"].append("git fetch and push to github.com go through the broker (no token in the pod); "
                              "pushes are checked per ref (e.g. branches but not the default branch).")
        # A token without the workflow scope: GitHub refuses pushes that touch workflow files,
        # which the agent can't fix. Only a classic token says its scopes; a fine-grained one isn't asked about.
        if any(sess.at_least(("gh", v), "write") for v in sess.entries("gh")):
            have = token_scopes(gh_user(sess))
            if have is not None and "workflow" not in have:
                out["context"].append(
                    f"Pushes that add, change or delete files under .github/workflows/ will be refused by GitHub (the "
                    f"token for {gh_login_of(sess) or gh_user(sess)} lacks the workflow scope); if that happens, stop "
                    f"and tell the user rather than working around it.")
        return True


provider(GithubProvider())
# In gh's levels: a fetch at the lowest, so any entry allows it (it only reads into the pod's own
# clone), and a public repository's, which has no target, always; pushes like gh's write and maintain.
level_actions("gh", "read", ["github:fetch", "github:fetch public"])
level_actions("gh", "write", ["github:push branch", "github:push force"])
level_actions("gh", "maintain", ["github:push default-branch", "github:push tag", "github:push delete"])
