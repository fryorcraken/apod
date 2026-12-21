# Design: developing Logos Basecamp in a pod

Status: parts 1 and 2 approved (N2, S3), 2026-12-11, and rewritten for per-entry levels. Part 3
approved (D4, VNC from a compositor in the pod), 2026-12-12. First draft 2026-11-20.

## Goal

Develop [Logos Basecamp](https://github.com/logos-co/logos-basecamp) in an apod pod: the agent
builds it with Nix, runs it and tests its UI, and you see and use its window. The pod gets no
credentials, and no more of the host than this needs.

Three parts, each usable without the next:

1. **[Nix through the host](#1-nix-through-the-host):** the pod uses the host's Nix store and
   daemon, through the broker.
2. **[Public repositories at `read`](#2-public-repositories-at-read):** a pod may read public
   GitHub repositories outside its scope; writes stay in scope.
3. **[A window](#3-a-window):** `[display] enabled`, a compositor in the pod, which you watch and
   use over VNC (`apod vnc`).

Part 2 is built first: part 1 needs it, for Nix to download nixpkgs through gh-api.

## What there is today

| What     | Facts                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Image    | No Nix, no fonts (`/usr/share/fonts` doesn't exist).                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| Pod      | Runs as `container_t:s0:cN,cM`, with `--userns=keep-id`: the pod's uid 1000 is yours on the host. Nested user namespaces work (`unshare -Urm`). With gh-api on, `api.github.com` resolves to the relay at 127.0.0.1.                                                                                                                                                                                                                                                                     |
| Basecamp | A Nix flake, Qt 6. Its `flake.lock` pins 162 GitHub tarballs (156 logos-co, 4 NixOS, 2 oxalica) and one git input (logos-storage). The flake asks for the binary cache `cache.nix.logos.co`. Its launch script picks Wayland when `WAYLAND_DISPLAY` is set. Its tests run it offscreen and drive it with a QML inspector (MCP tools `qml_screenshot`, `qml_find_and_click`). The clone's `result` link points into a `/nix/store` on the host: the host has Nix, and has built Basecamp. |
| Broker   | An extension can serve sockets of its own in the pod's folder (`listen`), and mount files, set the environment and add host names in the pod (`configure`). Every mount it asks for is relabelled for the pod (`:z`).                                                                                                                                                                                                                                                                    |
| Scope    | Entries are `KIND[:VALUE][:LEVEL]` (`gh:acme/widget:write`, `gh:acme:read`). A request is allowed when every target is in scope and each action is held by the level of the targets whose kind lists it. An action with no target is allowed by any entry whose level holds it, or, when no level holds it (`notify:send`, `clipboard:image`), by the identity's `allow` (or the role's). Roles are named sets of default levels.                                                         |
| Public   | `github:fetch public`, a git fetch of a public repository outside the scope, is special-cased in `extensions/github.py`: it has no target, and sits in `gh`'s lowest level, so it's always allowed. gh commands, `gh api` and gh-api have nothing like it: a public repository outside the scope asks (gh) or is refused at once (gh-api).                                                                                                                                               |

## 1. Nix through the host

### Options

**N1. A Nix of the pod's own.** Nix in the image, its store in a podman volume.

- Pros:
  - The host's store and daemon are out of the pod's reach.
  - Nothing to set up on the host; works on a host without Nix.
- Cons:
  - A second store of several GB (Qt, WebKitGTK, Mesa), filled again from the caches.
  - Nothing the host built is reused, and nothing the pod builds is there for you on the host.
  - Nix to install and keep up to date in the image.

**N2. The host's daemon, through the broker** (your suggestion; approved).

- Pros:
  - One store. The pod reuses what the host built (Basecamp is there already), and what the pod
    builds is in your store, at the same path.
  - No Nix in the image: the pod runs the host's `nix`, from the store, the daemon's own version.
  - The host's substituters, signing keys and garbage collection apply.
  - Builds run in the host daemon's sandbox, as its build users, not as you.
- Cons:
  - The pod sees the whole host `/nix/store`, read-only. The store is world-readable on the host,
    but it's outside the pod's view today; whatever ended up in it (a config with a token in it,
    say) the pod can read.
  - The daemon is new attack surface. The pod is an untrusted Nix user, so Nix's multi-user model
    is the boundary, and it has had holes: CVE-2024-27297 let an untrusted user change a
    fixed-output derivation's output after its hash was checked.
  - It has to be untrusted. To the daemon the pod is you (`keep-id`), and to Nix a trusted user
    is root on the host: it can add unsigned paths, use substituters of its own, turn the sandbox
    off. So the pod never gets the daemon's socket, only the broker's, which forces untrusted.
  - Builds use the host's CPU and disk, limited only by the daemon's settings.
  - It needs a multi-user Nix on the host, and forcing untrusted (`--force-untrusted`) is behind
    an experimental feature (`daemon-trust-override`).
  - Untrusted, the pod can't turn on Basecamp's cache from its flake's `nixConfig`: the host's
    `nix.conf` has to trust it.

**N3. A store of the pod's own, over the host's.** The host's store as a read-only lower layer
(a `local-overlay://` store), or as a substituter.

- Pros:
  - Reuses what the host has.
  - The pod never writes to the host's store or talks to its daemon.
- Cons:
  - Experimental store types (`local-overlay-store`, `read-only-local-store`) and an overlay
    mount in the pod.
  - What the pod builds is still the pod's alone.
  - Most of N1's setup on top of N2's.

### Design (N2)

A broker extension, `nix`:

- **On** when `[nix] enabled = true`, in `config.toml` (every identity) or a `identity.toml`, like
  `clipboard`. It declares no scope kind: the store isn't a target.
- **Action:** `nix:store`. It has no target, so no level holds it: like `notify:send` and
  `clipboard:image`, the identity's `allow` allows it (or a role's `allow`, for a role the identity
  names). A preset can set neither `allow` nor an extension's table, so `[nix]` says the host
  offers Nix and the identity's `allow` says its pods use it:

  ```toml
  # ~/.config/apod/identities/work.toml
  allow = ["nix:store"]
  [nix]
  enabled = true
  ```

  A launch with `[nix]` on and `nix:store` not allowed gets a warning: every connection would be
  refused.
- **What the pod gets:**
  - the host's `/nix/store`, read-only, at `/nix/store`, **not relabelled**: an extension's mounts
    are relabelled for the pod (`:z`) today, which on the store would relabel every file in it on
    the host. Extensions get a third mount mode, `ro-nolabel`, which apod passes as `:ro` alone.
    A labelled pod (`container_t`) can't read the store's `default_t` paths, so apod's SELinux
    module lets `container_t` read, map and run `default_t` files (not write them): the store is
    world-readable by design, and a container reaches only what's mounted. A type of the store's
    own was rejected: it means relabelling the whole store, and could strip the labels the
    Determinate installer's policy gives the daemon's binary;
  - the host's `nix` on `PATH`: resolved on the host to its store path
    (`/nix/store/...-nix-2.x/bin/nix`), mounted at `/usr/local/bin/nix`, and its classic names
    that link to it (`nix-build`, `nix-shell`, `nix-store`, ...) beside it (`ro-nolabel` too: they
    are in the store);
  - `NIX_REMOTE=unix:///run/apod-broker/nix.sock`;
  - `NIX_CONFIG` with `experimental-features = nix-command flakes`;
  - `NIX_SSL_CERT_FILE`: a bundle of the host's system CAs, plus the gh-api CA when gh-api is on
    for the pod (Nix's `github:` inputs come from `api.github.com`), written to the pod's folder.
- **The socket:** `nix.sock` in the pod's folder (`listen`).
  - Each connection is checked (`nix:store`) with nobody asked (`ask=False`): a Nix command opens
    several connections, and holds them while it waits, so it's refused at once if `allow`
    doesn't have it. A refused connection is in the log, and can be allowed after the fact for
    the identity (`apod broker allow ID --identity`, or `p` in the TUI); the agent then retries.
  - Logged once per ten minutes while it's allowed (`recently_allowed`), not once per
    connection: a build opens dozens.
  - An allowed connection is relayed to
    `nix --extra-experimental-features 'nix-command daemon-trust-override mounted-ssh-store' daemon --stdio --force-untrusted --process-ops`,
    which the broker starts on the host, as you, for that connection, with `NIX_REMOTE=daemon`
    and a short list of your environment's variables (no `NIX_CONFIG`). That process applies an
    untrusted user's rules to what the pod sends and passes on to the host's daemon what they
    allow. `--process-ops` makes sure it does: with `--stdio`, a `nix daemon` whose own store is
    a daemon may otherwise forward the bytes unread, and the host's daemon would see you, maybe
    trusted. A Nix too old for either flag fails to start, so the pod gets nothing.
    `--process-ops` is behind the experimental feature `mounted-ssh-store` (the store type it
    was made for); Nix 2.35 refuses it without that. The feature only lets the flag through:
    the client opens no store of its own, and its trust is `--force-untrusted`'s alone.
  - Ended with the session: the broker kills the session's daemon processes.
- **Garbage collection:**
  - A `result` link in the project is a root on the host too, since the project is at the same
    path in both.
  - One in the pod's home isn't (`/home/agent` doesn't exist on the host), and its paths can be
    collected.
- **Flake inputs** are fetched by the client, in the pod. Locked inputs that are already in the
  store are reused (to check for the host's Nix version). The pod downloads the rest:
  - **`github:` inputs** come from `api.github.com`, so through gh-api when it's on, which checks
    them as REST reads (`api GET /repos/{repo}/*`): the repositories outside the scope (NixOS,
    oxalica) need part 2. Without gh-api, the pod downloads them itself, over its network.
  - **`git` inputs** come through git, so through the broker's git forwarder, if Nix runs the git
    command to fetch them (to check: newer Nix does some of it with libgit2, which doesn't read
    the forwarder's config).
- **`SECURITY.md`:** a "Nix" bullet covering:
  - what the pod reads: the whole store;
  - what it may do: build anything, as an untrusted Nix user (no unsigned paths, no substituters
    or sandbox settings of its own);
  - that what it builds is in your store.

The host's setup, in the guide:

```
# /etc/nix/nix.conf (or nix.custom.conf, depending on the installer)
extra-substituters = https://cache.nix.logos.co/public
extra-trusted-public-keys = public:l4HrXgL4nw246+LBh2SOJyhz64BoGegOYLheT/iIAPU=
```

## 2. Public repositories at `read`

### The problem

The first draft's problem is gone: with a level per entry, `gh:NixOS/nixpkgs:read` gives reads
alone, not the role's writes. What's left:

- **Every repository a pod reads has to be named.** Basecamp's inputs come from three owners, and
  a new input can bring a fourth. With gh-api on, Nix fetches them through the broker, which
  refuses what's out of scope at once (gh-api never asks): a missing entry is a failed build, not
  a question.
- **Reading them gives the pod nothing new.** It can read public GitHub over its own network,
  without the broker. Through the broker, the read is under the account's name and rate limit,
  and that's all.
- **Only git does it today,** as a special case: `github:fetch public` has no target and is always
  allowed. gh commands, `gh api` and gh-api don't, and the special case can't be turned off.

### Options

**S1. Name them in scope, at `read`** (today).

- Pros:
  - Nothing to build.
  - The scope lists everything the pod reads through the broker.
- Cons:
  - An entry per owner (`gh:NixOS:read`), and one more whenever an input brings a new owner.
  - `github:fetch public` stays a special case beside it.

**S2. Reads aren't scoped.** Any repository the account can see is at `read`.

- Pros: the simplest rule, and it matches "read-only is fine" literally.
- Cons:
  - Every pod could read every private repository the account can: other organisations', yours.
    A pod has the network to send them anywhere.
  - A prompt injection, in a PR the agent reads, could ask for exactly that.
  - Today a pod reads only what's in its scope.

**S3. Public repositories count as being at `read`** (approved).

- Pros:
  - Public reads anywhere: gh commands, `gh api`, gh-api and git fetches alike.
  - Private repositories outside the scope stay out, unless you add them.
  - Writes work exactly as today: a public repository is at `read`, so `gh pr create` there waits
    (`needs write on gh:NixOS/nixpkgs, which is read`), and approving it for the session adds
    `gh:NixOS/nixpkgs:write`.
  - `github:fetch public` stops being a special case.
- Cons:
  - A repository outside the scope costs one lookup of its visibility (cached five minutes).
  - One more thing in the scope to explain, and to show in `gh auth status` and the agent's note.

(The first draft's S4, grants pairing actions with targets, is what per-entry levels now are.)

### The form

How to say "public repositories, at `read`", turn it off for an identity, and name it in a scope:

**F1. A setting:** `[gh] public = false` turns it off.

- Pros: one key; nothing new in the scope's syntax.
- Cons:
  - Not in the scope: the agent's note and `gh auth status` need a line of their own for it, and
    the TUI has nothing to show or remove.
  - Can't be turned on for one launch or by a preset (presets can't set extension tables), only in
    `identity.toml` or `config.toml`.

**F2. An entry, `gh:@public`, implied by default** (chosen).

- Pros:
  - It's what the levels model says everywhere else: a scope entry is where, and its level what.
    `gh:@public read` is "every public repository, at `read`", next to the other `gh:` entries.
  - It's implied like a project entry, so it shows where the scope shows (the agent's note,
    `gh auth status`, `apod broker sessions`, the TUI, where `x` removes it for a session).
  - `[gh] public = false` leaves the implied entry out for an identity, as `[rad] autodetect` puts
    Radicle's in; written in a scope (`--scope gh:@public`, a preset's), it's there anyway.
- Cons:
  - A value that isn't a repository or an owner: `@` marks it, because `gh:public` already means
    the repositories of the GitHub user `public`.
  - Its level is fixed: `gh:@public:write` would be write on every public repository the account
    can push to. A level written with it is ignored: it's shown, and counts, as `read`.
  - A setting as well, to leave it out: an entry can only add.

**F3. A kind of its own, `gh-public`.**

- Pros: no special value; a kind without levels, so no level to refuse.
- Cons: a seventh `gh` kind to document, whose only use is to change the level of another kind's
  targets.

F2: it reads as what it is, and its level is in plain sight.

### Design (S3, F2)

- **The entry:** `gh:@public`, every public repository on which the account has no role beyond
  `pull`, always at `read`. Where the account can triage, write or administer, its token reads what
  the public can't (draft releases, Actions variables), so those aren't covered (from the code
  review, 2026-12-12).
  - Implied in every pod with `gh` on, unless `[gh] public = false` (in `identity.toml`, or
    `config.toml` for every identity). Written in a scope (identity, preset, `--scope`), it's in
    whatever the setting says.
  - Shown as `gh:@public read (implied)`.
- **How it's matched:** the `gh:` kind's `level` hook, as `gh-owner:` gives an owner `read`.
  - Only for a repository no other `gh:` entry covers: one that's named keeps its entry's level,
    with no lookup.
  - The visibility is looked up as the session's account sees it (`gh api repos/OWNER/REPO`),
    cached five minutes, as `repo_info` does now (it moves from `github.py` to `gh.py`).
    `internal` counts as private. A lookup that fails counts as private: fail closed.
  - Only `OWNER/REPO` values: never a pattern (`gh:OWNER/*` for `gh search --owner`, `gh-owner:`'s
    hook), so owners aren't covered.
- **What it covers:** everything that checks a `gh:` target, so:
  - gh commands (`gh pr view -R NixOS/nixpkgs`), `gh api` REST and GraphQL reads (by
    `repository` arguments, and node ids looked up to their repository), and gh-api (refused at
    once when not allowed, as now);
  - git fetches;
  - what needs only scope on a repository, with the level held elsewhere: `gh search --repo R`
    (searching where the pod reads), adding a public issue to a board at `write`, and forking a
    public repository into an owner at `create`.
- **Not covered:** private and internal repositories outside the scope; owners (`gh-owner:`,
  `gh:OWNER`); searches across GitHub (`gh-search:*`).
- **`github:fetch public`** keeps its name: it's the action of a fetch of a public repository that
  no other entry names, now with the repository as its target, at `read` through `gh:@public`.
  So `deny = ["github:fetch public"]` still stops those fetches, and an `allow` or a saved grant
  naming it still parses. The one change: with `gh:@public` left out, such a fetch waits for
  you, as a private repository's does, where it always went through before.
- **Changes:** `gh.py` (the value, the hook, the implied entry, the setting), `github.py` (the
  fetch), the docs, tests.

## 3. A window

All the options share what the pod needs:

- **Wayland:** Basecamp's launch script picks it when `WAYLAND_DISPLAY` is set.
- **Software rendering:** the pod has no `/dev/dri`. Basecamp's Nix wrapper brings Mesa, whose
  llvmpipe draws without a GPU; `QT_QUICK_BACKEND=software` if it doesn't.
- **Fonts** in the image.
- **No `DISPLAY`**, so Qt can't fall back to X11.
- **No D-Bus session bus.** Yours can start processes on the host, through systemd.

The pod can't just be given your compositor's socket, because of SELinux:

- The pod is `s0:cN,cM`. Your session's processes, the compositor among them, are
  `s0-s0:c0.c1023`, which a container can't connect to (`selinux/apod.cil` says why).
- Mounting your `wayland-0` with `:z` would relabel your compositor's socket.
- Without labelling (`label=disable`) it works, and the pod loses SELinux.

### Options

**D0. No window: offscreen, driven by the inspector** (agent only).

- Pros:
  - Nothing on the desktop changes.
  - Works as soon as part 1 does.
  - It's what Basecamp's own tests do.
- Cons: you don't see or use the app, except through screenshots.

**D1. You run what the pod built, on the host.** The pod's `result` link, in the project, points
into your store.

- Pros:
  - Nothing to build.
  - A native window, the GPU, your clipboard.
- Cons: you run code the agent wrote outside the pod, with your user's access to everything (your
  files, keys, session bus). Fine after you've reviewed the change; not as a habit.

**D2. A nested compositor on your desktop.** apod starts a compositor in a window of yours (weston
or labwc, on their Wayland backend), and the pod's windows open inside it.

- Pros:
  - The pod sees nothing of your desktop: not your clipboard, not your other windows, and no
    input but what you type into its window.
  - Its windows are framed, so they can't pass for yours (a fake approval or password prompt).
- Cons:
  - One window holding the pod's windows, not native ones.
  - The pod is a Wayland client of a compositor on the host, which runs as you, unconfined.
  - A compositor to install on the host, started at the host's SELinux level, per pod.

**D3. A proxy to your compositor.** Either waypipe (its client on the host, its server in the
pod), or a socket made with the Wayland security-context protocol, which tells the compositor
the client is sandboxed.

- Pros: native windows, with resizing, scaling and your clipboard.
- Cons:
  - The pod is a client of your desktop. Any window it opens can look like anything.
  - It reads your clipboard whenever one of its windows has focus. Today it never gets the
    clipboard's text.
  - On wlroots-based compositors (sway, Hyprland), any client may also take screenshots and fake
    input: it could type into the terminal where you approve its requests. Only the
    security-context protocol stops that, and only on a compositor that supports it.
  - Waypipe has to be in the image and on the host, in versions that work together.

**D4. VNC from a compositor in the pod.** The pod runs a headless compositor (sway) and a VNC
server for it (wayvnc), on a unix socket; you connect with a viewer on the host.

- Pros:
  - The pod connects to nothing of your desktop: you connect to it. No clipboard, no screenshots
    of your screen, no input but what you type into the viewer, and its windows stay inside the
    viewer's.
  - It works the same on any desktop: nothing depends on your compositor.
  - The agent sees what you see: a screenshot in the pod (`grim`) is the display you watch, and
    it stays up when the viewer is closed.
  - On the host, only a socket the broker serves, and a viewer you already have.
- Cons:
  - One viewer window, not native windows; no GPU; clunkier clipboard and HiDPI.
  - The viewer reads what the pod sends: a VNC client facing a server it shouldn't trust.
  - sway and wayvnc in the image.

(An earlier D4 had Basecamp draw to Qt's VNC platform, on a TCP port: no password, any process
on the host could connect, and poor keyboard support. A compositor and wayvnc on a unix socket
replace it.)

**Chosen: D4.** Of the options that show you the app, it's the one that exposes nothing of your
desktop, and the only one where you and the agent see the same screen. D0 still works alongside
it (Basecamp's inspector); D3 can come later, opt-in, for native windows on a compositor with
security-context. D1 isn't documented (decision 6): running the pod's build on the host is a
choice to make after reviewing it, not a mode.

### Design (D4)

- **The setting:** `[display] enabled = true` (and `size`, default `1600x1000`), in an identity's
  `identity.toml` or `config.toml`: the `display` extension.
- **In the pod**, before the agent, `apod-display` (mounted from `extensions/`) starts sway
  headless (`WLR_BACKENDS=headless`, `WLR_RENDERER=pixman`, no input devices) with one output of
  that size, then `wayvnc --unix-socket /run/apod-broker/vnc.sock`, and returns once it listens.
  Missing sway or wayvnc, or a sway that exits, is reported and the agent starts anyway.
- **The pod's environment:** `XDG_RUNTIME_DIR=/tmp/apod-display`, `WAYLAND_DISPLAY=wayland-0`
  (a link to the name sway took, if it's another), `QT_QPA_PLATFORM=wayland`.
- **On the host,** the broker serves `display/<session>.sock` in apod's runtime folder (mode
  0600, never mounted in a pod). Each connection is relayed to the pod's `vnc.sock`, once the
  broker has checked that what listens there is the pod's: the peer's pid (`SO_PEERCRED`) is in
  the pid namespace of the pod's process (`podman ps --filter label=apod.broker=<session>`). The
  pod's folder is the pod's: without the check, a link there could point the viewer at any
  socket of yours. The socket goes with the session.
- **`apod vnc [folder | session]`** runs `vncviewer` (or `$APOD_VNC_VIEWER`) on that socket: the
  pod in this folder, the one named, or the only one with a display.
- **No action and no approval:** the pod gets a display of its own, and only you connect to it.
- **The agent's context** says the display is there, that it isn't your desktop, and to look at it
  with `grim`.
- **The image:** `localhost/apod` plus sway, wayvnc, grim, wtype and fonts; the guide has the
  Containerfile.
- **`SECURITY.md`:** "The desktop" says what the pod gets, and what the viewer is exposed to.

## Order

1. Part 2, `gh:@public`: `gh`, `github`, docs, tests.
2. Part 1, the `nix` extension, and the `ro-nolabel` mount mode: docs, `SECURITY.md`, tests with a
   stub `nix`.
3. The image, and a `logos-basecamp` preset.
4. In a real pod: build Basecamp, run it offscreen and drive it with the inspector (D0).
5. Part 3: the `display` extension, `apod vnc`, docs and tests with stub sway, wayvnc and podman.

## To check before relying on it

These need the host; the guide lists them under "To check on your host".

- **The host's Nix:** multi-user? Which version? Does `trusted-users` list you? If it does, N2
  relies entirely on `--force-untrusted`. Is Basecamp's cache trusted?
- **`nix daemon --stdio --force-untrusted --process-ops`** on that version: does it take both
  flags, apply an untrusted user's rules to the connection, and forward the rest to the daemon?
  (`nix store info --store unix:///run/apod-broker/nix.sock` in the pod should say `Trusted: 0`.)
- **SELinux and the store:** can a labelled pod (`container_t`) read and run the host's
  `/nix/store`, mounted read-only without relabelling, however the host's installer labelled it?
  Or does `apod.cil` need a rule?
- **Locked inputs:** does Nix reuse a locked input that's already in the store, without
  downloading it?
- **`git` inputs:** does Nix fetch them with the git command (through the forwarder) or libgit2?
- **Your `nix.conf`:** the relay process runs as you, so your user `nix.conf` applies to its
  connection to the daemon (only the settings an untrusted client may change come from the pod).

## Decisions to confirm

Confirmed 2026-12-12: 1 (the identities act as the user's own account, which sees private
repositories, so `gh:*:read` would be too broad) and 6 (VNC is the display).

1. **Confirmed.** `gh:@public`, implied, with `[gh] public = false` to leave it out (F2), rather
   than a setting alone (F1).
2. With `gh:@public` left out, a public repository's git fetch outside the scope waits for you.
   Before, it always went through.
3. A level written with `gh:@public` is ignored (it's shown as `read`), rather than stopping the launch.
4. `nix:store` connections are logged once per ten minutes while allowed, not each one.
5. The mount mode `ro-nolabel` for extensions, and the `nix` client's classic names mounted beside
   it.
6. **Confirmed.** D1, running the pod's build on the host, left out of the docs.
7. A display needs no approval and no action: `[display] enabled` is the only switch, and every
   connection to it comes from you.
8. With `gh:@public`, these go through without asking: `gh search --repo` on a public repository;
   forking a public repository into an owner whose `gh-owner` entry is at `create`; the read step
   before a push to a public repository (the push itself still needs `write`).
9. A `nix:store` connection that isn't allowed fails at once rather than waiting for you: Nix opens
   several at a time, and a build would hang. Allow it afterwards, then retry.

## To check for part 3

These need the host; the guide lists them under "To check on your host" in [A display](../guides.md#a-display).

- **sway headless in the pod:** with pixman, no seat, no `/dev/dri`. Tested only with a stub.
- **wayvnc's `--unix-socket`,** and the viewer: TigerVNC's `vncviewer` takes a socket's path
  (its man page says so); others may not.
- **The broker's check:** reading `/proc/PID/ns/pid` of the pod's processes, and connecting to
  `vnc.sock` with SELinux labelling on.
- **Basecamp's rendering** in software, in a 1600x1000 display.
