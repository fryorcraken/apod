# Security

This file covers what apod is meant to protect, what it actually guarantees, what it assumes,
and what it doesn't cover. If you rely on apod to contain an agent, read the
[limitations](#what-apod-does-not-protect-against).

## Reporting a vulnerability

Please report security issues privately, not in a public issue or patch: use GitHub's private
vulnerability reporting on <https://github.com/fryorcraken/apod> (Security → Report a
vulnerability). Include the apod commit, what an agent in a pod can do that it shouldn't, and
the steps to reproduce it.

## Threat model

**Trusted:** you, your host account, the host's software (podman, the kernel, `gh`, git, ssh,
Radicle), and the apod checkout the broker runs from.

**Not trusted: the agent and everything in the pod.** An agent can be wrong, or it can be
steered by what it reads. A README, an issue, a web page or a dependency can carry instructions
(prompt injection). apod assumes anything running in the pod may try to:

- read or change files outside the project;
- use credentials beyond what the task needs;
- act on GitHub, Radicle or hosts it wasn't meant to touch;
- mislead you into approving something.

**The goal:** the agent runs with no permission prompts, and a misbehaving one is limited to:

- the project folder and what the identity mounts;
- whatever the scope's levels and the identity's `allow` allow (with the broker);
- anything you approve, which you see as it happens.

apod does not try to make the agent's work *correct*. It limits how much damage the agent can
do and leaves a record of what it did.

## What apod provides

### The container

- **Each pod is a rootless podman container,** running as your uid inside a user namespace
  (`--userns=keep-id`). It's removed when the agent exits.
- **Files on the host:** the pod sees only these, and nothing else from your home or the
  filesystem:
  - the project folder (read-write);
  - when the project is a linked worktree (`git worktree add`), its repository's `.git`
    (read-write), which the main checkout and the other worktrees share, but for the other
    worktrees' records in `.git/worktrees` (read-only; so is a main checkout's `.git/worktrees`
    when some of its worktrees are outside the pod);
  - the identity's own home (`~/.local/share/apod/identities/<identity>/home`, read-write);
  - its session's work log folder (`~/.local/share/apod/worklog/<id>`, read-write);
  - with the broker, its own folder of the broker's runtime folder (`sessions/<id>/`, read-write, at
    `/run/apod-broker`), the pod-side commands (read-only) and what the extensions on for it mount
    (read-only: the gh-api CA's certificate, never its key; with `nix`, the host's whole
    `/nix/store` and its `nix`);
  - with an `[ssh-agent]` key, the per-run ssh-agent's socket alone;
  - the identity's `[pod] ro` and `rw` mounts, those of the launch's presets (`-p`), and those of `--ro`
    and `--rw` (see the guard below);
  - your `~/.claude/CLAUDE.md` and `~/.claude/skills`, read-only.
- **Apod's own files stay out of reach (the mount guard).** apod refuses to start a pod with a
  mount that is, contains or is inside one of apod's folders (config `~/.config/apod`, data
  `~/.local/share/apod`, state `~/.local/state/apod`, runtime `$XDG_RUNTIME_DIR/apod`, wherever
  the `APOD_*_DIR` and `XDG_*` variables put them) or, read-write, the apod checkout, whether it comes from the identity, a preset or `--ro`/`--rw`, and a
  read-write mount of your home folder. A pod that could write its `identities/<identity>.toml` could
  give itself a scope, levels and extensions on its next launch (and one that could write a
  `presets/NAME.toml`, a scope and mounts); one that could write the checkout
  could change the code the broker runs on the host; the data folder holds every identity's login,
  the state folder the broker's approvals, sessions and the gh-api CA's key, and the runtime
  folder its sockets (through the admin socket, a pod could approve its own requests: a socket on
  a read-only mount still answers). The only exceptions are read-only mounts of the work logs
  (`worklog/`, or one in it), `history.jsonl`, the broker's `log.jsonl`, the config folder (not its `identities/` and `presets/`:
  their `[pod.env]` may hold secrets, and `identities/` the Google clients) and an identity's Claude
  transcripts (`identities/<identity>/home/.claude/projects` in the data folder, or a folder in it),
  for a pod that reviews them. The check follows symlinks and `..`, and refuses a path that goes through a symlink in
  apod's folders, wherever it leads: pods write their homes and work logs there, and one could
  turn its `.claude/projects` into a symlink to `~/.ssh` for a reviewer to be given your keys. A
  folder with such a symlink in it is fine: in the pod that mounts it, the symlink leads to that
  pod's own files. apod itself mounts, from these folders, only
  what the list above says: nothing from the config folder but the identity's
  `<identity>.google-credentials.json`, read-only, when google-docs-mcp is enabled. The project
  folder, mounted read-write, is checked too: apod won't launch in one of its folders, or in one
  that contains them (`~`, `~/.config`, a dotfiles repository that holds `~/.config`). The project
  may be the apod checkout, for a pod that works on apod: that pod can change the code a broker
  started from that checkout runs. The guard checks the paths when apod starts, not a symlink
  someone changes later. So a running pod could, when another is launched with its identity's
  transcripts (or its work log), swap a folder in them for a symlink between the check and the
  mount, and give that pod (read-only) wherever it leads on the host: if that matters, mount the
  transcripts of an identity that has no pod running.
- **Environment:** the pod gets the variables of its identity's `[pod.env]` and `[pod] env_from`,
  and its presets' (yours, by name: apod passes `-e NAME` and podman reads the value, so it's in
  neither the identity's file nor podman's command line). Whatever is passed is in the pod: an API
  key passed this way is the agent's to use, whichever identity launches with that preset, so keep
  an account's keys in its identity. The terminal's resume token (`OSC7577_TOKEN`) is never
  passed, not even when `env_from` names it: with it, a program in the pod could make the
  terminal run a command on the host after a restart.
- **A preset's scope is the command line's.** A preset (`-p`) sets `[pod]` keys (image, mounts,
  network, volumes, environment) and, optionally, a `scope`, which apod passes to the broker as
  `--scope`: a launch with a preset may do what the same launch with that option may. Its scope
  only adds, but its entries can carry any level, so a preset is as trusted as the identity files
  beside it (both in the config folder, which the guard keeps out of the pods). It can't set the
  identity, the role or default levels, the identity's `allow` and `deny`, connectors or an
  extension's table, and the broker never reads it: the scope it ends with, each entry at its
  level, is in the session, and in `apod broker sessions`.
- **The host's Nix** (off unless `[nix] enabled`, and each connection needs `nix:store` in the
  identity's `allow`):
  - **what the pod reads:** the whole `/nix/store`, read-only. It's world-readable on the host, but
    whatever ended up in it (a config with a token in it, say) the pod can read too;
  - **what it may do:** build anything, through the broker, as an untrusted Nix user: the broker
    starts `nix daemon --stdio --force-untrusted --process-ops` on the host for each connection,
    and the pod never gets the daemon's own socket. To the daemon the pod is you (`keep-id`), and
    if you're in `trusted-users` Nix treats you as root; forced untrusted, the pod can't add
    unsigned paths, use substituters of its own or turn the sandbox off. Nix's multi-user model is
    the boundary, and it has had holes (CVE-2024-27297 let an untrusted user change a
    fixed-output derivation's output after its hash was checked); builds use the host's CPU and
    disk, limited only by the daemon's settings;
  - **what it leaves behind:** what it builds or downloads lands in your store, at the path you'd
    run it from. A `result` link in the project is a garbage-collection root on the host.
- **Processes:** the host's processes, other pods and their files are not visible.
- **The desktop:** no display or Wayland socket of yours is passed in. With `[display] enabled`,
  the pod runs a compositor of its own and serves it over VNC on a socket in its folder; you
  connect with `apod vnc`, through a socket of the broker's in apod's runtime folder, which relays
  only to a process in the pod's pid namespace (the pod could put any socket, or a link to one of
  yours, in its folder). The pod never connects to your compositor: it gets no clipboard, no
  screenshots, no input but what you type into the viewer while it has focus, and its windows stay
  inside the viewer's. What it does get is the viewer itself to talk to: a VNC client parsing what
  the pod sends, as exposed as any client of a server you don't trust. `apod vnc --port` (or `apod
  vnc` without a viewer) bridges a port on `127.0.0.1` to that socket while it runs, without a
  password: any user of the machine can watch and use the pod's display meanwhile. With
  `[clipboard] enabled`, the pod can ask the broker for an image on your clipboard
  (`clipboard:image`, checked like any request) and learn whether one is there; it never gets the
  clipboard's text. An allowed paste hands the pod whatever image is copied at that moment, a
  screenshot of something private included.
- **Identities are separate:** each has its own home, so its own Claude login, history and
  settings. One identity's pod can't read another's, but for the transcripts you mount in it. A
  identity's transcripts hold what its sessions saw (the files they read, their commands' output,
  a token one printed) and whatever its pods wrote there, their Claude login included if one
  copied it in: mount them only in a pod you'd trust with what that identity's pods could read.
- **The agent is told what it can see:** Claude's system prompt lists the mounts and, with the
  broker, the scope and each entry's level. That's for the agent's benefit, not a security control.

### Credentials stay on the host (broker)

With the broker (`broker = true` in `identity.toml`, the default), a pod holds no GitHub token and no ssh, signing or Radicle key:

- **GitHub:** `gh` and git's github.com remotes go to the host's broker, which uses the host
  `gh` login the identity names (`[gh] user`). The token never enters the pod. An identity that names
  no account gets no GitHub access through the broker; it never falls back to your active login.
- **gh-api** (off unless `[gh-api] enabled`): the pod's `api.github.com` resolves to a relay in
  the pod, and the broker ends TLS with a certificate from its own CA, which the pod trusts
  (`NODE_EXTRA_CA_CERTS`). The CA's key stays in `~/.local/state/apod/broker/gh-api/` (mode 0700), and
  the CA is name-constrained to `api.github.com`, so even a leaked CA key can't impersonate
  another site to a client that checks constraints. `gh auth token` in the pod prints a
  placeholder; the broker adds the real token to requests it allows, checked like `gh api`, and
  refuses the rest without asking.
- **Keys** (ssh, commit signing, Radicle) are held by the broker's own ssh-agent on the host. The
  pod gets a filtering agent that offers only the session's ssh keys. It signs only ssh login
  requests, never arbitrary data, and pods can't add, remove or lock its keys.
- **Extensions are off unless set up.** Every extension is loaded, but is on for a pod only when
  its `identity.toml` table sets it up (an account, a key, `[rad] autodetect`), it isn't
  `enabled = false`, and the pod's scope has something of its kind. A folder's `rad://` remote
  alone doesn't give a pod Radicle, and keys are unlocked only when the pod's levels (or `allow`)
  use them.
- **The broker listens only on unix sockets,** in apod's runtime folder (`$XDG_RUNTIME_DIR/apod`,
  mode 0700, which apod refuses to use if it isn't yours and private): a directory per pod, `sessions/<id>/`, mounted into that pod alone, and an admin
  socket. There is no TCP listener.
- **The pod's directory is the pod's.** It's mounted read-write, so the broker keeps nothing it
  trusts there: a session's scope, levels and approvals are saved in the state folder
  (`broker/sessions/<id>.json`), out of the pod's reach, and what the broker writes into the pod's
  directory (ssh `known_hosts`, signers) only informs tools in the pod.

Without the broker, an identity's GitHub token is in the pod's environment (`GH_TOKEN`). An agent
can read it and use it for anything the token allows.

### Every request is checked

The broker turns each request into actions and targets, and checks them before acting:

- **Actions** are what the request does: `gh:pr create`, `github:push branch`, `git-sign:commit`,
  `ssh:login`.
- **Targets** are what it touches: a repository, a project board, a Radicle repo, a host, a git
  identity.
- **The checks:** every target must be in the session's scope, and each action must be allowed
  by the level of the targets it acts on (each target whose kind lists it, or those the
  extension binds it to), or by the identity's `allow`. A request with no target needs an entry
  whose level holds the action. When several entries cover a target, an exact name beats a
  pattern, an entry you wrote beats a project entry the pod got without asking, then the
  highest level wins: a narrow entry can lower a pattern's level (`gh:acme/secrets:read` under
  `gh:acme:write`). Anything else waits for your approval, and it's refused if you don't answer
  in time (90 s by default).
- **Some actions are never allowed,** whatever the levels or approvals say:
  - every `gh auth`, `gh config`, `gh extension`, `gh alias`, `gh ssh-key`, `gh gpg-key` and
    `gh codespace` command;
  - `gh repo deploy-key add`;
  - GraphQL subscriptions.
- **Requests are classified by what they do, not what they say:**
  - `gh` commands are parsed against `gh`'s own help, with aliases resolved. Risky flags, like
    `pr merge --admin`, count as their own actions.
  - REST calls are classified by method and path.
  - GraphQL is parsed down to its top-level fields. Node ids are looked up on GitHub to find the
    repository they belong to.
  - Links in titles and bodies are not targets.
- **git pushes are checked ref by ref.** Branch, default branch, tag, delete and patch are
  separate actions, and so is a force push (an update that isn't a fast-forward).
- **Signing:** commits and tags are signed only as the identity's git identity, and only in the
  repositories in scope, unless you approve otherwise. The broker sees the identity in the object
  it signs, but it learns the repository from the pod: a hostile agent can name an in-scope
  repository and use the signed commit elsewhere. Pushing it is still checked against the scope.
  Which repositories sign by default (git's `includeIf "gitdir:..."`, from their `.git` at launch)
  is a convenience, not a boundary: the pod can rewrite its `.git` file, but that changes only
  where git asks for a signature, not what the broker signs.
- **ssh:** the agent signs a login only for a host in scope. The broker identifies the host by the
  host key OpenSSH binds to the session (`session-bind@openssh.com`, verified by the real agent),
  matched against your `known_hosts`. Connections go through the broker, which connects only to
  hosts in scope, on their ssh port, or to ones you approve.
- **Privileged ssh targets** (`[elevate] targets` in `config.toml`, such as `ssh:root@q`): no scope,
  level, `allow`, launch option or saved approval lets a pod in without an end. You approve one
  command, which the broker runs itself with the exact arguments shown, or a window of 24 hours
  at most (`max`, 4 by default), at whose end the broker closes every connection opened under it.
  - A login is signed only over a connection the broker carries straight to the target: the server's
    signature of the key exchange, which the broker saw go by, has to be the one ssh bound to the
    agent. So a login by the pod's own network, a jump host, a forwarded agent or a relay is
    refused.
  - The target is recognised by its host keys in your `known_hosts`, and its address, whatever name
    the pod uses; the user, as sshd reads it (`root:x` is root). A host key your `known_hosts`
    doesn't have is refused while any target is listed, and so is data to sign that isn't plainly a
    login or an ssh-keygen signature. Keep every host key of a target there: one listed only under
    another host's name is taken for that host's.
  - Windows live in the broker's memory only, and count time asleep.
  - An extension of your own that replaces `ssh.py` replaces these checks.
- **A provider answers only the pods it's set up for.** A pod whose identity names no GitHub
  account, or has no `[ssh]`, gets nothing from those providers even if it calls the broker
  directly.

### Nothing from the pod runs on the host

- **`gh` runs on the host with no access to the pod's files.** It gets an empty working directory,
  a config and home of its own, and no editor, browser or prompts. The shim sends the contents of
  the files a command names; the broker writes them into that directory. Arguments that name host
  paths are refused.
- **Secret values stay in the pod.** `gh secret set` seals them there with GitHub's public key
  for where they go; the broker gets the ciphertext, which only GitHub can open, and refuses a
  `gh secret set` that isn't sealed. The log and the approval prompt show the secrets' names,
  not their values.
- **Radicle pushes land in a staging repository the broker owns,** with hooks disabled, and the
  broker pushes on from there. Nothing from the pod's repository (hooks, config) runs on the host.
- **`rad` in the pod** runs the host's `rad` only for a fixed list of commands and flags, in a command
  line the broker writes: IDs must be hex digits, and there's no flag that names a file, opens an
  editor, or edits or deletes a comment. Reading never uses the Radicle key.
- **Fetches** are served from the host's Radicle storage, limited to the repository asked for, or
  proxied to GitHub.

### Auditing

- **Every request is logged** to `~/.local/state/apod/broker/log.jsonl`: what was asked, the actions and
  targets and the decision; for one that went ahead and then failed (GitHub refused it, gh
  exited with an error), a later record with what the upstream said and why.
- **You can follow it live:** with `apod broker log -f`, or in `apod broker` (the TUI), where `h`
  lists the requests the scope allowed too.
- **What the broker says about a failure is partly the pod's.** When GitHub refuses an allowed
  request, the broker explains it from GitHub's answer, which echoes names, paths and GraphQL
  strings the pod chose. So it suggests adding a scope to the account's token only when the
  token's own scopes (`GET /user`) confirm it lacks it, and only an ordinary one (`workflow`,
  `read:project`, `read:org`, ...; never `admin:*`, `delete_repo` or `write:org`); its other
  fixes are steps on GitHub, `gh auth login` or `apod broker keys`. Read a fix before you run it:
  adding `workflow` lets every pod with `write` on the account's repositories push workflow
  changes, and so reach their Actions secrets.
- **You can withdraw approvals:** approvals for a session end with the pod, and you can remove a
  scope entry or grant in the TUI, or lower an entry's level (it adds and raises them too: only
  you can, the pod has no access to the broker's admin socket). Approvals for an identity (scope entries with their levels, and
  actions) are kept in `~/.local/state/apod/broker/grants.json` and apply to that identity's later
  launches, its actions to its running pods too; `apod broker grants rm` removes one.

## What apod assumes

- **The host is trusted and up to date,** especially the kernel and podman: container isolation
  is only as strong as they are.
- **The apod checkout and your extensions are trusted.** The broker runs from the checkout, with
  its shipped extensions (`extensions/`), and runs yours from `~/.config/apod/extensions/`,
  where a file can replace a shipped extension. Pods can't write to any of them, as long as you
  don't mount them into a pod.
- **You read what you approve.** Approve by the actions and targets the broker lists, not by the
  one-line summary, which the agent's arguments partly shape.
- **The host's `gh` logins are the accounts you mean pods to act as.** Levels limit what a pod
  can do with an account. They don't limit the account itself.
- **Scope entries are as narrow as you write them.** `gh:fryorcraken` covers every repository of
  that account, at the default level (`write`, unless a setting or role says otherwise) when the
  entry gives none. `ssh:nas` allows one user on nas, the one your ssh config logs in as (its
  `User`, else your user name); `ssh:root@nas` allows root.

## What apod does not protect against

- **Anything on a host a pod can ssh to.** An ssh login gives the pod a shell: it can run any
  command there, as that account, and the broker sees none of it. Adding a host to a pod's scope
  (or approving a login) hands it everything that account can do there; only the list of hosts (and users) is
  enforced. Use an unprivileged account per host, and scope pods to the hosts their job needs.
- **Damage within the scope.** Anything a target's level allows happens without asking. Examples:
  at `write`, the default, a pod can push branches, open PRs and edit issues in those
  repositories, the project's own included; at `maintain`, merge, push the default branch and tags,
  and delete branches (protect branches on GitHub to stop that); at `gh-project` `write`, edit
  boards. Give each identity the narrowest levels and scope that fit the job.
- **The project folder is writable, and you run things from it on the host.** An agent can write
  `.git/hooks`, `.git/config`, `.envrc`, `.claude/settings.json`, `Makefile`s and other files
  that run code when *you* later use the repository on the host. Give pods their own worktrees,
  point `core.hooksPath` at an empty directory, and review what a pod changed before running
  anything from it. A linked worktree doesn't shield the main checkout: the hooks and config are
  in the repository's `.git`, which the pod gets read-write. Use a separate clone for that.
- **Remotes a pod adds join later pods' scope.** At launch, the repository the project's `origin`
  remote names, and its forks among the other remotes, join the scope (the `gh` project entry,
  at the default level), and so do its `rad://` remotes with `[rad] autodetect`; a pod can edit
  them. A pod can put a repository in a later pod's scope, under any identity: one launched in the same folder or, since linked worktrees share their config, in
  the main checkout or any other worktree of the repository. Check `git remote -v` before
  launching a more powerful identity there.
- **Work logs are written by pods.** They're the agent's account of its work, not a record (the
  broker's log is), and text in them can try to steer whatever agent later reads them. Review
  them in a pod with the logs mounted read-only, not with an agent on the host.
- **Network egress.** Pods can reach the internet, so a pod can send whatever it can read (the
  project, its mounts, its own home) anywhere. With `[pod] network = "host"`, a pod can also reach the
  host's localhost services and your LAN or Tailscale hosts directly. The ssh agent still signs
  logins only for hosts in scope.
- **Credentials that live in the pod's home:**
  - the identity's Claude login;
  - its Google login for google-docs-mcp, with the scopes it was granted;
  - claude.ai connectors you enable with `-c`;
  - without the broker, the GitHub token.

  An agent in the pod can use or exfiltrate all of these.
- **What root does in its time.** Approving a command or a window on a privileged host limits when a
  pod gets in, not what it does there: root can leave a key, a cron job or a process that outlives
  the window. The broker closes a connection to such a host that it signed no login for, 30
  seconds after a request's time to be approved (`[broker] ask_timeout`: two minutes in all by
  default), but a pod with a key of its own can come back, or connect by its own network. Nor
  does it cover what doesn't use the broker's ssh: an `[ssh-agent]` key, or sessions on the host
  outside apod.
- **What happens after an ssh login.** Once logged in to a host in scope, the agent can do
  anything that account can do there. Use a dedicated account on the host if that matters.
- **What signatures mean.** A commit signed by the broker's key says that a pod using that key
  made it, not that you reviewed it. If "Verified" on GitHub should mean "reviewed by a human",
  use a separate signing key for pods.
- **Radicle identity.** Pushes and comments go out as the host's Radicle identity unless `[rad]
  home` points at a separate one, so a pod's patches and comments look like yours.
- **Who published a CI result.** `rad job` shows what nodes signed, and any node whose changes yours
  accepts can sign one. apod doesn't decide which to trust: compare the `node_id`.
- **Reads within the scope, and of public repositories.** `read` allows broad reads, such as
  `api GET /repos/{repo}/*`, and every level allows fetching. Every public GitHub repository is
  at `read` too (`gh:@public`, in every pod's scope unless `[gh] public = false`): the pod reads
  them through the broker as the account, which costs the account's rate limit and puts its name
  on the requests. Only those on which the account has no role beyond `pull` are covered: on a
  public repository it can triage, write to or administer, its token reads what the public can't
  (draft releases, Actions variables, webhooks, invitations, security alerts), so those wait like
  private ones. What's left tells the pod nothing it couldn't read over its own network, but for
  access granted outside a repository role (an organisation's security managers see its alerts).
  Whether a repository is public, and the account's role there, is GitHub's answer to the account,
  cached five minutes: one made private, or a role given, in that time is still read as before
  until the cache expires. Private and internal repositories outside the scope aren't covered.
  A fetch outside the scope also tells a pod whether the account can see a private repository:
  one GitHub answers 404 for is refused at once, while one the account can see asks you.
  Private data in scope is readable. A read can also reach past the scope: a GraphQL query is
  scoped by its top-level fields, so one on an in-scope repository can follow links to others
  (its owner's repositories, a fork's parent), and REST lists such as forks do the same. Treat
  everything the account can read as readable. A `gh-search:*` entry goes further on purpose: a
  search across GitHub returns titles and numbers from every repository the account can read.
- **SELinux is off for broker pods unless you install apod's module.** By default they run with
  `label=disable`, because SELinux stops a container from connecting to the broker's socket; the
  same goes for pods with an `[ssh-agent]` key. `apod selinux install` loads a small module that
  lets containers connect to sockets of unconfined processes, limited in practice to sockets
  mounted into a pod and served at level `s0` (the broker, per-run ssh-agents), so these pods keep
  SELinux labelling as ordinary containers. Other pods always keep it. The module also lets every
  container read and run (not write) `default_t` files, for the host's Nix store, which the `nix`
  extension mounts without relabelling: on a typical host that's `/nix` alone, which every local
  user can read anyway, but it covers any path no file-context rule names, for any container that
  has it mounted (or escapes).
- **Denial of service.** There is no rate limit: a pod can flood you with approval requests or
  notifications. Deny them, and stop the pod.
- **Bugs in the broker.** The broker parses untrusted input from pods: HTTP, git pkt-lines,
  GraphQL, the ssh agent protocol, and `gh` arguments. It runs as you on the host. A parsing or
  classification bug can let a pod do more than its levels allow. Likewise, an extension is
  only as careful as its author: read one before you install it. The rules extensions must
  follow (treat the pod's input as hostile, classify by effect, widen the scope only from the
  host's side, fail closed) are in [EXTENSIONS.md](EXTENSIONS.md#security-rules).
- **Two pods on one checkout** can interfere with each other. Use a worktree per pod.
- **Other worktrees look abandoned from a pod.** Their folders aren't mounted, so git in the pod
  lists them as prunable. Their records (`.git/worktrees`) are read-only in the pod, so
  `git worktree prune` and `git worktree remove` fail on them, also on those the host adds while
  the pod runs. The pod can write that folder in a main checkout, so apod takes it only as git
  makes it: not a symlink, and only when it's in the pod already. Two gaps: a main checkout's
  pod gets this only when the repository has a worktree outside the pod at launch, and a pod can
  still rename a branch that another worktree has checked out, which leaves that worktree's HEAD
  on the old name until you rename it back. Refs are shared: a pod can still move or delete any
  branch, as `git update-ref` does. For flows that add worktrees, use
  [a clone of their own](docs/guides.md#a-clone-for-worktree-flows), with every worktree in the
  pod.

## Hardening checklist

- Use the broker rather than tokens. Where you keep a token, make it fine-grained and limited to
  the repositories and permissions the identity needs.
- On SELinux hosts, run `apod selinux install` so broker and `[ssh-agent]` pods keep SELinux
  labelling.
- Give each identity the narrowest scope and levels it needs: `read` where a pod only reads, and
  `maintain` only where it lands work. Grant extra access per session rather than per identity
  when it's a one-off.
- Give pods their own worktrees, or their own clones where the main checkout must stay out of
  reach, and set `core.hooksPath` on the host for repositories that pods write to.
- Use a dedicated host account for agent ssh logins, and `ssh:USER@HOST` scope entries, only
  for the hosts a pod must log in to.
- Use a separate key for pods' commit signatures, and a separate Radicle identity if pods
  shouldn't publish as you.
- Keep apod's folders (`~/.config/apod`, with your extensions, `~/.local/share/apod`,
  `~/.local/state/apod`) and the apod checkout (read-write) out of every pod's
  mounts.
- Review `~/.local/state/apod/broker/grants.json` from time to time, and look at the log
  (`apod broker log`) after long unattended runs.
