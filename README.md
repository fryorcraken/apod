# apod: agents in podman

`apod` runs coding agents (Claude Code, opencode, ...) in rootless podman containers. With the
host's [broker](docs/guides.md#the-broker), the pod holds no credentials, and three things
decide what it can do (see [Concepts](#concepts)):

- its **identity** is *who* acts: the git identity, the GitHub account and the keys;
- its **scope** is *where*: the repositories, project boards and hosts it may touch;
- each scope entry's **level** is *what* it may do there: `read`, `triage`, `write` or
  `maintain` on a GitHub repository, `connect` or `login` on a host.

Anything outside them waits for your approval. The agent runs with no permission prompts; the
container, not the agent, is the security boundary.

**Don't trust an agent to rein in your agent.**

## Why

I ran Claude Code in auto mode, where a classifier model judges each action before it runs, with
`permissions.blockReadsOutsideWorkingDirectories` on, so it can't read outside the folders I've
allowed. That works well until the agent starts scripting (pipes into loops, command
substitutions, variables, inline scripts): the checks can't tell whether a command is safe, so
they ask, and a session turns into death by a thousand approvals.

In auto mode, an agent decides what the session's agent may do. It can't always tell, so it
asks, and when it lets something through, it was a judgement call. Don't trust an agent to rein
in your agent.

apod moves the boundary instead. The agent runs in a rootless container that only has the
folder it works in and what the identity mounts, so it can run anything without asking, and what it
can't see it can't touch.

Then I wanted agents to do some GitHub work too: push branches, open PRs, comment on issues, move
cards on a project board. Handing a pod a token gives it everything that token can do, and
fine-grained tokens are tedious to make and still coarse (a repository, not "open PRs here but
don't merge"). So apod's [broker](docs/guides.md#the-broker) keeps credentials on the host and
acts for the pod: each pod gets a scope (what it may touch), each entry at a level (what it may
do there: read this repository, push branches to that one), and anything else waits for my
approval in a TUI. The few prompts left are the ones worth reading.

The broker is software, not an agent: it checks rules, it doesn't make judgement calls.

The same pattern fits more than GitHub: Radicle pushes, signing commits with a key the pod never
sees, ssh to my hosts without a key per pod. So the broker is a small core (sessions, scope and
levels, approvals, the audit log) with each of these as an extension, and adding another is a
single Python file: see [EXTENSIONS.md](EXTENSIONS.md).

## Where it lives

- **Radicle (primary):** `rad clone rad:z2CjA38QDC7c5tgBkPV23UippSCjK`, published by `fryorgearo`
  (`did:key:z6MkowunyxpkcgCx2DdndJwebjcpk5pEnhaDE8JH3MbLnDBe`).
- **GitHub (mirror):** <https://github.com/fryorcraken/apod>

Both are kept in sync: every push goes to both (`git sync`, see [Contributing](#contributing)).
Patches are welcome on either.

## Install

On the host: rootless podman, bash, git, jq, Python 3.11 or later (apod reads identities with it).

```sh
git clone https://github.com/fryorcraken/apod   # or: rad clone rad:z2CjA38QDC7c5tgBkPV23UippSCjK
podman build -t apod ./apod                     # the pods' image (later: apod images rebuild)
ln -s "$PWD/apod/apod" ~/.local/bin/apod
```

apod keeps its files in `~/.config/apod` (what you write: identities, roles, settings),
`~/.local/share/apod` (the identities' homes, work logs), `~/.local/state/apod` (history, the
broker's state) and `$XDG_RUNTIME_DIR/apod` (sockets): see the
[reference](docs/reference.md#where-apod-keeps-its-files).

The rest is needed only for what uses it:

| For                                                                              | On the host                                                                                                                                                          |
| -------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The [broker](docs/guides.md#the-broker) (GitHub, Radicle, signing, ssh for pods) | OpenSSH 8.9 or later (the pods' image has it)                                                                                                                        |
| GitHub through the broker (the `gh` and `github` extensions)                     | `gh`, logged in as the agent's GitHub account                                                                                                                        |
| Radicle through the broker (`rad`)                                               | `rad`, with an identity (`rad auth`); `[rad] autodetect = true` in `identity.toml`                                                                                   |
| `apod google-auth` (Google Docs for Claude)                                      | `node`                                                                                                                                                               |
| Desktop notifications ([guide](docs/guides.md#notifications))                    | `notify-send` (libnotify), or PyGObject (optional: `python3-gobject-base` on Fedora, `python3-gi` on Debian and Ubuntu), which lets GNOME stack them                 |
| zsh completion                                                                   | From the same folder: `ln -s "$PWD/apod/_apod" ~/.oh-my-zsh/custom/completions/_apod`, then `rm -f ~/.zcompdump*; exec zsh` (oh-my-zsh puts that folder on `$fpath`) |

## Quick start

An identity is one file, `~/.config/apod/identities/NAME.toml` (its home, the agent's login and
history, is in `~/.local/share/apod/identities/NAME/home`):

```sh
mkdir -p ~/.config/apod/identities
echo 'broker = false' > ~/.config/apod/identities/me.toml   # or apod new: asks for role, GitHub, identity, signing, ssh, scope, mounts and image
cd ~/src/some-repo
apod me                    # Claude Code in a pod; the first run asks you to log in to Claude once
```

The pod sees the folder you launch it in (read-write), the identity's home and the session's work
log, nothing else from the host, and holds no credentials: the agent commits as you (your
host's git `user.name` and `user.email`), but can't push or use GitHub. That's what the broker adds (next).

```sh
apod me -a opencode        # opencode instead
apod me -a bash            # a shell in the pod
apod me -- --resume        # anything after -- goes to the agent
apod me ~/src/other        # another folder than the current one
apod me -p logos           # with a preset: its image and mounts, a scope (docs/reference.md#presets)
```

### Quick start with GitHub

The broker acts on GitHub for the pod, as a GitHub account for the agent (a bot, with write
access to the repositories it works on), logged in to the host's `gh`. Its token never enters
the pod.

```sh
gh auth login                         # as the bot; then gh auth switch back to your own account
mkdir -p ~/.config/apod/identities
cat > ~/.config/apod/identities/bot.toml <<'TOML'
[gh]
user = "my-bot"                       # the host gh login the broker acts as
TOML
cd ~/src/some-repo && apod bot        # gh and git push work in the pod: PRs, issues, branch pushes there
```

```sh
apod broker                           # in another terminal: approve what the scope's levels don't allow
```

Commits use your host's git identity; to commit as the bot, set `[git]` in the identity's `identity.toml` (see
the [GitHub guide](docs/guides.md#github)). The folder's `origin` repository (and its forks) is
in scope at `write`; `apod bot --role reader` makes it read-only for one launch. The
[GitHub guide](docs/guides.md#github) has the details, and the other guides cover Radicle,
signing, ssh and the rest.

### Permission prompts

`apod` passes some settings to the agents. By default, they run without permission prompts,
since the container is the boundary:

- **Claude Code** runs with `--permission-mode bypassPermissions`.
- **opencode** (2.x, `@opencode/cli`) runs with `--auto`, which approves every permission a
  config doesn't explicitly deny: a `"deny"` in the identity's `opencode.json` still holds. It also
  runs with `--standalone`, a private server per pod instead of opencode's background service,
  which pods of the same identity would otherwise share through their common home.

At startup, the agent is told what is mounted and what isn't, and, with the broker, its scope
and each entry's level.

## Concepts

A launch combines a **identity**, a **scope**, any **presets** and a **path** into a **session**:
`apod <identity> [-p PRESET]... [--role ROLE] [--scope SCOPE]... <path>`. The identity is *who*, the
scope is *where*, each entry's level *what*, and a preset is a kind of job: *with what* (the pod's
image and mounts), and the scope it comes with, if it says.

| Term          | What it is                                                                                                                                                                                                                                                                                                                                                                                                              | Where it's set                                                                                                                                                                                                                                                   |
| ------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Extension** | Something the broker can do for a pod: `gh`, git to GitHub or Radicle, commit signing, ssh. Each one names its **actions** (`gh:pr create`, `ssh:login`) and declares the **kinds** of target it handles (`gh:` for repositories, `gh-project:` for boards, `ssh:` for hosts), with their levels. Scopes list targets of those kinds.                                                                                   | Shipped ones in `extensions/`; yours in `~/.config/apod/extensions/`. `apod broker extensions` lists them.                                                                                                                                                       |
| **Identity**  | *Who* acts: the git identity (your host's, unless `[git]` sets another), the GitHub account (`[gh] user`), the keys it signs and logs in with, its home (agent login, history, settings), and its own mounts, image and network. One per identity: a kind of job is a preset. Everything but the home is in one file, `identity.toml`.                                                                                  | `~/.config/apod/identities/<identity>.toml` ([reference](docs/reference.md#identitytoml))                                                                                                                                                                        |
| **Preset**    | A kind of job, for any identity: *with what* the pod runs (an image, mounts, network, volumes and environment: a `[pod]` table), and optionally a `scope` (its entries with their levels), as `--scope`. Presets are merged (two that set the same thing differently are an error) over the identity, the command line over them. Never the identity, the role, `allow`/`deny` or connectors: those are the identity's. | `~/.config/apod/presets/<preset>.toml`, picked with `-p` ([reference](docs/reference.md#presets)); `apod presets` lists them.                                                                                                                                    |
| **Scope**     | *Where* the pod may act: entries written `KIND[:VALUE][:LEVEL]`, such as `gh:OWNER/REPO`, `gh-project:OWNER/N:write`, `rad:RID`, `ssh:HOST`. The kind alone is the project's entry: `gh` is the path's `origin` repository and its forks. `gh:@public` puts every public GitHub repository at `read`.                                                                                                                   | The path's `origin` repository and folder, and `gh:@public`, automatically (and its Radicle remotes with `[rad] autodetect`); the identity's `scope` in `identity.toml`; the presets'; `--scope`; approvals saved for the identity.                              |
| **Level**     | *What* a pod may do on a target without asking. Each kind has its own, in order, each including the ones before it: `gh:` `read`, `triage`, `write`, `maintain`; `ssh:` none: a host in scope allows ssh. Actions no level holds (`notify:send`) need the identity's `allow`.                                                                                                                                           | Each scope entry (`gh:acme/widget:read`). Without one, its kind's default: `--role`'s, else `[gh] default_level` (or its extension's) in `identity.toml`, else the identity's role's, else the extension's own (`gh`: `write`) ([how](docs/guides.md#defaults)). |
| **Role**      | A named set of default levels, for the entries written without one (`reader`: `gh` at `read`; `maintainer`: `gh` at `maintain`), with its own `allow` and `deny`.                                                                                                                                                                                                                                                       | Built in: `reader`, `dev`, `maintainer`, `pm`, `ops`; `~/.config/apod/roles.toml` adds to them. An identity's `role =` in `identity.toml`, or `--role` for one launch; optional.                                                                                 |
| **Path**      | The folder the agent works in: mounted read-write (a linked worktree's repository `.git` too, but for the other worktrees' records); its `origin` repository and that repository's forks join the scope.                                                                                                                                                                                                                | The folder argument, else the current folder.                                                                                                                                                                                                                    |
| **Session**   | One running pod, registered with the broker, with what you approve "for the session". It ends with the pod.                                                                                                                                                                                                                                                                                                             | Each launch.                                                                                                                                                                                                                                                     |

The broker reads each request from a pod as **actions** (what it does) and **targets** (what it
touches). The scope says which targets, and at which level; a level, which actions:

| In the pod                                 | Action                   | Target                                        | Goes through at           |
| ------------------------------------------ | ------------------------ | --------------------------------------------- | ------------------------- |
| `gh pr create` in a clone of `acme/widget` | `gh:pr create`           | `gh:acme/widget`                              | `write`                   |
| `git push rad HEAD:refs/patches`           | `rad:push patch`         | `rad:z2CjA…` (the repository)                 | `write`                   |
| `ssh devbox`                               | `ssh:login`              | `ssh:you@devbox` (in scope with `ssh:devbox`) | in scope (no levels)      |
| `gh api /rate_limit`                       | `gh:api GET /rate_limit` | none: it touches no repository                | `read`, on any `gh` entry |

A target is written like a scope entry, `KIND:VALUE`: the kind says what sort of thing it is (a
GitHub repository, a project board, a host), the value which one. An action's prefix is its
extension's name; a target's kind is one its extension declared, and one extension can declare
several (`gh` declares `gh:`, `gh-owner:`, `gh-project:` and `gh-search:`); `apod broker scopes`
lists them, with their levels. Levels exist because there are too many actions to list one by one
per identity: each level bundles the actions for a kind of work on that kind of target. The broker
lets a request through when every target is in the scope and each action is allowed by the
level of the targets it acts on (a request with no target, by any entry's level); anything else
waits for you. You can approve it once, for the session, or for the identity (its later launches
too), so prefer the session for one-offs.

## Built-in extensions

Everything the broker does for a pod is an extension, each with its own guide:

- **gh:** `gh` in the pod, run by the broker as a host `gh` account
  ([GitHub](docs/guides.md#github)).
- **github:** git fetch and push to github.com remotes, with that account's token.
- **rad:** git fetch and push to `rad://` remotes, and `rad` to read issues, patches and CI
  results and to comment, as the host's Radicle identity; off until `[rad] autodetect = true`
  ([Radicle](docs/guides.md#radicle)).
- **git-sign:** commit and tag signatures with a key the broker holds
  ([Signing commits](docs/guides.md#signing-commits)).
- **ssh:** logins to the hosts in scope with the broker's agent ([ssh](docs/guides.md#ssh)); root,
  where you say so, for one approved command or a limited time only
  ([privileged hosts](docs/guides.md#privileged-hosts-root-for-one-command-or-for-a-while)).
- **notify:** desktop notifications from the pod ([Notifications](docs/guides.md#notifications)).
- **gh-api:** `api.github.com` from the pod through the broker, for tools that call GitHub's API
  themselves, like Claude Code's PR status; off until `[gh-api] enabled = true`
  ([GitHub API from the pod](docs/guides.md#github-api-from-the-pod)).
- **clipboard:** Ctrl+V pastes images from the host's clipboard, never its text; off until
  `[clipboard] enabled = true` ([Pasting images](docs/guides.md#pasting-images)).
- **nix:** the host's Nix store, read-only, and its daemon, as an untrusted Nix user; off until
  `[nix] enabled = true` ([Nix](docs/guides.md#nix)).
- **display:** a Wayland display of the pod's own, for apps with a window, which you watch and
  use with `apod vnc`; off until `[display] enabled = true` ([A display](docs/guides.md#a-display)).

The broker loads them all, but each is on for a pod only when it's set up and has something in
the pod's scope to act on. The [overview](docs/guides.md#built-in-extensions) has the rules,
what each needs to be set up, and how to turn one off. On the host, `apod broker extensions NAME` shows an extension's guide and its
levels. Yours go in `~/.config/apod/extensions/`
([EXTENSIONS.md](EXTENSIONS.md)).

## Documentation

- **[Guides](docs/guides.md):** [the broker](docs/guides.md#the-broker),
  [GitHub](docs/guides.md#github), [Radicle](docs/guides.md#radicle),
  [signing commits](docs/guides.md#signing-commits), [ssh](docs/guides.md#ssh),
  [notifications](docs/guides.md#notifications),
  [scope and levels](docs/guides.md#scope-and-levels),
  [approving requests](docs/guides.md#approving-requests),
  [tokens instead of the broker](docs/guides.md#without-the-broker-tokens),
  [mounts, network and images](docs/guides.md#mounts-network-and-images),
  [SELinux](docs/guides.md#selinux),
  [claude.ai connectors and MCP servers](docs/guides.md#claudeai-connectors-and-mcp-servers),
  [work logs](docs/guides.md#work-logs),
  [history, resume and herdr](docs/guides.md#history-resume-and-herdr).
- **[Reference](docs/reference.md):** every command and option, the `identity.toml` schema,
  scope kinds and their levels, the `roles.toml` format, how requests are classified,
  environment variables.
- **[EXTENSIONS.md](EXTENSIONS.md):** writing a broker extension. Everything the broker does is
  one; yours go in `~/.config/apod/extensions/`, and can replace the shipped ones.
- **[SECURITY.md](SECURITY.md):** the threat model, what apod guarantees, and what it doesn't.

## Works with herdr

[herdr](https://herdr.dev) is a terminal multiplexer for coding agents, and apod is built for its
panes: herdr sees the agent inside the pod (working, blocked, idle), and after a herdr restart
`apod resume` in a restored pane goes back to that tab's session. A terminal that implements
OSC 7577 (the Program Resume Protocol) can even bring the session back itself. See
[History, resume and herdr](docs/guides.md#history-resume-and-herdr).

## Security

[SECURITY.md](SECURITY.md) has the threat model, what apod guarantees and assumes, what it
doesn't protect against, a hardening checklist, and how to report a vulnerability. In short:

- The container is the boundary. The agent runs with no permission prompts and sees only the
  path (the folder it works in), the identity's home and the identity's mounts (and apod refuses mounts
  that would expose its own files: its folders and its checkout).
- With the broker, pods hold no token or key. Every GitHub, Radicle, signing and ssh request is
  checked against the scope and its levels, and anything else waits for your approval.
- Pods can still damage what's in scope, send what they can read over the network, and write
  files in that folder (`.git/hooks`, `.claude/settings.json`) that run when you use it on the
  host. Give pods their own worktrees, one per pod. A linked worktree shares its repository's
  `.git` (hooks, config) with the main checkout: use a clone to keep the main checkout out of reach
  ([a clone for worktree flows](docs/guides.md#a-clone-for-worktree-flows)).

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) has where things are, the checklist of docs to update with
each kind of change, and how to test. The repository is on Radicle and mirrored to GitHub. To
push to both from a clone with both remotes (`rad` and `origin`):

```sh
git config alias.sync '!b=$(git branch --show-current); git push rad "$b" && git push origin "$b"'
git sync
```

## Licence

Dual-licensed under MIT ([LICENSE-MIT](LICENSE-MIT)) or Apache-2.0
([LICENSE-APACHE-v2](LICENSE-APACHE-v2)), at your option.
