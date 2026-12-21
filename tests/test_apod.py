#!/usr/bin/env python3
"""Tests for the `apod` launcher (bash) with a stub `podman` that records its arguments, in
throwaway folders under tmp/ (never your real ones): the legacy layout (APOD_ROOT) or the new one
(APOD_CONFIG_DIR, APOD_DATA_DIR, APOD_STATE_DIR, APOD_RUNTIME_DIR).

The regression test: a set of identities in the old file formats (env, mounts, image, network,
volumes, connectors, github, ssh-key, broker.toml) must launch with the podman command line
recorded in tests/golden/ before profile.toml existed, both as they are and after `apod migrate`
turned them into profile.toml; and so must the same identities in the new layout. There, the folder
names are mapped to the legacy ones before the comparison (an identity's home, the work logs, the
broker's session folders), and a per-run ssh-agent's socket is mounted alone, where the legacy
layout mounts <identity>/agent/.

The comparison treats `--env-file F` as the `-e K=V` lines of F, and sorts the `-e` options: apod
passes an identity's environment and git identity as `-e` options now, not as an --env-file.

Run: python3 tests/test_apod.py   (RECORD=1 rewrites tests/golden/, from the apod you started from only; KEEP=1 keeps the
temp dir; APOD_TEST_TMP=DIR puts it there instead of tmp/, when the checkout's path is too long for the legacy layout's
unix sockets)
"""
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import socketserver
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

# git in the tests never uses your identity or git config. In an apod pod they come in through
# GIT_CONFIG_* and GIT_COMMITTER_*, and would sign the tests' commits through your broker (asking
# you on the host).
for k in [k for k in os.environ if k.startswith(("GIT_CONFIG", "GIT_AUTHOR_", "GIT_COMMITTER_"))]:
    del os.environ[k]
os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "broker"))
import paths  # noqa: E402 (where apod's files are)

APOD = HERE / "apod"
LAYOUT_VARS = ("APOD_ROOT", "APOD_CONFIG_DIR", "APOD_DATA_DIR", "APOD_STATE_DIR", "APOD_RUNTIME_DIR",
               "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR")
GOLDEN = HERE / "tests/golden"
RECORD = bool(os.environ.get("RECORD"))

STUB_PODMAN = textwrap.dedent("""\
    #!/usr/bin/env bash
    # Records `podman run` arguments, one per line, to $STUB_LOG.
    case $1 in
      secret)
        case $2 in
          exists) [[ " $STUB_SECRETS " == *" $3 "* ]]; exit ;;
          ls) for s in $STUB_SECRETS; do echo "$s"; done; exit 0 ;;
        esac ;;
      run) { printf 'podman'; printf '\\n%s' "$@"; printf '\\n--end--\\n'; } >> "$STUB_LOG"
           # STUB_SESSIONS: the broker's saved sessions while the pod runs, to $STUB_DIR/sessions.snap.
           [ -z "${STUB_SESSIONS:-}" ] || cat "$STUB_SESSIONS"/*.json > "$STUB_DIR/sessions.snap"
           # STUB_ENV_SEEN: whether the variable it names reached podman, to $STUB_DIR/env-seen.
           [ -z "${STUB_ENV_SEEN:-}" ] || { [ -n "${!STUB_ENV_SEEN+x}" ] && echo yes || echo no; } > "$STUB_DIR/env-seen"
           # STUB_HOOK_EVENTS: a file of hook inputs (JSON lines), given in turn to Claude's SessionStart
           # hook from --settings, as Claude in the pod would, with the work log at its host folder.
           # STUB_KILL_PARENT: send that signal to apod, then run until stopped.
           [ -z "${STUB_KILL_PARENT:-}" ] || { kill -s "$STUB_KILL_PARENT" "$PPID"; exec sleep 20; }
           if [ -n "${STUB_HOOK_EVENTS:-}" ]; then
             prev=; settings=; wl=
             for a in "$@"; do
               [ "$prev" != --settings ] || settings=$a
               case $a in *:/run/apod-worklog|*:/run/apod-worklog:*) wl=${a%%:/run/apod-worklog*} ;; esac
               prev=$a
             done
             h=$(jq -r '.hooks.SessionStart[0].hooks[0].command' <<< "$settings")
             h=${h//"/run/apod-worklog"/$wl}
             while IFS= read -r ev; do printf '%s' "$ev" | sh -c "$h"; sleep 0.6; done < "$STUB_HOOK_EVENTS"
           fi
           exit "${STUB_EXIT:-0}" ;;
      build) { printf 'podman'; printf '\\n%s' "$@"; printf '\\n--end--\\n'; } >> "$STUB_LOG"
             [ -z "${STUB_FAIL_BUILD:-}" ] || [[ " $* " != *" -t $STUB_FAIL_BUILD "* ]]; exit ;;
      ps) [ -z "${STUB_PS:-}" ] || echo "$STUB_PS"; exit 0 ;;
      inspect) [ -z "${STUB_INSPECT:-}" ] || echo "$STUB_INSPECT"; exit 0 ;;
    esac
    exit 0
""")
STUB_UUIDGEN = textwrap.dedent("""\
    #!/usr/bin/env bash
    f=$STUB_DIR/uuid-count; n=$(( $(cat "$f" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$f"
    printf '00000000-0000-4000-8000-%012d\\n' "$n"
""")
STUB_GH = textwrap.dedent("""\
    #!/usr/bin/env bash
    if [ "$1 $2" = "auth token" ]; then echo tok-test; exit 0; fi
    if [ "$1 $2" = "api user" ]; then echo octo; exit 0; fi
    exit 0
""")


def env_file_pairs(path):
    """What apod's loader makes of an old env file: KEY=VALUE lines, outer quotes stripped."""
    pairs = []
    for line in Path(path).read_text().splitlines():
        k, eq, v = line.strip().partition("=")
        if eq and not k.startswith("#"):
            pairs.append(f"{k.strip()}={v.strip().strip(chr(39) + chr(34))}")
    return pairs


class Launcher:
    """What the tests of the launcher share: throwaway apod folders (LAYOUT: "legacy", APOD_ROOT;
    "xdg", the new layout) with identities (made by the subclass's make_identities), the stub
    programs, and launch() with the podman arguments."""
    LAYOUT = "legacy"
    # The new layout's folder names, mapped to the legacy ones that tests/golden/ has.
    TO_LEGACY = [(r"@TMP@/data/identities/([^/:\n]+)/home", r"@TMP@/apod/\1/home"),
                 (r"@TMP@/data/worklog/", "@TMP@/apod/worklog/"),
                 (r"@RUN@/sessions/", "@TMP@/apod/broker/sessions/"),
                 (r"@RUN@/ssh-([^/:\n]+)-@PID@\.sock:@RUN@/ssh-\1-@PID@\.sock", r"@TMP@/apod/\1/agent:@TMP@/apod/\1/agent"),
                 (r"SSH_AUTH_SOCK=@RUN@/ssh-([^/:\n]+)-@PID@\.sock", r"SSH_AUTH_SOCK=@TMP@/apod/\1/agent/ssh-@PID@.sock")]

    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get("APOD_TEST_TMP") or HERE / "tmp")  # short enough for unix socket paths
        base.mkdir(exist_ok=True)
        cls.tmp = Path(tempfile.mkdtemp(dir=base, prefix="apod-test-"))
        cls.addClassCleanup(lambda: None if os.environ.get("KEEP") else shutil.rmtree(cls.tmp, ignore_errors=True))
        cls.root = cls.tmp / "apod"  # the legacy layout's folder
        cls.rundir = Path(tempfile.mkdtemp(prefix="apod-run-"))  # the new layout's runtime folder: short, 0700
        cls.addClassCleanup(lambda: None if os.environ.get("KEEP") else shutil.rmtree(cls.rundir, ignore_errors=True))
        if cls.LAYOUT == "legacy":
            cls.root.mkdir()
            cls.layout_env = {"APOD_ROOT": str(cls.root)}
        else:
            cls.layout_env = {"APOD_CONFIG_DIR": str(cls.tmp / "config"), "APOD_DATA_DIR": str(cls.tmp / "data"),
                              "APOD_STATE_DIR": str(cls.tmp / "state"), "APOD_RUNTIME_DIR": str(cls.rundir)}
        cls.home = cls.tmp / "home"
        cls.home.mkdir()
        (cls.home / ".gitconfig").write_text("[user]\n\tname = Host User\n\temail = host@example.com\n")
        cls.bin = cls.tmp / "bin"
        cls.bin.mkdir()
        for name, text in (("podman", STUB_PODMAN), ("uuidgen", STUB_UUIDGEN), ("gh", STUB_GH)):
            (cls.bin / name).write_text(text)
            (cls.bin / name).chmod(0o755)
        cls.log = cls.tmp / "podman.log"
        cls.log.write_text("")
        cls.proj = cls.tmp / "proj"
        (cls.proj).mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", cls.proj], check=True)
        subprocess.run(["git", "-C", cls.proj, "remote", "add", "origin", "git@github.com:acme/widget.git"], check=True)
        # Things to mount: not under tmp/, which may be inside the checkout, a mount the guard refuses.
        cls.m = Path(tempfile.mkdtemp(prefix="apod-mounts-"))
        cls.addClassCleanup(lambda: None if os.environ.get("KEEP") else shutil.rmtree(cls.m, ignore_errors=True))
        for d in ("ro1", "rw1", "cli-ro", "cli-rw", "more", "shared"):
            (cls.m / d).mkdir(parents=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", cls.tmp / "key"], check=True)
        cls.env = dict({k: v for k, v in os.environ.items() if k not in LAYOUT_VARS}, **cls.layout_env,
                       HOME=str(cls.home), STUB_DIR=str(cls.tmp),
                       STUB_LOG=str(cls.log), STUB_SECRETS="gh-plain gh-other", NO_COLOR="1",
                       APOD_BROKER_ASK_TIMEOUT="3", PATH=f"{cls.bin}:{os.environ['PATH']}")
        cls.P = paths.Layout(cls.env)
        for k in list(cls.env):
            if k in ("GH_REPO", "SSH_AUTH_SOCK", "HERDR_PANE_ID", "HERDR_SOCKET_PATH", "HC_SCOPE", "HC_TERMINAL_ID", "APOD_IMAGE",
                     "OSC7577_TOKEN", "APOD_OSC7577") or k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG")):
                cls.env.pop(k)
        cls.addClassCleanup(lambda: subprocess.run([sys.executable, HERE / "apod-broker", "stop"], env=cls.env,
                                                   capture_output=True))
        cls.make_identities()

    # -- identities ---------------------------------------------------------------------------

    @classmethod
    def identity(cls, name, **files):
        """An identity in the old files, in the legacy folder (the legacy layout's only)."""
        d = cls.root / name
        (d / "home").mkdir(parents=True)
        for f, text in files.items():
            (d / {"broker_toml": "broker.toml"}.get(f, f.replace("_", "-"))).write_text(textwrap.dedent(text))
        return d

    @classmethod
    def toml_identity(cls, name, text, **files):
        """An identity in a profile.toml: <root>/NAME/profile.toml, or identities/NAME.toml."""
        p = cls.P.identity(name)
        Path(p["home"]).mkdir(parents=True)
        Path(p["file"]).parent.mkdir(parents=True, exist_ok=True)
        Path(p["file"]).write_text(textwrap.dedent(text))
        return Path(p["dir"] or p["file"])

    @classmethod
    def make_identities(cls):
        raise NotImplementedError

    @classmethod
    def make_old_identities(cls):
        m, key = cls.m, cls.tmp / "key"
        # No broker: a token secret, quoted env values, every optional file.
        cls.identity("plain",
                    env=f"""\
                        GIT_AUTHOR_NAME="Bot Agent"
                        GIT_AUTHOR_EMAIL=bot@example.com
                        # a comment
                        SOME_VAR='a b'
                        PLAIN=value
                        """,
                    mounts=f"""\
                        # extra mounts
                        {m}/ro1
                        rw {m}/rw1
                        {m}/missing
                        """,
                    image="myimage\n", network="host\n",
                    volumes="# volumes\napod-plain-nix /nix\n",
                    connectors="# connectors\ngdoc, todoist\n")
        cls.identity("tokenother", github="other\n")
        cls.identity("notoken")
        cls.identity("sshkey", ssh_key=f"{key}\n", ssh_confirm="")
        # The broker: its role, scope, allow and deny, the GitHub account; the identity in env.
        cls.identity("brk",
                    broker_toml="""\
                        role = "dev"
                        scope = ["gh:acme/*"]
                        allow = ["clipboard:image"]
                        deny = ["gh:pr merge"]

                        [gh]
                        user = "agentbot"
                        """,
                    env="GIT_AUTHOR_NAME=Agent\nGIT_AUTHOR_EMAIL=agent@example.com\nGIT_COMMITTER_NAME=Committer\n"
                        "GIT_COMMITTER_EMAIL=committer@example.com\n",
                    mounts=f"{m}/ro1\nrw {m}/rw1\n",
                    image="brkimage\n")
        # The broker, with the identity from the host's git config; a token file the broker ignores;
        # an ssh-key file that the broker's ssh extension doesn't replace.
        cls.identity("brkhost", broker_toml='[gh]\nuser = "agentbot"\n', github="other\n", ssh_key=f"{key}\n")

    # -- running apod ---------------------------------------------------------------------

    def launch(self, identity, *args, expect=0, extra_env=None, proj=None, stdin=subprocess.DEVNULL):
        """Run apod; returns (podman argv groups, stderr). The podman log is the stub's."""
        self.log.write_text("")
        (self.tmp / "uuid-count").unlink(missing_ok=True)  # the same ids in every launch
        env = dict(self.env, **(extra_env or {}))
        r = subprocess.run([APOD, identity, *args, str(proj or self.proj)], env=env, stdin=stdin,
                           capture_output=True, text=True, timeout=120, cwd=self.tmp)
        self.assertEqual(r.returncode, expect, r.stderr)
        return self.argv(), r.stderr

    def argv(self):
        """The recorded `podman run` arguments, normalised: paths of this test replaced, process
        ids dropped, `--env-file F` expanded to `-e` options, and the `-e` options sorted."""
        text = self.log.read_text()
        if not text:
            return []
        args = text.split("\n--end--\n")[0].split("\n")[1:]
        out, envs, i = [], [], 0
        while i < len(args):
            a = args[i]
            if a == "--env-file":
                envs += env_file_pairs(args[i + 1])
                i += 2
            elif a == "-e":
                envs.append(args[i + 1])
                i += 2
            else:
                out.append(a)
                i += 1
        out += [f"-e {e}" for e in sorted(envs)]
        text = "\n".join(out)
        text = text.replace(str(self.m), "@TMP@/mounts")
        for real, name in ((self.rundir, "@RUN@"), (self.tmp, "@TMP@"), (HERE, "@REPO@")):
            text = text.replace(str(real), name)
        text = re.sub(r"(apod-[A-Za-z0-9._-]+-proj)-\d+", r"\1-@PID@", text)
        text = re.sub(r"ssh-\d+\.sock", "ssh-@PID@.sock", text)
        text = re.sub(r"ssh-([A-Za-z0-9._-]+)-\d+\.sock", r"ssh-\1-@PID@.sock", text)
        if self.LAYOUT != "legacy":
            for pat, rep in self.TO_LEGACY:
                text = re.sub(pat, rep, text)
        return text.split("\n")

    def check_golden(self, name, argv):
        f = GOLDEN / f"{name}.argv"
        if RECORD:
            GOLDEN.mkdir(exist_ok=True)
            f.write_text("\n".join(argv) + "\n")
            return
        self.assertEqual("\n".join(argv) + "\n", f.read_text(), f"podman arguments of {name} changed")

    def broker_note(self):
        """The broker's role ("" for none) and its gh: scope entries, in the agent's note (but
        gh:@public, which every pod has)."""
        raw = self.log.read_text()
        role = re.search(r"apod broker: role ([^\s,.]+)", raw)
        scope = re.search(r"Scope \(the repositories[^)]*\), each entry at its level \([^)]*\): (.*)\.\n", raw).group(1)
        return (role.group(1) if role else "",
                [e.split(" ")[0] for e in scope.split(", ") if e.startswith("gh:") and not e.startswith("gh:@public ")])

    def test_identities_listing(self):
        """apod identities: the same answer whichever way an identity is written."""
        if "plain" not in self.P.identity_names():
            self.skipTest("no identities")
        r = subprocess.run([APOD, "identities"], env=self.env, cwd=self.tmp, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = {l.split()[0]: " ".join(l.split()[1:]) for l in r.stdout.splitlines() if l.startswith(("plain", "tokenother", "notoken", "sshkey", "brk"))}
        self.assertEqual(rows, {
            "plain": "token: set google: no broker: -", "tokenother": "token: gh-other google: no broker: -",
            "notoken": "token: - google: no broker: -", "sshkey": "token: - google: no broker: -",
            "brk": "token: - google: no broker: dev", "brkhost": "token: unused google: no broker: -"})
        self.assertNotIn("no identity launches with", r.stdout)

    # (golden name, identity, apod options, extra env). Options with paths use @M@ for the mounts dir.
    CASES = [
        ("plain", "plain", [], {}),
        ("plain-cli-mounts", "plain", ["--ro", "@M@/cli-ro", "--rw", "@M@/cli-rw", "--rw", "@M@/ro1", "-i", "other-img", "-c", "todoist"], {}),
        ("plain-role-flag", "plain", ["--role", "dev", "--gh-user", "bot", "--scope", "gh:acme/widget"], {}),
        ("tokenother", "tokenother", [], {}),
        ("notoken", "notoken", [], {}),
        ("sshkey", "sshkey", ["-a", "bash"], {}),
        ("brk", "brk", [], {}),
        ("brk-no-broker", "brk", ["--no-broker"], {}),
        ("brkhost", "brkhost", [], {}),
    ]

    def run_cases(self, label):
        for name, identity, opts, extra in self.CASES:
            with self.subTest(case=name, phase=label):
                argv, _ = self.launch(identity, *[o.replace("@M@", str(self.m)) for o in opts], extra_env=extra)
                self.check_golden(name, argv)



class OldFilesTest(Launcher, unittest.TestCase):
    """Identities in the old files: broker.toml, env, mounts, image, ... Same command lines as ever."""

    @classmethod
    def make_identities(cls):
        cls.make_old_identities()

    def test_old_identities_launch_as_before(self):
        self.run_cases("old files")

    def test_presets_need_the_new_layout(self):
        self.log.write_text("")
        r = subprocess.run([APOD, "plain", "-p", "tools", str(self.proj)], env=self.env, cwd=self.tmp,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("preset tools: presets are in the new layout only (apod migrate --layout)", r.stderr)
        self.assertEqual(self.log.read_text(), "", "no pod")
        r = subprocess.run([APOD, "presets"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("presets are in the new layout only", r.stderr)

    def test_old_files_are_announced(self):
        _, err = self.launch("plain")
        self.assertEqual(err.count("apod: legacy layout: apod migrate --layout, then unset APOD_ROOT"), 1, err)
        self.assertIn("apod: plain: old identity files (env, mounts, image, network, volumes, connectors): apod migrate plain", err)
        _, err = self.launch("brk")  # the broker's session says it
        self.assertIn("apod broker: brk: old identity files (broker.toml, env, mounts, image): apod migrate brk", err)

    def test_mounts_that_expose_apods_files_are_refused(self):
        for opts in (["--rw", str(self.root)], ["--ro", str(self.root / "plain")], ["--ro", str(self.root.parent)],
                     ["--rw", str(HERE)], ["--ro", str(self.root / "worklog/../broker")]):
            self.log.write_text("")
            r = subprocess.run([APOD, "plain", *opts, str(self.proj)], env=self.env, cwd=self.tmp,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, opts)
            self.assertIn("is refused", r.stderr)
            self.assertEqual(self.log.read_text(), "", "no pod")
        # The worklog, read-only, is fine.
        (self.root / "worklog").mkdir(exist_ok=True)
        argv, _ = self.launch("plain", "--ro", str(self.root / "worklog"))
        self.assertIn("@TMP@/apod/worklog:@TMP@/apod/worklog:ro,z", argv)
        # So is an identity's own mount list.
        (self.root / "plain/mounts").write_text(f"rw {self.root}\n")
        r = subprocess.run([APOD, "plain", str(self.proj)], env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"{self.root}/plain/mounts: rw mount {self.root} is refused", r.stderr)
        (self.root / "plain/mounts").write_text(f"{self.m}/ro1\nrw {self.m}/rw1\n{self.m}/missing\n")

    def test_a_project_in_apods_folder_is_refused(self):
        for proj in (self.root, self.root / "plain", self.root / "broker", self.root.parent):
            self.log.write_text("")
            r = subprocess.run([APOD, "plain", str(proj)], env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, proj)
            self.assertIn(f"the project {proj} is refused: it ", r.stderr)
            self.assertEqual(self.log.read_text(), "", "no pod")

    def test_python_3_11_is_required(self):
        old = self.tmp / "oldbin"
        old.mkdir()
        (old / "python3").write_text("#!/bin/sh\ncase $1 in --version) echo Python 3.9.2 ;; *) exit 1 ;; esac\n")
        (old / "python3").chmod(0o755)
        self.log.write_text("")
        for args in (["plain"], ["identities"], ["new", "x"], ["migrate", "--all"]):
            r = subprocess.run([APOD, *args, str(self.proj)] if args[0] == "plain" else [APOD, *args],
                               env=dict(self.env, PATH=f"{old}:{self.env['PATH']}"), cwd=self.tmp,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("Python 3.11 or newer is required to read identities (python3 here: Python 3.9.2)", r.stderr)
        self.assertEqual(self.log.read_text(), "")  # no pod

    def test_a_broken_identity_stops_the_launch(self):
        self.identity("broken")
        (self.root / "broken/profile.toml").write_text('[gh]\nuser = "x"\nscope = ["gh:a/b"]\n')
        r = subprocess.run([APOD, "broken", str(self.proj)], env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("[gh] has scope = ...: move it above the first [table]", r.stderr)
        self.assertEqual(self.log.read_text(), "")


class IdentityTomlTest(Launcher, unittest.TestCase):
    """The same identities written as profile.toml: the same command lines."""

    @classmethod
    def make_identities(cls):
        m, key = cls.m, cls.tmp / "key"
        cls.toml_identity("plain", f"""\
            broker = false
            [pod]
            image = "myimage"
            network = "host"
            ro = ["{m}/ro1", "{m}/missing"]
            rw = ["{m}/rw1"]
            volumes = {{ "apod-plain-nix" = "/nix" }}
            connectors = ["gdoc", "todoist"]
            [pod.env]
            SOME_VAR = "a b"
            PLAIN = "value"
            [git]
            name = "Bot Agent"
            email = "bot@example.com"
            """)
        cls.toml_identity("tokenother", 'broker = false\n[token]\nidentity = "other"\n')
        cls.toml_identity("notoken", "broker = false\n")
        cls.toml_identity("sshkey", f'broker = false\n[ssh-agent]\nkey = "{key}"\nconfirm = true\n')
        cls.toml_identity("brk", f"""\
            role = "dev"
            scope = ["gh:acme/*"]
            allow = ["clipboard:image"]
            deny = ["gh:pr merge"]
            [pod]
            image = "brkimage"
            ro = ["{m}/ro1"]
            rw = ["{m}/rw1"]
            [git]
            name = "Agent"
            email = "agent@example.com"
            committer_name = "Committer"
            committer_email = "committer@example.com"
            [gh]
            user = "agentbot"
            """)
        # An [ssh-agent] key beside the broker: used when the broker's ssh extension isn't on.
        cls.toml_identity("brkhost", f"""\
            [token]
            identity = "other"
            [ssh-agent]
            key = "{key}"
            [gh]
            user = "agentbot"
            """)

    def test_identity_toml_launches_as_the_old_files_did(self):
        self.run_cases("profile.toml")

    def test_extension_mounts_are_relabelled_but_ro_nolabel(self):
        """A labelled pod (apod's SELinux module in): an extension's mounts get :z, but for
        ro-nolabel ones (the host's Nix store), mounted read-only as the host labelled them."""
        store = self.m / "store"
        store.mkdir(exist_ok=True)
        ext = self.P.extensions / "storemount.py"
        ext.parent.mkdir(parents=True, exist_ok=True)
        ext.write_text("from api import Provider, provider\n"
                       "class P(Provider):\n    name = 'storemount'\n"
                       "    def configure(self, sess, cfg, reg, out):\n"
                       f"        out['mounts'].append([{str(store)!r}, {str(store)!r}, 'ro-nolabel'])\n"
                       "        return True\n"
                       "provider(P())\n")
        self.P.selinux.parent.mkdir(parents=True, exist_ok=True)
        modsum = hashlib.sha256((HERE / "selinux/apod.cil").read_bytes()).hexdigest()
        self.P.selinux.write_text(f"apod\n{modsum}\n")
        stop = lambda: subprocess.run([sys.executable, HERE / "apod-broker", "stop"], env=self.env, capture_output=True)
        self.addCleanup(stop)
        self.addCleanup(self.P.selinux.unlink)
        self.addCleanup(ext.unlink)
        stop()  # the next launch starts a broker that loads it
        for _ in range(100):  # it exits a moment after it answers, and leaves its socket
            with socket.socket(socket.AF_UNIX) as s:
                if s.connect_ex(str(self.P.admin_sock)) != 0:
                    break
            time.sleep(0.05)
        argv, err = self.launch("brk")
        self.assertIn("@TMP@/mounts/store:@TMP@/mounts/store:ro", argv)
        self.assertIn("@REPO@/broker/pod-shim:/usr/local/bin/gh:ro,z", argv)
        self.assertNotIn("label=disable", argv)
        self.assertNotIn("SELinux module", err)
        # A module loaded from an older apod (its marker has no checksum, or another one): the pod
        # keeps labelling, and the user hears the store needs the new one.
        self.P.selinux.write_text("apod\n")
        argv, err = self.launch("brk")
        self.assertNotIn("label=disable", argv)
        self.assertIn("the SELinux module loaded is older than this apod's", err)
        self.assertIn("apod selinux install updates it", err)

    def test_no_warning_without_old_files(self):
        _, err = self.launch("plain")
        self.assertNotIn("old identity files", err)
        _, err = self.launch("brk")
        self.assertNotIn("old identity files", err)

    def test_a_herdr_pane_is_passed_to_the_broker(self):
        """Launched from a herdr pane, the broker gets the pane, to show it as blocked while a
        request waits for approval: for claude and opencode, the agents herdr knows; not for bash,
        nor with APOD_HERDR=0."""
        snap = self.tmp / "sessions.snap"
        herdr = {"HERDR_PANE_ID": "w1:p2", "HERDR_SOCKET_PATH": "/run/herdr.sock",
                 "STUB_SESSIONS": str(self.P.sessions_state)}

        def pane(*args, **env):
            snap.unlink(missing_ok=True)
            self.launch("brk", *args, extra_env=dict(herdr, **env))
            return json.loads(snap.read_text())["cfg"].get("_herdr")

        self.assertEqual(pane(), {"pane": "w1:p2", "socket": "/run/herdr.sock", "agent": "claude"})
        self.assertEqual(pane("-a", "opencode")["agent"], "opencode")
        self.assertIsNone(pane("-a", "bash"))
        self.assertIsNone(pane(APOD_HERDR="0"))
        self.assertIsNone(pane(HERDR_SOCKET_PATH=""))

    def test_commits_are_signed_by_default_only_in_the_project_and_rw_repositories(self):
        """git-sign: commit.gpgsign is on through includeIf gitdir: for the project's repository and
        the repositories mounted read-write whose level signs (by their origin), not for the whole
        pod: a scratch repository in it doesn't sign, nor ask the broker."""
        self.toml_identity("signer", f"""\
            role = "dev"
            scope = ["gh:acme/*"]
            [gh]
            user = "agentbot"
            [git]
            name = "S"
            email = "s@example.org"
            [git-sign]
            key = "{self.tmp / "key"}"
            """)
        for name, origin in (("sign-in", "git@github.com:acme/widget.git"), ("sign-out", "https://github.com/evil/x")):
            subprocess.run(["git", "init", "-q", self.m / name], check=True)
            subprocess.run(["git", "-C", self.m / name, "remote", "add", "origin", origin], check=True)
        argv, _ = self.launch("signer", "--rw", str(self.m / "sign-in"), "--rw", str(self.m / "sign-out"),
                              "--rw", str(self.m / "more"))
        keys = [a.split("=", 1)[1] for a in argv if a.startswith("-e GIT_CONFIG_KEY_")]
        self.assertEqual([k for k in keys if k.startswith("includeIf")],
                         ["includeIf.gitdir:@TMP@/proj/.git.path", "includeIf.gitdir:@TMP@/mounts/sign-in/.git.path"])
        self.assertNotIn("commit.gpgsign", keys)

    def test_launches_at_once_ask_for_a_key_once(self):
        """While another apod asks for the keys (it holds keys.lock, next to the broker's agent),
        a launch that needs one waits, and goes on without asking once the key is in the agent;
        once the lock is free, it loads what is still missing itself."""
        import fcntl
        import time
        self.toml_identity("keyer", f"""\
            role = "dev"
            scope = ["gh:acme/*"]
            [gh]
            user = "agentbot"
            [git-sign]
            key = "{self.tmp / "key"}"
            """)
        self.launch("keyer")  # starts the broker; the key (no passphrase) is loaded
        agent = dict(self.env, SSH_AUTH_SOCK=str(self.P.agent_sock))

        def held():
            out = subprocess.run(["ssh-add", "-L"], env=agent, capture_output=True, text=True).stdout
            return (self.tmp / "key.pub").read_text().split()[1] in out

        self.assertTrue(held())
        for other_loads in (True, False):
            subprocess.run(["ssh-add", "-D"], env=agent, capture_output=True, check=True)
            errf = self.tmp / f"keyer-{other_loads}.err"
            with open(self.P.agent_sock.parent / "keys.lock", "w") as lock, open(errf, "w") as errw:
                fcntl.flock(lock, fcntl.LOCK_EX)
                # A session of its own: no terminal to ask on.
                p = subprocess.Popen([APOD, "keyer", str(self.proj)], env=self.env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=errw, text=True,
                                     cwd=self.tmp, start_new_session=True)
                self.addCleanup(lambda p=p: p.poll() is None and p.kill())
                for _ in range(300):  # until it says it waits (or stops)
                    if "another apod is asking" in errf.read_text() or p.poll() is not None:
                        break
                    time.sleep(0.1)
                self.assertIsNone(p.poll(), "the launch didn't wait for the other apod")
                if other_loads:
                    subprocess.run(["ssh-add", "-q", self.tmp / "key"], env=agent, check=True)
                    p.wait(timeout=30)
            if not other_loads:
                p.wait(timeout=30)
            err = errf.read_text()
            self.assertEqual(p.returncode, 0, err)
            self.assertIn("another apod is asking for these keys", err)
            self.assertEqual("already unlocked (by another apod)" in err, other_loads, err)
            self.assertTrue(held())

    def test_a_herdr_app_terminal_is_passed_to_the_broker(self):
        """Launched from a Herdr app terminal (HC_TERMINAL_ID), the broker gets the terminal's
        device, to write its status as blocked while a request waits: for claude, from a terminal;
        not for opencode, nor with APOD_HERDR=0."""
        import pty
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        snap = self.tmp / "sessions.snap"
        app = {"HC_TERMINAL_ID": "t8w", "STUB_SESSIONS": str(self.P.sessions_state)}

        def status(*args, stdin=slave, **env):
            snap.unlink(missing_ok=True)
            self.launch("brk", *args, extra_env=dict(app, **env), stdin=stdin)
            cfg = json.loads(snap.read_text())["cfg"]
            self.assertNotIn("_herdr", cfg)  # not a herdr pane
            return cfg.get("_status_tty")

        self.assertEqual(status(), {"tty": os.ttyname(slave), "app": "claude-code"})
        self.assertIsNone(status("-a", "opencode"))
        self.assertIsNone(status(stdin=subprocess.DEVNULL))
        self.assertIsNone(status(APOD_HERDR="0"))
        self.assertIsNone(status(HC_TERMINAL_ID=""))
        self.assertIsNone(status(TMUX="/tmp/tmux-1000/default,1,0"))  # tmux inside the app keeps the sequence

    def test_env_values_are_passed_as_written(self):
        self.toml_identity("quotes", """\
            broker = false
            [pod.env]
            QUOTED = "\\"x\\" 'y' $HOME"
            EMPTY = ""
            MULTI = "a\\nb"
            [git]
            name = "N"
            email = "n@example.org"
            """)
        argv, _ = self.launch("quotes")
        self.assertIn('-e QUOTED="x" \'y\' $HOME', argv)
        self.assertIn("-e EMPTY=", argv)
        self.assertIn("-e MULTI=a", argv)  # the newline is inside the argument
        self.assertNotIn("--env-file", Path(self.log).read_text().split("\n"))
        self.assertIn("-e GIT_AUTHOR_NAME=N", argv)

    def test_env_from_passes_names_not_values(self):
        """[pod] env_from: -e NAME, and podman reads the value from its environment (podman-run(1),
        --env: a variable given without a value is set from the host's, if it's set there)."""
        self.toml_identity("envfrom", """\
            broker = false
            [pod]
            env_from = ["APOD_TEST_SECRET", "APOD_TEST_EMPTY", "APOD_TEST_UNSET", "proj"]
            [pod.env]
            PLAIN = "v"
            [git]
            name = "N"
            email = "n@example.org"
            """)
        env = {k: v for k, v in self.env.items() if k != "APOD_TEST_UNSET"}
        self.log.write_text("")
        r = subprocess.run([APOD, "envfrom", str(self.proj)], env=dict(env, APOD_TEST_SECRET="s3cret-value", APOD_TEST_EMPTY=""),
                           cwd=self.tmp, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        argv, raw = self.argv(), self.log.read_text()
        self.assertIn("-e APOD_TEST_SECRET", argv)
        self.assertIn("-e APOD_TEST_EMPTY", argv)  # set, if empty: podman passes it
        self.assertIn("-e PLAIN=v", argv)
        self.assertNotIn("s3cret-value", raw)
        self.assertNotIn("APOD_TEST_SECRET=", raw)
        # Not set: left out, with a warning; nor is one of apod's own shell variables (not the environment).
        self.assertNotIn("-e APOD_TEST_UNSET", argv)
        self.assertIn("apod: APOD_TEST_UNSET ([pod] env_from) isn't set in your environment: not passed to the pod", r.stderr)
        self.assertIn("apod: proj ([pod] env_from) isn't set in your environment", r.stderr)
        self.assertNotIn("-e proj", argv)
        self.assertNotIn("s3cret", self.P.history.read_text())

    def test_a_mount_that_is_missing_is_skipped_with_a_warning(self):
        _, err = self.launch("plain")
        self.assertIn(f"apod: skipping missing mount {self.m}/missing", err)

    def worktree_repo(self, name, *worktrees):
        """A repository under the mounts dir, with linked worktrees at these paths (relative to it)."""
        repo = self.m / name
        git = lambda *a: subprocess.run(["git", "-c", "commit.gpgsign=false", *map(str, a)], env=self.env,
                                        check=True, capture_output=True)
        git("init", "-q", "-b", "main", repo)
        git("-C", repo, "commit", "-q", "--allow-empty", "-m", "init")
        for i, w in enumerate(worktrees):
            git("-C", repo, "worktree", "add", "-q", "-b", f"b{i}", repo / w)
        return repo

    def test_the_other_worktrees_records_are_read_only(self):
        """A repository with linked worktrees: its .git/worktrees is read-only in the pod (the
        records of the worktrees in the pod excepted), so git there can't delete the records of
        those that aren't mounted, and the pod's git gc skips the reflog step that would fail on them."""
        M = "@TMP@/mounts"
        reflog_keys = lambda argv: {a.split("=", 1)[1] for a in argv if a.startswith("-e GIT_CONFIG_KEY_")} & \
            {"gc.reflogExpire", "gc.reflogExpireUnreachable"}
        notes = lambda argv: [a for a in argv if "git worktree" in a]
        unshared = "Other worktrees of this repository aren't mounted, so git worktree list shows them as prunable: they are in use on the host."
        ro_note = lambda recs: (f"The worktrees' records ({recs}) are read-only here, but for those of the worktrees in the pod: "
                                "git worktree prune, remove and add fail. Don't rename a branch that another worktree has "
                                "checked out: git renames it, then can't update that worktree's HEAD.")
        mounts = lambda argv, part: [a for a in argv if part in a and ":" in a and " " not in a and not a.startswith("-")]

        repo = self.worktree_repo("wt1", "../wt1-mine", "../wt1-other")
        recs = f"{M}/wt1/.git/worktrees"
        with self.subTest("a linked worktree"):
            argv, _ = self.launch("plain", proj=self.m / "wt1-mine")
            order = [argv.index(f"{p}:{p}:{o}") for p, o in ((f"{M}/wt1/.git", "z"), (f"{M}/wt1-mine", "z"),
                                                             (recs, "ro,z"), (f"{recs}/wt1-mine", "z"))]
            self.assertEqual(order, sorted(order), "parents first")
            self.assertEqual(mounts(argv, recs), [f"{recs}:{recs}:ro,z", f"{recs}/wt1-mine:{recs}/wt1-mine:z"])
            self.assertEqual(reflog_keys(argv), {"gc.reflogExpire", "gc.reflogExpireUnreachable"})
            self.assertEqual(notes(argv), [f"{unshared} {ro_note(recs)}"])
        with self.subTest("another worktree mounted read-write: its record too"):
            argv, _ = self.launch("plain", "--rw", str(self.m / "wt1-other"), proj=self.m / "wt1-mine")
            self.assertEqual(mounts(argv, recs), [f"{recs}:{recs}:ro,z", f"{recs}/wt1-mine:{recs}/wt1-mine:z",
                                                  f"{recs}/wt1-other:{recs}/wt1-other:z"])
            self.assertEqual(notes(argv), [ro_note(recs)])
        with self.subTest("the repository's .git mounted read-only: nothing to add"):
            argv, _ = self.launch("plain", "--ro", str(repo / ".git"), proj=self.m / "wt1-mine")
            self.assertEqual(mounts(argv, recs), [])
            self.assertEqual(reflog_keys(argv), set())
            self.assertEqual(notes(argv), [f"{unshared} Never run git worktree prune, nor git worktree remove on them."])
        with self.subTest("the mounts name .git/worktrees: their mode stands"):
            argv, err = self.launch("plain", "--rw", str(repo / ".git/worktrees"), proj=self.m / "wt1-mine")
            self.assertEqual(mounts(argv, recs), [f"{recs}:{recs}:z"])
            self.assertEqual(reflog_keys(argv), set())
            self.assertIn(f"apod: {repo}/.git/worktrees is mounted read-write, as the mounts say", err)

        repo = self.worktree_repo("wt2", ".claude/worktrees/inside", "../wt2-out")
        recs = f"{M}/wt2/.git/worktrees"
        with self.subTest("the main checkout, with a worktree inside it"):
            argv, _ = self.launch("plain", proj=repo)
            self.assertEqual(mounts(argv, recs), [f"{recs}:{recs}:ro,z", f"{recs}/inside:{recs}/inside:z"])
            self.assertEqual(len(reflog_keys(argv)), 2)
            self.assertEqual(notes(argv), [f"{unshared} {ro_note(recs)}"])
        with self.subTest("the main checkout's .git mounted read-only: nothing to add"):
            argv, _ = self.launch("plain", "--ro", str(repo / ".git"), proj=repo)
            self.assertEqual(mounts(argv, recs), [])
            self.assertEqual(reflog_keys(argv), set())

        # A clone for worktree flows: every worktree is in the pod, so git worktree add works.
        repo = self.worktree_repo("wt6", ".claude/worktrees/a", ".claude/worktrees/b")
        with self.subTest("the main checkout, its worktrees all inside it: nothing read-only"):
            argv, _ = self.launch("plain", proj=repo)
            self.assertEqual(mounts(argv, "/.git/worktrees"), [])
            self.assertEqual(reflog_keys(argv), set())
            self.assertEqual(notes(argv), [])

        # The pod can write these folders: a symlink in them mustn't get a host folder mounted.
        elsewhere = self.m / "elsewhere"
        (elsewhere / "a").mkdir(parents=True)
        (elsewhere / "b").mkdir()
        repo = self.worktree_repo("wt3", "../wt3-out")
        shutil.rmtree(repo / ".git/worktrees")
        (repo / ".git/worktrees").symlink_to(elsewhere)
        with self.subTest("a main checkout's .git/worktrees, a symlink"):
            argv, err = self.launch("plain", proj=repo)
            self.assertEqual(mounts(argv, "elsewhere") + mounts(argv, "/.git/worktrees"), [])
            self.assertEqual(reflog_keys(argv), set())
            self.assertIn(f"apod: {repo}/.git/worktrees is a symlink, which git doesn't make", err)
        other = self.worktree_repo("wt4", "../wt4-out")
        proj = self.m / "wt4-proj"
        proj.mkdir()
        (proj / ".git").symlink_to(other / ".git")
        with self.subTest("a .git, a symlink to a repository outside the pod"):
            argv, _ = self.launch("plain", proj=proj)
            self.assertEqual(mounts(argv, f"{M}/wt4/"), [])
            self.assertEqual(reflog_keys(argv), set())
        proj = self.m / "wt5-proj"
        proj.mkdir()
        (proj / ".git").write_text(f"gitdir: {other}/.git\n")
        with self.subTest("a .git file to a repository outside the pod"):
            argv, err = self.launch("plain", proj=proj)
            self.assertIn("git won't work in the pod", err)
            self.assertEqual(mounts(argv, f"{M}/wt4/"), [])
            self.assertEqual(reflog_keys(argv), set())

        with self.subTest("no worktrees: as before"):
            argv, _ = self.launch("plain")
            self.assertEqual(mounts(argv, "/.git/worktrees"), [])
            self.assertEqual(reflog_keys(argv), set())
            self.assertEqual(notes(argv), [])

    def test_the_old_files_are_ignored_beside_a_identity_toml(self):
        self.toml_identity("both", 'broker = false\n[git]\nname = "New"\nemail = "new@example.org"\n')
        (self.root / "both/env").write_text("GIT_AUTHOR_NAME=Old\nGIT_AUTHOR_EMAIL=old@example.org\n")
        argv, err = self.launch("both")
        self.assertIn("-e GIT_AUTHOR_NAME=New", argv)
        self.assertIn("apod: both: profile.toml is used; the old files (env) are ignored (apod migrate both moves them away)", err)


class NewLayoutTest(IdentityTomlTest):
    """The same profile.toml files in the new layout, identities/NAME.toml: the same command lines
    (the folder names mapped)."""
    LAYOUT = "xdg"

    def test_the_old_files_are_ignored_beside_a_identity_toml(self):
        self.skipTest("the old files are the legacy layout's only")

    def test_where_things_are(self):
        argv, err = self.launch("brk")
        self.assertNotIn("legacy layout", err)
        files = {f.name for f in (self.tmp / "config/identities").iterdir()}  # files only, one per identity
        self.assertLessEqual({"brk.toml", "brkhost.toml", "notoken.toml", "plain.toml", "sshkey.toml", "tokenother.toml"}, files)
        self.assertTrue(all(f.endswith((".toml", ".google-credentials.json")) for f in files), files)
        raw = self.log.read_text().split("\n")
        self.assertIn(f"{self.tmp}/data/identities/brk/home:/home/agent", raw)
        self.assertTrue(any(a.startswith(f"{self.rundir}/sessions/") and a.endswith(":/run/apod-broker") for a in raw), raw)
        self.assertTrue((self.tmp / "state/history.jsonl").is_file())
        self.assertFalse(self.root.exists())
        # The per-run ssh-agent's socket, alone, from the runtime folder.
        self.launch("sshkey", "-a", "bash")
        raw = self.log.read_text().split("\n")
        socks = [a for a in raw if re.fullmatch(rf"{self.rundir}/ssh-sshkey-\d+\.sock:{self.rundir}/ssh-sshkey-\d+\.sock", a)]
        self.assertEqual(len(socks), 1, raw)

    def test_nothing_from_the_config_folder_is_mounted_but_the_google_client(self):
        gd = Path(tempfile.mkdtemp(prefix="apod-gdocs-"))  # a google-docs-mcp checkout, outside tmp/
        self.addCleanup(shutil.rmtree, gd, ignore_errors=True)
        (gd / "dist").mkdir()
        (gd / "dist/index.js").write_text("")
        self.toml_identity("gdocs", "broker = false\n[git]\nname = \"N\"\nemail = \"n@example.org\"\n")
        tok = self.tmp / "data/identities/gdocs/home/.config/google-docs-mcp"
        tok.mkdir(parents=True)
        (tok / "token.json").write_text("{}")
        cred = self.tmp / "config/identities/gdocs.google-credentials.json"
        cred.write_text('{"installed": {"client_id": "x", "client_secret": "y"}}')
        self.launch("gdocs", "-c", "google-docs-mcp", extra_env={"APOD_GDOCS_MCP": str(gd)})
        raw = self.log.read_text().split("--end--")[0].split("\n")
        mounted = [a for a in raw if a.startswith(str(self.tmp / "config"))]
        self.assertEqual(mounted, [f"{cred}:{gd}/credentials.json:ro,z"])

    def test_mounts_that_expose_apods_files_are_refused(self):
        (self.tmp / "data/worklog").mkdir(parents=True, exist_ok=True)
        (self.tmp / "state").mkdir(exist_ok=True)
        (self.tmp / "state/history.jsonl").touch()
        for opts in (["--rw", str(self.tmp / "config")], ["--ro", str(self.tmp / "config/identities/plain.toml")],
                     ["--ro", str(self.tmp / "data/identities/brk/home")], ["--ro", str(self.tmp / "state")],
                     ["--ro", str(self.rundir)], ["--ro", str(self.tmp)], ["--rw", str(self.tmp / "data/worklog")],
                     ["--ro", str(self.tmp / "data/worklog/../identities")]):
            self.log.write_text("")
            r = subprocess.run([APOD, "plain", *opts, str(self.proj)], env=self.env, cwd=self.tmp,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, opts)
            self.assertIn("is refused", r.stderr)
            self.assertEqual(self.log.read_text(), "", "no pod")
        # Read-only, the work logs and the history are fine; the old apod's too, while it's beside this one.
        old = self.home / ".agent-pod"
        (old / "worklog").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, old)  # an identity left there is announced at each launch
        argv, _ = self.launch("plain", "--ro", str(self.tmp / "data/worklog"), "--ro", str(self.tmp / "state/history.jsonl"),
                              "--ro", str(old / "worklog"))
        self.assertIn("@TMP@/data/worklog:@TMP@/data/worklog:ro,z", argv)
        self.assertIn("@TMP@/state/history.jsonl:@TMP@/state/history.jsonl:ro,z", argv)
        self.assertIn("@TMP@/home/.agent-pod/worklog:@TMP@/home/.agent-pod/worklog:ro,z", argv)
        # So is the config folder, but for its identities and presets (their [pod.env] may hold secrets),
        # what's in them and what contains them; not read-write.
        (self.tmp / "config/images").mkdir(exist_ok=True)
        (self.tmp / "config/presets").mkdir(exist_ok=True)
        (self.tmp / "config/roles.toml").touch()
        argv, _ = self.launch("plain", "--ro", str(self.tmp / "config/images"), "--ro", str(self.tmp / "config/roles.toml"))
        self.assertIn("@TMP@/config/images:@TMP@/config/images:ro,z", argv)
        self.assertIn("@TMP@/config/roles.toml:@TMP@/config/roles.toml:ro,z", argv)
        for opts, what in ((["--rw", str(self.tmp / "config/images")], "is inside apod's config folder"),
                           (["--ro", str(self.tmp / "config/presets")], "is @TMP@/config/presets, whose files may hold secrets"),
                           (["--ro", str(self.tmp / "config/identities/plain.toml")], "is inside @TMP@/config/identities,"),
                           (["--ro", str(self.tmp / "config")], "contains @TMP@/config/identities,")):
            r = subprocess.run([APOD, "plain", *opts, str(self.proj)], env=self.env, cwd=self.tmp,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, opts)
            self.assertIn(what.replace("@TMP@", str(self.tmp)), r.stderr)
        for opts in (["--rw", str(old / "worklog")], ["--ro", str(old)]):
            r = subprocess.run([APOD, "plain", *opts, str(self.proj)], env=self.env, cwd=self.tmp,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, opts)
            self.assertIn("apod's legacy folder", r.stderr)
        # Another identity's transcripts, read-only, for a pod that reviews its sessions; not read-write,
        # nor the home around them.
        tr = self.tmp / "data/identities/brk/home/.claude/projects"
        tr.mkdir(parents=True)
        self.launch("plain", "--ro", str(tr))
        self.assertIn(f"{tr}:{tr}:ro,z", self.log.read_text().split("\n"))
        for opts in (["--rw", str(tr)], ["--ro", str(tr.parent)]):
            r = subprocess.run([APOD, "plain", *opts, str(self.proj)], env=self.env, cwd=self.tmp,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, opts)
            self.assertIn("is inside apod's data folder", r.stderr)
        # Nor one its pod turned into a symlink, to somewhere else on the host.
        evil = self.tmp / "data/identities/evil/home/.claude"
        evil.mkdir(parents=True)
        (evil / "projects").symlink_to(self.m)
        self.log.write_text("")
        r = subprocess.run([APOD, "plain", "--ro", str(evil / "projects"), str(self.proj)], env=self.env, cwd=self.tmp,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"goes through {evil}/projects, a symlink in apod's data folder", r.stderr)
        self.assertEqual(self.log.read_text(), "", "no pod")
        # So is an identity's own mount list.
        f = self.tmp / "config/identities/plain.toml"
        text = f.read_text()
        self.addCleanup(f.write_text, text)
        f.write_text(text.replace('rw = [', f'rw = ["{self.tmp}/state", '))
        r = subprocess.run([APOD, "plain", str(self.proj)], env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"{f}: rw mount {self.tmp}/state is refused: it is apod's state folder", r.stderr)

    def test_a_project_in_apods_folders_is_refused(self):
        (self.tmp / "state").mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, self.home / ".agent-pod")  # an identity left there is announced at each launch
        for proj, what in ((self.tmp / "config", "is apod's config folder"), (self.tmp / "config/identities", "is inside"),
                           (self.tmp / "data", "is apod's data folder"), (self.tmp / "state", "is apod's state folder"),
                           (self.rundir, "is apod's runtime folder"), (self.tmp, "contains apod's config folder"),
                           (self.home / ".agent-pod/old", "is inside apod's legacy folder")):
            proj.mkdir(parents=True, exist_ok=True)
            self.log.write_text("")
            r = subprocess.run([APOD, "plain", str(proj)], env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, proj)
            self.assertIn(f"the project {proj} is refused: it {what}", r.stderr)
            self.assertEqual(self.log.read_text(), "", "no pod")
        # The apod checkout may be the project (a pod working on apod), unlike a --rw mount of it. A
        # copy of it, next to this test's apod folders: this checkout contains them, in its tmp/.
        checkout = Path(tempfile.mkdtemp(dir=self.tmp.parent, prefix="apod-checkout-"))
        self.addCleanup(shutil.rmtree, checkout)
        shutil.copytree(HERE, checkout, dirs_exist_ok=True, symlinks=True,
                        ignore=lambda d, names: {"tmp", ".git"} & set(names) if Path(d) == HERE else ())
        self.log.write_text("")
        r = subprocess.run([checkout / "apod", "plain", str(checkout)], env=self.env, cwd=self.tmp,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"{checkout}:{checkout}:z", self.log.read_text())

    def test_names_a_identity_cant_have(self):
        for name, msg in (("x.google-credentials", "ends in .google-credentials"), ("worklog", "is an apod command or folder")):
            r = subprocess.run([APOD, name, str(self.proj)], env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 2)
            self.assertIn(msg, r.stderr)
        r = subprocess.run([APOD, "nonesuch", str(self.proj)], env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True)
        self.assertIn("no identity named nonesuch (identities: brk brkhost", r.stderr)
        r = subprocess.run([APOD, "--list-identities"], env=self.env, capture_output=True, text=True)  # for _apod
        self.assertLessEqual({"brk", "brkhost", "notoken", "plain", "sshkey", "tokenother"}, set(r.stdout.split()))
        self.assertEqual(r.stderr, "")

    def test_a_identity_left_in_the_legacy_folder(self):
        old = self.home / ".agent-pod"
        (old / "leftover").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, old)
        r = subprocess.run([APOD, "leftover", str(self.proj)], env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"{old} still has identities of the legacy layout (leftover), which only the old apod launches: "
                      f"apod migrate --layout IDENTITY moves one", r.stderr)
        self.assertIn(f"{old}/leftover is an identity of the legacy layout, which isn't used once one of the new "
                      f"layout's folders is there (apod broker paths): apod migrate --layout leftover moves it", r.stderr)

    def test_new_writes_one_file(self):
        r = subprocess.run([APOD, "new", "wiz2"], env=self.env, cwd=self.tmp, capture_output=True, text=True,
                           input="\n".join(["reader", "", "n", "", "", "n", "n", "n", "", "", "", "y"]) + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.tmp / "config/identities/wiz2.toml").read_text(), "broker = false\n")
        self.assertTrue((self.tmp / "data/identities/wiz2/home").is_dir())
        self.assertIn(f"Created {self.tmp}/config/identities/wiz2.toml", r.stderr)
        r = subprocess.run([APOD, "new", "wiz2"], env=self.env, cwd=self.tmp, capture_output=True, text=True, input="")
        self.assertIn("wiz2.toml already exists", r.stderr)


class PresetTest(Launcher, unittest.TestCase):
    """Presets, presets/NAME.toml in the config folder: pod settings and a scope any identity
    launches with (-p), over the identity's own and under the command line's."""
    LAYOUT = "xdg"

    @classmethod
    def make_identities(cls):
        m = cls.m
        cls.toml_identity("who", f"""\
            broker = false
            [pod]
            image = "whoimage"
            ro = ["{m}/ro1"]
            volumes = {{ "apod-who-nix" = "/nix" }}
            env_from = ["APOD_TEST_FROM"]
            [pod.env]
            A = "1"
            OVER = "identity"
            [git]
            name = "Who"
            email = "who@example.org"
            """)
        cls.toml_identity("bot", '[gh]\nuser = "agentbot"\n[git]\nname = "Bot"\nemail = "bot@example.org"\n')
        cls.preset("tools", f"""\
            description = "the tools"
            [pod]
            image = "toolsimage"
            network = "host"
            ro = ["{m}/cli-ro"]
            rw = ["{m}/ro1"]
            volumes = {{ "apod-tools-nix" = "/nix" }}
            [pod.env]
            B = "2"
            OVER = "tools"
            APOD_TEST_FROM = "a value"
            """)
        cls.preset("second", '[pod]\nimage = "secondimage"\nenv_from = ["OVER"]\n[pod.env]\nB = "3"\n')
        cls.preset("job", 'description = "a job"\nscope = ["gh:acme/gadget:triage"]\n')

    @classmethod
    def preset(cls, name, text):
        f = cls.P.preset_file(name)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(textwrap.dedent(text))
        return f

    def refused(self, *args):
        """apod's stderr for a launch that must fail before any pod starts."""
        self.log.write_text("")
        r = subprocess.run([APOD, *args, str(self.proj)], env=self.env, cwd=self.tmp,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.log.read_text(), "", "no pod")
        return r.stderr

    def test_a_preset_over_the_identity(self):
        argv, _ = self.launch("who", "-p", "tools", extra_env={"APOD_TEST_FROM": "host value"})
        self.assertIn("toolsimage", argv)
        self.assertNotIn("whoimage", argv)
        self.assertEqual(argv[argv.index("--network") + 1], "host")
        # The identity's mount, read-write as the preset says, and the preset's own.
        self.assertIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1:z", argv)
        self.assertNotIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1:ro,z", argv)
        self.assertIn("@TMP@/mounts/cli-ro:@TMP@/mounts/cli-ro:ro,z", argv)
        # One volume at /nix: the preset's.
        self.assertIn("apod-tools-nix:/nix", argv)
        self.assertNotIn("apod-who-nix:/nix", argv)
        # The environment: both, the preset's value over the identity's, a value over a name.
        for e in ("-e A=1", "-e B=2", "-e OVER=tools", "-e APOD_TEST_FROM=a value"):
            self.assertIn(e, argv)
        self.assertNotIn("-e APOD_TEST_FROM", argv)
        self.assertIn("apod.preset=tools", argv)
        raw = self.log.read_text()
        self.assertIn('identity "who", preset tools. Only these host paths are mounted', raw)
        # Recorded with the launch, so that apod resume launches with it again.
        last = json.loads(self.P.history.read_text().splitlines()[-1])
        self.assertEqual(last["opts"], ["who", "-p", "tools"])
        self.assertEqual(last["identity"], "who")

    def test_without_a_preset_the_identity_alone(self):
        argv, _ = self.launch("who", extra_env={"APOD_TEST_FROM": "host value"})
        self.assertIn("whoimage", argv)
        self.assertIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1:ro,z", argv)
        self.assertIn("apod-who-nix:/nix", argv)
        self.assertIn("-e APOD_TEST_FROM", argv)
        self.assertNotIn("--network", argv)
        self.assertFalse(any(a.startswith("apod.preset=") for a in argv), argv)
        self.assertIn('identity "who". Only these host paths are mounted', self.log.read_text())

    def test_the_command_line_over_the_presets(self):
        argv, _ = self.launch("who", "-p", "tools", "-i", "cliimage", "--ro", str(self.m / "ro1"))
        self.assertIn("cliimage", argv)
        self.assertNotIn("toolsimage", argv)
        self.assertIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1:ro,z", argv)

    def test_presets_are_merged(self):
        """Presets that set different things add up, in any order; the same thing set the same way
        by two is no collision."""
        f = self.preset("more", f'[pod]\nrw = ["{self.m}/more"]\nro = ["{self.m}/cli-ro"]\nvolumes = {{ "apod-more" = "/more" }}\n'
                                 '[pod.env]\nC = "4"\nB = "2"\n')
        self.addCleanup(f.unlink)
        self.preset("tools2", '[pod]\nnetwork = "host"\n')
        self.addCleanup(self.P.preset_file("tools2").unlink)
        for opts in (["-p", "tools,more,tools2"], ["-p", "tools", "--preset", "more", "-p", "tools2"],
                     ["-p", "tools2,more,tools"]):
            with self.subTest(opts=opts):
                argv, _ = self.launch("who", *opts)
                self.assertIn("toolsimage", argv)
                self.assertIn("-e B=2", argv)
                self.assertIn("-e C=4", argv)
                self.assertIn("@TMP@/mounts/more:@TMP@/mounts/more:z", argv)
                self.assertIn("@TMP@/mounts/cli-ro:@TMP@/mounts/cli-ro:ro,z", argv)
                self.assertIn("apod-tools-nix:/nix", argv)
                self.assertIn("apod-more:/more", argv)

    def test_the_same_setting_twice_is_no_collision(self):
        """Presets that both mount a path read-only, or set a variable to the same value, merge."""
        for n in ("sharea", "shareb"):
            f = self.preset(n, f'[pod]\nro = ["{self.m}/shared"]\n[pod.env]\nPLUGINS = "{self.m}/shared"\n')
            self.addCleanup(f.unlink)
        argv, _ = self.launch("who", "-p", "sharea,shareb")
        self.assertEqual(sum(a == "@TMP@/mounts/shared:@TMP@/mounts/shared:ro,z" for a in argv), 1, argv)
        self.assertIn("-e PLUGINS=@TMP@/mounts/shared", argv)

    def test_presets_that_collide_are_an_error(self):
        """Two presets that set the same thing differently: an error naming both, no pod."""
        f = self.preset("rw-cli", f'[pod]\nrw = ["{self.m}/cli-ro"]\n')
        self.addCleanup(f.unlink)
        f = self.preset("host-over", '[pod]\nenv_from = ["B"]\n')
        self.addCleanup(f.unlink)
        f = self.preset("net", '[pod]\nnetwork = "none"\n')
        self.addCleanup(f.unlink)
        f = self.preset("nixname", '[pod]\nvolumes = { "apod-tools-nix" = "/elsewhere" }\n')
        self.addCleanup(f.unlink)
        f = self.preset("both", f'[pod]\nro = ["{self.m}/more"]\nrw = ["{self.m}/more"]\n')
        self.addCleanup(f.unlink)
        f = self.preset("nix2", '[pod]\nvolumes = { "apod-other" = "/nix" }\n')
        self.addCleanup(f.unlink)
        for presets, msg in (
                ("tools,rw-cli", "presets tools and rw-cli collide on the mount of @TMP@/mounts/cli-ro: ro and rw"),
                ("tools,host-over", "collide on the variable B: the value '2' and its host value"),
                ("tools,net", "presets tools and net collide on network: 'host' and 'none'"),
                ("tools,nixname", "presets tools and nixname collide on the volume apod-tools-nix: at /nix and at /elsewhere"),
                ("both", "preset both: @TMP@/mounts/more is both ro and rw"),
                ("tools,nix2", "presets tools and nix2 collide on the volume at /nix: named apod-tools-nix and named apod-other")):
            with self.subTest(presets=presets):
                err = self.refused("who", "-p", presets).replace(str(self.m), "@TMP@/mounts")
                self.assertIn(msg, err.replace(str(self.tmp), "@TMP@"))
        # A preset over the identity's own settings is no collision, and neither is a preset twice.
        self.launch("who", "-p", "tools,tools")
        # The image is no collision: the last preset's wins, with a warning.
        for n in ("imga", "imgb"):
            f = self.preset(n, f'[pod]\nimage = "{n}"\n')
            self.addCleanup(f.unlink)
        for presets, win, lose in (("imga,imgb", "imgb", "imga"), ("imgb,imga", "imga", "imgb")):
            argv, err = self.launch("who", "-p", presets)
            self.assertIn(win, argv)
            self.assertNotIn(lose, argv)
            self.assertIn(f"{win}' replaces preset", err)

    def test_a_broker_identity_with_a_preset(self):
        argv, _ = self.launch("bot", "-p", "tools", "-a", "bash")
        self.assertIn("toolsimage", argv)
        self.assertTrue(any(a.endswith(":/run/apod-broker") for a in argv), argv)

    def test_a_presets_scope(self):
        """As --scope: added to the launch's, each entry at its level."""
        self.launch("bot", "-p", "job")
        role, scope = self.broker_note()
        self.assertEqual(role, "")
        self.assertIn("gh:acme/gadget", scope)
        self.assertIn("gh:acme/widget", scope)  # the project's origin, as ever
        self.assertIn("gh:acme/gadget triage", self.log.read_text())
        last = json.loads(self.P.history.read_text().splitlines()[-1])
        self.assertEqual(last["opts"], ["bot", "-p", "job"])  # resume reads the preset again
        # The command line's role and scope with the preset's.
        self.launch("bot", "-p", "job", "--role", "dev", "--scope", "gh:acme/other")
        role, scope = self.broker_note()
        self.assertEqual(role, "dev")
        self.assertIn("gh:acme/gadget", scope)
        self.assertIn("gh:acme/other", scope)

    def test_a_malformed_scope_entry_stops_the_launch(self):
        """An entry its kind can't mean (a stray ',' that zsh left), from --scope, the identity or a
        preset: exit 2, before any pod, naming the file it's in. One the broker saved for the
        identity (grants.json) is left out, with a warning."""
        err = self.refused("bot", "--scope", "gh:o/r:maintain,")
        self.assertIn("apod broker: scope entry 'gh:o/r:maintain,': 'maintain,' isn't a level of gh "
                      "(read, triage, write, maintain): a stray ','?", err)
        f = self.preset("stray", 'scope = ["gh:acme/gadget,"]\n')
        self.addCleanup(f.unlink)
        err = self.refused("bot", "-p", "stray")
        self.assertIn(f"apod broker: {f}: scope entry 'gh:acme/gadget,': ", err)
        self.toml_identity("strayprof", 'scope = ["ssh:nas,"]\n[gh]\nuser = "agentbot"\n')
        err = self.refused("strayprof")
        self.assertIn(f"apod broker: {self.P.identity('strayprof')['file']}: scope entry 'ssh:nas,': ", err)
        grants = self.P.grants
        grants.parent.mkdir(parents=True, exist_ok=True)
        grants.write_text(json.dumps({"identities": {"bot": {"allow": [], "scope": ["gh:acme/gadget:maintain,"]}}}))
        self.addCleanup(grants.unlink)
        _, err = self.launch("bot")
        self.assertIn(f"apod broker: ignoring saved entry in {grants} (approved for identity bot): scope entry "
                      "'gh:acme/gadget:maintain,'", err)
        self.assertNotIn("gh:acme/gadget", self.broker_note()[1])

    def test_a_presets_scope_turns_the_broker_on(self):
        """who has broker = false: a preset's scope turns the broker on, as --scope does, and
        --no-broker refuses it."""
        argv, _ = self.launch("who", "-p", "job")
        self.assertTrue(any(a.endswith(":/run/apod-broker") for a in argv), argv)
        err = self.refused("who", "-p", "tools,job", "--no-broker")
        self.assertIn("apod: preset job sets a scope, which needs the broker, which --no-broker turns off", err)
        argv, _ = self.launch("who", "-p", "tools", "--no-broker")  # pod settings alone: no broker needed
        self.assertFalse(any(a.endswith(":/run/apod-broker") for a in argv), argv)

    def test_a_presets_mounts_are_guarded(self):
        f = self.preset("leaky", f'[pod]\nrw = ["{self.tmp}/config"]\n')
        self.addCleanup(f.unlink)
        err = self.refused("who", "-p", "leaky")
        self.assertIn(f"{f}: rw mount {self.tmp}/config is refused: it is apod's config folder", err)

    def test_what_a_preset_cant_set(self):
        for text, msg in (
                ('[pod]\nconnectors = ["gdoc"]\n', "[pod] connectors: a preset has none, since connectors act as the "
                                                    "identity's own Claude and Google logins"),
                ('allow = ["gh:issue edit"]\n', "allow = ... can't be in a preset (a preset holds description, scope and [pod] only). Move it to the identity's file, "),
                ('broker = false\n', "broker = ... can't be in a preset"),
                ('[gh]\nuser = "x"\n', "[gh] can't be in a preset"),
                ('[git]\nname = "x"\n', "[git] can't be in a preset"),
                ('[nix]\nenabled = true\n', "[nix] can't be in a preset"),
                ('nix = 1\n', "nix = ...: a preset holds description, scope and [pod] only"),
                ('role = "pm"\n', "a preset has no role: give its scope entries levels instead"),
                ('scope = "gh:acme/*"\n', "scope is a list of strings"),
                ('[pod]\ndescription = "x"\n', "[pod] has description = ...: move it above [pod]"),
                ('[pod]\nrole = "pm"\n', "[pod] has no key role"),
                ('[pod]\nscope = ["gh:acme/*"]\n', "[pod] has scope = ...: move it above [pod]"),
                ('[pod]\nimages = "x"\n', "[pod] has no key images"),
                ('[pod.env]\nGIT_AUTHOR_NAME = "x"\n', "[pod.env] GIT_AUTHOR_NAME: the git identity is [git] name and email"),
                ('[pod]\nro = "x"\n', "[pod]: ro is a list of strings")):
            with self.subTest(text=text):
                f = self.preset("bad", text)
                self.assertIn(f"{f}: {msg}", self.refused("who", "-p", "bad"))
        f.unlink()

    def test_names(self):
        self.assertIn("'../x' isn't a preset name", self.refused("who", "-p", "../x"))
        err = self.refused("who", "-p", "nope")
        self.assertIn(f"no preset nope: {self.tmp}/config/presets/nope.toml doesn't exist (presets: job second tools)",
                      err)
        r = subprocess.run([APOD, "--list-presets"], env=self.env, capture_output=True, text=True)  # for _apod
        self.assertEqual(r.stdout.split(), ["job", "second", "tools"])
        # presets is a command, not an identity's name.
        r = subprocess.run([APOD, "presets", str(self.proj)], env=self.env, capture_output=True, text=True)
        self.assertIn("usage: apod presets", r.stderr)
        self.assertIn("'presets' is an apod command or folder", paths.name_error("presets"))
        # So is images: the legacy layout's images/, read-only mounts of which are allowed, is no identity's.
        self.assertIn("'images' is an apod command or folder", paths.name_error("images"))

    def test_apod_presets_lists_them(self):
        f = self.preset("broken", '[pod]\nconnectors = ["gdoc"]\n')
        self.addCleanup(f.unlink)
        r = subprocess.run([APOD, "presets"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual([l.split()[0] for l in lines], ["broken", "job", "second", "tools"])
        self.assertIn("invalid: ", lines[0])
        self.assertEqual(lines[1].split(None, 1)[1], "scope gh:acme/gadget:triage  (a job)")
        self.assertEqual(lines[2].split(None, 1)[1], "image secondimage, 2 variables")
        self.assertEqual(lines[3].split(None, 1)[1], "image toolsimage, network host, 2 mounts, 1 volume, 3 variables  "
                                                     "(the tools)")


class RebuildTest(Launcher, unittest.TestCase):
    """apod images: list, and rebuild: podman build of `apod` and of images/Containerfile.NAME, args after -- as they are."""
    LAYOUT = "xdg"

    @classmethod
    def make_identities(cls):
        d = cls.P.images
        d.mkdir(parents=True)
        for n in ("go", "zig"):
            (d / f"Containerfile.{n}").write_text("FROM localhost/apod\n")
        (d / "notes.txt").write_text("not an image")

    def rebuild(self, *args, expect=0, extra_env=None):
        self.log.write_text("")
        r = subprocess.run([APOD, "images", "rebuild", *args], env={**self.env, **(extra_env or {})}, cwd=self.tmp,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, expect, r.stderr)
        built = [b.split("\n") for b in self.log.read_text().split("\n--end--\n") if b.strip()]
        return r, [(b[b.index("-t") + 1], b[b.index("-f") + 1], b[-1], b[1:]) for b in built]

    def test_all_images_apod_first(self):
        _, built = self.rebuild()
        self.assertEqual([b[0] for b in built], ["apod", "go", "zig"])
        self.assertEqual(built[0][1:3], (str(HERE / "Containerfile"), str(HERE)))
        self.assertEqual(built[1][1:3], (str(self.P.images / "Containerfile.go"), str(self.P.images)))

    def test_names_and_kinds(self):
        self.assertEqual([b[0] for b in self.rebuild("zig", "apod")[1]], ["apod", "zig"])
        self.assertEqual([b[0] for b in self.rebuild("--user")[1]], ["go", "zig"])
        self.assertEqual([b[0] for b in self.rebuild("--system")[1]], ["apod"])
        r, _ = self.rebuild("nope", expect=2)
        self.assertIn("no image nope (known: apod go zig)", r.stderr)
        self.rebuild("--system", "--user", expect=2)
        self.assertIn("go is a user image: it doesn't fit --system", self.rebuild("--system", "go", expect=2)[0].stderr)
        self.rebuild("--user", "apod", expect=2)

    def test_args_after_dashes_go_to_podman(self):
        _, built = self.rebuild("go", "--", "--no-cache", "--pull=newer")
        self.assertEqual(built[0][3], ["build", "-t", "go", "-f", str(self.P.images / "Containerfile.go"),
                                       "--no-cache", "--pull=newer", str(self.P.images)])

    def test_only_apod_gets_a_fresh_clients_rev(self):
        _, built = self.rebuild("--", "--no-cache")
        args = built[0][3]
        i = args.index("--build-arg")
        self.assertRegex(args[i + 1], r"^CLIENTS_REV=\d+$")
        self.assertLess(i, args.index("--no-cache"))
        self.assertNotIn("--build-arg", built[1][3])

    def test_list_and_dry_run_build_nothing(self):
        self.log.write_text("")
        for args in (["images"], ["images", "list"]):
            r = subprocess.run([APOD, *args], env=self.env, cwd=self.tmp, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual([l.split()[0] for l in r.stdout.splitlines()], ["apod", "go", "zig"])
        self.assertEqual(self.log.read_text(), "")
        r, built = self.rebuild("--dry-run", "go")
        self.assertEqual(built, [])
        self.assertTrue(r.stdout.startswith("apod: rebuilding 1 image(s), in this order:\n  go "), r.stdout)
        self.assertIn("podman build -t go -f", r.stdout)

    def test_the_images_are_listed_before_the_first_build(self):
        r, _ = self.rebuild()
        lines = r.stdout.splitlines()
        self.assertEqual(lines[0], "apod: rebuilding 3 image(s), in this order:")
        self.assertEqual([l.split()[0] for l in lines[1:4]], ["apod", "go", "zig"])
        self.assertTrue(lines[4].startswith("+ podman build -t apod "), lines[4])

    def test_list_takes_no_podman_arguments(self):
        r = subprocess.run([APOD, "images", "list", "--dry-run"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)

    def test_stops_at_the_first_failure(self):
        r, built = self.rebuild(expect=1, extra_env={"STUB_FAIL_BUILD": "go"})
        self.assertEqual([b[0] for b in built], ["apod", "go"])
        self.assertIn("images: go failed; not building the rest", r.stderr)

    def image(self, name, text):
        f = self.P.images / f"Containerfile.{name}"
        f.write_text(text)
        self.addCleanup(f.unlink)

    def test_built_after_the_images_it_is_built_on(self):
        self.image("app", "# FROM nothing\nfrom --platform=linux/amd64 localhost/zig:latest AS base\n"
                          "COPY --from=go /usr/lib/go /opt/go\n")
        self.image("base", "FROM localhost/app\n")
        _, built = self.rebuild()
        self.assertEqual([b[0] for b in built], ["apod", "go", "zig", "app", "base"])
        r, built = self.rebuild("base", "app", "zig")
        self.assertEqual([b[0] for b in built], ["zig", "app", "base"])
        self.assertEqual([l.split()[0] for l in r.stdout.splitlines()[1:4]], ["zig", "app", "base"])

    def test_its_own_stages_and_itself_are_not_images(self):
        # aa's stage zig and go's FROM go (itself) don't order them: name order stays.
        self.image("aa", "FROM localhost/apod AS zig\nRUN true\nFROM zig\nCOPY --from=zig /a /a\n")
        (self.P.images / "Containerfile.go").write_text("FROM go\n")
        self.addCleanup((self.P.images / "Containerfile.go").write_text, "FROM localhost/apod\n")
        self.assertEqual([b[0] for b in self.rebuild()[1]], ["apod", "aa", "go", "zig"])

    def test_what_isnt_an_instruction_and_what_is(self):
        # Not instructions: a heredoc's body, a comment. Instructions: a continued FROM, CRLF
        # lines, a RUN --mount's from=, a FROM's ${ARG}, under # escape=`.
        self.image("aa", "RUN python3 - <<'EOF'\nfrom zig import x\nEOF\n# FROM zig\nCOPY --from= /a /a\n")
        self.image("ab", "FROM --platform=linux/amd64 \\\n  # a comment\n  localhost/zig\n")
        self.image("ac", "FROM localhost/apod\r\nCOPY --from=localhost/zig:latest /a /a\r\n")
        self.image("ad", "FROM localhost/apod\nRUN --network=none --mount=type=bind,from=zig,target=/z true\n")
        self.image("ae", "ARG BASE=localhost/zig\nFROM ${BASE}\n")
        self.image("af", "# escape=`\nFROM `\n  zig\n")
        r, built = self.rebuild()
        self.assertEqual(r.stderr, "")
        self.assertEqual([b[0] for b in built], ["apod", "aa", "go", "zig", "ab", "ac", "ad", "ae", "af"])

    def test_a_loop_builds_nothing_and_is_listed_in_name_order(self):
        self.image("aa", "FROM bb\n")
        self.image("bb", "FROM localhost/aa\n")
        self.image("cc", "FROM aa\n")
        r, built = self.rebuild(expect=2)
        self.assertEqual(built, [])
        self.assertIn("images: aa bb are built on each other in a loop", r.stderr)
        r = subprocess.run([APOD, "images"], env=self.env, cwd=self.tmp, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("in a loop", r.stderr)
        self.assertEqual([l.split()[0] for l in r.stdout.splitlines()], ["apod", "aa", "bb", "cc", "go", "zig"])

    def test_a_user_apod_image_is_refused(self):
        f = self.P.images / "Containerfile.apod"
        f.write_text("FROM scratch\n")
        self.addCleanup(f.unlink)
        r, built = self.rebuild(expect=2)
        self.assertEqual(built, [])


class SelinuxTest(Launcher, unittest.TestCase):
    """apod selinux install records the module's checksum; status says when the module loaded is
    older than this apod's (it lacks the rules for the Nix store)."""
    LAYOUT = "xdg"

    @classmethod
    def make_identities(cls):
        for name, body in (("selinuxenabled", "exit 0"), ("getenforce", "echo Enforcing"),
                           ("sudo", f'echo "$*" >> {cls.tmp}/sudo')):
            (cls.bin / name).write_text(f"#!/bin/sh\n{body}\n")
            (cls.bin / name).chmod(0o755)

    def selinux(self, *args):
        r = subprocess.run([APOD, "selinux", *args], env=self.env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout + r.stderr

    def test_install_then_status(self):
        self.addCleanup(lambda: self.P.selinux.unlink(missing_ok=True))
        self.P.selinux.parent.mkdir(parents=True, exist_ok=True)
        self.P.selinux.write_text("apod\n")  # loaded by an older apod
        self.assertIn("older than this apod's", self.selinux("status"))
        out = self.selinux("install")
        self.assertIn(f"semodule -i {HERE}/selinux/apod.cil", (self.tmp / "sudo").read_text())
        modsum = hashlib.sha256((HERE / "selinux/apod.cil").read_bytes()).hexdigest()
        self.assertEqual(self.P.selinux.read_text(), f"apod\n{modsum}\n")
        out = self.selinux("status")
        self.assertIn("keep SELinux labelling (module apod)", out)
        self.assertNotIn("older", out)


class VncTest(Launcher, unittest.TestCase):
    """apod vnc: a viewer on the broker's socket for a running pod's display (display/<broker
    session>.sock in the runtime folder), the pod picked by folder or session, or the only one."""
    LAYOUT = "xdg"

    @classmethod
    def make_identities(cls):
        cls.ddir = cls.P.runtime / "display"
        cls.ddir.mkdir(parents=True)
        cls.socks = []
        for b in ("b1", "b2"):
            s = socket.socket(socket.AF_UNIX)
            s.bind(str(cls.ddir / f"{b}.sock"))
            cls.socks.append(s)
        cls.addClassCleanup(lambda: [s.close() for s in cls.socks])
        (cls.bin / "fake-viewer").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {cls.tmp}/viewer\n")
        (cls.bin / "fake-viewer").chmod(0o755)

    def vnc(self, *args, pods=(), expect=0, cwd=None):
        """pods: (broker session, session, project); b3 has no display socket."""
        ps = json.dumps([{"Labels": {"apod.broker": b, "apod.session": s, "apod.project": p}} for b, s, p in pods])
        (self.tmp / "viewer").unlink(missing_ok=True)
        r = subprocess.run([APOD, "vnc", *args], env={**self.env, "STUB_PS": ps, "APOD_VNC_VIEWER": "fake-viewer"},
                           cwd=cwd or self.tmp, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, expect, r.stderr)
        v = self.tmp / "viewer"
        return r, (v.read_text().split("\n")[0] if v.exists() else None)

    def test_picks_the_pod(self):
        a = ("b1", "aaaa1111-0000", str(self.proj))
        b = ("b2", "bbbb2222-0000", str(self.m / "ro1"))
        c = ("b3", "cccc3333-0000", str(self.m / "rw1"))  # no display
        self.assertEqual(self.vnc(pods=[a, c])[1], str(self.ddir / "b1.sock"))  # the only one with a display
        r, _ = self.vnc(pods=[a, b, c], expect=2)
        self.assertIn("which pod?", r.stderr)
        self.assertIn("aaaa1111", r.stderr)
        self.assertNotIn("cccc3333", r.stderr)
        self.assertEqual(self.vnc(pods=[a, b], cwd=self.proj)[1], str(self.ddir / "b1.sock"))  # this folder's
        self.assertEqual(self.vnc(str(self.m / "ro1"), pods=[a, b])[1], str(self.ddir / "b2.sock"))
        self.assertEqual(self.vnc("bbbb", pods=[a, b])[1], str(self.ddir / "b2.sock"))
        r, _ = self.vnc("cccc", pods=[a, b, c], expect=2)
        self.assertIn("no pod with a display matches cccc", r.stderr)
        r, _ = self.vnc(pods=[c], expect=1)
        self.assertIn("no running pod has a display", r.stderr)
        r, _ = self.vnc("--nope", pods=[a], expect=2)
        self.assertIn("unknown option --nope", r.stderr)
        r, _ = self.vnc("--port", "80", pods=[a], expect=2)
        self.assertIn("from 1024 to 65535", r.stderr)
        # A pod without a session (-a bash): found by its folder all the same.
        d = ("b2", "", str(self.m / "ro1"))
        self.assertEqual(self.vnc(pods=[a, d], cwd=self.m / "ro1")[1], str(self.ddir / "b2.sock"))
        r, _ = self.vnc(pods=[a, d], expect=2)
        self.assertIn(f"            {self.m / 'ro1'}", r.stderr)  # an empty session column, the folder in its own


class VncBridgeTest(Launcher, unittest.TestCase):
    """apod vnc --port, and apod vnc without a viewer: a bridge from 127.0.0.1 to the broker's
    socket for the pod's display, with the vnc:// URL to open."""
    LAYOUT = "xdg"

    @classmethod
    def make_identities(cls):
        ddir = cls.P.runtime / "display"
        ddir.mkdir(parents=True)
        # The broker's socket for the pod: says hello, then echoes.
        class Echo(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.sendall(b"RFB 003.008\n")
                while d := self.request.recv(65536):
                    self.request.sendall(d)
        cls.srv = socketserver.ThreadingUnixStreamServer(str(ddir / "b1.sock"), Echo)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.srv.server_close)
        cls.addClassCleanup(cls.srv.shutdown)

    def bridge(self, *args, viewer="fake-viewer-not-there"):
        ps = json.dumps([{"Labels": {"apod.broker": "b1", "apod.session": "aaaa1111", "apod.project": str(self.proj)}}])
        p = subprocess.Popen([APOD, "vnc", *args], env={**self.env, "STUB_PS": ps, "APOD_VNC_VIEWER": viewer},
                             cwd=self.proj, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.terminate)
        lines = []
        while "vnc://" not in "".join(lines):
            line = p.stderr.readline()
            self.assertTrue(line, "".join(lines))
            lines.append(line)
        port = int(re.search(r"vnc://127\.0\.0\.1:(\d+)", lines[-1]).group(1))
        with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
            c.sendall(b"hi")
            c.shutdown(socket.SHUT_WR)
            got = b""
            while d := c.recv(65536):
                got += d
        self.assertEqual(got, b"RFB 003.008\nhi")
        return "".join(lines), port

    def free_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def test_at_most_eight_viewers(self):
        """Any local user can reach the port: at most 8 connections at once, the rest refused, and
        the bridge goes on serving."""
        ps = json.dumps([{"Labels": {"apod.broker": "b1", "apod.session": "aaaa1111", "apod.project": str(self.proj)}}])
        port = self.free_port()
        p = subprocess.Popen([APOD, "vnc", "--port", str(port)], env={**self.env, "STUB_PS": ps}, cwd=self.proj,
                             stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.terminate)
        while "vnc://" not in p.stderr.readline():
            pass
        held = []
        for _ in range(8):
            c = socket.create_connection(("127.0.0.1", port), timeout=10)
            self.assertEqual(c.recv(12), b"RFB 003.008\n")
            held.append(c)
        with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
            self.assertEqual(c.recv(64), b"")  # closed at once
        self.assertIn("refused a viewer: 8 already connected", p.stderr.readline())
        held.pop().close()
        time.sleep(0.3)
        with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
            self.assertEqual(c.recv(12), b"RFB 003.008\n")  # a slot again
        for c in held:
            c.close()

    def test_bad_default_port(self):
        ps = json.dumps([{"Labels": {"apod.broker": "b1", "apod.session": "aaaa1111", "apod.project": str(self.proj)}}])
        for bad in ("70000", "abc", "80"):
            r = subprocess.run([APOD, "vnc", "--port"], env={**self.env, "STUB_PS": ps, "APOD_VNC_PORT": bad},
                               cwd=self.proj, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn(f"APOD_VNC_PORT takes a port from 1024 to 65535, not {bad}", r.stderr)

    def test_without_a_viewer(self):
        out, _ = self.bridge()
        self.assertIn("no fake-viewer-not-there here: install TigerVNC's", out)
        self.assertIn("Any user of this machine can connect", out)

    def test_port(self):
        port = self.free_port()
        out, got = self.bridge("--port", str(port), viewer="true")  # a viewer here, but --port: the bridge
        self.assertEqual(got, port)
        self.assertNotIn("install TigerVNC", out)
        with socket.create_server(("127.0.0.1", 0)) as busy:
            n = busy.getsockname()[1]
            # The default port (APOD_VNC_PORT) in use: the next free one.
            self.env["APOD_VNC_PORT"] = str(n)
            try:
                _, got = self.bridge()
            finally:
                del self.env["APOD_VNC_PORT"]
            self.assertGreater(got, n)
            # The port asked for in use: refused.
            ps = json.dumps([{"Labels": {"apod.broker": "b1", "apod.session": "aaaa1111", "apod.project": str(self.proj)}}])
            r = subprocess.run([APOD, "vnc", "--port", str(n)], env={**self.env, "STUB_PS": ps}, cwd=self.proj,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn(f"can't listen on 127.0.0.1:{n}", r.stderr)


class ResumeTest(Launcher, unittest.TestCase):
    """apod resume: a stopped Claude or opencode session launched in the folder, relaunched with
    the options it was launched with, and the ones given after resume over them."""
    LAYOUT = "xdg"
    SID = "00000000-0000-4000-8000-000000000001"  # the first uuidgen of a launch

    @classmethod
    def make_identities(cls):
        cls.toml_identity("bot", '[gh]\nuser = "agentbot"\n[git]\nname = "Bot"\nemail = "bot@example.org"\n')
        cls.toml_identity("conn", 'broker = false\n[pod]\nconnectors = ["todoist"]\n')
        for name in ("pa", "pb"):
            f = cls.P.preset_file(name)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f'[pod]\nimage = "{name}image"\n')

    def setUp(self):
        self.P.history.unlink(missing_ok=True)
        (self.P.history.parent / "resume-done").unlink(missing_ok=True)

    def resume(self, *args, expect=0, extra_env=None):
        """Run apod resume; returns (podman argv, stderr). A new session: no terminal to ask in."""
        self.log.write_text("")
        r = subprocess.run([APOD, "resume", *args], env=dict(self.env, **(extra_env or {})), cwd=self.tmp,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
                           start_new_session=True)
        self.assertEqual(r.returncode, expect, r.stderr)
        return self.argv(), r.stderr

    def launched(self, *args, identity="bot", pane=None, prompts=("fix the widget",), answered=False):
        """A launch in the project, then its conversation as Claude saves it."""
        self.launch(identity, *args, extra_env={"HERDR_PANE_ID": pane} if pane else None)
        self.transcript(identity, self.SID, prompts, answered)

    def transcript(self, identity, sid, prompts=("fix the widget",), answered=False):
        """A conversation as Claude saves it (compact JSON lines, as Claude writes them)."""
        t = Path(self.P.identity(identity)["home"]) / ".claude/projects/-proj" / f"{sid}.jsonl"
        t.parent.mkdir(parents=True, exist_ok=True)
        entries = [{"type": "user", "message": {"content": p}} for p in prompts]
        if answered:
            entries.append({"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}})
        t.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries))

    def oc_session(self, identity, sid, title=None, prompts=("tidy the gadget",), updated=1796021361864):
        """An opencode session in opencode's database in the identity's home (the columns apod reads)."""
        import sqlite3
        db = Path(self.P.identity(identity)["home"]) / ".local/share/opencode/opencode.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE IF NOT EXISTS session_v2 (id text PRIMARY KEY, title text, time_updated integer)")
        c.execute("CREATE TABLE IF NOT EXISTS session_message (id text PRIMARY KEY, session_id text NOT NULL,"
                  " type text NOT NULL, seq integer NOT NULL, data text NOT NULL)")
        c.execute("INSERT OR REPLACE INTO session_v2 VALUES (?, ?, ?)", (sid, title, updated))
        for i, p in enumerate(prompts):
            c.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?)", (f"{sid}-{i}", sid, "user", i, json.dumps({"text": p})))
        c.commit()
        c.close()

    def history(self):
        return [json.loads(l) for l in self.P.history.read_text().splitlines()]

    def last_opts(self):
        last = json.loads(self.P.history.read_text().splitlines()[-1])
        self.assertEqual(last["session"], self.SID)
        return last["opts"]

    def has_broker(self, argv):
        return any(a.endswith(":/run/apod-broker") for a in argv)

    def test_not_a_session_a_running_pod_is_in(self):
        """A running pod's session isn't offered: the one its hook last said Claude is in (after
        /clear, /resume or --continue), else the one it was launched with."""
        a, b = "00000000-0000-4000-8000-0000000000a1", "00000000-0000-4000-8000-0000000000b2"
        home = Path(self.P.identity("bot")["home"]) / ".claude/projects/-proj"
        home.mkdir(parents=True, exist_ok=True)
        lines = []
        for i, sid in enumerate((a, b)):
            (home / f"{sid}.jsonl").write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
            lines.append(json.dumps({"ts": i, "identity": "bot", "agent": "claude", "project": str(self.proj),
                                     "session": sid, "worklog": sid, "pane": None, "opts": ["bot"]}))
        self.P.history.parent.mkdir(parents=True, exist_ok=True)
        self.P.history.write_text("\n".join(lines) + "\n")
        wl = self.tmp / "running-worklog"
        wl.mkdir(exist_ok=True)
        ps = json.dumps([{"Labels": {"apod.session": a, "apod.worklog": str(wl)}}])
        argv, _ = self.resume("--latest", str(self.proj), extra_env={"STUB_PS": ps})
        self.assertEqual(argv[argv.index("--resume") + 1], b)  # launched with a: b is free
        (wl / ".apod-session").write_text(f"{b} saved\n")
        argv, _ = self.resume("--latest", str(self.proj), extra_env={"STUB_PS": ps})
        self.assertEqual(argv[argv.index("--resume") + 1], a)  # it went on to b: a is free
        (wl / ".apod-session").unlink()
        os.mkfifo(wl / ".apod-session")  # what the pod put there can't hold apod up
        argv, _ = self.resume("--latest", str(self.proj), extra_env={"STUB_PS": ps})
        self.assertEqual(argv[argv.index("--resume") + 1], b)

    def test_the_options_it_was_launched_with(self):
        self.launched("--ro", str(self.m / "ro1"))
        argv, err = self.resume("--latest", str(self.proj))
        self.assertEqual(argv[argv.index("--resume") + 1], self.SID)
        self.assertIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1:ro", argv)  # (no :z: a broker pod)
        self.assertIn("fix the widget\n", err)
        self.assertEqual(self.last_opts(), ["bot", "--ro", str(self.m / "ro1")])

    def test_more_options(self):
        """After the recorded ones: --scope adds, --rw over a recorded --ro makes it read-write,
        --role replaces. The relaunch records them, and the next resume keeps them."""
        ro1, rw = str(self.m / "ro1"), str(self.m / "cli-rw")
        self.launched("--ro", ro1, "--scope", "gh:acme/gadget", pane="p1")
        self.assertEqual(self.broker_note()[0], "")
        # In the tab that launched it: no question, with the options before or after the folder.
        for opts in (["--scope", "gh:acme/other", "--rw", ro1, "--rw", rw, "--role", "dev", str(self.proj)],
                     [str(self.proj), "--scope", "gh:acme/other", "--rw", ro1, "--rw", rw, "--role", "dev"]):
            with self.subTest(opts=opts):
                argv, err = self.resume(*opts, extra_env={"HERDR_PANE_ID": "p1"})
                self.assertIn("this tab (HERDR_PANE_ID:p1) launched it", err)
                self.assertIn(f"fix the widget, adding --scope gh:acme/other --rw {ro1} --rw {rw} --role dev\n", err)
                self.assertEqual(argv[argv.index("--resume") + 1], self.SID)
                self.assertIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1", argv)
                self.assertNotIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1:ro", argv)
                self.assertIn("@TMP@/mounts/cli-rw:@TMP@/mounts/cli-rw", argv)
                role, scope = self.broker_note()
                self.assertEqual(role, "dev")
                for s in ("gh:acme/gadget", "gh:acme/other", "gh:acme/widget"):
                    self.assertIn(s, scope)
                # The recorded --ro of ro1 is left out: the given --rw decides.
                self.assertEqual(self.last_opts(), ["bot", "--scope", "gh:acme/gadget", "--scope", "gh:acme/other",
                                                    "--rw", ro1, "--rw", rw, "--role", "dev"])
                # Back to the first launch alone, for the next subtest.
                self.P.history.write_text(self.P.history.read_text().splitlines(keepends=True)[0])
        # The same options again don't make the history grow; the next resume keeps them.
        want = ["bot", "--ro", ro1, "--scope", "gh:acme/gadget", "--role", "dev", "--scope", "gh:acme/other"]
        for _ in range(2):
            self.resume("--latest", "--role", "dev", "--scope", "gh:acme/other", str(self.proj))
            self.assertEqual(self.last_opts(), want)
        argv, err = self.resume("--latest", str(self.proj))
        self.assertNotIn("adding", err)
        self.assertEqual(self.broker_note(), ("dev", ["gh:acme/gadget", "gh:acme/other", "gh:acme/widget"]))
        self.assertEqual(self.last_opts(), want)

    def test_a_given_preset_replaces_the_recorded_one(self):
        """-p given to resume replaces the recorded presets, with a warning, so no collision."""
        self.launched("-p", "pa")
        argv, err = self.resume("--latest", "-p", "pb", str(self.proj))
        self.assertIn("pbimage", argv)
        self.assertNotIn("paimage", argv)
        self.assertIn("replaces the session's recorded preset(s) pa", err)
        self.assertEqual(self.last_opts(), ["bot", "-p", "pb"])
        argv, err = self.resume("--latest", str(self.proj))  # the next resume keeps pb
        self.assertIn("pbimage", argv)
        self.assertNotIn("replaces", err)

    def test_the_broker_on_or_off(self):
        """--role, --scope or --gh-user given: a recorded --no-broker is left out. --no-broker
        given: the recorded --role, --scope and --gh-user are."""
        self.launched("--no-broker")
        self.assertFalse(self.has_broker(self.argv()))
        argv, _ = self.resume("--latest", "--role", "dev", "--scope", "gh:acme/other", str(self.proj))
        self.assertTrue(self.has_broker(argv))
        self.assertEqual(self.broker_note()[0], "dev")
        self.assertEqual(self.last_opts(), ["bot", "--role", "dev", "--scope", "gh:acme/other"])
        argv, _ = self.resume("--latest", "--no-broker", str(self.proj))
        self.assertFalse(self.has_broker(argv))
        self.assertEqual(self.last_opts(), ["bot", "--no-broker"])

    def test_connectors(self):
        """-c adds to the session's connectors: the identity's when it was launched without -c;
        none turns them off, and a group after none turns that one on."""
        def enabled():
            m = re.search(r"claude\.ai connectors enabled for this run: ([^.]*)\.", self.log.read_text())
            return m.group(1).split() if m else []
        self.launched(identity="conn")
        self.assertEqual(enabled(), ["todoist"])
        for opts, want, recorded in ((["-c", "notion"], ["todoist", "notion"], ["-c", "todoist", "-c", "notion"]),
                                     (["-c", "none"], [], ["-c", "todoist", "-c", "notion", "-c", "none"]),
                                     (["-c", "gdoc"], ["gdoc"], ["-c", "todoist", "-c", "notion", "-c", "none",
                                                                 "-c", "gdoc"])):
            with self.subTest(opts=opts):
                self.resume("--latest", *opts, str(self.proj))
                self.assertEqual(enabled(), want)
                self.assertEqual(self.last_opts(), ["conn", *recorded])
        # The same at launch: none turns off the groups before it.
        self.launch("conn", "-c", "gdoc,none", "-c", "notion")
        self.assertEqual(enabled(), ["notion"])
        self.launch("conn", "-c", "gdoc", "-c", "none")
        self.assertEqual(enabled(), [])

    def test_a_session_without_a_prompt_to_show(self):
        """One with only a slash command, answered: labelled with the command. A path with a space
        is shown quoted."""
        self.launched(prompts=("<command-name>/model</command-name>\n            <command-message>model</command-message>\n"
                               "            <command-args></command-args>",
                               "<local-command-stdout>x</local-command-stdout>"), answered=True)
        spaced = self.m / "a b"
        spaced.mkdir(exist_ok=True)
        argv, err = self.resume("--latest", "--rw", str(spaced), str(self.proj))
        self.assertEqual(argv[argv.index("--resume") + 1], self.SID)
        self.assertIn("  bot  claude    /model, adding --rw " + str(spaced).replace(" ", "\\ ") + "\n", err)

    def test_no_conversation(self):
        """Only commands, no answer: not listed, and resume says why the latest launch isn't. A
        prompt after a command is the label, not the command's indented tags."""
        cmd = "<command-name>/clear</command-name>\n            <command-message>clear</command-message>\n            <command-args></command-args>"
        self.launched(prompts=(cmd,))
        _, err = self.resume("--latest", str(self.proj), expect=2)
        self.assertIn("isn't listed: it has no conversation", err)
        self.assertIn("apod: nothing to resume in", err)
        self.launched(prompts=(cmd, "  fix the widget\nand the gadget"))
        argv, err = self.resume("--latest", str(self.proj))
        self.assertIn("  bot  claude    fix the widget\n", err)
        self.assertNotIn("<command", err)
        self.assertNotIn("isn't listed", err)

    def test_opencode_session_ids(self):
        """An opencode launch gets a session id in opencode's own format, newest first, passed with
        --session (-n NAME is its title); --session ID is the session; --continue records none."""
        def launch(*args):
            argv, _ = self.launch("bot", "-a", "opencode", *args)
            return argv, self.history()[-1]["session"]
        ids = []
        for _ in range(2):
            argv, sid = launch()
            self.assertRegex(sid, r"^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$")
            self.assertEqual(argv[argv.index("--session") + 1], sid)
            ids.append(sid)
        self.assertLess(ids[1], ids[0])  # opencode's ids sort newest first
        argv, sid = launch("-n", "named")
        self.assertRegex(sid, r"^ses_")
        self.assertEqual(argv.count("--session"), 1)
        argv, sid = launch(str(self.proj), "--", "-s", "ses_given")
        self.assertEqual((sid, argv.count("--session")), ("ses_given", 0))
        argv, sid = launch(str(self.proj), "--", "--continue")
        self.assertEqual((sid, argv.count("--session")), (None, 0))
        self.assertEqual(self.history()[-1]["worklog"][:8], "00000000")  # a new log, as a bash launch
        # A subcommand has its own sessions, or none: no --session, none recorded, -n ignored.
        for args in (["--", "run", "fix it"], ["--", "--log-level", "debug", "serve"]):
            with self.subTest(args=args):
                argv, sid = launch(str(self.proj), *args)
                self.assertEqual((sid, argv.count("--session")), (None, 0))
        _, err = self.launch("bot", "-a", "opencode", "-n", "x", self.proj, "--", "run", "hi")
        self.assertIn("apod: -n names a new opencode session; ignored with opencode run", err)
        self.assertNotIn("apod-opencode", self.argv())
        # The folder to start in is no subcommand.
        argv, sid = launch(str(self.proj), "--", str(self.proj))
        self.assertEqual(argv[argv.index("--session") + 1], sid)

    def test_opencode(self):
        """A stopped opencode session: listed by agent, with its title or else its first prompt,
        relaunched with -a opencode -- --session ID. Without a conversation, not listed."""
        self.launch("bot", "-a", "opencode", "--ro", str(self.m / "ro1"))
        sid = self.history()[-1]["session"]
        _, err = self.resume("--latest", str(self.proj), expect=2)
        self.assertIn("(opencode, ", err)
        self.assertIn("isn't listed: it has no conversation", err)
        for title, label in (("Tidy the gadget", "Tidy the gadget"), ("New session - 2026-12-04T10:31:02.123Z", "tidy the gadget"),
                             (None, "tidy the gadget"), ("New session handling", "New session handling")):
            with self.subTest(title=title):
                self.oc_session("bot", sid, title)
                argv, err = self.resume("--latest", str(self.proj))
                self.assertIn(f"  bot  opencode  {label}\n", err)
                self.assertEqual(argv[argv.index("--session") + 1], sid)
                self.assertEqual(argv.count("--session"), 1)
                self.assertIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1:ro", argv)
                last = self.history()[-1]
                self.assertEqual((last["agent"], last["session"], last["worklog"]), ("opencode", sid, sid))
                self.assertEqual(last["opts"], ["bot", "-a", "opencode", "--ro", str(self.m / "ro1")])
                self.P.history.write_text(self.P.history.read_text().splitlines(keepends=True)[0])
                Path(self.P.identity("bot")["home"], ".local/share/opencode/opencode.db").unlink()
        # A row without its time of last change: not listed, said, and no traceback.
        self.oc_session("bot", sid, "Tidy the gadget", updated=None)
        _, err = self.resume("--latest", str(self.proj), expect=2)
        self.assertIn("isn't listed: opencode's database couldn't be read", err)
        self.assertNotIn("Traceback", err)
        Path(self.P.identity("bot")["home"], ".local/share/opencode/opencode.db").unlink()

    def entries(self, *rows):
        """History rows (ts, identity, agent, session, pane), in the project."""
        proj = os.path.realpath(self.proj)
        def entry(ts, identity, agent, session, pane=None):
            return json.dumps({"ts": ts, "identity": identity, "agent": agent, "project": proj, "session": session,
                               "worklog": "w", "pane": pane, "opts": [identity] + (["-a", agent] if agent != "claude" else [])})
        self.P.history.parent.mkdir(parents=True, exist_ok=True)
        self.P.history.write_text("".join(entry(*e) + "\n" for e in rows))

    def changed_at(self, identity, sid, secs):
        t = Path(self.P.identity(identity)["home"]) / ".claude/projects/-proj" / f"{sid}.jsonl"
        os.utime(t, (secs, secs))

    def test_the_last_changed_first(self):
        """Listed by last change, not by launch nor identity; a latest launch that recorded no
        session is said; the tab's own newest launch goes first."""
        a, b = "00000000-0000-4000-8000-0000000000aa", "00000000-0000-4000-8000-0000000000bb"
        self.transcript("conn", a, ("the conn one",))
        self.transcript("bot", b, ("the bot one",))
        self.changed_at("conn", a, 2_000_000_000)
        self.changed_at("bot", b, 1_900_000_000)
        # b launched last, and in the latest launch's identity; a changed last.
        self.entries((100, "conn", "claude", a, "HERDR_PANE_ID:p1"), (200, "bot", "claude", b, "HERDR_PANE_ID:p1"),
                     (300, "bot", "bash", None))
        argv, err = self.resume("--latest", str(self.proj))
        self.assertEqual(argv[argv.index("--resume") + 1], a)
        self.assertIn("conn  claude    the conn one\n", err)
        self.assertRegex(err, r"the latest launch here \(bash, [^)]*, identity bot\) isn't listed: it recorded no session")
        self.changed_at("bot", b, 2_100_000_000)
        argv, _ = self.resume("--latest", str(self.proj))
        self.assertEqual(argv[argv.index("--resume") + 1], b)
        # The tab's own newest launch, not the last changed (the history as before the relaunches).
        self.changed_at("conn", a, 2_200_000_000)
        self.entries((100, "conn", "claude", a, "HERDR_PANE_ID:p1"), (200, "bot", "claude", b, "HERDR_PANE_ID:p1"))
        argv, err = self.resume(str(self.proj), extra_env={"HERDR_PANE_ID": "p1"})
        self.assertEqual(argv[argv.index("--resume") + 1], b)
        self.assertIn("this tab (HERDR_PANE_ID:p1) launched it", err)

    def test_the_only_one(self):
        """One session to resume, launched from another tab: resumed without asking."""
        self.launched(pane="p1")
        argv, err = self.resume(str(self.proj), extra_env={"HERDR_PANE_ID": "p2"})
        self.assertEqual(argv[argv.index("--resume") + 1], self.SID)
        self.assertIn("apod: the only session to resume here", err)

    def test_marked_done(self):
        """A session marked done isn't offered, until it's launched again; its transcript stays."""
        a, b = "00000000-0000-4000-8000-0000000000aa", "00000000-0000-4000-8000-0000000000bb"
        self.transcript("bot", a, ("the first one",))
        self.transcript("bot", b, ("the second one",))
        self.changed_at("bot", a, 2_000_000_000)
        self.changed_at("bot", b, 1_900_000_000)
        self.entries((100, "bot", "claude", b), (200, "bot", "claude", a))
        done = self.P.history.parent / "resume-done"
        done.write_text(f"50 {b}\n250 {a}\n")  # b, marked before its launch, stays
        argv, err = self.resume(str(self.proj))
        self.assertEqual(argv[argv.index("--resume") + 1], b)
        self.assertIn("isn't listed: it was marked done", err)
        done.write_text(f"250 {a}\n250 {b}\n")
        self.entries((100, "bot", "claude", b), (200, "bot", "claude", a))  # (not the relaunch)
        _, err = self.resume(str(self.proj), expect=2)
        self.assertIn("apod: nothing to resume in", err)
        self.entries((100, "bot", "claude", b), (200, "bot", "claude", a), (300, "bot", "claude", a))
        argv, _ = self.resume(str(self.proj))
        self.assertEqual(argv[argv.index("--resume") + 1], a)
        _, err = self.resume("--done", "--role", "dev", str(self.proj), expect=2)
        self.assertIn("usage: apod resume", err)

    def test_mark_done(self):
        """apod resume --done lists the sessions, and marks those chosen, in its terminal."""
        a, b = "00000000-0000-4000-8000-0000000000aa", "00000000-0000-4000-8000-0000000000bb"
        self.transcript("bot", a, ("the first one",))
        self.transcript("bot", b, ("the second one",))
        self.changed_at("bot", a, 2_000_000_000)
        self.changed_at("bot", b, 1_900_000_000)
        self.entries((100, "bot", "claude", b), (200, "bot", "claude", a))
        code, err = self.mark_done("1")  # the first listed: a, the last changed
        self.assertEqual(code, 0, err)
        self.assertIn(" 1) ", err)
        self.assertIn("apod: done: ", err)
        self.assertIn("the first one", err)
        self.assertRegex((self.P.history.parent / "resume-done").read_text(), rf"^\d+ {a}\n$")
        argv, err = self.resume(str(self.proj))
        self.assertEqual(argv[argv.index("--resume") + 1], b)

    def mark_done(self, answer):
        """Run apod resume --done in a terminal of its own, answering it; returns (code, stderr)."""
        import fcntl
        import pty
        import termios
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)

        def ctty():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        os.write(master, answer.encode() + b"\n")
        p = subprocess.Popen([APOD, "resume", "--done", str(self.proj)], env=self.env, cwd=self.tmp, stdin=slave,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=ctty)
        os.close(slave)
        _, err = p.communicate(timeout=120)
        return p.returncode, err

    def test_mark_done_choices(self):
        """apod resume --done takes numbers apart by commas, spaces or semicolons, ranges and all; a
        number given twice is marked once; one not in the list marks nothing, and nothing or none
        cancels."""
        ids = [f"00000000-0000-4000-8000-0000000000{i:02x}" for i in range(1, 6)]
        for i, sid in enumerate(ids):
            self.transcript("bot", sid, (f"session {i + 1}",))
            self.changed_at("bot", sid, 2_000_000_000 - i)  # listed in this order
        self.entries(*((100 + i, "bot", "claude", sid) for i, sid in enumerate(ids)))
        done = self.P.history.parent / "resume-done"
        for bad in ("2,6", "0", "x", "1-9", "18446744073709551617", "1-18446744073709551617"):
            code, err = self.mark_done(bad)
            self.assertEqual(code, 2, err)
            self.assertIn("no such choice", err)
            self.assertFalse(done.exists() and done.read_text(), bad)
        for cancel in ("", " None "):
            code, err = self.mark_done(cancel)
            self.assertEqual(code, 0, err)
            self.assertIn("nothing marked", err)
            self.assertFalse(done.exists() and done.read_text(), cancel)
        code, err = self.mark_done(" 4-3, 1;01  1,")
        self.assertEqual(code, 0, err)
        self.assertEqual([l.split()[1] for l in done.read_text().splitlines()], [ids[2], ids[3], ids[0]])
        code, err = self.mark_done("ALL")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(l.split()[1] for l in done.read_text().splitlines()[3:]), [ids[1], ids[4]])

    def test_a_session_name(self):
        """-n names a Claude session (claude --name). opencode can't name one from its command line:
        in the pod, the session is created with apod's id for it and the name as its title, then
        opened. Not for bash, nor an opencode session of the agent's arguments."""
        argv, _ = self.launch("bot", "-n", "my feature")
        self.assertIn("--name\nmy feature", "\n".join(argv))
        self.assertNotIn("-n", self.last_opts())  # not recorded: a resume keeps the session's name
        self.launch("bot", "-a", "opencode", "-n", "my \"feature\"")
        sid = self.history()[-1]["session"]
        log = self.log.read_text()  # (the script is several lines: not self.argv())
        self.assertIn("\nsh\n-c\nout=$(opencode api --standalone session.create", log)
        self.assertIn(f'\napod-opencode\n{{"id":"{sid}","title":"my \\"feature\\""}}\nmy "feature"\n--session\n{sid}\n', log)
        _, err = self.launch("bot", "-a", "opencode", "-n", "x", self.proj, "--", "--continue")
        self.assertIn("apod: -n names a new opencode session; ignored with --session or --continue", err)
        self.assertNotIn("apod-opencode", self.argv())
        argv, err = self.launch("bot", "-a", "bash", "-n", "my feature")
        self.assertIn("apod: -n only applies to claude and opencode; ignored for bash", err)
        self.assertNotIn("my feature", argv)

    def test_refused(self):
        self.launched()
        for args, msg in ((["-a", "bash"], "apod: resume relaunches the session's own agent: -a doesn't apply"),
                          (["--scope"], "usage: apod resume"), (["--nope"], "usage: apod resume"),
                          ([str(self.proj), str(self.proj)], "usage: apod resume")):
            with self.subTest(args=args):
                argv, err = self.resume("--latest", *args, expect=2)
                self.assertIn(msg, err)
                self.assertEqual(argv, [], "no pod")
        # What the launch refuses, it refuses.
        _, err = self.resume("--latest", "--rw", str(self.m / "missing"), str(self.proj), expect=2)
        self.assertIn(f"apod: no such path: {self.m}/missing", err)
        argv, err = self.resume("--latest", "--scope", "gh:acme/other:maintain,", str(self.proj), expect=2)
        self.assertIn("apod broker: scope entry 'gh:acme/other:maintain,': 'maintain,' isn't a level of gh", err)
        self.assertEqual(argv, [], "no pod")

    def test_a_malformed_recorded_scope_is_left_out(self):
        """Recorded before the broker checked entries: left out, with a warning, and the relaunch
        records the others."""
        self.launched("--scope", "gh:acme/gadget")
        h = self.P.history.read_text().replace('"gh:acme/gadget"', '"gh:acme/gadget:maintain,", "--scope", "gh:acme/other"')
        self.P.history.write_text(h)
        argv, err = self.resume("--latest", str(self.proj))
        self.assertIn("apod: ignoring a --scope recorded for this session: scope entry 'gh:acme/gadget:maintain,': "
                      "'maintain,' isn't a level of gh", err)
        self.assertEqual(argv[argv.index("--resume") + 1], self.SID)
        self.assertEqual(self.broker_note()[1], ["gh:acme/other", "gh:acme/widget"])
        self.assertEqual(self.last_opts(), ["bot", "--scope", "gh:acme/other"])


class ProgramResumeTest(Launcher, unittest.TestCase):
    """OSC 7577 (the Program Resume Protocol): in a terminal that gives a token, a Claude launch
    reports how to resume its session, signed with the token, which nothing apod starts gets; and
    clears the report when the pod ends, unless the terminal hung up."""
    LAYOUT = "xdg"
    SID = "00000000-0000-4000-8000-000000000001"
    TOKEN = "Tok_en-0123456789abcdefghij"

    @classmethod
    def make_identities(cls):
        cls.toml_identity("bot", '[gh]\nuser = "agentbot"\n[git]\nname = "Bot"\nemail = "bot@example.org"\n')
        cls.toml_identity("nob", 'broker = false\n[pod]\nenv_from = ["OSC7577_TOKEN"]\n')
        cls.toml_identity("key", f'broker = false\n[ssh-agent]\nkey = "{cls.tmp / "key"}"\n')

    def setUp(self):
        self.P.history.unlink(missing_ok=True)

    def run_in_terminal(self, *args, cmd=None, token=TOKEN, extra_env=None, expect=0):
        """Run apod on a pty of its own (its controlling terminal, /dev/tty); returns the OSC 7577
        reports it wrote there, as (body, mac) pairs, and stderr."""
        import fcntl
        import pty
        import termios
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        env = dict(self.env, STUB_ENV_SEEN="OSC7577_TOKEN", APOD_OSC7577_POLL="0.2", **(extra_env or {}))
        if token is not None:
            env["OSC7577_TOKEN"] = token
        (self.tmp / "uuid-count").unlink(missing_ok=True)
        (self.tmp / "env-seen").unlink(missing_ok=True)
        self.log.write_text("")

        def ctty():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        cmd = cmd or [APOD, *args, *([] if "--" in args else [str(self.proj)])]
        p = subprocess.Popen(cmd, env=env, cwd=self.proj, stdin=slave,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=ctty)
        os.close(slave)
        out = b""
        while True:  # until apod and all it started have closed the pty
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        _, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, expect, err)
        reports = re.findall(rb"\x1b\]7577;([^\x07\x1b]*):mac=([0-9a-f]{64})\x1b\\", out)
        return [(b.decode(), m.decode()) for b, m in reports], err

    def decode(self, body, mac, token=TOKEN):
        """A report's keys, its argv and cwd decoded, after checking its mac and time."""
        import base64
        import hashlib
        import time
        self.assertEqual(hashlib.sha256(f"{body}:{token}".encode()).hexdigest(), mac)
        keys = dict(pair.split("=", 1) for pair in body.split(":"))
        self.assertLess(abs(int(keys["time"]) - time.time()), 60)
        self.assertRegex(keys["pid"], r"^[1-9][0-9]*$")
        for k in ("argv", "cwd"):
            if k in keys:
                keys[k] = [base64.b64decode(e).decode() for e in keys[k].split(",")]
        return keys

    def test_a_claude_launch_reports_its_resume_command_then_clears_it(self):
        for identity in ("bot", "nob", "key"):  # broker, no broker (apod would exec podman), ssh-agent
            with self.subTest(identity=identity):
                reports, _ = self.run_in_terminal(identity, "--ro", str(self.m / "ro1"))
                self.assertEqual(len(reports), 2, reports)
                first, last = (self.decode(*r) for r in reports)
                # A new session: nothing to resume yet, so the launch again.
                self.assertEqual(first["argv"], [str(APOD), identity, "--ro", str(self.m / "ro1"), str(self.proj)])
                self.assertEqual(first["cwd"], [str(self.proj)])
                self.assertEqual(last, {"pid": first["pid"], "time": last["time"], "clear": "1"})
                self.assertEqual((self.tmp / "env-seen").read_text(), "no\n")  # podman never got the token

    def test_the_resumed_launch_reports_the_same(self):
        """The reported command, run again, reports itself again: the launch, and apod resume's
        relaunch with --resume."""
        reports, _ = self.run_in_terminal("bot")
        argv = self.decode(*reports[0])["argv"]
        again, _ = self.run_in_terminal(cmd=argv)
        self.assertEqual(self.decode(*again[0])["argv"], argv)
        t = Path(self.P.identity("bot")["home"]) / ".claude/projects/-proj" / f"{self.SID}.jsonl"
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
        resumed, _ = self.run_in_terminal(cmd=[str(APOD), "resume", "--latest"])
        argv = self.decode(*resumed[0])["argv"]
        self.assertEqual(argv, [str(APOD), "bot", str(self.proj), "--", "--resume", self.SID])
        again, _ = self.run_in_terminal(cmd=argv)
        self.assertEqual(self.decode(*again[0])["argv"], argv)

    def hook_events(self, *events):
        f = self.tmp / "hook-events"
        f.write_text("".join(json.dumps(e) + "\n" for e in events))
        return {"STUB_HOOK_EVENTS": str(f)}

    def test_the_hook_follows_the_session(self):
        """The hook in the pod tells apod the session Claude is in: the first prompt makes it one to
        resume; /clear starts a new one, which has nothing to resume until its own first prompt, and
        is recorded for apod resume. What isn't a session id is left alone."""
        sid2 = "00000000-0000-4000-8000-0000000000aa"
        ss = lambda sid, src: {"session_id": sid, "hook_event_name": "SessionStart", "source": src}
        prompt = lambda sid: {"session_id": sid, "hook_event_name": "UserPromptSubmit", "prompt": "go"}
        env = self.hook_events(ss(self.SID, "startup"), prompt(self.SID), prompt(self.SID), ss(sid2, "clear"),
                               prompt("../../etc/passwd"), {"session_id": sid2, "hook_event_name": "SessionStart",
                                                           "source": "startup", "agent_id": "a1"},
                               prompt(sid2))
        reports, _ = self.run_in_terminal("bot", extra_env=env)
        plain = [str(APOD), "bot", str(self.proj)]
        self.assertEqual([self.decode(*r).get("argv") for r in reports],
                         [plain, plain + ["--", "--resume", self.SID], plain, plain + ["--", "--resume", sid2], None])
        self.assertEqual([json.loads(l)["session"] for l in self.P.history.read_text().splitlines()],
                         [self.SID, sid2])

    def test_the_hook_tells_a_session_apod_didnt_know(self):
        """--continue: no report until the hook says which session Claude went on with."""
        sid = "00000000-0000-4000-8000-0000000000bb"
        env = self.hook_events({"session_id": sid, "hook_event_name": "SessionStart", "source": "resume"})
        reports, _ = self.run_in_terminal("bot", str(self.proj), "--", "--continue", extra_env=env)
        self.assertEqual([self.decode(*r).get("argv") for r in reports],
                         [[str(APOD), "bot", str(self.proj), "--", "--resume", sid], None])
        self.assertEqual([json.loads(l)["session"] for l in self.P.history.read_text().splitlines()], [None, sid])

    def test_no_report(self):
        """Without a token, with APOD_OSC7577=0, for another agent, and for a Claude run whose session
        apod doesn't know: nothing is written."""
        for args, kw in ((("bot",), {"token": None}), (("bot",), {"extra_env": {"APOD_OSC7577": "0"}}),
                         (("bot", "-a", "bash"), {}), (("bot", "-a", "opencode"), {})):
            with self.subTest(args=args, kw=kw):
                reports, _ = self.run_in_terminal(*args, **kw)
                self.assertEqual(reports, [])
                self.assertEqual((self.tmp / "env-seen").read_text(), "no\n")
        # Until the hook says which session it is: only the clear at the end.
        for args, kw in ((("bot", str(self.proj), "--", "--continue"), {}),
                         (("bot", str(self.proj), "--", "--resume", "auth bug"), {}),  # a search, not an id
                         (("bot", str(self.proj), "--", "--resume", self.SID, "--fork-session"), {})):
            with self.subTest(args=args, kw=kw):
                reports, _ = self.run_in_terminal(*args, **kw)
                self.assertEqual([self.decode(*r).get("clear") for r in reports], ["1"])
                self.assertEqual((self.tmp / "env-seen").read_text(), "no\n")
                if "--" in args:  # nor a session in the history
                    self.assertIsNone(json.loads(self.P.history.read_text().splitlines()[-1])["session"])

    def test_resume_by_id(self):
        for args in (("--resume", self.SID.upper()), (f"--resume={self.SID}",), ("-r", self.SID)):
            with self.subTest(args=args):
                reports, _ = self.run_in_terminal("bot", str(self.proj), "--", *args)
                self.assertEqual(self.decode(*reports[0])["argv"][-1], self.SID)  # as Claude writes it
                self.assertEqual(json.loads(self.P.history.read_text().splitlines()[-1])["session"], self.SID)
                self.assertNotIn("--session-id", self.argv())

    def test_no_hash_tool_no_report(self):
        """Without sha256sum or shasum, the launch goes on without a report."""
        nohash = self.tmp / "nohash"
        nohash.mkdir(exist_ok=True)
        for t in ("sha256sum", "shasum"):
            (nohash / t).write_text("#!/bin/sh\nexit 127\n")
            (nohash / t).chmod(0o755)
        reports, _ = self.run_in_terminal("bot", extra_env={"PATH": f"{nohash}:{self.env['PATH']}"})
        self.assertEqual(reports, [])
        self.assertIn("--session-id", self.argv())  # the pod was launched

    def test_env_from_never_passes_the_token(self):
        _, err = self.run_in_terminal("nob")
        self.assertIn("apod: OSC7577_TOKEN ([pod] env_from) is never passed to the pod", err)
        self.assertNotIn("-e OSC7577_TOKEN", " ".join(self.argv()))

    def test_kept_when_apod_is_hung_up_on(self):
        """apod gets SIGHUP or SIGTERM (the terminal going away): it stops the pod, and the report
        stays. A pod that ends by itself, whatever its status (podman stop: 143), is cleared."""
        import time
        for identity in ("bot", "nob"):
            for sig in ("HUP", "TERM"):
                with self.subTest(identity=identity, sig=sig):
                    t = time.monotonic()
                    reports, _ = self.run_in_terminal(identity, extra_env={"STUB_KILL_PARENT": sig}, expect=130)
                    self.assertLess(time.monotonic() - t, 15)  # the pod was stopped, not waited for
                    self.assertEqual([("argv" in self.decode(*r)) for r in reports], [True])
        for code in (1, 129, 143):
            with self.subTest(code=code):
                reports, _ = self.run_in_terminal("bot", extra_env={"STUB_EXIT": str(code)}, expect=code)
                self.assertEqual([self.decode(*r).get("clear") for r in reports], [None, "1"])

    def test_a_session_id_given(self):
        """--session-id: a new session with that id, recorded, and reported as the launch."""
        sid = "00000000-0000-4000-8000-0000000000CC"
        reports, _ = self.run_in_terminal("bot", str(self.proj), "--", "--session-id", sid)
        self.assertEqual(self.decode(*reports[0])["argv"], [str(APOD), "bot", str(self.proj)])
        self.assertEqual(self.argv().count("--session-id"), 1)
        self.assertEqual(json.loads(self.P.history.read_text().splitlines()[-1])["session"], sid.lower())

    def test_the_name_until_the_first_message(self):
        """-n: the relaunch of a session with no message yet is named too; a resume keeps its name."""
        env = self.hook_events({"session_id": self.SID, "hook_event_name": "UserPromptSubmit", "prompt": "go"})
        reports, _ = self.run_in_terminal("bot", "-n", "auth fix", extra_env=env)
        self.assertEqual([self.decode(*r).get("argv") for r in reports],
                         [[str(APOD), "bot", "-n", "auth fix", str(self.proj)],
                          [str(APOD), "bot", str(self.proj), "--", "--resume", self.SID], None])

    def test_a_report_longer_than_the_minimum_limit_clears_first(self):
        scopes = [a for i in range(40) for a in ("--scope", f"gh:acme/a-rather-long-repository-name-{i:03}")]
        reports, _ = self.run_in_terminal("bot", *scopes)
        keys = [self.decode(*r) for r in reports]
        self.assertEqual([k.get("clear") for k in keys], ["1", None, "1"])
        self.assertEqual(keys[1]["argv"][2:-1], scopes)
        self.assertGreater(len(reports[1][0]) + 78, 2048)

    def test_an_argument_that_cant_be_reported_clears(self):
        weird = self.m / "new\nline"
        weird.mkdir(exist_ok=True)
        reports, _ = self.run_in_terminal("bot", "--ro", str(weird))
        self.assertEqual([self.decode(*r).get("clear") for r in reports], ["1", "1"])  # and at the end


class MigratedLayoutTest(Launcher, unittest.TestCase):
    """A legacy folder (the old identities, a profile.toml, the broker's state, work logs...) after
    `apod migrate --layout`: the same command lines in the new layout, and nothing deleted."""
    LAYOUT = "xdg"

    @classmethod
    def make_identities(cls):
        cls.root.mkdir()
        cls.make_old_identities()
        r = cls.root
        (r / "tomlp/home").mkdir(parents=True)
        (r / "tomlp/profile.toml").write_text('# kept\nbroker = false\n[git]\nname = "T"\nemail = "t@example.org"\n')
        (r / "bare/home").mkdir(parents=True)  # no settings: no broker
        (r / "plain/google-credentials.json").write_text('{"installed": {}}')
        (r / "plain/home/.claude").mkdir(parents=True)
        (r / "plain/home/.claude/x.json").write_text("{}")
        (r / "plain/agent").mkdir()  # a per-run ssh-agent's folder, from a run long gone
        (r / "broker.toml").write_text('[notify]\ncommand = ["true"]\n')
        (r / "roles.toml").write_text('[roles.mine]\nextends = ["reader"]\n')
        (r / "broker-extensions").mkdir()
        (r / "broker-extensions/mine.py").write_text("")
        (r / "worklog/w1").mkdir(parents=True)
        (r / "worklog/w1/worklog.md").write_text("# log\n")
        (r / "history.jsonl").write_text('{"ts": 1, "identity": "plain", "agent": "bash", "project": "/x", "opts": ["plain"]}\n')
        (r / "broker/sessions/s1").mkdir(parents=True)
        (r / "broker/sessions/s1/allowed_signers").write_text("")
        (r / "broker/sessions/s1.json").write_text('{"id": "s1", "identity": "brk"}\n')
        for f in ("log.jsonl", "grants.json", "broker.log"):
            (r / "broker" / f).write_text("{}\n")
        (r / "broker/gh-api").mkdir()
        (r / "broker/gh-api/ca.pem").write_text("pem")
        (r / "notes.txt").write_text("mine")
        cls.files_before = sorted(str(f.relative_to(r)) for f in r.rglob("*") if f.is_file())
        res = subprocess.run([APOD, "migrate", "--layout", "--yes"], env=dict(cls.env, APOD_ROOT=str(r)), cwd=cls.tmp,
                             capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        cls.migrated = res.stderr

    def test_migrated_layout_launches_as_before(self):
        self.run_cases("migrated layout")
        _, err = self.launch("plain")
        self.assertNotIn("legacy layout", err)
        self.assertNotIn("old identity files", err)

    def test_where_everything_went(self):
        t = self.tmp
        for f in ("config/identities/plain.toml", "config/identities/brk.toml", "config/identities/tomlp.toml",
                  "config/identities/bare.toml", "config/identities/plain.google-credentials.json", "config/config.toml",
                  "config/roles.toml", "config/extensions/mine.py", "data/identities/plain/home/.claude/x.json",
                  "data/worklog/w1/worklog.md", "state/history.jsonl", "state/broker/log.jsonl", "state/broker/grants.json",
                  "state/broker/broker.log", "state/broker/sessions/s1.json", "state/broker/gh-api/ca.pem"):
            self.assertTrue((t / f).is_file(), f)
        self.assertEqual((t / "config/identities/tomlp.toml").read_text().splitlines()[0], "# kept")
        self.assertTrue((t / "config/identities/bare.toml").read_text().startswith("broker = false"))
        self.assertEqual((t / "config/identities/plain.toml").stat().st_mode & 0o777, 0o600)
        self.assertIn("plain/ (converted from env, mounts, image, network, volumes, connectors)", self.migrated)
        self.assertIn("broker = false", self.migrated)  # it shows the files it writes
        self.assertIn("moved;", self.migrated)
        self.assertIn("unset APOD_ROOT", self.migrated)
        # A bare folder launches without the broker, as before.
        argv, _ = self.launch("bare")
        self.assertFalse(any(a.startswith("apod.broker=") for a in argv))
        r = subprocess.run([APOD, "history"], env=self.env, capture_output=True, text=True)
        self.assertIn("plain", r.stdout)

    def test_nothing_is_deleted(self):
        self.assertFalse(self.root.exists())
        old = self.tmp / "apod.migrated"
        left = sorted(str(f.relative_to(old)) for f in old.rglob("*") if f.is_file())
        for f in ("plain/env", "plain/mounts", "brk/broker.toml", "sshkey/ssh-key", "tomlp/profile.toml",
                  "broker/sessions/s1/allowed_signers", "notes.txt"):
            self.assertIn(f, left)
        moved = {"broker.toml": "config/config.toml", "roles.toml": "config/roles.toml",
                 "history.jsonl": "state/history.jsonl"}
        for f in self.files_before:  # every file is still somewhere
            here = (old / f).exists() or (self.tmp / moved.get(f, "-")).exists()
            if not here and "/" in f:
                top, rest = f.split("/", 1)
                here = any((self.tmp / p).exists() for p in (f"data/identities/{top}/{rest}", f"data/{f}",
                                                             f"config/extensions/{rest}", f"state/{f}",
                                                             f"config/identities/{top}.google-credentials.json"))
            self.assertTrue(here, f)

    def test_it_is_idempotent(self):
        for env in (dict(self.env, APOD_ROOT=str(self.root)), self.env):
            r = subprocess.run([APOD, "migrate", "--layout", "--yes"], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("nothing to migrate", r.stderr)


class KeyTtlTest(unittest.TestCase):
    """How long keys stay in an ssh-agent: $APOD_SSH_TTL, else [keys] ttl in config.toml, else 4h."""

    def layout(self, toml=None, **env):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (d / "config").mkdir()
        if toml is not None:
            (d / "config" / "config.toml").write_text(toml)
        return paths.Layout({"APOD_CONFIG_DIR": str(d / "config"), "APOD_DATA_DIR": str(d / "data"),
                             "APOD_STATE_DIR": str(d / "state"), "HOME": str(d), **env}, force_new=True)

    def test_default(self):
        self.assertEqual(self.layout().key_ttl(), "4h")
        self.assertEqual(self.layout("[keys]\n").key_ttl(), "4h")

    def test_config_toml(self):
        self.assertEqual(self.layout('[keys]\nttl = "1h30m"\n').key_ttl(), "1h30m")
        self.assertEqual(self.layout("[keys]\nttl = 600\n").key_ttl(), "600s")
        self.assertEqual(self.layout('[keys]\nttl = "2147483647"\n').key_ttl(), "2147483647s")

    def test_a_bad_value_is_only_a_problem_when_asked_for(self):
        lay = self.layout('[keys]\nttl = "soon"\n')
        lay.as_json()  # the layout is still good for everything else
        with self.assertRaises(paths.PathError):
            lay.key_ttl()
        r = subprocess.run([sys.executable, str(HERE / "apod-broker"), "paths", "--key-ttl"],
                           env=lay.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("[keys] ttl is 'soon'", r.stderr)

    def test_a_long_bad_value_is_refused_at_once(self):
        import time
        t = time.time()
        with self.assertRaises(paths.PathError):
            self.layout(None, APOD_SSH_TTL="1" * 40 + "x").key_ttl()
        self.assertLess(time.time() - t, 1)

    def test_a_config_that_isnt_utf8(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (d / "config").mkdir()
        (d / "config" / "config.toml").write_bytes(b"# caf\xe9\n")
        lay = paths.Layout({"APOD_CONFIG_DIR": str(d / "config"), "APOD_DATA_DIR": str(d / "data"),
                            "APOD_STATE_DIR": str(d / "state"), "HOME": str(d)}, force_new=True)
        with self.assertRaises(paths.PathError):
            lay.key_ttl()

    def test_env_wins(self):
        self.assertEqual(self.layout('[keys]\nttl = "8h"\n', APOD_SSH_TTL="30m").key_ttl(), "30m")

    def test_per_type_and_identity(self):
        """A key type's [TYPE] ttl beats [keys] ttl; the identity's own beats both; the
        environment beats them all. Each says where it was set."""
        lay = self.layout('[keys]\nttl = "8h"\n[git-sign]\nttl = "1d"\n')
        self.assertEqual(lay.key_ttl_from("git-sign")[0], "1d")
        self.assertTrue(lay.key_ttl_from("git-sign")[1].endswith("config.toml: [git-sign] ttl"))
        self.assertEqual(lay.key_ttl("ssh"), "8h")
        self.assertEqual(lay.key_ttl_from("git-sign", 600, "p.toml: [git-sign] ttl"), ("600s", "p.toml: [git-sign] ttl"))
        self.assertEqual(self.layout(None).key_ttl_from("rad"), ("4h", "default"))
        with self.assertRaisesRegex(paths.PathError, r"p.toml: \[ssh\] ttl is 'x'"):
            lay.key_ttl("ssh", "x", "p.toml: [ssh] ttl")
        with self.assertRaisesRegex(paths.PathError, r"\[ssh\] ttl is 'never'"):
            self.layout('[ssh]\nttl = "never"\n').key_ttl("ssh")
        env = self.layout('[git-sign]\nttl = "1d"\n', APOD_SSH_TTL="5m")
        self.assertEqual(env.key_ttl_from("git-sign", "2h", "p"), ("5m", "$APOD_SSH_TTL"))

    def test_bad_values(self):
        for bad in ('"forever"', '"4 hours"', "true", '""', "-1", "0", '"0h"', '"0s"', "2147483648", '"99999999999999999999"',
                    '"600000w"', '"\uff14h"'):
            with self.assertRaises(paths.PathError, msg=bad):
                self.layout(f"[keys]\nttl = {bad}\n").key_ttl()
        with self.assertRaises(paths.PathError):
            self.layout(None, APOD_SSH_TTL="soon").key_ttl()


class MigrateLayoutChecksTest(unittest.TestCase):
    """apod migrate --layout: when it refuses, what it asks, and a second run after a first that
    didn't finish."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apod-ml-"))  # short: a unix socket goes in it
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "old"
        (self.root / "p/home").mkdir(parents=True)
        (self.root / "p/env").write_text("GIT_AUTHOR_NAME=A\nGIT_AUTHOR_EMAIL=a@example.org\n")
        (self.root / "selinux").write_text("apod\n")
        b = self.tmp / "bin"
        b.mkdir()
        (b / "podman").write_text(STUB_PODMAN)
        (b / "podman").chmod(0o755)
        self.env = dict({k: v for k, v in os.environ.items() if k not in LAYOUT_VARS}, HOME=str(self.tmp / "home"),
                        APOD_ROOT=str(self.root), APOD_CONFIG_DIR=str(self.tmp / "c"), APOD_DATA_DIR=str(self.tmp / "d"),
                        APOD_STATE_DIR=str(self.tmp / "s"), PATH=f"{b}:{os.environ['PATH']}", STUB_LOG=os.devnull)

    def migrate(self, *args, input="", **env):
        return subprocess.run([APOD, "migrate", "--layout", *args], env=dict(self.env, **env), capture_output=True,
                              text=True, input=input)

    def test_refused_while_a_broker_or_a_pod_runs(self):
        import socket
        (self.root / "broker").mkdir()
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(self.root / "broker/admin.sock"))
        s.listen()
        r = self.migrate("--yes")
        s.close()
        self.assertEqual(r.returncode, 2)
        self.assertIn("a broker of the legacy layout is running: apod broker stop", r.stderr)
        (self.root / "broker/admin.sock").unlink()
        # A pod that mounts the legacy folder's files (an identity's home): refused; one that doesn't
        # (a pod of another apod folder, a copy) doesn't count.
        r = self.migrate("--yes", STUB_PS="c1", STUB_INSPECT=f"apod-p-proj-1 /x/proj {self.root}/p/home")
        self.assertEqual(r.returncode, 2)
        self.assertIn("pods of the legacy layout are running (apod-p-proj-1)", r.stderr)
        r = self.migrate(input="n\n", STUB_PS="c1", STUB_INSPECT="apod-other-proj-1 /x/proj /elsewhere/home")
        self.assertEqual(r.returncode, 1, r.stderr)  # it went on, to the question
        self.assertTrue((self.root / "p/home").is_dir() and not (self.tmp / "c").exists())
        # Beside the new layout (one of its folders is there), its own `apod broker stop` won't do.
        (self.tmp / "h").mkdir()
        (self.tmp / "h/.agent-pod").symlink_to(self.root)
        (self.tmp / "c").mkdir()
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(self.root / "broker/admin.sock"))
        s.listen()
        r = self.migrate("--yes", APOD_ROOT="", HOME=str(self.tmp / "h"))
        s.close()
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("a broker of the legacy layout is running: APOD_ROOT=~/.agent-pod apod broker stop", r.stderr)

    def test_paths_into_the_legacy_folder(self):
        (self.root / "p/ssh").mkdir()
        (self.root / "p/profile.toml").write_text(
            f'broker = false\n# a comment on {self.root}/p/ isn\'t a path\n[ssh-agent]\nkey = "{self.root}/p/ssh/id"\n'
            f'[pod.env]\nKEYS = "{self.root}/keys"\n')
        r = self.migrate(input="n\n")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"careful: p.toml has paths in {self.root}/, which will be {self.root}.migrated/: move what "
                      f"they point to (and fix them in {self.tmp}/c/identities/p.toml) after:\n"
                      f'  4: key = "{self.root}/p/ssh/id"\n  6: KEYS = "{self.root}/keys"\n', r.stderr)
        self.assertIn("p/ssh", r.stderr)  # it stays behind, and the list says so
        # One identity at a time: its folder moves at once; the rest of the old folder, later.
        r = self.migrate("p", input="n\n")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"careful: p.toml has paths in {self.root}/p/, which moves to {self.tmp}/old.migrated/p/: move "
                      f"what they point to (and fix them in {self.tmp}/c/identities/p.toml) after:\n"
                      f'  4: key = "{self.root}/p/ssh/id"\n', r.stderr)
        self.assertIn(f"careful: p.toml has paths in {self.root}/, which is renamed once every identity is migrated: "
                      f"move what they point to (and fix them in {self.tmp}/c/identities/p.toml) after:\n"
                      f'  6: KEYS = "{self.root}/keys"\n', r.stderr)
        self.assertNotIn("a comment", r.stderr)

    def test_one_identity_at_a_time(self):
        import socket
        root, c, d, st = self.root, self.tmp / "c", self.tmp / "d", self.tmp / "s"
        (root / "q/home").mkdir(parents=True)
        (root / "q/home/f").write_text("q's")
        (root / "q/profile.toml").write_text("broker = false\n")
        (root / "q/google-credentials.json").write_text("{}")
        (root / "q/.old").mkdir()
        (root / "roles.toml").write_text("[roles.x]\n")
        (root / "broker.toml").write_text('[gh]\nuser = "u"\n')
        (root / "broker-extensions").mkdir()
        (root / "broker-extensions/e.py").write_text("# e\n")
        (root / "broker").mkdir()
        (root / "broker/grants.json").write_text("{}")
        (root / "history.jsonl").write_text('{"ts": 1, "identity": "p"}\n{"ts": 2, "identity": "q"}\n{"ts": 3, "identity": "p"}\n')
        # The old broker runs, and so does a pod of p: q moves all the same.
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(root / "broker/admin.sock"))
        s.listen()
        self.addCleanup(s.close)
        running = dict(STUB_PS="c1", STUB_INSPECT=f"apod-p-proj-1 /x/proj {root}/p/home")
        r = self.migrate("q", "--yes", **running)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((c / "identities/q.toml").read_text(), "broker = false\n")
        self.assertEqual((d / "identities/q/home/f").read_text(), "q's")
        self.assertTrue((c / "identities/q.google-credentials.json").is_file())
        # What the identities share is copied (the old apod still reads it), and q's launches.
        for old, copy in (("roles.toml", c / "roles.toml"), ("broker.toml", c / "config.toml"),
                          ("broker-extensions/e.py", c / "extensions/e.py"), ("selinux", st / "selinux"),
                          ("broker/grants.json", st / "broker/grants.json")):
            self.assertEqual(copy.read_text(), (root / old).read_text(), old)
        self.assertEqual([json.loads(l)["ts"] for l in (st / "history.jsonl").read_text().splitlines()], [2])
        # The rest of q's folder is out of the old apod's sight; p is as it was.
        self.assertFalse((root / "q").exists())
        self.assertTrue((self.tmp / "old.migrated/q/profile.toml").is_file())
        self.assertTrue((self.tmp / "old.migrated/q/.old").is_dir())
        self.assertTrue((root / "p/home").is_dir() and (root / "p/env").is_file())
        self.assertIn(f"{root} stays, for the old apod and the identities still in it (p)", r.stderr)
        # A pod of p stops p's migration; q is done.
        r = self.migrate("p", "--yes", **running)
        self.assertEqual(r.returncode, 2)
        self.assertIn("pods of p are running (apod-p-proj-1)", r.stderr)
        r = self.migrate("q", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("q is in the new layout already: nothing to migrate", r.stderr)
        for bad, msg in (("nope", f"no identity nope in {root}"), ("worklog", "is an apod command or folder")):
            r = self.migrate(bad, "--yes")
            self.assertEqual(r.returncode, 2)
            self.assertIn(msg, r.stderr)
        # All the rest, once the old broker is stopped: what's the same stays, the history is merged.
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 2)
        self.assertIn("or migrate one identity at a time: apod migrate --layout IDENTITY", r.stderr)
        s.close()
        (root / "broker/admin.sock").unlink()
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((d / "identities/p/home").is_dir())
        self.assertEqual([json.loads(l)["ts"] for l in (st / "history.jsonl").read_text().splitlines()], [1, 2, 3])
        self.assertIn("roles.toml (the same in the new layout)", r.stderr)
        self.assertIn("broker/grants.json (the new layout's broker has its own)", r.stderr)
        self.assertFalse(root.exists())
        self.assertTrue((self.tmp / "old.migrated.1/roles.toml").is_file())
        self.assertIn(f"(and {self.tmp}/old.migrated, from the identities moved one at a time)", r.stderr)

    def test_one_identity_and_a_shared_file_already_there(self):
        (self.root / "q").mkdir()
        (self.root / "q/profile.toml").write_text("broker = false\n")
        (self.root / "roles.toml").write_text("[roles.x]\n")
        (self.tmp / "c").mkdir()
        (self.tmp / "c/roles.toml").write_text("[roles.y]\n")
        r = self.migrate("q", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"note: {self.tmp}/c/roles.toml is the new layout's, and isn't the same as {self.root}/roles.toml, "
                      f"which the old apod reads", r.stderr)
        self.assertEqual((self.tmp / "c/roles.toml").read_text(), "[roles.y]\n")
        # All at once, a different one is a conflict.
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"  {self.tmp}/c/roles.toml\n", r.stderr)

    def test_it_asks_first(self):
        r = self.migrate(input="n\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"p/home/", r.stderr)
        self.assertIn(f"-> {self.tmp}/d/identities/p/home", r.stderr)
        self.assertIn("selinux", r.stderr)
        self.assertIn("Move them? [Y/n]", r.stderr)
        self.assertIn("nothing moved", r.stderr)
        self.assertTrue((self.root / "p/home").is_dir() and not (self.tmp / "c").exists())
        self.assertEqual(self.migrate(input="").returncode, 1)  # no answer is a no
        r = self.migrate(input="y\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.tmp / "s/selinux").read_text(), "apod\n")

    def test_what_is_there_already_stops_it(self):
        (self.tmp / "d/identities/p/home").mkdir(parents=True)
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"{self.tmp}/d/identities/p/home", r.stderr)
        self.assertTrue(self.root.exists() and not (self.tmp / "c/identities/p.toml").exists())

    def test_a_second_run_finishes_the_first(self):
        # As if a first run had written the identity's file and moved its home, then stopped.
        text = 'broker = false\n\n[git]   # the git identity (GIT_AUTHOR_* and GIT_COMMITTER_* in the old env file)\nname = "A"\nemail = "a@example.org"\n'
        (self.tmp / "c/identities").mkdir(parents=True)
        (self.tmp / "c/identities/p.toml").write_text(text)
        (self.tmp / "d/identities/p").mkdir(parents=True)
        os.rename(self.root / "p/home", self.tmp / "d/identities/p/home")
        r = self.migrate("--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.tmp / "c/identities/p.toml").read_text(), text)
        self.assertTrue((self.tmp / "s/selinux").exists() and (self.tmp / "old.migrated/p/env").exists())

    def test_new_folders_inside_the_old_one_are_refused(self):
        r = self.migrate("--yes", APOD_STATE_DIR=str(self.root / "state"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("which is renamed at the end", r.stderr)
        self.assertTrue((self.root / "p/home").is_dir())

    def test_mounts_the_new_layout_refuses_are_pointed_out(self):
        (self.root / "p/mounts").write_text(f"{self.tmp}\n")  # contains the new folders
        r = self.migrate(input="n\n")
        self.assertIn(f"careful: p.toml: ro mount {self.tmp} is refused: it contains apod's config folder", r.stderr)


class MigratedTest(Launcher, unittest.TestCase):
    """The old identities after `apod migrate`: the same command lines again."""

    @classmethod
    def make_identities(cls):
        cls.make_old_identities()
        r = cls.migrate("--all", "--yes")
        assert r.returncode == 0, r.stderr

    @classmethod
    def migrate(cls, *args, input=""):
        return subprocess.run([APOD, "migrate", *args], env=cls.env, cwd=cls.tmp, input=input, capture_output=True, text=True)

    def test_migrated_identities_launch_as_before(self):
        self.run_cases("migrated")
        # And without a warning about old files.
        _, err = self.launch("plain")
        self.assertNotIn("old identity files", err)

    def test_the_old_files_are_moved_not_deleted(self):
        d = self.root / "plain"
        self.assertEqual(sorted(f.name for f in (d / ".old").iterdir()),
                         ["connectors", "env", "image", "mounts", "network", "volumes"])
        self.assertEqual(sorted(f.name for f in d.iterdir()), [".old", "home", "profile.toml"])
        self.assertEqual((d / ".old/env").read_text().splitlines()[0], 'GIT_AUTHOR_NAME="Bot Agent"')
        self.assertTrue((self.root / "sshkey/.old/ssh-key").exists() and (self.root / "sshkey/.old/ssh-confirm").exists())

    def test_the_identity_toml_written(self):
        m = self.m
        self.assertEqual((self.root / "plain/profile.toml").read_text(), textwrap.dedent(f"""\
            broker = false

            [pod]
            image = "myimage"
            network = "host"
            ro = ["{m}/ro1", "{m}/missing"]
            rw = ["{m}/rw1"]
            volumes = {{ "apod-plain-nix" = "/nix" }}
            connectors = ["gdoc", "todoist"]

            [pod.env]
            SOME_VAR = "a b"
            PLAIN = "value"

            [git]   # the git identity (GIT_AUTHOR_* and GIT_COMMITTER_* in the old env file)
            name = "Bot Agent"
            email = "bot@example.com"
            """))
        brk = (self.root / "brk/profile.toml").read_text()
        self.assertTrue(brk.startswith('role = "dev"\nscope = ["gh:acme/*"]'), brk)  # broker.toml first, as it was
        self.assertNotIn("broker = ", brk)
        self.assertIn('[gh]\nuser = "agentbot"', brk)
        self.assertIn('committer_name = "Committer"', brk)
        self.assertIn('[token]   # without the broker: another identity\'s GitHub token\nidentity = "other"', (self.root / "tokenother/profile.toml").read_text())
        self.assertIn("confirm = true", (self.root / "sshkey/profile.toml").read_text())

    def test_it_is_idempotent(self):
        before = {f: f.read_text() for f in self.root.glob("*/profile.toml")}
        r = self.migrate("--all", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("plain: already migrated: nothing to do", r.stderr)
        self.assertNotIn("would be", r.stderr)
        self.assertEqual({f: f.read_text() for f in self.root.glob("*/profile.toml")}, before)

    def test_it_shows_the_file_and_asks_first(self):
        self.identity("asked", env="GIT_AUTHOR_NAME=A\nGIT_AUTHOR_EMAIL=a@example.org\n", image="img\n")
        r = self.migrate("asked", input="n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"asked: {self.root}/asked/profile.toml would be:", r.stderr)
        self.assertIn('    image = "img"', r.stderr)
        self.assertIn("Write it? [Y/n]", r.stderr)
        self.assertIn("asked: left as it was", r.stderr)
        self.assertFalse((self.root / "asked/profile.toml").exists())
        self.assertTrue((self.root / "asked/env").exists())
        r = self.migrate("asked", input="y\n")
        self.assertTrue((self.root / "asked/profile.toml").exists())
        self.assertFalse((self.root / "asked/env").exists())
        self.assertEqual(self.migrate("asked", input="").returncode, 0)
        # No answer (stdin closed) is a no.
        self.identity("silent", image="img\n")
        self.migrate("silent", input="")
        self.assertTrue((self.root / "silent/image").exists() and not (self.root / "silent/profile.toml").exists())

    def test_the_identity_toml_is_private(self):
        self.identity("secretive", env="GIT_AUTHOR_NAME=A\nGIT_AUTHOR_EMAIL=a@example.org\nAPI_KEY=hunter2\n")
        (self.root / "secretive/env").chmod(0o600)
        self.assertEqual(self.migrate("secretive", "--yes").returncode, 0)
        self.assertEqual((self.root / "secretive/profile.toml").stat().st_mode & 0o777, 0o600)

    def test_persona_is_renamed_only_at_the_top(self):
        self.identity("pers", broker_toml='persona = "dev"\n[x]\npersona = "keep"\n')
        r = self.migrate("pers", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.root / "pers/profile.toml").read_text(), 'role = "dev"\n[x]\npersona = "keep"\n')

    def test_old_files_beside_a_identity_toml_are_moved_away(self):
        self.toml_identity("both", 'broker = false\n[git]\nname = "New"\nemail = "new@example.org"\n')
        (self.root / "both/env").write_text("GIT_AUTHOR_NAME=Old\n")
        r = self.migrate("both", input="y\n")
        self.assertIn("both: profile.toml exists, so the old files (env) are ignored.", r.stderr)
        self.assertTrue((self.root / "both/.old/env").exists())
        self.assertIn('name = "New"', (self.root / "both/profile.toml").read_text())  # untouched

    def test_comments_and_persona_survive(self):
        self.identity("old", broker_toml='# my broker\npersona = "maintainer"   # was persona\nscope = ["gh:a/b"]\n\n[gh]\nuser = "x"  # the bot\n')
        r = self.migrate("old", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = (self.root / "old/profile.toml").read_text()
        self.assertTrue(text.startswith('# my broker\nrole = "maintainer"   # was persona\n'), text)
        self.assertIn('user = "x"  # the bot', text)

    def test_what_does_not_convert_is_reported_and_nothing_changes(self):
        # A key after a [table] line was gh.scope for the old reading; profile.toml refuses it.
        self.identity("odd", broker_toml='[gh]\nuser = "x"\nscope = ["gh:a/b"]\n', image="img\n")
        r = self.migrate("odd", "--yes")
        self.assertEqual(r.returncode, 2)
        self.assertIn("odd: the old files don't convert to a profile.toml", r.stderr)
        self.assertIn("move it above the first [table]", r.stderr)
        self.assertTrue((self.root / "odd/broker.toml").exists() and not (self.root / "odd/profile.toml").exists())
        r = self.migrate("nonesuch")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no identity named nonesuch", r.stderr)
        self.assertEqual(self.migrate().returncode, 2)  # an identity or --all

    def test_migrate_is_not_a_identity_name(self):
        r = subprocess.run([APOD, "migrate-me"], env=self.env, cwd=self.tmp, capture_output=True, text=True)
        self.assertIn("no identity named migrate-me", r.stderr)


class WizardTest(Launcher, unittest.TestCase):
    """apod new: answers on stdin; it writes one profile.toml."""

    @classmethod
    def make_identities(cls):
        (cls.bin / "rad").write_text("#!/bin/sh\nexit 0\n")  # there's a rad, so the wizard asks about it
        (cls.bin / "rad").chmod(0o755)

    def new(self, name, *answers):
        return subprocess.run([APOD, "new", name], env=self.env, cwd=self.tmp, input="\n".join(answers) + "\n",
                              capture_output=True, text=True)

    def test_a_broker_identity(self):
        m = self.m
        r = self.new("wiz",
                     "dev",                       # role
                     "agentbot",                  # GitHub account
                     "y", "Bot Agent", "bot@example.org",   # another git identity
                     "",                          # signing key
                     "",                          # ssh hosts
                     "n",                         # radicle
                     "n",                         # notifications
                     "y", "y",                    # paste images; allow it for this identity
                     "gh:acme/*",                 # more scope
                     f"{m}/nonesuch", str(self.root), f"{m}/ro1", "",   # read-only mounts: missing, refused, fine, done
                     f"{m}/rw1", "",              # read-write mounts
                     "myimage",                   # image
                     "y")                         # create
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"No such path: {m}/nonesuch", r.stderr)
        self.assertIn("is refused", r.stderr)
        self.assertIn(f"{self.root}/wiz/profile.toml:", r.stderr)
        text = (self.root / "wiz/profile.toml").read_text()
        self.assertEqual(text, textwrap.dedent(f"""\
            role = "dev"
            allow = ["clipboard:image"]   # on top of the role, for this identity
            scope = ["gh:acme/*"]

            [pod]
            image = "myimage"
            ro = ["{m}/ro1"]
            rw = ["{m}/rw1"]

            [git]
            name = "Bot Agent"
            email = "bot@example.org"

            [gh]
            user = "agentbot"

            [clipboard]
            enabled = true
            """))
        self.assertEqual(sorted(f.name for f in (self.root / "wiz").iterdir()), ["home", "profile.toml"])
        # It's an identity apod can launch, with what was asked for.
        argv, err = self.launch("wiz")
        self.assertNotIn("old identity files", err)
        self.assertIn("-e GIT_AUTHOR_NAME=Bot Agent", argv)
        self.assertIn("@TMP@/mounts/ro1:@TMP@/mounts/ro1:ro", argv)
        self.assertIn("@TMP@/mounts/rw1:@TMP@/mounts/rw1", argv)
        self.assertIn("myimage", argv)

    def test_paths_are_stored_absolute(self):
        rel = os.path.relpath(self.m / "ro1", self.tmp)  # as typed, from the folder apod new runs in
        r = self.new("relwiz", "reader", "", "n", "", "", "n", "n", "n", rel, "", "", "", "y")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f'ro = ["{self.m}/ro1"]', (self.root / "relwiz/profile.toml").read_text())

    def test_a_identity_without_the_broker(self):
        r = self.new("plainwiz", "reader", "", "n", "", "", "n", "n", "n", "", "", "", "y")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("No broker: the agent works on the launch folder", r.stderr)
        self.assertEqual((self.root / "plainwiz/profile.toml").read_text(), "broker = false\n")

    def test_nothing_is_written_without_a_yes(self):
        r = self.new("nope", "reader", "", "n", "", "", "n", "n", "n", "", "", "", "n")
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.root / "nope").exists())

    def test_names_that_are_taken(self):
        for name in ("migrate", "broker"):
            self.assertIn("is an apod command or folder", self.new(name, "").stderr)


# Drives an interactive zsh (zsh/zpty) with _apod: ZSHRC, then each key in turn; prints the
# terminal's output, where the last BUF<...> is the command line left. APOD_TEST_ZSH_ROOT: where a
# zsh unpacked from its package is (to run these in a pod without zsh installed).
ZSH_DRIVER = r"""
setup='[[ -z $APOD_TEST_ZSH_ROOT ]] || { module_path=($APOD_TEST_ZSH_ROOT/usr/lib*/zsh/$ZSH_VERSION)
  fpath=($APOD_TEST_ZSH_ROOT/usr/share/zsh/$ZSH_VERSION/functions) }'
eval $setup
zmodload zsh/zpty
zpty z "zsh -f -i"
zpty -w z "$setup; fpath=($APOD_FN \$fpath); PS1='> '"
zpty -w z "autoload -Uz compinit; compinit -u -D; $ZSHRC"
zpty -w z 'show() { zle -I; print -r -- "BUF<$BUFFER>" }; zle -N show; bindkey "^X" show'
for k in "$@"; do zpty -w -n z "$k"; sleep 0.4; done
zpty -w -n z $'\x18'; sleep 0.4
out=; while zpty -r -t z line; do out+=$line; done
zpty -d z
print -r -- "$out"
"""


@unittest.skipUnless(shutil.which("zsh"), "needs zsh")
class ZshCompletionTest(unittest.TestCase):
    """_apod's --scope: a kind and a value end with no suffix (KIND: and :LEVEL follow), a level
    with a space, in a launch and in apod resume, with plain completion and with menu selection."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="apod-zsh-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        (cls.tmp / "fn").mkdir()
        shutil.copy(HERE / "_apod", cls.tmp / "fn/_apod")
        (cls.tmp / "bin").mkdir()
        # apod --list-*: what the completion asks apod for.
        (cls.tmp / "bin/apod").write_text(
            "#!/bin/sh\ncase $1 in\n"
            "--list-scopes) printf 'gh\\tread triage write maintain\\tgh:OWNER/REPO\\nssh\\t-\\tssh:HOST\\n' ;;\n"
            "--list-presets) echo job ;;\n--list-connectors) echo todoist ;;\n--list-identities) echo bot ;;\nesac\n")
        (cls.tmp / "bin/apod").chmod(0o755)
        (cls.tmp / "driver.zsh").write_text(ZSH_DRIVER)
        subprocess.run(["git", "init", "-q", cls.tmp], check=True)
        subprocess.run(["git", "-C", cls.tmp, "remote", "add", "origin", "git@github.com:acme/widget.git"], check=True)

    def complete(self, *keys, zshrc=""):
        env = {k: v for k, v in os.environ.items() if k in ("APOD_TEST_ZSH_ROOT", "LANG")}
        env.update(HOME=str(self.tmp), TERM="xterm", PATH=f"{self.tmp}/bin:{os.environ['PATH']}",
                   APOD_FN=str(self.tmp / "fn"), ZSHRC=zshrc)
        r = subprocess.run(["zsh", "-f", self.tmp / "driver.zsh", *keys], env=env, cwd=self.tmp,
                           capture_output=True, text=True, timeout=60)
        bufs = re.findall(r"BUF<(.*)>", r.stdout)
        self.assertTrue(bufs, (r.stdout, r.stderr))
        return bufs[-1]

    def test_scope(self):
        menu = "zstyle ':completion:*' menu select"
        for cmd in ("apod bot --scope", "apod resume --scope", "apod resume -c todoist -p job --scope"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.complete(f"{cmd} gh:acme/widget:m", "\t"), f"{cmd} gh:acme/widget:maintain ")
                self.assertRegex(self.complete(f"{cmd} gh:acme/widget:", "\t", "\t", "\r", zshrc=menu),
                                 rf"^{cmd} gh:acme/widget:(read|triage|write|maintain) $")
                self.assertEqual(self.complete(f"{cmd} ss", "\t"), f"{cmd} ssh:")
                self.assertEqual(self.complete(f"{cmd} gh:acme/wid", "\t"), f"{cmd} gh:acme/widget")


if __name__ == "__main__":
    unittest.main(verbosity=2)
