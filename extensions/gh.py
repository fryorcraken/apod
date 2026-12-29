"""gh provider: the pod's gh is a shim; the broker runs the real gh on the host as one of the
host's gh accounts, in an empty directory with a config and home of its own, after classifying
the command line into actions ("gh:pr create", "gh:api GET /repos/{repo}/pulls",
"gh:graphql mutation addComment") and targets (repositories, owners, projects).

gh:@public, in every pod's scope unless [gh] public = false: a public repository that no other
gh: entry covers is at read, for gh, gh api, gh-api and git fetches alike. Its visibility is
looked up as the account sees it (cached five minutes); internal and private ones, and one the
lookup fails for, aren't covered.

gh secret set arrives sealed: the shim encrypts the values in the pod with the public key of where
they go (crypto_box_seal, as gh does) and sends the names and ciphertext; the broker PUTs them
through gh api once the request is allowed, and refuses one that isn't sealed."""
import base64
import fnmatch
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
from pathlib import Path

from api import (BDIR, HARD_DENY, LOCK, SHIM, BrokerError, Provider, Request, check, now, outcome, provider,
                 read_body, rejected_msg, scope_kind, waiting_msg)

# Never allowed, whatever the role or grants say: these would hand out credentials, change the
# broker's own gh, open things on the host, or need the pod's local git (the shim does those).
GH_HARD_DENY = ["auth *", "extension *", "alias *", "config *", "ssh-key *", "gpg-key *",
             "codespace *", "browse", "repo deploy-key add", "pr checkout", "repo clone",
             "repo set-default", "run download", "release download", "gist clone",
             "graphql subscription *"]
# Commands that act on one repository (-R, or the pod's current repository).
REPO_GROUPS = {"pr", "issue", "run", "workflow", "release", "label", "cache", "ruleset",
               "secret", "variable", "attestation"}
# pr commands whose PR argument defaults to the current branch.
SELECTOR_CMDS = {"pr view", "pr checks", "pr diff", "pr edit", "pr comment", "pr merge", "pr ready",
                 "pr close", "pr reopen", "pr review", "pr update-branch", "pr lock", "pr unlock",
                 "pr revert"}
# Flags that make a command more powerful; each adds the action "<command> --<flag>".
SENSITIVE = {"pr merge": ["admin"], "repo create": ["public"], "repo edit": ["visibility"],
             "issue edit": ["add-project", "remove-project"], "pr edit": ["add-project", "remove-project"]}
# Arguments that name local files without being typed "file" in gh's help: positionals from this
# index on, and string flags. Their contents come from the pod, like --body-file.
POSITIONAL_FILES = {"gist create": 0, "release create": 1, "release upload": 1, "release verify-asset": 1,
                    "attestation verify": 0}
PATH_FLAGS = {"gist edit": ["add"], "attestation verify": ["bundle", "custom-trusted-root"],
              "attestation trusted-root": ["tuf-root"]}
NODE_ID = re.compile(r"^(?:[A-Z]{1,8}_[A-Za-z0-9_-]{6,}|MD[A-Za-z0-9+/]{6,}={0,2})$")
GH_URL = re.compile(r"https?://(?:www\.)?github\.com/([^/\s?#]+)(?:/([^/\s?#]+))?(?:/([^/\s?#]+))?(?:/([^/\s?#]+))?")
# Flags whose values are prose (titles, bodies, notes): a link in them is something the text
# mentions, not something the command acts on, so it's not a target.
TEXT_FLAGS = {"body", "title", "subject", "message", "notes", "description", "desc", "readme", "comment",
              "name", "homepage", "field", "raw-field", "jq", "template", "query", "search"}
NOT_OWNERS = {"orgs", "users", "settings", "marketplace", "sponsors", "notifications", "apps",
              "features", "enterprise", "enterprises", "topics", "collections", "search", "login",
              "new", "organizations", "explore", "codespaces", "pulls", "issues"}



def gh_bin():
    return os.environ.get("APOD_GH_BIN") or shutil.which("gh") or "gh"


def gh_env(token=None, tty=0, repo=None):
    """Environment for the real gh: an empty config dir and home of the broker's own (no host
    aliases, extensions or git config), no prompts, editors, pagers or browsers."""
    home = BDIR / "home"
    (home / "gh").mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home),
        "LANG": os.environ.get("LANG", "C.UTF-8"), "GH_CONFIG_DIR": str(home / "gh"),
        "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local/state"), "XDG_DATA_HOME": str(home / ".local/share"),
        "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
        "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1", "GH_SPINNER_DISABLED": "1",
        "GH_PAGER": "cat", "PAGER": "cat", "GH_EDITOR": "false", "EDITOR": "false",
        "VISUAL": "false", "GIT_EDITOR": "false", "GH_BROWSER": "false", "BROWSER": "false",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
    }
    if token:
        env["GH_TOKEN"] = token
    if tty:
        env["GH_FORCE_TTY"] = str(tty)
        env["CLICOLOR_FORCE"] = "1"
    if repo:
        env["GH_REPO"] = repo
    return env


_tokens = {}


def token_for(user):
    """The host gh's token for a GitHub account (the active account when user is empty)."""
    t, ts = _tokens.get(user, (None, 0))
    if t and now() - ts < 300:
        return t
    env = dict(os.environ)
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    cmd = [gh_bin(), "auth", "token", "--hostname", "github.com"] + (["--user", user] if user else [])
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)
    t = r.stdout.strip()
    if r.returncode or not t:
        raise BrokerError(f"no gh login on the host for {user or 'the active account'} "
                          f"({r.stderr.strip() or 'gh auth token failed'}); run gh auth login on the host")
    _tokens[user] = (t, now())
    return t


def gh_user(sess):
    return (sess.cfg.get("gh") or {}).get("user", "")


def gh_login_of(sess):
    """The GitHub login a pod acts as."""
    return (sess.cfg.get("gh") or {}).get("login", "")


def gh_run(sess, args, timeout=30):
    """Run gh on the broker's own behalf (lookups): the finished process, or None if gh couldn't
    run (no token, timed out)."""
    try:
        return subprocess.run([gh_bin(), *args], capture_output=True, text=True, timeout=timeout,
                              env=gh_env(token_for(gh_user(sess))), cwd=BDIR / "home",
                              stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, BrokerError):
        return None


def gh_query(sess, args, timeout=30):
    """gh_run's stdout, or None if gh failed."""
    r = gh_run(sess, args, timeout)
    return r.stdout if r is not None and r.returncode == 0 else None


_repo_info = {}


def repo_info(sess, repo):
    """A repository's default branch, visibility and the account's role on it (permissions: admin,
    maintain, push, triage, pull), as the session's account sees it; cached for
    five minutes, so a repository made private or a renamed default branch is seen soon.
    {"missing": True} when GitHub answers 404 (no such repository, or the account can't see it;
    not cached, so one created since is seen at once); {} when GitHub couldn't be asked."""
    key = (gh_user(sess), repo)
    info, ts = _repo_info.get(key, (None, 0))
    if info is None or now() - ts > 300:
        r = gh_run(sess, ["api", f"repos/{repo}", "--jq", "{default_branch, private, visibility, permissions}"])
        if r is None or r.returncode:
            # gh: "gh: Not Found (HTTP 404)", or "gh: HTTP 404" when the body has no message
            return {"missing": True} if r is not None and re.search(r"\bHTTP 404\b", r.stderr) else {}
        try:
            info = json.loads(r.stdout)
        except ValueError:
            return {}
        if not isinstance(info, dict):
            return {}
        _repo_info[key] = (info, now())
    return info


def repo_public(sess, repo):
    """Whether GitHub says the repository is public (not private, not internal). A lookup that
    failed says no."""
    info = repo_info(sess, repo)
    return info.get("private") is False and info.get("visibility", "public") in ("public", None)


# A role on a repository beyond what anyone has: with one, the account's reads there show more than
# the public sees (draft releases, Actions variables, webhooks, invitations, security alerts).
ROLES_BEYOND_READ = ("admin", "maintain", "push", "triage")


def public_to_anyone(sess, repo):
    """Whether the account reads the repository as anyone would: it's public, and the account has
    no role on it beyond pull. A lookup that failed, or that doesn't say the role, says no."""
    perms = repo_info(sess, repo).get("permissions")
    return repo_public(sess, repo) and isinstance(perms, dict) and not any(perms.get(k) for k in ROLES_BEYOND_READ)


# ---------------------------------------------------------------------------------------------
# GitHub's refusals of requests the broker let through

# What a classic token's scope covers besides itself.
SCOPE_COVERS = {"repo": {"repo:status", "repo_deployment", "public_repo", "repo:invite", "security_events"},
                "user": {"read:user", "user:email", "user:follow"}, "project": {"read:project"}}
SSO_URL = re.compile(r"https://github\.com/(?:orgs/[\w.-]+/)?sso[\w/.?=&%-]*")
# The scopes the broker suggests adding to a token: what gh and pushes ordinarily need. Others
# (admin:*, delete_repo, write:org...) are the user's to weigh, and a pod could have GitHub echo a
# message that names one, so they're never suggested.
GRANTABLE = {"workflow", "repo", "public_repo", "read:org", "gist", "project", "read:project", "read:packages",
             "write:packages", "read:discussion", "write:discussion", "notifications", "read:user", "user:email"}


def scopes_cover(have, scope):
    """Whether a classic token's scopes include SCOPE (admin:org covers write:org and read:org)."""
    for h in have:
        kind = h.split(":", 1)[1] if ":" in h else ""
        if h == scope or scope in SCOPE_COVERS.get(h, ()) or \
                h.startswith("admin:") and scope in (f"write:{kind}", f"read:{kind}") or \
                h.startswith("write:") and scope == f"read:{kind}":
            return True
    return False


def scope_list(v):
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def refresh_cmd(user, scope):
    """The host command that adds a scope to an account's gh token (gh auth refresh acts on the active account)."""
    return f"gh auth switch -h github.com -u {user} && gh auth refresh -h github.com -s {scope}"


def github_refusal(sess, text, headers=None, status=None):
    """A refusal GitHub gave a request the broker let through, recognised in what it said (git's
    remote messages and ref errors, gh's error, an API response's body) and, for the API, its
    headers: a dict for outcome() (by, refused, cause, fix, where, then, pod_can_fix), or None.

    The text is partly the pod's (GitHub echoes names, paths and GraphQL strings in its errors),
    so a scope the text says the token lacks counts only when the token's own scopes (GET /user)
    confirm it, and only scopes in GRANTABLE are ever suggested; headers are GitHub's alone."""
    user = gh_user(sess)
    login = gh_login_of(sess) or user or "the account"
    h = {k.lower(): v for k, v in (headers or [])}
    then = "tell the agent to retry it"
    token_then = then + " (the broker reads the account's token again)"

    def host(refused, cause, fix, where="host"):
        _tokens.pop(user, None)  # what the user changes about the token counts from the next request
        _scopes.pop(user, None)
        return {"by": "GitHub", "refused": refused, "cause": cause, "fix": fix, "where": where,
                "then": token_then, "pod_can_fix": False}

    sso = h.get("x-github-sso", "")
    # GitHub's own wording, not any SAML or SSO: the text echoes the pod's names and titles.
    if sso.startswith("required") or re.search(r"organization SAML enforcement|has enabled or enforced SAML SSO", text):
        m = SSO_URL.search(sso) or SSO_URL.search(text)
        return host("sso", f"the host's token for {login} isn't authorised for the organisation's SAML single sign-on",
                    f"open {m.group(0)} signed in as {login} and authorise the token" if m else
                    f"authorise {login}'s gh token for the organisation's SSO on GitHub (Settings, Applications, "
                    f"GitHub CLI), or run gh auth refresh -h github.com as {user} on the host", "github")
    missing = None
    have = scope_list(h.get("x-oauth-scopes")) if "x-oauth-scopes" in h else None
    accepted = scope_list(h.get("x-accepted-oauth-scopes"))
    if status in (403, 404) and have is not None and accepted and not any(scopes_cover(have, a) for a in accepted):
        missing = accepted[0]
    m = re.search(r"without `?(workflow)`? scope|the \"?(workflow)\"? scope|missing required scopes? \[?'?([a-z_:]+)"
                  r"|requires one of the following scopes: \[\s*'?([a-z_:]+)|needs the \"([a-z_:]+)\" scope"
                  r"|gh auth refresh -h \S+ -s ([a-z_:]+)|gh auth refresh -s ([a-z_:]+)", text)
    if m and not missing:
        said = next(g for g in m.groups() if g)
        mine = token_scopes(user)
        if mine is not None and not scopes_cover(mine, said):
            missing = said
    if missing and missing in GRANTABLE:
        if missing == "workflow":
            return host("workflow-scope", f"the host's token for {login} lacks the `workflow` scope, which GitHub "
                        f"requires to add, change or delete files under .github/workflows/", refresh_cmd(user, "workflow"))
        return host("token-scope", f"the host's token for {login} lacks the `{missing}` scope, which this needs",
                    refresh_cmd(user, missing))
    if missing:
        return None  # a scope the broker doesn't suggest: GitHub's message says which
    if status == 401 or re.search(r"Bad credentials|Invalid username or (?:password|token)|Authentication failed", text):
        return host("bad-credentials", f"GitHub doesn't accept the host's token for {login} (expired or revoked?)",
                    f"gh auth login -h github.com (signing in as {login})")
    m = re.search(r"Permission to ([\w.-]+/[\w.-]+?)(?:\.git)? denied to ([\w-]+)", text)
    if m or re.search(r"Write access to repository not granted", text):
        repo, who = (m.group(1), m.group(2)) if m else ("the repository", login)
        return {"by": "GitHub", "refused": "no-access", "cause": f"{who} can't write to {repo} on GitHub",
                "fix": f"give {who} write access to {repo} on GitHub, or launch the pod with another --gh-user",
                "where": "github", "then": then, "pod_can_fix": False}
    if re.search(r"Resource not accessible by (?:integration|personal access token)", text):
        return host("token-access", f"the host's token for {login} doesn't have the permission this needs (a "
                    f"fine-grained token's repositories and permissions, or a GitHub App's)",
                    f"grant that permission to {login}'s token on GitHub (Settings, Developer settings), or "
                    f"log the host's gh in again with gh auth login", "github")
    if re.search(r"GH006|Protected branch update failed", text):
        return {"by": "GitHub", "refused": "protected-branch", "cause": "the branch is protected on GitHub",
                "fix": "push to another branch and open a pull request", "where": "pod", "pod_can_fix": True}
    if re.search(r"GH0(?:09|13)|push protection|secret scanning", text) and re.search(r"secret", text, re.I):
        return {"by": "GitHub", "refused": "secret-detected",
                "cause": "GitHub's push protection found a secret in the pushed commits",
                "fix": "remove the secret from those commits (amend or rebase them), then push again",
                "where": "pod", "pod_can_fix": True}
    if re.search(r"GH013|[Rr]epository rule violations", text):
        return {"by": "GitHub", "refused": "repository-rules", "cause": "the push breaks the repository's rules on GitHub",
                "fix": "do what the rules GitHub lists ask (a pull request, signed commits, ...)", "where": "pod",
                "pod_can_fix": True}
    if re.search(r"(?:API )?rate limit exceeded", text, re.I):
        return {"by": "GitHub", "refused": "rate-limit", "cause": "GitHub's rate limit for the account is used up",
                "fix": "wait until it resets, then retry", "where": "pod", "pod_can_fix": True}
    return None


def login_problem(sess, err):
    """The host's gh has no token for the account: only the user can log it in."""
    user = gh_user(sess)
    return {"by": "the host", "refused": "no-login", "cause": f"the host's gh has no login for {user or 'the account'}",
            "detail": str(err), "fix": "gh auth login -h github.com" + (f" (as {user})" if user else ""), "where": "host",
            "then": "tell the agent to retry it", "pod_can_fix": False}


_scopes = {}


def token_scopes(user):
    """A classic token's scopes (GET /user's X-OAuth-Scopes), or None when GitHub doesn't say (a
    fine-grained token) or couldn't be asked; cached for five minutes."""
    got, ts = _scopes.get(user, (None, 0))
    if ts and now() - ts < 300:
        return got
    try:
        r = subprocess.run([gh_bin(), "api", "user", "--include"], capture_output=True, text=True, timeout=30,
                           env=gh_env(token_for(user)), cwd=BDIR / "home", stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError, BrokerError):
        return None
    got = None
    if r.returncode == 0:
        for line in r.stdout.replace("\r", "").split("\n\n", 1)[0].splitlines():
            k, _, v = line.partition(":")
            if k.strip().lower() == "x-oauth-scopes":
                got = scope_list(v)
    _scopes[user] = (got, now())
    return got


_project_titles = {}


def project_numbers(sess, owner):
    """{title, lowercase: number} of an owner's boards, as the account sees them; cached for five
    minutes (a failed lookup isn't)."""
    key = (gh_user(sess), owner)
    ts, titles = _project_titles.get(key, (0, None))
    if titles is None or now() - ts > 300:
        out = gh_query(sess, ["project", "list", "--owner", owner, "--format", "json", "--limit", "1000"])
        try:
            titles = {p["title"].lower(): p["number"] for p in json.loads(out or "")["projects"]}
        except (ValueError, KeyError, TypeError, AttributeError):
            return {}
        _project_titles[key] = (now(), titles)
    return titles


def titled_projects(sess, owner, login, names):
    """The boards gh --add-project/--remove-project names by title, as targets: the repository
    owner's or the account's, each that has the title (gh may take either); a title found in
    neither is an unscoped target, so it asks."""
    out = []
    for n in names:
        found = [("gh-project", f"{o}/{num}".lower()) for o in dict.fromkeys([owner, login]) if o
                 for num in [project_numbers(sess, o).get(n.lower())] if num is not None]
        out += found or [("unscoped", f"a project titled {n!r} (not found among {owner}'s or {login}'s)")]
    return out


# ---------------------------------------------------------------------------------------------
# gh command lines

class Spec:
    def __init__(self):
        self.subs, self.flags, self.short, self.canon = set(), {}, {}, None


_specs = {}


def spec(path):
    """Commands and flags of gh <path>, read from its --help (None if there's no such command)."""
    key = tuple(path)
    if key in _specs:
        return _specs[key]
    try:
        r = subprocess.run([gh_bin(), *path, "--help"], capture_output=True, text=True, timeout=20,
                           env=gh_env(), cwd=BDIR / "home", stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode:
        _specs[key] = None
        return None
    _specs[key] = s = parse_help(r.stdout, path)
    return s


def parse_help(text, path):
    """The Spec of gh <path>, from the text of its --help."""
    s, section = Spec(), None
    for line in text.splitlines():
        if line and not line[0].isspace():
            section = line.strip()
            continue
        if section == "USAGE" and s.canon is None:
            m = re.match(r"\s+gh((?: [a-z][\w-]*)*)", line)
            if m:
                s.canon = m.group(1).split()
        elif section and section.endswith("COMMANDS"):
            m = re.match(r"\s+([\w-]+):\s", line)
            if m:
                s.subs.add(m.group(1))
        elif section in ("FLAGS", "INHERITED FLAGS"):
            # "-t, --title string": a flag that takes a value (named string). One that doesn't shows no
            # name: a boolean ("--draft", "--draft[=true|false]" since gh 2.104), or a flag whose value
            # is optional ('--commit string[="last"]': its value comes only as --commit=SHA).
            m = re.match(r"\s+(?:-(\w), )?--([\w-]+)(?: (\S+?))?(\[=[^\]]*\])?(?:\s{2,}|$)", line)
            if m:
                s.flags[m.group(2)] = None if m.group(4) else m.group(3)
                if m.group(1):
                    s.short[m.group(1)] = m.group(2)
    if "help" not in s.flags:
        # Every gh command lists --help. Without it, gh lists its flags in a layout this doesn't
        # read, and the flags it misses would go to gh unchecked: with -d unknown, gh's -d -R in
        # `-dR OWNER/REPO` hides the repository from the scope check.
        raise BrokerError(f"`{' '.join(['gh', *path, '--help'])}` lists the flags in a layout the broker doesn't "
                          f"read (a newer gh?), so it can't check them: it refuses gh until apod reads it")
    if s.canon is None:
        s.canon = list(path)
    return s


def takes_value(s, tok):
    if tok.startswith("--"):
        return "=" not in tok and bool(s.flags.get(tok[2:]))
    long = s.short.get(tok[1:2])
    return len(tok) == 2 and bool(long and s.flags.get(long))


def parse_flags(s, toks):
    """[(name, value or None)] and positionals. Unknown flags keep their leading dashes."""
    flags, pos, i = [], [], 0
    while i < len(toks):
        t = toks[i]
        if t == "--":
            pos += toks[i + 1:]
            break
        if t.startswith("--") and len(t) > 2:
            name, eq, val = t[2:].partition("=")
            if name not in s.flags:
                flags.append(("--" + name, val if eq else None))
            elif eq:
                flags.append((name, val))
            elif s.flags[name]:
                if i + 1 >= len(toks):
                    raise BrokerError(f"flag needs an argument: --{name}")
                flags.append((name, toks[i + 1]))
                i += 1
            else:
                flags.append((name, None))
        elif t.startswith("-") and len(t) > 1:
            j = 1
            while j < len(t):
                long = s.short.get(t[j])
                if long is None:
                    flags.append(("-" + t[j:], None))
                    break
                if s.flags.get(long):
                    rest = t[j + 1:]
                    if rest:
                        val = rest[1:] if rest.startswith("=") else rest
                    elif i + 1 < len(toks):
                        val = toks[i + 1]
                        i += 1
                    else:
                        raise BrokerError(f"flag needs an argument: -{t[j]}")
                    flags.append((long, val))
                    break
                flags.append((long, None))
                j += 1
        else:
            pos.append(t)
        i += 1
    return flags, pos


def parse_gh(argv):
    """-> (canonical command path, spec, flags, positionals)."""
    path, s, i, pre = [], spec([]), 0, []
    if s is None:
        raise BrokerError("gh isn't working on the host (gh --help failed)")
    while s.subs:
        j = i
        while j < len(argv) and argv[j].startswith("-") and argv[j] != "--":
            j += 2 if takes_value(s, argv[j]) else 1
        if j >= len(argv) or argv[j] == "--":
            break
        cand = path + [argv[j]]
        s2 = spec(cand)
        if s2 is None:
            raise BrokerError(f"unknown command: gh {' '.join(cand)}")
        pre += argv[i:j]
        path, s, i = s2.canon, s2, j + 1
    if not path:
        raise BrokerError("no gh command given")
    flags, pos = parse_flags(s, pre + argv[i:])
    return path, s, flags, pos


def rebuild(path, flags, pos):
    out = list(path)
    for n, v in flags:
        if n.startswith("-"):
            out.append(n if v is None else f"{n}={v}")
        else:
            out.append(f"--{n}" if v is None else f"--{n}={v}")
    if any(p.startswith("-") for p in pos):
        out.append("--")
    return out + list(pos)


def opt(flags, name):
    vals = [v for n, v in flags if n == name]
    return vals[-1] if vals else None


def optall(flags, name):
    return [v for n, v in flags if n == name]


def has(flags, name):
    return any(n == name and v not in ("false", "0") for n, v in flags)


def norm_repo(s):
    s = s.strip()
    m = re.match(r"^(?:https?://)?(?:www\.)?github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$", s)
    if m:
        return f"{m.group(1)}/{m.group(2)}".lower()
    parts = s.split("/")
    if len(parts) == 3:
        if parts[0].lower() != "github.com":
            raise BrokerError(f"only github.com is supported, not {parts[0]}")
        parts = parts[1:]
    if len(parts) == 2 and all(parts):
        return f"{parts[0]}/{parts[1].removesuffix('.git')}".lower()
    raise BrokerError(f"not a repository: {s} (expected OWNER/REPO)")


def url_targets(values):
    out = []
    for v in values:
        for m in GH_URL.finditer(v or ""):
            a, b, c, d = m.groups()
            if a in ("orgs", "users") and b and c == "projects" and d and d.isdigit():
                out.append(("gh-project", f"{b}/{d}".lower()))
            elif a.lower() not in NOT_OWNERS and b:
                out.append(("gh", f"{a}/{b.removesuffix('.git')}".lower()))
    return out


# A gh search's flags that aren't put in its query (output, paging), and the query's terms that
# limit it to repositories or owners. GitHub takes any of those terms (and --repo and --owner).
SEARCH_OUTPUT_FLAGS = {"json", "jq", "template", "web", "limit", "order", "sort"}
SEARCH_WITHIN = {"repo", "org", "user", "owner"}
GH_NAME = re.compile(r"[a-z0-9_.-]+")


def search_targets(kind, flags, pos, login):
    """What a gh search of KIND reaches: ("gh-search-in", R) for each repository or owner
    it's limited to, by --repo and --owner or by repo:, org: and user: terms in its query (GitHub
    takes any of them, so each must be in scope); else ("gh-search", "*"), across GitHub. Also
    across GitHub: a query that could reach past them (OR or NOT, in any letter case, or
    parentheses), and a repository or owner that isn't a plain name. An excluded term (-repo:R)
    limits nothing. --owner @me (and user:@me) is the account's login."""
    within, across = [], False

    def add(v, repo):
        nonlocal across
        v = login if v == "@me" else v
        parts = v.split("/")
        if len(parts) == (2 if repo else 1) and all(GH_NAME.fullmatch(x) for x in parts):
            within.append(("gh-search-in", v))
        else:
            across = True
    for r in optall(flags, "repo"):
        add(r.strip().lower().removesuffix(".git"), True)
    for o in optall(flags, "owner"):
        add(o.strip().lower(), False)
    text = pos + [v for n, v in flags if v and n not in SEARCH_OUTPUT_FLAGS | {"repo", "owner"}]
    for w in " ".join(text).replace('"', "").lower().split():  # repo:"R" is repo:R
        if w in ("or", "not") or "(" in w or ")" in w:
            across = True
            continue
        q, colon, v = w.partition(":")
        if not colon or q in {f"-{t}" for t in SEARCH_WITHIN}:
            continue
        if q in SEARCH_WITHIN:
            for x in v.split(","):
                add(x, q == "repo")
        elif q.endswith(tuple(SEARCH_WITHIN)):  # a form of those terms we don't know: not limited
            across = True
    return [("gh-search", "*")] if across or not within else within


def write_file(work, files, key, n):
    """Write a file the shim sent (keyed by the path as the agent gave it) into the request's
    work dir; returns its path there."""
    if key not in files:
        raise BrokerError(f"file not found in the pod: {key}")
    d = work / f"f{n}"
    d.mkdir()
    name = re.sub(r"[^\w.+-]", "_", Path(key).name)
    p = d / (name if name not in ("", ".", "..") else "file")
    p.write_bytes(files[key])
    return str(p)


def classify_gh(sess, argv, ctx, files, stdin, work, sealed=None):
    req = Request("gh", shlex.join(["gh", *argv]))
    head = argv[:argv.index("--")] if "--" in argv else argv
    # Help only when the command line is nothing but words and -h/--help: gh would take a -h that
    # follows a flag as that flag's value (--title -h) and run the command.
    if not argv or argv[0] in ("help", "--version", "version") or (
            {"--help", "-h"} & set(head) and all(a in ("-h", "--help") or not a.startswith("-") for a in head)):
        req.help, req.argv = True, argv
        return req
    path, s, flags, pos = parse_gh(argv)
    if s.subs:  # a command group without a subcommand: gh prints its help
        req.help, req.argv = True, argv
        return req
    cmd = " ".join(path)
    group, sub = path[0], (path[1] if len(path) > 1 else "")
    req.actions = [cmd] + [f"{cmd} --{f}" for f in SENSITIVE.get(cmd, []) if has(flags, f)]
    login = gh_login_of(sess).lower()

    # Files: flags of type "file", and release assets, come from what the shim sent.
    n = itertools.count()
    for i, (name, v) in enumerate(flags):
        if s.flags.get(name) == "file" and v is not None:
            flags[i] = (name, v if v == "-" else write_file(work, files, v, next(n)))
    for i, (name, v) in enumerate(flags):
        if name in PATH_FLAGS.get(cmd, []) and v not in (None, "-"):
            flags[i] = (name, write_file(work, files, v, next(n)))
    if cmd in POSITIONAL_FILES:
        k = POSITIONAL_FILES[cmd]
        pos = pos[:k] + [p if p == "-" else write_file(work, files, p.split("#")[0], next(n)) +
                         ("#" + p.split("#", 1)[1] if "#" in p and cmd.startswith("release") else "")
                         for p in pos[k:]]

    repo_flag = opt(flags, "repo")
    base = norm_repo(repo_flag) if repo_flag and group != "project" else (ctx.get("repo") or None)
    if base:
        base = base.lower()
    req.repo = base
    # An organization's secrets and variables, and the user's own secrets, belong to an owner.
    owner_level = group in ("secret", "variable") and (opt(flags, "org") or (group == "secret" and has(flags, "user")))
    if owner_level:
        req.targets.append(("gh-owner", (opt(flags, "org") or login).lower()))
    elif group in REPO_GROUPS:
        if not base:
            raise BrokerError("no repository: run gh in a clone with a GitHub remote, or pass -R OWNER/REPO")
        req.targets.append(("gh", base))
    if cmd in SELECTOR_CMDS and not pos and ctx.get("branch"):
        pos = [ctx.get("head") or ctx["branch"]]
    if cmd == "pr create":
        for f in ("fill", "fill-first", "fill-verbose"):
            if has(flags, f):
                raise BrokerError(f"--{f} needs the pod's git history, which the broker can't see: pass --title and --body")
        if opt(flags, "head") is None and ctx.get("branch"):
            flags.append(("head", ctx.get("head") or ctx["branch"]))
    for f in ("add-project", "remove-project"):
        # Boards named by title: each checked as the board it is (looked up), at write.
        names = [x.strip() for v in optall(flags, f) if v for x in v.split(",") if x.strip()]
        if cmd in ("issue edit", "pr edit") and names and base:
            req.bind(f"{cmd} --{f}", titled_projects(sess, base.split("/")[0], login, names))
    if cmd == "issue transfer" and len(pos) > 1:
        req.targets.append(("gh", norm_repo(pos[1])))
    if group == "repo":
        if sub == "create":
            if not pos:
                raise BrokerError("gh repo create needs a name (OWNER/NAME or NAME) here")
            owner, _, name = pos[0].rpartition("/")
            owner = (owner or login).lower()
            req.targets.append(("gh-owner", owner))
            req.created = f"{owner}/{name}".lower()
            flags = [(k, v) for k, v in flags if k not in ("clone", "remote", "source", "push")]
        elif sub == "list":
            req.targets.append(("gh-owner", (pos[0] if pos else login).lower()))
        elif sub == "fork":
            src = norm_repo(pos[0]) if pos else base
            if not src:
                raise BrokerError("no repository to fork: pass OWNER/REPO")
            dest = (opt(flags, "org") or login).lower()
            req.targets += [("gh", src), ("gh-owner", dest)]  # checked at where it forks into
            req.created = f"{dest}/{(opt(flags, 'fork-name') or src.split('/')[1]).lower()}"
            flags = [(k, v) for k, v in flags if k not in ("clone", "remote", "remote-name")]
            flags += [("clone", "false"), ("remote", "false")]
            pos = [src] + pos[1:]
            req.notes.append(f"the fork isn't added as a git remote here: git remote add fork https://github.com/{req.created}")
        elif sub in ("gitignore", "license"):
            pass
        elif sub == "sync":
            req.targets.append(("gh", norm_repo(pos[0]) if pos else base))
            if opt(flags, "source"):
                req.targets.append(("gh", norm_repo(opt(flags, "source"))))
        else:
            r = norm_repo(pos[0]) if pos and sub in ("view", "edit", "delete", "archive", "unarchive") else base
            if not r:
                raise BrokerError("no repository: pass OWNER/REPO or -R OWNER/REPO")
            req.targets.append(("gh", r))
    elif group == "search":
        req.targets += search_targets(sub, flags, pos, login)
    elif group == "project":
        owner = opt(flags, "owner")
        owner = (login if owner in (None, "@me") else owner).lower()
        number = pos[0] if pos and pos[0].isdigit() else None
        if sub in ("list", "create"):
            req.targets.append(("gh-projects-of", owner))
        elif sub == "copy":
            src = opt(flags, "source-owner")
            src = (login if src in (None, "@me") else src).lower()
            req.targets.append(("gh-project", f"{src}/{number}"))
            tgt = opt(flags, "target-owner")
            # Copying needs admin where the copy goes; the source board only needs to be in scope.
            req.bind("project copy", [("gh-projects-of", (login if tgt in (None, "@me") else tgt).lower())])
        elif number:
            req.targets.append(("gh-project", f"{owner}/{number}"))
        if sub in ("link", "unlink") and repo_flag:
            req.targets.append(("gh", norm_repo(repo_flag if "/" in repo_flag else f"{owner}/{repo_flag}")))
        ids = [v for k in ("id", "project-id", "field-id") for v in optall(flags, k)]
        req.targets += resolve_nodes(sess, ids)
        if not req.targets:
            req.targets.append(("unscoped", f"{cmd} without a project"))
    elif group == "api":
        return classify_api(sess, req, flags, pos, ctx, files, stdin, work, n)
    elif group in ("gist", "status", "agent-task", "preview"):
        req.targets.append(("unscoped", cmd))
    if cmd == "variable set" and opt(flags, "org"):
        # As for a secret: checked at the organization and at each repository it's made visible to.
        org = opt(flags, "org")
        repos = [norm_repo(r if "/" in r else f"{org}/{r}")
                 for v in optall(flags, "repos") if v for r in (x.strip() for x in v.split(",")) if r]
        if repos:
            req.bind("variable set", list(req.targets) + [("gh", r) for r in repos])
        elif (opt(flags, "visibility") or "private").lower() != "selected":
            # all or private (gh's default): every such repository of the organization.
            req.bind("variable set", list(req.targets) + [("gh", f"{org.lower()}/*")])
    if cmd == "secret set":
        classify_secret_set(req, flags, pos, base, sealed)
    elif sealed is not None:
        raise BrokerError("sealed values are only for gh secret set")
    req.targets += url_targets(pos + [v for n, v in flags if v and n not in TEXT_FLAGS])
    req.targets = list(dict.fromkeys(req.targets))
    req.argv = rebuild(path, flags, pos)
    check_host_paths(req.argv, work)
    return req


SECRET_APPS = {"actions": "Actions", "agents": "Agents", "codespaces": "Codespaces", "dependabot": "Dependabot"}
SECRET_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def classify_secret_set(req, flags, pos, base, sealed):
    """gh secret set, its values sealed in the pod by the shim (the broker never sees them): the
    PUTs to make once it's allowed, in req.sealed. Each repository an organization or user secret
    is made available to is a target too."""
    if sealed is None:
        raise BrokerError("gh secret set needs the value sealed in the pod, which apod's gh does: "
                          "this request didn't come from it (or the pod's gh is out of date)")
    # gh never runs here, so a flag the host's gh doesn't know (an older gh: --no-repos-selected)
    # wouldn't fail as it would there, only be dropped: refuse it.
    unknown = [n for n, _ in flags if n.startswith("-")]
    if unknown:
        raise BrokerError(f"gh secret set: the host's gh doesn't know {', '.join(unknown)}")
    for f in ("body", "env-file", "no-store"):
        if opt(flags, f) is not None:
            raise BrokerError(f"gh secret set --{f} is handled by the pod's gh, not sent to the broker")
    values, key_id = (sealed.get("values"), sealed.get("key_id")) if isinstance(sealed, dict) else (None, None)
    if not (pos and isinstance(values, dict) and set(pos) == set(values) and isinstance(key_id, str)
            and all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9+/]+=*", v) for v in values.values())):
        raise BrokerError("gh secret set: the sealed values don't match the secret names")
    for name in pos:
        if not SECRET_NAME.match(name):
            raise BrokerError(f"not a secret name: {name} (letters, digits and _, not starting with a digit)")
    org, env, user = opt(flags, "org"), opt(flags, "env"), has(flags, "user")
    app = (opt(flags, "app") or ("codespaces" if user else "actions")).lower()
    if app not in SECRET_APPS:
        raise BrokerError(f"gh secret set --app: {app} isn't one of {', '.join(SECRET_APPS)}")
    if sum(map(bool, (org, env, user))) > 1:
        raise BrokerError("gh secret set: --org, --env and --user are each a different place")
    repos = [r.strip() for v in optall(flags, "repos") if v for r in v.split(",") if r.strip()]
    vis, none = (opt(flags, "visibility") or "").lower(), has(flags, "no-repos-selected")
    extra, where = {}, base
    if user:
        if app != "codespaces":
            raise BrokerError("a user secret is for codespaces only")
        if vis or none:
            raise BrokerError("--visibility and --no-repos-selected are for an organization secret")
        at = "user/codespaces/secrets"
        repos = [norm_repo(r) for r in repos]
        where = "your user"
    elif org:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", org):
            raise BrokerError(f"not an organization: {org}")
        at, where = f"orgs/{org.lower()}/{app}/secrets", org.lower()
        repos = [norm_repo(r if "/" in r else f"{org}/{r}") for r in repos]
        if repos or none:
            if vis not in ("", "selected"):
                raise BrokerError("--repos and --no-repos-selected need --visibility selected")
            vis = "selected"
        elif vis == "selected":  # as gh: which repositories, or none, must be said
            raise BrokerError("--visibility selected needs --repos or --no-repos-selected")
        if (vis or "private") not in ("all", "private", "selected"):
            raise BrokerError(f"--visibility: {vis} isn't one of all, private, selected")
        extra["visibility"] = vis or "private"
        if extra["visibility"] != "selected":  # all or private: every such repository of the organization
            req.bind("secret set", list(req.targets) + [("gh", f"{org.lower()}/*")])
    else:
        if repos or vis or none:
            raise BrokerError("--repos, --visibility and --no-repos-selected are for an organization or user secret")
        if env:
            if app != "actions":
                raise BrokerError("an environment secret is for actions only")
            at, where = f"repos/{base}/environments/{urllib.parse.quote(env, safe='')}/secrets", f"{base} environment {env}"
        else:
            at = f"repos/{base}/{app}/secrets"
    # The PUT paths are built here, not by gh: the current repository comes from the pod as it
    # is (a gh:OWNER pattern covers acme/w/../../orgs/x), so each must be a plain OWNER/REPO.
    for r in ([base] if not (org or user) else []) + repos:
        if not (r and _PLAIN_REPO.fullmatch(r) and not {".", ".."} & set(r.split("/"))):
            raise BrokerError(f"not a repository: {r} (expected OWNER/REPO)")
    if repos:  # checked where it's set and at each repository it's for
        req.bind("secret set", list(req.targets) + [("gh", r) for r in repos])
    req.sealed = {"puts": [(name, f"{at}/{name}", {"encrypted_value": values[name], "key_id": key_id, **extra})
                           for name in pos],
                  # Repositories only when named (or --no-repos-selected): an empty list would take
                  # an existing secret away from the repositories it's for.
                  "repos": repos, "selected": bool(repos) or (vis == "selected" and none),
                  "what": f"{SECRET_APPS[app]} secret", "where": where, "app": app}
    req.display += "  (values sealed in the pod)"


def set_secrets(sess, req, out):
    """Store the sealed secrets: one PUT each, the repositories they're for looked up by id."""
    plan, ids = req.sealed, []
    for r in plan["repos"]:
        got = (gh_query(sess, ["api", f"repos/{r}", "--jq", ".id"]) or "").strip()
        if not got.isdigit():
            out.msg(f"can't find the repository {r}")
            return 1
        ids.append(int(got))
    env, code = gh_env(token_for(gh_user(sess))), 0
    for name, path, body in plan["puts"]:
        if plan["selected"]:
            # Dependabot's API takes the ids as strings (as gh sends them), the others as numbers.
            body = dict(body, selected_repository_ids=[str(i) for i in ids] if plan.get("app") == "dependabot" else ids)
        try:
            r = subprocess.run([gh_bin(), "api", "-X", "PUT", path, "--input", "-"], input=json.dumps(body).encode(),
                               capture_output=True, env=env, cwd=BDIR / "home", timeout=60)
        except subprocess.TimeoutExpired:
            out.msg(f"setting {name} timed out")
            code = 1
            continue
        if r.returncode:
            out.data("err", r.stderr or f"setting {name} failed\n".encode())
            code = r.returncode
        else:
            out.data("err", f"✓ Set {plan['what']} {name} for {plan['where']}\n".encode())
    return code


def check_host_paths(argv, work):
    """Refuse arguments that name an existing host path: gh runs on the host, and a path the
    agent gives means a file in the pod (sent by the shim and rewritten above), never the host's."""
    for a in argv:
        for c in {a, a.partition("=")[2], a.partition("=@")[2], a.lstrip("@")}:
            if c and (c.startswith(("/", "~")) or "../" in c or c == "..") and not c.startswith(str(work) + "/"):
                if os.path.lexists(os.path.expanduser(c)) or "../" in c:
                    raise BrokerError(f"refers to a path on the host, which gh can't use here: {c}")


# ---------------------------------------------------------------------------------------------
# gh api: REST and GraphQL

def api_fields(flags, files, stdin):
    """gh api's -f/-F parameters as a dict (typed for -F, @file read from what the shim sent)."""
    params = {}
    for name, v in flags:
        if name not in ("field", "raw-field") or v is None:
            continue
        k, _, val = v.partition("=")
        if name == "field":
            if val.startswith("@"):
                src = val[1:]
                val = (stdin or b"" if src == "-" else files.get(src, b"")).decode("utf-8", "replace")
            elif val in ("true", "false"):
                val = val == "true"
            elif val == "null":
                val = None
            elif re.fullmatch(r"-?\d+", val):
                val = int(val)
        parts = [k.split("[", 1)[0]] + re.findall(r"\[([^\]]*)\]", k)
        cur = params
        for j, part in enumerate(parts):
            if j == len(parts) - 1:
                cur[part] = val
            elif parts[j + 1] == "":
                cur.setdefault(part, []).append(val)
                break
            else:
                cur = cur.setdefault(part, {})
    return params


def classify_api(sess, req, flags, pos, ctx, files, stdin, work, n):
    host = opt(flags, "hostname")
    if host not in (None, "github.com"):
        raise BrokerError(f"only github.com is supported, not {host}")
    if not pos:
        raise BrokerError("gh api needs an endpoint")
    endpoint = pos[0]
    params = api_fields(flags, files, stdin)
    inp = opt(flags, "input")
    method = (opt(flags, "method") or ("POST" if params or inp else "GET")).upper()
    # Files for -F key=@path and --input.
    for i, (name, v) in enumerate(flags):
        if name == "field" and v and "=@" in v:
            k, _, src = v.partition("=@")
            if src != "-":
                flags[i] = (name, f"{k}=@{write_file(work, files, src, next(n))}")
        if name == "input" and v and v != "-":
            flags[i] = (name, write_file(work, files, v, next(n)))
    req.argv = rebuild(["api"], flags, pos)
    check_host_paths(req.argv, work)
    owner, _, rname = (ctx.get("repo") or "/").partition("/")
    if endpoint == "graphql":
        body = None
        if inp:
            raw = stdin if inp == "-" else files.get(inp)
            try:
                body = json.loads(raw or b"")
            except ValueError:
                body = {}
            query, variables = body.get("query"), body.get("variables") or {}
        else:
            variables = dict(params)
            query = variables.pop("query", None)
            variables.pop("operationName", None)
        if not isinstance(query, str):
            raise BrokerError("gh api graphql needs a query (-f query=...)")
        classify_graphql(sess, req, query, variables)
        req.targets = list(dict.fromkeys(req.targets))
        return req
    path = endpoint
    if re.match(r"https?://", path):
        u = urllib.parse.urlparse(path)
        if u.hostname != "api.github.com":
            raise BrokerError(f"only api.github.com is supported, not {u.hostname}")
        path = u.path
    path = path.split("?")[0].lstrip("/")
    if path.rstrip("/").lower() == "graphql":
        # Only "gh api graphql" gets the query checked: /graphql as a REST path would skip that.
        raise BrokerError("use gh api graphql for GraphQL")
    path = path.replace("{owner}", owner).replace("{repo}", rname).replace("{branch}", ctx.get("branch") or "{branch}")
    if "{" in path and ("{owner}" in endpoint or "{repo}" in endpoint) and not ctx.get("repo"):
        raise BrokerError("{owner}/{repo} need a current repository: run in a clone or use the full path")
    return classify_rest(req, method, path)


def classify_rest(req, method, path):
    """A REST call (METHOD, path without the leading / or query): its action, "api METHOD
    /repos/{repo}/...", and its target, the repository or owner it names."""
    m = re.match(r"repos/([^/]+)/([^/]+)(/.*)?$", path)
    if m and "%" in m.group(1) + m.group(2):
        raise BrokerError("an encoded owner or repository name in an API path isn't supported")
    if m:
        req.targets.append(("gh", f"{m.group(1)}/{m.group(2)}".lower()))
        req.actions = [f"api {method} /repos/{{repo}}{m.group(3) or ''}"]
        return req
    m = re.match(r"(orgs|users)/([^/]+)(/.*)?$", path)
    if m and "%" in m.group(2):
        raise BrokerError("an encoded owner name in an API path isn't supported")
    if m:
        req.targets.append(("gh-owner", m.group(2).lower()))
        req.actions = [f"api {method} /{m.group(1)}/{{owner}}{m.group(3) or ''}"]
        return req
    req.actions = [f"api {method} /{path}"]
    return req


def gql_tokens(s):
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c in " \t\r\n,﻿":
            i += 1
        elif c == "#":
            while i < n and s[i] != "\n":
                i += 1
        elif s.startswith('"""', i):
            j = s.find('"""', i + 3)
            if j < 0:
                raise ValueError("unterminated block string")
            yield ("str", s[i + 3:j])
            i = j + 3
        elif c == '"':
            j = i + 1
            while j < n and s[j] != '"':
                j += 2 if s[j] == "\\" else 1
            yield ("str", json.loads(s[i:j + 1]))
            i = j + 1
        elif c.isalpha() or c == "_":
            j = i
            while j < n and (s[j].isalnum() or s[j] == "_"):
                j += 1
            yield ("name", s[i:j])
            i = j
        elif c == "$":
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] == "_"):
                j += 1
            yield ("var", s[i + 1:j])
            i = j
        elif c == "-" or c.isdigit():
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] in ".+-"):
                j += 1
            yield ("num", s[i:j])
            i = j
        elif s.startswith("...", i):
            yield ("p", "...")
            i += 3
        elif c in "{}()[]:=!@|&":
            yield ("p", c)
            i += 1
        else:
            raise ValueError(f"unexpected character {c!r}")


class GqlParser:
    """Just enough GraphQL to see each operation's top-level fields and their arguments."""

    def __init__(self, s):
        self.t, self.i = list(gql_tokens(s)), 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self, want=None):
        tok = self.peek()
        if tok[0] is None or (want and tok[1] != want):
            raise ValueError(f"expected {want or 'more'}, got {tok[1]}")
        self.i += 1
        return tok

    def skip_balanced(self, open_, close):
        depth = 0
        while True:
            k, v = self.take()
            if k == "p" and v == open_:
                depth += 1
            elif k == "p" and v == close:
                depth -= 1
                if depth == 0:
                    return

    def skip_directives(self):
        while self.peek() == ("p", "@"):
            self.take()
            self.take()
            if self.peek() == ("p", "("):
                self.skip_balanced("(", ")")

    def value(self):
        k, v = self.take()
        if k == "var":
            return ("var", v)
        if k == "p" and v == "[":
            out = []
            while self.peek() != ("p", "]"):
                out.append(self.value())
            self.take("]")
            return out
        if k == "p" and v == "{":
            out = {}
            while self.peek() != ("p", "}"):
                name = self.take()[1]
                self.take(":")
                out[name] = self.value()
            self.take("}")
            return out
        if k == "name":
            return {"true": True, "false": False, "null": None}.get(v, v)
        return v

    def selection(self):
        fields = []
        self.take("{")
        while self.peek() != ("p", "}"):
            if self.peek() == ("p", "..."):
                self.take()
                fields.append(("...", {}))
                if self.peek() == ("name", "on"):
                    self.take()
                    self.take()
                elif self.peek()[0] == "name":
                    self.take()
                self.skip_directives()
                if self.peek() == ("p", "{"):
                    self.skip_balanced("{", "}")
                continue
            name = self.take()[1]
            if self.peek() == ("p", ":"):
                self.take()
                name = self.take()[1]
            args = {}
            if self.peek() == ("p", "("):
                self.take()
                while self.peek() != ("p", ")"):
                    a = self.take()[1]
                    self.take(":")
                    args[a] = self.value()
                self.take(")")
            self.skip_directives()
            if self.peek() == ("p", "{"):
                self.skip_balanced("{", "}")
            fields.append((name, args))
        self.take("}")
        return fields

    def operations(self):
        ops = []
        while self.peek()[0] is not None:
            k, v = self.peek()
            if k == "name" and v == "fragment":
                while self.peek() != ("p", "{"):
                    self.take()
                self.skip_balanced("{", "}")
            elif k == "name" and v in ("query", "mutation", "subscription"):
                self.take()
                if self.peek()[0] == "name":
                    self.take()
                if self.peek() == ("p", "("):
                    self.skip_balanced("(", ")")
                self.skip_directives()
                ops.append((v, self.selection()))
            elif (k, v) == ("p", "{"):
                ops.append(("query", self.selection()))
            else:
                raise ValueError(f"unexpected {v}")
        return ops


def gql_resolve(v, variables):
    if isinstance(v, tuple) and v[0] == "var":
        return variables.get(v[1])
    if isinstance(v, list):
        return [gql_resolve(x, variables) for x in v]
    if isinstance(v, dict):
        return {k: gql_resolve(x, variables) for k, x in v.items()}
    return v


def node_ids(v):
    if isinstance(v, str):
        return [v] if NODE_ID.match(v) else []
    if isinstance(v, list):
        return [i for x in v for i in node_ids(x)]
    if isinstance(v, dict):  # clientMutationId is free text the caller echoes back, not an object
        return [i for k, x in v.items() if k != "clientMutationId" for i in node_ids(x)]
    return []


def prefixed(req):
    """The request's actions (and their bindings) as the broker knows them: "gh:pr create"."""
    req.actions = ["gh:" + x for x in req.actions]
    req.bound = {"gh:" + a: ts for a, ts in req.bound.items()}
    return req


def classify_graphql(sess, req, query, variables):
    try:
        ops = GqlParser(query).operations()
    except (ValueError, json.JSONDecodeError) as e:
        req.actions = ["graphql (unparsed)"]
        req.targets = [("unscoped", f"graphql query the broker couldn't parse: {e}")]
        return
    req.actions = []
    for optype, fields in ops:
        for name, args in fields:
            if name == "__typename":
                continue
            action = f"graphql {optype} {name}"
            req.actions.append(action)
            before = len(req.targets)
            args = gql_resolve(args, variables)
            if name == "...":
                req.targets.append(("unscoped", f"graphql {optype} with a top-level fragment"))
            elif optype == "query" and name == "repository":
                o, r = args.get("owner"), args.get("name")
                if isinstance(o, str) and isinstance(r, str):
                    req.targets.append(("gh", f"{o}/{r}".lower()))
                else:
                    req.targets.append(("unscoped", "graphql repository without a literal owner and name"))
            elif optype == "query" and name in ("organization", "user", "repositoryOwner"):
                lg = args.get("login")
                req.targets.append(("gh-owner", lg.lower()) if isinstance(lg, str) else
                                   ("unscoped", f"graphql {name} without a literal login"))
            elif optype == "query" and name in ("node", "nodes"):
                ids = node_ids(args)
                req.targets += resolve_nodes(sess, ids) if ids else [("unscoped", f"graphql {name} without ids")]
            elif optype == "mutation":
                found = resolve_nodes(sess, node_ids(args))
                # Only people (assignees, reviewers) or no ids at all: nothing says where it acts.
                req.targets += found or [("unscoped", f"graphql mutation {name} (no node ids to scope it)")]
            # Each field's action is checked against that field's targets only.
            req.bound.setdefault(action, [])
            req.bound[action] += [tuple(t) for t in req.targets[before:] if tuple(t) not in req.bound[action]]
    if not req.actions:
        req.actions = ["graphql (empty)"]


_nodes = {}
NODE_QUERY = """query($ids:[ID!]!){nodes(ids:$ids){__typename id
... on Repository{nameWithOwner}
... on Issue{repository{nameWithOwner}} ... on PullRequest{repository{nameWithOwner}}
... on IssueComment{repository{nameWithOwner}} ... on PullRequestReview{repository{nameWithOwner}}
... on PullRequestReviewComment{repository{nameWithOwner}} ... on PullRequestReviewThread{repository{nameWithOwner}}
... on Label{repository{nameWithOwner}} ... on Milestone{repository{nameWithOwner}}
... on Discussion{repository{nameWithOwner}} ... on Commit{repository{nameWithOwner}} ... on Ref{repository{nameWithOwner}}
... on ProjectV2{number owner{...O}} ... on ProjectV2Item{project{number owner{...O}}}
... on ProjectV2Field{project{number owner{...O}}} ... on ProjectV2SingleSelectField{project{number owner{...O}}}
... on ProjectV2IterationField{project{number owner{...O}}} ... on ProjectV2View{project{number owner{...O}}}
... on User{login} ... on Organization{login} ... on Bot{login}}}
fragment O on ProjectV2Owner{... on User{login} ... on Organization{login}}"""


def node_target(n):
    if not n:
        return None
    t = n.get("__typename")
    repo = n.get("nameWithOwner") or (n.get("repository") or {}).get("nameWithOwner")
    if repo:
        return ("gh", repo.lower())
    proj = n if t == "ProjectV2" else n.get("project")
    if proj and proj.get("number") is not None:
        return ("gh-project", f"{(proj.get('owner') or {}).get('login', '?')}/{proj['number']}".lower())
    if t == "Organization":
        return ("gh-owner", n["login"].lower())
    if t in ("User", "Bot"):
        return ("people", n["login"].lower())  # a person referenced (assignee, reviewer): no scope
    return None


def resolve_nodes(sess, ids):
    """Targets of GraphQL node ids (what repository or project each belongs to)."""
    todo = [i for i in dict.fromkeys(ids) if i not in _nodes]
    if todo:
        out = gh_query(sess, ["api", "graphql", "-f", f"query={NODE_QUERY}"] +
                       [a for i in todo for a in ("-f", f"ids[]={i}")])
        try:
            nodes = json.loads(out or "")["data"]["nodes"]
        except (ValueError, KeyError, TypeError):
            nodes = [None] * len(todo)
        for i, node in zip(todo, nodes):
            if node_target(node) is not None:  # a failed lookup is tried again next time
                _nodes[i] = node_target(node)
    targets = []
    for i in ids:
        t = _nodes.get(i)
        if t is None:
            targets.append(("unscoped", f"node {i}"))
        elif t[0] != "people":
            targets.append(t)
    return targets


# ---------------------------------------------------------------------------------------------
# Running gh

class Framer:
    """The response to the shim: one JSON object per line (stdout, stderr, exit status)."""

    def __init__(self, wfile):
        self.w, self.lock, self.broken = wfile, threading.Lock(), False
        self.err = b""  # the end of what went to stderr (what gh said when it failed)

    def send(self, obj):
        with self.lock:
            if self.broken:
                return False
            try:
                self.w.write((json.dumps(obj) + "\n").encode())
                self.w.flush()
                return True
            except OSError:
                self.broken = True
                return False

    def data(self, stream, b):
        if stream == "err":
            self.err = (self.err + b)[-8192:]
        return self.send({"t": stream, "d": base64.b64encode(b).decode()})

    def msg(self, text):
        return self.data("err", f"apod broker: {text}\n".encode())


def run_gh(sess, req, tty, out, work):
    # Help needs no account: without a token, whatever gh does with the arguments can't act on GitHub.
    env = gh_env(None if req.help else token_for(gh_user(sess)), tty, req.repo)
    p = subprocess.Popen([gh_bin(), *req.argv], cwd=work, env=env,
                         stdin=subprocess.PIPE if req.stdin is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def pump(src, name):
        for chunk in iter(lambda: src.read1(65536), b""):
            if not out.data(name, chunk):
                p.kill()
                break

    ts = [threading.Thread(target=pump, args=(p.stdout, "out"), daemon=True),
          threading.Thread(target=pump, args=(p.stderr, "err"), daemon=True)]
    for t in ts:
        t.start()
    if req.stdin is not None:
        try:
            p.stdin.write(req.stdin)
            p.stdin.close()
        except OSError:
            pass
    for t in ts:
        t.join()
    return p.wait()


def handle_gh(h, sess, method):
    try:
        r = json.loads(read_body(h))
        argv = [str(a) for a in r.get("argv", [])]
        ctx = r.get("ctx") or {}
        files = {k: base64.b64decode(v) for k, v in (r.get("files") or {}).items()}
        stdin = base64.b64decode(r["stdin"]) if r.get("stdin") is not None else None
        tty = int(r.get("tty") or 0)
        sealed = r.get("sealed")
    except (ValueError, TypeError, KeyError):
        h.send_error(400)
        return
    h.send_response(200)
    h.send_header("Content-Type", "application/x-ndjson")
    h.send_header("Connection", "close")
    h.end_headers()
    out = Framer(h.wfile)
    (BDIR / "tmp").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BDIR / "tmp") as work:
        work = Path(work)
        try:
            req = classify_gh(sess, argv, ctx, files, stdin, work, sealed)
        except BrokerError as e:
            out.msg(str(e))
            out.send({"t": "exit", "code": 1})
            return
        req.stdin = stdin
        if req.help:
            code = run_gh(sess, req, tty, out, work)
            out.send({"t": "exit", "code": code})
            return
        prefixed(req)
        ok, ev = check(sess, req, lambda ev: out.msg(waiting_msg(req, ev)))
        if not ok:
            out.msg(rejected_msg(req, ev))
            out.send({"t": "exit", "code": 1})
            return
        out.err = b""
        try:
            code = set_secrets(sess, req, out) if getattr(req, "sealed", None) else run_gh(sess, req, tty, out, work)
            said = out.err.decode(errors="replace")
            up = None if code == 0 else github_refusal(sess, said) or {"by": "gh", "detail": said or f"exit {code}"}
        except BrokerError as e:
            out.msg(str(e))
            code, up = 1, login_problem(sess, e)
        ev["exit"] = code
        if up is not None:
            up.setdefault("detail", out.err.decode(errors="replace"))
        told = outcome(sess, ev, up)
        if told:
            out.msg(told)
        if code == 0 and req.created:
            with LOCK:
                sess.add_scope(("gh", req.created))
                sess.save()
            out.msg(f"added {req.created} to this session's scope")
        for note in req.notes if code == 0 else []:
            out.msg(note)
        out.send({"t": "exit", "code": code})




HARD_DENY.extend("gh:" + a for a in GH_HARD_DENY)
GH_REMOTE = re.compile(r"^(?:https?://(?:[^@/]+@)?github\.com/|(?:ssh://)?(?:git@)?(?:github\.com|github-[^:/]+)[:/])"
                       r"([^/]+)/([^/]+?)(?:\.git)?/?$")


def github_repo(url):
    m = GH_REMOTE.match(url or "")
    return f"{m.group(1)}/{m.group(2)}".lower() if m else None


def gh_login(user):
    """The GitHub login for a host gh account (raises BrokerError when there's no login)."""
    tok = token_for(user)
    if user:
        return user
    r = subprocess.run([gh_bin(), "api", "user", "--jq", ".login"], capture_output=True, text=True,
                       env=gh_env(tok), cwd=BDIR / "home", timeout=30, stdin=subprocess.DEVNULL)
    return r.stdout.strip()


class GhProvider(Provider):
    name = "gh"
    description = "gh in the pod: the broker runs the real gh as the identity's host gh account"
    guide = "docs/guides.md#github"
    routes = [("POST", "/gh", handle_gh)]
    def account(self, sess):
        return gh_login_of(sess)

    needs_target = False  # gh repo create, gh search...: on in a folder without a GitHub remote too

    def configure(self, sess, cfg, reg, out):
        # The GitHub account is always named: never your active host login by default, which
        # would have a pod act as you.
        user = reg.get("gh_user") or cfg.get("user", "")  # --gh-user: this launch's account, over [gh] user
        if not user:
            where = reg.get("identity_file") or "the identity's file"
            out["context"].append("gh and git pushes to GitHub are unavailable: this identity names no GitHub account.")
            if any(github_repo(u) for u in reg.get("remotes", [])):
                out["warnings"].append(f"gh and GitHub remotes are off for this pod: add [gh] user = \"ACCOUNT\" "
                                       f"to {where}, or pass --gh-user ACCOUNT (an account logged in to the "
                                       f"host's gh)")
            return False
        try:
            login = gh_login(user)
        except BrokerError as e:
            out["context"].append(f"gh and GitHub over git are unavailable: {e}.")
            out["warnings"].append(f"gh and GitHub remotes are off for this pod: {e}")
            return False
        sess.cfg["gh"] = {"user": user, "login": login}
        for r in dict.fromkeys(github_repo(u) for u in reg.get("remotes", [])):
            if r and not named(sess, r):
                out["warnings"].append(f"the project's remote github.com/{r} isn't in scope (gh alone covers origin and "
                                       f"its forks): add --scope gh:{r} to work with it")
        # gh:@public: every pod's, like a project entry, unless the identity leaves it out; written
        # in a scope, it's there anyway. Always at read, whatever level it was written with.
        if cfg.get("public", True) is not False:
            sess.set_entry("gh", PUBLIC, "read", implied=True)
        if PUBLIC in sess.entries("gh"):
            sess.levels.setdefault("gh", {})[PUBLIC] = "read"
            out["context"].append(
                "gh:@public is in scope: a public GitHub repository that no other gh: entry names is at read "
                "(view, list, API and GraphQL reads, git fetches); private and internal ones aren't.")
        out["mounts"].append([str(SHIM), "/usr/local/bin/gh", "ro"])
        out["context"].append(
            f"gh is a shim: commands run on the host as GitHub user {login}. gh auth token and "
            f"pr create --fill (pass --title and --body) are unavailable; gh repo clone and gh pr checkout "
            f"run locally through git. Searches go where gh reads (--repo R, or --owner O with gh:O in scope) "
            f"or where a gh-search: entry says; across GitHub (without --repo, --owner or repo:, org: or user: "
            f"terms, or with OR, NOT or parentheses) they need gh-search:*: without it, narrow them with --repo "
            f"OWNER/REPO and leave out OR and NOT.")
        return True


provider(GhProvider())


def _owner_level(sess, v):
    """gh-owner:OWNER is read with gh:OWNER (every repository of OWNER) at read or above: listing
    repositories you can read all of tells nothing more."""
    return "read" if sess.at_least(("gh", f"{v}/*"), "read") else None


PUBLIC = "@public"  # gh:@public: every public repository the account has no role on, at read
_PLAIN_REPO = re.compile(r"[a-z0-9_.-]+/[a-z0-9_.-]+")


def named(sess, repo):
    """Whether a gh: entry other than gh:@public covers the repository."""
    repo = repo.lower()
    return any(fnmatch.fnmatchcase(repo, p.lower()) for p in sess.entries("gh") if p != PUBLIC)


def _public_level(sess, v):
    """gh:@public: a public repository (OWNER/REPO, never a pattern) that no other gh: entry
    covers, and on which the account has no role beyond pull, is at read: what it reads there,
    anyone could. One the account can write to isn't: there its token reads more (draft releases,
    Actions variables...). The others keep their entry's level, with no lookup."""
    v = v.lower()
    if PUBLIC not in sess.entries("gh") or not _PLAIN_REPO.fullmatch(v) or \
            v.split("/")[1] in (".", "..") or named(sess, v):
        return None
    return "read" if public_to_anyone(sess, v) else None


def _projects_of_level(sess, v):
    """gh-projects-of:OWNER (project list, where project copy copies to): the level of the
    gh-project entry for all of OWNER's boards; read with any one of its boards, or gh-owner:OWNER."""
    lv = sess.level_of(("gh-project", f"{v}/*"))
    if lv is None and (any(p.lower().split("/")[0] == v for p in sess.entries("gh-project"))
                       or sess.in_scope(("gh-owner", v))):
        lv = "read"
    return lv


def _search_covers(entry, v):
    """gh-search:* covers everything; gh-search:OWNER, OWNER's repositories; gh-search:O/R, that one."""
    e, v = entry.lower(), v.lower()
    return fnmatch.fnmatchcase(v, e) or ("/" in v and "/" not in e and fnmatch.fnmatchcase(v.split("/")[0], e))


def _search_in_level(sess, v):
    """A search limited to repository R or owner O: in scope with a gh-search entry that covers
    it, or where gh reads (gh:R, or for O, gh:O for all of O's repositories, at read or above)."""
    if any(_search_covers(p, v) for p in sess.entries("gh-search")):
        return ""
    return "" if sess.at_least(("gh", v if "/" in v else f"{v}/*"), "read") else None


_GLOB = "*?[]!"  # the shell-style patterns an entry's names may be
# lowercased; "_" for Enterprise Managed Users (handle_shortcode)
_OWNER = set("abcdefghijklmnopqrstuvwxyz0123456789-_" + _GLOB)
_NAME = {"REPO": (_OWNER | set("."), 100, "repository name"), "NUMBER": (set("0123456789" + _GLOB), 20, "board number")}


def _gh_value(v, second=None):
    """An entry's OWNER, or OWNER/SECOND (second: "REPO", "NUMBER"; None: OWNER alone), as stored:
    lowercase, a repository's .git dropped. Raises BrokerError for anything else, such as a stray
    ',' or ':' (gh:o/r:maintain, would otherwise be a repository no request ever names)."""
    v = v.strip().lower()
    if second == "REPO":
        v = v.removesuffix(".git")
    forms = "OWNER" + (f" or OWNER/{second}" if second else "")
    owner, slash, rest = v.partition("/")
    if slash and (not second or "/" in rest):
        raise BrokerError(f"{v!r} isn't {forms}: one '/' too many")
    parts = [(owner, _OWNER, 39, "owner name")] + ([(rest, *_NAME[second])] if slash else [])
    for part, chars, most, what in parts:
        if not part:
            raise BrokerError(f"{v!r} isn't {forms}: no {what}")
        bad = next((c for c in part if c not in chars), None)
        if bad:
            raise BrokerError(f"{v!r} isn't {forms}: {bad!r} can't be in a GitHub {what}")
        if len(part) > most:
            raise BrokerError(f"{v!r} isn't {forms}: a GitHub {what} has at most {most} characters")
    return v


def _repo_value(v):
    """gh:OWNER/REPO as written -> as stored; gh:OWNER is every repository of OWNER (OWNER/*);
    gh:@public, every public repository."""
    if v.strip().lower() == PUBLIC:
        return PUBLIC
    v = _gh_value(v, "REPO")
    return v if "/" in v else f"{v}/*"


def _project_value(v):
    """gh-project:OWNER/NUMBER as written -> as stored; gh-project:OWNER is all of OWNER's boards."""
    v = _gh_value(v, "NUMBER")
    return v if "/" in v else f"{v}/*"


_networks = {}  # (account, repo) -> (time, the root of its fork network); an hour


def project_repos(cfg, reg):
    """gh alone: the repository the project's origin remote names and its forks among the
    project's remotes (the same fork network, asked of GitHub); without an origin on GitHub,
    every GitHub remote of the project."""
    repos = list(dict.fromkeys(r for r in (github_repo(u) for u in reg.get("remotes", [])) if r))
    origin = github_repo(reg.get("origin") or "")
    if not origin:
        return repos
    others = [r for r in repos if r != origin]
    user = reg.get("gh_user") or cfg.get("user", "")
    if not others or not user:  # never the host's active login: without an account, origin alone
        return [origin]

    def network(r):
        ts, root = _networks.get((user, r), (0, None))
        if root and now() - ts < 3600:
            return root
        try:
            p = subprocess.run([gh_bin(), "api", f"repos/{r}", "--jq", ".source.full_name // .full_name"],
                               capture_output=True, text=True, timeout=10, env=gh_env(token_for(user)),
                               cwd=BDIR / "home", stdin=subprocess.DEVNULL)
        except (subprocess.TimeoutExpired, BrokerError, OSError):
            return None
        root = p.stdout.strip().lower() or None if p.returncode == 0 else None
        if root:
            _networks[(user, r)] = (now(), root)
        return root

    root = network(origin)
    return [origin] + [r for r in others if root and network(r) == root]


def _own_login(cfg, reg):
    """gh-owner alone: the account the pod acts as."""
    user = reg.get("gh_user") or cfg.get("user", "")
    return [user.lower()] if user else []


READ = ["pr list", "pr view", "pr diff", "pr checks", "pr status", "issue list", "issue view", "issue status",
        "run list", "run view", "run watch", "workflow list", "workflow view", "repo view", "label list",
        "release list", "release view", "cache list", "ruleset list", "ruleset view",
        "repo gitignore *", "repo license *", "api GET /repos/{repo}", "api GET /repos/{repo}/*",
        "api GET /rate_limit", "graphql query repository", "graphql query rateLimit", "graphql query node",
        "graphql query nodes"]
TRIAGE = ["issue create", "issue comment", "issue edit", "issue close", "issue reopen", "pr comment",
          "label create", "label edit", "api POST /repos/{repo}/issues/*/comments",
          "api PATCH /repos/{repo}/issues/comments/*", "graphql mutation addComment", "graphql mutation updateIssue",
          "graphql mutation addLabelsToLabelable", "graphql mutation removeLabelsFromLabelable"]
WRITE = ["pr create", "pr edit", "pr ready", "api POST /repos/{repo}/pulls/*/comments",
         "api POST /repos/{repo}/pulls/*/comments/*/replies", "graphql mutation addPullRequestReviewComment",
         "graphql mutation addPullRequestReviewThread", "graphql mutation addPullRequestReviewThreadReply",
         "graphql mutation resolveReviewThread"]
MAINTAIN = ["pr merge", "pr review", "pr close", "pr reopen", "pr update-branch", "run rerun", "run cancel",
            "workflow run", "graphql mutation mergePullRequest", "graphql mutation addPullRequestReview",
            "graphql mutation submitPullRequestReview"]
PROJECT_READ = ["project list", "project view", "project item-list", "project field-list", "graphql query node",
                "graphql query nodes"]
PROJECT_WRITE = ["project item-add", "project item-edit", "project item-archive", "project item-create",
                 "issue edit --add-project", "issue edit --remove-project", "pr edit --add-project",
                 "pr edit --remove-project", "graphql mutation addProjectV2ItemById",
                 "graphql mutation updateProjectV2ItemFieldValue", "graphql mutation updateProjectV2ItemPosition",
                 "graphql mutation clearProjectV2ItemFieldValue", "graphql mutation archiveProjectV2Item",
                 "graphql mutation addProjectV2DraftIssue"]
PROJECT_ADMIN = ["project field-create", "project mark-template", "project copy", "project link",
                 "graphql mutation createProjectV2Field", "graphql mutation updateProjectV2Field"]


def _gh(acts):
    return ["gh:" + a for a in acts]


scope_kind("gh", provider="gh", parse=_repo_value, remote=github_repo,
           levels=[("read", "read code, PRs, issues and CI", _gh(READ)),
                   ("triage", "create, comment on, edit and close issues; labels", _gh(TRIAGE)),
                   ("write", "open and edit PRs, push branches, sign commits", _gh(WRITE)),
                   ("maintain", "merge and review PRs, CI runs, push the default branch and tags", _gh(MAINTAIN))],
           default="write", project=project_repos, implied=lambda cfg: True, level=_public_level,
           help="gh:OWNER/REPO, gh:OWNER (every repository of OWNER); gh alone: the project's origin and its forks; "
                "gh:@public: every public repository, at read (in every pod unless [gh] public = false)")
scope_kind("gh-owner", provider="gh", parse=_gh_value,
           levels=[("read", "list its repositories, read its profile",
                    _gh(["repo list", "graphql query organization", "graphql query user",
                         "graphql query repositoryOwner"])),
                   ("create", "create repositories in it, fork into it", _gh(["repo create", "repo fork"]))],
           default="read", level=_owner_level, project=_own_login, implied=lambda cfg: True,
           help="gh-owner:OWNER (the user or organization itself); gh-owner alone: the pod's own account")
scope_kind("gh-project", provider="gh", parse=_project_value,
           levels=[("read", "read boards and their items", _gh(PROJECT_READ)),
                   ("write", "add, edit and archive items", _gh(PROJECT_WRITE)),
                   ("admin", "fields, templates, copies and links", _gh(PROJECT_ADMIN))],
           default="read",
           help="gh-project:OWNER/NUMBER, gh-project:OWNER (all of OWNER's boards)")
scope_kind("gh-search", provider="gh", parse=lambda v: _gh_value(v, "REPO"), covers=_search_covers,
           actions=_gh(["search issues", "search prs", "search code", "search commits", "search repos"]),
           project=project_repos,
           label=lambda v: "gh-search:* (gh search across GitHub)" if v == "*" else f"gh-search:{v}",
           help="gh-search:OWNER, gh-search:OWNER/REPO, gh-search:* (across GitHub, and queries with OR, NOT "
                "or parentheses); gh-search alone: the project's repositories")
# Target kinds that are checked against those entries, not written in the scope themselves.
scope_kind("gh-projects-of", provider="gh", entry=False, levels_of="gh-project", level=_projects_of_level,
           grant=lambda v: ("gh-project", f"{v}/*"), label=lambda v: f"gh-project:{v}")
scope_kind("gh-search-in", provider="gh", entry=False, levels_of="gh-search", level=_search_in_level,
           grant=lambda v: ("gh-search", v), label=lambda v: f"gh-search:{v} (or gh:{v} at read)")
