#!/usr/bin/env python3
"""Tests for privileged ssh targets (broker/elevate.py): a real broker, a real ssh and, where there's
one, a real sshd running as you (sshd on PATH or in /usr/sbin, or $APOD_TEST_SSHD_ROOT: the folder a
package was unpacked in, for a machine without it). test_broker.py runs them too."""
import base64
import getpass
import json
import os
import pty
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
BROKER, SHIM = HERE / "apod-broker", HERE / "broker/pod-shim"
sys.path.insert(0, str(HERE / "broker"))
ME = getpass.getuser()
SSHD_ROOT = os.environ.get("APOD_TEST_SSHD_ROOT", "")
SSHD = next((p for p in (f"{SSHD_ROOT}/usr/bin/sshd", f"{SSHD_ROOT}/usr/sbin/sshd", shutil.which("sshd") or "")
             if p and os.path.exists(p)), None)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(fn, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


@unittest.skipUnless(SSHD, "needs sshd (or APOD_TEST_SSHD_ROOT)")
class ElevateTest(unittest.TestCase):
    """qhost is privileged; plain, another sshd, isn't. Both let you in as you."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="apod-el-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        t = cls.tmp
        for d in ("config", "home/.ssh", "bin", "proj/.git", "ids"):
            (t / d).mkdir(parents=True)
        for k in ("hk-q", "hk-q2", "hk-plain", "userkey"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", k, "-f", t / k], check=True)
        cls.ports = {}
        for name, keys in (("q", ("hk-q",)), ("plain", ("hk-plain",))):
            port = cls.ports[name] = free_port()
            conf = [f"Port {port}", "ListenAddress 127.0.0.1", *(f"HostKey {t}/{k}" for k in keys), "UsePAM no", "StrictModes no",
                    f"AuthorizedKeysFile {t}/userkey.pub", f"PidFile {t}/{name}.pid", "AllowAgentForwarding yes"]
            v = subprocess.run([SSHD, "-V"], capture_output=True, text=True).stderr
            if m := re.search(r"OpenSSH_(\d+)\.(\d+)", v):  # not throttled for the logins that fail here
                conf += ["PerSourcePenalties no"] if (int(m[1]), int(m[2])) >= (9, 8) else []
            if SSHD_ROOT:
                lib = f"{SSHD_ROOT}/usr/libexec/openssh"
                conf += [f"SshdSessionPath {lib}/sshd-session", f"SshdAuthPath {lib}/sshd-auth"]
            (t / f"sshd-{name}").write_text("\n".join(conf) + "\n")
            p = subprocess.Popen([os.path.abspath(SSHD), "-D", "-e", "-f", t / f"sshd-{name}"],
                                 stderr=open(t / f"sshd-{name}.log", "w"))
            cls.addClassCleanup(p.wait)
            cls.addClassCleanup(p.kill)
            until(lambda: socket.socket().connect_ex(("127.0.0.1", port)) == 0)
        hosts = "".join(f"Host {n}\n  HostName {a}\n  Port {cls.ports[p]}\n" for n, a, p in
                        (("qhost", "127.0.0.1", "q"), ("qalias", "localhost", "q"), ("plain", "127.0.0.1", "plain")))
        (t / "home/.ssh/config").write_text(hosts + f"Host *\n  UserKnownHostsFile {t}/known_hosts\n")
        pub = lambda k: " ".join((t / f"{k}.pub").read_text().split()[:2])
        cls.known = (f"[127.0.0.1]:{cls.ports['q']} {pub('hk-q')}\n[localhost]:{cls.ports['q']} {pub('hk-q')}\n"
                     f"[127.0.0.1]:{cls.ports['plain']} {pub('hk-plain')}\n")
        for n in ("apod-ssh-connect", "apod-elevate"):
            os.symlink(SHIM, t / "bin" / n)
        (t / "bin/podman").write_text("#!/bin/sh\nexit 125\n")
        (t / "bin/podman").chmod(0o755)
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith(("APOD_", "SSH_", "GIT_", "XDG_", "HERDR", "HC_"))}
        cls.env.update(APOD_CONFIG_DIR=f"{t}/config", APOD_DATA_DIR=f"{t}/data", APOD_STATE_DIR=f"{t}/state",
                       APOD_RUNTIME_DIR=f"{t}/run", HOME=f"{t}/home", APOD_SSH_CONFIG=f"{t}/home/.ssh/config",
                       APOD_BROKER_ASK_TIMEOUT="5", PATH=f"{t}/bin:{os.environ['PATH']}")
        cls.admin_sock = t / "run/admin.sock"

    def setUp(self):
        self.config('targets = ["ssh:qhost"]\ndefault = "3s"\nmax = "1m"\n')
        (self.tmp / "known_hosts").write_text(self.known)
        shutil.rmtree(self.tmp / "state", ignore_errors=True)
        self.start_broker()
        self.addCleanup(self.stop_broker)

    def start_broker(self):
        with open(self.tmp / "broker.log", "a") as log:
            self.broker = subprocess.Popen([sys.executable, BROKER, "serve"], env=self.env, stderr=log)
        until(lambda: self.admin("pending").returncode == 0)

    def stop_broker(self):
        self.broker.terminate()
        self.broker.wait()

    def config(self, elevate):
        (self.tmp / "config/config.toml").write_text(f'[ssh]\nkey = "{self.tmp}/userkey"\n'
                                                     + (f"[elevate]\n{elevate}" if elevate is not None else ""))

    def admin(self, *args):
        return subprocess.run([sys.executable, BROKER, *args], env=self.env, capture_output=True, text=True)

    def register(self, *args, toml="", fails=False):
        f = self.tmp / "ids/test.toml"
        f.write_text(toml)
        r = self.admin("register", "--identity", "test", "--identity-file", str(f), "--project", str(self.tmp / "proj"), *args)
        if fails:
            self.assertNotEqual(r.returncode, 0, r.stdout)
            return r.stderr
        self.assertEqual(r.returncode, 0, r.stderr)
        sess = json.loads(r.stdout)
        sess["stderr"] = r.stderr
        subprocess.run(["ssh-add", "-q", self.tmp / "userkey"], env=dict(self.env, SSH_AUTH_SOCK=sess["agent"]), check=True)
        d = Path(sess["dir"])
        conf = (d / "ssh_config").read_text().replace("/usr/local/bin/", f"{self.tmp}/bin/").replace(sess["pod_dir"], str(d))
        sess["conf"] = self.tmp / f"pod-{sess['id']}"
        sess["conf"].write_text(f"Host *\n    UserKnownHostsFile {self.tmp}/known_hosts\n" + conf)
        sess["podenv"] = dict(self.env, APOD_BROKER_SOCK=f"{d}/broker.sock", SSH_AUTH_SOCK=f"{d}/agent.sock")
        return sess

    def pod(self, sess, *cmd, **kw):
        return subprocess.Popen([str(c) for c in cmd], env=sess["podenv"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=kw.pop("stdin", subprocess.DEVNULL), text=True, **kw)

    def ssh(self, sess, *args, **kw):
        return self.pod(sess, "ssh", "-F", sess["conf"], "-o", "BatchMode=yes", *args, **kw)

    def elevate(self, sess, *args):
        return self.pod(sess, self.tmp / "bin/apod-elevate", *args)

    def pending(self):
        """The request waiting now: its line in apod broker pending."""
        return until(lambda: self.admin("pending").stdout, 20)

    def allow(self, *how):
        line = self.pending()
        r = self.admin("allow", line.split()[0], *how)
        self.assertEqual(r.returncode, 0, r.stderr)
        return line

    def finish(self, p, code=0, timeout=15):
        out, err = p.communicate(timeout=timeout)
        self.assertEqual(p.returncode, code, (out, err))
        return out, err

    def log(self):
        return self.admin("log").stdout

    # --- one command ---

    def test_run_is_one_command_as_approved(self):
        sess = self.register("--elevate", "ssh:qhost")
        self.assertIn("apod-elevate run", sess["context"])
        args = ["printf", "%s|", "a b", "$HOME", "*", "it's", "x;id", "=ls", "`id`", "\\", "", "\n"]
        p = self.elevate(sess, "run", "ssh:qhost", "--reason", "to test\x1b[2J", "--", *args)
        line = self.allow()
        self.assertIn(f"run as {ME} on qhost: printf '%s|' 'a b' '$HOME' '*'", line)
        self.assertIn("$'\\n'", line)
        out, err = self.finish(p)
        self.assertEqual(out, "a b|$HOME|*|it's|x;id|=ls|`id`|\\||\n|")
        self.assertIn("needs the user's approval", err)
        # The same again, and with one argument changed: asks again.
        for more in ([], ["b"]):
            p = self.elevate(sess, "run", "ssh:qhost", "--", *args, *more)
            self.admin("deny", self.pending().split()[0])
            self.assertIn("denied by you", self.finish(p, 1)[1])
        # Its exit status and stderr come back, and it has no input.
        p = self.elevate(sess, "run", "qhost", "--", "sh", "-c", "cat; echo oops >&2; exit 7")
        self.allow()
        self.assertIn("oops", self.finish(p, 7)[1])
        recs = [json.loads(x) for x in (self.tmp / "state/broker/log.jsonl").read_text().splitlines()]
        self.assertIn(7, [r.get("exit") for r in recs if r.get("run") == "ended"])
        self.assertIn("to test\\x1b[2J", [(r.get("elevate") or {}).get("why") for r in recs])

    def test_run_times_out_and_is_refused(self):
        sess = self.register("--elevate", "ssh:qhost")
        p = self.elevate(sess, "run", "ssh:qhost", "--timeout", "1s", "--", "sleep", "30")
        self.allow()
        self.assertIn("timed out", self.finish(p, 124)[1])
        for args, why in ((["run", "ssh:plain", "--", "id"], "isn't a privileged target"),
                          (["run", "ssh:nowhere", "--", "id"], "isn't a privileged target"),
                          (["run", "ssh:qhost", "--timeout", "2m", "--", "id"], "is over 1m"),
                          (["run", "ssh:qhost", "--", "echo", "x" * 5000], "too long"),
                          (["request", "ssh:qhost", "--for", "2m"], "over the longest a window can be, 1m"),
                          (["request", "ssh:qhost", "--for", "20"], "isn't a time"),
                          (["request", "ssh:qhost", "--for", "0m"], "isn't a time"),
                          (["request", "ssh:-Fx@qhost"], "can't be the user")):
            self.assertIn(why, self.finish(self.elevate(sess, *args), 1)[1])
        self.assertEqual(self.admin("pending").stdout, "")
        # Nobody answers: refused. The pod gives up first: the command doesn't run once approved.
        self.assertIn("timed out", self.finish(self.elevate(sess, "run", "ssh:qhost", "--", "id"), 1)[1])
        p = self.elevate(sess, "run", "ssh:qhost", "--", "touch", str(self.tmp / "ran"))
        eid = self.pending().split()[0]
        p.kill(), p.communicate()
        self.admin("allow", eid)
        until(lambda: "the pod stopped waiting" in (self.tmp / "state/broker/log.jsonl").read_text())
        self.assertFalse((self.tmp / "ran").exists())

    # --- windows ---

    def test_a_window_closes_an_idle_shell_at_its_end(self):
        sess = self.register("--elevate", "ssh:qhost")
        p = self.elevate(sess, "request", "ssh:qhost", "--reason", "looking around")
        self.assertIn(f"3s as {ME} on qhost, any command", self.pending())
        self.allow("--for", "4s")
        start = time.monotonic()
        self.assertIn("approved for 4s", self.finish(p)[1])
        # A shell that says nothing, its input open: it ends by itself, within a moment of the deadline.
        sh = self.ssh(sess, "-tt", "qhost", "echo up; exec sleep 60", stdin=subprocess.PIPE)
        self.assertEqual(sh.stdout.readline().strip(), "up")
        self.assertRegex(self.admin("windows").stdout, rf"ssh:{ME}@qhost  [1-4]s left of 4s, 1 open")
        # Commands go through meanwhile, without asking.
        self.assertEqual(self.finish(self.elevate(sess, "run", "ssh:qhost", "--", "echo", "hi"))[0], "hi\n")
        sh.wait(10)
        self.assertLess(time.monotonic() - start, 6.5)
        self.assertGreater(time.monotonic() - start, 3)
        err = sh.stderr.read()
        self.assertIn("this connection then closes", err)
        self.assertIn("its time is up", err)
        sh.stdin.close(), sh.stdout.close(), sh.stderr.close()
        self.assertIn("ended", self.log())
        # And then it has to ask.
        p = self.ssh(sess, "qhost", "true")
        self.assertIn(f"ssh login as {ME} to qhost", self.pending())
        self.admin("deny", self.pending().split()[0])
        self.finish(p, 255)

    def test_a_login_is_never_approved_without_an_end(self):
        sess = self.register("--scope", "ssh:qhost", toml='allow = ["ssh:login", "ssh:connect", "ssh:*"]\n')
        p = self.ssh(sess, "qhost", "echo in")  # in scope, allowed: still asks
        eid = self.pending().split()[0]
        for how in ([], ["--session"], ["--identity"], ["--for", "2m"], ["--for", "0s"], ["--for", "x"],
                    ["--for", "10s", "--session"]):
            r = self.admin("allow", eid, *how)
            self.assertNotEqual(r.returncode, 0, how)
        self.allow("--for", "2s")
        self.assertEqual(self.finish(p)[0], "in\n")
        r = self.admin("allow", eid, "--session")  # afterwards neither
        self.assertIn("is no longer waiting", r.stderr)
        self.assertEqual(json.loads((self.tmp / "state/broker/grants.json").read_text() if
                                    (self.tmp / "state/broker/grants.json").exists() else "{}"), {})

    def test_approved_at_launch_once(self):
        sess = self.register("--elevate", "ssh:qhost=3s")
        self.assertIn("Approved at launch", sess["context"])
        time.sleep(3.2)  # the time counts from the first login, not from the launch
        self.assertIn("not started", self.admin("windows").stdout)
        self.assertEqual(self.finish(self.ssh(sess, "qhost", "echo in"))[0], "in\n")
        until(lambda: not self.admin("windows").stdout, 8)
        self.assertIn("timed out", self.finish(self.elevate(sess, "run", "ssh:qhost", "--", "id"), 1)[1])
        self.finish(self.ssh(sess, "qhost", "true"), 255)

    def test_revoke_closes_its_connections(self):
        sess = self.register("--elevate", "ssh:qhost=1m")
        sh = self.ssh(sess, "qhost", "echo up; exec sleep 60", stdin=subprocess.PIPE)
        self.assertEqual(sh.stdout.readline(), "up\n")
        run = self.elevate(sess, "run", "ssh:qhost", "--", "sleep", "60")
        until(lambda: "2 open" in self.admin("windows").stdout)
        r = self.admin("revoke", self.admin("windows").stdout.split()[0])
        self.assertIn(f"revoked: ssh:{ME}@qhost", r.stdout)
        self.assertIn("revoked by you", self.finish(run, 124, 5)[1])
        self.assertIn("revoked by you", self.finish(sh, 255, 5)[1])
        self.assertEqual(self.admin("windows").stdout, "")
        # One that hasn't started can be taken back too.
        sess = self.register("--elevate", "ssh:qhost=1m")
        self.admin("revoke", self.admin("windows").stdout.split()[0])
        self.finish(self.elevate(sess, "run", "ssh:qhost", "--", "id"), 1)

    def test_changing_the_entry_to_another_host_ends_its_window(self):
        """As taking the entry out does (the TUI's e, /scope/set)."""
        sess = self.register("--elevate", "ssh:qhost=1m")
        self.assertIn("qhost", self.admin("windows").stdout)

        def change(entry, old):
            body = {"session": sess["id"], "entry": entry, "replace": ["ssh", old]}
            code = f"import sys; sys.path.insert(0, {str(HERE / 'broker')!r}); import core; core.client('/scope/set', {body!r})"
            r = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        change(f"ssh:{ME}@qhost", f"{ME}@qhost")  # the same: nothing ends
        self.assertIn("qhost", self.admin("windows").stdout)
        change("ssh:other", f"{ME}@qhost")
        self.assertEqual(self.admin("windows").stdout, "")

    def test_nothing_outlives_the_session_or_the_broker(self):
        sess = self.register("--elevate", "ssh:qhost=1m")
        run = self.elevate(sess, "run", "ssh:qhost", "--", "sleep", "61.5")
        until(lambda: "1 open" in self.admin("windows").stdout)
        self.admin("unregister", sess["id"])
        self.finish(run, 124, 5)
        started, waiting = self.register("--elevate", "ssh:qhost=1m"), self.register("--elevate", "ssh:qhost=1m")
        run = self.elevate(started, "run", "ssh:qhost", "--", "sleep", "61.5")
        until(lambda: "1 open" in self.admin("windows").stdout)
        self.stop_broker()
        run.communicate(timeout=5)
        r = subprocess.run(["pgrep", "-fu", str(os.getuid()), "HostKeyAlias=target.*61.5"], capture_output=True, text=True)
        self.assertEqual(r.stdout, "")  # the broker's own ssh went with it
        self.start_broker()  # the sessions are back, what was approved isn't
        self.assertIn(started["id"], self.admin("sessions").stdout)
        self.assertEqual(self.admin("windows").stdout, "")
        subprocess.run(["ssh-add", "-q", self.tmp / "userkey"], env=dict(self.env, SSH_AUTH_SOCK=waiting["agent"]), check=True)
        for s in (started, waiting):
            self.assertIn("timed out", self.finish(self.elevate(s, "run", "ssh:qhost", "--", "id"), 1)[1])

    def test_the_ui(self):
        """apod broker ui in a terminal: w, the time edited, Enter; then x on it in the sessions view."""
        sess = self.register("--elevate", "ssh:qhost")
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe(sys.executable, [sys.executable, str(BROKER), "ui"], dict(self.env, TERM="xterm", LINES="40", COLUMNS="150"))
        self.addCleanup(os.waitpid, pid, 0)
        self.addCleanup(os.kill, pid, signal.SIGKILL)
        screen = []

        def read():
            try:
                for d in iter(lambda: os.read(fd, 65536), b""):
                    screen.append(d.decode(errors="replace"))
            except OSError:
                pass
        threading.Thread(target=read, daemon=True).start()
        shown = lambda text: until(lambda: text in "".join(screen), 8)
        p = self.elevate(sess, "request", "ssh:qhost", "--for", "20s", "--reason", "a look")
        shown("PRIVILEGED, any command")
        shown("the agent says: a look")
        os.write(fd, b"s")
        shown("it can't be allowed for the session")
        os.write(fd, b"w")
        shown("20s_")
        os.write(fd, b"\x7f\x7f\x7f45s\r")
        self.assertIn("approved for 45s", self.finish(p)[1])
        os.write(fd, b"2")
        shown("window   ssh:")
        os.write(fd, b"jjjj")  # down to it, past the session's scope
        time.sleep(0.5)
        os.write(fd, b"x")
        until(lambda: not self.admin("windows").stdout)
        self.assertIn("revoked by you", self.log())

    # --- the ways around ---

    def test_other_routes_are_refused(self):
        sess = self.register("--scope", "ssh:plain", "--scope", "ssh:qalias", "--elevate", "ssh:qhost=1m")
        q = str(self.ports["q"])
        # An ordinary host still works, and says nothing of the privileged one.
        self.assertEqual(self.finish(self.ssh(sess, "plain", "echo in"))[0], "in\n")
        # By the pod's own network, by a jump host, by an agent forwarded to another host: the broker
        # couldn't close those, so they're refused though a window is approved (and doesn't start).
        for args in (["-o", "ProxyCommand=none", "-p", q, "127.0.0.1", "true"],
                     ["-o", "ProxyCommand=none", "-o", "ProxyJump=none", "-p", q, "localhost", "true"],
                     ["-o", f"ProxyCommand=ssh -F {sess['conf']} -W 127.0.0.1:{q} plain", "-p", q, "127.0.0.1", "true"],
                     ["-A", "plain", f"ssh -o BatchMode=yes -o UserKnownHostsFile={self.tmp}/known_hosts -p {q} 127.0.0.1 true"]):
            self.finish(self.ssh(sess, *args), 255)
            self.assertIn("rejected", self.log().splitlines()[-2], args)
            self.assertIn("privileged target", self.log().splitlines()[-1], args)
        self.assertIn("not started", self.admin("windows").stdout)
        self.admin("revoke", self.admin("windows").stdout.split()[0])
        # By another of its names (in scope): it's the same host, and asks.
        p = self.ssh(sess, "qalias", "true")
        self.assertIn(f"ssh login as {ME} to qhost", self.pending())
        self.admin("deny", self.pending().split()[0])
        self.finish(p, 255)

    def test_a_host_key_the_host_doesnt_know(self):
        sess = self.register("--scope", "ssh:plain", "--scope", "ssh:qhost")
        (self.tmp / "known_hosts").write_text("".join(x + "\n" for x in self.known.splitlines()
                                                      if f":{self.ports['q']}" not in x))
        for args in (["-p", str(self.ports["q"]), "127.0.0.1"],):
            self.finish(self.ssh(sess, "-o", "ProxyCommand=none", "-o", "StrictHostKeyChecking=no",
                                 "-o", "UserKnownHostsFile=/dev/null", "-o", "GlobalKnownHostsFile=/dev/null", *args, "true"), 255)
            self.assertIn("could be the privileged target ssh:qhost", self.log().splitlines()[-1])
        self.assertIn("has no host key for qhost", self.register("--elevate", "ssh:qhost", fails=True))

    def test_a_wrong_config_refuses(self):
        sess = self.register("--scope", "ssh:plain")
        for bad, why in (('targets = "ssh:qhost"\n', "targets is a list"), ('targets = ["qhost"]\n', "no extension provides"),
                         ('targets = ["ssh:*"]\n', "one host by its name"), ('target = ["ssh:qhost"]\n', "has no key target"),
                         ('targets = ["ssh:qhost"]\nmax = "2d"\n', "isn't a time"), ('max = "25h"\n', "24h at most"),
                         ('max = 60\n', "isn't a time"), ('default = "2h"\nmax = "1h"\n', "is over max")):
            self.config(bad)
            self.assertIn(why, self.register("--scope", "ssh:plain", fails=True))
            self.finish(self.ssh(sess, "plain", "true"), 255)
            self.assertIn(why, self.log())
        self.config(None)
        self.assertEqual(self.finish(self.ssh(sess, "plain", "echo in"))[0], "in\n")

    def test_launch_and_saved_approvals(self):
        for arg, why in (("ssh:plain", "isn't a privileged target"), ("ssh:qhost=", "isn't a time"), ("ssh:qhost=2m", "over the longest"),
                         ("ssh:qhost=20", "isn't a time"), ("qhost", "a target is ssh:"), ("gh:o/r=1m", "a target is ssh:")):
            err = self.register("--elevate", arg, fails=True)
            self.assertIn(why, err)
            self.assertIn(f"--elevate {arg}: ", err)
        self.assertIn("--elevate needs the broker's ssh extension",
                      self.register("--elevate", "ssh:qhost", toml="[ssh]\nenabled = false\n", fails=True))
        g = self.tmp / "state/broker/grants.json"
        g.write_text(json.dumps({"identities": {"test": {"allow": [], "scope": ["ssh:qhost", "ssh:plain"]}}}))
        sess = self.register(toml='[elevate]\ntargets = []\n')
        self.assertIn("ssh:qhost is a privileged target", sess["stderr"])
        self.assertIn("[elevate] is ignored there", sess["stderr"])
        self.assertEqual([s for s in sess["scope"] if s.startswith("ssh:")], ["ssh:plain"])
        # Out of scope, the connection asks first, as any does; it can't be saved for the identity.
        p = self.ssh(sess, "-p", str(self.ports["q"]), "qhost", "true")
        eid = self.pending().split()[0]
        self.assertIn("nothing is saved for it", self.admin("allow", eid, "--identity").stderr)
        self.admin("deny", eid)
        self.finish(p, 255)
        # deny in the identity: not even asked.
        sess = self.register("--scope", "ssh:qhost", toml='deny = ["ssh:elevate"]\n')
        self.assertIn("never allowed", self.finish(self.elevate(sess, "run", "ssh:qhost", "--", "id"), 1)[1])
        self.finish(self.ssh(sess, "qhost", "true"), 255)

    def test_a_key_that_isnt_loaded(self):
        sess = self.register("--elevate", "ssh:qhost")
        subprocess.run(["ssh-add", "-q", "-D"], env=dict(self.env, SSH_AUTH_SOCK=sess["agent"]), check=True)
        self.assertIn("apod broker keys", self.finish(self.elevate(sess, "run", "ssh:qhost", "--", "id"), 1)[1])
        self.assertIn("BLOCKED", self.admin("pending").stdout)


class ElevateUnitTest(unittest.TestCase):
    """elevate.py alone, with a clock of the test's own."""

    @classmethod
    def setUpClass(cls):
        import core
        import elevate
        cls.core, cls.m = core, elevate

    def setUp(self):
        self.clock = 1000.0
        self.tmp = tempfile.mkdtemp(prefix="apod-elu-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sess = self.core.Session({"id": "unit", "identity": "t"})
        for p in (mock.patch.object(self.m, "boottime", lambda: self.clock), mock.patch.object(self.m, "watch", lambda: None),
                  mock.patch.object(self.core, "LOGF", Path(self.tmp) / "log"), mock.patch.dict(self.core.SESSIONS, unit=self.sess),
                  mock.patch.object(self.m, "CONNS", {}), mock.patch.object(self.m, "WINDOWS", {})):
            p.start()
            self.addCleanup(p.stop)

    def conn(self):
        srv = socket.create_server(("127.0.0.1", 0))
        up = socket.create_connection(srv.getsockname())
        far = srv.accept()[0]
        srv.close()
        pod, shim = socket.socketpair()
        for s in (up, far, pod, shim):
            s.settimeout(5)
            self.addCleanup(s.close)
        return self.m.carry(self.sess, "127.0.0.1", up.getpeername()[1], pod, up), far, shim

    def test_a_deadline_passed_asleep(self):
        """The clock jumps over the deadline (the machine slept): both ends of the connection close at the
        next look, and nothing sent in between goes through."""
        self.assertGreaterEqual(time.clock_gettime(time.CLOCK_BOOTTIME), time.monotonic() - 1)
        c, far, shim = self.conn()
        w = self.m.open_window(self.sess, "root@q", 600, "test")
        self.assertTrue(self.m.attach(w, c))
        self.clock += 500
        self.m.tick()
        self.assertFalse(c.closed or c.expired())
        self.clock += 41
        self.m.tick()
        self.assertIn("ends in 59s", c.notices.get_nowait())
        self.clock += 8 * 3600
        self.assertTrue(c.expired())
        self.m.tick()
        self.assertEqual((far.recv(1), shim.recv(1)), (b"", b""))
        self.assertIsNone(self.m.current(self.sess, ["root@q"]))
        self.assertFalse(self.m.attach(w, self.conn()[0]))

    def test_a_connection_without_a_login_is_closed(self):
        """A privileged host reached with a key of the pod's own: not for longer than a login takes."""
        s = self.m.Settings([self.m.Mark("root@q")])
        c, far, _ = self.conn()
        other = self.conn()[0]
        here = lambda name: (c.addr, c.port, [], None)
        with mock.patch.object(self.m, "settings", lambda: s), mock.patch.object(self.m.sshhost, "resolve", here), \
                mock.patch.object(self.m.sshhost, "lookup_keys", lambda n: set()):
            self.m.tick()
            self.assertFalse(c.closed)
            self.clock += self.core.ASK_TIMEOUT + 31
            self.m.tick()
        self.assertTrue(c.closed)
        self.assertEqual(far.recv(1), b"")
        self.assertFalse(other.closed)

    def test_a_pod_that_doesnt_read_doesnt_hold_up_the_deadline(self):
        """A run whose answer nobody reads blocks its own notices only."""
        stuck = threading.Event()
        self.addCleanup(stuck.set)
        p = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        w = self.m.open_window(self.sess, "root@q", 600, "test")
        run = self.m.Run(self.sess.id, p, self.clock + 9000, w, lambda text: stuck.wait(30))
        self.assertTrue(self.m.attach(w, run))
        self.clock += 599
        t = threading.Thread(target=self.m.tick, daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.clock += 2
        self.m.tick()
        self.assertEqual(p.wait(5), -signal.SIGKILL)

    def test_only_a_signed_login_counts(self):
        """One the scope doesn't let through leaves the connection to be closed as one without a login."""
        c = self.conn()[0]
        c.kex.hostkey, c.kex.sig = b"KEY", b"SIG"
        s = self.m.Settings([self.m.Mark("admin@q")])
        with mock.patch.object(self.m, "settings", lambda: s), \
                mock.patch.object(self.m.sshhost, "resolve", lambda n: (c.addr, c.port, [], None)), \
                mock.patch.object(self.m.sshhost, "lookup_keys", lambda n: {b"KEY"}), \
                mock.patch.object(self.m.sshhost, "known_blob", lambda b, files=(): True):
            self.assertIsNone(self.m.login(self.sess, "bob", [b"KEY"], b"SIG"))
        self.assertFalse(c.login)
        self.m.signed(self.sess, b"KEY", b"other")
        self.assertFalse(c.login)
        self.m.signed(self.sess, b"KEY", b"SIG")
        self.assertTrue(c.login)

    def test_scope_removed_ends_the_window(self):
        """Whatever the case of the host's name in config.toml."""
        self.m.open_window(self.sess, "root@Q", 600, "test")
        self.m.scope_removed(self.sess.id, "root@other")
        self.assertEqual(len(self.m.WINDOWS), 1)
        self.m.scope_removed(self.sess.id, "root@Q")
        self.assertEqual(len(self.m.WINDOWS), 0)

    def test_who_is_privileged(self):
        """[elevate] names one user on q: so is root there, whatever sshd drops from the name; another
        user isn't, but one connection approved for one isn't for the other."""
        m, asked = self.m, []
        s = m.Settings([m.Mark("admin@q")], 60, 600)

        def ask(sess, req, info, waiting=None):
            asked.append(info["target"])
            return "window", 60, {}
        for p in (mock.patch.object(m, "settings", lambda: s), mock.patch.object(m, "ask", ask),
                  mock.patch.object(m, "denied", lambda sess: False),
                  mock.patch.object(m.sshhost, "resolve", lambda n: ("127.0.0.1", port[0], [], None)),
                  mock.patch.object(m.sshhost, "lookup_keys", lambda n: {b"KEY"} if n == "q" else set()),
                  mock.patch.object(m.sshhost, "known_blob", lambda b, files=(): b in (b"KEY", b"OTHER"))):
            p.start()
            self.addCleanup(p.stop)
        port = [0]
        for i, (user, target) in enumerate((("root", "root@q"), ("root:x", "root@q"), ("ROOT", "root@q"), ("root/r", "root@q"),
                                            ("root:\\xff", "root@q"), ("admin", "admin@q"), ("admin:", "admin@q"))):
            m.WINDOWS.clear()
            asked.clear()
            c = self.conn()[0]
            port[0], c.kex.hostkey, c.kex.sig = c.port, b"KEY", b"SIG%d" % i
            self.assertIs(m.login(self.sess, user, [b"KEY"], b"SIG%d" % i), True)
            self.assertEqual(asked, [target], user)
            self.assertIs(c.window.target == target, True)
        self.assertTrue(m.login(self.sess, "root", [b"KEY"], b"SIG6"))  # over admin's connection: asks for itself
        self.assertEqual(asked, ["admin@q", "root@q"])
        self.assertEqual(sum(c in w.uses for w in m.WINDOWS.values()), 2)
        asked.clear()
        self.assertIsNone(m.login(self.sess, "bob", [b"KEY"], b"SIG6"))
        self.assertIsNone(m.login(self.sess, "root", [b"OTHER"], b"x"))
        # Not over a connection the broker carries, through a forwarded agent, to a key nobody knows.
        for hops, sig in (([b"KEY"], b"other"), ([b"OTHER", b"KEY"], b"SIG6"), ([b"KEY", b"OTHER"], b"x"), ([b"NEW"], b"x")):
            self.assertIs(m.login(self.sess, "root", hops, sig), False)
        self.assertEqual(asked, [])
        # A connection somewhere else that shows q's key (a relay): not q's address.
        port[0] = 1
        self.assertIs(m.login(self.sess, "root", [b"KEY"], b"SIG6"), False)

    def test_the_users_case_is_kept(self):
        """Bob isn't bob to sshd, though both are privileged here."""
        m = self.m
        s = m.Settings([m.Mark("Bob@q"), m.Mark("fatso")])
        with mock.patch.object(m.sshhost, "lookup_keys", lambda n: set()), \
                mock.patch.object(m.sshhost, "resolve", lambda n: (n, 22, [], None)), \
                mock.patch.object(self.core, "parse_scope", lambda e: ("ssh", e.removeprefix("ssh:"), None)):
            self.assertEqual([m.find(t, s)[0] for t in ("ssh:Bob@q", "ssh:bob@q", "ssh:q", "ssh:ROOT@q", "ssh:Al@fatso")],
                             ["Bob@q", "Bob@q", "Bob@q", "root@q", "Al@fatso"])
            cmd = m.ssh_command("Bob", s.marks[0], [], [], self.tmp)
        self.assertEqual(cmd[cmd.index("-l") + 1], "Bob")
        w = m.open_window(self.sess, "Bob@q", 60, "test")
        self.assertIs(m.current(self.sess, ["bob@q"]), w)
        m.ADVANCE["unit"] = {"Al@fatso": (1, 60)}
        self.addCleanup(m.ADVANCE.pop, "unit", None)
        self.assertEqual(m.current(self.sess, ["al@fatso"]).target, "Al@fatso")

    def test_deny_covers_connections_too(self):
        for a in ("ssh:elevate", "ssh:login", "ssh:connect", "ssh:*"):
            self.sess.extra["deny"] = [a]
            self.assertTrue(self.m.denied(self.sess), a)
        self.sess.extra["deny"] = ["gh:*"]
        self.assertFalse(self.m.denied(self.sess))

    def test_key_exchange_reader(self):
        st = lambda b: struct.pack(">I", len(b)) + b
        pkt = lambda p: struct.pack(">IB", len(p) + 5, 4) + p + b"\0" * 4
        stream = b"hello\r\nSSH-2.0-x\r\n" + pkt(b"\x14" + b"k" * 30) + pkt(b"\x1f" + st(b"p") + st(b"g")) + \
            pkt(b"\x21" + st(b"HOSTKEY") + st(b"f") + st(b"SIG")) + pkt(b"\x15") + os.urandom(100)
        for step in (1, 7, len(stream)):
            k = self.m.KexWatch()
            for i in range(0, len(stream), step):
                k.feed(stream[i:i + step])
            self.assertEqual((k.hostkey, k.sig, k.done), (b"HOSTKEY", b"SIG", True))
        for junk in (b"SSH-2.0-x\n" + b"\xff" * 100, b"SSH-2.0-x\n" + pkt(b"\x15") + pkt(b"\x1f" + st(b"a") * 3), b"x" * 300000):
            k = self.m.KexWatch()
            k.feed(junk)
            self.assertEqual((k.sig, k.done), (None, True))

    def test_times_and_text(self):
        m = self.m
        self.assertEqual([m.parse_time(t) for t in ("45s", "30m", "1h30m", "4h")], [45, 1800, 5400, 14400])
        for bad in ("", "0", "30", "0m", "-5m", "1d", "5m ", "1.5h", "٣m", "m", None, 30, True):
            self.assertRaises(self.core.BrokerError, m.parse_time, bad)
        self.assertEqual([m.fmt_secs(n) for n in (0, 59, 60, 5400, 14400)], ["0s", "59s", "1m", "1h30m", "4h"])
        # Nothing the user can't see: controls, direction marks, zero-width characters.
        self.assertEqual(m.show_arg("a\x1b[1A\u202e\u200b'\\"), "$'a\\x1b[1A\\u202e\\u200b\\'\\\\'")
        self.assertEqual(m.show_arg("a b"), "'a b'")
        # Nor what takes no column or two: it would push the rest of a line out of the UI.
        self.assertEqual(m.show_arg("\u6f22e\u0301\u3164\u2800\u00e9"), "$'\\u6f22e\\u0301\\u3164\\u2800\u00e9'")
        args = ["", "'", "''", "a'b", "\\", "\\'", "$(id)", "!x", "~", "=ls", "a\nb", "é", "-n", "{a,b}"]
        for sh in filter(shutil.which, ("sh", "bash", "zsh", "dash", "ksh")):
            r = subprocess.run([sh, "-c", m.quote_remote([sys.executable, "-c", "import sys; print(ascii(sys.argv[1:]))", *args])],
                               capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), ascii(args), sh)

    def test_ui(self):
        import tui
        ev = {"id": 5, "session": "unit", "identity": "t", "project": "/p", "decision": "pending", "ts": self.core.now(), "missing": [],
              "out": [], "actions": ["ssh:elevate"], "targets": [["ssh", "root@q"]], "request": "run as root on q: reboot", "reason": "x",
              "elevate": {"kind": "run", "target": "root@q", "user": "root", "host": "q", "seconds": 1800, "max": 14400,
                          "command": "reboot", "timeout": 600, "why": "it's stuck"}}
        st = {"sessions": [], "ask_timeout": 90}
        lines = tui.tui_detail_lines(ev, st)
        self.assertIn("command: reboot", lines)
        self.assertIn("the agent says: it's stuck", lines)
        keys = [k for k, _ in tui.tui_buttons("requests", ev)]
        self.assertEqual([k for k in keys if k in "aswp"], ["a", "w"])
        ev["elevate"]["kind"] = "window"
        self.assertNotIn("a", [k for k, _ in tui.tui_buttons("requests", ev)])
        self.assertFalse(tui.can_grant(dict(ev, decision="timed out")))
        s = {"id": "unit", "identity": "t", "project": "/p", "scope": {}, "grants": {"actions": [], "unscoped": []}}
        w = {"id": 9, "session": "unit", "target": "root@q", "seconds": 1800, "left": 60, "open": 2, "started": True}
        rows = tui.tui_sections("sessions", {"sessions": [s], "windows": [w]})[0][1]
        row = next(r for r in rows if r[0] == ("w", 9))
        self.assertIn("1m left of 30m, 2 open", row[1])
        self.assertEqual(tui.tui_buttons("sessions", row[3])[0], ("x", "Revoke"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
