"""sign provider: git in the pod signs commits and tags with an SSH key it never sees. git calls
gpg.ssh.program (the pod's apod-sign) with the object to sign; the broker checks it and signs it
with the key in the broker's agent.

The identity holds the key ([git-sign] key) and the git identity (its git author); the scope says
where, and at which level: the repository the commit is for, at write (gh:, rad:) or sign
(git-local:).

Actions: git-sign:commit, git-sign:tag; git-sign:other (anything that isn't a commit or tag object); sign:as
other (a commit or tag whose author, committer or tagger isn't the identity's git identity).
Targets: the repository, by the remote git would push the branch to (gh:OWNER/REPO, rad:RID), or
git-local:PATH for a repository with no such remote. The pod reports both, so they keep honest
agents to the scope rather than stop a hostile one: the push itself is checked separately."""
import base64
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from api import (AGENT, BDIR, POD_DIR, SHIM, BrokerError, Provider, Request, agent_refusal, allowed, check,
                 level_actions, need_key, outcome, provider, read_body, rejected_msg, remote_target, scope_kind)


def classify(payload, namespace, sess=None, remote="", toplevel=""):
    text = payload.decode("utf-8", "replace")
    head, _, msg = text.partition("\n\n")
    subject = msg.strip().splitlines()[0][:72] if msg.strip() else ""
    if namespace != "git":
        kind = "other"
    elif text.startswith("tree "):
        kind = "commit"
    elif text.startswith("object "):
        kind = "tag"
    else:
        kind = "other"
    req = Request("git-sign", f"sign {kind}: {subject}" if subject else f"sign {kind}")
    req.actions = [f"git-sign:{kind}"]
    fields = ("author", "committer") if kind == "commit" else ("tagger",) if kind == "tag" else ()
    mine = {e.lower() for e in (sess.git_identity.get("emails", []) if sess else [])}
    others = []
    for line in head.splitlines():
        k, _, v = line.partition(" ")
        if k in fields:
            m = re.search(r"<([^>]*)>", v)
            email = (m.group(1) if m else v).lower()
            if email not in mine and email not in others:
                others.append(email)
    if others:
        req.actions.append("git-sign:as other")
        req.display += f" (as {', '.join(others)})"
    # Where: the repository, by its push remote; a repository without one, by its path.
    t = remote_target(remote) if remote else None
    if t:
        req.targets.append(t)
    elif toplevel:
        req.targets.append(("git-local", toplevel))
    else:
        req.targets.append(("unscoped", "signing outside a git repository"))
    return req


def handle(h, sess, method):
    try:
        r = json.loads(read_body(h))
        payload = base64.b64decode(r["data"])
        namespace = r.get("namespace", "git")
        pubkey = r.get("pubkey", "").split()
        remote, toplevel = str(r.get("remote", ""))[:500], str(r.get("toplevel", ""))[:500]
    except (ValueError, KeyError):
        return h.send_json({"error": "bad request"}, 400)
    cfg = sess.cfg.get("git-sign")
    if not cfg:
        return h.send_json({"error": "signing isn't set up for this pod"}, 400)
    if len(pubkey) < 2 or pubkey[1] != cfg["blob"]:
        return h.send_json({"error": "not this pod's signing key (use the user.signingkey apod sets)"}, 400)
    req = classify(payload, namespace, sess, remote, toplevel)
    ok, ev = check(sess, req)
    if not ok:
        return h.send_json({"error": rejected_msg(req, ev)}, 403)
    (BDIR / "tmp").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BDIR / "tmp") as d:
        data, pub = Path(d) / "data", Path(d) / "key.pub"
        data.write_bytes(payload)
        pub.write_text(cfg["pub"] + "\n")
        p = subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-n", namespace, "-U", "-f", str(pub), str(data)],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           env=dict(os.environ, SSH_AUTH_SOCK=str(AGENT)), timeout=120)
        sig = Path(str(data) + ".sig")
        if p.returncode or not sig.exists():
            ev["exit"] = p.returncode
            told = outcome(sess, ev, agent_refusal(p.stderr, "ssh-keygen") or {"by": "ssh-keygen", "detail": p.stderr})
            return h.send_json({"error": f"signing failed on the host: {p.stderr.strip()} "
                                         + (f"(apod broker: {told})" if told else "(is the key loaded? apod broker keys)")},
                               500)
        ev["exit"] = 0
        outcome(sess, ev, None)
        return h.send_json({"signature": sig.read_text()})


class SignProvider(Provider):
    name = "git-sign"
    renamed_from = ["sign"]
    description = "commit and tag signatures with a key the broker holds"
    guide = "docs/guides.md#signing-commits"
    routes = [("POST", "/sign", handle)]

    def keys(self, cfg):
        return [(cfg["key"], cfg.get("confirm", False))] if cfg.get("key") else []

    def configure(self, sess, cfg, reg, out):
        """[git-sign] key: git in the pod can sign. Commits and tags are signed by default
        (commit.gpgsign, tag.gpgsign) in the repositories whose level signs (git-sign:commit /
        git-sign:tag, by their origin remote, else their folder): the project's own, and those
        mounted read-write. Only there, through includeIf.gitdir:, so that a scratch repository
        (in /tmp, a test's) doesn't sign, nor ask. Elsewhere git commit -S still works, and asks."""
        if not cfg.get("key"):
            return False
        proj = (reg.get("project") or "").rstrip("/")
        repos = [(proj, reg.get("origin") or "")] + [(str(p).rstrip("/"), o or "") for p, o in reg.get("repos", [])]
        auto = []  # (folder, git directory, the actions it signs by default)
        for path, origin in repos if cfg.get("auto", True) else ():
            target = remote_target(origin) or ("git-local", path)
            acts = tuple(a for a in ("commit", "tag") if allowed(sess, f"git-sign:{a}", target))
            gd = git_dir(path) if path and acts else None
            if gd and (path, gd, acts) not in auto:
                auto.append((path, gd, acts))
        own = remote_target(reg.get("origin") or "") or ("git-local", proj)
        try:
            # Asked for at launch when a repository signs by default (git commit there needs it),
            # else only when the project's own repository signs: not to read.
            line, blob = need_key(sess, out, cfg["key"], cfg.get("confirm", False), "signing commits",
                                  actions=None if auto else ["git-sign:commit", "git-sign:tag"], target=own)
        except BrokerError as e:
            out["context"].append(f"Commit signing is unavailable: {e}.")
            return False
        sess.cfg["git-sign"] = {"pub": line, "blob": blob}
        out["mounts"].append([str(SHIM), "/usr/local/bin/apod-sign", "ro"])
        out["git_config"] += [["gpg.format", "ssh"], ["gpg.ssh.program", "/usr/local/bin/apod-sign"],
                              ["user.signingkey", f"key::{line}"]]
        # So git log --show-signature and verify-commit in the pod accept the identity's own signatures.
        emails = sess.git_identity.get("emails") or ["*"]
        sess.dir.mkdir(parents=True, exist_ok=True)
        (sess.dir / "allowed_signers").write_text("".join(f'{e} namespaces="git" {line}\n' for e in emails))
        out["git_config"].append(["gpg.ssh.allowedSignersFile", f"{POD_DIR}/allowed_signers"])
        for path, gd, acts in auto:
            name = "sign.gitconfig" if len(acts) == 2 else f"sign-{acts[0]}.gitconfig"
            (sess.dir / name).write_text("".join(f"[{a}]\n\tgpgsign = true\n" for a in acts))
            out["git_config"].append([f"includeIf.gitdir:{glob_escape(gd)}.path", f"{POD_DIR}/{name}"])
        if auto:
            where = "; ".join(f"{path} ({' and '.join(f'{a}s' for a in acts)})" for path, _, acts in auto)
            lead = (f"git signs by default only in {where}: elsewhere (a repository in /tmp or "
                    "a scratchpad, a test's, a clone made here) git commit doesn't sign unless you pass -S "
                    "(git tag: -s), which goes through the broker. The broker signs")
        else:
            lead = ("git doesn't sign by default here" + ("" if cfg.get("auto", True) else " ([git-sign] auto = false)")
                    + ": git commit -S (git tag -s) goes through the broker, which signs")
        out["context"].append(
            f"{lead} with an SSH key held on the host (gpg.format=ssh), in the repositories in scope (by the remote "
            f"the branch pushes to; a repository without a remote, by its folder: only under {sess.project}) and "
            "as the identity's git identity; anything else waits for the user's approval. To test signing, commit "
            f"with -S in a repository under {sess.project}, not in /tmp or a scratchpad.")
        return True


def git_dir(path):
    """The git directory of the repository at path, as git finds it: path/.git, or the folder its
    .git file names (a linked worktree's is <main>/.git/worktrees/NAME). Read, never asked of git:
    the pod can write the repository's config, which git on the host would act on (core.fsmonitor).
    The pod can also rewrite its .git file, and so move where git signs by default: not a
    boundary, since the broker checks every signature against the scope."""
    dot = Path(path) / ".git"
    try:
        if dot.is_dir():
            gd = os.path.realpath(dot)
        elif dot.is_file():
            # Non-blocking, and a regular file only: the pod can swap .git for a FIFO meanwhile.
            with os.fdopen(os.open(dot, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    return None
                first = f.read(4096).decode("utf-8", "replace").split("\n")[0].rstrip()
            if not first.startswith("gitdir: "):
                return None
            gd = os.path.realpath(os.path.join(path, first[len("gitdir: "):]))
        else:
            return None
    except OSError:
        return None
    return gd if "\n" not in gd and "\0" not in gd else None


def glob_escape(path):
    """A path as an includeIf gitdir: pattern that matches it alone (wildmatch: \\ escapes)."""
    return re.sub(r"([\\*?\[])", r"\\\1", path)


provider(SignProvider())
def project_folder(cfg, reg):
    """git-local alone: the project folder, when it's a git repository (a .git directory or
    worktree file): where a repository without a GitHub or Radicle remote may be signed."""
    proj = (reg.get("project") or "").rstrip("/")
    if not proj or not (Path(proj) / ".git").exists():
        return []
    return [proj, proj + "/*"]


def _path_value(v):
    """git-local:PATH as written: an absolute path, ~ expanded, or a pattern (git-local:*/scratch)."""
    p = os.path.expanduser(v.strip())
    if not p.startswith("/") and not (p[:1] and p[0] in "*?["):
        raise BrokerError(f"{v.strip()!r} isn't an absolute path (git-local:/PATH or git-local:~/PATH)")
    return p


scope_kind("git-local", provider="git-sign", parse=_path_value, levels=[("sign", "sign commits and tags",
                                                      ["git-sign:commit", "git-sign:tag"])],
           default="sign", project=project_folder, implied=lambda cfg: True,
           help="git-local:PATH (sign in a repository with no GitHub or Radicle remote); git-local alone: the "
                "project folder, in every pod")
# A repository on GitHub or Radicle is signed for at write, like a push.
level_actions("gh", "write", ["git-sign:commit", "git-sign:tag"])
level_actions("rad", "write", ["git-sign:commit", "git-sign:tag"])
