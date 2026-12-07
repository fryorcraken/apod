"""sign provider: git in the pod signs commits and tags with an SSH key it never sees. git calls
gpg.ssh.program (the pod's apod-sign) with the object to sign; the broker checks it and signs it
with the key in the broker's agent.

The profile holds the key ([git-sign] key) and the identity (its git author); the scope says
where, and at which level: the repository the commit is for, at write (gh:, rad:) or sign
(git-local:).

Actions: git-sign:commit, git-sign:tag; git-sign:other (anything that isn't a commit or tag object); sign:as
other (a commit or tag whose author, committer or tagger isn't the profile's git identity).
Targets: the repository, by the remote git would push the branch to (gh:OWNER/REPO, rad:RID), or
git-local:PATH for a repository with no such remote. The pod reports both, so they keep honest
agents to the scope rather than stop a hostile one: the push itself is checked separately."""
import base64
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from api import (AGENT, BDIR, POD_DIR, SHIM, BrokerError, Provider, Request, allowed, check, level_actions,
                 need_key, provider, read_body, rejected_msg, remote_target, scope_kind)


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
    mine = {e.lower() for e in (sess.identity.get("emails", []) if sess else [])}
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
            return h.send_json({"error": f"signing failed on the host: {p.stderr.strip()} "
                                         f"(is the key loaded? apod broker keys)"}, 500)
        ev["exit"] = 0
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
        (commit.gpgsign, tag.gpgsign) when the project's own repository (its origin remote, else
        its folder) allows git-sign:commit / git-sign:tag at its level; otherwise git commit -S
        still works, and waits for approval."""
        if not cfg.get("key"):
            return False
        own = remote_target(reg.get("origin") or "") or ("git-local", (reg.get("project") or "").rstrip("/"))
        signs = {a: allowed(sess, f"git-sign:{a}", own) for a in ("commit", "tag")}
        try:
            # Asked for at launch only when the project's own repository signs: not to read.
            line, blob = need_key(sess, out, cfg["key"], cfg.get("confirm", False), "signing commits",
                                  actions=["git-sign:commit", "git-sign:tag"], target=own)
        except BrokerError as e:
            out["context"].append(f"Commit signing is unavailable: {e}.")
            return False
        sess.cfg["git-sign"] = {"pub": line, "blob": blob}
        out["mounts"].append([str(SHIM), "/usr/local/bin/apod-sign", "ro"])
        out["git_config"] += [["gpg.format", "ssh"], ["gpg.ssh.program", "/usr/local/bin/apod-sign"],
                              ["user.signingkey", f"key::{line}"]]
        # So git log --show-signature and verify-commit in the pod accept the profile's own signatures.
        emails = sess.identity.get("emails") or ["*"]
        sess.dir.mkdir(parents=True, exist_ok=True)
        (sess.dir / "allowed_signers").write_text("".join(f'{e} namespaces="git" {line}\n' for e in emails))
        out["git_config"].append(["gpg.ssh.allowedSignersFile", f"{POD_DIR}/allowed_signers"])
        if cfg.get("auto", True):
            out["git_config"] += [[f"{a}.gpgsign", "true"] for a in ("commit", "tag") if signs[a]]
        on = " and ".join(f"{a}s" for a in ("commit", "tag") if signs[a])
        out["context"].append(
            (f"git {on} are signed by the broker" if on else f"This project's level doesn't sign: git commit -S asks "
             f"the user, through the broker") +
            " with an SSH key held on the host (gpg.format=ssh), in the repositories in scope (by the remote the "
            f"branch pushes to; a repository without a remote, by its folder: only under {sess.project}) and as "
            "the profile's git identity; anything else needs approval. To test signing, commit in a repository "
            f"under {sess.project}, not one in /tmp or a scratchpad.")
        return True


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
