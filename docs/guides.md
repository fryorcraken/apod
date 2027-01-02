# apod guides

How to set up each part of apod. The [README](../README.md) has the quick start and the
concepts (identity, scope, levels); the [reference](reference.md) lists every command, file, key and
variable.

- [The broker](#the-broker)
- [GitHub](#github)
- [GitHub API from the pod](#github-api-from-the-pod)
- [Radicle](#radicle)
- [Signing commits](#signing-commits)
- [SSH](#ssh)
- [Notifications](#notifications)
- [Pasting images](#pasting-images)
- [Nix](#nix)
- [Scope and levels](#scope-and-levels)
- [Approving requests](#approving-requests)
- [Without the broker: tokens](#without-the-broker-tokens)
- [Mounts, network and images](#mounts-network-and-images)
- [A clone for worktree flows](#a-clone-for-worktree-flows)
- [SELinux](#selinux)
- [claude.ai connectors and MCP servers](#claudeai-connectors-and-mcp-servers)
- [Work logs](#work-logs)
- [History, resume and herdr](#history-resume-and-herdr)
- [Checking a setup in a real pod](#checking-a-setup-in-a-real-pod)

## The broker

The broker is the recommended way to give a pod GitHub, Radicle, signing and ssh. The pod holds
no credentials. A broker on the host, `apod-broker`, acts for it through a socket directory
mounted at `/run/apod-broker`, and checks every request against the pod's scope: where it may
act, and at which level (what it may do there). Anything else waits for your approval.

A pod uses the broker when its identity says so (`broker = true` in `identity.toml`, the default there; `broker = false` for an identity that uses a GitHub token instead), or when the launch passes `--role`,
`--scope` or `--gh-user`. `--no-broker` turns it off for a run. The broker starts with the first
pod that uses it and keeps running; its state is in `~/.local/state/apod/broker/`, its sockets in
`$XDG_RUNTIME_DIR/apod/` ([where](reference.md#where-apod-keeps-its-files)). A broker started
before you update apod runs the old code until `apod broker restart`.

`apod new` writes an identity for you: it asks for the role first, then the GitHub account, the
git identity (offering the account's noreply address), a signing key (or creates one), ssh
hosts, Radicle, notifications, pasting images, more scope, extra mounts and an image, offering to
allow what the role's levels lack for what you set up (`allow`, for that identity only), shows the
`identity.toml` it would write, and writes nothing until you confirm. The guides below say what each part does;
edit the file afterwards for the rest.

### Built-in extensions

Everything the broker does for a pod is an extension. These ship with apod:

| Extension   | In the pod                                                                                      | Set up with                                                                    |
| ----------- | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| `gh`        | `gh` is a shim; the broker runs the real `gh` as the host account the identity names.           | `[gh] user`: [GitHub](#github)                                                 |
| `github`    | git's github.com remotes go through the broker, with that account's token.                      | `[gh] user`                                                                    |
| `rad`       | `rad://` remotes, and `rad` for issues, patches and CI results, as the host's Radicle identity. | `[rad] autodetect` or `enabled`: [Radicle](#radicle)                           |
| `git-sign`  | git signs commits and tags with a key the broker holds.                                         | `[git-sign] key`: [Signing commits](#signing-commits)                          |
| `ssh`       | `ssh HOST` logs in with the broker's agent, to the hosts in scope, through the host.            | an `[ssh]` key, and hosts in scope: [SSH](#ssh)                                |
| `notify`    | `apod-notify TEXT` sends you a desktop notification.                                            | `[notify] enabled`: [Notifications](#notifications)                            |
| `gh-api`    | `https://api.github.com` goes through the broker (Claude Code's PR status).                     | `[gh-api] enabled`: [GitHub API from the pod](#github-api-from-the-pod)        |
| `clipboard` | Ctrl+V pastes images from the host's clipboard (never its text).                                | `[clipboard] enabled`: [Pasting images](#pasting-images)                       |
| `nix`       | `nix` is the host's: its store, read-only, and its daemon, as an untrusted Nix user.            | `[nix] enabled`, and `nix:store` in `allow`: [Nix](#nix)                       |
| `display`   | A Wayland display of the pod's own, which you watch and use with `apod vnc`.                    | `[display] enabled`, and sway and wayvnc in the image: [A display](#a-display) |

**Loaded, then on per pod.** The broker loads every extension when it starts: each one
registers its actions, its kinds of target and its routes, and that's all. Whether it does
anything for a pod is decided at each launch, by the same rules for every extension:

1. It isn't turned off: `[NAME] enabled = false` in the identity's `identity.toml` (or the global `config.toml`)
   turns it off for that identity's pods.
2. It's set up: what its table needs is there (`[gh] user`, `[git-sign] key`, an `[ssh]` key,
   `[rad] autodetect`, `[notify] enabled`, `[nix] enabled`). Nothing is on just because a folder
   looks like it could use it.
3. It has something to act on: the pod's scope has a target of one of its kinds (a host for
   `ssh`, a Radicle repository for `rad`, a git repository as the folder for `git-sign`). `gh`
   is the exception, since it acts on what isn't known up front (`gh repo create`, `gh search`)
   and asks for anything out of scope.
4. Its keys are asked for at launch only when an entry's level (or the identity's `allow`)
   allows something that uses them: with `gh` and `rad` at `read`, the signing key and the
   Radicle key aren't asked for. If you approve such a request anyway, `apod broker keys` loads
   the key, then retry it.

At startup, the agent is told which extensions are off for its pod, and why.
What each one counts as an action and a target is under
[How requests are classified](reference.md#how-requests-are-classified). On the host, `apod
broker extensions` lists the extensions the broker loaded, yours included, and `apod broker
extensions NAME` shows one's guide (its section here), its levels (and its actions in other
kinds' levels), what's never allowed, and its scope kinds. To write your own, or replace one, see
[EXTENSIONS.md](../EXTENSIONS.md).

A full `identity.toml` ([reference](reference.md#identitytoml) for every key):

```toml
# ~/.config/apod/identities/work.toml
scope = ["gh:fryorcraken:read", "gh-project:fryorcraken/1:write"]   # plus the project's own repository, at write

[pod]
image = "apod"
ro = ["~/src/shared-libs"]

[git]                                # the git identity of its commits (default: yours)
name = "work-bot"
email = "12345+work-bot@users.noreply.github.com"

[gh]
user = "work-bot"                    # a host gh account (gh auth login); required for gh and GitHub remotes

[git-sign]
key = "~/.ssh/id_apod_broker_sign"

[ssh]
key = "~/.ssh/id_apod_broker"
```

with the hosts in its `scope`, next to the rest: `scope = ["gh:fryorcraken:read", "ssh:devbox", "ssh:root@nas"]`
(before the first table).

```sh
apod work ~/src/org/repo                                           # as identity.toml says
apod work --role maintainer --scope gh:fryorcraken ~/src/org/repo  # entries without a level at maintain
apod broker                                                        # approve requests in a terminal UI
```

**Settings for every identity.** `~/.config/apod/config.toml` takes the same tables (`[ssh]`,
`[git-sign]`, `[rad]`, `[notify]`, your extensions'), for every identity that uses the broker. A
identity's `identity.toml` overrides them key by key within each table, `default_level` included
([defaults](#defaults)). `role` and `scope` are ignored there, with a warning: what a pod
may do comes only from its identity and its launch. The global file alone doesn't switch a token
identity to the broker.

```toml
# ~/.config/apod/config.toml
[ssh]
key = "~/.ssh/id_apod_broker"
[git-sign]
key = "~/.ssh/id_apod_broker_sign"
```

It also holds settings of yours that are about you and your machine, not an identity, in tables that
no extension has: `[broker]`, `[terminal]`, `[vnc]`, `[gdocs]`, and `image` in `[pod]`. For example, how
long a request waits for you (`[broker] ask_timeout`, below), or your default image: [the reference](reference.md#your-settings-configtoml) lists them,
each with the environment variable that overrides it.

**Keys** (ssh, signing, and Radicle's) live in the broker's own ssh-agent, never in the pod. At
launch, apod loads the ones it doesn't hold yet, of the extensions on for the pod and only when
the pod's levels (or `allow`) allow something that uses them, with `ssh-add`, which asks for
their passphrases (an empty line skips a key: the pod starts, and the requests that need it fail); they expire after the key TTL (default `4h`; see below).
Launches at once (sessions resumed together, in several panes) don't each ask: one asks, the
others say that another apod is asking and wait, then go on without asking for the keys it
loaded (Enter stops waiting and asks there instead). Each key is checked again just before its
passphrase is asked for, and `apod broker keys` waits the same way. After a broker restart, or before launching,
`apod broker keys` lists the keys named in the identities' `identity.toml` tables (not those of
extensions turned off with `enabled = false`) and those running pods use, and loads the missing
ones. A Radicle key is listed only once a pod uses it, unless a `[rad]` table names its home.
One key can serve many hosts: the destination is checked per login.

**How long keys stay unlocked.** Set `ttl`: seconds, or a time like `30m`, `4h`, `1d` or `1h30m`
(what `ssh-add -t` takes). It applies to the broker's agent (at launch and with `apod broker keys`)
and to the per-run agents of `[ssh-agent]` keys. A key's TTL is, from the first that's set:

1. `APOD_SSH_TTL`, for one run;
2. `ttl` in the key's own table in the identity's `identity.toml` (`[ssh]`, `[git-sign]`, `[rad]`,
   `[ssh-agent]`): that identity's key;
3. `ttl` in the same table of `~/.config/apod/config.toml`: every key of that type;
4. `ttl` in the `[keys]` table of `config.toml`: every key;
5. `4h`.

```toml
# ~/.config/apod/config.toml
[keys]
ttl = "8h"          # every key
[git-sign]
ttl = "1d"          # signing keys
[ssh]
ttl = "1h"          # ssh login keys

# ~/.config/apod/identities/bot.toml
[git-sign]
ttl = "30m"         # this identity's signing key
```

The broker's agent holds a key once, for every pod: a key named in several places (two types, two
identities) gets the shortest of their TTLs. A key that's already unlocked keeps the TTL it was
unlocked with until it expires. When apod asks for a passphrase it says what the key is for (its
type), which identity (and presets) the launch is for, and how long the key will stay unlocked,
with where that TTL was set. `apod broker keys` lists each key's TTL.

When a request fails because its key wasn't loaded (its TTL ended, or the broker restarted), it is
under "Needs you" in `apod broker` until the key is back in the agent (`apod broker keys`, a launch
that asks for it, or `ssh-add`); then it's taken out, and the agent can retry.

## GitHub

The broker runs `gh` and git's github.com traffic as a host `gh` login. Use a separate GitHub
account for pods (a bot), so that what a pod does is attributed to it and limited to what that
account can do.

1. **The account.** Create it, and give it access to the repositories it works on (collaborator
   with write access, for pods at `write`; pods fork into the account itself only with
   `gh-owner` at `create`, as the `maintainer` role gives). Its noreply email is under
   Settings → Emails, as `ID+NAME@users.noreply.github.com`.
2. **Log it in to the host's `gh`:**

   ```sh
   gh auth login --hostname github.com    # as the bot; this makes it gh's active account
   gh auth switch                          # back to your own account for your own gh use
   gh auth status                          # lists both
   ```

   The broker uses the account the identity names, whichever is active.
3. **The identity:** the account in `identity.toml`:

   ```toml
   # ~/.config/apod/identities/bot.toml
   [gh]
   user = "my-bot"
   ```

   `--gh-user ACCOUNT` names another account for one launch. An identity that names none gets no
   `gh` and no GitHub remotes: the broker never falls back to your active login.
4. **Optional: commit as the bot.** Pods commit with your host's git identity (`git config
   --global user.name`, `user.email`). To have commits by the bot, set `[git]` in the identity's
   `identity.toml`, after the top-level keys:

   ```toml
   # ~/.config/apod/identities/bot.toml
   [git]
   name = "my-bot"
   email = "12345+my-bot@users.noreply.github.com"
   ```

5. **The scope.** The project's own repository is in scope automatically: `gh` alone, the
   repository the project's `origin` remote names and its forks among the other remotes (GitHub
   says which are forks), at `write` unless you set another default. Another GitHub remote of the
   project gets a launch warning naming the entry to add. Add more with
   `scope = ["gh:ORG:read"]` or `--scope gh:ORG/REPO` ([Scope and levels](#scope-and-levels), which
   has what each level allows). A fetch goes through at any level. Outside the scope, a public
   repository is at `read` ([`gh:@public`](#public-repositories)): viewing it, reading it through
   the API and fetching it go through, writing to it waits. A fetch of a private repository the
   account can see waits for you, and one GitHub answers 404 for (a wrong name, or a repository
   the account can't see) fails at once.
6. **Check it** in a pod (`apod bot -a bash ~/src/org/repo`): `gh auth status` shows the account,
   the scope with each entry's level, and what each level allows; then `gh pr list` and a push of
   a branch.

**In the pod.** GitHub ssh remotes, `github-*` host aliases from the host's `~/.ssh/config`
included, are rewritten to HTTPS, so they go through the broker. The broker runs `gh` with an
empty config and home of its own and no access to the pod's files: the shim sends the current
repository and branch and the contents of files a command names (`--body-file`, `-F key=@file`,
`--input`, release assets). Arguments that name host paths are refused. `gh repo clone` and
`gh pr checkout` run locally through git; `gh pr create --fill` isn't available (pass `--title`
and `--body`).

**Secrets.** `gh secret set` seals the value in the pod, as gh does, with the public key of where
it goes (read through the broker: at `read` for a repository's or environment's key; an
organization's or the user's waits for approval, or `allow` it, such as
`"gh:api GET /orgs/*/secrets/public-key"`), and sends the broker only the names and the
ciphertext: the value is in neither the broker's log nor the approval prompt. The value comes
from `--body`, piped standard input, `--env-file`, or a hidden prompt; `--no-store` prints the
sealed value. `gh secret set` itself is in no level: `allow` it (`"gh:secret set"`) or approve
it. An organization secret is checked at the organization (`gh-owner:ORG`) and at each
repository `--repos` names, or at all of them (`gh:ORG`) for `--visibility all` or `private`; a
user secret at your account. `gh variable set` reads piped
standard input too (or prompts), and sends the value as is: variables aren't secret.

**When GitHub refuses what the scope allowed** (the account's token lacks the `workflow` scope a
push of `.github/workflows/` needs, the account can't write there, a protected branch), the
broker tells the agent why and whether it can fix it, and shows what only you can fix under
"Needs you" in the TUI: [When GitHub refuses what the broker allowed](#when-github-refuses-what-the-broker-allowed).

## GitHub API from the pod

Some tools call GitHub's API themselves, with the token `gh auth token` gives them, rather than
through `gh`. Claude Code's PR status (the PR number, link, checks and review state under the
prompt) is one: in a pod, where there's no token, it stays empty. The `gh-api` extension sends
those calls through the broker, which checks them and adds the token. It's off unless you turn it
on, and needs [GitHub](#github) set up:

```toml
# ~/.config/apod/identities/bot.toml
[gh]
user = "my-bot"
[gh-api]
enabled = true
```

**How it works.**

- In the pod, `api.github.com` resolves to `127.0.0.1`, where a relay (`apod-gh-api-relay`,
  started before the agent) passes each connection to the broker.
- The broker ends TLS with a certificate for `api.github.com` from a CA of its own. The CA is
  made once, with `openssl`, in `~/.local/state/apod/broker/gh-api/`. Its key never leaves the host,
  and it can only vouch for `api.github.com` (a name constraint). The pod trusts it through
  `NODE_EXTRA_CA_CERTS`, which Claude Code, Node and Bun read; `curl` needs
  `--cacert /run/apod-gh-api/ca.pem`.
- Each request is checked as `gh api` would be: REST by method and path
  (`gh:api GET /repos/{repo}/pulls`), GraphQL by top-level field, against the scope and its levels.
  What isn't allowed outright is refused at once, with a 403: these requests come from tools on
  their own, with nobody there to approve them, so they never wait.
- What's allowed goes to GitHub with the identity's account's token. `gh auth token` in the pod
  prints a placeholder that works only through the broker, so the token never enters the pod.
- They're logged like any request, marked `(direct)`: `apod broker log` shows them. Claude
  Code's PR status polls, so expect a few lines a minute while a branch has a PR.

**Limits.** It's off with `[pod] network = "host"`: the pod then shares the host's network, where
`api.github.com` can't point at the pod's relay. Only `api.github.com` is covered; `github.com`
itself (git, web pages) goes the usual ways. The REST and GraphQL reads of `read` cover Claude
Code's PR status, for the repositories in scope at `read` or above (the project's own, at `write`,
included), and public repositories outside it ([`gh:@public`](#public-repositories)): a Nix
flake's `github:` inputs, say. A private one outside it is refused.

**Check it** after a launch: `apod broker log` shows `GET https://api.github.com/repos/...
(direct)` lines once Claude Code is on a branch with a PR. In the pod (`apod bot -a bash`):

```sh
gh auth token                                    # apod-gh-api-placeholder-token
curl -s --cacert /run/apod-gh-api/ca.pem https://api.github.com/repos/OWNER/REPO | head
```

## Radicle

**Radicle is off until you turn it on.** In the identity's `identity.toml` (or
`~/.config/apod/config.toml`, for every identity):

```toml
[rad]
autodetect = true   # pods launched in a folder with a rad:// remote get that repository
# enabled = true    # instead: only the repositories you name in the scope (rad:RID)
```

With `autodetect`, launch a pod in a `rad clone` (or after `rad init`), and its `git fetch` and
`git push` to that remote go through the broker, with the repository in scope: `rad` alone, the
project entry, covers the project's `rad://` remotes. With `enabled`, only what you write is in
scope: `rad:RID` entries, or `rad` for the project's remotes (the identity's `scope`, or
`--scope`). A launch in a folder with a `rad://` remote that Radicle isn't on for says so.

Pods fetch and push `rad://` remotes through the broker, which pushes as the host's Radicle
identity. The pod never holds the identity's key: it's loaded in the broker's own ssh-agent on
the host, whose socket isn't mounted in any pod (the ssh extension's agent proxy lists and signs
only the session's ssh keys). Nothing from the pod's repository runs on the host either: a push
lands in a staging repository the broker owns, its ref updates are checked against the scope and
its levels, then the broker pushes them on with the host's `git-remote-rad`.

A pod opens and updates patches through git: `git push rad HEAD:refs/patches -o
patch.message="..."`. For the rest, `rad` in the pod is a shim, as `gh` is: the broker checks the
command and runs the host's `rad`. It takes these commands, and refuses the others:

| In the pod                                                           | What it does                                                                                       |
| -------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `rad issue list`, `rad issue show ISSUE`                             | Issues, and one issue with its comments.                                                           |
| `rad patch list`, `rad patch show PATCH`, `rad patch diff PATCH`     | Patches, one patch (`-v`: with the comments on its latest revision), its diff.                     |
| `rad cob show -t xyz.radicle.patch -o PATCH`                         | Everything in a patch as JSON: each revision's comments, the reviews. `xyz.radicle.issue` as well. |
| `rad issue comment ISSUE -m TEXT`, `rad patch comment PATCH -m TEXT` | Comments; `--reply-to COMMENT` answers one.                                                        |
| `rad job show COMMIT`, `rad job list`                                | The results Radicle CI published, as JSON.                                                         |

The repository is the folder's `rad://` remote, or `--repo RID`; `rad --help` lists the flags. A
pod can't edit or delete a comment, since one signed with your key may be yours.

**CI results.** `rad job show HEAD` prints each run with its `status` (`started`, `succeeded` or
`failed`) and the `node_id` that signed it. Any node whose changes your node accepts can publish a
result, so compare `node_id` with your CI's. Your node accepts the CI's results after `rad follow
NODE_ID`.

**When it's on.** For a pod whose identity has `[rad] autodetect` or `enabled`, when a Radicle
repository is in its scope (the folder's `rad://` remote with `autodetect`, or a `rad:RID` or
`rad` entry), and the host has `rad` with an identity (`rad auth`) or `[rad] nid` is set. Otherwise
it's off, and the pod is told why.

**The key.** When it's on and a Radicle repository's level may push (`write`, the default), the
launch asks for the identity's key passphrase (the one from `rad auth`), unless the broker's
agent already holds it. At `read` it isn't asked: reading doesn't use the key. An empty line skips
it: the pod starts, and Radicle pushes and comments fail. A loaded key stays for the key TTL
(default `4h`; `[keys] ttl` in `config.toml`).

**Levels** (`rad:RID:LEVEL`, `rad::LEVEL` for the project's remotes; default `write`):

| Level      | Radicle                                                                                                                                     |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `read`     | `fetch`, which every level allows; `issue list`, `issue show`, `patch list`, `patch show`, `patch diff`, `cob show`, `job list`, `job show` |
| `write`    | also `push branch`, `push force`, `push patch`, `issue comment`, `patch comment`; signing commits and tags                                  |
| `maintain` | also `push default-branch`, `push tag`, `push delete`                                                                                       |

A push of another ref (`push other-ref`) is in no level: it waits for you unless the identity's
`allow` has it. The `reader`, `pm` and `ops` roles set `rad` to `read`, `maintainer` to
`maintain`.

**Which key.** Pushes are signed with the host's Radicle identity, `~/.radicle` (or
`$RAD_HOME`): your own key, so a pod's pushes, patches and comments look like yours, and as a
delegate of the repository its pushes can be canonical (which is why the default branch is
`maintain`'s, not `write`'s).

**A separate key for pods.** With one, a pod's patches and comments show under their own name, and
Radicle CI can tell them from yours. One key can serve all your identities:

```toml
[rad]
home = "~/.radicle-pods"    # its own Radicle home, set up below
# key = "..."               # the signing key (default: home/keys/radicle)
# confirm = true            # confirm each use of the key on the host (needs openssh-askpass)
# nid, storage              # the node id and storage folder, if rad can't tell
```

That home has its own storage and needs its own node, running: your node gets the pods' work from
it. Both nodes can stay on this computer, with yours listening on the loopback address only:

1. In `~/.radicle/config.json`, set `"listen": ["127.0.0.1:8776"]` under `node`, and restart your
   node (`rad node stop`, `rad node start`).
2. Create the pods' key, with a passphrase: `RAD_HOME=~/.radicle-pods rad auth --alias apod-agents`.
3. In `~/.radicle-pods/config.json`, set `"connect": ["NODE_ID@127.0.0.1:8776"]` under `node`, with
   your node's ID (`rad node status --only nid`), and `"preferredSeeds": []` so that it talks to
   your node only. Start it: `RAD_HOME=~/.radicle-pods rad node start`.
4. Add each repository to its storage: `RAD_HOME=~/.radicle-pods rad seed rad:RID`.
5. On your own node, follow the pods' one: `rad follow PODS_NODE_ID --alias apod-agents`. Without
   it, your node ignores their patches and comments, and each push waits several seconds for a node
   to take it.

If Radicle CI should run the pods' patches, trust the pods' node ID there too. For CI results, the
pods' node follows the CI's: `RAD_HOME=~/.radicle-pods rad follow CI_NODE_ID`. The key isn't a
delegate's, so its branches and patches show as another peer's, and at `maintain` its push to the
default branch stays its own: it doesn't move the repository's.

<a id="turning-radicle-off"></a>**Turning it off.** Leave `autodetect` and `enabled` out. To turn
it off for one identity when the global `config.toml` turns it on, in that identity's
`identity.toml`:

```toml
[rad]
enabled = false
```

Then pods of that identity get nothing from Radicle, even in a Radicle project: no passphrase at
launch, no Radicle repository in scope, and `git fetch` or `git push` to a `rad://` remote fail
in the pod (it has no `git-remote-rad`). Everything else is unchanged: the pod still pushes
branches and opens PRs on the project's GitHub remote. `enabled = false` works the same for any
extension's table (`[ssh]`, `[git-sign]`, ...).

**Check it** in a pod: `git fetch rad`, then `git push rad HEAD:refs/patches -o
patch.message="test"` opens a patch (`write` may).

## Signing commits

With this set up, git in the pod signs commits and tags (`git commit -S`, or every commit in the
project's repository when its level signs), and GitHub shows them as "Verified". The pod never holds the signing key: the
broker signs with it on the host, and only for the repositories in the pod's scope. This is the
`git-sign` extension (it was called `sign`; a `[sign]` table and `sign:` actions in `allow` still
work, with a warning).

The identity's `identity.toml` says **which key signs**, in its `[git-sign]` table. **Whose commits
they are** is the pod's git identity: your host's (`git config --global user.name`,
`user.email`), unless the identity's `[git]` overrides it (`name`, `email`).

A signature vouches for that email: the broker only signs commits whose author and committer
are the identity's (anything else waits for you), and GitHub only shows "Verified" when the email
belongs to the GitHub account that has the key.

### Prerequisites

1. **A GitHub account whose verified emails include the commits' email** (its Settings →
   Emails; the `…@users.noreply.github.com` address counts). It's the
   account the identity already uses with the broker for GitHub; see [GitHub](#github).
2. **A dedicated SSH key for pods' signatures.** Not your own key: a separate one means a
   "Verified" badge tells your commits apart from a pod's, and you can revoke it alone.

   ```sh
   ssh-keygen -t ed25519 -f ~/.ssh/id_apod_broker_sign -C "apod pods"
   ```

3. **Its public half on that GitHub account, as a signing key** (not an authentication key).
   With `gh` logged in as the bot (`gh auth switch` to it, then back):

   ```sh
   gh ssh-key add ~/.ssh/id_apod_broker_sign.pub --type signing --title "apod pods"
   ```

### Setup

1. **Optional: the identity.** Commits are by your host's git identity unless the identity's
   `[git]` says otherwise, as for a bot:

   ```toml
   # ~/.config/apod/identities/work.toml
   [git]
   name = "work-bot"
   email = "12345+work-bot@users.noreply.github.com"
   ```

2. **The key**, in the identity's `identity.toml` (or in `~/.config/apod/config.toml`, for every
   identity):

   ```toml
   [git-sign]
   key = "~/.ssh/id_apod_broker_sign"   # its .pub next to it
   confirm = true                       # optional: confirm each signature on the host (needs openssh-askpass)
   auto = false                         # optional: sign only with git commit -S, even where the level signs
   ```

3. **Nothing else, usually.** The scope and levels you already have decide the rest:
   - **Scope:** a signature is for the repository the branch pushes to (`gh:OWNER/REPO` or
     `rad:RID`), so the scope you give for pushes covers signing too. The project folder and the
     repositories under it are in scope as `git-local` (its project entry, in every pod), for
     repositories with no remote, when the folder is a git repository. Launched elsewhere, a pod
     gets no signing.
   - **Level:** signing is `write` (or above) on `gh:` and `rad:`, as pushing is, and `sign` on
     `git-local:`, the default. Every commit and tag is signed in the project's own repository
     when its level signs (by its `origin`, else its folder), and likewise in each repository
     mounted read-write (`--rw`, `[pod] rw`) whose level signs. Below that (`gh::read`, or the `reader` and `pm`
     roles), `git commit -S` waits for your approval, and, when no entry signs, the launch
     doesn't ask for the key's passphrase: after approving, `apod broker keys` loads it.
   - **Waits for you:** another repository, or a commit whose author or committer isn't the
     identity's identity (`git-sign:as other`).
   - **Elsewhere, no signature by default:** in any other repository (one a test makes in
     `/tmp`, a clone made in the pod, one nested in the project), `git commit` doesn't sign and
     doesn't ask the broker; `git commit -S` (`git tag -s`) does, and is checked as above.

**Example.** An identity with a `[git-sign] key` and the default levels, launched in a clone of
`github.com/acme/widget`:

```sh
cd ~/src/widget && apod work   # scope: gh (acme/widget, its origin) at write, git-local (~/src/widget and below) at sign
```

| In the pod, `git commit` in                               | The broker checks                             | Result                                         |
| --------------------------------------------------------- | --------------------------------------------- | ---------------------------------------------- |
| `~/src/widget`                                            | the target `gh:acme/widget` (where it pushes) | signed                                         |
| `~/src/widget/scratch`, a `git init` with no remote       | nothing: not the project's own repository     | not signed                                     |
| `~/src/widget/scratch`, with `-S`                         | the target `git-local:~/src/widget/scratch`   | signed                                         |
| `/tmp/test-repo`, a test's, with `-S`                     | the target `git-local:/tmp/test-repo`         | waits                                          |
| `~/src/widget/other`, a clone of `acme/other`, with `-S`  | the target `gh:acme/other`, out of scope      | waits (or launch with `--scope gh:acme/other`) |
| `~/src/widget`, with `--author "Someone <s@example.com>"` | the action `git-sign:as other`, in no level   | waits                                          |

Signing by default is git's `includeIf "gitdir:..."` for those repositories' git directories (a
linked worktree's is in its main repository's `.git/worktrees/`), read from their `.git` at
launch. The pod can rewrite its `.git` file and so move where git signs by default, but not what
the broker signs: it checks every signature against the scope.

### Check it

The next launch whose levels sign loads the key into the broker's agent and asks for its
passphrase. Then, in a pod:

```sh
git commit --allow-empty -m "signing test" && git log --show-signature -1   # Good "git" signature for the bot's email
```

`git log --show-signature` and `git verify-commit` work in the pod because the broker gives it an
allowed-signers file with the identity's key and emails. Push the commit and GitHub shows it as
"Verified".

The pod tells the broker which repository it's signing in, so the scope keeps an agent to its
work rather than stopping a hostile one; pushing the commit is checked separately
([SECURITY.md](../SECURITY.md)).

## SSH

> **Read this first.** Once a pod can log in to a host, it can run any command there, as that
> account: the broker decides *whether* it logs in, not what it does once logged in. On those
> hosts, levels and approvals no longer limit the damage a pod can do: only that account's own
> rights do. What the broker does limit is *where*: a pod logs in only to the hosts you
> put in scope (`scope = ["ssh:HOST"]`, or `--scope ssh:HOST`), as the users you allow, and any other host
> waits for your approval. Give pods an unprivileged account on each host, never root unless
> the job needs it, and only the hosts the job needs.

**Through the broker** (recommended): the pod's `SSH_AUTH_SOCK` is a filtering agent that signs
logins only to the hosts in scope, and connections go through the host, so the pod needs no
route to them.

1. **A key** for pods' logins, its public half in `~/.ssh/authorized_keys` on each host (a
   dedicated account there is best):

   ```sh
   ssh-keygen -t ed25519 -f ~/.ssh/id_apod_broker -C "apod pods"
   ssh-copy-id -i ~/.ssh/id_apod_broker.pub deploy@nas
   ```

2. **The hosts in the host's ssh config and `known_hosts`.** Pods name hosts as your `~/.ssh/config`
   does (`HostName`, `Port` and `User` come from there), and the broker checks the host key the
   login is bound to against your `known_hosts`. Connect once from the host so the key is known.
3. **The identity:**

   ```toml
   scope = ["ssh:devbox", "ssh:deploy@nas"]  # NAME: as your ssh config's User for it; USER@NAME: as USER

   [ssh]
   key = "~/.ssh/id_apod_broker"   # or keys = [...]
   # confirm = true                 # confirm each login on the host (needs openssh-askpass)
   # proxy = false                  # the pod connects itself (it needs a route to the hosts)
   ```

   **Which user.** `devbox` allows logging in only as the user your ssh config gives `devbox`:
   its `User`, or your user name on the host if it has none. With `Host devbox` / `User alice`,
   `ssh devbox` logs in as alice and goes through; `ssh root@devbox` waits for you. To allow
   another user, name it: `root@devbox` allows root (and only root). In the pod, `ssh devbox`
   logs in as the same user your ssh would.

   **No levels**, but for [privileged hosts](#privileged-hosts-root-for-one-command-or-for-a-while).
   A host in scope is one the pod may connect to and log in to without asking,
   whatever the role: putting it in the scope is the decision. `--scope ssh:HOST` adds a host
   for one launch. Another host waits for you. (Entries written with the former levels,
   `ssh:devbox:login` or `:connect`, still work, as `ssh:devbox`.)

   **No hosts, no ssh.** A pod with no hosts in scope (no `ssh:` entry in its `scope`, no `--scope ssh:`) gets
   no ssh from the broker, so an `[ssh]` key in `~/.config/apod/config.toml` costs nothing to the
   identities that don't name hosts.
4. **Check it** in a pod: `ssh devbox true` logs in; `ssh some-other-host true` waits.

Only port 22 or the host's configured ssh port goes through without asking; another port is a
tunnel (`ssh:connect port`): it waits for you unless the identity's `allow` has it.
Once logged in, the agent can do anything that account can.

### Privileged hosts: root for one command, or for a while

Some logins are root, or as good as root: `root@q`, or your own account on a host where it has
passwordless sudo or docker. List them in `config.toml`, for every identity:

```toml
# ~/.config/apod/config.toml
[elevate]
targets = ["ssh:root@q", "ssh:fatso"]  # USER@HOST: that user; HOST: every user on it
default = "30m"                        # a window's length when nobody says (the default)
max = "4h"                             # the longest one (the default; 24h at most)
```

From then on, no scope, level, `allow` or saved approval lets a pod log in there: an `ssh:fatso` in the
scope only means that the pod *may ask*. You approve **one command**, or a **window** that always
ends. Root on a listed host counts as listed too, and so does another name for the same host. List
`HOST` alone when any other account there has root's powers.

**At launch**, put a target within the pod's reach, or approve a window in advance, for when you
won't be there to answer:

```sh
apod work --elevate ssh:root@q ~/src/x         # may ask, for each command or for a window
apod work --elevate ssh:root@q=30m ~/src/x     # and one window approved now
```

The window approved in advance starts at the pod's first login or command there, not at launch, and
works once: after it, the pod asks. `apod resume` keeps the target but not the time: give
`--elevate` again to approve another.

**In the pod**, the agent (it's told how at launch) uses `apod-elevate`:

```sh
apod-elevate run ssh:root@q --reason "new config" -- systemctl restart nginx   # this command
apod-elevate request ssh:root@q --for 20m --reason "move the database"         # ssh root@q, for 20 minutes
apod-elevate status
```

- **`run`**: the broker runs the command itself, over its own connection, so what you see is all
  that runs: the exact arguments, with anything invisible written out (`$'\x1b'`). They go to the
  remote shell quoted, so a `*` or a `;` in one is only text; for a shell, the agent has to ask for
  one (`sh -c '...'`), and you see it. The command gets no input, and 10 minutes, or `--timeout`
  (`max` at most). The host's login shell has to be sh, bash, zsh, ksh or alike (not fish or csh).
- **`request`**: `ssh`, `scp` and `run` go through until the time is up. Plain `ssh root@q` without a
  window asks for one, of the default length.

A pod with no ssh host in its scope has no ssh, and no `apod-elevate`: relaunch it with `--elevate`.
One that has ssh can ask for any listed target; the request says when it's not in the scope.

**You approve** in `apod broker`: `a` for this command only, `w` for a window (type another time over
the one shown, then Enter), `d` or Esc to deny. Enter denies too, until you move the highlight to
another button. You can allow it, or press `w`, only while the terminal is large enough to show all of it. There's
no session or identity choice, and these requests can't be marked and decided with others. Or from a shell: `apod broker allow ID` for the command,
`apod broker allow ID --for 20m` for a window. The agent's reason is shown as its own words: trust the
command, not the reason.

**A window ends** at its time, and closes every connection and command under it, idle shells
included; ssh in the pod says so shortly before. Time asleep counts, so a suspended laptop doesn't
stretch one. It ends early when you revoke it (`x` on it in view 2, or `apod broker windows` and
`apod broker revoke ID`), when the pod exits, and when the broker stops or restarts: nothing is
saved. The log (`apod broker log`, `log.jsonl`) has each request, command, start and end.

**What has to be so:**

- Every host key of a listed host is in your `known_hosts`, under the name your ssh config uses:
  that's how the broker recognises it (`ssh-keyscan HOST` lists them all). While a listed host has
  none, or for a host key your `known_hosts` doesn't have at all, logins that could be to it are
  refused, not asked.
- The pod connects through the broker, straight to the host. A login through a jump host, an agent
  forwarded to another machine, or the pod's own network (`[ssh] proxy = false`) is refused: the
  broker couldn't close it. The broker ignores a `ProxyJump` for the host in your ssh config too.
- A key you'd rather not have pods use for anything else is one of the identity's
  `[ssh] keys = [...]`, unlocked like the others. If only root's logins should take it, give it a
  passphrase and a short `[ssh] ttl`.
- If `[elevate]` has a mistake, launches with the broker and all its ssh logins are refused until
  you fix it.

**What it doesn't do.** It limits who gets in and for how long, not what they do there. Root can leave
a key, a cron job or a background process that outlives the window, and closing a connection doesn't
always stop what it started. An account that's root through docker stays so: this only controls
pods' logins to it. Sessions you run on the host without apod, and an identity's `[ssh-agent]` key,
don't go through any of it. On the host itself, a separate root key limited with `from="..."` in
`authorized_keys` keeps others out.

**Without the broker's ssh extension** (no broker, or no `[ssh]` key): an identity's `[ssh-agent]` `key` names a passphrase-protected private key kept
outside the identity's home. apod starts an ssh-agent on the host for the run, asks for the
passphrase, and passes only the agent socket into the pod; the key expires after the key TTL (`[keys] ttl` in `config.toml`, default `4h`)
and the agent is killed when the pod exits. `confirm = true` confirms every use.
Host aliases go in the identity's `home/.ssh/config`. The pod can log in anywhere the key works.

## Notifications

`apod-notify [--urgent] TEXT` in a pod sends you a desktop notification on the host, titled
with the agent session's name.

```toml
# ~/.config/apod/config.toml (every identity) or an identity's identity.toml
[notify]
enabled = true
# command = ["my-notifier"]                  # run this instead, with TITLE TEXT
# urgent = ["-u", "critical"]                # added to the command for --urgent (this is the default)
```

The broker sends these, and its own (a request waits, or something blocks a pod), over D-Bus, all
on one connection, so GNOME stacks them. That needs PyGObject on the host (Fedora's
`python3-gobject-base`, Debian and Ubuntu's `python3-gi`), for the `python3` first on your `PATH`:
`python3 -c 'import gi'` says nothing when it's there. Without it, or when D-Bus fails, the broker
runs `notify-send`: you still get the notifications, but each on its own. A `command` or `urgent`
you set is always run as a command, for `apod-notify` only. When the notification server gets one
but doesn't answer within 3 seconds, `apod-notify` fails and says so: it may still show.

A notification has no target, so no level holds `notify:send`: each one waits for your approval
until the identity allows it:

```toml
# an identity's identity.toml, before its first table
allow = ["notify:send", "notify:urgent"]
```

Or approve the first one "for the identity" in the TUI (`p`).

## Pasting images

The pod can't see your desktop, so Claude Code's Ctrl+V finds no image there. The `clipboard`
extension lets it paste images from your clipboard, and only images: copied text, passwords
included, never reaches the pod. It's off unless you turn it on:

```toml
# an identity's identity.toml
allow = ["clipboard:image"]   # paste without asking; without it each paste waits for you
[clipboard]
enabled = true
```

**How it works.** On Linux, Claude Code pastes an image by running `wl-paste -l`, then
`wl-paste --type image/png`. In the pod, `wl-paste` is `apod-clipboard`, which asks the broker.
The broker answers `-l` with the image types on the clipboard only (`image/png`, `image/jpeg`,
`image/gif`, `image/webp`, `image/bmp`), without asking. Reading the image is the
`clipboard:image` action: allowed by the identity's `allow` (no level holds it), or it waits for your
approval while Claude Code waits for the paste. The broker then runs the host's `wl-paste`
(Wayland) or `xclip` (X11) with a fixed command, and passes the image back (up to 20 MB).

**On the host** it needs `wl-clipboard` (Wayland) or `xclip` (X11), and a broker started in
your desktop session: it reads the clipboard with the environment it was started in
(`WAYLAND_DISPLAY` or `DISPLAY`), so start it from a terminal on your desktop, and run
`apod broker restart` after logging out and back in. Without either, the extension stays off,
with a warning at launch.

**Without it,** paste the image's path instead: Claude Code attaches an image when you paste
an absolute path to a `.png`, `.jpg`, `.gif` or `.webp` file (drag the file onto the terminal),
if the pod can see the file (a mount, such as your screenshots folder).

**Check it:** copy an image, then in the pod (`apod NAME -a bash`):

```sh
wl-paste -l                                        # image/png
wl-paste --type image/png > /tmp/p.png && file /tmp/p.png
```

## Nix

A pod can use Nix in two ways:

- **Its own Nix**, in the image, with its own store. Nothing on the host, and any host will do
  (one without Nix too). Each identity's pods build and download everything again, into a store
  of their own: keep it between runs with a volume, or it goes with the pod.

  ```toml
  # an identity's identity.toml; the image installs Nix single-user, its /nix owned by agent
  [pod]
  volumes = { "apod-work-nix" = "/nix" }   # podman fills it from the image's /nix at first use
  ```

- **The host's Nix**, through the `nix` extension (below): one store for the host and every pod.
  What a pod builds or downloads, your shell and the other pods reuse, and the other way round,
  so it saves the space and the time of a store per identity. It needs a multi-user Nix on the
  host ([setting up the host](#setting-up-the-host-for-nix)).

The `nix` extension gives the pod the host's Nix: its store, read-only, and its daemon, through
the broker. The pod builds with the Nix you have, reuses what you've built, and what it builds is
in your store, at the same path. It's off unless you turn it on:

```toml
# an identity's identity.toml (or [nix] alone in ~/.config/apod/config.toml, for every identity)
allow = ["nix:store"]   # without it, every connection is refused
[nix]
enabled = true
```

**What the pod gets:**

- the host's `/nix/store`, read-only, at the same path, even where `/nix` is a link (to
  `/var/nix`, say): the paths in the store name `/nix/store`. It isn't relabelled for the pod
  (the other mounts are, with `:z`): that would relabel every file of your store;
- the host's `nix`, from the store (the daemon's own version), at `/usr/local/bin/nix`, and its
  classic names beside it (`nix-build`, `nix-shell`, `nix-store`, ...);
- `NIX_REMOTE=unix:///run/apod-broker/nix.sock`, the broker's socket, never the daemon's own;
- `NIX_CONFIG` with `experimental-features = nix-command flakes`;
- `NIX_SSL_CERT_FILE`, the host's CA bundle, with the broker's gh-api CA in it when
  [gh-api](#github-api-from-the-pod) is on for the pod.

**How it works.** Each connection to `nix.sock` is the action `nix:store`. It has no target, so
no level holds it: the identity's `allow` does (or a role's). It's checked without asking: a Nix
command opens several connections and holds them, so one that isn't allowed is refused at once,
and Nix says it can't reach the daemon (`unexpected end of file`). The refusal is in `apod broker
log` and the TUI: allow it there for the identity (`p`, or `apod broker allow ID --identity`), then
retry. While it's allowed, it's logged once every ten minutes, not once per connection.

An allowed connection goes to a process the broker starts on the host, as you, for that
connection: `nix daemon --stdio --force-untrusted --process-ops`. It treats the pod as an
untrusted Nix user, whatever your own trust, and passes on to your daemon what that allows: the
pod adds paths it built or downloaded, and builds in the daemon's sandbox, as its build users; it
can't add unsigned paths, pick substituters or turn the sandbox off. The pod never gets the
daemon's socket: to the daemon, the pod is you (`--userns=keep-id`), and if you're in
`trusted-users`, Nix treats you as root. The session's daemon processes end with the pod.

- **Flake inputs** are fetched in the pod. `github:` inputs come from `api.github.com`: through
  gh-api when it's on, where a public repository outside the scope is at `read`
  ([`gh:@public`](#public-repositories)), so nixpkgs comes through without a scope entry.
  Without gh-api, the pod downloads them over its own network. Substitutes come from the
  daemon's caches, on the host.
- **Garbage collection:** a `result` link in the project is a root on the host too, since the
  project is at the same path. One in the pod's home isn't (`/home/agent` isn't on the host), so
  what it points to can be collected.

<a id="setting-up-the-host-for-nix"></a>**Setting up the host.** The extension needs:

- **A multi-user Nix:** a daemon, running as root, with its socket at
  `/nix/var/nix/daemon-socket/socket`, and a store that belongs to root. To tell which you have:

  ```sh
  stat -c %U /nix/store                     # root: multi-user; your name: single-user
  ls -l /nix/var/nix/daemon-socket/socket   # there: the daemon is running
  ```

  A **single-user** Nix (the store is yours, no daemon) can't be shared with a pod: its builds
  would run as you, on the host, outside the pod, where a derivation the agent wrote could do
  anything you can. Use the pod's own Nix (above), or move to a multi-user one: back up what you
  need (`nix profile list`), remove the single-user install (`sudo rm -rf /nix`, then
  `~/.nix-profile`, `~/.nix-defexpr`, `~/.nix-channels`, `~/.local/state/nix`, `~/.cache/nix`,
  and the lines that source `nix.sh` in your shell's startup files), and install multi-user. On
  Fedora, with SELinux enforcing, the Determinate Systems installer sets up its SELinux policy:
  `curl -fsSL https://install.determinate.systems/nix | sh -s -- install`. A multi-user Nix whose
  daemon is stopped: `sudo systemctl enable --now nix-daemon.socket`.
- **A `nix` in the store:** the broker mounts it in the pod, and only one from the store has its
  libraries there too. It takes the first on its `PATH` that resolves into `/nix/store`, then the
  default profile's (`/nix/var/nix/profiles/default/bin/nix`) and yours (`~/.nix-profile`). A
  distribution's package (Fedora's `nix`, in `/usr/bin`) isn't one; with only that, install a nix
  in the store too (`nix profile install nixpkgs#nix`).
- **A daemon that takes `--force-untrusted` and `--process-ops`:** `nix daemon --help | grep -E
  'force-untrusted|process-ops'` lists both.

Without the first two, the extension stays off, with a warning at launch that says which. The
pod can't turn on a flake's own binary caches (`nixConfig`): an untrusted user can't. Trust them
in the daemon's config, such as Logos Basecamp's:

```
# /etc/nix/nix.conf (or nix.custom.conf, depending on the installer); then restart the daemon
extra-substituters = https://cache.nix.logos.co/public
extra-trusted-public-keys = public:l4HrXgL4nw246+LBh2SOJyhz64BoGegOYLheT/iIAPU=
```

**To check on your host.** These depend on your Nix and SELinux, and haven't been tried on every
setup:

- **Your Nix's version** takes `--force-untrusted` and `--process-ops` (behind the experimental
  features `daemon-trust-override` and `mounted-ssh-store`, which the broker turns on for that
  command only, not in your `nix.conf`). An older one fails to start, and the pod gets nothing.
  `nix daemon --help` on the host lists them.
- **The pod is untrusted:** in the pod, `nix store info` (`nix store ping` before Nix 2.19) says
  `Trusted: 0`. If you're in `trusted-users`, this is what keeps the pod from being root to Nix.
- **SELinux:** a labelled pod (after `apod selinux install`) gets the store as your installer
  labelled it, never relabelled: its paths are `default_t`, which apod's module lets containers
  read and run (see [SELinux](#selinux)). `Permission denied` on every store path in the pod means
  the module loaded is from an older apod: `apod selinux install` again (apod says so at launch).
  If apod doesn't say so, the store isn't `default_t`: `ls -Zd "$(realpath /nix/store)"` shows
  its type (`/nix` a link to `/var/nix`, say, makes it `var_t`), which the module doesn't cover:
  run the pod unlabelled (without the module).
- **Locked inputs** already in your store are reused, not downloaded again.
- **`git` inputs** go through the broker's git forwarder only if your Nix fetches them with the
  `git` command (newer ones use libgit2, which doesn't read the forwarder's config: those go over
  the pod's own network, without credentials).
- **Your user `nix.conf`** applies to the broker's daemon process, which runs as you; the pod
  changes only the settings an untrusted user may.

**Check it:** in the pod (`apod NAME -a bash`):

```sh
nix --version                       # the host's
nix store info                      # unix:///run/apod-broker/nix.sock, Trusted: 0
nix build nixpkgs#hello --no-link --print-out-paths
```

## A display

The `display` extension gives the pod a Wayland display of its own, for apps with a window (such
as Logos Basecamp): you watch and use it in a VNC viewer on the host. The pod gets nothing of your
desktop, and its windows never reach it. It's off unless you turn it on:

```toml
# an identity's identity.toml (or ~/.config/apod/config.toml, for every identity)
[display]
enabled = true
# size = "1600x1000"   # the display's size, in pixels
```

**On the host** you need a VNC viewer. `apod vnc` runs TigerVNC's `vncviewer` (`sudo dnf install
tigervnc`, `sudo apt install tigervnc-viewer`), which opens the broker's socket directly. A viewer
that only takes `host:port` (GNOME Connections, Remmina) works through `apod vnc`'s bridge, below.

**The image** needs a compositor, a VNC server and fonts, which the base `apod` image doesn't
have. Build on it:

```dockerfile
# ~/.config/apod/images/Containerfile.apod-gui
FROM localhost/apod
USER root
RUN dnf install -y sway wayvnc grim wtype libcap google-noto-sans-fonts google-noto-sans-mono-fonts \
    && dnf clean all \
    && { setcap -r /usr/bin/sway || true; } \
    && sway --version
USER agent
```

`grim` takes screenshots and `wtype` types text, for the agent; sway and wayvnc are the ones it
can't do without. `setcap -r`: Fedora's sway has a file capability, `cap_sys_nice` (for realtime
scheduling), which a rootless pod can't grant, so the kernel refuses to run it at all
(`Operation not permitted`); sway runs fine without it. Then `apod images rebuild apod-gui`, and `[pod] image = "apod-gui"` (or a
preset's, or `-i apod-gui`).

**What happens at launch.** Before the agent, the pod runs `apod-display`: it starts sway,
headless (no screen, no input devices) and drawing in software (the pod has no GPU), with one
output of the size you set, then wayvnc, serving it on `vnc.sock` in the pod's broker folder. The
pod's environment has `XDG_RUNTIME_DIR=/tmp/apod-display`, `WAYLAND_DISPLAY=wayland-0` and
`QT_QPA_PLATFORM=wayland`, so the apps it starts open their windows there. If something is
missing, `apod-display` says so at the start, and the agent starts without a display. Their
output is in `/tmp/apod-display/display.log` in the pod.

**Watching it:** on the host,

```sh
apod vnc            # the pod in this folder, or the only one with a display
apod vnc ~/src/app  # the pod in that folder
apod vnc 3f2a       # the pod whose session starts so (apod ps)
```

When several pods match (two sessions in one folder), or none in this folder, it lists them, newest
first, and asks which: a number, or Enter for the newest. Each shows its session's name (your
`/rename`, else the title the agent gave it), its folder if they differ or it isn't this one, how long
it has been up and the terminal it was launched from, or `launcher gone` when the apod that started
it no longer runs: a pod that may be left over, with the `podman stop` that ends it.

It runs `vncviewer` on the broker's socket for that pod; `viewer` in `config.toml`'s `[vnc]`
(`APOD_VNC_VIEWER` over it) names another, one that takes a unix socket's path. You can open and close the viewer as often as you like: the
display, and what's on it, stays as long as the pod.

**A viewer that takes `host:port`** (GNOME Connections, Remmina): `apod vnc --port` (or `--port
N`), or `apod vnc` when there's no `vncviewer`, starts a bridge instead. It listens on
`127.0.0.1:5901` (`port` in `[vnc]`, or `APOD_VNC_PORT`, for another; without `--port N`, the next free one when that's
taken), prints the URL to open, `vnc://127.0.0.1:5901`, and relays to the broker's socket until
Ctrl-C:

```sh
apod vnc --port      # apod: vnc: open vnc://127.0.0.1:5901 in your viewer ...
```

While it runs, any user of the machine can connect to that port, without a password: the
broker's socket is yours alone, the port isn't. Stop it when you're done.

**How it's kept apart.** The pod is a VNC server, and you connect to it: it never connects to
your desktop. The viewer doesn't open the pod's `vnc.sock` (the pod's folder is the pod's: it
could put any socket there, or a link to one of yours): it opens a socket the broker serves in
apod's runtime folder, `display/<session>.sock`, mode 0600. The broker relays each connection to
`vnc.sock` only once it's checked that the process listening there is in the pod's pid namespace
(it asks podman for the pod's process). There's no VNC password: only you can reach that socket.
The pod's windows are in a window of the viewer, so none passes for one of yours, and they get
your keystrokes only while the viewer has focus. The viewer does read what the pod sends: keep it
up to date.

**The agent** is told the display is there and that you watch it over VNC: it can't open the
viewer, so it asks you to run `apod vnc` when there's something to see, and knows your clicks
and keys land in the same session. It sees the display with a screenshot (`grim
/tmp/screen.png`, then it reads the file), and how to tell whether it came up. For an app with its
own inspector (Basecamp's QML inspector, in its `.mcp.json`), that's the better way to drive it.

**To check on your host.** These haven't been tried on every setup:

- **Your viewer takes a unix socket's path:** TigerVNC's man page lists `vncviewer [options]
  [unix socket]`. If yours doesn't, bridge it, for one session, with `socat
  TCP-LISTEN:5901,bind=127.0.0.1 UNIX-CONNECT:$XDG_RUNTIME_DIR/apod/display/<session>.sock`
  (any local user can reach a TCP port).
- **sway runs headless in the pod** with the pixman renderer (`WLR_RENDERER=pixman`, wlroots 0.17
  or later) and no seat. `display.log` in the pod says why if it doesn't.
- **The broker reaches wayvnc:** it connects to `vnc.sock`, made in the pod and labelled for it
  with SELinux; the broker runs `unconfined_t`, which the policy lets connect to it, but it hasn't
  been tried. Nor has reading the pod's pid namespace (`/proc/PID/ns/pid` of a process in the
  pod's user namespace, which is yours): if either fails, `apod vnc` opens a viewer that shows
  the connection closed, and the broker's log (`broker.log` in its state folder) says why (`no
  display to show`, `refused a viewer`).

**Check it:** in the pod (`apod NAME -a bash`):

```sh
echo $WAYLAND_DISPLAY                 # wayland-0
grim /tmp/s.png && ls -l /tmp/s.png   # a screenshot of the display
```

then `apod vnc` on the host.

## Scope and levels

The **scope** is where a pod may act: a list of entries, each naming a target (or a pattern of
them) at a **level**, which says what the pod may do there without asking. `gh:acme/widget:write`
lets it open PRs and push branches in `acme/widget`, `gh:acme:read` lets it read every other
repository of `acme`, and anything else waits for you.

**Entries** are written `KIND[:VALUE][:LEVEL]`:

- The **kind** is what sort of thing it is (a GitHub repository, a project board, a Radicle
  repository, a host). Each belongs to an extension, and one extension can declare several:
  `gh` declares `gh:`, `gh-owner:`, `gh-project:` and `gh-search:`. `apod broker scopes` lists
  them all, yours included, with their levels and defaults; an entry of a kind no extension
  provides is ignored, with a warning at launch.
- The **value** says which one. Values take shell-style patterns (`*`), case-insensitive;
  `gh:OWNER` is every repository of OWNER (as is `gh:OWNER/*`). Each kind checks its values:
  `gh:` takes `OWNER` or `OWNER/REPO` (GitHub's characters only, so not `,`, `:` or a space)
  or `@public` ([public repositories](#public-repositories)), `rad:` a RID, `ssh:` a host name,
  `git-local:` an absolute path (`~` is your home) or a pattern.
- The **level**, after the last `:`, is one of the kind's levels. Without a level, the entry is
  at its kind's [default](#defaults).
- An entry its kind can't mean, such as a level that isn't one (`gh:o/r:wrte`) or one with a
  stray character (`gh:o/r:maintain,`), stops the launch with an error (exit status 2), whether
  it's in `--scope`, the identity's `scope` or a preset's (the error names the file). One saved by
  an older version (approved for the identity, or recorded for `apod resume`) is left out, with a
  warning.
- The kind alone is its **project entry**: what the launch's checkout has of that kind. It's in
  every pod for `gh` (the repository `origin` names, and its forks among the project's remotes),
  `gh-owner` (the pod's own GitHub account) and `git-local` (the project folder); for `rad` (the
  project's `rad://` remotes) with `[rad] autodetect`. Written in the scope, it's added where it
  isn't implied (`rad`, `gh-search`), and `gh::read` sets its level (the value is empty: an owner
  may be called `read`).

The scope is the project entries, the identity's `scope`, the presets', `--scope`, and what you
approved for the identity. Forks and repositories the session creates join it.

<a id="public-repositories"></a>**Public repositories** are at `read`, through `gh:@public`, an
entry in every pod's scope (implied, like a project entry), alongside the others: `gh auth status`
shows `gh:@public read (implied)`. A public repository that no other `gh:` entry covers counts as
being in the scope at `read`, for gh, `gh api` (REST and GraphQL), [gh-api](#github-api-from-the-pod)
and git fetches alike: `gh pr view -R NixOS/nixpkgs 1` and a fetch of nixpkgs go through,
`gh pr create` there waits (`needs write on gh:nixos/nixpkgs, which is read`). Reading them gives
the pod nothing it couldn't read over its own network, but for doing it as the account (its rate
limit, its name).

- Only public repositories on which the account has no role beyond `pull` are covered. On one it
  can triage, write to or administer (yours, or your organisation's), its token reads more than
  the public sees (draft releases, Actions variables, webhooks), so those wait for you: name the
  ones a pod should read (`gh:me/tool:read`).
- Whether a repository is public, and the account's role there, is asked of GitHub once every
  five minutes. Private and internal repositories, and any the lookup fails for, aren't covered:
  they wait for you, as before.
- A repository an entry covers keeps that entry's level: `gh:nixos:triage` puts nixpkgs at
  `triage`.
- Owners (`gh-owner:`, `gh repo list`, `gh search --owner`) and searches across GitHub
  (`gh-search:*`) aren't covered. A search limited to one public repository (`gh search --repo R`)
  is, as it is where `gh:` reads. So is what needs only scope on a repository, with its level held
  elsewhere: forking a public repository where `gh-owner:` is at `create`, adding a public issue to
  a board at `write`.
- `gh:@public` is always at `read`: a level written with it (`gh:@public:write`) is ignored.
- To leave it out for an identity, set `public = false` in its `[gh]` table (or in `config.toml`, for
  every identity). A launch, or a preset, can still put it back: `--scope gh:@public`. `x` in the
  TUI's sessions view takes it out of a running pod's scope.
- A git fetch of such a repository is still the action `github:fetch public`, so an identity's
  `deny = ["github:fetch public"]` still stops those fetches, and an `allow` or saved approval
  naming it still reads. Without `gh:@public` they wait for you (an apod from before it let them
  all through).

**Levels.** Each kind lists its levels in order, each including the ones before it, so every
entry allows at least its kind's lowest level (for `gh:` and `rad:`, `read`, with fetches). The
shipped kinds, with their defaults (`apod broker scopes KIND` lists every action of each level, as
does the [reference](reference.md#scope-kinds)):

- **`gh:`**, a repository (`gh:@public`: every public one, always at `read`); default `write`:
  - `read`: fetch; view PRs, issues, CI runs, releases and labels; API and GraphQL reads;
  - `triage`: create, comment on, edit and close issues; comment on PRs; labels;
  - `write`: create and edit PRs, review comments; push branches, force pushes too; sign commits
    and tags;
  - `maintain`: merge, review and close PRs; re-run and start CI; push the default branch and
    tags, delete refs.
- **`gh-owner:`**, a user or organization; default `read`: `read` lists its repositories and
  reads the owner; `create` creates repositories in it and forks into it.
- **`gh-project:`**, a board; default `read`: `read` views boards, items and fields; `write`
  adds, edits, archives and creates items, and adds issues and PRs to boards; `admin` creates
  fields, templates, copies and links.
- **`gh-search:`** has no levels: in scope, searching there goes through.
- **`rad:`**, a Radicle repository; default `write`: `read` fetches, and reads issues, patches
  and CI results; `write` pushes branches and patches (force too), comments and signs;
  `maintain` pushes the default branch and tags, and deletes refs ([Radicle](#radicle)).
- **`ssh:`**, a host, has no levels: in scope, the pod connects to it through the host and logs
  in, a shell there ([SSH](#ssh)).
- **`git-local:`**, a repository with no GitHub or Radicle remote, by its folder; default
  `sign`: `sign` signs commits and tags.

What the names promise, next to GitHub's: apod's `write` never merges, pushes the default branch,
pushes tags or deletes refs (GitHub's does). `maintain` pushes the default branch, on GitHub as on
Radicle, where it's how a delegate lands a patch: to make merges go through pull requests, protect
the branch on GitHub. There's no `admin` on repositories: settings and deletions (`repo edit`,
`repo delete`, `secret`, `release create`, ...) are in no level, nor are `pr merge --admin`,
`push other-ref` and `repo create --public`. Those wait for you, or the identity's `allow` lets
them through. So do `notify:send`, `notify:urgent`, `clipboard:image` and `nix:store`, which have
no target (`nix:store` doesn't wait: it's refused at once).

Some kinds lend their levels:

- `gh:OWNER` at `read` or above also gives `gh-owner:OWNER` `read`: listing repositories you can
  read all of tells nothing more.
- A `gh:` entry at `read` or above lets the pod search where it reads: `gh search --repo R`, or
  `--owner O` with `gh:O`. `gh-search:OWNER` and `gh-search:OWNER/REPO` open searches there without
  reading, `gh-search` alone the project's repositories, and `gh-search:*` searches across GitHub
  (private repositories the account can read included) and queries with `OR`, `NOT` or
  parentheses.
- `gh project list --owner O`, and where `gh project copy` copies to, take the level of
  `gh-project:O` (every board of O), or `read` with any one of O's boards in scope. `--add-project`
  and `--remove-project` (on `gh issue edit` and `gh pr edit`) name boards by title: the broker
  looks the title up among the repository owner's boards and the account's, and needs that board
  at `write` (a title it can't find waits for you).

**Which entry counts.** When several entries cover a target: an exact name beats a pattern
(`gh:OWNER`, `gh:OWNER/foo-*`); then an entry written (or approved) beats an implied project
entry; then the highest level wins. So `gh:acme:read` leaves the checkout's own repository at the
project entry's `write`, and `gh:acme:write` with `gh:acme/secrets:read` keeps `secrets`
read-only. Entries from the identity, the presets and the command line add up in any order.

**How a request is checked.** An action is checked against each of the request's targets whose
kind lists it, at any level: each one's level must include it. The other targets only have to be
in scope, at any level. `gh project item-add 18 --owner acme --url
https://github.com/acme/x/issues/5` needs `write` on `gh-project:acme/18`, and only scope on
`gh:acme/x`, since `gh:`'s levels don't list `project item-add`. A request with no target (`gh api
/rate_limit`) goes through when any entry's level holds the action. An action that no level holds
needs the identity's `allow`. `deny`, and what's never allowed, win over all of it.

<a id="defaults"></a>**Defaults.** An entry written without a level, and a project entry, get the
pod's default for their kind, kind by kind, the first of:

1. `--role`'s, when given;
2. the extension's setting, `[EXT] default_level = { KIND = "LEVEL" }`, in the identity's
   `identity.toml` (or in `config.toml`, for every identity);
3. the identity's `role`'s;
4. the extension's own: `gh` `write`, `gh-owner` `read`, `gh-project` `read`, `rad` `write`, `ssh`
   `connect`, `git-local` `sign`.

Any level can be a default, `maintain` too. The setting is in the table of the extension that
declares the kind: `[gh]` for `gh`, `gh-owner` and `gh-project`, `[git-sign]` for `git-local`.

```toml
# ~/.config/apod/identities/work.toml
[gh]
user = "work-bot"
default_level = { gh = "maintain", gh-project = "write" }   # every gh entry without a level, the project's too
```

**Roles** are named sets of default levels, for a kind of job:

| Role         | For                            | Default levels                                                                       |
| ------------ | ------------------------------ | ------------------------------------------------------------------------------------ |
| `reader`     | Reviewing, answering questions | `gh` read, `rad` read.                                                               |
| `dev`        | Coding                         | `gh` write, `rad` write, `git-local` sign: the kinds' own defaults.                  |
| `maintainer` | Landing work                   | `gh` maintain, `gh-owner` create, `rad` maintain, `git-local` sign.                  |
| `pm`         | Project boards, triage         | `gh` triage, `gh-project` admin, `rad` read.                                         |
| `ops`        | Hosts                          | `gh` and `rad` read, `git-local` sign; signs in every repository in scope (`allow`). |

A role sets only the kinds it names; the others keep their default (so `dev`'s `gh-project`
entries are `read`). An identity names one with `role =`, and `--role` picks one for a launch
(`apod bot --role reader` for a read-only look at a project the identity writes to). Entries
written with a level keep it. An identity without a role gets each kind's default. `apod broker
roles` lists the roles, and `apod broker roles NAME` what one's levels allow.

**Adding actions, for one identity.** `allow` and `deny` in the identity's `identity.toml` are
actions on anything in scope, for that identity's pods, whatever the levels: `allow` for what no
level holds, `deny` for what a level holds that the identity mustn't do.

```toml
# ~/.config/apod/identities/work.toml
allow = ["notify:send"]          # on top of the levels
deny = ["github:push force"]     # never, for this identity
scope = ["ssh:nuc"]

[ssh]
key = "~/.ssh/id_apod_broker"
```

`apod new` asks for the role first, and offers these additions as you set up ssh, signing,
Radicle or notifications. `allow` and `deny` are ignored in `~/.config/apod/config.toml`, like
`role` and `scope`.

**Your own roles**, in `~/.config/apod/roles.toml`. The built-in roles aren't copied there: they're
read from `roles.toml` in the apod checkout, so they change when you update apod. Don't edit that
file, add to it from yours ([format](reference.md#rolestoml)):

- a role with a built-in's name is merged into it: its `default_level` over the built-in's, kind
  by kind, its `allow` and `deny` added;
- a new name is a new role.

```toml
[roles.dev]                                                 # merged into the built-in dev
default_level = { gh-project = "write" }                    # dev pods move cards too

[roles.triage]                                              # a new role
description = "triage issues; read the rest"
default_level = { gh = "triage", rad = "read" }
deny = ["gh:issue close"]
```

**Choosing levels.** A pod that works on one repository of an organization, reads the others and
moves cards on the organization's boards, launched in that repository's checkout:

```sh
cd ~/src/logos-co/flywheels.logos.co
apod work --scope gh:logos-co:read --scope gh-project:logos-co:write
```

- `flywheels.logos.co`, the checkout's `origin`, is the `gh` project entry, at `write`: an exact
  name, so the `gh:logos-co:read` pattern doesn't lower it. Pushes and PRs there go through.
- Every other `logos-co` repository is at `read`: `gh pr create` in one waits, with the reason
  `gh:pr create needs write on gh:logos-co/rfp, which is read`.
- Every `logos-co` board is at `write`: `gh project item-list 18 --owner logos-co` and
  `gh project item-edit` go through.

In a preset, the same is `scope = ["gh:logos-co:read", "gh-project:logos-co:write"]`. Without
levels, `--scope gh:logos-co --scope gh-project:logos-co` puts every repository at `write` and
every board at `read`: listing a board's items goes through, editing them waits.

Keep scope narrow: `gh:fryorcraken` covers every repository of that account, at the default
level unless the entry gives one.

## Approving requests

A request the scope's levels don't allow waits for you, 90 seconds by default (below). Its reason says what's missing: `gh:issue edit needs triage on
gh:acme/widget, which is read`, or `out of this session's scope: gh:other/repo`. It shows up in
`apod broker` (a terminal UI), in `apod broker pending`, and as a desktop notification. Allow it:

- **once**: this request;
- **for the session**: until the pod exits, each target gets its own entry, at the level the
  request needed (`gh:acme/widget:triage`, never the pattern it falls under), and the actions no
  level holds are added to the session's `allow`;
- **for the identity**: the same, saved in `~/.local/state/apod/broker/grants.json` for the
  identity's later launches (the actions apply to its running pods at once). `apod broker grants`
  lists them, `grants rm IDENTITY ENTRY` removes one. Prefer the session for one-offs.

Logins to a [privileged host](#privileged-hosts-root-for-one-command-or-for-a-while) are apart: once
(one command) or for a limited time, never for the session or the identity, nor after the fact.

A rejected request can be allowed after the fact, for the session or the identity, and the agent
retries. From a shell: `apod broker allow ID [--session|--identity]` (only `--session` or
`--identity` once a request isn't waiting any more), `apod broker deny ID`. `apod broker log -f`
follows every request with its decision.

**How long a request waits.** Set `ask_timeout`, in seconds or as a time like `5m`; `0` rejects at
once what isn't allowed. The broker reads it when it starts: `apod broker restart` applies a
change (running pods keep their sessions). `APOD_BROKER_ASK_TIMEOUT` overrides it, in the
environment of the launch (or the restart) that starts the broker.

```toml
# ~/.config/apod/config.toml
[broker]
ask_timeout = "5m"
```

The agent may give up first: its own limit on a command can be shorter than the wait. Claude Code's
is 2 minutes by default; raise it in the identity's file (or a preset's), in milliseconds:

```toml
# ~/.config/apod/identities/NAME.toml
[pod.env]
BASH_DEFAULT_TIMEOUT_MS = "330000"   # 5m30s: a little more than the wait
```

**The TUI.**

- **View 1** lists waiting requests (with the seconds left) above the decided ones, and the selected
  request's actions, targets and reason below. The waiting ones stay at the top: each list scrolls
  on its own, under its heading. Requests the scope allowed are only counted ("38 allowed by scope
  hidden"), unless one then failed, and while a request waits only the last three decisions show:
  `h` lists them all, and hides them again. `a` allows once, `s` for the session, `p` for the identity, `d`
  denies; then the next waiting request is selected, so you can work down the list.
- Or answer as in Claude Code and opencode: Enter presses the highlighted button (the one in
  brackets), Left and Right move the highlight, Esc denies. It starts at "Allow once", or at
  "Deny" for a [privileged host](#privileged-hosts-root-for-one-command-or-for-a-while), and goes
  back there for each request. Enter and Esc only count once a request has been selected for half
  a second, so one meant for a request that just went doesn't answer the next. Esc itself takes
  half a second, to tell it from the start of an arrow key on a slow connection (`ESCDELAY`, in
  milliseconds, changes that).
- To decide several at once, mark them: Space marks the selected one (or unmarks it) and moves
  down, `*` marks every waiting request (or, with some marked, none), Ctrl+click marks one in
  terminals that pass it on. With requests marked, `a`, `s`, `p` and `d` decide them all, whichever
  row is selected.
- **View 2** lists sessions with their scope, each entry with its level, grants, and the open windows
  on privileged hosts with the time left; `x` removes one (revokes a window), `a` and `e`
  [add and change scope entries](#changing-a-running-pods-scope). `/` filters the sessions by name as
  you type (one without a name goes by its identity; several words must all be in it, in any order):
  the arrows move in what's left, Enter keeps the filter and gives the keys back to the list, Esc shows
  all sessions again. **View 3** lists the approvals saved for identities; `x` removes one.
- Tab or `1`–`3` switch views, `q` quits (Esc doesn't). The mouse works: click a tab, a row, or a footer button
  (each shows its key); the wheel scrolls.
- It fits a narrow split: below 80 columns a request's row drops the columns its details repeat, and
  the footer's buttons go on several rows. In a very short one, the buttons that decide a request
  stay when not all fit; every key works either way.
- To select text, hold Shift while you drag, or press `m` to hand the mouse to the terminal (`m`
  again takes it back). `y` copies the selected request's details (OSC 52: kitty, foot, Ghostty,
  WezTerm, iTerm2, Alacritty, tmux with `set-clipboard on`; not VTE terminals such as GNOME
  Terminal).
- On a new waiting request it jumps to it, unless a waiting one is selected already: nothing takes
  you off the one you're deciding, nor does a request GitHub refused. When that one is decided
  elsewhere, or times out, the next waiting one is selected. For each new one it also rings the
  bell and asks the terminal for a desktop notification: `OSC 9` for Ghostty, iTerm2 and WezTerm,
  `OSC 99` for kitty, `OSC 777` for foot, rxvt and VTE terminals, else just the bell. Inside a multiplexer (herdr, tmux, screen, zellij)
  it rings only the bell: they pass the bell on, but keep notification sequences to themselves
  (herdr reads `OSC 9` as a progress report). `tui_notify` in `config.toml`'s `[broker]` (`osc9`, `osc99`, `osc777`,
  `bell`, `none`; `APOD_BROKER_NOTIFY` over it) overrides the guess. Clicking the notification takes you to the TUI's tab or
  split, in terminals that do that (Ghostty does).
- The broker sends its own desktop notification (over D-Bus or with `notify-send`:
  [Notifications](#notifications)), except while a TUI that sends desktop notifications is open
  (`osc9`, `osc99` or `osc777`; not `bell` or `none`): then you get the TUI's notification only. A click on the broker's own notification doesn't take you anywhere.
  If no notification shows while the TUI is open, the terminal ignored the sequence it guessed:
  set `[broker] tui_notify`.
- In a Herdr app terminal (`HC_TERMINAL_ID` set), the TUI also shows that terminal as "needs
  you" (its OSC 7501 status, `app=apod-broker`) while any request waits: `blocked`, with the
  request that `a` and `d` decide as the message. While none waits but one GitHub refused
  [needs you](#when-github-refuses-what-the-broker-allowed), it's `error`, with the cause: there's
  nothing to allow. It has no status otherwise (not idle, which the app would take for done); the
  app's alert takes you to the TUI. While it's open, the broker doesn't mark the agent's
  terminal (see [History, resume and herdr](#history-resume-and-herdr)). `herdr = false` in `config.toml`'s
  `[terminal]` turns it off (`APOD_HERDR=0` for one run).

<a id="changing-a-running-pods-scope"></a>**Changing a running pod's scope.** In the TUI's view 2,
`a` adds an entry to the selected session, and `e` changes the selected one: its level, up or
down, or what it names. Write it as for `--scope` (`gh:acme/widget:triage`); the kinds, then the
kind's levels, show below, with the level it would get in brackets. Enter saves, Esc cancels.

- It applies from the pod's next request, until the pod exits, and only to that session: for later
  launches, put it in the identity's `scope`. A request already waiting still needs your answer.
  The agent isn't told; `gh auth status` in the pod shows it.
- A more specific entry still wins: with `gh:acme/widget:write` in the scope, lowering `gh:acme`
  to `read` leaves the widget at `write`.
- An entry for a [privileged host](#privileged-hosts-root-for-one-command-or-for-a-while) only lets the
  pod ask, as at launch. Changing such an entry to another host ends its open windows, as `x` does.
- An extension is set up when the pod starts. An entry for one that's off in this pod is refused:
  relaunch, or `apod resume`, with `--scope`. So is a kind alone (`gh`, `rad`), which the launch
  works out from the checkout.
- For the same reason, what the launch prepared from the scope stays as it was: git doesn't start
  signing by default in a repository you raise to `write` (`git commit -S` works), and the pod's
  ssh has neither the host key nor the `User` of a host you add (it asks about the key; use
  `ssh USER@HOST`, with `ssh:USER@HOST` in the scope).

Requests and sessions show the agent session's name when it has one (Claude Code's `/rename`),
else the identity. Approve by the actions and targets listed, not by the one-line summary, which
the agent's arguments partly shape.

### When GitHub refuses what the broker allowed

The scope allowing a request doesn't mean it works: GitHub (or Radicle, `gh`, the host's
`ssh-keygen`) can still refuse it once the broker sends it on. The broker reads the answer as it
relays it, and records how each request it let through went:

- **Every failure shows.** Under Decisions, the row says `GitHub refused` or `gh failed` (in
  red) instead of `allowed`, and its details add what happened and what the upstream said.
  `apod broker log` prints it after the request. Failures nobody recognises (a `gh pr view` of a
  branch without a pull request) stop there: what the upstream said is enough for the agent.
- **Recognised causes are explained, to both of you.** The broker knows GitHub's usual refusals
  and says, in one sentence, why, how to fix it and whether the pod can. The agent gets a line of
  its own after GitHub's (`remote: apod broker: allowed by your scope, refused by GitHub: ...` for
  a push; on stderr for `gh`; in the message for the API).

| GitHub says                                                           | Cause                                                   | Fixed                                                            |
| --------------------------------------------------------------------- | ------------------------------------------------------- | ---------------------------------------------------------------- |
| `without workflow scope`                                              | the account's token lacks `workflow`                    | host: `gh auth switch -u ACCOUNT && gh auth refresh -s workflow` |
| `missing required scopes`, `X-Accepted-OAuth-Scopes` the token lacks  | it lacks another scope (`read:project`)                 | host: the same, with that scope                                  |
| `Bad credentials`, `Authentication failed`, 401                       | the token expired or was revoked                        | host: `gh auth login`                                            |
| `SAML`, `SSO`                                                         | the token isn't authorised for the organisation's SSO   | GitHub: authorise it (the URL GitHub gives)                      |
| `Permission to OWNER/REPO denied to ACCOUNT`                          | the account can't write there                           | GitHub: its access, or another `--gh-user`                       |
| `Resource not accessible by integration` (or `personal access token`) | a fine-grained token, or an app's, lacks the permission | GitHub: the token's permissions                                  |
| `GH006: Protected branch update failed`                               | branch protection                                       | the pod: another branch and a pull request                       |
| `GH013` with a secret, `push protection`                              | a secret in the pushed commits                          | the pod: take it out of the commits                              |
| `GH013`, `Repository rule violations`                                 | the repository's rules                                  | the pod: what the rules ask                                      |
| `rate limit exceeded`                                                 | the account's API rate limit                            | the pod: wait                                                    |

The same for the broker's own key: a commit signature or a Radicle push that fails because the
key isn't loaded in the broker's ssh-agent says to run `apod broker keys`.

- **What only you can fix waits under "Needs you"**, at the top of the TUI's Requests view (in
  red: `BLOCKED by GitHub`), one row per session and cause. The agent is told plainly that it
  can't fix it from the pod, not to work around it (other remotes, rebasing, rewriting history),
  and to tell you. The row's details say the cause, the fix and where to run it; `c` copies the
  fix (the command alone), `x` dismisses it. It also leaves when the same session's next request
  of the same kind on that repository works (its next push of a branch, after you fixed the token), and
  when the session ends. While there's one and no request waits for approval, the status of the
  TUI's terminal is an error with the cause (in a Herdr app terminal). The agent's herdr pane is
  marked blocked, as for a request waiting for approval
  ([History, resume and herdr](#history-resume-and-herdr)); you get a desktop notification. From a
  shell: `apod broker pending` lists them, `apod broker dismiss ID` dismisses one.
- **After a token fix**, the broker reads the account's token again on the next request (it
  forgets it when GitHub refuses it), so the agent can retry at once.
- **Warned at launch.** For a pod with a `gh` entry at `write` or above, the broker reads the
  account's token scopes (one `GET /user`); when a classic token lacks `workflow`, the agent's
  startup context says that pushes touching `.github/workflows/` will be refused, and to tell you
  rather than work around it. Fine-grained tokens don't report their scopes and aren't checked.
  Granting `workflow` lets any pod with `write` on a repository push workflow changes, and so
  reach its Actions secrets: give it only to an account whose pods you'd trust with that.

## Without the broker: tokens

An identity with `broker = false` in its file can use a GitHub token instead: `apod token bot` stores a
fine-grained one as the podman secret `gh-bot` (prompted without echo), and `gh` and `git push` in
the pod have whatever it allows. `[token] identity = "other"` uses another identity's token.
Without either, `gh` and HTTPS pushes are unauthenticated.

**Moving an identity from a token to the broker.** `apod identities` shows each identity's token: `set`
(its own), `gh-OTHER` (another identity's), or `unused` once the broker replaces it, and lists
tokens no identity launches with. For each identity:

1. Log the token's GitHub account in to the host's `gh`, once per account ([GitHub](#github)).
2. In its `identity.toml`, remove `broker = false` and add `[gh] user`, any extra scope and, if the
   default levels don't fit, a `role` (top-level keys first). For an identity with an `[ssh-agent]`
   key, an `[ssh]` table with the key, and the hosts as `scope = ["ssh:HOST"]` entries,
   replaces `[ssh-agent]` and, if that was only for ssh, `[pod] network`.
3. Relaunch, check `gh auth status` and a push in the pod, then remove what the broker made
   redundant: `apod token IDENTITY --rm`, `[token]`, and the token itself on GitHub
   (Settings → Developer settings → Personal access tokens).

## Mounts, network and images

**PID 1.** Pods run with `podman run --init`: podman's small init (catatonit) is the pod's
first process, and it reaps processes orphaned in the pod. Without it the agent would be PID 1,
which never reaps them: every background process that outlives its parent (a test's daemon, an
ssh-agent, git) would stay a zombie, and a long session would fill the pod's process limit
(2048) until nothing more could start. A pod started by an older apod has no init: restart it.

**Ctrl+Z.** No shell runs above the agent in the pod, so nothing could `fg` it after Ctrl+Z
suspends it (Claude Code: "Run `fg` to bring it back"): the terminal would be stuck. The pod's
start script leaves a small watcher behind, which resumes the agent within a second of it
stopping: Ctrl+Z does nothing lasting. A pod started by an older apod doesn't have it: from
another terminal, `podman exec POD kill -CONT 2` (`podman ps` names the pod) brings it back.

**Mounts.** Only the project folder is mounted (read-write), plus the identity's home and
`[pod] ro` and `rw` paths, your `~/.claude/CLAUDE.md` and `~/.claude/skills` read-only, the session's
[work log](#work-logs) (`/run/apod-worklog`, read-write) and, with the broker, its folder
(`/run/apod-broker`) and the extensions' commands (`gh`, `apod-sign`, ...).

When the project is a linked worktree (`git worktree add`, or herdr's worktrees), its `.git` is
a file pointing into the main repository's `.git`, which holds the worktree's HEAD and index and
the objects, refs, config and hooks they all share. apod mounts that `.git` read-write too, at
the same path, once the main repository's record of the worktree points back at the folder (the
pod can rewrite its `.git` file). A `[pod]` `ro`/`rw` entry or `--ro`/`--rw` naming that `.git` sets its
mode instead (read-only, git in the pod can't commit). The main checkout's files stay out of the
pod.

Git in the pod lists the repository's worktrees that aren't mounted as prunable, and
`git worktree prune` or `git worktree remove` there would delete their records (`.git/worktrees/<name>`:
their HEAD and index), which breaks those worktrees on the host. So `.git/worktrees` is mounted
read-only, but for the records of the worktrees in the pod (the project's own, and any mounted
read-write), and those commands fail, for worktrees the host adds while the pod runs too. A main
checkout's pod gets the same when the repository has worktrees outside the pod at launch. A
`[pod]` `ro`/`rw` entry or `--ro`/`--rw` naming `.git/worktrees` sets its mode instead. The agent
is told to leave them alone, and the pod's git config has `gc.worktreePruneExpire=never`. What
this costs in the pod:

- `git worktree add` fails. For flows that add worktrees, launch the pod in
  [a clone of its own](#a-clone-for-worktree-flows).
- `git gc` doesn't expire reflogs (`gc.reflogExpire` and `gc.reflogExpireUnreachable` are
  `never`: it would fail on the other worktrees'). `git gc` on the host still does.
- Renaming a branch that another worktree has checked out renames it but leaves that worktree's
  HEAD on the old name: rename it back on the host (`git branch -m NEW OLD`).

```toml
# ~/.config/apod/identities/work.toml
[pod]
ro = ["~/src/shared-libs"]
rw = ["~/src/work/tmp"]
```

For one run, `--ro PATH` (`-m`) and `--rw PATH`. A command-line entry overrides the identity's mode
for the same path; a missing command-line path is an error, a missing identity path a warning.
apod refuses mounts that would expose its own files: its config, data, state and runtime folders
([where they are](reference.md#where-apod-keeps-its-files)),
the apod checkout (read-write), anything that contains them, and a read-write mount of your home folder. A
read-only `~/.local/share/apod/worklog` (or a folder in it), `~/.local/state/apod/history.jsonl`,
`~/.local/state/apod/broker/log.jsonl` and an identity's transcripts,
`~/.local/share/apod/identities/<identity>/home/.claude/projects` (or a folder in it), are fine, for
a pod that reviews them ([work logs](#work-logs)), but not by a path through a symlink in apod's
folders, which a pod may have made. The project folder can't be one of
apod's folders or contain one either (apod won't launch in `~` or `~/.config`); it stays writable
even inside a read-only entry. The first launch relabels mounted trees for SELinux (`:z`), which
can take a while on big trees. A running pod can't gain mounts: exit and relaunch with
`-- --continue`, or `apod resume --rw PATH` ([resume](#history-resume-and-herdr)).

**Environment.** `[pod.env]` sets variables in the pod, with their values in the identity's file.
For a secret (an API key), list its name in `[pod] env_from` instead, and keep the value in your
own environment (a password manager, your shell's startup): the file then holds no secret, and can
go in a dotfiles repository with the rest of `~/.config/apod`.

```toml
# ~/.config/apod/identities/work.toml
[pod]
env_from = ["OPENAI_API_KEY"]   # passed as -e OPENAI_API_KEY: podman takes the value from apod's environment
```

The value isn't in podman's command line (`ps` doesn't show it), nor in `history.jsonl`. A name
that isn't set when you launch is left out, with a warning. Once passed, the value is in the pod,
like any variable: the agent can read it, and use it as the account it belongs to can.

**Network.** Pods use podman's default network (pasta). On some hosts (seen on Wi-Fi) pasta
gives pods IPv6 only, so IPv4-only destinations such as Tailscale hosts are unreachable; a
`[pod] network = "host"` shares the host's network instead, its localhost services
included.

**Images.** `Containerfile` builds the base `apod` image: Fedora, Claude Code, opencode, git, gh and
a few tools (jq, ripgrep, Python, Node 22 for opencode), and no toolchain. An identity's `[pod] image`, a
preset's (below) or `-i IMAGE` picks another; `[pod] image` in `config.toml` (or `APOD_IMAGE`, over it) is
the one for launches where none of those does. To add a project's toolchain, build on
it:

```dockerfile
# ~/.config/apod/images/Containerfile.go
FROM localhost/apod
USER root
RUN dnf install -y golang && dnf clean all
USER agent
```

```sh
apod images rebuild go    # podman build -t go -f ~/.config/apod/images/Containerfile.go ~/.config/apod/images
```

```toml
# ~/.config/apod/identities/work.toml
[pod]
image = "go"
```

Put tools under `/opt`, not the home folder, so the mounted home can't hide them.

**Rebuilding.** `apod images` lists the images, `apod images rebuild` builds `apod` from the checkout's `Containerfile`, then every
`~/.config/apod/images/Containerfile.NAME` as image `NAME` (the `images` folder is the context),
each after the images it is built on: a `FROM`, `COPY --from` or `RUN --mount=...,from=` naming
another of them (`NAME` or `localhost/NAME`, untagged or `:latest`; a `FROM ${ARG}` takes the
default of an `ARG` above the first `FROM`) puts that one first, so images built `FROM localhost/apod`
get the fresh one, and an image built on another of yours gets that one fresh too. Otherwise the
order is `apod` first, then by name; images built on each other in a loop stop it before any build
(`apod images` warns and lists them in name order).
Name images to rebuild only those (`apod images rebuild apod go`, still in that order), `--system`
or `--user` for one kind, `--dry-run` to see the commands. Naming an image doesn't add the ones it
is built on: name them too to refresh them. It lists the images it is about to build first, in
order. Everything after `--` goes to `podman build` as it is, for `--no-cache` or
`--pull=newer`. The `apod` image's Claude Code and opencode installs are its last steps, behind a
`CLIENTS_REV` build argument that `apod images rebuild` sets to the current time: every rebuild
fetches the latest of both and still reuses the cached layers before them (so the dnf packages
stay as they were: `-- --no-cache` or `--pull=newer` refreshes those; old client layers stay as dangling
images, `podman image prune` clears them). (A plain `podman build`
reuses the cached install unless you pass `--build-arg CLIENTS_REV=$(date +%s)`.) It stops at the first image that fails.

To work on apod itself, an image with what CI runs:

```dockerfile
# ~/.config/apod/images/Containerfile.apod-dev
FROM localhost/apod
USER root
RUN dnf install -y zsh ShellCheck && dnf clean all
USER agent
```

**Changed:** the `apod` image used to carry Rust (rustup, rustfmt, clippy), gcc, cmake, make,
pkgconf, openssl-devel and pnpm, and the repository had a `Containerfile.dev`. They are gone: put
what you need in an image of your own, as above, and rebuild.

**Presets.** The image, mounts, network, volumes and environment belong to a kind of job more
than to an identity: the same toolchain and source trees serve your own identity and a bot's. Rather
than an identity for each pair (two homes and logins for one identity, its `[git]` and `[gh]`
copied), put them in a preset, `presets/NAME.toml` in the config folder, and pick it at launch:

```toml
# ~/.config/apod/presets/logos.toml
description = "Go toolchain; the Logos repositories, read-only"
[pod]
image = "go"
ro = ["~/src/logos-co", "~/src/logos-blockchain", "~/src/logos-messaging"]
```

```sh
apod work -p logos ~/src/logos-co/some-repo     # your identity, with the Go toolchain and the Logos trees
apod bot -p logos ~/src/logos-co/some-repo      # the bot's identity and scope, the same pod settings
apod work ~/src/rad/apod                        # neither: the Logos trees aren't mounted
```

A preset adds to the identity's own `[pod]` (mounts, volumes and variables join it; `image` and
`network` replace it), and several are merged (`-p logos,nix`): what each sets joins the others',
and two that set the same thing differently, such as two images, are an error rather than one
winning. The same setting in both, a read-only mount of one folder say, is fine. `-i`, `--ro` and
`--rw` still win.

A job can also come with where the agent works, and at which level: a preset's `scope` is what
`--scope` would give, so a triage job needn't be typed out at each launch:

```toml
# ~/.config/apod/presets/logos-triage.toml
description = "Triage the issues of the Logos ecosystem repositories"
scope = ["gh:logos-co/ecosystem:triage", "gh:logos-co/rfp:triage"]   # added to the identity's
[pod]
rw = ["~/src/logos-co/ecosystem", "~/src/logos-co/rfp"]
```

`apod work -p logos-triage` acts as `work`'s identity, with those repositories in scope at
`triage`: issues edited, labelled and closed, no pushes. Who acts (the git identity, the GitHub
account, the keys), the identity's role and default levels, its own `allow` and `deny`, and its
connectors stay the identity's. `apod presets` lists
them. The rules are in the [reference](reference.md#presets).

## A clone for worktree flows

Some flows add worktrees of their own: a runner that gives each piece of work a
`git worktree add`, or Claude Code subagents with `isolation: "worktree"` (under
`.claude/worktrees`). In a pod on a linked worktree, or on a main checkout with worktrees
outside the pod, `git worktree add` fails ([Mounts](#mounts-network-and-images)). Give such a
flow a clone of its own: a folder that only pods use, with every worktree inside it. All the
worktrees are then in the pod, so `git worktree add`, `remove` and `prune` work, and your
checkout's `.git` (its hooks and config) stays out of reach.

```sh
git clone https://github.com/acme/widget ~/src/pods/widget   # on the host, before any pod uses it
apod work ~/src/pods/widget                                   # its remote puts gh:acme/widget in scope
```

Or let the first pod clone it, through the broker. Launch in an empty folder, with the repository
in scope (the folder has no remote yet to put it there), and have the agent run
`git clone https://github.com/acme/widget .`:

```sh
mkdir -p ~/src/pods/widget
apod work --scope gh:acme/widget ~/src/pods/widget
```

Keep the clone in a host folder, not in the pod's `/tmp`: that goes when the pod ends, with any
work that wasn't pushed. Then:

- **Launch pods at the clone's root,** not in one of its worktrees: that's a pod on a linked
  worktree again, and `git worktree add` fails in it.
- **Work leaves by push.** The broker checks each push against the scope and its levels. To
  review a pod's work, fetch the branch it pushed into your own checkout, from the remote
  (`git fetch origin BRANCH`), not from the pods' folder.
- **The folder is the pods'.** They write its hooks, its config and its `.claude/settings.json`,
  so don't run git, or any other tool, in it on the host. Reading or deleting its files is fine.
  A pod can change its remotes, and `origin` and its forks join later pods' scope: read
  `.git/config` before launching a more powerful identity there
  (`cat ~/src/pods/widget/.git/config`).
- **Pods in the same clone share its `.git`,** as worktrees do. Each works in its own worktrees,
  and all of them are in every pod. For pods that mustn't touch each other's work, give each a
  clone.
- **A big repository:** `git clone --filter=blob:none` fetches the files' contents as git needs
  them, through the broker too. Avoid a shallow clone (`--depth`): rebases and merges need the
  history.
- **A worktree added outside the clone** (in `/tmp`, say) leaves its record behind when the pod
  ends. Later launches take it for a worktree in use on the host, and `.git/worktrees` is then
  read-only in the pod. Delete that record on the host:
  `rm -r ~/src/pods/widget/.git/worktrees/NAME`.

## SELinux

Pods normally run with SELinux labelling (podman's `container_t`), and their mounts are relabelled
for it (`:z`). Pods that use a socket on the host, the broker's or a per-run ssh-agent's, are the
exception: SELinux stops a container from connecting to a socket of one of your own processes, so
by default these pods run with labelling off (`label=disable`, and their mounts aren't
relabelled).

`apod selinux install` lets them keep it. It loads a small policy module,
[`selinux/apod.cil`](../selinux/apod.cil), with sudo: containers (`container_t`) may connect to
unix sockets of unconfined processes (and read the Nix store, below). These pods then run as ordinary containers with relabelled
mounts, and the broker and per-run ssh-agents run at the plain `s0` level. That's what limits the
rule to apod's sockets: a container can only reach a socket file mounted into it and relabelled
(apod does that for its own sockets only), served by a process at a level its categories
dominate, which `s0` is and your login session's processes (`s0-s0:c0.c1023`) aren't.

```sh
apod selinux install       # sudo semodule -i ...; records it in ~/.local/state/apod/selinux
apod broker restart        # the broker now runs at s0
apod selinux status        # or remove, to go back to label=disable
```

**The Nix store.** The [Nix](#nix) extension mounts your `/nix/store` read-only, without
relabelling it (that would relabel every store path on the host). Its paths are `default_t`, the
type of a path no file-context rule names (new ones take `/nix/store`'s), which containers may
not read. The module's other rules let `container_t` read, map and run `default_t` files, and
nothing more: no write, create, rename or relabel. A container still reaches only what's mounted
into it, and the store is readable by every user of the host by design. They apply to any
`default_t` path, though: `sudo find / -xdev -context '*:default_t:*' -prune` lists yours on
the root filesystem (on a typical host, `/nix` alone); `-xdev` stays on one filesystem, so run it
again for each other one (`findmnt -t ext4,xfs,btrfs` lists them; a btrfs subvolume such as
`/home` counts as another). Giving the store a type of its own instead would mean relabelling all
of it, and could take the daemon's `bin_t` (from the Determinate installer's policy) with it.

apod records the module's checksum when it loads it: a launch, and `apod selinux status`, say
when the module loaded is older than this apod's (`apod selinux install` again).

If a pod can't reach the broker after this, SELinux has denied something the module doesn't
allow yet: `sudo ausearch -m avc -ts recent` shows what, and `apod selinux remove` goes back to
running these pods with labelling off.

## claude.ai connectors and MCP servers

claude.ai connectors (Notion, Google Docs, …) come with the Claude account and act as you, so apod
turns them off unless enabled for the run with `-c` (comma-separated, repeatable) or the identity's
`[pod] connectors`; `none` turns off the groups before it (`-c none`: all of them). This, and the
local MCP servers below, apply to Claude only: opencode and bash ignore `-c`, with a warning.

Groups: `notion`, `gdoc` (Docs, Drive, Sheets), `todoist`, `canva`, `lovable`, `utsjitsu`,
`claudedocs`. Other known connectors are denied, and a PreToolUse hook blocks any claude.ai
connector tool that isn't enabled, including ones added to the account later.

`-c google-docs-mcp` runs a local
[google-docs-mcp](https://github.com/fryorcraken/google-docs-mcp) checkout
(`~/src/fryorcraken/google-docs-mcp`) in the pod from a read-only mount,
with scopes `docs,sheets,slides,drive` and lazy tools. `config.toml` changes both (`APOD_GDOCS_MCP` and
`APOD_GDOCS_SCOPES` override it):

```toml
# ~/.config/apod/config.toml
[gdocs]
mcp = "~/src/google-docs-mcp"
scopes = ["docs", "drive"]
```

Sign in again (`apod google-auth`) after adding a scope. Each identity signs in
once on the host with `apod google-auth <identity>`. It can't be combined with `gdoc`.

## Work logs

Each session keeps a work log on the host, `~/.local/share/apod/worklog/<id>/worklog.md`, mounted in
the pod at `/run/apod-worklog/worklog.md`. Claude is told to add to it after each meaningful
step: a dated heading (`## 2026-11-11`), then what it did, decided or found, what's blocked and
what's next, with links to PRs, issues and commits. The logs outlive their pods, so an agent can
review a week's work across every session, for a status update for example.

The id is the session's id (Claude's, or opencode's), so `apod resume` carries on with the same
log; other launches (`--continue`, bash) start a new one. The `worklog` field of each launch in
`history.jsonl` names its log, with the identity, folder and time it was started.

Treat the logs as the agent's account, not as a record: the pod can write anything in them. The
broker's `log.jsonl` is the record of what it actually did on GitHub, Radicle and ssh. And
since a pod writes them, be careful about handing them to an agent on the host that has more
access than the pods did: run the review in a pod, with the logs mounted read-only
(`apod reviewer --ro ~/.local/share/apod/worklog ~/reports`), rather than with your own `claude`.
opencode isn't told about its log yet (only Claude gets apod's notes at startup).

For more than the agent's account, mount an identity's Claude transcripts too, read-only:
`~/.local/share/apod/identities/<identity>/home/.claude/projects` (a folder per project, with a
`<session>.jsonl` per session, the same id as the session's work log), or one project's folder
in it. Only that folder is allowed, not the rest of the home, which holds the identity's login,
nor a path through a symlink in it: the pod could have made `projects` a symlink to `~/.ssh`.

```sh
apod reviewer --ro ~/.local/share/apod/worklog --ro ~/.local/share/apod/identities/work/home/.claude/projects ~/reports
```

The transcripts hold everything the sessions saw: the files they read and their commands' output
(a token one printed included). Like the logs, they're the pods' to write: a pod can put anything
there, its own login included ([SECURITY.md](../SECURITY.md#the-container)). opencode's sessions
aren't covered: they're elsewhere in the home.

## History, resume and herdr

Every launch is recorded in `~/.local/state/apod/history.jsonl`: identity, agent, folder, options,
session id and terminal tab. Each new Claude or opencode run gets its own session id (opencode's
in opencode's own format, passed with `--session`; with `-n NAME`, the pod first creates the
session under that id with the name as its title), and pods are
labelled with identity, folder and session. `apod history` lists folders and identities, most recent
first.

`apod resume` offers Claude and opencode sessions that aren't running and have a conversation (a
prompt or an answer: one with only slash commands has none), and relaunches each with its own
agent, identity and options (`-- --resume ID` for Claude, `-a opencode -- --session ID` for
opencode). The list says each one's agent and identity, and its title (Claude's `/rename`, or
opencode's), else its first prompt, the last changed first; if the default is another identity's
than the latest launch's, the question says so. If
the latest launch in the folder isn't listed, resume says why (a bash shell, a `--continue` or
an opencode subcommand such as `run` records no session; or it's still running, has no
conversation, or was marked done). If the current tab launched one of them, it resumes that one;
if there's only one, that one; otherwise it lists them and asks. The tab id is the first set
variable among `pane_env` in `config.toml`'s `[terminal]` (default `["HERDR_PANE_ID", "HC_SCOPE"]`;
`APOD_PANE_ENV="A B"` overrides it); a tab whose id changed since
(a restart that gives tabs new ids) isn't recognised. `--list` always asks,
`--latest` takes the first in the list, and `--claude` opens Claude's own picker for the latest
Claude launch's identity.

`apod resume --done` lists the same sessions and marks those you choose done (numbers apart by
spaces, commas or semicolons, ranges like `2-4`, or `all`; in `resume-done`, next to
`history.jsonl`): resume doesn't offer them again, unless one is launched again later. Their
transcripts and work logs stay, for reports. Sessions of a folder that's gone (a removed worktree)
aren't offered either, as resume lists a folder's own; they come back if a folder is made again at
the same path.

opencode keeps its sessions in a database in the identity's home
(`.local/share/opencode/opencode.db`), which resume reads (Python's `sqlite3`); opencode launches
from before apod recorded their id aren't offered.

To carry on with more than the session was launched with, give launch options to `apod resume`
(all but `-a`). They go after the recorded ones, as if typed after them: `--scope`, `--ro`,
`--rw` and `-p` add to the session's, a `--rw` over a recorded `--ro` of the same path makes it
read-write, and `--role`, `-i` and `--gh-user` replace the session's. `-c` adds to the session's
connectors (the identity's `[pod] connectors` included), and `-c none` turns them off. A
`--role`, `--scope` or `--gh-user` turns on the broker of a session launched with
`--no-broker`, and `--no-broker` drops the session's `--role`, `--scope` and `--gh-user`:

```sh
apod resume --scope gh:acme/gadget --rw ~/src/acme/gadget   # one more repository, and its checkout
apod resume --role maintainer                               # maintainer's default levels, over the launch's
```

The relaunch is recorded with its options, so the next `apod resume` keeps them; giving the same
ones again doesn't repeat them. To go back to fewer, launch the session yourself, with its
folder: `apod <identity> [options] <dir> -- --resume <session id>`, or
`apod <identity> -a opencode [options] <dir> -- --session <session id>` (the id is the `session`
of its launches in `history.jsonl`).

[herdr](https://herdr.dev) is a terminal multiplexer for coding agents, and apod is built to run
in its panes:

- **Agent detection.** In a pane herdr sees `podman`, not the agent inside the container. apod sets
  `HERDR_AGENT=claude` (or `opencode`) on the podman process, so herdr reads the pane as that agent
  and shows its working, blocked and idle states. The variable stays on the host.
- **"Needs you" while the broker waits.** A request waiting for your approval looks like work to
  herdr: the agent's tool call just hasn't returned. When a pod is launched from a herdr pane
  (`HERDR_PANE_ID` and `HERDR_SOCKET_PATH` set), the broker reports that pane to herdr as
  `blocked` (source `apod:broker`, message "apod broker: <the request>") for as long as a request
  of the pod waits, and releases the pane when the last one is allowed, denied or times out, so
  herdr goes back to reading the screen. The same while a request of the pod GitHub refused for a
  reason only you can fix is under "Needs you" (message "apod broker: BLOCKED by GitHub: <the
  cause>"), until it leaves it. herdr's blocked rollups, notifications and `agent wait`
  then see it: a sound when the pane is in a background workspace, and a popup when it isn't in
  the active tab, if you turned popups on (`ui.toast.delivery`, `off` by default). Only for
  `claude` and `opencode` pods. It's best effort: if herdr isn't answering, requests wait as before.
  `herdr = false` in `config.toml`'s `[terminal]` turns it off (`APOD_HERDR=0` for one run).
- **The same in the Herdr app** (herdr-core: `HC_TERMINAL_ID` set). There a terminal's status is
  what its program writes in its output (OSC 7501, the Program Status Protocol), which Claude Code
  does, and the app has no call to set it from outside. So apod gives the broker the terminal's
  device (`tty`), and while a request of the pod waits, the broker writes the status there itself:
  `blocked` (`kind=permission`, message "apod broker: <the request>"), so the app plays its sound
  and shows its popup, then `working` once the last one is allowed, denied or times out (Claude's
  tool call goes on; its next report replaces it). Only for `claude` pods, and only while no
  `apod broker ui` is open in a Herdr app terminal: that one says "needs you" in its own terminal
  instead, where you approve. It writes nothing else to the terminal, and only to a `/dev/pts`
  device of yours. `herdr = false` turns it off, as above.
- **Chat on your phone with OpenHerdr.** [OpenHerdr](https://github.com/enzodevs/openherdr) shows
  a Herdr app terminal as a chat when labels on it name the agent's session file. For a `claude`
  pod, apod sets them (`openherdr.session.kind`, `openherdr.session.value`, with `herdr-core
  label`): the file in the identity's home on the host. The hook below tells it which session
  Claude is in, so they follow `/clear` and `/resume`, and apod takes them off when the pod ends.
  The pod gets neither the terminal's id nor herdr-core's socket. `herdr = false` turns this off too.
- **Recovery after a herdr restart or crash.** herdr restores container panes as plain shells in
  the right folder. Run `apod resume` there: apod recorded the tab each session was launched from
  (`HERDR_PANE_ID`, or `HC_SCOPE`), so it goes straight back to that tab's session while the tab
  keeps its id; otherwise it takes the folder's only session, or lists them, the last changed
  first.
- **Resume after a terminal restart (OSC 7577).** In a terminal that implements the
  [Program Resume Protocol](https://www.superlogical.com/rex/docs/build/program-resume) (it puts a
  token in `OSC7577_TOKEN`, as Rex does), a Claude launch tells the terminal how to bring it back:
  `apod <identity> [the launch's options] <dir> -- --resume <session id>`, the command `apod resume`
  would run, from the folder you launched in; or, while the session has no message yet (Claude
  can't resume one), the launch itself, with its `-n` name. The terminal decides whether and when to run it after it
  restarts, and the relaunch reports again. The report is signed with a hash of the token and
  never carries it.

  Claude in the pod doesn't get the token: apod takes it out of its environment, so nothing it
  starts gets it, not the broker or podman, and not the pod, even through `[pod] env_from`. With
  it, a program in the pod could make the terminal run any command on the host. So apod reports
  for Claude, and a hook it gives Claude in the pod (`SessionStart` and `UserPromptSubmit`) writes
  the session Claude is in to the work log folder (`.apod-session`): apod reports again when the
  first prompt is sent, after a `/clear` (a new session) or a `/resume` in Claude, and after
  `--continue`, once Claude says which session it went on with. It takes from that file only a
  session id and a state, and records a session it didn't know in the history, for `apod resume`,
  which then doesn't offer the session a running pod's Claude is in.

  When the pod ends, apod clears the report: you ended it, from Claude or with `podman stop`. When
  apod itself gets SIGHUP or SIGTERM, the terminal went away: apod stops the pod and keeps the
  report, since the session is what the terminal should bring back. `osc7577 = false` in
  `config.toml`'s `[terminal]` turns it off (`APOD_OSC7577=0` for one run).
- **Many agents side by side.** Claude's agent view and background sessions are off inside pods (a
  pod lives only as long as its main process). Run several pods in herdr panes instead. Each pod
  has its own `~/.claude/sessions` (Claude's list of running sessions, by process id, which pods
  of an identity would otherwise overwrite); conversations, `/rename` titles and the work log are
  kept as before.

## Checking a setup in a real pod

```sh
apod work -a bash ~/src/org/repo
gh auth status; gh pr list; git fetch; git push origin HEAD:refs/heads/apod-broker-test
git commit --allow-empty -m test && git log --show-signature -1
ssh devbox true; ssh some-other-host true          # the second one waits: apod broker
git push rad HEAD:refs/patches -o patch.message="broker test"
gh pr merge 1                                      # waits: approve or deny in apod broker
```

The broker's own tests (`python3 tests/test_broker.py`) use a fake `gh`, a local git server, a
stand-in for Radicle storage and real ssh-agents.
