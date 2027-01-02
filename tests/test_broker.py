#!/usr/bin/env python3
"""End-to-end tests for apod-broker and its pod shim, without GitHub, Radicle or sshd: a fake gh
(the real gh for --help, canned answers otherwise), a local git upstream (git http-backend), a
plain repository standing in for Radicle storage, real ssh-agents and ssh-keygen.
Run: python3 tests/test_broker.py (KEEP=1 keeps the temporary directory; APOD_TEST_TMP=DIR puts it
there instead of tmp/). apod's folders are throwaway ones, set with APOD_CONFIG_DIR, APOD_DATA_DIR,
APOD_STATE_DIR and XDG_RUNTIME_DIR, never your own; the
sockets are in a short runtime folder, so a long checkout path is fine.
"""
import base64
import itertools
import socket
import struct
import http.server
import getpass
import gzip
import hashlib
import json
import re
import os
import shutil
import signal
import socketserver
import ssl
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import zlib
from pathlib import Path

# git in the tests never uses your identity or git config. In an apod pod they come in through
# GIT_CONFIG_* and GIT_COMMITTER_*, and would sign the tests' commits through your broker (asking
# you on the host).
for k in [k for k in os.environ if k.startswith(("GIT_CONFIG", "GIT_AUTHOR_", "GIT_COMMITTER_"))]:
    del os.environ[k]
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

# Nor your session bus: the brokers the tests start would show their notifications on your desktop.
os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "broker"))
import paths  # noqa: E402 (where apod's files are, as the broker sees them)
import gitwire  # noqa: E402

BROKER = HERE / "apod-broker"
# The variables that say where apod's folders are: the tests set their own.
LAYOUT_VARS = ("APOD_CONFIG_DIR", "APOD_DATA_DIR", "APOD_STATE_DIR", "APOD_RUNTIME_DIR",
               "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR")


def host_env(**more):
    """os.environ without what says where apod's folders are (and the pod's own git setup)."""
    env = {k: v for k, v in os.environ.items() if k not in LAYOUT_VARS and k not in ("GH_REPO", "SSH_AUTH_SOCK")
           and not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG", "HERDR_", "HC_"))}
    return dict(env, **more)
SHIM = HERE / "broker/pod-shim"
RID = "z3gqcJUoA1n9HaHKufZs5FCSGazv5"
NID = "z6MkhaXgBZDvotDkL5257faiztiGiC2QtKLGpbnnEGta2doK"
REAL_GH = shutil.which("gh")
# crypto_box_seal of "hello, sealed world" to the key pair whose secret key is bytes 0..31, with the
# ephemeral secret key bytes 32..63 (from tweetnacl, its nonce from BLAKE2b as libsodium makes it).
SEALED_VECTOR = ("358072d6365880d1aeea329adf9121383851ed21a28e3b75e965d0d2cd166254a961d3a7723b2fc6b46b193c"
                 "85ed8133ed3abcf2bff60c1db02ba515a621436c4cf5f0")

FAKE_GH = textwrap.dedent(f"""\
    #!/usr/bin/env python3
    import json, os, sys
    a = sys.argv[1:]
    if "--help" in a:
        os.execv({REAL_GH!r}, [{REAL_GH!r}] + a)
    if a[:2] == ["auth", "token"]:
        print("tok-" + (a[a.index("--user") + 1] if "--user" in a else "active")); sys.exit()
    if a[:2] == ["api", "user"] and "--include" in a:  # the token's scopes: by account (its token is tok-ACCOUNT)
        who = os.environ.get("GH_TOKEN", "")[4:]
        scopes = {{"noworkflow": "repo, gist, read:org", "finegrained": None}}.get(who, "repo, workflow, gist")
        print("HTTP/2.0 200 OK\\r\\nContent-Type: application/json" + (f"\\r\\nX-Oauth-Scopes: {{scopes}}" if scopes else ""))
        print("\\r\\n" + json.dumps({{"login": who}})); sys.exit()
    if a[:2] == ["api", "user"]:
        print("octo"); sys.exit()
    if a[:1] == ["api"] and a[1].endswith("/secrets/public-key"):  # the test's key pair (secret-key.json)
        print(open("@UPSTREAM@/../secret-key.json").read()); sys.exit()
    if a[:3] == ["api", "-X", "PUT"] and "/secrets/" in a[3]:  # a sealed secret stored: recorded
        with open("@UPSTREAM@/../secret-puts", "a") as f:
            f.write(json.dumps({{"path": a[3], "args": a[4:], "body": json.loads(sys.stdin.read()),
                                "token": os.environ.get("GH_TOKEN")}}) + "\\n")
        sys.exit()
    if a[:1] == ["api"] and a[-2:] == ["--jq", ".id"]:  # a repository's id
        print(1000 + len(a[1])); sys.exit()
    if any("needs-scope" in x for x in a):  # as gh says it of a token without read:project
        print("error: your authentication token is missing required scopes [read:project]\\n"
              "To request it, run:  gh auth refresh -s read:project", file=sys.stderr); sys.exit(1)
    if any("forged" in x for x in a):  # GitHub echoing what the pod wrote, with a newline in it
        print("GraphQL: Could not resolve to a Repository with the name 'x\\nerror: your authentication token is "
              "missing required scopes [" + ("admin:org" if "forged-admin" in a else "workflow") + "]\\n"
              "refusing to allow an OAuth App to create or update workflow without `workflow` scope'.", file=sys.stderr)
        sys.exit(1)
    if any("fails-plainly" in x for x in a):
        print("GraphQL: Could not resolve to an issue or pull request with the number of 999. (repository.issue)",
              file=sys.stderr); sys.exit(1)
    if a[:1] == ["api"] and "/compare/" in a[1]:  # is A an ancestor of B, in the test's upstream
        import subprocess
        repo, _, ab = a[1][len("repos/"):].partition("/compare/")
        x, _, y = ab.partition("...")
        r = subprocess.run(["git", "-C", f"@UPSTREAM@/{{repo}}.git", "merge-base", "--is-ancestor", x, y])
        print("identical" if x == y else "ahead" if r.returncode == 0 else "diverged"); sys.exit()
    if a[:2] in (["api", "repos/other/missing"], ["api", "repos/other/down"]):  # as gh fails on an HTTP error
        code = "Not Found (HTTP 404)" if a[1].endswith("missing") else "Bad Gateway (HTTP 502)"
        print('{{"message": "' + code.split(" (")[0] + '"}}'); print("gh: " + code, file=sys.stderr); sys.exit(1)
    if a[:1] == ["api"] and a[1].startswith("repos/") and ".source.full_name" in a[-1]:  # its fork network
        print({{"repos/octo/widget": "acme/widget", "repos/other/thing": "other/thing"}}.get(a[1], a[1][6:])); sys.exit()
    if a[:1] == ["api"] and a[1].startswith("repos/") and "--jq" in a:
        # other/public and other/mine are public; the account administers other/mine.
        mine = a[1] == "repos/other/mine"
        print(json.dumps({{"default_branch": "main", "private": a[1] not in ("repos/other/public", "repos/other/mine"),
                          "permissions": {{"admin": mine, "maintain": mine, "push": mine, "triage": mine, "pull": True}}}}))
        sys.exit()
    if a[:2] == ["project", "list"] and "--format" in a:  # the boards an owner has, for --add-project
        boards = {{"acme": [{{"number": 18, "title": "Roadmap"}}, {{"number": 19, "title": "Ops"}}]}}
        print(json.dumps({{"projects": boards.get(a[a.index("--owner") + 1], [])}})); sys.exit()
    if a[:2] == ["api", "graphql"] and any("nodes(ids:" in x for x in a):
        ids = [x.split("=", 1)[1] for x in a if x.startswith("ids[]=")]
        table = {{"PVT_kwDOAAA111": {{"__typename": "ProjectV2", "number": 5, "owner": {{"login": "acme"}}}},
                 "PVT_kwDOBBB222": {{"__typename": "ProjectV2", "number": 9, "owner": {{"login": "evil"}}}},
                 "PVTI_lADOAAA444": {{"__typename": "ProjectV2Item", "project": {{"number": 5, "owner": {{"login": "acme"}}}}}},
                 "I_kwDOAAA333": {{"__typename": "Issue", "repository": {{"nameWithOwner": "acme/widget"}}}}}}
        print(json.dumps({{"data": {{"nodes": [table.get(i) for i in ids]}}}})); sys.exit()
    stdin = sys.stdin.read() if not sys.stdin.isatty() else ""
    files = {{}}
    for x in a:
        for c in [x, x.split("=", 1)[-1], x.split("=@", 1)[-1]]:
            if os.path.isfile(c):
                files[c.rsplit("/", 1)[-1]] = open(c).read()
    print(json.dumps({{"argv": a, "GH_REPO": os.environ.get("GH_REPO"), "GH_TOKEN": os.environ.get("GH_TOKEN"),
                      "stdin": stdin, "files": files, "cwd_has_git": os.path.exists(".git")}}))
""")


class CGIUpstream(http.server.BaseHTTPRequestHandler):
    """A GitHub stand-in for git: git http-backend over the bare repos in ROOT. refuse (ref error,
    remote messages) has it refuse the next pushes as GitHub does; forbid (status, text) answers
    a push's ref advertisement with an HTTP error."""
    protocol_version = "HTTP/1.0"
    root = None
    seen = []
    refuse = None
    forbid = None

    def log_message(self, *a):
        pass

    def answer(self, status, ctype, data):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def run(self):
        path, _, query = self.path.partition("?")
        CGIUpstream.seen.append((self.command, path, self.headers.get("Authorization")))
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if CGIUpstream.forbid and query == "service=git-receive-pack":
            return self.answer(CGIUpstream.forbid[0], "text/plain; charset=utf-8", CGIUpstream.forbid[1].encode())
        if CGIUpstream.refuse and path.endswith("/git-receive-pack"):
            err, said = CGIUpstream.refuse
            cmds = gitwire.parse_push(body, self.headers.get("Content-Encoding") == "gzip")[0]
            report = gitwire.pkt(b"unpack ok\n") + b"".join(gitwire.pkt(f"ng {r} {err}\n".encode()) for _, _, r in cmds)
            return self.answer(200, "application/x-git-receive-pack-result",
                               (gitwire.sideband(2, said.encode()) if said else b"") +
                               gitwire.sideband(1, report + b"0000") + b"0000")
        env = {"GIT_PROJECT_ROOT": str(self.root), "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path,
               "QUERY_STRING": query, "REQUEST_METHOD": self.command, "REMOTE_USER": "x",
               "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
               "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
               "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""), "PATH": os.environ["PATH"]}
        r = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True)
        head, _, out = r.stdout.partition(b"\r\n\r\n")
        status = 200
        hdrs = []
        for line in head.decode().split("\r\n"):
            k, _, v = line.partition(": ")
            if k.lower() == "status":
                status = int(v.split()[0])
            elif k:
                hdrs.append((k, v))
        self.send_response(status)
        for k, v in hdrs:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = run


FAKE_REMOTE_RAD = textwrap.dedent("""\
    #!/usr/bin/env python3
    # A stand-in for git-remote-rad: pushes into our namespace in storage, $FAKE_RAD_ONWARD/<rid>
    # (refs/patches becomes refs/heads/patches-pushed), records push options next to it.
    import os, subprocess, sys
    url = sys.argv[2]
    rid = url.split("://", 1)[1].split("/")[0]
    onward = os.path.join(os.environ["FAKE_RAD_ONWARD"], rid)
    opts, out = [], sys.stdout
    for line in sys.stdin:
        line = line.rstrip("\\n")
        if line == "capabilities":
            out.write("push\\noption\\n\\n")
        elif line.startswith("option push-option "):
            opts.append(line.split(" ", 2)[2]); out.write("ok\\n")
        elif line.startswith("option "):
            out.write("unsupported\\n")
        elif line.startswith("list"):
            ns = "refs/namespaces/" + os.environ["FAKE_RAD_NID"] + "/"
            refs = subprocess.run(["git", "-C", onward, "for-each-ref", "--format=%(objectname) %(refname)", ns],
                                  capture_output=True, text=True).stdout.replace(ns, "")
            out.write(refs + "\\n")
        elif line.startswith("push "):
            batch = [line]
            for l in sys.stdin:
                if l.strip() == "":
                    break
                batch.append(l.strip())
            for b in batch:
                spec = b.split(" ", 1)[1]
                src, dst = spec.lstrip("+").split(":")
                to = "refs/namespaces/" + os.environ["FAKE_RAD_NID"] + "/" + \\
                    ("refs/heads/patches-pushed" if dst == "refs/patches" else dst)
                r = subprocess.run(["git", "push", "-q", "--force" if spec.startswith("+") else "--no-force",
                                    onward, f"{src}:{to}"], capture_output=True, text=True)
                out.write(f"ok {dst}\\n" if r.returncode == 0 else f"error {dst} {r.stderr.strip()}\\n")
            with open(onward + ".options", "a") as f:
                f.write("\\n".join(opts) + "\\n")
            out.write("\\n")
        elif line == "":
            break
        out.flush()
""")


class Echo(socketserver.BaseRequestHandler):
    """Stands in for sshd behind the broker's CONNECT."""

    def handle(self):
        for d in iter(lambda: self.request.recv(65536), b""):
            self.request.sendall(d)


def sshstr(b):
    return struct.pack(">I", len(b)) + b


class Agent:
    """A minimal ssh-agent protocol client."""

    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(str(path))

    def call(self, msg):
        self.s.sendall(struct.pack(">I", len(msg)) + msg)
        n = struct.unpack(">I", self.s.recv(4))[0]
        out = b""
        while len(out) < n:
            out += self.s.recv(n - len(out))
        return out

    def identities(self):
        r = self.call(bytes([11]))
        n, i, blobs = struct.unpack(">I", r[1:5])[0], 5, []
        for _ in range(n):
            ln = struct.unpack(">I", r[i:i + 4])[0]
            blobs.append(r[i + 4:i + 4 + ln])
            i += 4 + ln
            i += 4 + struct.unpack(">I", r[i:i + 4])[0]
        return blobs

    def sign(self, blob, data):
        r = self.call(bytes([13]) + sshstr(blob) + sshstr(data) + struct.pack(">I", 0))
        return r[5:] if r[0] == 14 else None


def blob_of(pubfile):
    return base64.b64decode(Path(pubfile).read_text().split()[1])


TAGGER_EXT = textwrap.dedent('''
    import json
    from core import Request, check, provider, read_body, rejected_msg, scope_kind

    scope_kind("tag", provider="tagger", levels=[("tag", "tag it", ["tagger:tag"])], default="tag",
               help="tag:NAME (a test kind)")

    def handle(h, sess, method):
        req = Request("tagger", "tag")
        req.actions, req.targets = ["tagger:tag"], [("tag", json.loads(read_body(h))["name"])]
        ok, ev = check(sess, req)
        return h.send_json({"ok": True} if ok else {"error": rejected_msg(req, ev)}, 200 if ok else 403)

    class Tagger:
        name = "tagger"
        routes = [("POST", "/tag", handle)]
        needs_target = False  # on without a tag: entry

        def configure(self, sess, cfg, reg, out):
            return True

    provider(Tagger())
''')


def md_code_blocks(md, marker):
    """{file name: code} of a Markdown file's code blocks whose first lines name a file under marker."""
    out = {}
    for block in re.findall(r"```\w*\n(.*?)```", md.read_text(), re.S):
        for line in block.splitlines()[:2]:
            if line.startswith("# " + marker):
                out[line[len("# " + marker):].strip()] = block
    return out


def unix_post(sock, path, body):
    import http.client

    class C(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.connect(sock)
    c = C("localhost", timeout=30)
    c.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
    r = c.getresponse()
    return r.status, json.loads(r.read() or b"{}")


class FakeAPI(http.server.BaseHTTPRequestHandler):
    """api.github.com for the gh-api extension: records each request, answers with what it got."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *a):
        pass

    def answer(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        FakeAPI.seen.append({"method": self.command, "path": self.path, "auth": self.headers.get("Authorization"),
                             "host": self.headers.get("Host"), "body": body})
        out = json.dumps({"ok": True, "path": self.path}).encode()
        if "needs-scope" in self.path or "not-there" in self.path:  # a token without read:project; a plain 404
            scope = "needs-scope" in self.path
            out = json.dumps({"message": "Forbidden" if scope else "Not Found"}).encode()
            self.send_response(403 if scope else 404)
            self.send_header("X-OAuth-Scopes", "repo, gist")
            self.send_header("X-Accepted-OAuth-Scopes", "read:project" if scope else "repo")
        else:
            self.send_response(200)
        if "gzipped" in self.path:  # as GitHub answers gh, which asks for gzip
            out = gzip.compress(out)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = answer


def make_gh_api_certs(d):
    """The broker's CA and api.github.com certificate, as the gh-api extension would make them
    with openssl; made here with the cryptography module where there's no openssl. False when
    neither is there."""
    d.mkdir(parents=True, exist_ok=True)
    if shutil.which("openssl"):
        return None  # the extension makes them itself
    try:
        import datetime
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except ImportError:
        return False
    now_ = datetime.datetime.now(datetime.timezone.utc)
    cakey, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    caname = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "apod broker gh-api CA")])
    ca = (x509.CertificateBuilder().subject_name(caname).issuer_name(caname).public_key(cakey.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now_).not_valid_after(now_ + datetime.timedelta(days=30))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.NameConstraints([x509.DNSName("api.github.com")], None), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(cakey.public_key()), critical=False)
          .sign(cakey, hashes.SHA256()))
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "api.github.com")]))
            .issuer_name(caname).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now_).not_valid_after(now_ + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("api.github.com")]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(cakey.public_key()), critical=False)
            .sign(cakey, hashes.SHA256()))
    pem = lambda c: c.public_bytes(serialization.Encoding.PEM)
    keypem = lambda k: k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption())
    (d / "ca.pem").write_bytes(pem(ca)), (d / "ca.key").write_bytes(keypem(cakey))
    (d / "leaf.pem").write_bytes(pem(leaf)), (d / "leaf.key").write_bytes(keypem(key))
    return True


FAKE_RAD = textwrap.dedent("""\
    #!/usr/bin/env python3
    # A stand-in for the host's rad: records its arguments and environment in $FAKE_RAD_ONWARD/../rad-ran,
    # and answers rad cob from the real output saved in rad-cob/. A message "locked" finds no key.
    import json, os, sys
    tmp, argv = os.path.dirname(os.environ["FAKE_RAD_ONWARD"]), sys.argv[1:]
    with open(tmp + "/rad-ran", "a") as f:
        f.write(json.dumps({"argv": argv, "home": os.environ.get("RAD_HOME"), "agent": os.environ.get("SSH_AUTH_SOCK")}) + "\\n")
    opts = [a.partition("=")[::2] for a in argv if a.startswith("--")]
    if "--message=locked" in argv:
        print("✗ Error: Identity z6MkfmgSHRM4496zWsk8ymD5vbUqzG9XgSiBVFmPHHvCQHXA not found in agent.")
        sys.exit(1)
    if argv == ["self", "--nid"]:
        nid = os.environ["RAD_HOME"] + "/nid"
        print(open(nid).read() if os.path.exists(nid) else "")
    elif argv[0] != "cob":
        print("ran", *argv)
    elif argv[1] == "list":
        print("\\n".join(sorted(f for f in os.listdir(tmp + "/rad-cob") if len(f) == 40)))
    else:
        for name in [v for k, v in opts if k == "--object"]:
            found = [f for f in sorted(os.listdir(tmp + "/rad-cob")) if f.startswith(name)]
            if not found:
                print(f"✗ Error: revspec '{name}' not found")
                sys.exit(1)
            sys.stdout.write(open(f"{tmp}/rad-cob/{found[0]}").read())
    """)
NID2 = "z6MkfmgSHRM4496zWsk8ymD5vbUqzG9XgSiBVFmPHHvCQHXA"


class BrokerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get("APOD_TEST_TMP") or HERE / "tmp")  # short enough for unix socket paths
        base.mkdir(exist_ok=True)
        cls.tmp = Path(tempfile.mkdtemp(dir=base, prefix="broker-test-"))
        # apod's folders: the new layout, the sockets in a short runtime folder (not under tmp/, which
        # may be deep in the checkout).
        cls.rundir = Path(tempfile.mkdtemp(prefix="apod-run-"))
        cls.layout_env = {"APOD_CONFIG_DIR": str(cls.tmp / "config"), "APOD_DATA_DIR": str(cls.tmp / "data"),
                          "APOD_STATE_DIR": str(cls.tmp / "state"), "XDG_RUNTIME_DIR": str(cls.rundir)}
        cls.P = paths.Layout(dict(cls.layout_env, HOME=str(cls.tmp / "home")))
        bin_ = cls.tmp / "bin"
        bin_.mkdir()
        (bin_ / "gh").write_text(FAKE_GH.replace("@UPSTREAM@", str(cls.tmp / "upstream")))
        (bin_ / "gh").chmod(0o755)
        (bin_ / "git-remote-rad").write_text(FAKE_REMOTE_RAD)
        (bin_ / "git-remote-rad").chmod(0o755)
        (bin_ / "rad").write_text(FAKE_RAD)
        (bin_ / "rad").chmod(0o755)
        (cls.tmp / "rad-cob").mkdir()
        for name in ("apod-git-forward", "apod-sign", "apod-ssh-connect"):
            os.symlink(SHIM, bin_ / name)
        # The user's extensions: one with a scope kind of its own, one that replaces the shipped
        # notify (same name), one that's broken, one that takes a Python module's name; and a
        # notify-send that records its args.
        ext = cls.P.extensions
        ext.mkdir(parents=True)
        (ext / "tagger.py").write_text(TAGGER_EXT)
        (ext / "notify.py").write_text((HERE / "extensions/notify.py").read_text()
                                       .replace('Path(__file__).resolve().parent / "apod-notify"', f'Path("{HERE}/extensions/apod-notify")')
                                       .replace("sends the user a desktop notification", "(the user's own) notifies the user"))
        # broken registers a provider and a scope kind, then fails: both are undone.
        (ext / "broken.py").write_text(textwrap.dedent("""\
            from api import Provider, provider, scope_kind
            scope_kind("broken")
            class B(Provider):
                name = "broken"
                routes = [("POST", "/broken", lambda h, sess, m: h.send_json({}))]
                def configure(self, sess, cfg, reg, out):
                    return True
            provider(B())
            raise RuntimeError('broken on purpose')
            """))
        # Refused at registration: a route that overlaps gh's; on, but needs a provider that isn't.
        (ext / "badroute.py").write_text("from api import Provider, provider\n"
                                         "class P(Provider):\n    name = 'badroute'\n    routes = [('POST', '/gh/x', print)]\n"
                                         "provider(P())\n")
        # EXTENSIONS.md's tutorial, as the guide has it, with a systemctl that records its args.
        for name, code in md_code_blocks(HERE / "EXTENSIONS.md", "~/.config/apod/extensions/").items():
            (ext / name).write_text(code)
            (ext / name).chmod(0o755)
        (bin_ / "systemctl").write_text(f"#!/bin/sh\nprintf '%s ' \"$@\" >> {cls.tmp}/systemctl\necho active\n")
        (bin_ / "systemctl").chmod(0o755)
        (ext / "needy.py").write_text("from api import Provider, provider\n"
                                      "class P(Provider):\n    name = 'needy'\n    requires = ['nothere']\n"
                                      "    def configure(self, sess, cfg, reg, out):\n        return True\n"
                                      "provider(P())\n")
        (ext / "json.py").write_text("raise RuntimeError('should never load')\n")
        (bin_ / "fake-notify").write_text(f"#!/bin/sh\nprintf '%s|' \"$@\" >> {cls.tmp}/notified\n")
        (bin_ / "fake-notify").chmod(0o755)
        # The broker's own desktop notification for a request that waits (one line each).
        (bin_ / "notify-send").write_text(f"#!/bin/sh\nprintf '%s|' \"$@\" >> {cls.tmp}/desktop-notified\necho >> {cls.tmp}/desktop-notified\n")
        (bin_ / "notify-send").chmod(0o755)
        # The host's clipboard, for the clipboard extension: wl-paste reads the test's files.
        (bin_ / "wl-paste").write_text(f"#!/bin/sh\ncase \"$1\" in\n--list-types) cat {cls.tmp}/clip-types ;;\n"
                                       f"--no-newline) [ \"$3\" = \"$(cat {cls.tmp}/clip-is)\" ] && cat {cls.tmp}/clip-data ;;\n"
                                       "*) exit 2 ;;\nesac\n")
        (bin_ / "wl-paste").chmod(0o755)
        # podman, as the display extension asks it for a pod's pid: $tmp/podman-pid (none: no such
        # pod). Anything else fails, as without podman (the broker's pruning then leaves sessions be).
        (bin_ / "podman").write_text(f"#!/bin/sh\ncase \" $* \" in *' label=apod.broker='*) "
                                     f"cat {cls.tmp}/podman-pid 2>/dev/null; exit 0 ;; esac\nexit 125\n")
        (bin_ / "podman").chmod(0o755)
        # The host's Nix: a store with a nix in it (a stub that records how it ran, and as nix daemon
        # --stdio answers what it reads, after daemon:), on PATH through a link as an identity has it, and
        # the daemon's socket (a plain file: the stub doesn't use it).
        cls.nix_store = cls.tmp / "nixstore"
        # NIX_STORE_DIR is a link to it, as /nix is on some hosts (to /var/nix).
        cls.nix_link = cls.tmp / "nixlink"
        os.symlink("nixstore", cls.nix_link)
        nixbin = cls.nix_store / "abc123-nix-2.24.0/bin"
        nixbin.mkdir(parents=True)
        (nixbin / "nix").write_text(textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import json, os, sys
            with open({str(cls.tmp / "nix-ran")!r}, "a") as f:
                f.write(json.dumps({{"argv": sys.argv[1:], "NIX_REMOTE": os.environ.get("NIX_REMOTE"),
                                    "NIX_CONFIG": os.environ.get("NIX_CONFIG")}}) + "\\n")
            if "daemon" in sys.argv:
                os.write(1, b"daemon:")
                while True:
                    data = os.read(0, 65536)
                    if not data:
                        break
                    os.write(1, data)
            """))
        (nixbin / "nix").chmod(0o755)
        os.symlink("nix", nixbin / "nix-build")
        os.symlink(nixbin / "nix", bin_ / "nix")
        (cls.tmp / "nix-daemon-socket").write_text("")
        cls.n = itertools.count()
        # The host's ssh setup: a config entry for "devbox" (an echo server stands in for sshd) and
        # its host key in known_hosts; a user key for logins and one for signing.
        home = cls.tmp / "home"
        (home / ".ssh").mkdir(parents=True)
        cls.echo = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
        threading.Thread(target=cls.echo.serve_forever, daemon=True).start()
        port = cls.echo.server_address[1]
        for k in ("hostkey", "hostkey2", "userkey", "signkey"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", k, "-f", cls.tmp / k], check=True)
        (home / ".ssh/config").write_text(f"Host devbox\n  HostName 127.0.0.1\n  Port {port}\n"
                                          f"Host *\n  UserKnownHostsFile {home}/.ssh/known_hosts\n")
        hk = (cls.tmp / "hostkey.pub").read_text().split()
        (home / ".ssh/known_hosts").write_text(f"[127.0.0.1]:{port} {hk[0]} {hk[1]}\n")
        # Radicle storage: canonical refs and our namespace, and where pushes go on to.
        store = cls.tmp / "radstore" / RID
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", store], check=True)
        rseed = cls.tmp / "rseed"
        subprocess.run(["git", "init", "-q", "-b", "master", rseed], check=True)
        subprocess.run(["git", "-C", rseed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "rad init"], check=True)
        subprocess.run(["git", "-C", rseed, "push", "-q", str(store), "master",
                        f"master:refs/namespaces/{NID}/refs/heads/master"], check=True)
        cls.onward = store
        # Upstream git server with a bare repo acme/widget holding main.
        up = cls.tmp / "upstream"
        (up / "acme").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", up / "acme/widget.git"], check=True)
        seed = cls.tmp / "seed"
        subprocess.run(["git", "init", "-q", "-b", "main", seed], check=True)
        subprocess.run(["git", "-C", seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                        "--allow-empty", "-m", "init"], check=True)
        subprocess.run(["git", "-C", seed, "push", "-q", str(up / "acme/widget.git"), "main"], check=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", up / "other/public.git"], check=True)
        CGIUpstream.root = up
        cls.upstream = socketserver.ThreadingTCPServer(("127.0.0.1", 0), CGIUpstream)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        cls.api = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        cls.gh_api_certs = make_gh_api_certs(cls.P.broker / "gh-api")
        cls.env = host_env(**cls.layout_env, APOD_GH_BIN=str(bin_ / "gh"),
                       APOD_GH_API_UPSTREAM=f"http://127.0.0.1:{cls.api.server_address[1]}",
                       APOD_BROKER_ASK_TIMEOUT="4", HOME=str(home), WAYLAND_DISPLAY="wayland-test", APOD_SSH_CONFIG=str(home / ".ssh/config"),
                       APOD_GH_GIT_UPSTREAM=f"http://127.0.0.1:{cls.upstream.server_address[1]}",
                       FAKE_RAD_ONWARD=str(cls.tmp / "radstore"), FAKE_RAD_NID=NID,
                       NIX_STORE_DIR=str(cls.nix_link), NIX_DAEMON_SOCKET_PATH=str(cls.tmp / "nix-daemon-socket"),
                       NIX_CONFIG="sandbox = false",  # the broker's own: never passed to the daemon it starts
                       PATH=f"{bin_}:{os.environ['PATH']}")
        for k in list(cls.env):
            if k in ("GH_REPO", "SSH_AUTH_SOCK") or k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG")):
                cls.env.pop(k)
        cls.broker = subprocess.Popen([sys.executable, BROKER, "serve"], env=cls.env,
                                      stderr=open(cls.tmp / "broker.log", "w"))
        for _ in range(100):
            if cls.P.admin_sock.exists():
                break
            time.sleep(0.05)
        cls.addClassCleanup(cls.broker.kill)
        cls.sess = cls.register("dev", ["gh:acme/widget"])
        # A clone of acme/widget, as in the pod.
        cls.work = cls.tmp / "work"
        subprocess.run(["git", "init", "-q", "-b", "feature", cls.work], check=True)
        subprocess.run(["git", "-C", cls.work, "remote", "add", "origin", "git@github.com:acme/widget.git"], check=True)
        cls.shim_bin = bin_

    @classmethod
    def tearDownClass(cls):
        cls.broker.terminate()
        cls.broker.wait()
        cls.upstream.shutdown()
        cls.api.shutdown()
        if not os.environ.get("KEEP"):
            shutil.rmtree(cls.tmp, ignore_errors=True)
            shutil.rmtree(cls.rundir, ignore_errors=True)

    @classmethod
    def register(cls, role, scope, user="agentbot", toml="", remotes=(), warnings=None, project=None, extra=(), new=False,
                 fails=False):
        """Register a pod. The identity is one file, idfiles/pN.toml; `toml` is its top-level keys
        and tables. fails=True: the registration is refused, and this returns what the broker said."""
        n = next(cls.n)
        pfile = cls.tmp / "idfiles" / f"p{n}.toml"  # not in the config folder: `apod broker keys` reads those
        pfile.parent.mkdir(parents=True, exist_ok=True)
        pfile.write_text(toml + '\n[git]\nname = "Agent"\nemail = "agent@example.com"\n' + (f'\n[gh]\nuser = "{user}"\n' if user else ""))
        proj = project or cls.tmp / "proj"  # by default a git repository, as a launch folder usually is
        if not project:
            (proj / ".git").mkdir(parents=True, exist_ok=True)
        args = ["register", "--identity", "test", "--identity-file", str(pfile), "--project", str(proj)] + (["--role", role] if role else [])
        for s in scope:
            args += ["--scope", s]
        for u in remotes:
            args += ["--remote", u]
        args += list(extra)
        r = subprocess.run([sys.executable, BROKER, *args], env=cls.env, capture_output=True, text=True)
        if fails:
            assert r.returncode != 0 and not r.stdout, (r.stdout, r.stderr)
            return r.stderr
        assert r.returncode == 0, r.stderr
        if warnings is not None:
            warnings.append(r.stderr)
        sess = json.loads(r.stdout)
        sess["_file"] = pfile
        sess["_home"] = cls.tmp / "data" / "identities" / f"p{n}" / "home"
        for k in sess["need_keys"]:  # what apod does with ssh-add
            subprocess.run(["ssh-add", "-q", k["path"]], env=dict(cls.env, SSH_AUTH_SOCK=sess["agent"]), check=True)
        return sess

    def write_identity(self, name, text):
        """An identity of apod's own (one `apod identities` lists), written as an identity file."""
        p = self.P.identity(name)
        f = Path(p["file"])
        if not f.exists():
            self.addCleanup(f.unlink)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)

    def pod_env(self, sess, forward=None):
        """The pod's environment for a session: its env and git config, paths mapped to the test's."""
        e = dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock"), GIT_TERMINAL_PROMPT="0",
                 GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        e.update({k: v.replace(sess["pod_dir"], sess["dir"]) for k, v in sess["env"].items()})
        cfg = [(k.replace("{forward}", forward or "x"),
                v.replace("/usr/local/bin/", str(self.shim_bin) + "/").replace(sess["pod_dir"], sess["dir"]))
               for k, v in sess["git_config"]] + [("user.name", "Agent"), ("user.email", "agent@example.com")]
        e["GIT_CONFIG_COUNT"] = str(len(cfg))
        for i, (k, v) in enumerate(cfg):
            e[f"GIT_CONFIG_KEY_{i}"], e[f"GIT_CONFIG_VALUE_{i}"] = k, v
        return e

    def gh(self, *args, sess=None, cwd=None, input=None, expect=0, env=None):
        e = dict(self.env, APOD_BROKER_SOCK=str(Path((sess or self.sess)["dir"]) / "broker.sock"), **(env or {}))
        r = subprocess.run([sys.executable, SHIM, *args], cwd=cwd or self.work, env=e, input=input,
                           capture_output=True, text=True)
        if expect is not None:
            self.assertEqual(r.returncode, expect, r.stderr)
        return r

    def ran(self, *args, **kw):
        return json.loads(self.gh(*args, **kw).stdout)

    def admin(self, *args):
        return subprocess.run([sys.executable, BROKER, *args], env=self.env, capture_output=True, text=True)

    def test_allowed_command_runs_with_token_and_repo(self):
        out = self.ran("pr", "list", "--state", "open")
        self.assertEqual(out["argv"], ["pr", "list", "--state=open"])
        self.assertEqual(out["GH_REPO"], "acme/widget")
        self.assertEqual(out["GH_TOKEN"], "tok-agentbot")
        self.assertFalse(out["cwd_has_git"])

    def test_alias_and_current_branch_selector(self):
        self.assertEqual(self.ran("pr", "ls")["argv"][:2], ["pr", "list"])
        self.assertEqual(self.ran("pr", "view")["argv"], ["pr", "view", "feature"])
        self.assertEqual(self.ran("pr", "comment", "-b", "hi")["argv"], ["pr", "comment", "--body=hi", "feature"])

    def test_pr_create_head_and_body_file(self):
        (self.work / "body.md").write_text("the body")
        out = self.ran("pr", "create", "--title", "T", "--body-file", "body.md")
        self.assertIn("--head=feature", out["argv"])
        self.assertEqual(out["files"], {"body.md": "the body"})
        out = self.ran("issue", "comment", "3", "-F", "-", input="from stdin")
        self.assertEqual(out["stdin"], "from stdin")
        r = self.gh("pr", "create", "--fill", expect=1)
        self.assertIn("--fill", r.stderr)

    def test_host_file_paths_are_not_read(self):
        r = self.gh("pr", "create", "--title", "T", "--body-file", "/etc/hostname-nope", expect=1)
        self.assertIn("file not found in the pod", r.stderr)

    def test_host_paths_refused(self):
        r = self.gh("api", "repos/acme/widget/issues", "-F", "body=@/nonexistent/key", expect=1)
        self.assertIn("file not found in the pod: /nonexistent/key", r.stderr)
        r = self.gh("issue", "create", "--title", "x", "--body", "/etc/passwd", expect=1)
        self.assertIn("path on the host", r.stderr)
        r = self.gh("pr", "view", "../../x", expect=1)
        self.assertIn("path on the host", r.stderr)

    def test_out_of_scope_repo_times_out(self):
        r = self.gh("pr", "list", "-R", "evil/repo", expect=1)
        self.assertIn("needs your approval", r.stderr)
        self.assertIn("timed out", r.stderr)
        # -h as a flag's value isn't a help request: gh would run the command.
        r = self.gh("issue", "create", "-R", "evil/repo", "--title", "-h", "--body", "x", expect=1)
        self.assertIn("needs your approval", r.stderr)
        # -R in a cluster of short flags (-d is --delete-branch).
        r = self.gh("pr", "merge", "-dR", "evil/repo", "5", expect=1)
        self.assertIn("out of this session's scope: gh:evil/repo", r.stderr)

    def test_search_across_github(self):
        # A search without --repo or --owner is across GitHub: in scope only with gh-search:*.
        sess = self.register("reader", ["gh:acme/widget", "gh-search:*"])
        self.assertIn("gh-search:*", sess["context"])
        out = self.ran("search", "prs", "--author", "someone", sess=sess)
        self.assertEqual(out["argv"][:2], ["search", "prs"])
        self.assertEqual(self.ran("search", "code", "x", sess=sess)["argv"][:2], ["search", "code"])
        sess = self.register("reader", ["gh:acme/widget", "gh-search:acme"])
        r = self.gh("search", "issues", "--involves", "someone", sess=sess, expect=1)
        self.assertIn("gh-search:* (gh search across GitHub)", r.stderr)
        r = self.gh("search", "issues", "--involves", "someone", sess=sess, expect=1)
        # A level on a kind without levels: refused.
        self.assertIn("gh-search has no level read (it has no levels)", self.register("reader", ["gh-search:acme:read"], fails=True))

    def test_search_with_repo_or_owner(self):
        # --repo and --owner limit a search: in scope where a gh-search: entry says (an owner, a
        # repository), or where gh reads.
        sess = self.register("reader", ["gh:acme/widget", "gh-search:other"])
        self.assertEqual(self.ran("search", "prs", "--repo", "other/thing", sess=sess)["argv"][:2], ["search", "prs"])
        self.assertEqual(self.ran("search", "prs", "--owner", "Other", sess=sess)["argv"][:2], ["search", "prs"])
        self.assertEqual(self.ran("search", "issues", "--repo", "acme/widget", sess=sess)["argv"][:2],
                         ["search", "issues"])
        r = self.gh("search", "issues", "--owner", "elsewhere", sess=sess, expect=1)
        self.assertIn("gh-search:elsewhere (or gh:elsewhere at read)", r.stderr)
        # An owner whose every repository is in scope (gh:OWNER): a search finds only those.
        sess = self.register("reader", ["gh:mclaw", "gh:acme/w*", "gh:b*"])
        self.assertEqual(self.ran("search", "repos", "--owner", "MClaw", sess=sess)["argv"][:2], ["search", "repos"])
        self.assertEqual(self.ran("search", "code", "x", "--owner", "bee", sess=sess)["argv"][:2], ["search", "code"])
        r = self.gh("search", "repos", "--owner", "acme", sess=sess, expect=1)  # only some of acme's
        self.assertIn("gh-search:acme (or gh:acme at read)", r.stderr)


    def test_search_query_terms(self):
        # GitHub takes the query's repo:, org: and user: terms as well as --repo and --owner: each
        # must be in scope. OR, NOT and parentheses could reach past them: across GitHub.
        sess = self.register("reader", ["gh:acme", "gh:agentbot"])
        ok = lambda *a: self.assertEqual(self.ran("search", *a, sess=sess)["argv"][0], "search")
        ok("issues", "repo:acme/widget", "crash")              # limited by the query alone
        ok("code", 'org:"acme"', "token")
        ok("issues", "--owner", "acme", "--", "-repo:other/x")  # an excluded term limits nothing
        ok("prs", "--repo", "acme/widget", "--jq", "map(.title)")  # output flags aren't the query
        ok("repos", "--owner", "@me")                         # the account's login (agentbot)
        ok("issues", "user:@me", "bug")
        r = self.gh("search", "code", "org:secretcorp", "password", "--owner", "acme", sess=sess, expect=1)
        self.assertIn("gh-search:secretcorp (or gh:secretcorp at read)", r.stderr)
        self.assertNotIn("gh:acme", r.stderr)
        r = self.gh("search", "issues", "bug", "OR", "crash", "--owner", "acme", sess=sess, expect=1)
        self.assertIn("gh-search:* (gh search across GitHub)", r.stderr)
        sess = self.register("reader", ["gh-search:*"])  # which gh-search:* allows
        self.assertEqual(self.ran("search", "issues", "bug", "or", "crash", "--owner", "acme", sess=sess)["argv"][0],
                         "search")

    def test_agent_sees_permissions_and_session_name(self):
        sess = self.register("pm", ["gh:acme/widget", "gh-project:acme/11"])
        self.assertIn("project item-edit", sess["context"])
        self.assertIn("gh-project:acme/11", sess["context"])
        self.assertIn("gh auth status", sess["context"])
        r = self.gh("auth", "status", sess=sess)
        self.assertIn("role pm", r.stdout)
        self.assertIn("gh:acme/widget triage", r.stdout)
        self.assertIn("  gh triage: gh:issue create", r.stdout)
        # Claude Code's /rename lands in the transcript, in the identity's home; the TUI shows it.
        d = sess["_home"] / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.tmp / "proj"))
        d.mkdir(parents=True)
        (d / "s1.jsonl").write_text('{"type":"user"}\n{"type":"custom-title","customTitle":"[eco] boards","sessionId":"s1"}\n')
        names = {s["id"]: s.get("name") for s in self.state()["sessions"]}
        self.assertEqual(names[sess["id"]], "[eco] boards")
        with (d / "s1.jsonl").open("a") as f:
            f.write('{"type":"custom-title","customTitle":"renamed","sessionId":"s1"}\n')
        self.assertEqual({s["id"]: s.get("name") for s in self.state()["sessions"]}[sess["id"]], "renamed")
        # The pod writes that file: what isn't a name is ignored, and a name is only printable text.
        for line, want in (('{"type":"custom-title","customTitle":5}', "renamed"), ('["custom-title"]', "renamed"),
                           ('{"type":"custom-title","customTitle":"a\\u0000b\\ud800\\u001b[2J"}', "a b  [2J")):
            with (d / "s1.jsonl").open("a") as f:
                f.write(line + "\n")
            self.assertEqual({s["id"]: s.get("name") for s in self.state()["sessions"]}[sess["id"]], want)

    def state(self):
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(str(self.P.admin_sock))
            s.sendall(b"POST /state HTTP/1.0\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
            data = b"".join(iter(lambda: s.recv(65536), b""))
        return json.loads(data.split(b"\r\n\r\n", 1)[1])

    def test_extension(self):
        self.P.roles.write_text('[roles.dev-notify]\ndefault_level = { gh = "write" }\nallow = ["notify:send"]\n')
        self.addCleanup(self.P.roles.unlink)
        sess = self.register("dev-notify", ["gh:acme/widget"], toml=f'[notify]\nenabled = true\n'
                             f'command = ["{self.tmp}/bin/fake-notify"]\n')
        self.assertIn("notify", sess["providers"])
        self.assertIn(["%s" % (HERE / "extensions/apod-notify"), "/usr/local/bin/apod-notify", "ro"], sess["mounts"])
        self.assertIn("On anything in scope (allow): notify:send", sess["context"])
        self.assertIn("(the user's own) notifies the user", sess["context"])  # the user's notify.py won
        e = dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock"))
        client = [sys.executable, HERE / "extensions/apod-notify"]
        r = subprocess.run([*client, "build", "done"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.tmp / "notified").read_text(), "apod test|build done|")
        # notify:urgent isn't allowed: it waits, then times out.
        r = subprocess.run([*client, "--urgent", "help"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not allowed by any level of what it acts on: notify:urgent", r.stderr)
        # The broken extension was skipped, with a warning in the broker's log; so was json.py.
        log = (self.tmp / "broker.log").read_text()
        self.assertIn("broken.py not loaded", log)
        self.assertIn("json.py not loaded: json is the name of a Python or broker module", log)

    def test_extension_scope_kind(self):
        """A user extension declares its own scope kind (tag:); the broker checks its targets
        against the session's tag: entries, and an unknown kind is ignored with a warning."""
        w = []
        sess = self.register("", ["tag:alpha", "nope:x"], warnings=w)
        self.assertIn("tag:alpha", sess["scope"])
        self.assertIn("no extension provides nope:", w[0])
        self.assertIn("tag:", self.admin("scopes").stdout)
        sock = str(Path(sess["dir"]) / "broker.sock")
        self.assertEqual(unix_post(sock, "/tag", {"name": "alpha"})[0], 200)
        status, body = unix_post(sock, "/tag", {"name": "beta"})  # out of scope: waits, then times out
        self.assertEqual(status, 403)
        self.assertIn("out of this session's scope: tag:beta", body["error"])

    def test_extensions_md_tutorial(self):
        """The systemctl extension from EXTENSIONS.md works as the guide says."""
        sess = self.register("", ["unit:db"], toml='scope = ["unit:web:control"]\n[systemctl]\nenabled = true\n')
        self.assertIn("systemctl", sess["providers"])
        self.assertIn("unit:web.service", sess["scope"])
        self.assertIn("systemctl reaches the host's user services", sess["context"])
        e = dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock"))
        client = [sys.executable, "-I", self.P.extensions / "systemctl"]  # -I: not its folder's json.py
        r = subprocess.run([*client, "--user", "status", "web"], env=e, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, "active\n"), r.stderr)
        self.assertEqual((self.tmp / "systemctl").read_text(), "--user status --no-pager -- web.service ")
        r = subprocess.run([*client, "restart", "db"], env=e, capture_output=True, text=True)
        self.assertIn("systemctl:restart needs control on unit:db.service, which is status", r.stderr)
        r = subprocess.run([*client, "status", "other"], env=e, capture_output=True, text=True)
        self.assertIn("out of this session's scope: unit:other.service", r.stderr)
        r = subprocess.run([*client, "status", "--now", "web"], env=e, capture_output=True, text=True)
        self.assertIn("--now isn't available", r.stderr)
        r = subprocess.run([*client, "--user", "daemon-reload"], env=e, capture_output=True, text=True)
        self.assertIn("only status, start, stop, restart", r.stderr)
        r = subprocess.run([*client, "status", "web", "other"], env=e, capture_output=True, text=True)
        self.assertIn("unit:other.service", r.stderr)
        self.assertEqual((self.tmp / "systemctl").read_text(), "--user status --no-pager -- web.service ")
        r = subprocess.run([*client, "restart", "web"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_extensions_command(self):
        """apod broker extensions: the list, and one extension's guide, roles and scope kinds."""
        out = self.admin("extensions").stdout
        self.assertIn("rad          git fetch and push to rad:// remotes", out)
        self.assertRegex(out, r"systemctl +systemctl --user on the host, for the units in scope  \[.*systemctl.py\]")
        out = self.admin("extensions", "rad").stdout
        self.assertIn("## Radicle\n", out)                       # its section of docs/guides.md
        self.assertNotIn("## Signing commits", out)              # and only that
        self.assertIn("rad write (default): rad:push branch, rad:push patch, rad:push force", out)
        self.assertIn("rad:         rad:RID", out)
        out = self.admin("extensions", "systemctl").stdout     # yours: the module's docstring
        self.assertIn("systemctl: pods run the host's systemctl --user", out)
        self.assertIn("unit:", out)
        self.assertIn("Never allowed: auth *", self.admin("extensions", "gh").stdout)
        r = self.admin("extensions", "nope")
        self.assertIn("no extension 'nope'", r.stderr)

    def test_extension_api_checks(self):
        """What a broken or misdeclared extension registered doesn't stay behind."""
        self.assertNotIn("broken:", self.admin("scopes").stdout)
        for p in ("broken", "badroute", "needy"):
            self.assertNotIn(p, self.sess["providers"])
        self.assertIn("tagger", self.sess["providers"])  # from core import ... still works
        sock = str(Path(self.sess["dir"]) / "broker.sock")
        self.assertEqual(unix_post(sock, "/broken", {})[0], 404)
        log = (self.tmp / "broker.log").read_text()
        self.assertIn("broken on purpose", log)
        self.assertIn("overlaps gh's '/gh'", log)

    def test_keys_lists_and_loads_identity_keys(self):
        key = self.tmp / "identitykey"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "pk", "-f", key], check=True)
        self.write_identity("keyprof", f'scope = ["ssh:devbox"]\n[ssh]\nkey = "{key}"\nttl = "45m"\n')
        r = self.admin("keys")
        self.assertEqual(r.returncode, 0, r.stderr)
        # Its TTL, the identity's own [ssh] ttl, is listed and said when it's loaded.
        self.assertRegex(r.stdout, rf"to load +{key} +45m +keyprof \[ssh\]")
        self.assertIn("stays unlocked for 45m (", r.stderr)
        self.assertIn("[ssh] ttl)", r.stderr)
        self.assertRegex(r.stderr, r"loaded (\d) of \1 key\(s\)")  # with running pods' keys not asked for
        r = self.admin("keys")
        self.assertRegex(r.stdout, rf"loaded +{key} +45m +keyprof \[ssh\]")
        self.assertIn("every key is already loaded", r.stderr)
        # An extension turned off for the identity: its key isn't listed.
        self.write_identity("keyprof", f'[ssh]\nkey = "{key}"\nenabled = false\n')
        self.assertNotIn("keyprof [ssh]", self.admin("keys").stdout)

    def test_key_ttl_by_type_and_by_identity(self):
        """A key's TTL: the identity's own [TYPE] ttl, else config.toml's [TYPE] ttl, else its
        [keys] ttl. Each key the launch asks for says its type, TTL and where that was set."""
        key = self.tmp / "ttlkey"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "tk", "-f", key], check=True)
        self.P.config_file.write_text('[keys]\nttl = "8h"\n[ssh]\nttl = "2h"\n')
        self.addCleanup(self.P.config_file.unlink)

        def need(toml):
            sess = self.register("", ["ssh:devbox"], new=True, toml=f'[ssh]\nkey = "{key}"\n' + toml)
            # gone before the next: a running pod's TTL for the key would count (the shortest)
            self.admin("unregister", sess["id"])
            found = [k for k in sess["need_keys"] if k["path"] == str(key)]
            self.assertTrue(found, sess["need_keys"])
            # register() loaded it, as apod does: out again, for the next launch to ask for it
            subprocess.run(["ssh-add", "-q", "-d", key], env=dict(self.env, SSH_AUTH_SOCK=sess["agent"]),
                           check=True, capture_output=True)
            return found[0]
        k = need("")
        self.assertEqual((k["types"], k["ttl"]), (["ssh"], "2h"))
        self.assertTrue(k["ttl_from"].endswith("config.toml: [ssh] ttl"), k["ttl_from"])
        k = need("ttl = 1800\n")
        self.assertEqual(k["ttl"], "1800s")
        self.assertTrue(k["ttl_from"].endswith(".toml: [ssh] ttl"), k["ttl_from"])
        self.P.config_file.write_text('[keys]\nttl = "8h"\n')
        self.assertEqual(need("")["ttl"], "8h")
        r = self.register("", ["ssh:devbox"], new=True, toml=f'[ssh]\nkey = "{key}"\nttl = "soon"\n', fails=True)
        self.assertIn("[ssh] ttl is 'soon'", str(r))

    def test_state_from_before_the_rename_still_loads(self):
        """A saved session ("profile": the name, "identity": the git author), grants.json ("profiles") and a
        history line ("profile") written before profiles became identities are read as they are now."""
        for k, v in self.layout_env.items():
            os.environ.setdefault(k, v)
        import core
        from unittest import mock
        sess = core.Session({"id": "old1", "profile": "work", "identity": {"name": "A", "email": "a@example.com"}})
        self.assertEqual((sess.identity, sess.git_identity), ("work", {"name": "A", "email": "a@example.com"}))
        new = core.Session(sess.data())  # what it saves is the new form, and reads back the same
        self.assertEqual((new.identity, new.git_identity), (sess.identity, sess.git_identity))
        old_grants = {"profiles": {"work": {"allow": ["gh:pr merge"], "scope": []}}}
        with mock.patch.object(core, "GRANTS", self.tmp / "oldgrants.json"):
            core.GRANTS.write_text(json.dumps(old_grants))
            self.assertEqual(core.load_grants()["identities"]["work"]["allow"], ["gh:pr merge"])

    def test_a_broker_of_another_version_is_told_to_restart(self):
        """ensure() doesn't register with a running broker that doesn't speak this protocol (an older apod's)."""
        for k, v in self.layout_env.items():
            os.environ.setdefault(k, v)
        import core
        from unittest import mock
        with mock.patch.object(core, "client", return_value={"sessions": []}):  # no "protocol": an old broker
            with self.assertRaises(SystemExit) as cm:
                core.ensure(Path("apod-broker"))
        self.assertIn("apod broker restart", str(cm.exception))
        with mock.patch.object(core, "client", return_value={"protocol": core.PROTOCOL}):
            core.ensure(Path("apod-broker"))  # a current one is left alone

    def test_a_key_loaded_again_clears_needs_you(self):
        """A request that failed because its key wasn't loaded leaves "Needs you" once the
        broker's agent holds the session's keys of that type again."""
        from unittest import mock
        for k, v in self.layout_env.items():
            os.environ.setdefault(k, v)
        import core
        key = self.tmp / "needkey"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "nk", "-f", key], check=True)
        sess = core.Session({"id": "keyneed", "identity": "t",
                             "cfg": {"_keys": [{"path": str(key), "confirm": False, "types": ["git-sign"]}]}})
        up = core.agent_refusal("Couldn't find key in agent", "ssh-keygen")
        ev = {"id": 7, "session": "keyneed", "kind": "git-sign", "targets": [], "actions": [], "upstream": up}
        other = dict(ev, id=8, kind="gh", upstream={"refused": "token-scope", "pod_can_fix": False})
        needs = {("keyneed", up["cause"]): ev, ("keyneed", "scope"): other}
        have = set()
        with mock.patch.dict(core.SESSIONS, {"keyneed": sess}), mock.patch.object(core, "NEEDS", needs), \
                mock.patch.object(core, "agent_keys", lambda: have), mock.patch.object(core.herdr, "unblocked"):
            self.assertEqual(core.recheck_key_needs(force=True), [])
            self.assertEqual(len(needs), 2)
            have.add(Path(f"{key}.pub").read_text().split()[1])
            self.assertEqual(core.recheck_key_needs(), [])  # checked a moment ago: not again yet
            self.assertEqual(core.recheck_key_needs(force=True), [ev])
            self.assertEqual(list(needs.values()), [other])

    def test_keys_waits_for_another_apod_asking(self):
        """While another apod asks for keys (it holds keys.lock, next to the broker's agent),
        apod broker keys waits, and doesn't ask for a key that got loaded meanwhile."""
        import fcntl
        key = self.tmp / "waitkey"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "wk", "-f", key], check=True)
        self.write_identity("waitprof", f'scope = ["ssh:devbox"]\n[ssh]\nkey = "{key}"\n')
        self.admin("keys")  # starts the broker if it isn't running; loads the key
        agent = dict(self.env, SSH_AUTH_SOCK=str(self.P.agent_sock))
        subprocess.run(["ssh-add", "-q", "-d", key], env=agent, check=True)
        errf = self.tmp / "waitkey.err"
        with open(self.P.agent_sock.parent / "keys.lock", "w") as lock, open(errf, "w") as errw:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = subprocess.Popen([sys.executable, BROKER, "keys"], env=self.env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=errw, text=True)
            self.addCleanup(lambda: p.poll() is None and p.kill())
            for _ in range(300):  # until it says it waits (or stops)
                if "another apod is asking" in errf.read_text() or p.poll() is not None:
                    break
                time.sleep(0.1)
            self.assertIsNone(p.poll(), "apod broker keys didn't wait for the other apod")
            subprocess.run(["ssh-add", "-q", key], env=agent, check=True)
            p.wait(timeout=30)
        err = errf.read_text()
        self.assertEqual(p.returncode, 0, err)
        self.assertIn("another apod is asking for these keys", err)
        self.assertIn(f"{key}: already unlocked (by another apod)", err)

    def tui(self):
        """The TUI's module, imported here (its core reads the test's folders)."""
        sys.path.insert(0, str(HERE / "broker"))
        for k, v in self.layout_env.items():
            os.environ.setdefault(k, v)
        import tui
        return tui

    def test_terminal_notifications_drop_control_characters(self):
        tui = self.tui()
        seq = tui.notify_seq("osc777", "a;b", "evil\x1b]0;pwned\x07 x")
        self.assertEqual(seq, "\x1b]777;notify;a,b;evil ]0,pwned  x\x1b\\")
        self.assertEqual(tui.notify_seq("bell", "t", "b"), "")

    def test_terminal_guess_inside_a_multiplexer(self):
        """Inside herdr, tmux or screen the TUI rings the bell, which they pass on, rather than send
        a sequence they keep, even with the outer terminal's variables still there; so the broker
        keeps its notify-send. APOD_BROKER_NOTIFY still decides."""
        from unittest import mock
        tui = self.tui()
        cases = [({"TERM_PROGRAM": "ghostty", "TERM": "xterm-ghostty"}, "osc9"),
                 ({"TERM": "xterm-kitty", "KITTY_WINDOW_ID": "1"}, "osc99"),
                 ({"TERM": "xterm-256color", "VTE_VERSION": "7600"}, "osc777"),
                 ({"TERM": "xterm-256color"}, "bell"),
                 # herdr 0.9.2 and later: its own TERM_PROGRAM; VTE_VERSION from a VTE terminal stays.
                 ({"TERM_PROGRAM": "herdr", "TERM": "xterm-256color", "HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p2",
                   "VTE_VERSION": "7600"}, "bell"),
                 # An older herdr: the outer terminal's TERM_PROGRAM.
                 ({"TERM_PROGRAM": "ghostty", "TERM": "xterm-ghostty", "HERDR_PANE_ID": "w1:p2"}, "bell"),
                 # The Herdr app (herdr-core): TERM_PROGRAM=ghostty in its terminals.
                 ({"TERM_PROGRAM": "ghostty", "TERM": "xterm-256color", "HC_TERMINAL_ID": "t8w",
                   "HC_SCOPE": "22661351-4308bf8e2cb47efa9763c645bb4f08cb"}, "bell"),
                 ({"TERM_PROGRAM": "tmux", "TERM": "tmux-256color", "TMUX": "/tmp/tmux-1000/default,1,0",
                   "KITTY_WINDOW_ID": "1"}, "bell"),
                 ({"TERM": "screen-256color", "STY": "1.pts-0", "VTE_VERSION": "7600"}, "bell"),
                 ({"TERM_PROGRAM": "herdr", "HERDR_ENV": "1", "APOD_BROKER_NOTIFY": "osc9"}, "osc9")]
        for env, want in cases:
            with self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(tui.notify_style(), want)
                self.assertEqual(tui.desktop_notifies(tui.notify_style()), want != "bell")
        # "Needs you" in the TUI's own terminal: a Herdr app terminal, not a multiplexer inside one.
        app = {"TERM_PROGRAM": "ghostty", "TERM": "xterm-256color", "HC_TERMINAL_ID": "t8w"}
        for env, want in ((app, True), ({}, False), (dict(app, APOD_HERDR="0"), False),
                          (dict(app, TMUX="/tmp/tmux-1000/default,1,0", TERM_PROGRAM="tmux"), False),
                          (dict(app, HERDR_PANE_ID="w1:p2", TERM_PROGRAM="herdr"), False),
                          (dict(app, ZELLIJ="0"), False)):
            with self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(tui.shows_status(), want)

    def test_tui_settings_in_config_toml(self):
        """[broker] tui_notify and [terminal] herdr, under their variables."""
        from unittest import mock
        tui = self.tui()
        self.addCleanup(self.P.config_file.unlink)
        app = {"TERM_PROGRAM": "ghostty", "TERM": "xterm-256color", "HC_TERMINAL_ID": "t8w"}
        with mock.patch.object(tui, "PATHS", self.P):
            for toml, env, want in (('[broker]\ntui_notify = "osc777"\n', {}, "osc777"), ("[broker]\n", {}, "bell"),
                                    ('[broker]\ntui_notify = "osc777"\n', {"APOD_BROKER_NOTIFY": "osc9"}, "osc9"),
                                    ("", {"TERM_PROGRAM": "ghostty"}, "osc9"),
                                    # A bad one: the bell, whatever the terminal.
                                    ('[broker]\ntui_notify = "loud"\n', {"TERM_PROGRAM": "ghostty"}, "bell"),
                                    ("", {"TERM_PROGRAM": "ghostty", "APOD_BROKER_NOTIFY": "loud"}, "bell")):
                self.P.config_file.write_text(toml)
                with self.subTest(toml=toml, env=env), mock.patch.dict(os.environ, env, clear=True):
                    self.assertEqual(tui.notify_style(), want)
                    self.assertEqual("loud" in toml + str(env), bool(tui.setting("broker", "tui_notify")[1]))
            for toml, env, want in (("", {}, True), ("[terminal]\nherdr = false\n", {}, False),
                                    ("[terminal]\nherdr = false\n", {"APOD_HERDR": "1"}, True),
                                    ("[terminal]\nherdr = true\n", {"APOD_HERDR": "0"}, False),
                                    ('[terminal]\nherdr = "no"\n', {}, True)):
                self.P.config_file.write_text(toml)
                with self.subTest(toml=toml, env=env), mock.patch.dict(os.environ, dict(app, **env), clear=True):
                    self.assertEqual(tui.shows_status(), want)

    def test_tui_marks_and_moves_on(self):
        """Marked requests show a * and their count in the footer's buttons; once the selected one
        is decided, the selection goes on to the next one waiting, else back up the list. One not
        decided (others were, marked) stays selected, and so does a recent one (granted)."""
        tui = self.tui()
        nxt = tui.next_waiting
        self.assertEqual(nxt([1, 2, 3], 1, {1}), 2)
        self.assertEqual(nxt([1, 2, 3], 3, {3}), 2)  # the last: the one above
        self.assertEqual(nxt([1, 2, 3], 2, {1, 2}), 3)
        self.assertEqual(nxt([1, 2, 3], 2, {2, 3}), 1)
        self.assertEqual(nxt([1, 2, 3], 2, {1}), 2)  # not decided: it stays
        self.assertIsNone(nxt([1, 2, 3], 9, {9}))  # a recent one: it stays
        self.assertIsNone(nxt([1], 1, {1}))
        ev = lambda i, prof="p1": {"id": i, "session": "s", "identity": prof, "request": f"gh r{i}", "ts": time.time(),
                                   "decision": "pending"}
        st = {"sessions": [], "pending": [ev(1), ev(2)], "events": [], "ask_timeout": 90}
        rows = [r[1] for r in tui.tui_sections("requests", st, {2})[0][1]]
        self.assertTrue(rows[0].startswith("     1 ") and rows[1].startswith("*    2 "), rows)
        b = dict(tui.tui_buttons("requests", ev(1), marked=[ev(2)]))
        self.assertEqual((b["a"], b["p"], b[" "]), ("Allow 1 once", "1 for identity p1", "Mark"))
        self.assertNotIn(" ", dict(tui.tui_buttons("requests", dict(ev(9), decision="denied"), marked=[ev(2)])))
        b = dict(tui.tui_buttons("requests", ev(2), marked=[ev(1), ev(2, "p2")]))
        self.assertEqual((b["d"], b["p"], b[" "], b["*"]), ("Deny 2", "2 for their identities", "Unmark", "None"))
        self.assertEqual(dict(tui.tui_buttons("requests", ev(1)))["*"], "All")
        # A narrow footer keeps the decisions and Quit, in their order.
        buttons = [(k, f" {k} {label} ") for k, label in tui.tui_buttons("requests", ev(1))]
        keys = lambda *a: ["".join(k for k, _ in row) for row in tui.footer_fit(buttons, *a)]
        self.assertEqual(keys(70), ["aspdq"])
        self.assertEqual(tui.footer_fit(buttons, 999), [buttons])
        # On several rows: all of them if they fit, else the decisions and Quit before the rest.
        self.assertEqual(keys(46, 9), ["as", "pd *", "ym\t", "q"])
        self.assertEqual(keys(46, 2), ["as", "pd*q"])
        self.assertEqual(keys(46, 1), ["asd"])
        # The rest of the terminal: the details get half the room, or what the list leaves.
        layout = lambda *a: ([len(row) for row in tui.tui_layout(*a)[0]], *tui.tui_layout(*a)[1:])
        self.assertEqual(layout(30, 200, buttons, 40, 20), ([10], 2, 12, 12))
        self.assertEqual(layout(30, 200, buttons, 5, 16), ([10], 2, 8, 16))
        self.assertEqual(layout(24, 48, buttons, 6, 9), ([2, 4, 3, 1], 1, 6, 9))
        self.assertEqual(layout(34, 48, buttons, 6, 9), ([2, 4, 3, 1], 2, 13, 9))  # room for a blank line between them
        # What a privileged request asks for shows whole, if need be with fewer buttons.
        self.assertEqual(layout(24, 48, buttons, 6, 12, True), ([2, 4, 3, 1], 1, 3, 12))
        self.assertEqual(layout(24, 48, buttons, 6, 14, True), ([2, 4], 1, 3, 14))
        # Waiting and decided requests: two sections, each under its heading, each scrolled on its
        # own. The waiting ones get the room they need up to half, more if few are decided.
        recent = [dict(ev(i), decision="denied") for i in range(10, 40)]
        sec = tui.tui_sections("requests", dict(st, events=recent), history=True)
        self.assertEqual([(h, len(r)) for h, r in sec],
                         [("Waiting for approval (2)", 2), ("Decisions · all shown (h)", 30)])
        self.assertEqual(tui.section_heights(sec, 20), [2, 15])  # 20 - 2 headings - the blank line
        many = [ev(i) for i in range(1, 40)]
        self.assertEqual(tui.section_heights(tui.tui_sections("requests", dict(st, pending=many, events=recent), history=True), 20),
                         [8, 9])
        self.assertEqual(tui.section_heights(tui.tui_sections("requests", dict(st, pending=many)), 20), [17, 0])
        self.assertEqual(tui.section_heights(tui.tui_sections("requests", dict(st, pending=[])), 20), [1, 16])
        self.assertEqual(tui.scroll(30, 0, 20, 10), 0)
        self.assertEqual(tui.scroll(30, 25, 0, 10), 16)
        self.assertEqual(tui.scroll(30, None, 25, 10), 20)  # nothing selected in it: kept, within the rows
        self.assertEqual(tui.scroll(3, None, 2, 10), 0)
        # A short terminal: the selected row always shows, in its section, under its heading if
        # there's room for that.
        sec = tui.tui_sections("requests", dict(st, events=recent), history=True)
        for height in range(1, 8):
            for sel in (("ev", 2), ("ev", 25)):
                with self.subTest(height=height, sel=sel):
                    lines = tui.tui_lines(sec, sel, {}, height)
                    self.assertLessEqual(len(lines), height)
                    self.assertIn(sel, [l[0] for l in lines])
                    self.assertEqual(lines[0][2] == "head", height >= 2)

    def test_tui_counts_what_the_scope_allowed(self):
        """The decided requests: those the scope allowed are counted, not listed, unless one failed then;
        while something waits, only the last three show, and the selected one."""
        tui = self.tui()
        ev = lambda i, decision="allowed", **kw: dict({"id": i, "decision": decision, "exit": 0}, **kw)
        shown = lambda *a: ([e["id"] for e in tui.tui_decided(*a)[0]], tui.tui_decided(*a)[1])
        events = [ev(1), ev(2, exit=200), ev(3, exit=None), ev(4, "pending"), ev(5, "denied by you")]
        self.assertEqual(shown(events, [], False, None), ([5], "Decisions · 3 allowed by scope hidden (h)"))
        self.assertEqual(shown(events, [], True, None), ([5, 3, 2, 1], "Decisions · all shown (h)"))
        self.assertEqual(shown(events[3:], [], False, None), ([5], "Decisions"))
        # Allowed, then it failed: GitHub refused it, gh failed, a command's exit, an HTTP status.
        failed = [ev(6, upstream={"by": "gh"}), ev(7, exit=1), ev(8, exit=255), ev(9, exit=-9), ev(10, exit=404)]
        self.assertEqual(shown(events + failed, [], False, None)[0], [10, 9, 8, 7, 6, 5])
        self.assertEqual(shown(events + failed, [ev(4)], False, None),
                         ([10, 9, 8], "Decisions · 3 older, 3 by scope hidden (h)"))
        self.assertEqual(shown(events + failed, [ev(4)], False, ("ev", 5))[0], [10, 9, 8, 5])
        # A window's start and what ran in it aren't the scope's.
        self.assertEqual(shown([ev(1, "allowed (20s left)"), ev(2, "started")], [], False, None)[0], [2, 1])

    def test_gh_help_in_either_layout(self):
        # The broker learns gh's flags from its --help, and gh 2.104 changed how it lists booleans. In
        # either layout, `-dR other/repo` is -d and -R other/repo (the repository the scope checks),
        # and --admin the flag of `pr merge --admin`. The rest of the tests read the runner's gh.
        sys.path.insert(0, str(HERE / "broker"))
        sys.path.append(str(HERE / "extensions"))
        for k, v in self.layout_env.items():
            os.environ.setdefault(k, v)
        import api
        import gh
        usage = "USAGE\n  gh pr merge [<number> | <url> | <branch>] [flags]\n\n"
        before_2_104 = usage + textwrap.dedent("""\
            FLAGS
                  --admin                   Use administrator privileges to merge a pull request
              -d, --delete-branch           Delete the local and remote branch after merge
              -t, --subject text            Subject text for the merge commit

            INHERITED FLAGS
                  --help                     Show help for command
              -R, --repo [HOST/]OWNER/REPO   Select another repository using the [HOST/]OWNER/REPO format
            """)
        since_2_104 = usage + textwrap.dedent("""\
            FLAGS
                  --admin[=true|false]           Use administrator privileges to merge a pull request
              -d, --delete-branch[=true|false]   Delete the local and remote branch after merge
              -t, --subject text                 Subject text for the merge commit

            INHERITED FLAGS
                  --help[=true|false]        Show help for command
              -R, --repo [HOST/]OWNER/REPO   Select another repository using the [HOST/]OWNER/REPO format
            """)
        for text in (before_2_104, since_2_104):
            s = gh.parse_help(text, ["pr", "merge"])
            self.assertEqual(s.canon, ["pr", "merge"])
            self.assertEqual(s.flags, {"admin": None, "delete-branch": None, "subject": "text", "help": None,
                                       "repo": "[HOST/]OWNER/REPO"})
            self.assertEqual(s.short, {"d": "delete-branch", "t": "subject", "R": "repo"})
            self.assertEqual(gh.parse_flags(s, ["-dR", "other/repo", "5"]),
                             ([("delete-branch", None), ("repo", "other/repo")], ["5"]))
            self.assertEqual(gh.parse_flags(s, ["21", "--admin"]), ([("admin", None)], ["21"]))
        # An optional value comes only after =: --commit abc is --commit and a positional abc.
        s = gh.parse_help('FLAGS\n  -c, --commit string[="last"]   Select another commit\n'
                          '      --help[=true|false]        Show help for command\n', ["browse"])
        self.assertEqual(gh.parse_flags(s, ["--commit", "abc"]), ([("commit", None)], ["abc"]))
        self.assertEqual(gh.parse_flags(s, ["--commit=abc"]), ([("commit", "abc")], []))
        # A layout it doesn't know: no gh rather than flags it can't check.
        with self.assertRaisesRegex(api.BrokerError, "layout the broker doesn't read"):
            gh.parse_help(usage + "FLAGS\n  --admin=BOOL   Use administrator privileges\n"
                          "  --help=BOOL    Show help for command\n", ["pr", "merge"])

    def test_links_in_text_are_not_targets(self):
        body = "see https://github.com/other/research and https://github.com/orgs/other/projects/3"
        out = self.ran("issue", "create", "--title", "https://github.com/other/x", "--body", body)
        self.assertEqual(out["argv"][:2], ["issue", "create"])
        r = self.gh("pr", "view", "https://github.com/evil/repo/pull/1", expect=1)  # a positional URL is a target
        self.assertIn("evil/repo", r.stderr)

    def test_hard_deny(self):
        r = self.gh("api", "user", expect=1)  # not in role: asks
        self.assertIn("api GET /user", r.stderr)
        r = self.gh("secret", "list", expect=1)
        self.assertIn("not allowed by any level of what it acts on: gh:secret list", r.stderr)
        r = self.gh("extension", "list", expect=1)
        self.assertIn("never allowed", r.stderr)

    def load_shim(self):
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader
        loader = SourceFileLoader("pod_shim", str(SHIM))
        m = module_from_spec(spec_from_loader("pod_shim", loader))
        loader.exec_module(m)
        return m

    def unseal(self, m, sk, sealed):
        """crypto_box_seal_open, with the shim's primitives: the plaintext, or None if the tag is wrong."""
        sealed = base64.b64decode(sealed)
        pk, epk = m.x25519(sk, (9).to_bytes(32, "little")), sealed[:32]
        nonce = hashlib.blake2b(epk + pk, digest_size=24).digest()
        key = m._salsa(m.x25519(sk, epk), bytes(16), hsalsa=True)
        tag, ct = sealed[32:48], sealed[48:]
        sub = m._salsa(key, nonce[:16], hsalsa=True)
        stream = b"".join(m._salsa(sub, nonce[16:] + i.to_bytes(8, "little")) for i in range((len(ct) + 95) // 64))
        if m._poly1305(ct, stream[:32]) != tag:
            return None
        return bytes(a ^ b for a, b in zip(ct, stream[32:]))

    def test_sealing_matches_libsodium(self):
        """The shim's X25519 (RFC 7748's vector) and crypto_box_seal (a vector from tweetnacl, with
        a fixed ephemeral key)."""
        m = self.load_shim()
        self.assertEqual(m.x25519(bytes.fromhex("a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4"),
                                  bytes.fromhex("e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c")).hex(),
                         "c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552")
        pk = m.x25519(bytes(range(32)), (9).to_bytes(32, "little"))
        from unittest import mock
        # Put back after: it's the secrets module of this whole process.
        with mock.patch.object(m.secrets, "token_bytes", lambda n: bytes(range(32, 64))):
            self.assertEqual(m.seal(b"hello, sealed world", pk).hex(), SEALED_VECTOR)
        self.assertEqual(self.unseal(m, bytes(range(32)), base64.b64encode(m.seal(b"x" * 300, pk))), b"x" * 300)

    def test_env_file_read_as_godotenv(self):
        """gh secret set -f reads the file as gh does: godotenv v1.5.1, gh's version (the expected
        values are what it gives; the shim's port was also compared with it on generated files).
        Its quirks too: the last " #" starts a comment, a backslash before a quote escapes it,
        $NAME is only a name read before it, and an unquoted value's invalid UTF-8 is U+FFFD."""
        m = self.load_shim()
        text = (b'A=1\nB=${A}_x\nC="a\\tb"\nD=x # y # z\nE="C:\\\\" # "\nF="q\\"r"\nG=\'s $A\'\nH="m\nline  "\n'
                b'I=$HOME\nJ="\\$A"\nK="x" # c\nL=caf\xe9\nM="caf\xe9"\n')
        self.assertEqual(m.parse_dotenv(text), {
            "A": b"1", "B": b"1_x", "C": b"atb", "D": b"x # y", "E": b'C:\\" # ', "F": b'q"r', "G": b"s $A",
            "H": b"m\nline  ", "I": b"", "J": b"$A", "K": b"x", "L": "café".replace("é", "\ufffd").encode(),
            "M": b"caf\xe9"})
        for bad in (b'A="open\nB=2', b"A\nB=2", b"A-B=1"):
            with self.assertRaises(SystemExit):
                m.parse_dotenv(bad)

    def test_secret_set_sealed_in_the_pod(self):
        """gh secret set: the shim reads the value (piped, --body, an env file), seals it with the
        public key it reads through the broker, and the broker PUTs only the ciphertext."""
        m = self.load_shim()
        sk = hashlib.sha256(b"test key").digest()
        keyfile, puts = self.tmp / "secret-key.json", self.tmp / "secret-puts"
        keyfile.write_text(json.dumps({"key_id": "568250167242549743",
                                       "key": base64.b64encode(m.x25519(sk, (9).to_bytes(32, "little"))).decode()}))
        self.addCleanup(puts.unlink, missing_ok=True)
        sess = self.register("dev", ["gh:acme/widget", "gh-owner:acme"],
                             toml='allow = ["gh:secret set", "gh:api GET /orgs/*/secrets/public-key"]\n')

        def put():
            got = [json.loads(x) for x in puts.read_text().splitlines()]
            puts.unlink()
            return got

        r = self.gh("secret", "set", "API_TOKEN", sess=sess, input="piped s3cret\n")
        self.assertIn("✓ Set Actions secret API_TOKEN for acme/widget", r.stderr)
        [p] = put()
        self.assertEqual((p["path"], p["args"], p["token"]),
                         ("repos/acme/widget/actions/secrets/API_TOKEN", ["--input", "-"], "tok-agentbot"))
        self.assertEqual(p["body"]["key_id"], "568250167242549743")
        self.assertEqual(self.unseal(m, sk, p["body"]["encrypted_value"]), b"piped s3cret")
        # The value never reaches the broker: not in its log, which says it was sealed.
        log = self.P.log.read_text()
        self.assertNotIn("s3cret", log)
        self.assertIn("gh secret set API_TOKEN  (values sealed in the pod)", log)

        self.gh("secret", "set", "-bfrom-body", "DEP", "--app=dependabot", "-R", "acme/widget", sess=sess)
        [p] = put()
        self.assertEqual(p["path"], "repos/acme/widget/dependabot/secrets/DEP")
        self.assertEqual(self.unseal(m, sk, p["body"]["encrypted_value"]), b"from-body")

        (self.work / "s.env").write_text('# comment\nexport ONE=1\nTWO="two\\nzq-lines" # note\nTHREE=\'a # b\'\nFOUR=plain # note\n')
        self.addCleanup((self.work / "s.env").unlink)
        self.gh("secret", "set", "-f", "s.env", "--env", "prod", sess=sess)
        got = {p["path"]: self.unseal(m, sk, p["body"]["encrypted_value"]) for p in put()}
        self.assertEqual(got, {"repos/acme/widget/environments/prod/secrets/ONE": b"1",
                               "repos/acme/widget/environments/prod/secrets/TWO": b"two\nzq-lines",
                               "repos/acme/widget/environments/prod/secrets/THREE": b"a # b",
                               "repos/acme/widget/environments/prod/secrets/FOUR": b"plain"})
        self.assertNotIn("zq-lines", self.P.log.read_text())

        # An organization secret for some of its repositories: set at the owner, for each repository.
        self.gh("secret", "set", "ORG_ONE", "--org", "acme", "--repos", "widget", "-b", "v", sess=sess)
        [p] = put()
        self.assertEqual(p["path"], "orgs/acme/actions/secrets/ORG_ONE")
        self.assertEqual((p["body"]["visibility"], p["body"]["selected_repository_ids"]), ("selected", [1017]))
        r = self.gh("secret", "set", "ORG_TWO", "--org", "acme", "--repos", "elsewhere", "-b", "v", sess=sess, expect=1)
        self.assertIn("out of this session's scope: gh:acme/elsewhere", r.stderr)
        # For all (or private) of its repositories: checked at every repository of the organization.
        r = self.gh("secret", "set", "ORG_ALL", "--org", "acme", "--visibility", "all", "-b", "v", sess=sess, expect=1)
        self.assertIn("out of this session's scope: gh:acme/*", r.stderr)
        self.assertFalse(puts.exists())

        # --no-store prints the sealed value; nothing is stored.
        r = self.gh("secret", "set", "X", "--no-store", "-b", "shown", sess=sess)
        self.assertEqual(self.unseal(m, sk, r.stdout.strip()), b"shown")
        self.assertFalse(puts.exists())

    def test_secret_set_refused_unsealed(self):
        """A secret set that didn't come through the shim's sealing (the value in the clear) is refused."""
        sess = self.register("dev", ["gh:acme/widget"], toml='allow = ["gh:secret set"]\n')
        code = (f"import importlib.machinery as l, importlib.util as u, sys\n"
                f"ld = l.SourceFileLoader('s', {str(SHIM)!r}); m = u.module_from_spec(u.spec_from_loader('s', ld))\n"
                f"ld.exec_module(m); sys.exit(m.call(['secret', 'set', 'X', '--body', 'cl3ar-val']))\n")
        r = subprocess.run([sys.executable, "-c", code], cwd=self.work, capture_output=True, text=True,
                           env=dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock")))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("needs the value sealed in the pod", r.stderr)
        self.assertNotIn("cl3ar-val", self.P.log.read_text())

    def test_variable_set_reads_stdin(self):
        sess = self.register("dev", ["gh:acme/widget"], toml='allow = ["gh:variable set"]\n')
        out = self.ran("variable", "set", "V", sess=sess, input="piped value\n")
        self.assertEqual((out["argv"], out["stdin"]), (["variable", "set", "V"], "piped value"))
        out = self.ran("variable", "set", "V", "-b", "x", sess=sess, input="ignored")
        self.assertEqual(out["stdin"], "")

    def test_approve_once_and_for_session(self):
        sess = self.register("dev", ["gh:acme/widget"])  # its own: approving raises the repository's level
        p = subprocess.Popen([sys.executable, SHIM, "pr", "merge", "7", "--squash"], cwd=self.work,
                             env=dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock")),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        eid = None
        for _ in range(40):
            time.sleep(0.1)
            out = self.admin("pending").stdout
            if "pr merge" in out:
                eid = out.split()[0]
                break
        self.assertIsNotNone(eid, "request didn't show as pending")
        self.assertEqual(self.admin("allow", eid).returncode, 0)
        o, e = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, e)
        self.assertEqual(json.loads(o)["argv"], ["pr", "merge", "--squash", "7"])
        # Not granted beyond once: rejected again; then granted for the session, it passes: the
        # repository is at maintain for the session, not every repository.
        r = self.gh("pr", "merge", "8", sess=sess, expect=1)
        self.assertIn("gh:pr merge needs maintain on gh:acme/widget, which is write", r.stderr)
        eid = r.stderr.split("apod broker allow ")[1].split()[0]
        self.assertEqual(self.admin("allow", eid, "--session").returncode, 0)
        self.gh("pr", "merge", "8", sess=sess)
        self.assertIn("gh:acme/widget:maintain", self.admin("sessions").stdout)
        r = self.gh("pr", "merge", "8", "-R", "acme/other", sess=sess, expect=1)
        self.assertIn("out of this session's scope: gh:acme/other", r.stderr)

    def test_herdr_pane_blocked_while_waiting(self):
        """A pod launched from a herdr pane: the pane is reported blocked while a request waits for
        approval, and released when it's decided or times out (or the herdr socket is gone)."""
        calls = []
        path = str(self.tmp / "herdr.sock")
        srv = socketserver.ThreadingUnixStreamServer(path, type("H", (socketserver.StreamRequestHandler,), {
            "handle": lambda h: (calls.append(json.loads(h.rfile.readline())),
                                 h.wfile.write(json.dumps({"id": calls[-1]["id"], "result": {}}).encode() + b"\n"))}))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        sess = self.register("dev", ["gh:acme/widget"], extra=["--herdr-pane", "w1:p2", "--herdr-socket", path,
                                                              "--herdr-agent", "claude"])
        env = dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock"))

        def merge(n):
            return subprocess.Popen([sys.executable, SHIM, "pr", "merge", n], cwd=self.work, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def methods(n=0):
            """The methods called so far; with n, once there are that many (calls go out in the background)."""
            for _ in range(50 if n else 1):
                if len(calls) >= n:
                    break
                time.sleep(0.1)
            return [c["method"] for c in calls]

        def waiting():
            for _ in range(40):
                time.sleep(0.1)
                if "pane.report_agent" in methods():
                    return
            self.fail("the pane wasn't reported")

        # Allowed once: blocked, then released.
        p = merge("21")
        waiting()
        c = calls[0]
        self.assertEqual((c["method"], c["params"]["pane_id"], c["params"]["state"], c["params"]["agent"]),
                         ("pane.report_agent", "w1:p2", "blocked", "claude"))
        self.assertTrue(c["params"]["source"].startswith("apod:"))
        self.assertIn("pr merge", c["params"]["message"])
        self.assertEqual(methods(), ["pane.report_agent"])  # still waiting: not released
        eid = next(l.split()[0] for l in self.admin("pending").stdout.splitlines() if "pr merge 21" in l)
        self.admin("deny", eid)
        p.communicate(timeout=10)
        self.assertEqual(methods(2), ["pane.report_agent", "pane.release_agent"])
        self.assertEqual(calls[1]["params"]["pane_id"], "w1:p2")
        # Nobody answers: released when it times out (APOD_BROKER_ASK_TIMEOUT is 4).
        del calls[:]
        p = merge("22")
        p.communicate(timeout=15)
        self.assertEqual(methods(2), ["pane.report_agent", "pane.release_agent"])
        # herdr gone: the request still waits and is decided as usual.
        srv.shutdown()
        os.unlink(path)
        del calls[:]
        out, err = merge("23").communicate(timeout=15)
        self.assertEqual(calls, [])
        self.assertIn("timed out", err)

    def test_herdr_app_terminal_blocked_while_waiting(self):
        """A pod launched from a Herdr app terminal: the broker writes the terminal's status (OSC
        7501, as Claude Code does) as blocked while a request waits, and as working once it's
        decided or times out. Only a /dev/pts device, and only for an agent that writes its own."""
        import pty
        import select
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        sess = self.register("dev", ["gh:acme/widget"], extra=["--status-tty", os.ttyname(slave),
                                                              "--status-agent", "claude"])
        env = dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock"))

        def merge(n):
            return subprocess.Popen([sys.executable, SHIM, "pr", "merge", n], cwd=self.work, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def written(until, timeout=10):
            buf, end = b"", time.time() + timeout
            while until not in buf and time.time() < end:
                if select.select([master], [], [], 0.1)[0]:
                    buf += os.read(master, 65536)
            return buf

        blocked = rb"\x1b\]7501;state=blocked:app=claude-code:kind=permission:msg=([A-Za-z0-9+/=]+)\x1b\\"
        working = b"\x1b]7501;state=working:app=claude-code\x1b\\"
        # Denied: blocked, with the request as the message; then working.
        p = merge("31")
        m = re.search(blocked, written(b"\x1b\\"))
        self.assertIsNotNone(m)
        self.assertIn("apod broker: gh pr merge 31", base64.b64decode(m.group(1)).decode())
        eid = next(l.split()[0] for l in self.admin("pending").stdout.splitlines() if "pr merge 31" in l)
        self.admin("deny", eid)
        p.communicate(timeout=10)
        self.assertEqual(written(working), working)
        # Nobody answers (APOD_BROKER_ASK_TIMEOUT is 4): working once it times out.
        p = merge("32")
        self.assertRegex(written(b"\x1b\\"), blocked)
        p.communicate(timeout=15)
        self.assertEqual(written(working), working)
        # What apod passes is checked: a pts device only, an agent that writes its own status.
        sys.path.insert(0, str(HERE / "broker"))
        import herdr
        for tty, agent in (("/tmp/x", "claude"), ("/dev/pts/3/../../tmp/x", "claude"), ("/dev/pts/3", "bash"),
                           ("/dev/pts/3", "opencode"), ("", "claude")):
            self.assertIsNone(herdr.tty_target(tty, agent), (tty, agent))

    def test_tui_in_a_herdr_app_terminal_needs_you(self):
        """apod broker ui in a Herdr app terminal says "needs you" in its own terminal (OSC 7501,
        app=apod-broker) while a request waits, where you approve; the agent's terminal is left
        alone then. Once the TUI quits, it clears its status and the agent's terminal is marked again."""
        import fcntl
        import pty
        import select
        import struct
        import termios
        agent_m, agent_s = pty.openpty()
        self.addCleanup(os.close, agent_m)
        self.addCleanup(os.close, agent_s)
        sess = self.register("dev", ["gh:acme/widget"], extra=["--status-tty", os.ttyname(agent_s),
                                                              "--status-agent", "claude"])
        env = dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock"))

        def merge(n):
            return subprocess.Popen([sys.executable, SHIM, "pr", "merge", n], cwd=self.work, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def reader(fd):
            out = [b""]

            def until(marker, timeout=8):
                end = time.time() + timeout
                while marker not in out[0] and time.time() < end:
                    if select.select([fd], [], [], 0.1)[0]:
                        try:
                            out[0] += os.read(fd, 65536)
                        except OSError:
                            break
                return marker in out[0]
            return out, until

        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
        ui = subprocess.Popen([sys.executable, BROKER, "ui"], stdin=slave, stdout=slave, stderr=slave,
                              env=dict(self.env, TERM="xterm-256color", HC_TERMINAL_ID="t8w"), start_new_session=True)
        os.close(slave)
        self.addCleanup(lambda: ui.poll() is None and ui.kill())
        tui, tui_until = reader(master)
        agent, agent_until = reader(agent_m)
        clear = b"\x1b]7501;state=clear\x1b\\"  # nothing waits: no status (idle would be "done" after blocked)
        self.assertTrue(tui_until(clear), tui[0][-500:])
        time.sleep(1.5)  # it has polled: the broker knows it's open
        p = merge("41")
        m = None
        if tui_until(b"state=blocked:app=apod-broker"):
            tui_until(b"\x1b\\", timeout=2)
            m = re.search(rb"\x1b\]7501;state=blocked:app=apod-broker:kind=permission:msg=([A-Za-z0-9+/=]+)\x1b\\", tui[0])
        self.assertIsNotNone(m, tui[0][-800:])
        self.assertIn("pr merge 41", base64.b64decode(m.group(1)).decode())
        eid = next(l.split()[0] for l in self.admin("pending").stdout.splitlines() if "pr merge 41" in l)
        tui[0] = b""
        self.admin("deny", eid)
        p.communicate(timeout=10)
        self.assertTrue(tui_until(clear), tui[0][-500:])
        self.assertFalse(agent_until(b"7501", timeout=0.5), agent[0])  # the agent's terminal: nothing
        # The TUI quits while a request waits: it clears its status, and the agent's terminal shows
        # that request at once.
        p = merge("42")
        self.assertTrue(tui_until(b"state=blocked:app=apod-broker"), tui[0][-300:])
        self.assertFalse(agent_until(b"7501", timeout=0.5), agent[0])
        tui[0] = b""
        os.write(master, b"q")
        ui.wait(timeout=5)
        self.assertTrue(tui_until(b"\x1b]7501;state=clear\x1b\\", timeout=2), tui[0][-300:])
        os.close(master)
        self.assertTrue(agent_until(b"state=blocked:app=claude-code"), agent[0])
        eid = next(l.split()[0] for l in self.admin("pending").stdout.splitlines() if "pr merge 42" in l)
        self.admin("deny", eid)
        p.communicate(timeout=10)
        self.assertTrue(agent_until(b"state=working:app=claude-code"), agent[0])

    def test_api_rest(self):
        self.ran("api", "repos/{owner}/{repo}/pulls")
        self.ran("api", "/repos/acme/widget/issues/1/comments", "-f", "body=x")
        r = self.gh("api", "-X", "DELETE", "repos/acme/widget/git/refs/heads/x", expect=1)
        self.assertIn("api DELETE /repos/{repo}/git/refs/heads/x", r.stderr)
        r = self.gh("api", "repos/evil/repo/pulls", expect=1)
        self.assertIn("out of this session's scope: gh:evil/repo", r.stderr)
        r = self.gh("api", "--hostname", "ghe.example.com", "user", expect=1)
        self.assertIn("only github.com", r.stderr)

    def test_graphql(self):
        q = 'query{ repository(owner:"acme", name:"widget"){ issues(first:1){nodes{title}} } }'
        self.ran("api", "graphql", "-f", f"query={q}")
        q = 'query($o:String!,$n:String!){ repository(owner:$o, name:$n){ id } }'
        self.ran("api", "graphql", "-f", f"query={q}", "-f", "o=acme", "-f", "n=widget")
        r = self.gh("api", "graphql", "-f", f"query={q}", "-f", "o=evil", "-f", "n=x", expect=1)
        self.assertIn("evil/x", r.stderr)
        r = self.gh("api", "graphql", "-f", "query={ viewer { login } }", expect=1)
        self.assertIn("graphql query viewer", r.stderr)
        m = 'mutation($id:ID!){ addComment(input:{subjectId:$id, body:"x"}){ clientMutationId } }'
        self.ran("api", "graphql", "-f", f"query={m}", "-f", "id=I_kwDOAAA333")
        r = self.gh("api", "graphql", "-f", "query=mutation{ deleteRepository(input:{}){ clientMutationId } }", expect=1)
        self.assertIn("graphql mutation deleteRepository", r.stderr)
        (self.work / "q.graphql").write_text('{ repository(owner:"acme", name:"widget"){ id } }')
        self.ran("api", "graphql", "-F", "query=@q.graphql")
        # GraphQL only through "api graphql", where the query is checked.
        for ep in ("/graphql", "https://api.github.com/graphql"):
            r = self.gh("api", ep, "-f", "query={ viewer { login } }", expect=1)
            self.assertIn("use gh api graphql", r.stderr)
        r = self.gh("api", "repos/acme/widget%2F..%2F..%2Fevil%2Fx", expect=1)
        self.assertIn("encoded", r.stderr)

    def test_projects_pm(self):
        w = []
        pm = self.register("pm", ["gh:acme/widget", "gh-project:acme/5"], warnings=w)
        self.assertEqual([e for e in pm["scope"] if e != "gh:@public"][:2], ["gh:acme/widget", "gh-project:acme/5"])
        self.ran("project", "item-list", "5", "--owner", "acme", sess=pm)
        r = self.gh("project", "item-edit", "--project-id", "PVT_kwDOBBB222", "--id", "PVTI_lADOAAA444", sess=pm, expect=1)
        self.assertIn("gh-project:evil/9", r.stderr)
        self.ran("project", "item-edit", "--project-id", "PVT_kwDOAAA111", "--id", "PVTI_lADOAAA444", "--text", "t", sess=pm)
        r = self.gh("project", "item-edit", "--project-id", "PVT_kwDOAAA111", "--id", "junk", sess=pm, expect=1)
        self.assertIn("unscoped: node junk", r.stderr)
        r = self.gh("project", "item-list", "6", "--owner", "acme", sess=pm, expect=1)
        self.assertIn("gh-project:acme/6", r.stderr)
        r = self.gh("pr", "create", "--title", "x", "--body", "y", sess=pm, expect=1)
        self.assertIn("gh:pr create needs write on gh:acme/widget, which is triage", r.stderr)

    def levels(self, sess):
        """{entry: level} of a session, as apod broker sessions shows them."""
        st = next(x for x in self.state()["sessions"] if x["id"] == sess["id"])
        return {e.rpartition(":")[0] if e.count(":") > 1 else e: e.rpartition(":")[2] for e in st["scope_list"]}

    def test_levels(self):
        """Each entry at its level (KIND:VALUE:LEVEL); gh alone, the project entry: origin and its
        forks; an exact name over a pattern, an entry written over the project entry, then the
        highest; an action checked only against the targets whose kind lists it."""
        origin = "git@github.com:acme/widget.git"
        remotes = [origin, "https://github.com/octo/widget", "https://github.com/other/thing"]
        w = []
        self.assertIn("gh has no level wrte", self.register("dev", ["gh:acme:read", "gh:x/y:wrte"], fails=True))
        sess = self.register("dev", ["gh:acme:read", "gh:acme/secret:triage", "gh-project:acme/18:write"],
                             remotes=remotes, extra=["--origin", origin], warnings=w)
        self.assertIn("github.com/other/thing isn't in scope", w[0])
        lv = self.levels(sess)
        self.assertEqual((lv["gh:acme/*"], lv["gh:acme/widget"], lv["gh:octo/widget"], lv["gh:acme/secret"]),
                         ("read", "write", "write", "triage"))
        self.assertNotIn("gh:other/thing", lv)
        self.assertIn("gh:acme/widget write (implied)", sess["context"])
        self.ran("pr", "create", "--title", "t", "--body", "b", "-R", "acme/widget", sess=sess)  # exact over the pattern
        r = self.gh("pr", "create", "--title", "t", "--body", "b", "-R", "acme/rfp", sess=sess, expect=1)
        self.assertIn("gh:pr create needs write on gh:acme/rfp, which is read", r.stderr)
        self.ran("pr", "list", "-R", "acme/rfp", sess=sess)
        r = self.gh("pr", "create", "--title", "t", "--body", "b", "-R", "acme/secret", sess=sess, expect=1)
        self.assertIn("gh:pr create needs write on gh:acme/secret, which is triage", r.stderr)  # exact, not the pattern
        # --add-project names a board by title: looked up, and that board checked at write.
        self.ran("issue", "edit", "5", "--add-project", "Roadmap", sess=sess)
        r = self.gh("issue", "edit", "5", "--add-project", "Ops", sess=sess, expect=1)
        self.assertIn("out of this session's scope: gh-project:acme/19", r.stderr)
        r = self.gh("issue", "edit", "5", "--add-project", "Nope", sess=sess, expect=1)
        self.assertIn("a project titled 'Nope'", r.stderr)
        self.ran("repo", "list", "acme", sess=sess)  # gh:acme at read: its repositories may be listed
        # A board at write; the issue it adds only needs to be in scope (gh doesn't list item-add).
        self.ran("project", "item-add", "18", "--owner", "acme", "--url", "https://github.com/acme/rfp/issues/5", sess=sess)
        r = self.gh("project", "field-create", "18", "--owner", "acme", "--name", "x", "--data-type", "TEXT",
                    sess=sess, expect=1)  # a board at write
        self.assertIn("gh:project field-create needs admin on gh-project:acme/18, which is write", r.stderr)
        # Written beats the project entry: the project read-only; and the project entry at a level.
        for scope in (["gh:acme/widget:read"], ["gh::read"]):
            sess = self.register("dev", scope, remotes=remotes, extra=["--origin", origin])
            r = self.gh("pr", "create", "--title", "t", "--body", "b", sess=sess, expect=1)
            self.assertIn("gh:pr create needs write on gh:acme/widget, which is read", r.stderr)
        # The launch from the design note: dev says nothing about boards, so they're at read.
        sess = self.register("dev", ["gh:logos-co/*", "gh-project:logos-co/*"])
        self.ran("project", "item-list", "18", "--owner", "logos-co", sess=sess)
        # project copy needs admin where the copy goes; the source board only in scope.
        sess = self.register("dev", ["gh-project:acme/5", "gh-project:other:admin"])
        self.ran("project", "copy", "5", "--source-owner", "acme", "--target-owner", "other", "--title", "x", sess=sess)

    def test_default_levels(self):
        """An entry without a level: --role's, else the extension's setting, else the role's, else
        the kind's own. maintain may be a default too."""
        toml = '[gh]\nuser = "agentbot"\ndefault_level = { gh = "maintain" }\n'
        sess = self.register("", ["gh:acme/widget"], user="", toml='role = "dev"\n' + toml, new=True)
        self.ran("pr", "merge", "3", "-R", "acme/widget", sess=sess)
        sess = self.register("reader", ["gh:acme/widget"], user="", toml='role = "dev"\n' + toml, new=True)
        r = self.gh("pr", "create", "--title", "t", "--body", "b", "-R", "acme/widget", sess=sess, expect=1)
        self.assertIn("which is read", r.stderr)
        sess = self.register("", ["gh:acme/widget"])  # no role: the kinds' own defaults, gh write
        self.ran("pr", "create", "--title", "t", "--body", "b", "-R", "acme/widget", sess=sess)
        w = []
        self.register("", [], user="", toml='[gh]\nuser = "agentbot"\ndefault_level = { gh = "admin" }\n', new=True,
                      warnings=w)
        self.assertIn("[gh] default_level: gh = 'admin': no such level", w[0])
        # ops: GitHub read-only.
        sess = self.register("ops", ["gh:acme/widget"])
        r = self.gh("issue", "create", "--title", "t", "--body", "b", "-R", "acme/widget", sess=sess, expect=1)
        self.assertIn("gh:issue create needs triage on gh:acme/widget, which is read", r.stderr)

    def test_repo_list(self):
        """gh repo list targets the owner (gh-owner), read by default whatever the role: the pod's own
        account, an owner in scope with gh-owner:OWNER or gh:OWNER at read; any other owner waits."""
        sess = self.register("reader", ["gh:acme/widget"])
        self.assertEqual(self.ran("repo", "list", sess=sess)["argv"][:2], ["repo", "list"])  # agentbot, the pod's own
        self.ran("repo", "list", "AgentBot", sess=sess)
        r = self.gh("repo", "list", "acme", sess=sess, expect=1)  # one repository of acme isn't all of them
        self.assertIn("out of this session's scope: gh-owner:acme", r.stderr)
        for scope in (["gh-owner:acme"], ["gh:acme:read"]):
            sess = self.register("reader", scope)
            self.ran("repo", "list", "acme", "--limit", "5", sess=sess)
        r = self.gh("repo", "list", "other", sess=sess, expect=1)
        self.assertIn("out of this session's scope: gh-owner:other", r.stderr)

    def test_approve_for_the_identity(self):
        """Approved for the identity: the target's entry at the level the request needs, saved in
        grants.json, applied to the identity's later launches."""
        grants = self.P.grants
        old = grants.read_text() if grants.exists() else None
        self.addCleanup(lambda: grants.write_text(old) if old is not None else grants.unlink(missing_ok=True))
        sess = self.register("reader", ["gh:acme/widget"])
        r = self.gh("issue", "create", "--title", "t", "--body", "b", sess=sess, expect=1)
        self.assertIn("gh:issue create needs triage on gh:acme/widget, which is read", r.stderr)
        eid = r.stderr.split("apod broker allow ")[1].split()[0]
        self.assertEqual(self.admin("allow", eid, "--identity").returncode, 0)
        self.ran("issue", "create", "--title", "t", "--body", "b", sess=sess)
        self.assertIn("test           scope  gh:acme/widget:triage", self.admin("grants").stdout)
        later = self.register("reader", [])
        self.ran("issue", "create", "--title", "t", "--body", "b", sess=later)
        self.assertIn("for the identity now", self.admin("allow", eid, "--role").stderr)
        self.admin("grants", "rm", "test", "gh:acme/widget:triage")
        self.assertNotIn("gh:acme/widget", self.admin("grants").stdout)

    def test_fork_adds_scope(self):
        m = self.register("maintainer", ["gh:acme/widget"], user="octo")
        out = self.ran("repo", "fork", sess=m)
        self.assertEqual(out["argv"], ["repo", "fork", "--clone=false", "--remote=false", "acme/widget"])
        self.assertEqual(out["GH_TOKEN"], "tok-octo")
        self.ran("pr", "list", "-R", "octo/widget", sess=m)

    def test_auth_local(self):
        r = self.gh("auth", "status")
        self.assertIn("role dev", r.stdout)
        self.gh("auth", "token", expect=1)
        self.gh("auth", "setup-git")

    def git_env(self, sess):
        # What apod's wrapper does in the pod: start the forwarder, put its URL in the git config.
        e = self.pod_env(sess)
        url = subprocess.run([str(self.shim_bin / "apod-git-forward")], env=e, capture_output=True,
                             text=True, check=True).stdout.strip()
        return self.pod_env(sess, url)

    def test_git_clone_push_branch_and_default(self):
        e = self.git_env(self.sess)
        d = self.tmp / "clone"
        r = subprocess.run(["git", "clone", "-q", "git@github.com:acme/widget.git", d], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(a == "Basic eC1hY2Nlc3MtdG9rZW46dG9rLWFnZW50Ym90" for _, _, a in CGIUpstream.seen))
        subprocess.run(["git", "-C", d, "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"], env=e, check=True)
        r = subprocess.run(["git", "-C", d, "push", "origin", "HEAD:refs/heads/topic"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(["git", "-C", d, "push", "origin", "HEAD:main"], env=e, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("needs your approval", r.stderr)
        self.assertIn("github:push default-branch", r.stderr)
        r = subprocess.run(["git", "-C", d, "push", "origin", ":topic"], env=e, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("github:push delete", r.stderr)
        # A fast-forward is a branch push; a rewrite is a force push, which dev may do.
        subprocess.run(["git", "-C", d, "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "y"], env=e, check=True)
        r = subprocess.run(["git", "-C", d, "push", "origin", "HEAD:refs/heads/topic"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        subprocess.run(["git", "-C", d, "-c", "user.email=t@t", "commit", "-q", "--amend", "--allow-empty", "-m", "y2"],
                       env=e, check=True)
        r = subprocess.run(["git", "-C", d, "push", "--force-with-lease", "origin", "HEAD:refs/heads/topic"], env=e,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        log = self.admin("log", "-n", "2").stdout
        self.assertIn("allowed              git push github.com/acme/widget refs/heads/topic", log)
        self.assertIn("allowed              git push --force github.com/acme/widget refs/heads/topic", log)
        # Out of scope: a public repo can be fetched (it's at read, through gh:@public), not pushed.
        r = subprocess.run(["git", "ls-remote", "https://github.com/other/public"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(["git", "-C", d, "push", "https://github.com/other/public", "HEAD:refs/heads/x"], env=e,
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("github:push branch needs write on gh:other/public, which is read", r.stderr)

    def test_git_fetch_of_a_repo_github_doesnt_show(self):
        # Out of scope, and GitHub answers 404 for the account: refused at once, nobody is asked.
        e = self.git_env(self.sess)
        t0 = time.time()
        r = subprocess.run(["git", "ls-remote", "https://github.com/other/missing"], env=e, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not found as agentbot", r.stderr)
        self.assertLess(time.time() - t0, 3)  # APOD_BROKER_ASK_TIMEOUT is 4
        self.assertIn("git fetch github.com/other/missing (not found as agentbot)", self.admin("log", "-n", "1").stdout)
        # A private repository the account sees, or a lookup that failed otherwise, still asks.
        for repo in ("other/secret", "other/down"):
            p = subprocess.Popen(["git", "ls-remote", f"https://github.com/{repo}"], env=e, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
            eid = None
            for _ in range(30):
                time.sleep(0.1)
                out = self.admin("pending").stdout
                if f"github.com/{repo}" in out:
                    eid = out.split()[0]
                    break
            self.assertIsNotNone(eid, f"{repo} didn't ask")
            self.admin("deny", eid)
            _, err = p.communicate(timeout=20)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("out of this session's scope", err)

    def test_public_repositories_at_read(self):
        """gh:@public, in every pod's scope: a public repository that no other entry names is at
        read, for gh, gh api, GraphQL and git fetches; private ones, owners and writes aren't
        covered. [gh] public = false leaves it out; written in the scope, it's there anyway."""
        sess = self.register("dev", ["gh:acme/widget"])
        self.assertIn("gh:@public", sess["scope"])
        self.assertIn("gh:@public is in scope", sess["context"])
        self.assertIn("gh:@public read (implied)", self.gh("auth", "status", sess=sess).stdout)
        self.assertEqual(self.levels(sess)["gh:@public"], "read")
        # Reads of other/public (public, says the stub gh), by gh, gh api and GraphQL.
        self.assertEqual(self.ran("pr", "view", "3", "-R", "other/public", sess=sess)["argv"][:2], ["pr", "view"])
        self.ran("api", "repos/other/public/pulls", sess=sess)
        q = 'query{ repository(owner:"other", name:"public"){ issues(first:1){nodes{title}} } }'
        self.ran("api", "graphql", "-f", f"query={q}", sess=sess)
        self.ran("search", "issues", "--repo", "other/public", "crash", sess=sess)  # searching where it reads
        # Writes there wait: the repository is at read.
        r = self.gh("pr", "create", "-R", "other/public", "--title", "t", "--body", "b", sess=sess, expect=1)
        self.assertIn("gh:pr create needs write on gh:other/public, which is read", r.stderr)
        # A private repository, an owner, a search across GitHub: still out of scope.
        r = self.gh("pr", "view", "3", "-R", "other/secret", sess=sess, expect=1)
        self.assertIn("out of this session's scope: gh:other/secret", r.stderr)
        # A public repository the account can write to: its reads there show more than anyone's
        # (draft releases, Actions variables), so it's out of scope too.
        r = self.gh("api", "repos/other/mine/actions/variables", sess=sess, expect=1)
        self.assertIn("out of this session's scope: gh:other/mine", r.stderr)
        r = self.gh("repo", "list", "other", sess=sess, expect=1)
        self.assertIn("out of this session's scope: gh-owner:other", r.stderr)
        # A repository an entry names keeps that entry's level, with no lookup.
        sess = self.register("reader", ["gh:other/public:triage"])
        self.ran("issue", "comment", "1", "-R", "other/public", "--body", "x", sess=sess)
        # A level written with gh:@public is ignored: it's at read.
        sess = self.register("maintainer", ["gh:@public:write"])
        self.assertEqual(self.levels(sess)["gh:@public"], "read")
        r = self.gh("pr", "merge", "3", "-R", "other/public", sess=sess, expect=1)
        self.assertIn("needs maintain on gh:other/public, which is read", r.stderr)
        # [gh] public = false: left out, so other/public is out of scope, git fetches included.
        off = self.register("dev", ["gh:acme/widget"], toml='[gh]\nuser = "agentbot"\npublic = false\n', user="")
        self.assertNotIn("gh:@public", off["scope"])
        self.assertNotIn("gh:@public", off["context"])
        r = self.gh("pr", "view", "3", "-R", "other/public", sess=off, expect=1)
        self.assertIn("out of this session's scope: gh:other/public", r.stderr)
        r = subprocess.run(["git", "ls-remote", "https://github.com/other/public"], env=self.git_env(off),
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("out of this session's scope: gh:other/public", r.stderr)
        # ... unless the launch names it.
        on = self.register("dev", ["gh:acme/widget", "gh:@public"], toml='[gh]\nuser = "agentbot"\npublic = false\n',
                           user="")
        self.assertEqual(self.levels(on)["gh:@public"], "read")
        self.ran("pr", "view", "3", "-R", "other/public", sess=on)
        # github:fetch public keeps its name: deny stops those fetches, and only those.
        no = self.register("dev", ["gh:acme/widget"], toml='deny = ["github:fetch public"]\n')
        e = self.git_env(no)
        r = subprocess.run(["git", "ls-remote", "https://github.com/other/public"], env=e, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("never allowed: github:fetch public", r.stderr)
        r = subprocess.run(["git", "ls-remote", "https://github.com/acme/widget"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        log = [json.loads(x) for x in self.P.log.read_text().splitlines()]
        fetch = [x for x in log if x["session"] == no["id"] and x["request"] == "git fetch github.com/other/public"][-1]
        self.assertEqual((fetch["actions"], fetch["targets"]), (["github:fetch public"], [["gh", "other/public"]]))

    def test_public_repositories_through_gh_api(self):
        """gh-api checks as gh api does: a public repository outside the scope is at read (a
        github: flake input's tarball), refused at once otherwise. Checked without TLS, so it runs
        without openssl."""
        code = textwrap.dedent(f"""\
            import json, sys
            sys.path.insert(0, {str(HERE / "broker")!r})
            import core
            core.load_extensions()
            import gh_api
            def sess(*scope):
                return core.Session({{"id": "x", "identity": "nobody", "scope": {{"gh": list(scope)}},
                                     "levels": {{"gh": {{v: "read" for v in scope}}}},
                                     "cfg": {{"gh": {{"user": "agentbot", "login": "agentbot"}}}}}})
            def verdict(s, method, path, body=b""):
                return core.evaluate(s, gh_api.classify(s, method, path, body))
            s = sess("acme/widget", "@public")
            assert verdict(s, "GET", "/repos/other/public/tarball/abc")[0] == "allow", verdict(s, "GET", "/repos/other/public/tarball/abc")
            q = json.dumps({{"query": 'query {{ repository(owner: "other", name: "public") {{ id }} }}'}}).encode()
            assert verdict(s, "POST", "/graphql", q)[0] == "allow", verdict(s, "POST", "/graphql", q)
            v = verdict(s, "GET", "/repos/other/secret/tarball/abc")
            assert v[0] == "ask" and v[2] == [["gh", "other/secret"]], v
            v = verdict(s, "POST", "/repos/other/public/issues/1/comments")
            assert v[0] == "ask" and "needs triage on gh:other/public, which is read" in v[3], v
            v = verdict(sess("acme/widget"), "GET", "/repos/other/public/tarball/abc")  # without gh:@public
            assert v[0] == "ask" and v[2] == [["gh", "other/public"]], v
            """)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env=dict(self.env, **self.layout_env))
        self.assertEqual(p.returncode, 0, p.stderr)

    def nix_connect(self, sess, data=b"hello"):
        """A connection of the pod's Nix to nix.sock: what came back before it closed."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(20)
            s.connect(str(Path(sess["dir"]) / "nix.sock"))
            s.sendall(data)
            s.shutdown(socket.SHUT_WR)
            got = b""
            try:
                while chunk := s.recv(65536):
                    got += chunk
            except ConnectionResetError:  # closed with what it sent unread: refused
                pass
        return got

    def nix_ran(self):
        f = self.tmp / "nix-ran"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_nix(self):
        """[nix] enabled: the host's store (not relabelled) and nix, the broker's socket as the
        daemon. Each connection needs nix:store (the identity's allow), refused at once otherwise,
        and goes to a host nix daemon --stdio of its own that forces the pod untrusted."""
        store, nix = str(self.nix_link), str(self.nix_store / "abc123-nix-2.24.0/bin/nix")
        on = 'allow = ["nix:store"]\n[nix]\nenabled = true\n'
        sess = self.register("dev", ["gh:acme/widget"], toml=on, new=True)
        self.assertIn("nix", sess["providers"])
        # The store's files, at the path its store paths name, though that's a link on the host.
        self.assertIn([str(self.nix_store), store, "ro-nolabel"], sess["mounts"])
        self.assertIn([nix, "/usr/local/bin/nix", "ro-nolabel"], sess["mounts"])  # resolved to the store
        self.assertIn([nix, "/usr/local/bin/nix-build", "ro-nolabel"], sess["mounts"])  # a classic name
        self.assertEqual(sess["env"]["NIX_REMOTE"], "unix:///run/apod-broker/nix.sock")
        self.assertEqual(sess["env"]["NIX_CONFIG"], "experimental-features = nix-command flakes")
        self.assertEqual(sess["env"]["NIX_SSL_CERT_FILE"], "/run/apod-broker/nix-ca.pem")
        self.assertIn("BEGIN CERTIFICATE", (Path(sess["dir"]) / "nix-ca.pem").read_text())
        self.assertIn("untrusted Nix user", sess["context"])
        # Relayed, both ways, to the host's nix daemon, forced untrusted, without the broker's NIX_CONFIG.
        n = len(self.nix_ran())
        self.assertEqual(self.nix_connect(sess, b"x" * 200000), b"daemon:" + b"x" * 200000)
        ran = self.nix_ran()[n:]
        self.assertEqual(len(ran), 1)
        self.assertEqual(ran[0]["argv"], ["--extra-experimental-features", "nix-command daemon-trust-override mounted-ssh-store",
                                          "daemon", "--stdio", "--force-untrusted", "--process-ops"])
        self.assertEqual((ran[0]["NIX_REMOTE"], ran[0]["NIX_CONFIG"]), ("daemon", None))
        # A build opens many connections: each checked, logged once.
        self.assertEqual(self.nix_connect(sess), b"daemon:hello")
        log = [json.loads(x) for x in self.P.log.read_text().splitlines()]
        mine = [(e["actions"], e["decision"]) for e in log if e["session"] == sess["id"]]
        self.assertEqual(mine, [(["nix:store"], "allowed")])
        # Without nix:store in allow: a warning at launch, and each connection refused at once,
        # with nothing started on the host; allowed after the fact, the next one goes through.
        w = []
        sess = self.register("dev", ["gh:acme/widget"], toml="[nix]\nenabled = true\n", new=True, warnings=w)
        self.assertIn("doesn't allow nix:store", w[0])
        n = len(self.nix_ran())
        t0 = time.time()
        self.assertEqual(self.nix_connect(sess), b"")
        self.assertLess(time.time() - t0, 3)  # APOD_BROKER_ASK_TIMEOUT is 4
        self.assertEqual(len(self.nix_ran()), n)
        ev = [json.loads(x) for x in self.P.log.read_text().splitlines() if sess["id"] in x][-1]
        self.assertEqual((ev["actions"], ev["decision"]), (["nix:store"], "rejected"))
        self.assertEqual(self.admin("allow", str(ev["id"]), "--session").returncode, 0)
        self.assertEqual(self.nix_connect(sess), b"daemon:hello")
        # Off: not enabled; no daemon (a single-user Nix); the pod's own nix.sock isn't served.
        sess = self.register("dev", ["gh:acme/widget"], toml='allow = ["nix:store"]\n', new=True)
        self.assertNotIn("nix", sess["providers"])
        self.assertFalse((Path(sess["dir"]) / "nix.sock").exists())
        sock = self.tmp / "nix-daemon-socket"
        sock.rename(self.tmp / "nix-daemon-socket.away")
        self.addCleanup((self.tmp / "nix-daemon-socket.away").rename, sock)
        w = []
        sess = self.register("dev", ["gh:acme/widget"], toml=on, new=True, warnings=w)
        self.assertNotIn("nix", sess["providers"])
        self.assertIn("pods need a multi-user Nix", w[0])
        # The test's store is the test user's, as a single-user Nix's is: said so.
        if os.getuid() != 0:
            self.assertIn("the host's Nix is single-user", w[0])
        self.assertIn("Setting up the host", w[0])

    def test_nix_finds_the_stores_nix(self):
        """The broker uses the first nix that resolves into the store, on its PATH or a profile's: a
        distribution's (/usr/bin/nix) may come first. Without one, the warning says why."""
        distro = self.tmp / "distro-bin"
        distro.mkdir(exist_ok=True)
        (distro / "nix").write_text("#!/bin/sh\n")
        (distro / "nix").chmod(0o755)
        code = textwrap.dedent(f"""\
            import os, sys
            sys.path.insert(0, {str(HERE / "broker")!r})
            import core
            core.load_extensions()
            import nix
            print(nix.host_nix())
            os.environ["PATH"] = {str(distro)!r}
            print(nix.host_nix())
            out = {{"warnings": [], "mounts": [], "env": {{}}, "hosts": {{}}, "context": []}}
            s = core.Session({{"id": "x", "identity": "nobody"}})
            print(nix.NixProvider().configure(s, {{"enabled": True}}, {{}}, out), out["warnings"][0])
            """)
        e = dict(self.env, PATH=f"{distro}:{self.shim_bin}:{os.environ['PATH']}", HOME=str(self.tmp / "nohome"))
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=e)
        self.assertEqual(p.returncode, 0, p.stderr)
        found, none, warned = p.stdout.splitlines()
        self.assertEqual(found, str(self.nix_store / "abc123-nix-2.24.0/bin/nix"))  # past the distribution's
        self.assertEqual(none, "None")
        self.assertIn(f"the host's nix ({distro / 'nix'}) isn't from {self.nix_link}", warned)
        self.assertTrue(warned.startswith("False "), warned)

    def test_nix_with_gh_api(self):
        """With gh-api on, the pod's Nix trusts the broker's CA for api.github.com too."""
        if self.gh_api_certs is False:
            self.skipTest("no openssl and no cryptography module to make the gh-api certificates")
        sess = self.register("dev", ["gh:acme/widget"],
                             toml='allow = ["nix:store"]\n[nix]\nenabled = true\n[gh-api]\nenabled = true\n', new=True)
        self.assertEqual({"gh-api", "nix"} - set(sess["providers"]), set())
        bundle = (Path(sess["dir"]) / "nix-ca.pem").read_text()
        self.assertIn((self.P.broker / "gh-api/ca.pem").read_text().strip(), bundle)

    def viewer(self, sock, data=b"hi"):
        """A VNC viewer's connection to the broker's socket for a pod: what came back."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(20)
            s.connect(str(sock))
            try:
                s.sendall(data)
                s.shutdown(socket.SHUT_WR)
            except (BrokenPipeError, ConnectionResetError):  # the broker closed it first: refused,
                pass  # unless it wrote something before it did, which is read below
            got = b""
            try:
                while chunk := s.recv(65536):
                    got += chunk
            except ConnectionResetError:
                pass
        return got

    def test_display(self):
        """[display] enabled: the pod starts its own compositor and wayvnc, on vnc.sock in its
        folder; the broker serves a socket for viewers in apod's runtime folder, and relays each
        connection to vnc.sock only if what listens there is in the pod (its pid namespace)."""
        sess = self.register("dev", ["gh:acme/widget"], toml='[display]\nenabled = true\nsize = "800x600"\n', new=True)
        self.assertIn("display", sess["providers"])
        self.assertIn([str(HERE / "extensions/apod-display"), "/usr/local/bin/apod-display", "ro"], sess["mounts"])
        self.assertEqual({k: sess["env"].get(k) for k in ("XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM",
                                                         "APOD_DISPLAY_SIZE")},
                         {"XDG_RUNTIME_DIR": "/tmp/apod-display", "WAYLAND_DISPLAY": "wayland-0",
                          "QT_QPA_PLATFORM": "wayland", "APOD_DISPLAY_SIZE": "800x600"})
        self.assertIn(["/usr/local/bin/apod-display", "/run/apod-broker/vnc.sock"], sess["start"])
        self.assertIn("apod vnc", sess["context"])
        host = self.P.runtime / "display" / f"{sess['id']}.sock"
        self.assertTrue(host.is_socket())
        self.assertEqual(stat.S_IMODE(host.stat().st_mode), 0o600)
        self.assertEqual(self.viewer(host), b"")  # nothing listens at vnc.sock yet
        self.assertIn(f"display: {sess['id']}: no display to show", (self.tmp / "broker.log").read_text())
        # The pod's wayvnc, here: says hello, then echoes.
        class Echo(socketserver.BaseRequestHandler):
            def handle(self):
                try:
                    self.request.sendall(b"RFB 003.008\n")
                    while d := self.request.recv(65536):
                        self.request.sendall(d)
                except OSError:  # a viewer the broker refused: closed unread
                    pass
        srv = socketserver.ThreadingUnixStreamServer(str(Path(sess["dir"]) / "vnc.sock"), Echo)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        pidf = self.tmp / "podman-pid"
        self.addCleanup(pidf.unlink, missing_ok=True)
        # The pod is this process (the test's own pid namespace): relayed, both ways.
        pidf.write_text(f"{os.getpid()}\n")
        self.assertEqual(self.viewer(host, b"x" * 100000), b"RFB 003.008\n" + b"x" * 100000)
        # No such pod: nothing relayed.
        pidf.unlink()
        self.assertEqual(self.viewer(host), b"")
        self.assertIn(f"display: {sess['id']}: refused a viewer", (self.tmp / "broker.log").read_text())
        # A pod in another pid namespace than what listens at vnc.sock (this process): refused.
        try:
            other = subprocess.Popen(["unshare", "-Urpf", "sleep", "30"], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        except OSError:
            other = None
        if other is not None:
            self.addCleanup(other.wait)
            self.addCleanup(other.kill)
            children = Path(f"/proc/{other.pid}/task/{other.pid}/children")
            for _ in range(100):
                if other.poll() is not None or children.read_text().split():
                    break
                time.sleep(0.05)
            inner = children.read_text().split() if other.poll() is None else []
            if inner:
                pidf.write_text(inner[0] + "\n")
                self.assertNotEqual(os.stat(f"/proc/{inner[0]}/ns/pid").st_ino, os.stat("/proc/self/ns/pid").st_ino)
                self.assertEqual(self.viewer(host), b"")
        # vnc.sock replaced by a link to another of the user's sockets: never connected to, not even
        # to check it (connecting alone can start a socket-activated service).
        pidf.write_text(f"{os.getpid()}\n")
        hits = []
        class Count(socketserver.BaseRequestHandler):
            def handle(self):
                hits.append(1)
        mine = self.tmp / "user-service.sock"
        other_srv = socketserver.ThreadingUnixStreamServer(str(mine), Count)
        threading.Thread(target=other_srv.serve_forever, daemon=True).start()
        self.addCleanup(other_srv.server_close)
        self.addCleanup(other_srv.shutdown)
        vnc = Path(sess["dir"]) / "vnc.sock"
        vnc.unlink()
        vnc.symlink_to(mine)
        self.assertEqual(self.viewer(host), b"")
        time.sleep(0.2)
        self.assertEqual(hits, [])
        self.assertIn("not a socket (a link, or another file)", (self.tmp / "broker.log").read_text())
        # Ends with the session.
        self.admin("unregister", sess["id"])
        self.assertFalse(host.exists())
        # Off unless enabled; a size that isn't WIDTHxHEIGHT: the default, with a warning.
        sess = self.register("dev", ["gh:acme/widget"], new=True)
        self.assertNotIn("display", sess["providers"])
        self.assertFalse((self.P.runtime / "display" / f"{sess['id']}.sock").exists())
        w = []
        sess = self.register("dev", ["gh:acme/widget"], toml='[display]\nenabled = true\nsize = "big"\n', new=True,
                             warnings=w)
        self.assertEqual(sess["env"]["APOD_DISPLAY_SIZE"], "1600x1000")
        self.assertIn("isn't WIDTHxHEIGHT", " ".join(w))

    def test_display_starter(self):
        """apod-display, in the pod: a headless sway in software, the name it took as
        WAYLAND_DISPLAY, then wayvnc on the socket it's given; it returns once both listen, and
        says why when the image lacks them or sway fails."""
        d = Path(tempfile.mkdtemp(dir=self.tmp, prefix="display-"))
        stubs, rt = d / "bin", d / "rt"
        stubs.mkdir()
        listen = ("import json, os, socket, sys, time\n"
                  "json.dump({'argv': sys.argv[1:], 'env': dict(os.environ), 'pid': os.getpid()}, "
                  "open(os.path.join(%r, os.path.basename(sys.argv[0])), 'w'))\n"
                  "s = socket.socket(socket.AF_UNIX); s.bind(%s); s.listen(); time.sleep(30)\n")
        (stubs / "sway").write_text(f"#!{sys.executable}\n" + listen % (str(d), "os.environ['XDG_RUNTIME_DIR'] + '/wayland-1'"))
        (stubs / "wayvnc").write_text(f"#!{sys.executable}\n" + listen % (str(d), "sys.argv[-1]"))
        for f in stubs.iterdir():
            f.chmod(0o755)

        def ran(name):
            return json.loads((d / name).read_text())

        def stop():
            for name in ("sway", "wayvnc"):
                try:
                    os.kill(ran(name)["pid"], signal.SIGKILL)
                except (OSError, ValueError):
                    pass
                (d / name).unlink(missing_ok=True)
        sock = d / "vnc.sock"
        e = dict(os.environ, PATH=f"{stubs}:{os.environ['PATH']}", XDG_RUNTIME_DIR=str(rt), WAYLAND_DISPLAY="wayland-0",
                 APOD_DISPLAY_SIZE="800x600")
        start = lambda env: subprocess.run([HERE / "extensions/apod-display", str(sock)], env=env, capture_output=True,
                                           text=True, timeout=30)
        self.addCleanup(stop)
        r = start(e)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(sock.is_socket())
        sway, vnc = ran("sway"), ran("wayvnc")
        self.assertEqual(sway["argv"], ["-c", str(rt / "sway.conf")])
        self.assertEqual({k: sway["env"].get(k) for k in ("WLR_BACKENDS", "WLR_RENDERER", "WAYLAND_DISPLAY")},
                         {"WLR_BACKENDS": "headless", "WLR_RENDERER": "pixman", "WAYLAND_DISPLAY": None})
        self.assertIn("output HEADLESS-1 resolution 800x600", (rt / "sway.conf").read_text())
        self.assertEqual(stat.S_IMODE(rt.stat().st_mode), 0o700)
        self.assertEqual(os.readlink(rt / "wayland-0"), "wayland-1")  # the name the pod's apps look for
        self.assertEqual((vnc["argv"], vnc["env"]["WAYLAND_DISPLAY"]), (["--unix-socket", str(sock)], "wayland-1"))
        stop()
        # sway that exits at once: said so, with where its output is.
        (stubs / "sway").write_text("#!/bin/sh\necho no backend\nexit 1\n")
        r = start(e)
        self.assertEqual(r.returncode, 1)
        self.assertIn("sway exited", r.stderr)
        self.assertIn("no backend", (rt / "display.log").read_text())
        # sway that runs and says EPERM of something else: not taken for a file capability.
        (stubs / "sway").write_text("#!/bin/sh\necho 'open: Operation not permitted' >&2\nexit 1\n")
        r = start(e)
        self.assertEqual(r.returncode, 1)
        self.assertIn("sway exited", r.stderr)
        self.assertNotIn("setcap", r.stderr)
        # A sway with a file capability the pod can't grant: the kernel refuses to exec it (setsid
        # says so), and it's said why.
        (stubs / "setsid").write_text("#!/bin/sh\necho \"setsid: failed to execute $1: Operation not permitted\" >&2\n"
                                      "exit 126\n")
        (stubs / "setsid").chmod(0o755)
        r = start(e)
        (stubs / "setsid").unlink()
        self.assertEqual(r.returncode, 1)
        self.assertIn("setcap -r /usr/bin/sway", r.stderr)
        self.assertIn(str(rt / "display.log"), r.stderr)
        # An image without wayvnc.
        (stubs / "wayvnc").unlink()
        r = start(e)
        self.assertEqual(r.returncode, 1)
        self.assertIn("the image has no wayvnc", r.stderr)

    def test_mount_modes(self):
        """An extension's mount is ro, rw or ro-nolabel, with paths apod can pass to podman."""
        code = textwrap.dedent(f"""\
            import sys
            sys.path.insert(0, {str(HERE / "broker")!r})
            import core
            def bad(m):
                try:
                    core.check_pod_setup({{"mounts": [m], "hosts": {{}}, "sysctls": {{}}, "start": []}})
                except core.BrokerError:
                    return True
            core.check_pod_setup({{"mounts": [["/a", "/b", "ro"], ["/a", "/c", "rw"], ["/n", "/n", "ro-nolabel"]],
                                  "hosts": {{}}, "sysctls": {{}}, "start": []}})
            assert bad(["/a", "/b", "z"]) and bad(["/a", "/b"]) and bad(["/a:x", "/b", "ro"]) and bad(["/a", "/b\\n", "ro"])
            """)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env=dict(os.environ, **self.layout_env))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_git_push_approved_while_waiting(self):
        e = self.git_env(self.sess)
        d = self.tmp / "clone2"
        subprocess.run(["git", "clone", "-q", "https://github.com/acme/widget", d], env=e, check=True)
        subprocess.run(["git", "-C", d, "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "y"], env=e, check=True)
        p = subprocess.Popen(["git", "-C", d, "push", "origin", "HEAD:main"], env=e, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        eid = None
        for _ in range(40):
            time.sleep(0.1)
            out = self.admin("pending").stdout
            if "refs/heads/main" in out:
                eid = out.split()[0]
                break
        self.assertIsNotNone(eid)
        self.admin("allow", eid)
        o, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 0, err)
        self.assertIn("waiting", err.lower())

    # --- what happens after the broker lets a request through ------------------------------

    def event(self, eid):
        return next(e for e in self.state()["events"] if e["id"] == eid)

    def last_event(self, sess, text):
        return next(e for e in reversed(self.state()["events"]) if e["session"] == sess["id"] and text in e["request"])

    def refused_push(self, sess, d, e, ref, refuse=None, forbid=None):
        """A push the scope allows, refused by the stand-in for GitHub: (git's stderr, its event)."""
        CGIUpstream.refuse, CGIUpstream.forbid = refuse, forbid
        try:
            r = subprocess.run(["git", "-C", d, "push", "origin", f"HEAD:refs/heads/{ref}"], env=e,
                               capture_output=True, text=True)
        finally:
            CGIUpstream.refuse = CGIUpstream.forbid = None
        self.assertNotEqual(r.returncode, 0, r.stderr)
        return r.stderr, self.last_event(sess, "git push github.com/acme/widget")

    def test_github_refusals_of_an_allowed_push(self):
        """GitHub refuses a push the scope allows: git shows GitHub's lines, then one of the broker's
        that says why and whether the pod can fix it; the event says so too."""
        sess = self.register("dev", ["gh:acme/widget"], user="noworkflow")  # its token lacks workflow
        self.addCleanup(self.admin, "unregister", sess["id"])  # what's under "Needs you" goes with it
        e = self.git_env(sess)
        d = self.tmp / f"refused-{sess['id']}"
        subprocess.run(["git", "clone", "-q", "https://github.com/acme/widget", d], env=e, check=True)
        subprocess.run(["git", "-C", d, "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "w"], env=e, check=True)
        cases = [
            # (refuse, forbid, refused, pod can fix, in git's output)
            (("refusing to allow an OAuth App to create or update workflow `.github/workflows/ci.yml` without "
              "`workflow` scope", ""), None, "workflow-scope", False,
             "gh auth switch -h github.com -u noworkflow && gh auth refresh -h github.com -s workflow"),
            (None, (403, "Permission to acme/widget.git denied to noworkflow."), "no-access", False,
             "give noworkflow write access to acme/widget"),
            (("protected branch hook declined", "error: GH006: Protected branch update failed for refs/heads/wf.\n"),
             None, "protected-branch", True, "push to another branch and open a pull request"),
            (("push declined due to repository rule violations", "error: GH013: Repository rule violations found for "
              "refs/heads/wf.\n- GITHUB PUSH PROTECTION\n  Push cannot contain secrets\n"), None, "secret-detected", True,
             "remove the secret"),
            (None, (403, "The 'acme' organization has enabled or enforced SAML SSO. To access this repository, you must "
                         "use a token that has been authorized for this organization."), "sso", False,
             "single sign-on"),
        ]
        for refuse, forbid, refused, can_fix, shown in cases:
            with self.subTest(refused):
                err, ev = self.refused_push(sess, d, e, "wf", refuse, forbid)
                self.assertIn((refuse or forbid)[0 if refuse else 1].split("`")[0], err)  # GitHub's own line first
                self.assertIn("apod broker: allowed by your scope, refused by GitHub", err)
                self.assertIn(shown, err)
                self.assertEqual("can't be fixed from the pod" in err, not can_fix, err)
                # After GitHub's own messages (git shows the refused refs last, whatever comes when).
                theirs = refuse[1].splitlines()[0] if refuse and refuse[1] else forbid[1][:20] if forbid else ""
                self.assertLess(err.index(theirs), err.index("apod broker: allowed by your scope"))
                self.assertEqual(ev["upstream"]["refused"], refused)
                self.assertIs(ev["upstream"]["pod_can_fix"], can_fix)
                self.assertTrue(ev["decision"].startswith("allowed"), ev["decision"])
        # Unrecognised: relayed as it is, nothing added; the event says it failed.
        err, ev = self.refused_push(sess, d, e, "wf", ("pre-receive hook declined", "something odd\n"))
        self.assertIn("pre-receive hook declined", err)
        self.assertNotIn("apod broker", err)
        self.assertNotIn("refused", ev["upstream"])
        self.assertIn("pre-receive hook declined", ev["upstream"]["detail"])
        # The log: the request, then what GitHub did with it (log.jsonl stays append-only).
        log = [json.loads(x) for x in self.P.log.read_text().splitlines()]
        self.assertTrue(any(r.get("upstream", {}).get("refused") == "workflow-scope" and "request" not in r for r in log))
        # What only the user can fix waits under "Needs you": one per session and cause.
        needs = [x for x in self.state()["needs"] if x["session"] == sess["id"]]
        self.assertEqual(sorted(x["upstream"]["refused"] for x in needs), ["no-access", "sso", "workflow-scope"])
        out = self.admin("log", "-n", "200").stdout
        self.assertIn("BLOCKED by GitHub: the host's token for noworkflow lacks the `workflow` scope", out)
        self.assertIn("fix: gh auth switch -h github.com -u noworkflow && gh auth refresh -h github.com -s workflow", out)
        # Dismissed: gone. A later push from the session that works: the rest go too.
        sso = next(x for x in needs if x["upstream"]["refused"] == "sso")
        r = self.admin("dismiss", str(sso["id"]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(sso["id"], [x["id"] for x in self.state()["needs"]])
        self.assertNotEqual(self.admin("dismiss", str(sso["id"])).returncode, 0)
        r = subprocess.run(["git", "-C", d, "push", "origin", "HEAD:refs/heads/wf-ok"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("apod broker", r.stderr)
        self.assertEqual([x for x in self.state()["needs"] if x["session"] == sess["id"]], [])
        self.assertNotIn("upstream", self.last_event(sess, "refs/heads/wf-ok"))
        # A session that ends takes its entries with it.
        self.refused_push(sess, d, e, "wf", forbid=(403, "Permission to acme/widget.git denied to noworkflow."))
        self.assertTrue([x for x in self.state()["needs"] if x["session"] == sess["id"]])
        self.admin("unregister", sess["id"])
        self.assertEqual([x for x in self.state()["needs"] if x["session"] == sess["id"]], [])

    def test_successful_push_answer_is_relayed_byte_for_byte(self):
        sys.path.insert(0, str(HERE / "broker"))
        for k, v in self.layout_env.items():
            os.environ.setdefault(k, v)
        import io
        import core
        core.load_extensions(only={"gh", "github"})
        github = sys.modules["github"]
        report = gitwire.pkt(b"unpack ok\n") + gitwire.pkt(b"ok refs/heads/x\n") + b"0000"
        answer = gitwire.sideband(2, b"Resolving deltas: 100% (1/1)\n") + gitwire.sideband(1, report) + b"0000"

        class Resp(io.BytesIO):
            status, reason = 200, "OK"

            def getheaders(self):
                return [("Content-Type", "application/x-git-receive-pack-result"), ("Content-Length", str(len(answer)))]

        class H:
            def __init__(self):
                self.wfile, self.head = io.BytesIO(), []

            def send_response(self, s):
                self.head.append(s)

            def send_header(self, k, v):
                self.head.append((k, v))

            def end_headers(self):
                pass
        sess = core.Session({"id": "relay", "identity": "t", "cfg": {"gh": {"user": "agentbot"}}})
        ev = {"id": 1, "session": "relay", "kind": "github", "targets": [], "actions": [], "request": "", "ts": 0}
        h = H()
        github.relay_push(h, sess, ev, Resp(answer), gitwire.PushReply(h, {"side-band-64k"}))
        self.assertEqual(h.wfile.getvalue(), answer)
        self.assertNotIn("upstream", ev)
        self.assertNotIn("Content-Length", [x[0] for x in h.head if isinstance(x, tuple)])

    def test_gh_failures_after_it_ran(self):
        """gh ran and failed: a token without a scope is the user's to fix, and the agent is told;
        any other failure only shows in the TUI, as gh's."""
        sess = self.register("dev", ["gh:acme/widget"])
        self.addCleanup(self.admin, "unregister", sess["id"])
        r = self.gh("issue", "list", "--search", "needs-scope", sess=sess, expect=1)
        self.assertIn("missing required scopes [read:project]", r.stderr)
        self.assertIn("apod broker: allowed by your scope, refused by GitHub: the host's token for agentbot lacks the "
                      "`read:project` scope", r.stderr)
        self.assertIn("gh auth switch -h github.com -u agentbot && gh auth refresh -h github.com -s read:project", r.stderr)
        ev = self.last_event(sess, "needs-scope")
        self.assertEqual((ev["upstream"]["refused"], ev["upstream"]["pod_can_fix"]), ("token-scope", False))
        self.assertIn(ev["id"], [x["id"] for x in self.state()["needs"]])
        r = self.gh("issue", "view", "999", "--comments", "fails-plainly", sess=sess, expect=1)
        self.assertNotIn("apod broker", r.stderr)
        ev = self.last_event(sess, "fails-plainly")
        self.assertEqual((ev["upstream"]["by"], ev["upstream"].get("refused"), ev["exit"]), ("gh", None, 1))
        self.assertIn("Could not resolve", ev["upstream"]["detail"])
        self.assertNotIn(ev["id"], [x["id"] for x in self.state()["needs"]])
        # A refusal the pod had GitHub echo: a scope the token has, one the broker never suggests.
        for forged in ("forged-workflow", "forged-admin"):
            r = self.gh("issue", "list", "--search", forged, sess=sess, expect=1)
            self.assertNotIn("apod broker", r.stderr)
            self.assertNotIn("refused", self.last_event(sess, forged)["upstream"])
        # The same command working again clears the entry.
        self.gh("issue", "list", "--search", "fixed", sess=sess)
        self.assertEqual([x for x in self.state()["needs"] if x["session"] == sess["id"]], [])

    def test_gh_api_refusals(self):
        sess = self.gh_api_session()
        self.addCleanup(self.admin, "unregister", sess["id"])
        tls, f = self.gh_api_tls(sess)
        st, out = self.gh_api_call(tls, f, "GET", "/repos/acme/widget/needs-scope")
        self.assertEqual(st, 403)
        self.assertIn("Forbidden (apod broker: allowed by your scope, refused by GitHub: the host's token for agentbot "
                      "lacks the `read:project` scope", out["message"])
        ev = self.last_event(sess, "needs-scope")
        self.assertEqual(ev["upstream"]["refused"], "token-scope")
        # Gzipped, as GitHub answers gh: recognised, and the message sent unzipped with the broker's words.
        st, out = self.gh_api_call(tls, f, "GET", "/repos/acme/widget/needs-scope-gzipped")
        self.assertEqual(st, 403)
        self.assertIn("Forbidden (apod broker: allowed by your scope, refused by GitHub", out["message"])
        self.assertEqual(self.last_event(sess, "needs-scope-gzipped")["upstream"]["refused"], "token-scope")
        # A 404 the token isn't to blame for: GitHub's answer as it is; the event says it failed.
        st, out = self.gh_api_call(tls, f, "GET", "/repos/acme/widget/not-there")
        self.assertEqual((st, out), (404, {"message": "Not Found"}))
        self.assertNotIn("refused", self.last_event(sess, "not-there")["upstream"])
        tls.close()

    def test_launch_warns_of_a_token_without_workflow(self):
        line = "Pushes that add, change or delete files under .github/workflows/ will be refused by GitHub"
        for user, scope, warned in (("noworkflow", "gh:acme/widget", True), ("agentbot", "gh:acme/widget", False),
                                    ("noworkflow", "gh:acme/widget:read", False), ("finegrained", "gh:acme/widget", False)):
            with self.subTest(user=user, scope=scope):
                sess = self.register("dev", [scope], user=user)
                self.assertEqual(line in sess["context"], warned, sess["context"])
                if warned:
                    self.assertIn("the token for noworkflow lacks the workflow scope", sess["context"])

    def test_tui_needs_you(self):
        tui = self.tui()
        up = {"by": "GitHub", "refused": "workflow-scope", "pod_can_fix": False,
              "cause": "the host's token for marclawclaw lacks the `workflow` scope",
              "fix": "gh auth switch -h github.com -u marclawclaw && gh auth refresh -h github.com -s workflow",
              "where": "host", "then": "tell the agent to retry it", "detail": "! [remote rejected] dev -> dev (refusing...)"}
        ev = {"id": 6870, "ts": time.time(), "session": "s1", "name": "[nanoclaw] dev", "identity": "marclaw", "role": "dev",
              "accounts": {"gh": "marclawclaw"}, "project": "/p", "kind": "github",
              "request": "git push --force github.com/marclawclaw/nanoclaw refs/heads/dev", "actions": ["github:push force"],
              "targets": [["gh", "marclawclaw/nanoclaw"]], "missing": [], "out": [], "raise": [],
              "decision": "approved (session)", "reason": "", "exit": None, "upstream": up}
        st = {"sessions": [{"id": "s1", "name": "[nanoclaw] dev"}], "pending": [], "needs": [ev], "events": [ev],
              "grants": {}, "ask_timeout": 90}
        sec = tui.tui_sections("requests", st)
        self.assertEqual([head for head, _ in sec], ["Needs you (1)", "Waiting for approval (0)", "Decisions"])
        key, text, style, item = sec[0][1][0]
        self.assertEqual((key, style), (("need", 6870), "bad"))
        self.assertRegex(text, r"6870 +\[nanoclaw\] dev +BLOCKED by GitHub +git push --force github.com/marclawclaw")
        rows = [r for _, rs in sec for r in rs]
        recent = next(r for r in rows if r[0] == ("ev", 6870))
        self.assertIn("GitHub refused", recent[1])
        self.assertEqual(recent[2], "bad")
        lines = tui.tui_detail_lines(item, st)
        self.assertIn("approved (session) · BLOCKED: GitHub refused it", lines)
        self.assertIn("cause: the host's token for marclawclaw lacks the `workflow` scope", lines)
        self.assertIn("fix (on the host): " + up["fix"], lines)
        self.assertIn("the agent was told: it can't fix this from the pod", lines)
        buttons = tui.tui_buttons("requests", item)
        self.assertIn(("c", "Copy fix"), buttons)
        self.assertIn(("x", "Dismiss"), buttons)
        self.assertIn(("y", "Copy"), buttons)
        self.assertEqual(tui.footer_fit(buttons, 500), [buttons])
        # Its status: an error, not a permission to give; what waits comes first, and isn't counted with it.
        status = tui.status_seq([], [ev])
        self.assertIn(b"state=error:app=apod-broker:msg=", status)
        self.assertIn("is blocked by GitHub", base64.b64decode(status.split(b"msg=")[1][:-2]).decode())
        status = tui.status_seq([dict(ev, id=1, request="gh a"), dict(ev, id=2, request="gh b")], [ev], 2)
        self.assertIn(b"state=blocked:app=apod-broker:kind=permission:msg=", status)
        self.assertTrue(base64.b64decode(status.split(b"msg=")[1][:-2]).decode().endswith("asks: gh b (+1 more)"))
        # Dismissed (or fixed): it leaves "Needs you"; the request still shows what happened.
        st["needs"] = []
        sec = tui.tui_sections("requests", st)
        self.assertEqual([head for head, _ in sec], ["Waiting for approval (0)", "Decisions"])
        rows = [r for _, rs in sec for r in rs]
        item = next(r[3] for r in rows if r[0] == ("ev", 6870))
        self.assertNotIn(("x", "Dismiss"), tui.tui_buttons("requests", item))
        self.assertEqual(tui.status_seq([], []), tui.STATUS_CLEAR)
        # A failure nobody recognised: "gh failed", what it said, no fix.
        ev2 = dict(ev, id=6871, decision="allowed", upstream={"by": "gh", "pod_can_fix": None, "detail": "HTTP 422"})
        lines = tui.tui_detail_lines(ev2, st)
        self.assertIn("allowed by the scope · then it failed (gh)", lines)
        self.assertIn("gh said: HTTP 422", lines)
        # Above waiting and recent, "Needs you" gets what it needs up to a third; they share the rest.
        row = lambda n: [(("ev", i), f"row {i}", "", None) for i in range(n)]
        three = [("Needs you (2)", row(2)), ("Waiting", row(1)), ("Decisions", row(30))]
        self.assertEqual(tui.section_heights(three, 20), [2, 1, 12])  # 20 - 3 headings - 2 blank lines
        self.assertEqual(tui.section_heights([(three[0][0], row(10))] + three[1:], 20), [5, 1, 9])
        lines = tui.tui_lines(three, None, {}, 20)
        self.assertEqual(len(lines), 20)
        # Too short for all three: without the last one the selected row isn't in.
        heads = lambda sel, height: [l[1].split(" ")[0] for l in tui.tui_lines(three, sel, {}, height) if l[2] == "head"]
        three[1] = ("Waiting", [(("ev", 99), "row", "", None)])
        self.assertEqual([heads(("ev", 99), h) for h in (8, 7, 4)], [["Needs", "Waiting", "Decisions"], ["Needs", "Waiting"], ["Waiting"]])
        self.assertEqual([l[1] for l in lines if l[2] == "head"][0], "Needs you (2)")
        self.assertEqual(tui.tui_status(ev2), ("gh failed", "bad"))
        self.assertEqual(tui.tui_buttons("requests", ev2)[0], ("y", "Copy"))

    # --- sign ------------------------------------------------------------------------------

    def test_session_state_is_outside_the_pods_folder(self):
        # The pod's folder is mounted read-write: the broker must not keep its role and scope there.
        d = Path(self.sess["dir"])
        self.assertFalse((d / "session.json").exists())
        self.assertEqual(d, self.P.sessions_run / self.sess["id"])  # in the runtime folder
        state = json.loads((self.P.sessions_state / f"{self.sess['id']}.json").read_text())  # in the state folder
        self.assertEqual(state["role"], "dev")
        self.assertFalse(list(d.glob("*.json")))

    def test_saved_session_keeps_its_scope(self):
        # A restarted broker reloads each session from its state file: its scope must come back,
        # also from a session saved with the old kind names (repo, host).
        state = self.P.sessions_state / f"{self.sess['id']}.json"
        code = textwrap.dedent(f"""\
            import json, sys
            sys.path.insert(0, {str(HERE / "broker")!r})
            import core
            core.load_extensions()
            d = json.loads(open({str(state)!r}).read())
            s = core.Session(d)
            assert s.scope == d["scope"], (s.scope, d["scope"])
            assert s.in_scope(("gh", "acme/widget")), s.scope
            assert s.level_of(("gh", "acme/widget")) == "write", s.levels
            # Saved before entries had levels: the session's defaults.
            old = core.Session(dict(d, levels=None))
            assert old.level_of(("gh", "acme/widget")) == "write", old.defaults
            # Saved before there were levels at all: its role's, never the kinds' own (write).
            old = core.Session(dict(d, levels=None, defaults=None, role="reader"))
            assert old.level_of(("gh", "acme/widget")) == "read", old.defaults
            # Saved when ssh had levels (connect, login): the host is in scope, at its only level.
            old = core.Session(dict(d, scope=dict(d["scope"], ssh=["root@nas"]),
                                    levels=dict(d["levels"], ssh={{"root@nas": "login"}}),
                                    defaults=dict(d["defaults"], ssh="connect")))
            assert old.level_of(("ssh", "root@nas")) == "", old.levels
            assert core.parse_scope("ssh:nas:login") == ("ssh", "nas", None)
            assert core.parse_scope("ssh:root@key:SHA256:abc:login") == ("ssh", "root@key:SHA256:abc", None)
            assert core.parse_scope("ssh:fe80::1:connect") == ("ssh", "fe80::1", None)
            assert {{"ssh:connect", "ssh:login"}} <= set(core.role_actions("dev")), core.role_actions("dev")
            """)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env=dict(os.environ, **self.layout_env))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_malformed_scope_entries(self):
        """Each kind checks its values: an entry it can't mean (a stray ',' that zsh left) is
        refused where the user wrote it (--scope, the identity file, a preset), and left out, with a
        warning, where the broker saved it (grants.json). A valid entry parses as before."""
        code = textwrap.dedent(f"""\
            import sys
            sys.path.insert(0, {str(HERE / "broker")!r})
            import core
            core.load_extensions()
            for e in ["gh:o/r:maintain,", "gh:o/r,", "gh:o/r:", "gh:o/r/x", "gh:o r", "gh-project:o/abc",
                      "gh-owner:o/r", "ssh:host,", "ssh:a/b", "git-local:relative/path", "rad:rad://z2CjA",
                      "gh-search:o,", "gh::", "gh:o/r:wrte", "gh:" + "o" * 40 + "/r"]:
                try:
                    core.parse_scope(e)
                except core.UnknownKind:
                    raise AssertionError(e)
                except core.BrokerError:
                    continue
                raise AssertionError(e + " accepted")
            ok = {{"gh:o/r": ("gh", "o/r", None), "gh:O/R.git": ("gh", "o/r", None), "gh:o": ("gh", "o/*", None),
                  "gh::write": ("gh", "", "write"), "gh:acme/w[ia]*": ("gh", "acme/w[ia]*", None),
                  "gh-search:*": ("gh-search", "*", None), "gh-owner:Acme": ("gh-owner", "acme", None),
                  "gh-project:acme/18:write": ("gh-project", "acme/18", "write"),
                  "ssh:root@nas": ("ssh", "root@nas", None), "ssh:host:login": ("ssh", "host", None),
                  "ssh:fe80::1": ("ssh", "fe80::1", None), "ssh:fe80::1:connect": ("ssh", "fe80::1", None),
                  "ssh:root@key:SHA256:a+b/c": ("ssh", "root@key:SHA256:a+b/c", None),
                  "rad:z2CjA38QDC7c5tgBkPV23UippSCjK:write": ("rad", "z2CjA38QDC7c5tgBkPV23UippSCjK", "write"),
                  "git-local:~/src": ("git-local", {str(Path.home() / "src")!r}, None)}}
            for e, want in ok.items():
                assert core.parse_scope(e) == want, (e, core.parse_scope(e))
            try:
                core.parse_scope("gh:o/r:maintain,")
            except core.BrokerError as ex:
                assert str(ex) == ("scope entry 'gh:o/r:maintain,': 'maintain,' isn't a level of gh "
                                   "(read, triage, write, maintain): a stray ','?"), ex
            """)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env=dict(os.environ, **self.layout_env))
        self.assertEqual(p.returncode, 0, p.stderr)
        # --scope: refused, and no session is left.
        before = set(self.P.sessions_state.glob("*.json"))
        err = self.register("dev", ["gh:acme/widget", "gh:marclawclaw/nanoclaw:maintain,"], fails=True)
        self.assertIn("apod broker: scope entry 'gh:marclawclaw/nanoclaw:maintain,': 'maintain,' isn't a level of gh "
                      "(read, triage, write, maintain): a stray ','?", err)
        self.assertEqual(set(self.P.sessions_state.glob("*.json")), before)
        # the identity file, and a preset's entry: refused, naming the file.
        err = self.register("", [], new=True, toml='scope = ["gh:acme/widget,"]\n', fails=True)
        self.assertRegex(err, r"/p\d+\.toml: scope entry 'gh:acme/widget,': .*',' can't be")
        err = self.register("", [], extra=["--scope-in", "/x/presets/web.toml", "ssh:host,"], fails=True)
        self.assertIn("apod broker: /x/presets/web.toml: scope entry 'ssh:host,'", err)
        # A kind no extension provides is still left out with a warning (test_extension_scope_kind).
        # grants.json: the launch goes ahead without the entry, with a warning.
        grants = self.P.grants
        old = grants.read_text() if grants.exists() else None
        self.addCleanup(lambda: grants.write_text(old) if old is not None else grants.unlink(missing_ok=True))
        grants.write_text(json.dumps({"identities": {"test": {"allow": [], "scope": [
            "gh:acme/widget:maintain,", "gh:other/public:read"]}}}))
        w = []
        sess = self.register("dev", [], warnings=w)
        self.assertIn("gh:other/public", sess["scope"])
        self.assertNotIn("maintain,", " ".join(sess["scope"]))
        self.assertIn(f"apod broker: ignoring saved entry in {grants} (approved for identity test): scope entry "
                      "'gh:acme/widget:maintain,': 'maintain,' isn't a level of gh", w[0])
        self.assertIn("(apod broker grants rm test gh:acme/widget:maintain, removes it)", w[0])
        # check-scope (apod resume, apod new): a line for each malformed entry, by its index.
        r = self.admin("check-scope", "gh:acme/widget", "gh:o/r,", "nope:x", "ssh:root@nas", "gh:o/r:maintain,")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([ln.split("\t")[0] for ln in r.stdout.splitlines()], ["1", "4"])

    def test_bind(self):
        """An action bound to some of a request's targets (a GraphQL field's) is checked against
        those only; a request without targets takes the level of any entry."""
        code = textwrap.dedent(f"""\
            import sys
            sys.path.insert(0, {str(HERE / "broker")!r})
            import core
            core.load_extensions()
            s = core.Session({{"id": "x", "identity": "nobody", "scope": {{"gh": ["acme/a", "acme/b"]}},
                              "levels": {{"gh": {{"acme/a": "triage", "acme/b": "read"}}}}}})
            r = core.Request("gh", "t")
            r.actions = ["gh:graphql mutation addComment", "gh:graphql query repository"]
            r.targets = [("gh", "acme/a"), ("gh", "acme/b")]
            assert core.evaluate(s, r)[0] == "ask"
            r.bind("gh:graphql mutation addComment", [("gh", "acme/a")])
            r.bind("gh:graphql query repository", [("gh", "acme/b")])
            assert core.evaluate(s, r)[0] == "allow", core.evaluate(s, r)
            assert core.allowed(s, "gh:api GET /rate_limit") and core.allowed(s, "github:fetch public")
            assert not core.allowed(s, "gh:pr create")
            # Only a target the broker can't place: approving it approves that, not the action anywhere.
            r = core.Request("gh", "t")
            r.actions, r.targets = ["gh:graphql mutation addComment"], [("unscoped", "node x")]
            assert core.evaluate(s, r)[1:3] == ([], [["unscoped", "node x"]]), core.evaluate(s, r)
            """)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env=dict(os.environ, **self.layout_env))
        self.assertEqual(p.returncode, 0, p.stderr)

    def gh_api_session(self):
        if self.gh_api_certs is False:
            self.skipTest("no openssl and no cryptography module to make the gh-api certificates")
        return self.register("dev", ["gh:acme/widget"], toml="[gh-api]\nenabled = true\n")

    def gh_api_tls(self, sess, sock=None):
        """A TLS connection to api.github.com as the pod has it: through the relay's socket (or
        straight to the broker's tunnel), checking the broker's certificate against its CA."""
        if sock is None:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(str(Path(sess["dir"]) / "broker.sock"))
            sock.sendall(b"POST /gh-api/tunnel HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n")
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += sock.recv(4096)
            self.assertTrue(buf.startswith(b"HTTP/1.1 200"), buf)
        ctx = ssl.create_default_context(cafile=str(self.P.broker / "gh-api/ca.pem"))
        tls = ctx.wrap_socket(sock, server_hostname="api.github.com")
        return tls, tls.makefile("rb")

    @staticmethod
    def gh_api_call(tls, f, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else b""
        tls.sendall(f"{method} {path} HTTP/1.1\r\nHost: api.github.com\r\nAuthorization: Bearer apod-gh-api-placeholder-token"
                    f"\r\nAccept: application/vnd.github+json\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
        status = int(f.readline().split()[1])
        n = 0
        while (line := f.readline()) not in (b"\r\n", b""):
            if line.lower().startswith(b"content-length:"):
                n = int(line.split(b":")[1])
        return status, json.loads(f.read(n))

    def test_gh_api(self):
        sess = self.gh_api_session()
        self.assertIn("gh-api", sess["providers"])
        self.assertEqual(sess["hosts"], {"api.github.com": "127.0.0.1"})
        self.assertEqual(sess["sysctls"], {"net.ipv4.ip_unprivileged_port_start": "443"})
        self.assertEqual(sess["start"], [["apod-gh-api-relay"]])
        self.assertEqual(sess["env"]["NODE_EXTRA_CA_CERTS"], "/run/apod-gh-api/ca.pem")
        self.assertIn([str(self.P.broker / "gh-api/ca.pem"), "/run/apod-gh-api/ca.pem", "ro"], sess["mounts"])
        self.assertFalse(any("key" in m[0] for m in sess["mounts"]))  # the CA's key stays on the host
        # gh auth token: a placeholder with gh-api, nothing without it.
        e = self.pod_env(sess)
        r = subprocess.run([sys.executable, SHIM, "auth", "token"], env=e, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "apod-gh-api-placeholder-token"))
        r = subprocess.run([sys.executable, SHIM, "auth", "token"], env=self.pod_env(self.sess), capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        FakeAPI.seen.clear()
        tls, f = self.gh_api_tls(sess)
        # REST in scope, at a level that allows it: sent on with the account's token, not the placeholder.
        st, out = self.gh_api_call(tls, f, "GET", "/repos/acme/widget/pulls?head=acme:feature&state=open&per_page=1")
        self.assertEqual((st, out["path"]), (200, "/repos/acme/widget/pulls?head=acme:feature&state=open&per_page=1"))
        self.assertEqual(FakeAPI.seen[-1]["auth"], "Bearer tok-agentbot")
        self.assertEqual(FakeAPI.seen[-1]["host"], "api.github.com")
        # GraphQL on the same connection, with an alias, as Claude Code's batch.
        q = 'query { rateLimit { remaining } a0: repository(owner:"acme",name:"widget"){ pullRequest(number:1){ reviewDecision } } }'
        st, out = self.gh_api_call(tls, f, "POST", "/graphql", {"query": q})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(FakeAPI.seen[-1]["body"])["query"], q)
        # Out of scope, or beyond its level: refused at once (no waiting for approval), never sent.
        n = len(FakeAPI.seen)
        t0 = time.time()
        st, out = self.gh_api_call(tls, f, "GET", "/repos/other/thing/pulls")
        self.assertEqual(st, 403)
        self.assertIn("out of this session's scope: gh:other/thing", out["message"])
        st, out = self.gh_api_call(tls, f, "DELETE", "/repos/acme/widget")
        self.assertEqual(st, 403)
        self.assertIn("not allowed by any level of what it acts on: gh:api DELETE /repos/{repo}", out["message"])
        st, out = self.gh_api_call(tls, f, "POST", "/graphql", {"query": 'mutation { deleteRepository(input:{}) { clientMutationId } }'})
        self.assertEqual(st, 403)
        self.assertLess(time.time() - t0, 3)  # APOD_BROKER_ASK_TIMEOUT is 4
        self.assertEqual(len(FakeAPI.seen), n)
        tls.close()
        # In the broker's log like any request, marked direct.
        log = [json.loads(x) for x in self.P.log.read_text().splitlines()]
        mine = [(e["request"], e["decision"]) for e in log if e["session"] == sess["id"]]
        self.assertIn(("GET https://api.github.com/repos/acme/widget/pulls?head=acme:feature&state=open&per_page=1 (direct)",
                       "allowed"), mine)
        self.assertIn(("GET https://api.github.com/repos/other/thing/pulls (direct)", "rejected"), mine)

    def test_gh_api_relay(self):
        # The pod's relay: a TCP port (443 in the pod) passed through to the broker's tunnel.
        sess = self.gh_api_session()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        e = dict(self.pod_env(sess), APOD_GH_API_PORT=str(port))
        r = subprocess.run([HERE / "extensions/apod-gh-api-relay"], env=e, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)

        def kill_relay():
            for d in Path("/proc").iterdir():
                try:
                    if d.name.isdigit() and f"APOD_GH_API_PORT={port}".encode() in (d / "environ").read_bytes():
                        os.kill(int(d.name), 9)
                except OSError:
                    pass
        self.addCleanup(kill_relay)
        tls, f = self.gh_api_tls(sess, socket.create_connection(("127.0.0.1", port)))
        st, out = self.gh_api_call(tls, f, "GET", "/repos/acme/widget")
        self.assertEqual((st, out["path"]), (200, "/repos/acme/widget"))
        tls.close()

    def test_gh_api_off_by_default_and_on_host_network(self):
        self.assertNotIn("gh-api", self.sess["providers"])
        self.assertEqual(self.sess["hosts"], {})
        if self.gh_api_certs is False:
            return
        warnings = []
        pdir_toml = "[gh-api]\nenabled = true\n"
        sess = self.register("dev", [], toml=pdir_toml, warnings=warnings)
        self.assertIn("gh-api", sess["providers"])
        # --network host: off, with a warning.
        pfile = self.tmp / "idfiles" / "hostnet.toml"
        pfile.parent.mkdir(parents=True, exist_ok=True)
        pfile.write_text(pdir_toml + '[gh]\nuser = "agentbot"\n')
        r = subprocess.run([sys.executable, BROKER, "register", "--identity", "test", "--identity-file", str(pfile),
                            "--project", str(self.tmp / "proj"), "--network", "host"], env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("gh-api", json.loads(r.stdout)["providers"])
        self.assertIn("shares the host's network", r.stderr)

    def test_clipboard(self):
        self.assertNotIn("clipboard", self.sess["providers"])  # off by default
        sess = self.register("dev", [], toml='allow = ["clipboard:image"]\n[clipboard]\nenabled = true\n')
        self.assertIn("clipboard", sess["providers"])
        self.assertIn([str(HERE / "extensions/apod-clipboard"), "/usr/local/bin/wl-paste", "ro"], sess["mounts"])
        e = dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock"))
        paste = lambda *a: subprocess.run([sys.executable, HERE / "extensions/apod-clipboard", *a], env=e,
                                          capture_output=True)
        img = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
        (self.tmp / "clip-types").write_text("text/plain\nUTF8_STRING\nimage/png\n")
        (self.tmp / "clip-is").write_text("image/png")
        (self.tmp / "clip-data").write_bytes(img)
        # What Claude Code runs: the image types (never the text ones), then the image.
        r = paste("-l")
        self.assertEqual((r.returncode, r.stdout), (0, b"image/png\n"), r.stderr)
        r = paste("--type", "image/png")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, img)
        # Text is refused in the pod, and by the broker.
        for args in ((), ("--type", "text/plain"), ("-p",), ("--watch", "cat")):
            r = paste(*args)
            self.assertEqual((r.returncode, r.stdout), (1, b""), args)
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(e["APOD_BROKER_SOCK"])
            body = b'{"type": "text/plain"}'
            s.sendall(b"POST /clipboard/read HTTP/1.0\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            self.assertIn(b" 400", b"".join(iter(lambda: s.recv(65536), b"")).split(b"\r\n")[0])
        # Nothing but text on the clipboard: no types, so Claude Code says there's no image.
        (self.tmp / "clip-types").write_text("text/plain\n")
        self.assertEqual(paste("-l").returncode, 1)
        r = paste("--type", "image/png")
        self.assertIn(b"no image/png on the host's clipboard", r.stderr)
        # Without the action in the role or the identity, a paste waits for approval (and times out).
        sess = self.register("dev", [], toml="[clipboard]\nenabled = true\n")
        e["APOD_BROKER_SOCK"] = str(Path(sess["dir"]) / "broker.sock")
        (self.tmp / "clip-types").write_text("image/png\n")
        r = paste("--type", "image/png")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"not allowed by any level of what it acts on: clipboard:image", r.stderr)

    def test_register_reads_identity_toml(self):
        # The same settings from the identity file: role, scope, allow, deny, the
        # extension tables, the git identity; and no warning about old files.
        w = []
        sess = self.register("", [], new=True, warnings=w, toml=(
            f'role = "dev"\nscope = ["ssh:devbox"]\nallow = ["ssh:connect", "ssh:login"]\ndeny = ["gh:pr create"]\n'
            f'[ssh]\nkey = "{self.tmp}/userkey"\n'))
        self.assertEqual(sess["role"], "dev")
        self.assertIn("ssh:login", sess["allowed"])
        self.assertNotIn("old identity files", w[0])
        self.assertIn("ssh", sess["providers"])
        state = json.loads((self.P.sessions_state / f"{sess['id']}.json").read_text())
        self.assertEqual(state["extra"], {"allow": ["ssh:connect", "ssh:login"], "deny": ["gh:pr create"]})
        self.assertEqual(state["git_identity"]["emails"], ["agent@example.com"])
        r = self.gh("pr", "create", "--title", "t", "--body", "b", sess=sess, cwd=self.work, expect=1)
        self.assertIn("never allowed", r.stderr)
        # The broker mounts nothing: a mount the guard would refuse (apod checks those) doesn't stop a session.
        self.register("", [], new=True, toml=f'[pod]\nro = ["{HERE}"]\n')
        # The launch's role still wins over the identity file's.
        self.assertEqual(self.register("reader", [], new=True, toml='role = "dev"\n')["role"], "reader")
        # A key after a [table] line is that table's: refused, not run with another role.
        pfile = self.tmp / "idfiles" / "misplaced.toml"
        pfile.parent.mkdir(parents=True, exist_ok=True)
        pfile.write_text('[gh]\nuser = "x"\nrole = "dev"\n')
        r = subprocess.run([sys.executable, BROKER, "register", "--identity", "t", "--identity-file", str(pfile),
                            "--project", str(self.tmp / "proj")], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("[gh] has role = ...: move it above the first [table]", r.stderr)

    def test_identity_adds_to_role(self):
        # allow = [...] in an identity's broker.toml adds to its levels, deny takes away.
        w = []
        sess = self.register("dev", [], toml=f'scope = ["ssh:devbox"]\nallow = ["ssh:connect", "ssh:login"]\n'
                                             f'deny = ["gh:pr create"]\n[ssh]\nkey = "{self.tmp}/userkey"\n', warnings=w)
        self.assertIn("ssh:login", sess["allowed"])
        self.assertIn("On anything in scope (allow): ssh:connect, ssh:login", sess["text"])
        r = self.gh("pr", "create", "--title", "t", "--body", "b", sess=sess, cwd=self.work, expect=1)
        self.assertIn("never allowed", r.stderr)
        # Kept across a broker restart, like the role and scope.
        state = json.loads((self.P.sessions_state / f"{sess['id']}.json").read_text())
        self.assertEqual(state["extra"], {"allow": ["ssh:connect", "ssh:login"], "deny": ["gh:pr create"]})
        # Not a list of PROVIDER:ACTION: the launch fails, rather than run with a role it didn't mean.
        pfile = self.tmp / "idfiles" / "badallow.toml"
        pfile.parent.mkdir(parents=True, exist_ok=True)
        pfile.write_text('allow = "ssh:login"\n')
        r = subprocess.run([sys.executable, BROKER, "register", "--identity", "t", "--identity-file", str(pfile),
                            "--project", str(self.tmp / "proj")], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('allow is a list of "PROVIDER:ACTION" patterns', r.stderr)

    def test_sign_commits(self):
        # The identity holds the key, the role the actions, the scope the repositories.
        toml = f'[git-sign]\nkey = "{self.tmp}/signkey"\n'
        origin = "git@github.com:acme/widget.git"  # the project's own repository, at read for reader
        reader = self.register("reader", ["gh:acme/widget"], toml=toml, remotes=[origin], extra=["--origin", origin])
        self.assertIn("git-sign", reader["providers"])  # git commit -S works, with approval
        # The old name of the table still works, with a warning.
        old = self.register("reader", ["gh:acme/widget"], toml=toml.replace("[git-sign]", "[sign]"))
        self.assertIn("git-sign", old["providers"])
        self.assertTrue(any("[sign] is now [git-sign]" in w for w in old["warnings"]))
        # A folder that isn't a git repository: nothing to sign, so off.
        (self.tmp / "notgit").mkdir(exist_ok=True)
        sess = self.register("dev", [], toml=toml, project=self.tmp / "notgit")
        self.assertNotIn("git-sign", sess["providers"])
        self.assertIn("git-sign (nothing in scope to act on", sess["context"])
        # A role that can't sign (reader: git commit -S waits for you): on, its key not asked for.
        self.assertFalse([k for k in reader["need_keys"] if k["path"].endswith("signkey")])
        self.assertNotIn("includeIf", str(reader["git_config"]))
        self.assertIn("git doesn't sign by default here", reader["context"])
        # The project's own repository at a level that doesn't sign: its key isn't asked for either.
        ro = self.register("dev", ["gh::read"], toml=toml, remotes=[origin], extra=["--origin", origin])
        self.assertFalse([k for k in ro["need_keys"] if k["path"].endswith("signkey")])
        self.assertNotIn("includeIf", str(ro["git_config"]))

        def git(*a, env=None):
            return subprocess.run(["git", *map(str, a)], env=env or self.env, capture_output=True, text=True)

        def gpgsign(repo, e, what="commit"):
            return git("-C", repo, "config", "--get", f"{what}.gpgsign", env=e).stdout.strip() or "unset"

        # Signed by default only in the project's own repository and those mounted read-write
        # (--repo) whose level signs: not in a scratch repository, which doesn't ask either.
        proj, rw, rwout, scratch = (self.tmp / n for n in ("signproj", "signrw", "signrwout", "scratch"))
        for repo, remote in ((proj, None), (rw, origin), (rwout, "https://github.com/evil/repo"), (scratch, None)):
            git("init", "-q", repo)
            if remote:
                git("-C", repo, "remote", "add", "origin", remote)
        sess = self.register("dev", ["gh:acme/widget"], toml=toml, project=proj,
                             extra=["--repo", rw, origin, "--repo", rwout, "https://github.com/evil/repo"])
        self.assertNotIn(["commit.gpgsign", "true"], sess["git_config"])  # not for the whole pod
        inc = [[f"includeIf.gitdir:{os.path.realpath(r / '.git')}.path", "/run/apod-broker/sign.gitconfig"]
               for r in (proj, rw)]
        self.assertEqual([c for c in sess["git_config"] if c[0].startswith("includeIf")], inc)
        self.assertEqual((Path(sess["dir"]) / "sign.gitconfig").read_text(),
                         "[commit]\n\tgpgsign = true\n[tag]\n\tgpgsign = true\n")
        self.assertIn(["gpg.ssh.allowedSignersFile", "/run/apod-broker/allowed_signers"], sess["git_config"])
        self.assertIn("namespaces=\"git\" ssh-", (Path(sess["dir"]) / "allowed_signers").read_text())
        self.assertIn(f"git signs by default only in {proj} (commits and tags); {rw} (commits and tags): "
                      "elsewhere", sess["context"])
        e = self.pod_env(sess)
        for repo, want in ((proj, "true"), (proj / "sub", "true"), (rw, "true"), (rwout, "unset"), (scratch, "unset")):
            (repo / "sub").mkdir(exist_ok=True)
            self.assertEqual(gpgsign(repo, e), want, repo)
            self.assertEqual(gpgsign(repo, e, "tag"), want, repo)

        # A linked worktree (herdr's): its .git file names its git directory in the main repository's.
        main, wt = self.tmp / "signmain", self.tmp / "signwt"
        git("init", "-q", main)
        git("-C", main, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        git("-C", main, "worktree", "add", "-q", wt)
        wts = self.register("dev", [], toml=toml, project=wt)
        gd = os.path.realpath(main / ".git/worktrees/signwt")
        self.assertIn([f"includeIf.gitdir:{gd}.path", "/run/apod-broker/sign.gitconfig"], wts["git_config"])
        we = self.pod_env(wts)
        self.assertEqual(gpgsign(wt, we), "true")
        self.assertEqual(gpgsign(main, we), "unset")  # the main repository's worktree isn't the project

        # What the level allows: commits only, tags only, neither; or auto = false.
        for deny, want in (("git-sign:tag", {"commit": "true", "tag": "unset"}),
                           ("git-sign:commit", {"commit": "unset", "tag": "true"})):
            s1 = self.register("dev", [], toml=f'deny = ["{deny}"]\n' + toml, project=proj)
            e1 = self.pod_env(s1)
            self.assertEqual({w: gpgsign(proj, e1, w) for w in want}, want)
            name = "sign-commit.gitconfig" if want["commit"] == "true" else "sign-tag.gitconfig"
            self.assertIn([f"includeIf.gitdir:{os.path.realpath(proj / '.git')}.path", f"/run/apod-broker/{name}"],
                          s1["git_config"])
        off = self.register("dev", [], toml=toml + "auto = false\n", project=proj)
        self.assertNotIn("includeIf", str(off["git_config"]))
        self.assertIn("git doesn't sign by default here ([git-sign] auto = false)", off["context"])
        # Characters git's patterns treat specially match only themselves.
        odd, oddx = self.tmp / "odd*?[x]", self.tmp / "oddy?x"
        for r in (odd, oddx):
            git("init", "-q", r)
        so = self.register("dev", ["gh:acme/widget"], toml=toml, project=proj, extra=["--repo", odd, origin])
        self.assertEqual([gpgsign(r, self.pod_env(so)) for r in (odd, oddx, scratch)], ["true", "unset", "unset"])

        def commit(repo, *extra, remote=None):
            if not (repo / ".git").exists():
                git("init", "-q", repo, env=e)
                if remote:
                    git("-C", repo, "remote", "add", "origin", remote, env=e)
            return git("-C", repo, "commit", "-q", "--allow-empty", "-m", "c", *extra, env=e)

        # In a repository in scope (by its push remote), as the identity's identity: signed.
        r = commit(rw)
        self.assertEqual(r.returncode, 0, r.stderr)
        obj = git("-C", rw, "cat-file", "commit", "HEAD", env=e).stdout
        self.assertIn("-----BEGIN SSH SIGNATURE-----", obj)
        allowed = self.tmp / "allowed_signers"
        allowed.write_text("agent@example.com " + (self.tmp / "signkey.pub").read_text())
        r = git("-C", rw, "-c", f"gpg.ssh.allowedSignersFile={allowed}", "verify-commit", "HEAD", env=e)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Good", r.stderr)
        # So is a clone of it made in the pod, with -S.
        r = commit(self.tmp / "signed", "-S", remote=origin)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-----BEGIN SSH SIGNATURE-----", git("-C", self.tmp / "signed", "cat-file", "commit", "HEAD").stdout)
        # As someone else: git-sign:as other isn't in the role; waits, fails.
        r = commit(rw, "--author", "Mallory <m@evil.example>")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not allowed by any level of what it acts on: git-sign:as other", self.admin("log", "-n", "1").stdout)
        # In a scratch repository: not signed, and the broker isn't asked.
        before = self.admin("log", "-n", "1").stdout
        r = commit(self.tmp / "elsewhere", remote="https://github.com/evil/repo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("SSH SIGNATURE", git("-C", self.tmp / "elsewhere", "cat-file", "commit", "HEAD").stdout)
        self.assertEqual(self.admin("log", "-n", "1").stdout, before)
        # With -S there, out of scope: waits, fails.
        r = commit(self.tmp / "elsewhere", "-S")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("out of this session's scope: gh:evil/repo", self.admin("log", "-n", "1").stdout)
        # A repository without a GitHub or Radicle remote: by its path; the project folder's are in scope.
        r = commit(self.tmp / "local", "-S")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"git-local:{self.tmp}/local", self.admin("log", "-n", "1").stdout)
        self.assertIn(f"git-local:{proj}/*", sess["scope"])

    # --- ssh -------------------------------------------------------------------------------

    def bind(self, agent, hostkey, sid):
        """session-bind@openssh.com as ssh sends it, signed by a host key held in a helper agent."""
        helper = self.tmp / "helper.sock"
        if not helper.exists():
            subprocess.Popen(["ssh-agent", "-D", "-a", str(helper)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                if helper.exists():
                    break
                time.sleep(0.05)
            for k in ("hostkey", "hostkey2"):
                subprocess.run(["ssh-add", "-q", self.tmp / k], env=dict(self.env, SSH_AUTH_SOCK=str(helper)), check=True)
        hk = blob_of(self.tmp / f"{hostkey}.pub")
        sig = Agent(helper).sign(hk, sid)
        msg = bytes([27]) + sshstr(b"session-bind@openssh.com") + sshstr(hk) + sshstr(sid) + sshstr(sig) + b"\0"
        return agent.call(msg)[0]

    def login_data(self, sid, user, key):
        return sshstr(sid) + bytes([50]) + sshstr(user.encode()) + sshstr(b"ssh-connection") + \
            sshstr(b"publickey") + b"\1" + sshstr(b"ssh-ed25519") + sshstr(key)

    def test_global_config_and_hosts_per_launch(self):
        self.P.config_file.write_text(f'role = "ops"\nscope = ["evil/*"]\n[ssh]\nkey = "{self.tmp}/userkey"\n')
        self.addCleanup(self.P.config_file.unlink)
        # The global key; hosts from the launch (--scope ssh:...). The global file's role and scope
        # are ignored, with a warning: no role, each kind's own default level.
        w = []
        sess = self.register("", ["ssh:devbox", "ssh:root@nas"], warnings=w)
        self.assertEqual(sess["role"], "")
        self.assertIn("role is ignored there", w[0])
        self.assertNotIn("evil/*", sess["scope"])
        self.assertIn("ssh", sess["providers"])
        self.assertEqual([s for s in sess["scope"] if s.startswith("ssh:")], ["ssh:devbox", "ssh:root@nas"])
        self.assertEqual(sess["env"]["SSH_AUTH_SOCK"], f"{sess['pod_dir']}/agent.sock")
        # ssh has no levels: a host in scope is logged in to whatever the role, so its key is
        # asked for. An entry written with a former level (ssh:HOST:login) is the same entry.
        w = []
        sess = self.register("reader", ["ssh:devbox:login", "ssh:root@nas:connect"], toml='[ssh]\n', warnings=w)
        self.assertIn("ssh", sess["providers"])
        self.assertEqual([s for s in sess["scope"] if s.startswith("ssh:")], ["ssh:devbox", "ssh:root@nas"])
        self.assertNotIn("has no level", w[0])
        self.assertIn("ssh: ssh:connect, ssh:login", sess["text"])
        # An identity's table merges over the global one: its hosts, the global key.
        sess = self.register("ops", ["ssh:devbox"], toml='[ssh]\n')
        self.assertEqual(sess["role"], "ops")
        self.assertIn("ssh:devbox", sess["scope"])
        self.assertEqual(Agent(Path(sess["dir"]) / "agent.sock").identities(), [blob_of(self.tmp / "userkey.pub")])
        r = self.admin("keys")
        self.assertRegex(r.stdout, rf"{self.tmp}/userkey +4h +all identities \[ssh\]\n")
        # An identity with no hosts: no ssh, and its key isn't asked for at launch.
        sess = self.register("ops", [])
        self.assertNotIn("ssh", sess["providers"])
        self.assertFalse([k for k in sess["need_keys"] if k["path"].endswith("userkey")])
        self.assertNotIn("SSH_AUTH_SOCK", sess["env"])

    def test_github_needs_a_named_account(self):
        w = []
        sess = self.register("dev", [], user="", remotes=["git@github.com:acme/widget.git"], warnings=w)
        self.assertNotIn("gh", sess["providers"])
        self.assertNotIn("github", sess["providers"])
        # Called directly, the broker still doesn't act for it with the host's active login.
        r = self.gh("api", "rate_limit", sess=sess, expect=1)
        self.assertIn("gh isn't set up for this pod", r.stderr)
        self.assertIn('add [gh] user = "ACCOUNT"', w[0])
        self.assertIn("names no GitHub account", sess["context"])
        # --gh-user names it for one launch, over the identity's [gh] user.
        pfile = self.tmp / "idfiles" / "ghuser.toml"
        pfile.parent.mkdir(parents=True, exist_ok=True)
        pfile.write_text('[gh]\nuser = "someoneelse"\n')
        r = subprocess.run([sys.executable, BROKER, "register", "--identity", "test", "--identity-file", str(pfile),
                            "--project", "/p", "--gh-user", "octo"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["accounts"]["gh"], "octo")
        # No GitHub remote: no warning (an identity that doesn't use GitHub isn't nagged).
        w = []
        self.register("ops", [], user="", warnings=w)
        self.assertNotIn("[gh] user", w[0])

    def test_your_roles_add_to_built_in_ones(self):
        self.P.roles.write_text('[roles.dev]\nallow = ["git-sign:other"]\ndefault_level = { rad = "read" }\n')
        self.addCleanup(self.P.roles.unlink)
        plain = {f[0]: f[2] for f in (l.split("\t") for l in self.admin("roles", "--plain").stdout.splitlines())}
        self.assertIn("git-sign:other", plain["dev"].split(","))  # added to the built-in dev
        self.assertIn("gh:pr create", plain["dev"].split(","))     # its levels' actions: gh write
        self.assertIn("gh:pr view", plain["dev"].split(","))       # and the levels below
        self.assertNotIn("rad:push branch", plain["dev"].split(","))  # rad read, over the built-in write
        out = self.admin("roles").stdout
        dev = out.split("\ndev\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("default levels: gh write, rad read, git-local sign", dev)
        self.assertIn("on anything in scope (allow): git-sign:other", dev)
        full = self.admin("roles", "dev").stdout
        self.assertIn("gh write (default): gh:pr create", full)
        self.assertNotIn("gh maintain", full)
        # The old form (a list per extension) is refused, with what a role has now.
        self.P.roles.write_text('[roles.dev]\ngh = ["pr merge"]\n')
        self.assertIn("role dev: gh: a role has description, default_level, allow, deny only", self.admin("roles").stdout)
        r = subprocess.run([sys.executable, BROKER, "register", "--identity", "t", "--identity-file",
                            str(self.register("", [])["_file"]), "--project", str(self.tmp / "proj"), "--role", "dev"],
                           env=self.env, capture_output=True, text=True)
        self.assertIn("role dev: gh: a role has", r.stderr)

    def test_ssh_agent_signs_only_for_hosts_in_scope(self):
        sess = self.register("reader", ["ssh:devbox"], toml=f'[ssh]\nkey = "{self.tmp}/userkey"\n')
        sock = Path(sess["dir"]) / "agent.sock"
        user = blob_of(self.tmp / "userkey.pub")
        a = Agent(sock)
        self.assertEqual(a.identities(), [user])  # the broker's other keys (signing) aren't offered
        sid = os.urandom(32)
        self.assertEqual(self.bind(a, "hostkey", sid), 6)
        # ssh:devbox covers the user the host's ssh config gives devbox (no User: yours), no other.
        self.assertIsNotNone(a.sign(user, self.login_data(sid, getpass.getuser(), user)))
        self.assertIsNone(a.sign(user, self.login_data(sid, "root", user)))
        self.assertIn(f"ssh login as root to devbox", self.admin("log", "-n", "1").stdout)
        # A forged binding (signature over another session id) is refused by the real agent.
        b = Agent(sock)
        hk = blob_of(self.tmp / "hostkey.pub")
        self.assertEqual(b.call(bytes([27]) + sshstr(b"session-bind@openssh.com") + sshstr(hk) + sshstr(os.urandom(32))
                                + sshstr(b"\0" * 20) + b"\0")[0], 5)
        # No binding: refused (after asking).
        self.assertIsNone(b.sign(user, self.login_data(os.urandom(32), "me", user)))
        # Another host: waits for approval; approved for the session, it then passes.
        c = Agent(sock)
        sid2 = os.urandom(32)
        self.assertEqual(self.bind(c, "hostkey2", sid2), 6)
        self.assertIsNone(c.sign(user, self.login_data(sid2, "root", user)))
        log = self.admin("log", "-n", "1").stdout
        self.assertIn("ssh login as root to key:SHA256:", log)
        eid = log.split()[0]
        self.admin("allow", eid, "--session")
        self.assertIsNotNone(c.sign(user, self.login_data(sid2, "root", user)))
        # Not a login: never signed through the pod's agent.
        self.assertIsNone(a.sign(user, b"some other data"))
        # A name that would move the cursor in your terminal: refused, and written out in the log.
        self.assertIsNone(a.sign(user, self.login_data(sid, "x\x1b[1Ay", user)))
        log = self.admin("log", "-n", "1").stdout
        self.assertIn("ssh login as x\\x1b[1Ay", log)
        self.assertNotIn("\x1b", log)

    def test_ssh_connect_through_broker(self):
        sess = self.register("ops", ["ssh:devbox"], toml=f'[ssh]\nkey = "{self.tmp}/userkey"\n')
        e = self.pod_env(sess)
        r = subprocess.run([str(self.shim_bin / "apod-ssh-connect"), "devbox", "22"], input=b"hello", env=e,
                           capture_output=True, timeout=20)
        self.assertEqual(r.stdout, b"hello", r.stderr)
        r = subprocess.run([str(self.shim_bin / "apod-ssh-connect"), "evil.example", "22"], input=b"x", env=e,
                           capture_output=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"rejected", r.stderr)
        # A host in scope, but another port: a tunnel, not ssh.
        r = subprocess.run([str(self.shim_bin / "apod-ssh-connect"), "devbox", "8080"], input=b"x", env=e,
                           capture_output=True, timeout=20)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"ssh:connect port", r.stderr)
        known = (Path(sess["dir"]) / "known_hosts").read_text()
        self.assertIn("devbox ssh-ed25519", known)
        conf = (Path(sess["dir"]) / "ssh_config").read_text()
        self.assertIn("ProxyCommand", conf)
        # ssh devbox in the pod logs in as the host's ssh would, not as the pod's user.
        self.assertIn(f"Host devbox\n    User {getpass.getuser()}\n", conf)
        sess = self.register("ops", ["ssh:deploy@nas"], toml=f'[ssh]\nkey = "{self.tmp}/userkey"\n')
        self.assertIn("Host nas\n    User deploy\n", (Path(sess["dir"]) / "ssh_config").read_text())

    # --- rad -------------------------------------------------------------------------------

    def test_rad_is_opt_in_and_on_only_for_radicle_projects(self):
        toml = f'[rad]\nnid = "{NID}"\nstorage = "{self.tmp}/radstore"\nhome = "{self.tmp}/radhome"\n'
        # Neither enabled nor autodetect: off, even in a Radicle project (with a warning); GitHub stays on.
        w = []
        sess = self.register("dev", [], toml=toml, remotes=[f"rad://{RID}", "https://github.com/o/r"], warnings=w)
        self.assertNotIn("rad", sess["providers"])
        self.assertNotIn(f"rad:{RID}", sess["scope"])
        self.assertIn("github", sess["providers"])
        self.assertIn("but the broker's rad extension is off", w[0])
        self.assertFalse(any("rad" in str(c) for c in sess["git_config"]))
        # A rad: entry without enabled: still off, and dropped from the scope.
        sess = self.register("dev", [f"rad:{RID}"], toml=toml)
        self.assertNotIn("rad", sess["providers"])
        self.assertIn("rad (not set up", sess["context"])
        self.assertNotIn(f"rad:{RID}", sess["scope"])
        # enabled = true: on for the rad: entries, not for the folder's remotes.
        on = toml + "enabled = true\n"
        self.assertIn("rad", self.register("dev", [f"rad:{RID}"], toml=on)["providers"])
        sess = self.register("dev", [], toml=on, remotes=[f"rad://{RID}"])
        self.assertNotIn("rad", sess["providers"])
        self.assertIn("rad (nothing in scope to act on", sess["context"])
        self.assertEqual(sess["need_keys"], [])
        # autodetect = true: the folder's rad remotes join the scope.
        auto = toml + "autodetect = true\n"
        sess = self.register("dev", [], toml=auto, remotes=[f"rad://{RID}"])
        self.assertIn("rad", sess["providers"])
        self.assertIn(f"rad:{RID}", sess["scope"])
        # A role that can't push: on (fetches), without asking for the identity's key.
        sess = self.register("reader", [], toml=auto, remotes=[f"rad://{RID}"])
        self.assertIn("rad", sess["providers"])
        self.assertFalse([k for k in sess["need_keys"] if "radicle" in k["path"]])
        # enabled = false wins.
        sess = self.register("dev", [], toml=auto + "enabled = false\n", remotes=[f"rad://{RID}"])
        self.assertNotIn("rad", sess["providers"])
        self.assertIn("rad (turned off", sess["context"])

    def test_rad_fetch_and_push(self):
        toml = f'[rad]\nautodetect = true\nnid = "{NID}"\nstorage = "{self.tmp}/radstore"\nhome = "{self.tmp}/radhome"\n'
        sess = self.register("dev", [], toml=toml, remotes=[f"rad://{RID}"])
        self.assertIn("rad", sess["providers"])
        self.assertIn(f"rad:{RID}", sess["scope"])
        e = self.git_env(sess)
        d = self.tmp / "radclone"
        r = subprocess.run(["git", "clone", "-q", f"rad://{RID}", d], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        refs = subprocess.run(["git", "-C", d, "ls-remote", "origin"], env=e, capture_output=True, text=True).stdout
        self.assertIn("refs/heads/master", refs)
        self.assertNotIn("namespaces", refs)
        subprocess.run(["git", "-C", d, "commit", "-q", "--allow-empty", "-m", "work"], env=e, check=True)
        r = subprocess.run(["git", "-C", d, "push", "origin", "HEAD:refs/heads/topic"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        head = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], env=e, capture_output=True, text=True).stdout.strip()
        onward = lambda ref: subprocess.run(["git", "-C", self.onward, "rev-parse", "-q", "--verify",
                                             f"refs/namespaces/{NID}/{ref}"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(onward("refs/heads/topic"), head)
        r = subprocess.run(["git", "-C", d, "push", "-o", "patch.message=hi", "origin", "HEAD:refs/patches"], env=e,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(onward("refs/heads/patches-pushed"), head)
        self.assertIn("patch.message=hi", Path(str(self.onward) + ".options").read_text())
        r = subprocess.run(["git", "-C", d, "push", "origin", "HEAD:master"], env=e, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("rad:push default-branch", r.stderr)
        self.assertNotEqual(onward("refs/heads/master"), head)
        # Rewriting topic: a force push, which dev may do; it goes on as one.
        subprocess.run(["git", "-C", d, "commit", "-q", "--amend", "--allow-empty", "-m", "rewritten"], env=e, check=True)
        r = subprocess.run(["git", "-C", d, "push", "-f", "origin", "HEAD:refs/heads/topic"], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        new = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], env=e, capture_output=True, text=True).stdout.strip()
        self.assertEqual(onward("refs/heads/topic"), new)
        self.assertIn(f"git push --force rad:{RID} refs/heads/topic", self.admin("log", "-n", "3").stdout)

    def rad_pod(self, role="dev"):
        """A pod with Radicle, and its rad: rad(*args) -> the finished process, run in a clone."""
        toml = f'[rad]\nautodetect = true\nnid = "{NID}"\nstorage = "{self.tmp}/radstore"\nhome = "{self.tmp}/radhome"\n'
        sess = self.register(role, [], toml=toml, remotes=[f"rad://{RID}"])
        here = self.tmp / "radhere"
        if not here.exists():
            subprocess.run(["git", "init", "-q", here], check=True)
            subprocess.run(["git", "-C", here, "remote", "add", "rad", f"rad://{RID}"], check=True)
        shim = self.tmp / "podbin/rad"
        if not shim.exists():
            shim.parent.mkdir(exist_ok=True)
            shim.symlink_to(SHIM)
        env = self.pod_env(sess)
        return sess, lambda *args, cwd=here: subprocess.run([sys.executable, shim, *args], cwd=cwd, env=env,
                                                            capture_output=True, text=True)

    def test_rad_separate_key_in_the_users_clone(self):
        # rad clone and rad init give a clone a pushurl with the user's node ID. A pod with a key of its
        # own ([rad] home) pushes from it to its own namespace; to any other node's, it can't.
        other, clone = "z6MkmYucoULbq2YyKLoCgCNptGGLqkxEDhR5xxthiJiTcJMf", self.tmp / "radusers"
        own = self.tmp / "home/.radicle"
        own.mkdir(exist_ok=True)
        (own / "nid").write_text(NID2)
        self.addCleanup(shutil.rmtree, own)
        toml = f'[rad]\nautodetect = true\nnid = "{NID}"\nstorage = "{self.tmp}/radstore"\nhome = "{self.tmp}/radhome"\n'
        e = self.git_env(self.register("dev", [], toml=toml, remotes=[f"rad://{RID}"]))
        run = lambda *a: subprocess.run(["git", "-C", clone, *a], env=e, capture_output=True, text=True)
        subprocess.run(["git", "clone", "-q", "-o", "rad", f"rad://{RID}", clone], env=e, check=True)
        run("remote", "set-url", "--push", "rad", f"rad://{RID}/{NID2}")
        run("commit", "-q", "--allow-empty", "-m", "by a pod")
        r = run("push", "rad", "HEAD:refs/heads/by-a-pod")
        self.assertEqual(r.returncode, 0, r.stderr)
        landed = subprocess.run(["git", "-C", self.onward, "rev-parse", f"refs/namespaces/{NID}/refs/heads/by-a-pod"],
                                capture_output=True, text=True).stdout
        self.assertEqual(landed, run("rev-parse", "HEAD").stdout)
        run("remote", "set-url", "--push", "rad", f"rad://{RID}/{other}")
        self.assertIn("can't push to another peer's namespace", run("push", "rad", "HEAD:refs/heads/x").stderr)

    def rad_ran(self):
        f = self.tmp / "rad-ran"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    def test_rad_commands_run_on_the_host(self):
        sess, rad = self.rad_pod()
        self.assertIn([str(SHIM), "/usr/local/bin/rad", "ro"], sess["mounts"])
        self.assertIn("rad is a shim", sess["context"])
        issue, comment = "a" * 40, "b" * 40
        r = rad("issue", "comment", issue, "-m", "--edit=x\nsecond line", "--reply-to", comment)
        self.assertEqual(r.returncode, 0, r.stderr)
        ran = self.rad_ran()[-1]
        # The message stays one argument of its own flag, whatever it starts with.
        self.assertEqual(ran["argv"], ["issue", "comment", issue, "--message=--edit=x\nsecond line",
                                       f"--reply-to={comment}", f"--repo=rad:{RID}"])
        self.assertEqual(ran["home"], f"{self.tmp}/radhome")
        self.assertEqual(ran["agent"], sess["agent"])
        self.assertIn("ran issue comment", r.stdout)
        # -r is the repository, but rad patch's revision.
        rad("patch", "diff", "abcdef1", "-r", comment)
        self.assertEqual(self.rad_ran()[-1]["argv"], ["patch", "diff", "abcdef1", f"--revision={comment}", f"--repo=rad:{RID}"])
        rad("patch")
        self.assertEqual(self.rad_ran()[-1]["argv"], ["patch", "list", f"--repo=rad:{RID}"])
        # Without a rad:// remote in the folder, the repository has to be named.
        self.assertIn("--repo RID", rad("patch", "list", cwd=self.tmp).stderr)
        self.assertEqual(rad("patch", "list", "--repo", f"rad:{RID}", cwd=self.tmp).returncode, 0)

    def test_rad_refuses_what_it_does_not_know(self):
        _, rad = self.rad_pod("maintainer")
        before, oid = len(self.rad_ran()), "a" * 40
        for args, said in (
                (("issue", "delete", oid), "isn't available"), (("auth",), "isn't available"),
                (("node", "stop"), "isn't available"), (("cob", "update"), "isn't available"),
                # Someone else's words under the same key: the user's own comments.
                (("issue", "comment", oid, "-m", "x", "--edit", oid), "--edit"),
                (("patch", "comment", oid, "-m", "x", "--redact", oid), "--redact"),
                (("issue", "comment", oid), "--message is missing"),
                (("issue", "comment", oid, "-m", " "), "isn't a value"),
                (("patch", "show", "--help-me", oid), "--help-me"),
                (("patch", "show", "../x"), "isn't the patch ID"),
                (("patch", "show", "--", "--repo=zother"), "isn't the patch ID"),
                (("patch", "show"), "give one patch ID"), (("patch", "show", oid, oid), "give one patch ID"),
                (("patch", "list", "--repo", "../../x"), "isn't a value"),
                (("cob", "show", "-t", "xyz.radicle.id", "-o", oid), "isn't a value")):
            r = rad(*args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn(said, r.stderr, args)
        self.assertEqual(len(self.rad_ran()), before)
        self.assertIn("rad issue comment ISSUE", rad("--help").stdout)

    def test_rad_levels_and_scope(self):
        sess, rad = self.rad_pod("reader")
        self.assertEqual(rad("patch", "list").returncode, 0)
        before = len(self.rad_ran())
        r = rad("issue", "comment", "a" * 40, "-m", "hi")
        self.assertEqual(r.returncode, 1)
        self.assertIn("needs your approval (rad:issue comment needs write", r.stderr)
        other = "z42hL2jL4XNk6K8oHQaSWfMgCL7ji"
        r = rad("patch", "list", "--repo", other)
        self.assertIn(f"out of this session's scope: rad:{other}", r.stderr)
        self.assertEqual(len(self.rad_ran()), before)
        # In scope, but not in the identity's storage: says so, with what fixes it, for rad and git alike.
        toml = f'[rad]\nenabled = true\nnid = "{NID}"\nstorage = "{self.tmp}/radstore"\nhome = "{self.tmp}/radhome"\n'
        sess = self.register("dev", [f"rad:{other}"], toml=toml)
        fix = f"RAD_HOME={self.tmp}/radhome rad seed rad:{other}"
        r = subprocess.run([sys.executable, self.tmp / "podbin/rad", "patch", "list", "--repo", other],
                           env=self.pod_env(sess), capture_output=True, text=True)
        self.assertIn(fix, r.stderr)
        r = subprocess.run(["git", "ls-remote", f"rad://{other}"], env=self.git_env(sess), capture_output=True, text=True)
        self.assertIn(fix, r.stderr)

    def test_rad_locked_key(self):
        _, rad = self.rad_pod()
        r = rad("issue", "comment", "a" * 40, "-m", "locked")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not found in agent", r.stdout)
        self.assertIn("apod broker keys", r.stderr)
        item = next(line.split()[0] for line in self.admin("pending").stdout.splitlines() if "-m locked" in line)
        self.assertEqual(self.admin("dismiss", item).returncode, 0)  # "needs you" would reach the TUI's tests

    def test_rad_issues_from_cob(self):
        # Issues as rad 0.25's rad cob show prints them.
        text = lambda author, body, ts, **kw: {"author": author, "reactions": [], "resolved": False, "body": body,
                                               "edits": [{"author": author, "timestamp": ts, "body": body, "embeds": []}], **kw}
        a, b, c1, c2, c3 = "75f3" + "0" * 36, "6a41" + "0" * 36, "1" * 40, "2" * 40, "3" * 40
        (self.tmp / "rad-cob" / a).write_text(json.dumps(
            {"assignees": [], "title": "Flux capacitor", "state": {"status": "open"}, "labels": ["bug"], "thread": {"comments": {
                c2: text(NID2, "Second", 1798791318000, replyTo=c1), a: text(NID, "More power", 1798791109000),
                c1: text(NID, "First", 1798791263000, replyTo=a), c3: None}, "timeline": [a, c1, c3, c2]}}) + "\n")
        (self.tmp / "rad-cob" / b).write_text(json.dumps(
            {"assignees": [], "title": "Done", "state": {"status": "closed", "reason": "solved"}, "labels": [],
             "thread": {"comments": {b: text(NID, "x", 1798791109000)}, "timeline": [b]}}) + "\n")
        _, rad = self.rad_pod("reader")
        self.assertEqual(rad("issue").stdout, f"75f3000  open  Flux capacitor [bug]  (comments: 2, by {NID})\n")
        self.assertEqual(rad("issue", "list", "--solved").stdout, f"6a41000  solved  Done  (comments: 0, by {NID})\n")
        self.assertEqual(len(rad("issue", "list", "--all").stdout.splitlines()), 2)
        self.assertEqual(rad("issue", "show", "75f3000").stdout, textwrap.dedent(f"""\
            Flux capacitor
            issue {a}, open, by {NID} 2027-01-01 08:11 UTC
            labels: bug

            More power

            --- comment {c1} by {NID} 2027-01-01 08:14 UTC
            First

            --- comment {c2} by {NID2} 2027-01-01 08:15 UTC, in reply to {c1}
            Second
            """))
        r = rad("issue", "show", "deadbeef")
        self.assertEqual(r.returncode, 1)
        self.assertIn("'deadbeef' not found", r.stderr)

    def test_rad_job_results(self):
        # A job in storage: a ref to its first change, which has the commit as a parent; and its
        # operations as rad 0.25's rad cob log --format=json prints them, newest first.
        store = self.tmp / "radstore" / RID
        g = lambda *a: subprocess.run(["git", "-C", store, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                      capture_output=True, text=True, check=True).stdout.strip()
        tree = g("rev-parse", "master^{tree}")
        tested, untested = g("commit-tree", tree, "-m", "tested"), g("commit-tree", tree, "-m", "untested")
        job = g("commit-tree", tree, "-p", tested, "-m", "job")
        g("update-ref", f"refs/namespaces/{NID2}/refs/cobs/xyz.radworks.job/{job}", job)
        op = lambda author, ts, **action: json.dumps({"id": job, "actions": [action], "author": author, "timestamp": ts,
                                                      "parents": [], "related": [], "identity": "0" * 40})
        cob = self.tmp / "rad-cob" / f"{job}.log"
        run = {"uuid": "10e2bcf7", "log": "https://ci.example/log"}
        ops = [op(NID, 3, Finished={"reason": "Succeeded", "uuid": "10e2bcf7"}),  # another node's run: not its to finish
               op(NID2, 2, Run=run), op(NID2, 1, Request={"oid": tested})]
        cob.write_text("\n".join(ops) + "\n")
        _, rad = self.rad_pod("reader")
        status = lambda: [(n["node_id"], r["status"]) for j in json.loads(rad("job", "show", tested[:8]).stdout)["jobs"]
                          for n in j["runs"] for r in n["runs"]]
        self.assertEqual(status(), [(NID2, "started")])
        cob.write_text("\n".join([op(NID2, 4, Finished={"reason": "Failed", "uuid": "10e2bcf7"}), *ops]) + "\n")
        self.assertEqual(status(), [(NID2, "failed")])
        self.assertEqual(json.loads(rad("job", "list").stdout)["jobs"][0]["oid"], tested)
        r = rad("job", "show", untested)
        self.assertEqual((r.returncode, json.loads(r.stdout)["count"]), (0, 0))
        self.assertIn("no CI job here", r.stderr)
        # Any node the host's follows can publish a job: one that makes no sense doesn't hide the others.
        for n, bad in enumerate([op(NID, 1, Request={}), op(NID, 1), "null", json.dumps({"author": NID, "actions": [{}]})]):
            oid = g("commit-tree", tree, "-p", tested, "-m", f"bad {n}")
            g("update-ref", f"refs/namespaces/{NID}/refs/cobs/xyz.radworks.job/{oid}", oid)
            (self.tmp / "rad-cob" / f"{oid}.log").write_text(bad + "\n")
        self.assertEqual(status(), [(NID2, "failed")])

    def desktop_notified(self, text, timeout=3):
        """Whether the broker ran notify-send for a request with text (it runs in the background)."""
        f = self.tmp / "desktop-notified"
        end = time.time() + timeout
        while True:
            if f.exists() and text in f.read_text():
                return True
            if time.time() > end:
                return False
            time.sleep(0.1)

    def test_tui_approves(self):
        import fcntl
        import pty
        import select
        import struct
        import termios
        p = subprocess.Popen([sys.executable, SHIM, "release", "delete", "v9", "--yes"], cwd=self.work,
                             env=dict(self.env, APOD_BROKER_SOCK=str(Path(self.sess["dir"]) / "broker.sock")),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(40):
            if "release delete" in self.admin("pending").stdout:
                break
            time.sleep(0.1)
        self.assertTrue(self.desktop_notified("release delete v9"))  # no TUI yet: notify-send
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
        ui = subprocess.Popen([sys.executable, BROKER, "ui"], stdin=slave, stdout=slave, stderr=slave,
                              env=dict(self.env, TERM="xterm-256color", APOD_BROKER_NOTIFY="osc9"), start_new_session=True)
        os.close(slave)
        screen = b""

        def read_until(text, timeout=5):
            nonlocal screen
            end = time.time() + timeout
            while time.time() < end:
                if text in screen:
                    return True
                if select.select([master], [], [], 0.1)[0]:
                    screen += os.read(master, 65536)
                    if text in screen:
                        return True
            return False

        self.assertTrue(read_until(b"release delete"), screen[-2000:])
        self.assertTrue(read_until(b"Allow once"))
        os.write(master, b"a")  # the key
        o, e = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, e)
        self.assertTrue(read_until(b"allowed once"))
        # The mouse: a click on the "a Allow once" button (bottom row, from column 1) approves too.
        p = subprocess.Popen([sys.executable, SHIM, "release", "delete", "v8", "--yes"], cwd=self.work,
                             env=dict(self.env, APOD_BROKER_SOCK=str(Path(self.sess["dir"]) / "broker.sock")),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertTrue(read_until(b"release delete v8"))
        # A request arriving while the TUI runs: a desktop notification through the terminal.
        self.assertTrue(read_until(b"\x1b]9;apod broker: test asks: gh release delete v8"), screen[-500:])
        self.assertFalse(self.desktop_notified("release delete v8", timeout=0.5))  # the TUI's only, not notify-send's too
        os.write(master, b"\x1b[<0;3;30M\x1b[<0;3;30m")
        o, e = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, e)
        # y copies the selected request (OSC 52, base64); m lets go of the mouse to select text.
        os.write(master, b"y")
        self.assertTrue(read_until(b"\x1b]52;c;"), screen[-500:])
        copied = screen.split(b"\x1b]52;c;")[-1].split(b"\x1b")[0]
        self.assertIn(b"release delete v8", base64.b64decode(copied))
        os.write(master, b"m")
        self.assertTrue(read_until(b"mouse off"))
        self.assertTrue(read_until(b"Mouse on"))  # the button now turns it back on
        screen = b""
        os.write(master, b"m")
        self.assertTrue(read_until(b"elect text"))  # curses redraws only what changed

        def ask(tag):
            p = subprocess.Popen([sys.executable, SHIM, "release", "delete", tag, "--yes"], cwd=self.work,
                                 env=dict(self.env, APOD_BROKER_SOCK=str(Path(self.sess["dir"]) / "broker.sock")),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertTrue(read_until(f"release delete {tag}".encode()), screen[-500:])
            return p

        # * marks every waiting request, and a allows them all.
        both = [ask("v6"), ask("v5")]
        os.write(master, b"*")
        self.assertTrue(read_until(b"2 marked"), screen[-500:])
        os.write(master, b"a")
        for p in both:
            o, e = p.communicate(timeout=10)
            self.assertEqual(p.returncode, 0, e)
        self.assertTrue(read_until(b"allowed once: 2 of 2 requests"), screen[-500:])
        # The first to arrive is selected, and stays so as others arrive. Space marks it and moves
        # down; d denies only the marked one, and v3, not decided, stays selected. Deciding it
        # moves on to the next one waiting.
        v4, v3, v2 = ask("v4"), ask("v3"), ask("v2")
        screen = b""
        os.write(master, b" ")
        self.assertTrue(read_until(b"1 marked"), screen[-500:])
        os.write(master, b"d")
        v4.communicate(timeout=10)
        self.assertNotEqual(v4.returncode, 0)
        self.assertTrue(read_until(b"denied: gh release delete v4"), screen[-500:])
        os.write(master, b"a")
        o, e = v3.communicate(timeout=10)
        self.assertEqual(v3.returncode, 0, e)
        self.assertIsNone(v2.poll())
        os.write(master, b"a")
        o, e = v2.communicate(timeout=10)
        self.assertEqual(v2.returncode, 0, e)
        os.write(master, b"\x1b[<0;16;2M\x1b[<0;16;2m")  # the Sessions tab
        self.assertTrue(read_until(b"acme/widget"))
        os.write(master, b"q")
        ui.wait(timeout=5)
        os.close(master)
        self.assertEqual(ui.returncode, 0)
        # The TUI quit: the broker's notify-send again, at once (no waiting out TUI_FRESH).
        p = subprocess.Popen([sys.executable, SHIM, "release", "delete", "v7", "--yes"], cwd=self.work,
                             env=dict(self.env, APOD_BROKER_SOCK=str(Path(self.sess["dir"]) / "broker.sock")),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertTrue(self.desktop_notified("release delete v7"))
        eid = next(l.split()[0] for l in self.admin("pending").stdout.splitlines() if "release delete v7" in l)
        self.admin("deny", eid)
        p.communicate(timeout=10)

    def scope_set(self, sess, entry, replace=None):
        return unix_post(str(self.P.admin_sock), "/scope/set", {"session": sess["id"], "entry": entry, "replace": replace})

    def test_scope_of_a_running_session(self):
        """/scope/set (the TUI's a and e): an entry added to a running session, at exactly the level
        written, lower than before too, or in another's place; saved with the session, and only
        for it. Refused: what the kind can't mean, and what only a launch can set up."""
        sess = self.register("dev", ["gh:acme/widget"])
        self.gh("pr", "view", "3", "-R", "other/secret", sess=sess, expect=1)
        status, r = self.scope_set(sess, " gh:Other/Secret:read ")
        self.assertEqual((status, r), (200, {"kind": "gh", "value": "other/secret", "entry": "gh:other/secret:read"}))
        self.ran("pr", "view", "3", "-R", "other/secret", sess=sess)
        self.assertIn("gh:other/secret read", self.gh("auth", "status", sess=sess).stdout)
        r = self.gh("issue", "comment", "1", "-R", "other/secret", "--body", "x", sess=sess, expect=1)
        self.assertIn("needs triage on gh:other/secret, which is read", r.stderr)
        # Lowered, in its place.
        order = list(self.levels(sess))
        self.assertEqual(self.scope_set(sess, "gh:acme/widget:read", ["gh", "acme/widget"])[0], 200)
        self.assertEqual(list(self.levels(sess)), order)
        r = self.gh("pr", "create", "--title", "t", "--body", "b", sess=sess, expect=1)
        self.assertIn("needs write on gh:acme/widget, which is read", r.stderr)
        # Without a level: the session's default. Another value: the old entry goes.
        self.assertEqual(self.scope_set(sess, "gh:acme/other", ["gh", "other/secret"])[1]["entry"], "gh:acme/other:write")
        self.assertNotIn("gh:other/secret", self.levels(sess))
        # An implied entry becomes a written one; gh:@public stays at read.
        self.assertEqual(self.scope_set(sess, "gh:@public:maintain", ["gh", "@public"])[1]["entry"], "gh:@public:read")
        self.assertEqual(self.levels(sess)["gh:@public"], "read")
        saved = json.loads((self.P.sessions_state / f"{sess['id']}.json").read_text())
        self.assertEqual(saved["levels"]["gh"]["acme/other"], "write")
        self.assertNotIn("gh:acme/other", self.levels(self.sess))
        before = self.levels(sess)
        for entry, replace, why in (("gh:o/r:wrte", None, "gh has no level wrte"), ("nope:x", None, "no extension provides"),
                                    ("gh", None, "gh alone is worked out at launch"),
                                    (f"rad:{RID}", None, "the rad extension is off for this pod: nothing in scope"),
                                    ("gh:o/r", ["gh", "gone/gone"], "gh:gone/gone is no longer in this session's scope")):
            status, r = self.scope_set(sess, entry, replace)
            self.assertEqual(status, 400, entry)
            self.assertIn(why, r["error"])
        self.assertIn("no session", self.scope_set({"id": "gone"}, "gh:o/r")[1]["error"])
        self.assertEqual(self.levels(sess), before)

    def test_tui_scope_prompt(self):
        """The pieces of the TUI's scope prompt: buttons, line editing, hints."""
        import curses
        tui = self.tui()
        s = {"id": "s1", "name": "", "identity": "me", "project": "/p", "levels": {"gh": {"o/r": "read"}}}
        st = {"sessions": [s]}
        entry = {"session": "s1", "kind": "gh", "value": "o/r"}
        keys = lambda item: [k for k, _ in tui.tui_buttons("sessions", item)][:-3]
        self.assertEqual(keys(s), ["a", "/"])
        self.assertEqual(keys(entry), ["a", "e", "x", "/"])
        self.assertEqual(keys(dict(entry, kind="granted")), ["a", "x", "/"])
        self.assertEqual(keys(None), ["/"])  # no session, or none the filter matches
        self.assertIsNone(tui.scope_prompt({"sessions": []}, entry))
        self.assertEqual(tui.scope_prompt(st, s)["text"], "")
        t = ("gh:o/r:read", 11)
        for k, want in ((23, ("gh:o/r:", 7)), (ord("x"), ("gh:o/r:x", 8)), (127, ("gh:o/r:", 7)), (23, ("gh:o/", 5)),
                        (curses.KEY_HOME, ("gh:o/", 0)), (curses.KEY_DC, ("h:o/", 0)), (curses.KEY_LEFT, ("h:o/", 0)),
                        (curses.KEY_END, ("h:o/", 4)), (21, ("", 0)), (curses.KEY_UP, ("", 0))):
            t = tui.edit_text(*t, k)
            self.assertEqual(t, want)
        # A character that isn't ASCII comes as its UTF-8 bytes.
        rest = iter("é".encode()[1:])
        self.assertEqual(tui.edit_text("/a:sign", 2, tui.read_char("é".encode()[0], lambda: next(rest))), ("/aé:sign", 3))
        self.assertEqual(tui.read_char(ord("x"), None), ord("x"))
        # A long entry scrolls sideways: the cursor stays in view.
        p = dict(tui.scope_prompt(st, s), text="gh:" + "x" * 100, pos=103)
        lines, (row, col) = tui.prompt_lines(p, 40)
        self.assertLess(col, 40)
        self.assertLessEqual(len(lines[row][0]), 40)
        # With the extensions loaded, as the TUI has them (their own process: they register once).
        code = textwrap.dedent(f"""\
            import sys
            sys.path.insert(0, {str(HERE / "broker")!r})
            import core
            core.load_extensions()
            import tui
            st = {{"sessions": [{s!r}]}}
            assert tui.scope_prompt(st, {entry!r}, True)["text"] == "gh:o/r:read"
            assert "gh, gh-owner" in tui.scope_hint("", {{}}), tui.scope_hint("", {{}})
            for text, lv in (("gh:o/r", "triage"), ("gh:o/r:maintain", "maintain"), ("gh:@public:write", "read"),
                             ("gh:o/r:wri", "triage")):
                assert f"[{{lv}}]" in tui.scope_hint(text, {{"gh": "triage"}}), tui.scope_hint(text, {{"gh": "triage"}})
            assert "no levels" in tui.scope_hint("ssh:nas", {{}})
            # An extension's parse that fails on a half-written value doesn't end the TUI.
            core.scope_kind("num", parse=int, levels=[("read", "", [])], default="read")
            assert "[read]" in tui.scope_hint("num:x", {{}})
            # A new value takes the old one's place; one that's there already keeps its own.
            sess = core.Session({{"scope": {{"gh": ["a/a", "b/b", "c/c"]}}, "levels": {{"gh": {{"b/b": "maintain"}}}}}})
            sess.put_entry("gh", "d/d", "read", ("gh", "b/b"))
            assert sess.scope["gh"] == ["a/a", "d/d", "c/c"] and sess.levels["gh"] == {{"d/d": "read"}}
            sess.put_entry("gh", "c/c", "triage", ("gh", "a/a"))
            assert sess.scope["gh"] == ["d/d", "c/c"] and sess.levels["gh"]["c/c"] == "triage"
            sess.put_entry("gh", "c/c", "read", ("gh", "c/c"))
            assert sess.scope["gh"] == ["d/d", "c/c"] and sess.levels["gh"]["c/c"] == "read"
            sess.put_entry("ssh", "nas", None, ("gh", "d/d"))
            assert sess.scope == {{"gh": ["c/c"], "ssh": ["nas"]}}
            # Lowering or replacing an entry ends what earlier requests left open: a one-off
            # approval's window, and a fetch's later rounds.
            sess = core.Session({{"id": "s", "scope": {{"gh": ["o/r", "o/x"]}}, "levels": {{"gh": {{"o/r": "triage", "o/x": "read"}}}}}})
            for v in ("o/r", "o/x"):
                sess.temp[("gh", v)] = (core.now() + 120, "write")
            sess.put_entry("gh", "o/r", "read")
            assert sess.level_of(("gh", "o/r")) == "read" and sess.level_of(("gh", "o/x")) == "write"
            fetch = core.Request("github", "git fetch github.com/o/x")
            core.EVENTS.append({{"session": "s", "request": fetch.display, "ts": core.now(), "decision": "allowed",
                                "targets": [["gh", "o/x"]]}})
            sess.put_entry("gh", "o/r", "write")
            assert core.recently_allowed(sess, fetch)
            sess.put_entry("gh", "o/y", "read", ("gh", "o/x"))
            assert not core.recently_allowed(sess, fetch) and sess.level_of(("gh", "o/x")) is None
            """)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env=dict(os.environ, **self.layout_env))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_tui_filters_sessions(self):
        """The sessions view's filter: every word in the name, or in the identity of one without a name."""
        tui = self.tui()
        s = lambda i, name, identity="me": {"id": i, "name": name, "identity": identity, "project": "/src/widget",
                                            "scope": {}, "grants": {"actions": [], "unscoped": []}}
        st = {"sessions": [s("s1", "[apod] PM"), s("s2", "apod notifications"), s("s3", "", "work")]}

        def found(query, typing=False, width=100):
            (head, rows), = tui.tui_sections("sessions", st, width=width, query=query, typing=typing)
            return head, [r[0][1] for r in rows if r[0]]
        self.assertEqual(found(""), (None, ["s1", "s2", "s3"]))
        self.assertEqual(found("", True), ("Filter: _ · 3 of 3 sessions", ["s1", "s2", "s3"]))
        self.assertEqual(found("apod"), ("Filter: apod · 2 of 3 sessions · Esc shows all", ["s1", "s2"]))
        self.assertEqual(found("pm APOD")[1], ["s1"])
        self.assertEqual(found("work")[1], ["s3"])
        self.assertEqual(found("me")[1], [])  # a named one's identity isn't its name
        self.assertEqual(found("widget", True), ("Filter: widget_ · 0 of 3 sessions", []))
        self.assertIn("…" + "x" * 7 + "_", found("x" * 50, True, 40)[0])

    def test_tui_changes_scope(self):
        """In the TUI's sessions view, a adds an entry to the selected session and e changes one."""
        import fcntl
        import pty
        import select
        import struct
        import termios
        sess = self.register("dev", ["gh:acme/widget"])
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
        ui = subprocess.Popen([sys.executable, BROKER, "ui"], stdin=slave, stdout=slave, stderr=slave,
                              env=dict(self.env, TERM="xterm-256color", APOD_BROKER_NOTIFY="none"), start_new_session=True)
        os.close(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(ui.wait, 5)
        self.addCleanup(ui.terminate)

        def send_until(keys, text, timeout=5):
            out, end = b"", time.time() + timeout
            os.write(master, keys)
            while time.time() < end and text not in out:
                if select.select([master], [], [], 0.1)[0]:
                    out += os.read(master, 65536)
            self.assertIn(text, out)
        send_until(b"2", b"Add scope")
        # The last session is this one (the newest).
        send_until(b"G", b"\x1b")
        send_until(b"a", b"Add to the scope of")
        send_until(b"gh:other/secret:wrte\r", b"gh has no level wrte")  # what's written stays, to correct
        send_until(b"\x17read\rxxx", b"is in the scope of")  # the rest of a paste isn't keys for the list
        self.assertEqual(self.levels(sess).get("gh:other/secret"), "read")
        send_until(b"e", b"Change gh:other/secret in")  # the new entry is selected
        send_until(b"\x17triage\r", b"triage is in the scope of")
        self.assertEqual(self.levels(sess)["gh:other/secret"], "triage")
        send_until(b"e", b"Change gh:other/secret in")
        send_until(b"q\x1bx", b"Quit")  # q is text here; Esc (or Alt+x) cancels, and changes nothing
        self.assertEqual(self.levels(sess)["gh:other/secret"], "triage")
        os.write(master, b"q")
        self.assertEqual(ui.wait(timeout=5), 0)

    def test_tui_with_only_the_bell_leaves_notify_send_on(self):
        """A TUI that only rings the bell (APOD_BROKER_NOTIFY=bell, or a terminal apod doesn't know)
        shows no desktop notification, so the broker still sends its own."""
        import pty
        master, slave = pty.openpty()
        ui = subprocess.Popen([sys.executable, BROKER, "ui"], stdin=slave, stdout=slave, stderr=slave,
                              env=dict(self.env, TERM="xterm-256color", APOD_BROKER_NOTIFY="bell"), start_new_session=True)
        os.close(slave)
        try:
            time.sleep(1.5)  # it has polled
            p = subprocess.Popen([sys.executable, SHIM, "release", "delete", "v6", "--yes"], cwd=self.work,
                                 env=dict(self.env, APOD_BROKER_SOCK=str(Path(self.sess["dir"]) / "broker.sock")),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertTrue(self.desktop_notified("release delete v6"))
            eid = next(l.split()[0] for l in self.admin("pending").stdout.splitlines() if "release delete v6" in l)
            self.admin("deny", eid)
            p.communicate(timeout=10)
        finally:
            ui.terminate()
            ui.wait(timeout=5)
            os.close(master)


# An extension whose requests are the test's: their text, whether the scope allows them (the action),
# a privileged target's details, and how they went.
ASKER_EXT = textwrap.dedent('''
    import json
    from core import Request, check, outcome, provider, read_body

    def handle(h, sess, method):
        b = json.loads(read_body(h))
        req = Request("asker", b["request"])
        req.actions = ["asker:" + b["action"]]
        ok, ev = check(sess, req, extra={"elevate": b["elevate"]} if b["elevate"] else None)
        if ok:
            outcome(sess, ev, b["up"])
        return h.send_json({"decision": ev["decision"]})

    class Asker:
        name = "asker"
        routes = [("POST", "/ask", handle)]
        needs_target = False

        def configure(self, sess, cfg, reg, out):
            return True

    provider(Asker())
''')


class Screen:
    """What a terminal shows of the bytes it gets: as much of xterm as curses uses."""
    TOKEN = re.compile(r"\x1b\[([0-?]*)[ -/]*([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[ -/][0-~]|\x1b[0-Z\\^-~]|[^\x1b]")

    def __init__(self, cols, rows):
        self.cols, self.rows = cols, rows
        self.cells = [self.blank() for _ in range(rows)]
        self.x = self.y = self.top = 0
        self.bottom, self.reverse, self.left, self.last = rows - 1, False, "", " "

    def blank(self):
        return [(" ", False)] * self.cols

    def feed(self, text):
        text, i = self.left + text, 0
        while m := self.TOKEN.match(text, i):
            i = m.end()
            if m[2]:
                self.csi(m[2], [int(n or 0) for n in m[1].split(";")] if re.fullmatch("[0-9;]*", m[1]) else None)
            elif m[0] == "\r":
                self.x = 0
            elif m[0] == "\b":
                self.x = max(0, min(self.x, self.cols - 1) - 1)
            elif m[0] in ("\n", "\x1bD"):
                self.down()
            elif m[0] == "\x1bM":
                if self.y == self.top:
                    self.scroll(self.top, -1)
                else:
                    self.y -= 1
            elif m[0] >= " ":
                self.put(m[0])
        self.left = text[i:]

    def put(self, c):
        if self.x == self.cols:
            self.x = 0
            self.down()
        self.cells[self.y][self.x] = (c, self.reverse)
        self.x, self.last = self.x + 1, c

    def down(self):
        if self.y == self.bottom:
            self.scroll(self.top, 1)
        else:
            self.y += 1

    def scroll(self, at, n):
        """Take N lines out at AT and add as many at the region's end, or the other way (N < 0)."""
        for _ in range(abs(n)):
            self.cells.insert(self.bottom if n > 0 else at, self.cells.pop(at if n > 0 else self.bottom) and self.blank())

    def csi(self, c, a):
        if a is None:  # a private mode: none changes what the tests look at
            return
        n, line = a[0] or 1, self.cells[self.y]
        x = self.x = min(self.x, self.cols - 1)
        if c == "H":
            self.y, self.x = min(n, self.rows) - 1, min((a + [1])[1] or 1, self.cols) - 1
        elif c in "AB":
            self.y = max(0, min(self.rows - 1, self.y + (n if c == "B" else -n)))
        elif c in "CD":
            self.x = max(0, min(self.cols - 1, x + (n if c == "C" else -n)))
        elif c == "G":
            self.x = n - 1
        elif c == "d":
            self.y = n - 1
        elif c == "J":
            line[x:] = self.blank()[x:]
            self.cells[self.y + 1:] = [self.blank() for _ in self.cells[self.y + 1:]]
        elif c == "K":
            line[:] = line[:x] + self.blank()[x:] if a[0] == 0 else self.blank()[:x + 1] + line[x + 1:]
        elif c == "X":
            line[x:x + n] = self.blank()[x:x + n]
        elif c == "P":
            line[:] = (line[:x] + line[x + n:] + self.blank())[:self.cols]
        elif c == "@":
            line[:] = (line[:x] + self.blank()[:n] + line[x:])[:self.cols]
        elif c in "LM":
            self.scroll(self.y, n if c == "M" else -n)
        elif c in "ST":
            self.scroll(self.top, n if c == "S" else -n)
        elif c == "b":
            for _ in range(n):
                self.put(self.last)
        elif c == "r":
            self.top, self.bottom, self.x, self.y = n - 1, ((a + [0])[1] or self.rows) - 1, 0, 0
        elif c == "m":
            for v in a:
                self.reverse = v == 7 or (self.reverse and v not in (0, 27))

    def lines(self):
        return ["".join(c for c, _ in line).rstrip() for line in self.cells]


class UI:
    """apod broker ui on a terminal of COLS by ROWS, used as you would: its screen, keys and clicks."""

    def __init__(self, env, cols, rows):
        import codecs
        import fcntl
        import pty
        import termios
        self.fd, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.p = subprocess.Popen([sys.executable, BROKER, "ui"], stdin=slave, stdout=slave, stderr=slave,
                                  env=dict(env, TERM="xterm-256color"), start_new_session=True)
        os.close(slave)
        self.screen, self.raw, self.decode = Screen(cols, rows), "", codecs.getincrementaldecoder("utf-8")().decode

    def resize(self, cols, rows):
        import fcntl
        import signal
        import termios
        self.read()
        self.screen = Screen(cols, rows)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.p.send_signal(signal.SIGWINCH)  # it has no controlling terminal to get it from

    def read(self, seconds=0.0):
        """Take in what it draws, for SECONDS, and to the end of it: a redraw arrives in pieces."""
        import select
        end = time.monotonic() + seconds
        while select.select([self.fd], [], [], max(0.05, end - time.monotonic()))[0]:
            try:
                text = self.decode(os.read(self.fd, 65536))
            except OSError:  # it quit
                break
            self.raw += text
            self.screen.feed(text)

    def until(self, what, timeout=8):
        """Wait for WHAT: a text on the screen, or a check that's true (something else than None or False)."""
        check = (lambda: self.line(what) is not None) if isinstance(what, str) else what
        end = time.monotonic() + timeout
        self.read()  # what it drew since: not a match on an old screen
        while not (v := check()):
            if time.monotonic() > end:
                raise AssertionError(f"no {what if isinstance(what, str) else 'such screen'} on:\n" + str(self))
            self.read(0.05)
        return v

    def __str__(self):
        return "\n".join(f"|{line.ljust(self.screen.cols)}|" for line in self.screen.lines())

    def line(self, text):
        """The first line with TEXT, or None."""
        return next((line for line in self.screen.lines() if text in line), None)

    def selected(self):
        """The selected row: the one in reverse all the way, below the title."""
        return next((line for line, cells in zip(self.screen.lines()[2:], self.screen.cells[2:])
                     if all(r for _, r in cells[1:-1])), "")

    def type(self, *parts, gap=0.2):
        """Send PARTS, GAP seconds apart."""
        for i, part in enumerate(parts):
            if i:
                self.read(gap)
            os.write(self.fd, part.encode())

    def click(self, text):
        y, line = next((y, line) for y, line in enumerate(self.screen.lines()) if text in line)
        x = line.index(text)
        self.type(f"\x1b[<0;{x + 1};{y + 1}M\x1b[<0;{x + 1};{y + 1}m")

    def status(self):
        """Its last OSC 7501 report: (state, kind, message)."""
        seqs = re.findall(r"\x1b\]7501;([^\x1b]*)\x1b\\", self.raw)
        f = dict(x.split("=", 1) for x in seqs[-1].split(":")) if seqs else {}
        return f.get("state"), f.get("kind"), base64.b64decode(f.get("msg", "")).decode()

    def close(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait()
        os.close(self.fd)


class TuiTest(unittest.TestCase):
    """apod broker ui on a terminal, with requests of a test extension's (ASKER_EXT)."""
    REFUSED = {"by": "GitHub", "pod_can_fix": False, "cause": "the token lacks a scope", "fix": "gh auth refresh"}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apod-ui-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for d in ("home", "proj/.git", "bin", "config/extensions"):
            (self.tmp / d).mkdir(parents=True)
        (self.tmp / "run").mkdir(mode=0o700)
        (self.tmp / "config/extensions/asker.py").write_text(ASKER_EXT)
        (self.tmp / "bin/notify-send").write_text(f"#!/bin/sh\nprintf '%s|' \"$@\" >> {self.tmp}/notified\n")
        (self.tmp / "bin/notify-send").chmod(0o755)
        self.env = host_env(
            HOME=str(self.tmp / "home"), APOD_BROKER_ASK_TIMEOUT="60", APOD_CONFIG_DIR=str(self.tmp / "config"),
            APOD_DATA_DIR=str(self.tmp / "data"), APOD_STATE_DIR=str(self.tmp / "state"),
            XDG_RUNTIME_DIR=str(self.tmp / "run"), PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}")
        self.broker = subprocess.Popen([sys.executable, BROKER, "serve"], env=self.env,
                                       stderr=open(self.tmp / "broker.log", "w"))
        self.addCleanup(self.broker.wait)
        self.addCleanup(self.broker.kill)
        for _ in range(100):
            if self.admin("pending").returncode == 0:
                break
            time.sleep(0.05)
        (self.tmp / "p.toml").write_text('allow = ["asker:read"]\n[git]\nname = "A"\nemail = "a@example.com"\n')
        r = self.admin("register", "--identity", "test", "--identity-file", str(self.tmp / "p.toml"),
                       "--project", str(self.tmp / "proj"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.sock = str(Path(json.loads(r.stdout)["dir"]) / "broker.sock")

    def admin(self, *args):
        return subprocess.run([sys.executable, BROKER, *args], env=self.env, capture_output=True, text=True)

    def ui(self, cols=100, rows=30, app=False, **env):
        """The UI; APP: in a terminal that shows its status (OSC 7501)."""
        ui = UI(dict(self.env, APOD_BROKER_NOTIFY="none", **({"HC_TERMINAL_ID": "t8w"} if app else {}), **env), cols, rows)
        self.addCleanup(ui.close)
        ui.until("Requests")
        return ui

    def ask(self, request, action="ask", elevate=None, up=None):
        """A request from the pod: a function that waits for how it was decided. One that waits for you: once
        it does."""
        got = []

        def post():
            try:
                got.append(unix_post(self.sock, "/ask", {"request": request, "action": action, "elevate": elevate,
                                                         "up": up})[1]["decision"])
            except (OSError, ValueError, KeyError):  # the test ended
                pass
        t = threading.Thread(target=post, daemon=True)
        t.start()
        end = time.monotonic() + 5
        while not got and request not in self.admin("pending").stdout and time.monotonic() < end:
            time.sleep(0.02)

        def decision(timeout=5):
            t.join(timeout)
            return got[0] if got else None
        return decision

    def test_a_refused_request_leaves_the_selection(self):
        """A request that GitHub refused never takes the selection from one that waits, whichever came
        first: a and d stay on what's selected."""
        for first in ("waits", "refused"):
            with self.subTest(first=first):
                ui = self.ui()
                if first == "refused":
                    self.ask(f"git push {first}", "read", up=self.REFUSED)
                    ui.until(lambda: "git push" in ui.selected())
                merge = self.ask(f"gh pr merge {first}")
                ui.until(lambda: "gh pr merge" in ui.selected())
                self.ask(f"gh pr edit {first}", "read", up=dict(self.REFUSED, cause=f"another, {first}"))
                ui.until("Needs you (")
                ui.until(f"gh pr edit {first}")
                self.assertIn("gh pr merge", ui.selected())
                ui.type("a")
                self.assertEqual(merge(), "approved (once)")
                ui.type("q")
        # Opened with one of each there: on the one that waits.
        merge = self.ask("gh pr merge 41")
        ui = self.ui()
        ui.until("Needs you (")
        self.assertIn("gh pr merge 41", ui.selected())

    def test_the_status_names_what_a_decision_acts_on(self):
        """The terminal's status: the request that a and d decide, not the newest."""
        ui = self.ui(app=True)
        one = self.ask("gh pr merge 1")
        ui.until(lambda: ui.status()[2] == "test asks: gh pr merge 1")
        self.ask("gh pr merge 2")
        ui.until("gh pr merge 2")
        self.assertEqual(ui.status(), ("blocked", "permission", "test asks: gh pr merge 1 (+1 more)"))
        ui.type("a")
        self.assertEqual(one(), "approved (once)")
        ui.until(lambda: ui.status() == ("blocked", "permission", "test asks: gh pr merge 2"))
        # In another view too: the one that's selected when you come back.
        ui.type("2")
        self.ask("gh pr merge 3")
        ui.until("2 waiting")
        ui.until(lambda: "(+1 more)" in ui.status()[2])
        self.assertIn("gh pr merge 2", ui.status()[2])

    def test_a_refused_request_still_reaches_you(self):
        """There's nothing to allow, so its status is an error, once nothing waits for an answer; and the
        broker still sends its desktop notification."""
        ui = self.ui(app=True)
        ui.until(lambda: ui.status()[0] == "clear")
        self.ask("git push", "read", up=self.REFUSED)
        refused = ("error", None, "test is blocked by GitHub: the token lacks a scope")
        ui.until(lambda: ui.status() == refused)
        self.assertIn("test is blocked by GitHub|the token lacks a scope\nfix: gh auth refresh", (self.tmp / "notified").read_text())
        merge = self.ask("gh pr merge 1")
        ui.until(lambda: ui.status() == ("blocked", "permission", "test asks: gh pr merge 1"))
        ui.type("d")
        self.assertEqual(merge(), "denied by you")
        ui.until(lambda: ui.status() == refused)
        ui.click("BLOCKED by GitHub")
        ui.until("x Dismiss")
        ui.type("x")
        ui.until(lambda: ui.status()[0] == "clear")

    def test_the_selection_moves_on_unless_you_moved_it(self):
        """The selected request decided elsewhere (or timed out): on to the next one that waits. Not from a
        decided one you went to, until a new one waits; a refused one doesn't count."""
        ui = self.ui()
        self.ask("gh pr merge 1")
        ui.until(lambda: "gh pr merge 1" in ui.selected())
        self.ask("gh pr merge 2")
        ui.until("gh pr merge 2")
        self.assertIn("gh pr merge 1", ui.selected())
        self.admin("deny", self.admin("pending").stdout.split()[0])
        ui.until(lambda: "gh pr merge 2" in ui.selected())
        ui.type("G")
        ui.until(lambda: "denied by you" in ui.selected())
        self.ask("git push", "read", up=self.REFUSED)
        ui.until("Needs you (1)")
        ui.read(1.5)  # a poll or two
        self.assertIn("denied by you", ui.selected())
        self.ask("gh pr merge 3")
        ui.until(lambda: "gh pr merge 3" in ui.selected())

    LEFT, RIGHT, DOWN = "\x1bOD", "\x1bOC", "\x1bOB"
    RUN = {"kind": "run", "host": "nas", "target": "nas", "user": "root", "timeout": 60, "seconds": 20, "max": 60,
           "command": "systemctl restart nginx", "why": "it hangs"}

    def settled(self, ui, request):
        """REQUEST is selected, and has been for as long as Enter and Esc need."""
        ui.until(lambda: request in ui.selected())
        ui.read(0.6)

    def test_filter_the_sessions(self):
        """/ filters the sessions by name as you type: that's text, not keys for the list, but for those that
        move in it. Enter keeps the filter, Esc shows all of them."""
        for name in ("work", "woods"):
            r = self.admin("register", "--identity", name, "--identity-file", str(self.tmp / "p.toml"),
                           "--project", str(self.tmp / "proj"))
            self.assertEqual(r.returncode, 0, r.stderr)
        ui = self.ui()
        ui.type("2")
        ui.until("work  ·")
        self.assertIn("test  ·", ui.selected())
        ui.type("/")
        ui.until("Filter: _ · 3 of 3 sessions")
        ui.type("qx1h(h)")
        ui.until("No session has a name like that")
        ui.click("(h)")  # not the requests view's heading: it changes nothing
        ui.type("\x15wo")
        ui.until("Filter: wo_ · 2 of 3 sessions")
        ui.until(lambda: "work  ·" in ui.selected())
        ui.type(self.DOWN)
        ui.until(lambda: "woods  ·" in ui.selected())
        ui.type("r\rxxx")  # the rest of a paste isn't keys for the list
        ui.until("Filter: wor · 1 of 3 sessions · Esc shows all")
        self.assertIn("work  ·", ui.selected())
        ui.type("/")
        ui.until("Filter: wor_")
        ui.type("\t")  # another view, and back: it's still there
        ui.until("Nothing approved")
        ui.type("2")
        ui.until("Filter: wor · 1 of 3")
        ui.type("\x1b")
        ui.until("test  ·")
        self.assertNotIn("Filter: ", str(ui))
        ui.type("/zz\x1b")  # Esc while typing, too
        ui.until("test  ·")
        ui.until(lambda: "Filter: " not in str(ui))
        ui.type("/wo")
        ui.until("Filter: wo_")
        ui.type("\x15wo\r")  # at once, and the filter as it was: Enter still counts
        ui.until("Filter: wo · 2 of 3 sessions · Esc shows all")
        ui.type("/")
        ui.until("Filter: wo_")
        ui.type("\x15\x7f\x1b")  # and so does Esc
        ui.until(lambda: "Filter: " not in str(ui))
        ui.type("/")
        ui.until("Filter: _")
        ui.type("te\tq")  # the rest of a paste with a tab isn't keys for the other view
        ui.until("Nothing approved")
        ui.read(1.2)
        self.assertIsNone(ui.p.poll())
        ui.type("q")
        self.assertEqual(ui.p.wait(5), 0)

    def test_text_that_cannot_be_drawn(self):
        """A request's text is the pod's: a NUL or half a character in it doesn't end the UI."""
        ui = self.ui()
        self.ask("gh pr merge 7 a\0b\ud800c\x1b[2J")
        ui.until("gh pr merge 7 a b c [2J")
        self.assertIsNone(ui.p.poll())

    def test_enter_and_esc_answer(self):
        """Enter presses the highlighted button, which Left and Right move; Esc denies."""
        ui = self.ui()
        one = self.ask("gh pr merge 1", "one")
        self.settled(ui, "gh pr merge 1")
        ui.until("[a Allow once]")
        ui.type("\r")
        self.assertEqual(one(), "approved (once)")
        ui.until("allowed once: gh pr merge 1")
        two = self.ask("gh pr merge 2", "two")
        self.settled(ui, "gh pr merge 2")
        ui.type(self.LEFT, self.RIGHT, self.RIGHT, self.LEFT)  # it stops at the first one
        ui.until("[s For session]")
        self.assertIn(" a Allow once ", str(ui))
        ui.type("\r")
        self.assertEqual(two(), "approved (session)")
        three = self.ask("gh pr merge 3", "three")
        self.settled(ui, "gh pr merge 3")
        ui.until("[a Allow once]")  # another request: the highlight is back where it starts
        ui.type("\x1b")
        self.assertEqual(three(), "denied by you")

    def test_enter_decides_the_marked_ones(self):
        ui = self.ui()
        asked = [self.ask(f"gh pr merge {n}") for n in (1, 2, 3)]
        ui.until("3 waiting")
        ui.type(" ", " ")
        ui.until("[a Allow 2 once]")
        ui.read(0.6)
        ui.type("\r")
        self.assertEqual([d(1) for d in asked], ["approved (once)", "approved (once)", None])

    def test_esc_with_nothing_waiting(self):
        """Esc and Enter do nothing, and don't quit: q does."""
        ui = self.ui()
        self.ask("gh pr list", "read")
        self.ask("git push", "read", up=self.REFUSED)
        for keys in ("1", "2", "3"):
            ui.type(keys + "\r", "\x1b")
            ui.read(0.8)
            ui.until("q quits")
            self.assertIsNone(ui.p.poll())
        ui.type("q")
        self.assertEqual(ui.p.wait(5), 0)

    def test_a_key_for_one_request_doesnt_answer_another(self):
        """Enter and Esc count half a second after what they decide has changed: by a new request, by a
        decision that moves on, by you."""
        ui = self.ui()
        for key in ("\r", "\x1b"):
            with self.subTest(key=key):
                one = self.ask("gh pr merge 1")
                ui.until(lambda: "gh pr merge 1" in ui.selected())
                ui.type(key)
                self.assertIsNone(one(1.2))
                ui.until("not decided")
                two = self.ask("gh pr merge 2")
                ui.until("2 waiting")
                ui.type(self.DOWN + key)
                self.settled(ui, "gh pr merge 2")
                self.assertIsNone(two(0.6))
                ui.type(key)
                self.assertRegex(two(), "approved|denied")
                self.settled(ui, "gh pr merge 1")
                two = self.ask("gh pr merge 2")
                ui.until("2 waiting")
                ui.type("a" + key)  # a moves on to the second one
                self.assertEqual(one(), "approved (once)")
                self.assertIsNone(two(1.2))
                self.admin("deny", self.admin("pending").stdout.split()[0])
                two()

    def test_an_arrow_key_isnt_esc(self):
        """A key's sequence that arrives in pieces, as over a slow connection, one that curses doesn't know,
        Alt+a key: none denies, and the rest of it isn't read as keys."""
        ui = self.ui()
        one, two = self.ask("gh pr merge 1"), self.ask("gh pr merge 2")
        self.settled(ui, "gh pr merge 1")
        ui.until("gh pr merge 2")
        ui.type("\x1b", "O", "B", gap=0.3)
        self.settled(ui, "gh pr merge 2")
        for keys in (["\x1b[A"], ["\x1b[1;3A"], ["\x1bd"], ["\x1ba"], ["\x1b", "[", "D"], ["\x1b\x1b[A"]):
            ui.type(*keys)
            ui.read(0.8)
            self.assertIn("gh pr merge 2", ui.selected(), keys)
            self.assertEqual((one(0), two(0)), (None, None), keys)
        ui.type("\x1b", "\x1b")  # Esc twice is Esc
        self.assertEqual(two(), "denied by you")
        self.assertIsNone(one(0.5))

    def test_a_privileged_request_starts_at_deny(self):
        ui = self.ui()
        one = self.ask("run on nas", elevate=self.RUN)
        self.settled(ui, "run on nas")
        ui.until("[d Deny]")
        ui.type("\r")
        self.assertEqual(one(), "denied by you")
        two = self.ask("run on nas again", elevate=self.RUN)
        self.settled(ui, "run on nas again")
        ui.type(self.LEFT, self.LEFT)
        ui.until("[a This command only]")
        ui.type("\r")
        self.assertEqual(two(), "approved (once)")

    def test_enter_doesnt_allow_what_doesnt_fit(self):
        """A privileged request that doesn't show whole can be denied, not allowed."""
        ui = self.ui(rows=14)
        one = self.ask("run on nas", elevate=dict(self.RUN, command="echo " + "all of it has to show " * 40))
        self.settled(ui, "run on nas")
        for keys in ([self.LEFT, self.LEFT, "\r"], [self.RIGHT, "\r"]):  # this command only; any command, for a time
            ui.type(*keys)
            ui.until("it doesn't fit")
            self.assertIsNone(one(0.3))
        self.assertIsNone(ui.line("Enter approves"))
        ui.type("\x1b")
        self.assertEqual(one(), "denied by you")
        # Too narrow for its lines, however high.
        two = self.ask("run on nas", elevate=self.RUN)
        ui = self.ui(20, 60)
        ui.until("[d Deny]")
        ui.type(self.LEFT + self.LEFT + "a")
        ui.until("it doesn't fit")
        self.assertIsNone(two(0.3))

    def test_the_time_prompt(self):
        """Enter approves the time, Esc goes back; what's typed there never reaches another request."""
        ui = self.ui()
        one = self.ask("run on nas", elevate=self.RUN)
        self.settled(ui, "run on nas")
        ui.type("w")
        ui.until("Enter Approve")
        ui.type("\x1b")
        ui.until("[d Deny]")
        self.assertIsNone(one(0.3))
        ui.type("w", "\x7f\x7f\x7f45s")
        ui.until("45s_")
        ui.click("Enter Approve")
        self.assertRegex(one(), r"approved \(window\)")
        # The request goes while you type: the rest of it, s and Enter, isn't for the next one.
        two, plain = self.ask("run on nas again", elevate=self.RUN), self.ask("gh pr merge 1")
        ui.until(lambda: "run on nas again" in ui.selected())
        ui.until("gh pr merge 1")
        ui.type("w", "\x7f\x7f\x7f45")
        self.admin("deny", self.admin("pending").stdout.split()[0])
        self.assertEqual(two(), "denied by you")
        ui.until("no longer waiting")
        ui.type("s\r")
        self.settled(ui, "gh pr merge 1")
        self.assertIsNone(plain(0.5))

    def test_the_time_prompt_in_a_terminal_that_shrinks(self):
        """A request that showed whole when you pressed w can be allowed for a time, though its details
        don't fit anymore: a new split takes the room while you type."""
        ui = self.ui(48, 30)
        one = self.ask("run on nas", elevate=dict(self.RUN, command="echo " + "to show " * 12))
        self.settled(ui, "run on nas")
        ui.type("w")
        ui.until("any command for: 20s_")
        ui.resize(48, 16)
        ui.until("Enter Approve")
        self.assertLess(sum("to show" in line for line in ui.screen.lines()), 3, str(ui))  # its command is cut
        ui.type("\x7f\x7f\x7f45s")
        ui.until("45s_")
        ui.click("Enter Approve")
        self.assertRegex(one(), r"approved \(window\)")

    def test_a_short_history(self):
        """What the scope allowed is counted, not listed; while a request waits, the last three decisions
        show. h, or a click on the heading, shows all of them."""
        for n in range(5):
            self.ask(f"gh pr list {n}", "read")
        self.ask("gh pr checks", "read", up={"by": "gh", "detail": "exit 8"})
        for n in range(4):
            denied = self.ask(f"gh pr merge {n}")
            self.admin("deny", self.admin("pending").stdout.split()[0])
            denied()
        ui = self.ui()
        ui.until("Decisions · 5 allowed by scope hidden (h)")
        self.assertIsNone(ui.line("gh pr list"))
        self.assertIn("gh failed", ui.line("gh pr checks"))
        self.assertIn("gh pr merge 0", str(ui))
        self.ask("gh pr merge 9")
        ui.until("Decisions · 2 older, 5 by scope hidden (h)")
        self.assertEqual([n for n in range(4) if ui.line(f"gh pr merge {n}")], [1, 2, 3])
        ui.type("h")
        ui.until("Decisions · all shown (h)")
        self.assertIn("allowed", ui.line("gh pr list 0"))
        self.assertIn("gh pr merge 9", ui.selected())
        ui.click("all shown (h)")
        ui.until("Decisions · 2 older, 5 by scope hidden (h)")

    def test_a_narrow_terminal(self):
        """48 columns: the request's text and every button show, on several rows, and each button is where
        you click it."""
        self.ask("gh pr list", "read")
        self.ask("git push", "read", up=self.REFUSED)
        ui = self.ui(48, 34)
        one = self.ask("gh pr merge 41", "one")
        ui.until(lambda: "gh pr merge 41" in ui.selected())
        self.assertIn(" 1 waiting ", ui.screen.lines()[0])
        self.assertRegex(ui.line("BLOCKED"), r"^ +2 BLOCKED by GitHub git push$")
        buttons = ("[a Allow once]", "s For session", "p For identity test", "d Deny", "Space Mark", "* All", "y Copy",
                   "m Select text", "Tab Next view", "q Quit")
        for text in buttons:
            self.assertIsNotNone(ui.line(text), f"{text}\n{ui}")
        ui.click("p For identity test")
        self.assertEqual(one(), "approved (identity)")
        ui.until(lambda: re.match(r" +3 approved \(ide… gh pr merge 41", ui.selected()))
        two = self.ask("gh pr merge 42", "two")
        ui.until(lambda: "gh pr merge 42" in ui.selected())
        ui.click("d Deny")
        self.assertEqual(two(), "denied by you")
        ui.click("2 Sessions")
        ui.until("a Add scope")
        ui.click("Tab Next view")
        ui.until("asker:one")

    def test_a_wide_terminal(self):
        """100 columns: a row of buttons, and the request's row as wide as its columns."""
        ui = self.ui()
        self.ask("gh pr merge 41")
        self.assertRegex(ui.until(ui.selected), r"^ {6}1 +\d+s  test {21}gh pr merge 41$")
        self.assertEqual(ui.screen.lines()[-1], " [a Allow once]  s For session   p For identity test   d Deny   "
                                                "Space Mark   * All   q Quit")

    def test_short_terminals(self):
        """Whatever the size: the count of what waits, the selected request, and the buttons that decide it."""
        asked = [self.ask(f"gh pr merge {n}") for n in range(5)]
        for cols, rows, buttons in ((48, 24, "asp"), (48, 12, "asp"), (48, 8, "asp"), (48, 6, "as"), (30, 10, "as"),
                                    (100, 10, "asp"), (100, 6, "asp")):
            with self.subTest(cols=cols, rows=rows):
                ui = self.ui(cols, rows)
                ui.until("d Deny")
                self.assertIn(f" {len(asked)} waiting ", ui.screen.lines()[0])
                for key, label in zip("asp", ("Allow once", "For session", "For identity")):
                    self.assertEqual(ui.line(f"{key} {label}") is not None, key in buttons, ui)
                self.assertIn("gh pr merge", ui.selected())
                self.assertIn("2 Sessions", str(ui))
                ui.click("d Deny")
                self.assertEqual(asked.pop(0)(), "denied by you")
                ui.type("q")
                asked.append(self.ask("gh pr merge 9"))

    def test_a_privileged_request_in_a_narrow_terminal(self):
        """It shows whole, with the buttons that decide it, or it can't be allowed."""
        ui = self.ui(48, 24)
        self.ask("run on nas", elevate=dict(self.RUN, command="echo " + "to show " * 12))
        self.settled(ui, "run on nas")
        for text in ("a This command only", "w Any, for 20s…", "[d Deny]", "the agent says: it hangs", "waiting, "):
            self.assertIsNotNone(ui.line(text), f"{text}\n{ui}")
        ui.type("w")
        ui.until("any command for: 20s_ (at most 1m)")
        ui.click("Esc Go back")
        ui.until("[d Deny]")
        ui.type("m")
        ui.until("mouse off (select text): m turns it back on")
        time.sleep(6.5)  # a message would be gone
        self.assertIsNotNone(ui.line("m turns it back on"), str(ui))
        ui.type("m")
        ui.until("mouse on")
        long = self.ask("run on nas again", elevate=dict(self.RUN, command="echo " + "to show " * 90))
        ui.until("run on nas again")
        ui.type(self.DOWN)
        self.settled(ui, "run on nas again")
        ui.type(self.LEFT, self.LEFT, "\r")
        ui.until("it doesn't fit: make this terminal larger")
        self.assertIsNone(long(0.3))


class PackCommitsTest(unittest.TestCase):
    """gitwire.pack_commits: the commits in a push's thin pack, which tell a fast-forward from a force push."""

    def git(self, *a, input=None):
        env = host_env(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t",
                               "-c", "commit.gpgsign=false", *a], env=env, input=input, capture_output=True,
                              check=True).stdout

    @staticmethod
    def delta_bases(pack):
        """(kind, kind of its base) for each OFS_DELTA (6) in the pack."""
        i, kinds, out = 12, {}, []
        for _ in range(int.from_bytes(pack[8:12], "big")):
            start, c = i, pack[i]
            kind, i = (c >> 4) & 7, i + 1
            while c & 0x80:
                c, i = pack[i], i + 1
            if kind == 6:
                c, i = pack[i], i + 1
                off = c & 0x7f
                while c & 0x80:
                    c, i = pack[i], i + 1
                    off = ((off + 1) << 7) | (c & 0x7f)
                out.append((6, kinds[start - off]))
            elif kind == 7:
                i += 20
            d = zlib.decompressobj()
            d.decompress(pack[i:])
            i, kinds[start] = len(pack) - len(d.unused_data), kind
        return out

    def test_two_commits_on_one_file(self):
        # The newer copy of f is a delta (OFS_DELTA) on the older, itself a delta (REF_DELTA) on the copy the
        # server has: the pack is still read, and the push is a fast-forward.
        self.repo = Path(tempfile.mkdtemp(prefix="apod-pack-"))
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.git("init", "-q")
        f = self.repo / "f"
        f.write_text("".join(f"line {n} of a file long enough to be stored as a delta\n" for n in range(300)))
        self.git("add", "f")
        self.git("commit", "-q", "-m", "base")
        for n in (1, 2):
            with f.open("a") as fh:
                fh.write(f"more {n}\n")
            self.git("commit", "-q", "-am", f"c{n}")
        base, c1, c2 = self.git("rev-list", "-n", "3", "HEAD").decode().split()[::-1]
        pack = self.git("pack-objects", "--revs", "--stdout", "--thin", "--delta-base-offset", "-q",
                        input=f"{c2}\n^{base}\n".encode())
        self.assertIn((6, 7), self.delta_bases(pack), "git built no OFS_DELTA on a REF_DELTA: this tests nothing")
        commits = gitwire.pack_commits(pack)
        self.assertEqual(commits, {c2: [c1], c1: [base]})
        self.assertTrue(gitwire.fast_forward(base, c2, commits, lambda a, b: self.fail("asked the server")))

    def test_delta_chain_on_a_thin_base(self):
        # Deltas on deltas on an object only the server has: all skipped, the commit after them still read.
        def entry(kind, data, base=b""):
            n = len(data)
            h = [kind << 4 | n & 0x0f]
            n >>= 4
            while n:
                h[-1] |= 0x80
                h.append(n & 0x7f)
                n >>= 7
            return bytes(h) + base + zlib.compress(data)

        def ofs(off):
            out = [off & 0x7f]
            off >>= 7
            while off:
                off -= 1
                out.insert(0, 0x80 | off & 0x7f)
                off >>= 7
            return bytes(out)

        parent = "1" * 40
        commit = f"tree {'2' * 40}\nparent {parent}\nauthor t <t@t> 0 +0000\ncommitter t <t@t> 0 +0000\n\nx\n".encode()
        delta = b"\x05\x05\x05hello"
        objs, at, prev = [], 12, None
        for kind in (7, 6, 6, 1):  # REF_DELTA on an object not in the pack, two OFS_DELTAs, each on the one before
            base = bytes.fromhex("3" * 40) if kind == 7 else ofs(at - prev) if kind == 6 else b""
            objs.append(entry(kind, commit if kind == 1 else delta, base))
            prev, at = at, at + len(objs[-1])
        pack = b"PACK" + struct.pack(">II", 2, len(objs)) + b"".join(objs)
        oid = hashlib.sha1(b"commit %d\0" % len(commit) + commit).hexdigest()
        self.assertEqual(gitwire.pack_commits(pack), {oid: [parent]})


class PathsTest(unittest.TestCase):
    """broker/paths.py: where apod's files are, for each environment."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="apod-paths-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)

    def lay(self, **env):
        return paths.Layout(dict(env, HOME=str(self.home)))

    def test_folders(self):
        h = str(self.home)
        cases = [  # (environment, config, data, state)
            ({}, f"{h}/.config/apod", f"{h}/.local/share/apod", f"{h}/.local/state/apod"),
            ({"XDG_CONFIG_HOME": "/x/c", "XDG_DATA_HOME": "/x/d", "XDG_STATE_HOME": "/x/s"},
             "/x/c/apod", "/x/d/apod", "/x/s/apod"),
            ({"XDG_CONFIG_HOME": "rel/c", "XDG_DATA_HOME": "", "XDG_STATE_HOME": "rel"},  # only absolute ones count
             f"{h}/.config/apod", f"{h}/.local/share/apod", f"{h}/.local/state/apod"),
            ({"XDG_CONFIG_HOME": "/x/c", "APOD_CONFIG_DIR": "/a/c"}, "/a/c", f"{h}/.local/share/apod", f"{h}/.local/state/apod"),
            ({"XDG_DATA_HOME": "/x/d", "APOD_DATA_DIR": "/a/d"}, f"{h}/.config/apod", "/a/d", f"{h}/.local/state/apod"),
            ({"XDG_STATE_HOME": "/x/s", "APOD_STATE_DIR": "/a/s"}, f"{h}/.config/apod", f"{h}/.local/share/apod", "/a/s"),
        ]
        for env, config, data, state in cases:
            with self.subTest(env=env):
                p = self.lay(**env)
                self.assertEqual((str(p.config), str(p.data), str(p.state)), (config, data, state))
                self.assertEqual(p.config_file, Path(config) / "config.toml")
                self.assertEqual(p.roles, Path(config) / "roles.toml")
                self.assertEqual(p.extensions, Path(config) / "extensions")
                self.assertEqual(p.worklog, Path(data) / "worklog")
                self.assertEqual(p.history, Path(state) / "history.jsonl")
                self.assertEqual((p.broker, p.log, p.grants, p.sessions_state, p.selinux),
                                 (Path(state) / "broker", Path(state) / "broker/log.jsonl", Path(state) / "broker/grants.json",
                                  Path(state) / "broker/sessions", Path(state) / "selinux"))
                prof = p.identity("work", pid=42)
                self.assertEqual((prof["file"], prof["home"], prof["google_credentials"]),
                                 (Path(config) / "identities/work.toml", Path(data) / "identities/work/home",
                                  Path(config) / "identities/work.google-credentials.json"))
        with self.assertRaises(paths.PathError):
            self.lay(APOD_STATE_DIR="relative/state")

    def test_runtime_folder(self):
        uid = os.getuid()
        cases = [  # (environment, runtime folder)
            ({"XDG_RUNTIME_DIR": "/run/user/7"}, "/run/user/7/apod"),
            ({"XDG_RUNTIME_DIR": "/run/user/7", "APOD_RUNTIME_DIR": "/r/t"}, "/r/t"),
            ({"TMPDIR": "/var/tmp/x"}, f"/var/tmp/x/apod-{uid}"),       # no XDG_RUNTIME_DIR
            ({"XDG_RUNTIME_DIR": "rel", "TMPDIR": "/t"}, f"/t/apod-{uid}"),  # only an absolute one counts
            ({}, f"/tmp/apod-{uid}"),
        ]
        for env, rt in cases:
            with self.subTest(env=env):
                p = self.lay(**env)
                self.assertEqual(p.runtime, Path(rt))
                self.assertEqual((p.admin_sock, p.agent_sock, p.sessions_run),
                                 (Path(rt) / "admin.sock", Path(rt) / "agent.sock", Path(rt) / "sessions"))
                self.assertEqual(p.sessions_state, p.state / "broker/sessions")  # the state stays in state
                prof = p.identity("work", pid=42)
                self.assertEqual((prof["ssh_agent_sock"], prof["ssh_agent_mount"]),
                                 (Path(rt) / "ssh-work-42.sock", Path(rt) / "ssh-work-42.sock"))

    def test_identity_names(self):
        p = self.lay()
        for bad in ("", "-x", ".x", "a/b", "../x", "a b", "new", "broker", "history", "x.google-credentials"):
            with self.subTest(name=bad):
                self.assertIsNotNone(paths.name_error(bad))
                with self.assertRaises(paths.PathError):
                    p.identity(bad)
        for good in ("work", "a.b", "a_b-c", "x.google-credentialsx", "0"):
            self.assertIsNone(paths.name_error(good), good)
        (p.identities).mkdir(parents=True)
        for f in ("work.toml", "b.toml", "work.google-credentials.json", "notes.txt", "-bad.toml", "new.toml"):
            (p.identities / f).write_text("")
        (p.identities / "dir.toml").mkdir()
        (p.identities / "folder").mkdir()
        self.assertEqual(p.identity_names(), ["b", "work"])

    def test_extension_api_folders(self):
        # ROOT, for extensions written before the new layout, still holds BDIR (state, never config).
        code = "import api; print(api.ROOT, api.BDIR, api.CONFIG_DIR)"
        for env, want in (({"APOD_CONFIG_DIR": "/n/c", "APOD_STATE_DIR": "/n/s"}, ["/n/s", "/n/s/broker", "/n/c"]),):
            r = subprocess.run([sys.executable, "-c", code], cwd=HERE / "broker", capture_output=True, text=True,
                               env=host_env(HOME="/nonexistent", **env))
            self.assertEqual(r.stdout.split(), want, r.stderr)

    def test_paths_command(self):
        env = dict(os.environ, HOME=str(self.home), APOD_CONFIG_DIR=str(self.home / "c"))
        for k in ("APOD_DATA_DIR", "APOD_STATE_DIR"):
            env.pop(k, None)
        r = subprocess.run([sys.executable, BROKER, "paths", "--json", "--identity", "work"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual((out["config"], out["identity"]["file"], out["identity"]["exists"]),
                         (str(self.home / "c"), str(self.home / "c/identities/work.toml"), False))
        r = subprocess.run([sys.executable, BROKER, "paths", "--check-name", "history"], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("is an apod command, not an identity name", r.stderr)
        r = subprocess.run([sys.executable, BROKER, "paths", "--json", "--identity", "../x"], env=env, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (2, ""))
        r = subprocess.run([sys.executable, BROKER, "paths"], env=env, capture_output=True, text=True)
        self.assertIn(f"config   {self.home}/c", r.stdout)


def unix_get(sock, path):
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(str(sock))
        s.sendall(f"GET {path} HTTP/1.0\r\n\r\n".encode())
        data = b"".join(iter(lambda: s.recv(65536), b""))
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body or b"{}")


class RuntimeTest(unittest.TestCase):
    """The broker's sockets are in the runtime folder (sockets only, mode 0700, gone at logout);
    what it keeps is in the state folder, so a session outlives a broker restart."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apod-rt-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "home").mkdir()
        (self.tmp / "proj/.git").mkdir(parents=True)
        # config, data and state deep enough that a socket there would be too long a path
        self.deep = self.tmp / ("deep-" + "x" * 100)

    def env(self, **layout):
        return host_env(HOME=str(self.tmp / "home"), APOD_BROKER_ASK_TIMEOUT="2", **layout)

    def new_layout(self):
        run = self.tmp / "run"
        run.mkdir(mode=0o700)
        return self.env(APOD_CONFIG_DIR=str(self.deep / "config"), APOD_DATA_DIR=str(self.deep / "data"),
                        APOD_STATE_DIR=str(self.deep / "state"), XDG_RUNTIME_DIR=str(run))

    def broker(self, env, *args, expect=0):
        r = subprocess.run([sys.executable, BROKER, *args], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, expect, r.stderr)
        return r

    def register(self, env, name="p"):
        """Start the broker (stopped at the end) and register a pod of identity NAME."""
        self.addCleanup(subprocess.run, [sys.executable, BROKER, "stop"], env=env, capture_output=True)
        prof = paths.Layout(env).identity(name)
        f = Path(prof["file"])
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('[git]\nname = "A"\nemail = "a@example.com"\n')
        where = ["--identity-file", str(f)]
        r = self.broker(env, "register", "--identity", name, *where, "--project", str(self.tmp / "proj"))
        return json.loads(r.stdout)

    def test_sockets_are_in_the_runtime_folder(self):
        env = self.new_layout()
        P = paths.Layout(env)
        self.assertEqual(P.runtime, self.tmp / "run/apod")
        sess = self.register(env)
        self.assertEqual(stat.S_IMODE(P.runtime.stat().st_mode), 0o700)
        self.assertTrue(P.admin_sock.is_socket())
        self.assertEqual(sess["agent"], str(self.tmp / "run/apod/agent.sock"))
        self.assertEqual(sess["dir"], str(self.tmp / "run/apod/sessions" / sess["id"]))
        self.assertTrue((Path(sess["dir"]) / "broker.sock").is_socket())
        # What it keeps is in the state folder, and no socket is.
        self.assertTrue((P.sessions_state / f"{sess['id']}.json").is_file())
        self.assertTrue(P.daemon_log.is_file())
        self.assertEqual([f for f in P.state.rglob("*") if f.is_socket()], [])
        self.assertFalse(list(P.runtime.rglob("*.json")))

    def test_ask_timeout(self):
        """[broker] ask_timeout, under APOD_BROKER_ASK_TIMEOUT; read when the broker starts."""
        env = self.new_layout()
        P = paths.Layout(env)
        P.config.mkdir(parents=True)
        bare = {k: v for k, v in env.items() if k != "APOD_BROKER_ASK_TIMEOUT"}

        def started(e, toml):
            """The wait of a broker started with e and toml, as a launch hears it, and what the
            restart and the launch say on stderr."""
            P.config_file.write_text(toml)
            out = self.broker(e, "restart").stderr
            r = self.broker(e, "register", "--identity", "p", "--identity-file", P.identity("p")["file"],
                            "--project", str(self.tmp / "proj"))
            return json.loads(r.stdout)["ask_timeout"], out, r.stderr
        self.assertEqual(self.register(bare)["ask_timeout"], 90)
        self.assertEqual(started(bare, ""), (90, "", ""))
        self.assertEqual(started(bare, '[broker]\nask_timeout = "5m"\n'), (300, "", ""))
        self.assertEqual(started(env, '[broker]\nask_timeout = "5m"\n'), (2, "", ""))
        # A bad value: the broker starts, with the default, and says so then and at each launch.
        for e, toml, where in ((bare, '[broker]\nask_timeout = "soon"\n', f"{P.config_file}: [broker] ask_timeout is 'soon'"),
                               (dict(bare, APOD_BROKER_ASK_TIMEOUT="soon"), "", "$APOD_BROKER_ASK_TIMEOUT is 'soon'")):
            got, restart, launch = started(e, toml)
            self.assertEqual(got, 90)
            for said in (restart, launch, P.daemon_log.read_text()):
                self.assertIn(where, said)
            self.assertIn("apod broker restart", launch)
        # The first launch, which starts the broker, says it once.
        self.broker(bare, "stop")
        time.sleep(0.5)  # it answers, then exits
        P.config_file.write_text("[broker]\nask_timeout = -5\n")
        r = self.broker(bare, "register", "--identity", "p", "--identity-file", P.identity("p")["file"],
                        "--project", str(self.tmp / "proj"))
        self.assertEqual(r.stderr.count("ask_timeout is -5"), 1, r.stderr)

    def test_settings_tables_are_not_extensions(self):
        """config.toml's [broker]: kept from the extensions, ignored in an identity (which is told),
        and no extension's name."""
        env = self.new_layout()
        P = paths.Layout(env)
        (P.extensions).mkdir(parents=True)
        P.config_file.write_text("[broker]\nask_timeout = 5\nask_timout = 6\n[probe]\nx = 1\n")
        (P.extensions / "probe.py").write_text(
            "import json\nfrom api import Provider, provider\nimport core\n"
            "class P(Provider):\n    name = 'probe'\n    def configure(self, sess, cfg, reg, out):\n"
            "        out['context'].append('tables: ' + ' '.join(sorted(core.load_config(reg['identity_file']))))\n"
            "        return True\nprovider(P())\n")
        (P.extensions / "taken.py").write_text(
            "from api import Provider, provider\nclass P(Provider):\n    name = 'broker'\nprovider(P())\n")
        self.register(env)
        f = P.identity("p")["file"]
        f.write_text("[broker]\nask_timeout = 7\n")
        r = self.broker(env, "register", "--identity", "p", "--identity-file", str(f), "--project", str(self.tmp / "proj"))
        out = json.loads(r.stdout)
        self.assertEqual(out["ask_timeout"], 2)
        self.assertRegex(out["context"], r"(?m)^tables: probe$")
        self.assertIn(f"{f}: [broker] is ignored there: it's for every identity, in {P.config_file}", r.stderr)
        self.assertIn(f"{P.config_file}: [broker] ask_timout is ignored", r.stderr)
        self.assertIn("provider name 'broker'", P.daemon_log.read_text())

    def test_sessions_survive_a_restart(self):
        env = self.new_layout()
        sess = self.register(env)
        sock = Path(sess["dir"]) / "broker.sock"
        self.broker(env, "restart")
        self.assertIn(sess["id"], self.broker(env, "sessions").stdout)
        status, who = unix_get(sock, "/whoami")
        self.assertEqual((status, who["role"]), (200, ""))
        # The runtime folder goes at logout: the session comes back from its state.
        self.broker(env, "stop")
        shutil.rmtree(self.tmp / "run/apod")
        # Saved before the kinds checked their values: an entry no kind can mean is left out.
        state = paths.Layout(env).sessions_state / f"{sess['id']}.json"
        d = json.loads(state.read_text())
        d["scope"]["gh"] = d["scope"].get("gh", []) + ["acme/widget", "acme/widget:maintain,"]
        state.write_text(json.dumps(d))
        self.broker(env, "ensure")
        self.assertIn(sess["id"], self.broker(env, "sessions").stdout)
        self.assertEqual(unix_get(sock, "/whoami")[0], 200)
        self.assertEqual(json.loads(state.read_text())["scope"]["gh"], d["scope"]["gh"][:-1])
        self.assertIn("ignoring saved entry gh:acme/widget:maintain,", paths.Layout(env).daemon_log.read_text())

    def test_a_broker_without_its_runtime_folder_exits(self):
        # At logout the runtime folder goes, but a broker may live on: it exits, and the next one
        # (started at once here) keeps its ssh-agent's socket, at the same path.
        env = self.new_layout()
        P = paths.Layout(env)
        self.register(env)

        def brokers():  # this test's: the broker runs in its state folder
            out = []
            for d in Path("/proc").iterdir():
                try:
                    if d.name.isdigit() and os.readlink(d / "cwd") == str(P.broker) \
                            and b"serve" in (d / "cmdline").read_bytes():
                        out.append(d.name)
                except OSError:
                    pass
            return out
        old = brokers()
        self.assertEqual(len(old), 1)
        shutil.rmtree(P.runtime)
        self.broker(env, "ensure")
        for _ in range(100):
            if old[0] not in brokers():
                break
            time.sleep(0.1)
        self.assertEqual(len(brokers()), 1, "the old broker is gone, the new one runs")
        self.assertNotIn(old[0], brokers())
        self.assertIn("is gone (its folder removed at logout?) or another broker's: exiting", P.daemon_log.read_text())
        self.assertTrue(P.agent_sock.is_socket())
        r = subprocess.run(["ssh-add", "-l"], env=dict(env, SSH_AUTH_SOCK=str(P.agent_sock)), capture_output=True, text=True)
        self.assertIn(r.returncode, (0, 1), r.stderr)  # 1: no keys; 2: no agent

    def test_runtime_folder_without_xdg_runtime_dir(self):
        t = self.tmp / "t"
        t.mkdir()
        env = self.env(APOD_CONFIG_DIR=str(self.deep / "config"), TMPDIR=str(t))
        P = paths.Layout(env)
        rt = t / f"apod-{os.getuid()}"
        self.assertEqual(P.runtime, rt)
        self.broker(env, "paths", "--ensure-runtime")
        self.assertEqual(stat.S_IMODE(rt.stat().st_mode), 0o700)
        # Not private: refused, and the broker doesn't start.
        rt.chmod(0o755)
        r = self.broker(env, "paths", "--ensure-runtime", expect=2)
        self.assertIn(f"apod's runtime folder {rt} has mode 0755, not 0700: chmod 700 {rt}", r.stderr)
        r = self.broker(env, "ensure", expect=1)
        self.assertIn("has mode 0755, not 0700", r.stderr)
        rt.rmdir()
        rt.symlink_to(t)
        self.assertIn("isn't a folder", self.broker(env, "paths", "--ensure-runtime", expect=2).stderr)
        if os.getuid() != 0:  # someone else's: root's /, here
            with self.assertRaisesRegex(paths.PathError, "belongs to someone else"):
                paths.ensure_private(Path("/"))
        # APOD_RUNTIME_DIR: there, made with its parents.
        env = self.env(APOD_STATE_DIR=str(self.deep / "state"), APOD_RUNTIME_DIR=str(self.tmp / "a/b"))
        self.assertEqual(paths.Layout(env).runtime, self.tmp / "a/b")
        self.broker(env, "paths", "--ensure-runtime")
        self.assertEqual(stat.S_IMODE((self.tmp / "a/b").stat().st_mode), 0o700)


# PyGObject, as far as broker/desktopnotify.py uses it, on a session bus that's a folder ($FAKE_BUS): log
# has a line per connection and per call. A connection is closed once the file "bus" changes; calls
# fail while there's a file "fail", and Notify times out while there's a file "slow".
FAKE_GI = textwrap.dedent("""\
    import json, os
    from pathlib import Path
    BUS = Path(os.environ["FAKE_BUS"])

    def log(*entry):
        with (BUS / "log").open("a") as f:
            f.write(json.dumps(entry) + "\\n")

    class GLib:
        class Error(RuntimeError):
            def matches(self, domain, code):
                return self.args[1:] == (domain, code)

        class Variant:
            def __init__(self, kind, value):
                self.kind, self.value = kind, value

            def unpack(self):
                return self.value

    class Connection:
        def __init__(self):
            self.bus = (BUS / "bus").read_text()
            self.exit_on_close = True
            log("connect", self.bus)

        def set_exit_on_close(self, on):
            self.exit_on_close = on

        def is_closed(self):
            return (BUS / "bus").read_text() != self.bus

        def call_sync(self, name, path, iface, method, args, reply, flags, timeout, cancel):
            assert not self.exit_on_close and 0 < timeout <= 5000
            if (BUS / "fail").exists() or self.is_closed():
                raise GLib.Error("the fake bus fails")
            if method == "GetCapabilities":
                return GLib.Variant("(as)", ((BUS / "caps").read_text().split(),))
            assert (method, args.kind) == ("Notify", "(susssasa{sv}i)")
            app, _, _, title, text, _, hints, _ = args.value
            log("notify", app, title, text, {k: [v.kind, v.value] for k, v in hints.items()})
            if (BUS / "slow").exists():
                raise GLib.Error("Timeout was reached", "g-io-error-quark", 24)
            return GLib.Variant("(u)", (1,))

    class Gio:
        class IOErrorEnum:
            TIMED_OUT = 24

        @staticmethod
        def io_error_quark():
            return "g-io-error-quark"

        class DBusCallFlags:
            NONE = 0

        class DBusConnectionFlags:
            AUTHENTICATION_CLIENT, MESSAGE_BUS_CONNECTION = 1, 8

        class Cancellable:
            def cancel(self):
                pass

        class DBusConnection:
            @staticmethod
            def new_for_address_sync(address, flags, observer, cancel):
                assert (address, flags) == ("fake:", 9)
                return Connection()
    """)


class DesktopNotifyTest(unittest.TestCase):
    """The host's desktop notifications (broker/desktopnotify.py), from a broker with a fake PyGObject and
    a notify-send that records its arguments."""
    TITLE = "apod p"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apod-dn-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for d in ("home", "proj/.git", "bus", "bin", "py/gi/repository"):
            (self.tmp / d).mkdir(parents=True)
        (self.tmp / "run").mkdir(mode=0o700)
        self.bus = self.tmp / "bus"
        (self.bus / "bus").write_text("1")
        (self.bus / "caps").write_text("body body-markup")
        (self.tmp / "py/gi/__init__.py").write_text("def require_version(name, version):\n    pass\n")
        (self.tmp / "py/gi/repository/__init__.py").write_text(FAKE_GI)
        for name in ("notify-send", "my-notifier"):
            self.stub(name, f"printf '%s|' \"$@\" >> {self.tmp}/{name}.log\necho >> {self.tmp}/{name}.log\n")
        self.env = host_env(
            HOME=str(self.tmp / "home"), APOD_BROKER_ASK_TIMEOUT="1", APOD_CONFIG_DIR=str(self.tmp / "config"),
            APOD_DATA_DIR=str(self.tmp / "data"), APOD_STATE_DIR=str(self.tmp / "state"),
            XDG_RUNTIME_DIR=str(self.tmp / "run"), DBUS_SESSION_BUS_ADDRESS="fake:", FAKE_BUS=str(self.bus),
            PYTHONPATH=str(self.tmp / "py"), PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}")
        self.addCleanup(self.stop)

    def stub(self, name, script):
        (self.tmp / "bin" / name).write_text("#!/bin/sh\n" + script)
        (self.tmp / "bin" / name).chmod(0o755)

    def broker(self, *args):
        return subprocess.run([sys.executable, BROKER, *args], env=self.env, capture_output=True, text=True, timeout=60)

    def stop(self):
        self.broker("stop")  # returns before the broker is gone
        for _ in range(100):
            if self.broker("sessions").returncode:
                return
            time.sleep(0.05)

    def register(self, table="", allow='["notify:send", "notify:urgent"]'):
        f = self.tmp / "p.toml"
        f.write_text(f'allow = {allow}\n[git]\nname = "A"\nemail = "a@example.com"\n[notify]\nenabled = true\n{table}')
        r = self.broker("register", "--identity", "p", "--identity-file", str(f), "--project", str(self.tmp / "proj"))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def notify(self, sess, *args):
        """apod-notify in the pod: (exit code, stderr)."""
        r = subprocess.run([sys.executable, HERE / "extensions/apod-notify", *args], capture_output=True, text=True,
                           env=dict(self.env, APOD_BROKER_SOCK=str(Path(sess["dir"]) / "broker.sock")), timeout=60)
        return r.returncode, r.stderr

    def on_bus(self, what="notify"):
        f = self.bus / "log"
        return [e[1:] for e in map(json.loads, f.read_text().splitlines()) if e[0] == what] if f.exists() else []

    def ran(self, name="notify-send"):
        f = self.tmp / f"{name}.log"
        return f.read_text().splitlines() if f.exists() else []

    def test_all_on_one_connection(self):
        sess = self.register()
        self.assertEqual(self.notify(sess, "one"), (0, ""))
        self.assertEqual(self.notify(sess, "--urgent", "two"), (0, ""))
        self.assertEqual(self.on_bus(), [["apod", self.TITLE, "one", {}],
                                         ["apod", self.TITLE, "two", {"urgency": ["y", 2]}]])
        # The broker's own, for a request that waits (until it times out, here).
        asks = self.register(allow="[]")
        self.assertEqual(self.notify(asks, "three")[0], 1)
        app, title, text, hints = self.on_bus()[-1]
        self.assertEqual((app, title, hints), ("apod", "apod broker: p asks", {}))
        self.assertRegex(text, r"^notify: three\napod broker allow \d+$")
        self.assertEqual(len(self.on_bus()), 3)
        self.assertEqual(self.on_bus("connect"), [["1"]])
        self.assertEqual(self.ran(), [])

    def test_reconnects_once_closed(self):
        sess = self.register()
        self.assertEqual(self.notify(sess, "one"), (0, ""))
        (self.bus / "bus").write_text("2")
        self.assertEqual(self.notify(sess, "two"), (0, ""))
        self.assertEqual(self.notify(sess, "three"), (0, ""))
        self.assertEqual(self.on_bus("connect"), [["1"], ["2"]])
        self.assertEqual([n[2] for n in self.on_bus()], ["one", "two", "three"])
        self.assertEqual(self.ran(), [])

    def test_falls_back_to_notify_send(self):
        sess = self.register()
        (self.bus / "fail").touch()
        self.assertEqual(self.notify(sess, "one"), (0, ""))
        self.assertEqual(self.notify(sess, "--urgent", "--icon=x"), (0, ""))
        self.assertEqual(self.ran(), [f"-a|apod|--|{self.TITLE}|one|", f"-a|apod|-u|critical|--|{self.TITLE}|--icon=x|"])
        # That fails too: the pod hears why, and so does the log.
        self.stub("notify-send", "echo no server >&2; exit 1\n")
        code, err = self.notify(sess, "two")
        self.assertEqual(code, 1)
        self.assertIn("notify-send failed on the host: no server (and over D-Bus: the fake bus fails)", err)
        self.assertIn("no server", (self.tmp / "state/broker/log.jsonl").read_text())
        # D-Bus again as soon as it works.
        (self.bus / "fail").unlink()
        self.assertEqual(self.notify(sess, "three"), (0, ""))
        self.assertEqual([n[2] for n in self.on_bus()], ["three"])

    def test_a_slow_server_gets_it_once(self):
        """It has the notification, and shows it once it gets to it: notify-send's would be a second."""
        sess = self.register()
        (self.bus / "slow").touch()
        code, err = self.notify(sess, "one")
        self.assertEqual(code, 1)
        self.assertIn("D-Bus failed on the host: the notification server didn't answer", err)
        self.assertEqual([n[2] for n in self.on_bus()], ["one"])
        self.assertEqual(self.ran(), [])

    def test_without_pygobject_or_a_bus(self):
        (self.tmp / "py/gi/__init__.py").write_text("raise ImportError('no gi')\n")
        self.assertEqual(self.notify(self.register(), "one"), (0, ""))
        self.stop()
        (self.tmp / "py/gi/__init__.py").write_text("def require_version(name, version):\n    pass\n")
        del self.env["DBUS_SESSION_BUS_ADDRESS"]
        self.assertEqual(self.notify(self.register(), "two"), (0, ""))
        self.assertEqual(self.on_bus("connect"), [])
        self.assertEqual(self.ran(), [f"-a|apod|--|{self.TITLE}|one|", f"-a|apod|--|{self.TITLE}|two|"])

    def test_your_command_still_runs(self):
        sess = self.register('command = ["my-notifier", "-x"]\n')
        self.assertEqual(self.notify(sess, "one"), (0, ""))
        self.assertEqual(self.notify(sess, "--urgent", "two"), (0, ""))
        self.assertEqual(self.ran("my-notifier"), [f"-x|{self.TITLE}|one|", f"-x|-u|critical|{self.TITLE}|two|"])
        # Only urgent set: notify-send, as before, with it.
        sess = self.register('urgent = ["-t", "9"]\n')
        self.assertEqual(self.notify(sess, "--urgent", "three"), (0, ""))
        self.assertEqual(self.notify(sess, "--icon=x"), (0, ""))
        self.assertEqual(self.ran(), [f"-a|apod|-t|9|--|{self.TITLE}|three|", f"-a|apod|--|{self.TITLE}|--icon=x|"])
        self.assertEqual(self.on_bus("connect"), [])

    def test_sessions_saved_by_an_older_broker(self):
        """Their [notify] doesn't say whether the command is yours: the defaults go over D-Bus."""
        default, custom = self.register(), self.register('command = ["my-notifier"]\n')
        self.stop()
        for sess in (default, custom):
            f = self.tmp / f"state/broker/sessions/{sess['id']}.json"
            d = json.loads(f.read_text())
            del d["cfg"]["notify"]["custom"]
            f.write_text(json.dumps(d))
        self.broker("ensure")
        self.assertEqual(self.notify(default, "one"), (0, ""))
        self.assertEqual(self.notify(custom, "two"), (0, ""))
        self.assertEqual([n[2] for n in self.on_bus()], ["one"])
        self.assertEqual(self.ran("my-notifier"), [f"{self.TITLE}|two|"])
        self.assertEqual(self.ran(), [])

    def test_long_requests_are_cut(self):
        """A pod's request can be megabytes: the desktop gets its start, and how to allow it."""
        code = ("import sys, threading; sys.path.insert(0, sys.argv[1]); import core\n"
                "core.TUI['seen'] = -1e9\n"
                "core.desktop_notify({'name': 'n' * 10**6, 'request': 'x' * 10**6, 'id': 7})\n"
                "[t.join() for t in threading.enumerate() if t is not threading.main_thread()]\n"
                "core.desktopnotify.notify('t', 'y' * 10**6)\n")
        r = subprocess.run([sys.executable, "-c", code, str(HERE / "broker")], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        (_, title, text, _), (_, _, other, _) = self.on_bus()
        self.assertEqual((len(title), len(other)), (200, 1000))
        self.assertEqual(text, "x" * 499 + "…\napod broker allow 7")

    def test_markup_is_escaped_where_the_server_reads_it(self):
        sess = self.register()
        self.assertEqual(self.notify(sess, "<b>a</b> & b"), (0, ""))
        (self.bus / "caps").write_text("body")  # another server took over, on the same connection
        self.assertEqual(self.notify(sess, "<b>a</b> & b"), (0, ""))
        self.assertEqual(self.on_bus("connect"), [["1"]])
        self.assertEqual([n[2] for n in self.on_bus()], ["&lt;b&gt;a&lt;/b&gt; &amp; b", "<b>a</b> & b"])


class IdentityLoaderTest(unittest.TestCase):
    """`apod-broker identity`: one identity's settings as JSON."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="apod-identity-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.env = host_env(APOD_CONFIG_DIR=str(self.dir / "c"), APOD_DATA_DIR=str(self.dir / "d"),
                            APOD_STATE_DIR=str(self.dir / "s"), APOD_RUNTIME_DIR=str(self.dir / "r"),
                            HOME="/home/agent-test")
        self.pfile = self.dir / "c/identities/work.toml"
        self.pfile.parent.mkdir(parents=True)

    def load(self, expect=0, *extra):
        r = subprocess.run([sys.executable, BROKER, "identity", "--identity-file", str(self.pfile), *extra],
                           env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, expect, r.stderr)
        return (json.loads(r.stdout) if expect == 0 else None), r.stderr

    def write(self, name, text):
        assert name == "profile.toml", name  # the identity's one file
        self.pfile.write_text(textwrap.dedent(text))

    NEW = """\
        broker = true
        role   = "reader"
        scope  = ["gh:fryorcraken/*", "gh-search:all"]
        allow  = ["clipboard:image"]
        deny   = ["gh:pr merge"]

        [pod]
        image = "myimage"
        network = "host"
        ro = ["~/ro1", "/ro2"]
        rw = ["/rw1"]
        volumes = { "apod-work-nix" = "/nix" }
        connectors = ["gdoc", "todoist"]
        [pod.env]
        SOME_VAR = "a b"
        QUOTED = "x"

        [git]
        name = "Bot Agent"
        email = "bot@example.com"

        [gh]
        user = "fryorcraken"
        """

    def test_identity_toml(self):
        self.write("profile.toml", self.NEW)
        p, err = self.load()
        self.assertEqual(err, "")
        self.assertEqual((p["broker"], p["role"], p["scope"], p["allow"], p["deny"]),
                         (True, "reader", ["gh:fryorcraken/*", "gh-search:all"], ["clipboard:image"], ["gh:pr merge"]))
        self.assertEqual(p["pod"], {"image": "myimage", "network": "host", "volumes": {"apod-work-nix": "/nix"},
                                    "mounts": [["ro", "/home/agent-test/ro1"], ["ro", "/ro2"], ["rw", "/rw1"]],
                                    "connectors": ["gdoc", "todoist"], "env": {"SOME_VAR": "a b", "QUOTED": "x"},
                                    "env_from": []})
        self.assertEqual(p["git"], {"name": "Bot Agent", "email": "bot@example.com"})
        self.assertEqual(p["tables"], {"gh": {"user": "fryorcraken"}})

    def test_defaults(self):
        self.write("profile.toml", "")
        p, err = self.load()
        self.assertEqual((p["broker"], p["role"], p["scope"], p["pod"]["image"], p["pod"]["mounts"]), (True, None, [], None, []))
        self.write("profile.toml", "broker = false\n[token]\nidentity = \"other\"\n[ssh-agent]\nkey = \"~/k\"\nconfirm = true\n")
        p, err = self.load()
        self.assertEqual((p["broker"], p["token"], p["ssh_agent"]),
                         (False, {"identity": "other"}, {"key": "/home/agent-test/k", "confirm": True, "ttl": None}))
        self.write("profile.toml", "[ssh-agent]\nkey = \"~/k\"\nttl = 900\n")
        self.assertEqual(self.load()[0]["ssh_agent"]["ttl"], "900s")
        self.write("profile.toml", "[ssh-agent]\nkey = \"~/k\"\nttl = \"0\"\n")
        self.assertIn("[ssh-agent] ttl is '0'", self.load(2)[1])

    def test_a_key_after_a_table_is_refused(self):
        for k, v in (("role", '"dev"'), ("scope", '["gh:a/b"]'), ("allow", '["gh:pr list"]'), ("deny", "[]"), ("broker", "false")):
            for table in ("gh", "pod", "git", "token", "ssh-agent"):
                self.write("profile.toml", f"[{table}]\n{k} = {v}\n")
                _, err = self.load(2)
                self.assertIn(f"[{table}] has {k} = ...: move it above the first [table]", err)

    def test_unknown_keys_and_types_are_errors(self):
        bad = [
            ("[pod]\nimg = \"x\"\n", "[pod] has no key img"),
            ("[pod]\nmounts = []\n", "[pod] has no key mounts"),
            ("[git]\nnmae = \"x\"\n", "[git] has no key nmae"),
            ("[token]\nname = \"x\"\n", "[token] has no key name"),
            ("[ssh-agent]\nconfirmed = true\n", "[ssh-agent] has no key confirmed"),
            ("persona = \"dev\"\n", "unknown key persona"),
            ("broker = \"yes\"\n", "broker is true or false"),
            ("role = 3\n", "role is a string"),
            ("scope = \"gh:a/b\"\n", "scope is a list of strings"),
            ("allow = [\"nocolon\"]\n", 'allow is a list of "PROVIDER:ACTION" patterns'),
            ("[pod]\nro = \"/x\"\n", "ro is a list of strings"),
            ("[pod]\nimage = 3\n", "image is a string"),
            ("[pod]\nvolumes = { v = 3 }\n", "[pod] volumes is a table"),
            ("[pod.env]\nN = 3\n", "values are strings"),
            ("[pod.env]\n\"A B\" = \"x\"\n", "isn't an environment variable name"),
            ("[pod.env]\nGIT_AUTHOR_NAME = \"x\"\n", "the git identity is [git] name and email"),
            ("[pod]\nenv_from = \"API_KEY\"\n", "env_from is a list of strings"),
            ("[pod]\nenv_from = [\"A B\"]\n", "env_from: 'A B' isn't an environment variable name"),
            ("[pod]\nenv_from = [\"API_KEY=x\"]\n", "env_from: 'API_KEY=x' isn't an environment variable name"),
            ("[pod]\nenv_from = [\"GIT_COMMITTER_EMAIL\"]\n", "env_from: GIT_COMMITTER_EMAIL: the git identity is [git]"),
            ("[pod]\nenv_from = [\"API_KEY\"]\n[pod.env]\nAPI_KEY = \"x\"\n", "API_KEY is in [pod.env] too"),
            ("[git]\nemail = \"nope\"\n", "email isn't an email address"),
            ("[ssh-agent]\nconfirm = \"yes\"\n", "confirm is true or false"),
            ("[token]\nidentity = \"a b\"\n", "identity is the name of an identity"),
            ("[pod\n", "work.toml"),
        ]
        for text, msg in bad:
            self.write("profile.toml", text)
            _, err = self.load(2)
            self.assertIn(msg, err, text)
            self.assertIn(str(self.pfile), err)

    def mount_error(self, mode, path, *, cli=False):
        """The loader's answer to a mount: None when allowed, else its error."""
        args = []
        if cli:
            self.write("profile.toml", "")
            args = [f"--{mode}", str(path)]
        else:
            self.write("profile.toml", f'[pod]\n{mode} = ["{path}"]\n')
        r = subprocess.run([sys.executable, BROKER, "identity", "--identity-file", str(self.pfile), *args],
                           env=self.env, capture_output=True, text=True)
        return r.stderr if r.returncode else None

    def test_a_identity_file_in_the_new_layout(self):
        """identities/NAME.toml: one file, with its home in the data folder."""
        env = self.env
        (self.dir / "c/identities/work.toml").write_text(textwrap.dedent(self.NEW))
        (self.dir / "c/identities/env").write_text("GIT_AUTHOR_NAME=Old\n")  # not an identity's file: ignored
        runs = [["--identity", "work"], ["--identity-file", str(self.dir / "c/identities/work.toml")]]
        for args in runs:
            r = subprocess.run([sys.executable, BROKER, "identity", *args], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            p = json.loads(r.stdout)
            self.assertEqual((p["name"], p["file"], p["home"]),
                             ("work", str(self.dir / "c/identities/work.toml"), str(self.dir / "d/identities/work/home")))
            self.assertEqual(p["git"], {"name": "Bot Agent", "email": "bot@example.com"})
            self.assertEqual(r.stderr, "")
        for args, msg in ((["--identity", "nope"], f"no identity nope: {self.dir}/c/identities/nope.toml doesn't exist"),
                          (["--identity", "new"], "is an apod command, not an identity name"),
                          (["--identity", "x.google-credentials"], "ends in .google-credentials"),
                          (["--identity-file", "work.txt"], "an identity's file ends in .toml")):
            r = subprocess.run([sys.executable, BROKER, "identity", *args], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(msg, r.stderr)

    def test_mount_guard_new_layout(self):
        """The four folders of the new layout, and the read-only exceptions in them."""
        d = self.dir
        env = dict(self.env, APOD_CONFIG_DIR=str(d / "c"), APOD_DATA_DIR=str(d / "d"), APOD_STATE_DIR=str(d / "s"),
                   APOD_RUNTIME_DIR=str(d / "r"), HOME=str(d / "h"))
        for x in ("h", "c/extensions", "d/identities/work/home/.claude/projects/-p", "d/identities/evil/home/.claude",
                  "d/worklog/s1", "s/broker/sessions", "r/sessions/x"):
            (d / x).mkdir(parents=True)
        for f in ("c/config.toml", "c/roles.toml", "s/history.jsonl", "s/broker/log.jsonl", "s/broker/grants.json",
                  "d/worklog/s1/worklog.md", "d/identities/work/home/.claude/projects/-p/s1.jsonl",
                  "d/identities/work/home/.claude/.credentials.json"):
            (d / f).write_text("")
        (d / "d/identities/evil/home/.claude/projects").symlink_to("..")  # leads to its login
        tr = d / "d/identities/work/home/.claude/projects"
        (tr / "out").symlink_to("/etc")
        (d / "d/worklog/s1/note.md").symlink_to("/etc/passwd")
        (d / "h/review").symlink_to(d / "d/identities/evil/home/.claude/projects")
        pf = d / "c/identities/work.toml"

        def err(mode, path, cli=False):
            pf.write_text("" if cli else f'[pod]\n{mode} = ["{path}"]\n')
            r = subprocess.run([sys.executable, BROKER, "identity", "--identity", "work", *([f"--{mode}", str(path)] if cli else [])],
                               env=env, capture_output=True, text=True)
            return r.stderr if r.returncode else None
        for cli in (False, True):
            # The config folder: read-write, none of it; read-only, all but its identities and presets
            # (their [pod.env] may hold secrets), what's in them and what contains them.
            for path, what in ((d / "c", "is apod's config folder"), (d / "c/identities", "is inside apod's config folder"),
                               (pf, "is inside apod's config folder"), (d / "c/roles.toml", "is inside apod's config folder")):
                self.assertIn(f"is refused: it {what}", err("rw", path, cli) or f"allowed rw {path}")
            for path, what in ((d / "c", f"contains {d}/c/identities, whose files may hold secrets"),
                               (d / "c/identities", f"is {d}/c/identities,"), (pf, f"is inside {d}/c/identities,"),
                               (d / "c/presets/x.toml", f"is inside {d}/c/presets,"),
                               # Whatever the case: on a case-insensitive disk, Identities is identities.
                               (d / "c/Identities", f"is {d}/c/identities,"), (d / "c/PRESETS/x.toml", f"is inside {d}/c/presets,")):
                self.assertIn(f"ro mount {path} is refused: it {what}", err("ro", path, cli) or f"allowed ro {path}")
            for path in (d / "c/roles.toml", d / "c/config.toml", d / "c/extensions", d / "c/images/Containerfile.x"):
                self.assertIsNone(err("ro", path, cli), path)
            for path, what in ((d / "d", "is apod's data folder"), (d / "d/identities/work/home", "is inside apod's data folder"),
                               (d / "s", "is apod's state folder"), (d / "s/broker/grants.json", "is inside apod's state folder"),
                               (d / "s/broker/sessions", "is inside apod's state folder"),
                               (d / "r", "is apod's runtime folder"), (d / "r/sessions/x", "is inside apod's runtime folder"),
                               (d, "contains apod's config folder"), ("/", "contains apod's config folder"),
                               (HERE, "is the apod checkout")):
                for mode in (("rw",) if path == HERE else ("ro", "rw")):
                    e = err(mode, path, cli)
                    self.assertIn(f"{mode} mount {path}", e or f"allowed {mode} {path} cli={cli}")
                    self.assertIn(f"is refused: it {what}", e)
            self.assertIsNone(err("ro", HERE, cli), "ro mount of the checkout")
            # Read-only, the work logs, the history, the broker's log and an identity's transcripts are
            # fine; not read-write. The old apod's too, for a pod that reviews both while the two run.
            for path in (d / "d/worklog", d / "d/worklog/s1", d / "d/worklog/s1/worklog.md", d / "s/history.jsonl",
                         d / "s/broker/log.jsonl", tr, tr / "-p", tr / "-p/s1.jsonl"):
                self.assertIsNone(err("ro", path, cli), path)
                self.assertIn("is refused", err("rw", path, cli) or f"allowed rw {path}")
            # Not the home around the transcripts, by a path or by a symlink a pod made there; not a
            # folder that isn't an identity's.
            for path in (d / "d/worklog/s1/../../identities", tr / "..", tr / "-p/../../.credentials.json",
                         d / "d/identities/new/home/.claude/projects", d / "d/identities/work/.claude/projects",
                         d / "d/work/home/.claude/projects"):
                self.assertIn("is inside apod's data folder", err("ro", path, cli) or f"allowed ro {path}")
            for path, link in ((d / "d/identities/evil/home/.claude/projects", d / "d/identities/evil/home/.claude/projects"),
                               (d / "h/review", d / "d/identities/evil/home/.claude/projects"), (tr / "out", tr / "out"),
                               (d / "d/worklog/s1/note.md", d / "d/worklog/s1/note.md")):
                self.assertIn(f"ro mount {path} is refused: it goes through {link}, a symlink in apod's data folder",
                              err("ro", path, cli) or f"allowed ro {path}")
        e = err("rw", d / "r")
        self.assertIn("holds the broker's sockets", e)
        self.assertIn(f"(Only read-only mounts of {d}/d/worklog, {d}/s/history.jsonl, {d}/s/broker/log.jsonl, {d}/c (but its identities/ and presets/) and "
                      f"{d}/d/identities/<identity>/home/.claude/projects are allowed.)", e)
        self.assertIn(str(pf), e)
        # A data folder that's a symlink (moved to another disk, say): what's in it is as before.
        (d / "dlink").symlink_to(d / "d")
        env["APOD_DATA_DIR"] = str(d / "dlink")
        for path in (d / "dlink/identities/work/home/.claude/projects", d / "dlink/worklog", tr):
            self.assertIsNone(err("ro", path), path)
        self.assertIn("is inside apod's data folder", err("ro", d / "dlink/identities/work/home") or "")
        self.assertIn(f"goes through {tr}/out, a symlink in apod's data folder", err("ro", d / "dlink/identities/work/home/.claude/projects/out") or "")
        # The other folders in the config folder: the config folder being readable doesn't make them so.
        env.update(APOD_DATA_DIR=str(d / "c/d"), APOD_STATE_DIR=str(d / "c/s"), APOD_RUNTIME_DIR=str(d / "c/r"))
        for path in (d / "c/d", d / "c/d/identities/work/home", d / "c/s/broker/grants.json", d / "c/r"):
            self.assertIn(f"ro mount {path} is refused", err("ro", path) or f"allowed ro {path}")
        for path in (d / "c/roles.toml", d / "c/d/worklog", d / "c/s/history.jsonl"):
            self.assertIsNone(err("ro", path), path)

    def test_needs_no_broker_and_no_extensions(self):
        # Nothing is started, and the user's extensions aren't run.
        ext = self.dir / "broker-extensions"
        ext.mkdir()
        (ext / "boom.py").write_text(f'open({str(self.dir / "ran")!r}, "w").write("x")\n')
        self.write("profile.toml", 'role = "dev"\n')
        self.load()
        self.assertFalse((self.dir / "ran").exists())
        self.assertFalse((self.dir / "broker").exists())


if __name__ == "__main__":
    sys.path.insert(0, str(HERE / "tests"))
    from test_elevate import ElevateTest, ElevateUnitTest  # noqa: F401 (CI runs this file)
    unittest.main(verbosity=2)
