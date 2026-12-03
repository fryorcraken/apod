# Design: access levels per scope entry

Status: proposal, for review. Nothing here is built yet.

## Why

The broker checks two things separately: the scope (*where*: `gh:OWNER/REPO`, `gh-project:OWNER/N`,
`rad:RID`, `ssh:HOST`, `git-local:PATH`) and one role per pod (*which actions*, a flat list). They
don't line up. `apod fryorcraken --scope 'gh:logos-co/*' --scope 'gh-project:logos-co/*' --preset
logos` still asked before `gh project item-list 18 --owner logos-co` ("not allowed for role dev:
gh:project item-list"): the entry says "work on the boards", but `dev` has no project actions, and
`pm`, which has them, can't push or sign. Real jobs mix levels by target: write on one repo, read
on the rest of the org, write on a board. Today the only way to get that is a made-up role in
`roles.toml`.

## The model

Each scope entry carries a **level**: `gh:logos-co/flywheels.logos.co:write`. Each scope kind
declares its levels, in order, and the actions at each; a level includes the ones before it. An
action on a target is allowed outright when the target's level includes it. Some kinds have no
levels: being in scope is all there is (`gh-search:`).

Each extension sets its kinds' **defaults**: the level of an entry written without one, and what
the kind's **project entry** (the kind alone, `gh`, `rad`) covers, from the launch's checkout.
Where an extension lets you, you change its defaults in its table (`[gh] default_level`).

`allow` and `deny` stay, for actions without a target and for anything finer than a level, and
`HARD_DENY` still wins over everything. The pod-wide role goes: `role` and `--role` remain as names
for a bundle of default levels (plus `allow` for what no level holds), so every existing launch
can still do what it does today.

Every kind with levels also has `none`, below its first: the target is in scope (a request may
refer to it, and `allow` applies to it), but the level allows nothing.

## Syntax

```sh
apod work --scope gh-project:logos-co:write --scope gh:logos-co:read \
          ~/src/logos-co/flywheels.logos.co
# the checkout's repository: write (gh's project entry, implied); the rest of logos-co: read;
# every logos-co board: write
```

```toml
# profiles/work.toml
role = "dev"                                     # optional: a bundle of defaults (Migration)
scope = ["gh:logos-co:read", "gh-project:logos-co/18:write", "ssh:nuc:login", "rad"]
allow = ["notify:send"]                          # actions on anything in scope, as today
deny = ["github:push force"]

[gh]
default_level = { gh = "maintain" }              # gh entries without a level, the project entry too
```

- `KIND[:VALUE][:LEVEL]`. The kind is up to the first `:`. The text after the last `:` is the
  level when it is one of the kind's levels; otherwise it's part of the value (a path, an IPv6
  host). An unknown level on a kind with levels is a warning and the entry is dropped; a level on
  a kind without levels, the same.
- No value is the kind's project entry: `gh`, `rad`. With a level, the value is empty: `gh::read`,
  since an owner or host may be called `read`.
- `gh:OWNER` is every repository of OWNER (`gh:OWNER/*` still works and means the same).
  `gh-project:OWNER` is every board of OWNER. The owner itself (creating repositories there,
  listing them) is its own kind, `gh-owner:` ([question 2](#2-kinds-that-several-extensions-use)).
- **When several entries match a target:** an exact name beats a pattern (`gh:OWNER`,
  `gh:OWNER/foo-*`); then an entry you wrote beats an implied project entry; then the highest
  level wins. So `gh:logos-co:read` leaves the checkout at the project entry's `write`;
  `gh:logos-co:write` with `gh:logos-co/secrets:read` keeps `secrets` read-only; and presets and
  the profile add up in any order, as scope does today.
- Presets are what they were minus the role: a description, a list of scope entries (with their
  levels) and `[pod]`. No `allow`, `deny` or defaults: those are the profile's.

## Levels

Taken from today's `roles.toml`. "No target" marks the actions that come without one (see
[question 4](#4-actions-without-a-target)). Actions marked *new* aren't in any role today.
Defaults are each extension's; the user can change those marked *setting*.

### `gh:` (owner: gh; github and git-sign add to it; gh-api uses gh's classifier)

`gh:OWNER/REPO`, a repository; `gh:OWNER`, every repository of OWNER; `gh`, the project's
repositories: the one `origin` names and its forks among the project's remotes (same fork network,
asked of the GitHub API at launch), plus the forks and repositories the session creates. Implied:
every pod with gh on has it, as the project's remotes are in scope today. Default `write`
(*setting*: `[gh] default_level = { gh = "..." }`).

- **`read`**
  - gh: `pr list`, `pr view`, `pr diff`, `pr checks`, `pr status`, `issue list`, `issue view`,
    `issue status`, `run list`, `run view`, `run watch`, `workflow list`, `workflow view`,
    `repo view`, `label list`, `release list`, `release view`, `cache list`, `ruleset list`,
    `ruleset view`, `api GET /repos/{repo}`, `api GET /repos/{repo}/*`,
    `graphql query repository`, `graphql query node`, `graphql query nodes`.
  - gh, no target: `repo gitignore *`, `repo license *`, `api GET /rate_limit`,
    `graphql query rateLimit`.
  - github: `fetch`; no target: `fetch public`.
- **`triage`**
  - gh: `issue create`, `issue comment`, `issue edit`, `issue close`, `issue reopen`,
    `pr comment`, `label create`, `label edit`, `api POST /repos/{repo}/issues/*/comments`,
    `api PATCH /repos/{repo}/issues/comments/*`, `graphql mutation addComment`,
    `graphql mutation updateIssue`, `graphql mutation addLabelsToLabelable`,
    `graphql mutation removeLabelsFromLabelable`.
- **`write`**
  - gh: `pr create`, `pr edit`, `pr ready`, `api POST /repos/{repo}/pulls/*/comments`,
    `api POST /repos/{repo}/pulls/*/comments/*/replies`,
    `graphql mutation addPullRequestReviewComment`, `graphql mutation addPullRequestReviewThread`,
    `graphql mutation addPullRequestReviewThreadReply`, `graphql mutation resolveReviewThread`.
  - github: `push branch`, `push force`.
  - git-sign: `commit`, `tag` (for a repository whose push remote this is).
- **`maintain`**
  - gh: `pr merge`, `pr review`, `pr close`, `pr reopen`, `pr update-branch`, `run rerun`,
    `run cancel`, `workflow run`, `graphql mutation mergePullRequest`,
    `graphql mutation addPullRequestReview`, `graphql mutation submitPullRequestReview`.
  - github: `push default-branch`, `push tag`, `push delete`.

In no level, so behind approval or `allow`, as today: `github:push other-ref`,
`gh:pr merge --admin`, and the gh commands no role has (`repo edit`, `repo delete`, `secret`,
`variable`, `release create`, `gist`, ...). No `admin`: repository settings and deletions stay
behind approval.

### `gh-owner:` (owner: gh; *new*)

`gh-owner:OWNER`, the user or organization itself. No project entry. Default `read` (*setting*).

- **`read`**: `repo list`, `graphql query organization`, `graphql query user`,
  `graphql query repositoryOwner`.
- **`create`**: `repo create` (in OWNER), `repo fork` (into OWNER).

In no level: `repo create --public`. A `gh:OWNER` entry at `read` or above also gives
`gh-owner:OWNER` `read`: listing repositories you can read all of tells nothing more. The account's
own login is implied at the default, so with `[gh] default_level = { gh-owner = "create" }` (or
the `maintainer` bundle) a pod forks into it without asking, as `maintainer` does today.

### `gh-project:` (owner: gh)

`gh-project:OWNER/NUMBER`, a board; `gh-project:OWNER`, every board of OWNER. No project entry:
boards aren't tied to a checkout. Default `read` (*setting*).

- **`read`**: `project list`, `project view`, `project item-list`, `project field-list`,
  `graphql query node`, `graphql query nodes`.
- **`write`**: `project item-add`, `project item-edit`, `project item-archive`,
  `project item-create`, `issue edit --add-project`, `issue edit --remove-project`,
  `pr edit --add-project` (*new*), `pr edit --remove-project` (*new*); `graphql mutation`
  `addProjectV2ItemById`, `updateProjectV2ItemFieldValue`, `updateProjectV2ItemPosition`,
  `clearProjectV2ItemFieldValue`, `archiveProjectV2Item`, `addProjectV2DraftIssue`.
- **`admin`**: `project field-create`, `project mark-template`, `project copy`, `project link`;
  `graphql mutation` `createProjectV2Field`, `updateProjectV2Field`.

In no level: `project create`, `edit`, `close`, `delete`, `field-delete`, `item-delete`,
`unlink`, `unmark-template`.

### `gh-search:` (owner: gh)

No levels: searching only reads. `gh-search`, the project's repositories (as `gh`'s project entry,
not implied); `gh-search:OWNER`, searches limited to OWNER; `gh-search:OWNER/REPO`, to that
repository; `gh-search:*`, everywhere, across GitHub too, and queries with `OR`, `NOT` or
parentheses. Actions: `search issues`, `search prs`, `search code`, `search commits`,
`search repos`.

A `gh:` entry at `read` or above also lets the pod search where it reads, as today.

### `rad:` (owner: rad; git-sign adds to it)

`rad:RID`; `rad`, the project's `rad://` remotes, so you don't name the RID each time. Implied
with `[rad] autodetect = true`, as today. Default `write` (*setting*).

| Level      | Adds                                                                       |
| ---------- | -------------------------------------------------------------------------- |
| `read`     | rad: `fetch`.                                                              |
| `write`    | rad: `push branch`, `push patch`, `push force`. git-sign: `commit`, `tag`. |
| `maintain` | rad: `push default-branch`, `push tag`, `push delete`.                     |

In no level: `rad:push other-ref`.

### `ssh:` (owner: ssh)

No project entry. Default `connect` (*setting*). `connect`: `ssh:connect`. `login`: `ssh:login`.
In no level: `ssh:connect port` (a tunnel to another service), `ssh:sign other`.

### `git-local:` (owner: git-sign)

`git-local`, the project folder, implied when it's a git repository, as today. Default `sign`.
`sign`: `git-sign:commit`, `git-sign:tag`. In no level: `git-sign:as other`, `git-sign:other`.

### Without a kind

`clipboard:image`, `notify:send`, `notify:urgent`: `allow` only (no built-in role has them today
either).

## The questions

### 1. Binding actions to targets

**Rule:** an action is checked against every target of the request whose kind lists it, at any
level; each of those targets' level must include it. Targets of kinds that don't list it only have
to be in scope (any level, `none` too). An action that no target's kind lists is allowed only by
`allow`. Requests without any target follow [question 4](#4-actions-without-a-target).

So `gh project item-add 18 --owner logos-co --url https://github.com/logos-co/x/issues/5` needs
`write` on `gh-project:logos-co/18` and only scope on `gh:logos-co/x`: gh's table doesn't list
`project item-add`. `git-sign:commit` for a repository that pushes to GitHub is checked against
`gh:`, because github's and git-sign's additions put it in gh's `write`.

**Narrowing, where the classifier knows better:** `req.bind(action, targets)` checks that action
against those targets only (they're added to `req.targets` too, so they're still scope-checked).
Without a binding, the rule applies, and it errs strict: it can ask for too much, never allow too
much. Full (action, target) pairs everywhere would mean rewriting every classifier for little
gain: most requests have one action and one target.

What classifiers do differently:

- **gh** (`extensions/gh.py`):
  - GraphQL: `classify_graphql` already finds targets per top-level field; it binds each field's
    action to them. A query that reads repo B and mutates an issue in repo A then needs `triage`
    on A only.
  - `repo create` and `repo list` target `gh-owner:OWNER`, not `gh:OWNER`; `repo fork` targets
    `gh-owner:DEST` (replacing `gh-fork-into`) and binds to it, not the source.
  - `project copy` binds to its target owner (`gh-projects-of`), not the source board.
  - Searches: `search_targets` gives `gh-search-in` targets with the repository or owner only
    (no search kind), and `gh-search:*` across GitHub.
  - `--add-project` and `--remove-project` (issue and pr edit) name projects by title, which today
    aren't targets at all. The classifier looks the titles up among the repository owner's and the
    account's projects (`gh project list --format json`, cached like node ids) and binds the flag's
    action to the `gh-project:` targets; a title it can't resolve is an `unscoped` target, so it
    asks.
  - Fix while there: a selector that's a URL (`gh issue comment https://github.com/a/b/issues/3`)
    acts on that repository, so the clone's repository isn't a target then. Today both are, which
    with levels would ask for `triage` on a repository the command doesn't touch.
- **gh-api, github, rad, ssh, clipboard, notify**: no change.
- **git-sign**: no change to the classifier. At setup, `configure` turns on `commit.gpgsign` when
  `allowed(sess, "git-sign:commit", T)` for the project's own target T (its push remote, else its
  folder), not "anywhere": otherwise a pod with `gh::read` and the folder would sign by default
  and ask on every commit.

### 2. Kinds that several extensions use

The kind's owner (the extension that calls `scope_kind`) declares the levels: their names, order,
default, a line of help each, and its own actions. Other extensions add actions to a level by name:

```python
level_actions("gh", "write", ["github:push branch", "github:push force"])   # github.py
level_actions("rad", "write", ["git-sign:commit", "git-sign:tag"])          # git_sign.py
```

- They can add actions to existing levels only, never add or reorder levels.
- Additions are kept by the core and applied when the kind is declared, so load order doesn't
  matter (`git_sign` loads before `rad`). Additions to a kind no extension declares are dropped;
  to a level the kind lacks, dropped with a line in `broker.log`.
- `apod broker extensions NAME` shows them under both extensions.

So gh owns `gh:`, `gh-owner:`, `gh-project:`, `gh-search:`, and github and git-sign add theirs to
`gh:`. git-sign owns `git-local:` and adds to `gh:` and `rad:`.

**Why `gh-owner:` is its own kind:** today `gh:OWNER` is the owner and `gh:OWNER/*` its
repositories, which reads like the same thing and isn't. Now `gh:OWNER` is its repositories,
whose levels are about code and issues, while what you do to an owner (create a repository in it,
fork into it) is a different question, with its own levels. The name says what the target is;
`gh-admin` would suggest repository settings, which no level gives.

Kinds that aren't written in the scope (`entry=False`) share a written kind's table
(`levels_of="gh-project"`) and say a target's level with a `level(sess, value)` hook:

- `gh-projects-of:OWNER` (`project list`, `project copy`'s target): the level of a
  `gh-project:OWNER` entry; `read` with a single board of the owner, or `gh-owner:OWNER`.
- `gh-search-in` (no levels): in scope when a `gh-search:` entry covers the repository or owner
  (the project entry covers the project's repositories), or a `gh:` entry covers it at `read` or
  higher. A `gh:X:none` entry doesn't open searches in X.
- `gh-owner:` (written, with its own `level` hook for the rule above that `gh:OWNER` gives it
  `read`) and `ssh:` (written, with its own `match`): the highest level among the entries that
  match; for ssh, a connection (`@HOST`) takes the highest for that host.

### 3. What the names promise

Keep GitHub's names (`read`, `triage`, `write`, `maintain`), and document how apod's differ:

- apod's `write` never merges, never pushes the default branch, never pushes tags or deletes refs
  (GitHub's `write` does all of these). It's today's `dev`.
- apod's `maintain` pushes the default branch, on GitHub as on Radicle. A maintainer who doesn't
  use GitHub's web UI lands work that way, and on Radicle it is the only way (a delegate lands a
  patch by pushing the default branch). To make merges go through pull requests, protect the
  branch on GitHub: apod doesn't second-guess the forge.
- No `admin` on repositories. `gh-project:` has one (board fields and templates), named after
  GitHub's project admin role.

Users already know what the names roughly mean; new names would need learning for little. The
differences are all in the safer direction.

Any level can be a default, `maintain` too: the shipped default for `gh` is `write`, and a user
who wants every repository in scope maintained says `[gh] default_level = { gh = "maintain" }`.

### 4. Actions without a target

**Rule:** a request with no target at all is allowed when the session has an entry of a kind that
lists the action, at a level that includes it. So these need no approval in almost every pod:
the project entry is there. Classifiers keep using `unscoped` for "can't tell", so this rule only
covers requests that really touch nothing in particular.

| Action                                                                                                        | Where                                                                                 |
| ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `gh search *`                                                                                                 | Not targetless: `gh-search-in` targets, or `gh-search:*` across GitHub.               |
| `gh repo create`, `gh repo fork`                                                                              | `gh-owner:OWNER` `create`. The new repository joins `gh`'s project entry, like today. |
| `gh-projects-of` (`project list`, `copy`)                                                                     | `gh-project:` levels, through its `level` hook.                                       |
| `api GET /rate_limit`, `graphql query rateLimit`, `repo gitignore *`, `repo license *`, `github:fetch public` | `gh:read`, by the rule above.                                                         |
| `clipboard:image`, `notify:send`, `notify:urgent`                                                             | `allow`: per pod, not per target.                                                     |

### 5. Project entries and defaults

Each extension says, per kind, what the project entry covers and whether it is implied (`gh`,
`git-local`: yes; `rad`: with `[rad] autodetect`). Writing it (`--scope rad`, `rad` in a profile's
`scope`) adds it to a pod where it isn't implied, and `gh::read` sets its level.

An entry without a level, a project entry and an approved one-off (`once_window`: a push's ref
advertisement, then the push) get the session's default for their kind, which is, kind by kind:

1. `--role`'s bundle, when given;
2. the extension's setting, `[EXT] default_level` (the profile's table over `config.toml`'s, as
   for any extension table);
3. the profile's `role` bundle;
4. the extension's own default (`gh` write, `gh-owner` read, `gh-project` read, `rad` write, `ssh`
   connect, `git-local` sign).

A bundle and a setting set only the kinds they name. Presets set no defaults.

The `gh` project entry changes what joins the scope: `origin` and its forks, not every GitHub
remote of the project. `apod` passes the remotes with their names (`--remote NAME=URL`); without an
`origin`, the current branch's remote is used. A GitHub remote outside that fork network gets a
launch warning naming the entry to add.

### 6. Migration

**Built-in roles** become bundles in `roles.toml`:

```toml
[roles.dev]
description = "push branches, open PRs and patches, comment and triage issues, sign commits"
default_level = { gh = "write", rad = "write", git-local = "sign" }
```

| Role         | `default_level`                                             | `allow`                                                                               |
| ------------ | ----------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `reader`     | gh read, rad read                                           |                                                                                       |
| `dev`        | gh write, rad write, git-local sign                         |                                                                                       |
| `maintainer` | gh maintain, gh-owner create, rad maintain, git-local sign  |                                                                                       |
| `pm`         | gh triage, gh-project admin, rad read                       |                                                                                       |
| `ops`        | gh none, gh-owner none, rad none, ssh login, git-local sign | `github:fetch`, `github:fetch public`, `rad:fetch`, `git-sign:commit`, `git-sign:tag` |

`pm` is `gh-project:admin`, not `write`: it has `field-create`, `mark-template`, `copy` and
`link` today. `ops` keeps its "nothing on GitHub beyond fetching" with `none` and `allow`.

A bundle sets only the kinds it names; the others keep their own default. That is the fix for the
launch above: `dev` says nothing about boards, so `gh-project:` entries are `read`.

**Old entry forms**, rewritten by `apod migrate` and, until it has run, read as before with a
launch warning naming the new form:

| Before                        | After                                                                   |
| ----------------------------- | ----------------------------------------------------------------------- |
| `gh:OWNER` (the owner itself) | `gh-owner:OWNER`                                                        |
| `gh:OWNER/*`                  | `gh:OWNER` (both stay valid)                                            |
| `gh-project:OWNER/*`          | `gh-project:OWNER` (both stay valid)                                    |
| `gh-search:prs`, `all`, ...   | `gh-search:*`                                                           |
| a preset's `role = "X"`       | X's level written on each of the preset's entries; the `role` line goes |
| a profile without `role`      | `role = "reader"`, what no role means today                             |

`apod migrate` records that it ran in `config.toml`; from then on, `gh:OWNER` means every
repository of OWNER and a profile without `role` takes the extensions' defaults. Before, the broker
reads them the old way, so nothing widens unseen.

**Compared with today**, the bundles allow these on top:

- every role: the kinds it was silent on get their defaults: `gh-project:` read, `gh-owner:` read,
  `ssh:` connect, and, for `reader` and `pm`, `git-local:` sign (local-only repositories). These
  need an entry the user wrote, or the project folder for `git-local:`.
- `maintainer`: `github:push default-branch` and `rad:push default-branch` ([question
  3](#3-what-the-names-promise)), and `triage`'s actions below.
- `dev`, `maintainer`: `triage`'s `issue edit`, `issue close`, `issue reopen`, `label create`,
  `label edit` and the `updateIssue` and label mutations.
- `pm`: `pr comment` (it had `addComment` already, which comments on PRs too), `label edit`.
- `ops`: searches, with a `gh-search:` entry.
- A `gh-search:KIND` entry covers every kind of search.

And these less:

- GitHub remotes of the project outside `origin`'s fork network no longer join the scope (the
  launch warning says what to add).
- A preset's role no longer applies to the project's remotes, only to the preset's own entries.
  The remotes take the profile's default.
- A preset with `role = "ops"` can't carry `ops`'s `allow`: its entries are at `none`, and fetches
  ask.

**`--role X` and `role = "X"`** mean X's bundle, at the place above in the defaults' order, and
its `allow` and `deny` added to the profile's. Entries with their own level keep it. `--role`
stays as the command-line way to pick defaults (`--role reader` for a read-only look at a project
whose profile writes); no `--default-level` flag.

**Your roles in `~/.config/apod/roles.toml`** keep working, translated when they're read:

- one with a built-in's name: the built-in bundle, with its lists added to `allow` and its `deny`
  to `deny` (exactly what it adds today);
- a new one with `extends`: the bundle of the first role it extends, the rest of its actions
  added to `allow`;
- a new one without: for each kind that lists any of its actions, the highest level all of whose
  actions it has (`none` if it lacks some of the first); what's left goes to `allow`. Kinds it lists
  nothing of keep their default.

Each translation allows at least what the role does today. `apod broker roles` shows the result.
`apod migrate` rewrites `roles.toml` to the new form.

**Approvals saved "for the role"** (`grants.json` `roles`) keep applying, as `allow`, to sessions
launched with that role; `apod migrate` copies them into the `allow` of each profile with that
role, and keeps the old entries for `--role X` launches. New ones can't be saved that way
([question 7](#7-what-users-see)).

Comments in the files are kept; the old text goes to `.old/` as `apod migrate` already does.
`apod migrate --layout` (`broker/migrate_layout.py`) copies `grants.json` as it does today; the
new `profiles` key is copied with it.

### 7. What users see

- **The reason line**, in the prompt, the TUI, the log and the agent's message, names the action,
  the entry and both levels:

  ```
  gh:issue edit needs triage on gh:logos-co/ecosystem, which is read (from gh:logos-co)
  out of this session's scope: gh:other/repo
  notify:send has no level: allow = ["notify:send"] in the profile allows it
  ```

  The event keeps `missing` (actions) and gains `raise`: `[[kind, value, level]]`, the entries
  approving would add.
- **Approving:** `once`, as today. `session` adds or raises the entries in `raise` for the session:
  an entry for the target itself (`gh:logos-co/ecosystem:triage`, never the whole `logos-co`) at
  the lowest level that lets the request through; `none` for a target the request only refers to.
  Being exact, it beats the pattern it sits in. Actions with no level are added to the session's
  `allow`, as today. **`profile`** replaces `role`: the same entries and actions, saved in
  `grants.json` under `profiles.NAME` (`{"scope": [...], "allow": [...]}`) and applied to the
  profile's later launches. The broker never edits `profile.toml`. `apod broker allow ID
  --profile` (`--role` still works, with a note that it now saves for the profile); TUI key `p`
  (`r` too, for a while); `apod broker grants` lists both kinds, and `grants rm PROFILE ENTRY`
  removes one.
- **`apod broker levels [KIND]`** (new): each kind's levels, the actions each adds, which
  extension added them, the default and whether a setting changes it, and what the project entry
  covers. `apod broker scopes` shows each kind's levels and default in a column.
- **`apod broker roles`**: the bundles, each kind's level and the `allow` it adds; the saved
  role approvals while there are any.
- **`apod broker extensions NAME`**: "What each role allows" becomes "Levels" (the levels of the
  kinds it owns, with all their actions) and "Its actions in other kinds' levels" (github: `gh`
  read: fetch, fetch public; write: push branch, push force; maintain: push default-branch,
  push tag, push delete).
- **`gh auth status`** and the agent's context (`Session.describe()`, which `register` sends as
  the context's head; apod's own `context+=` lines don't mention the role and don't change):

  ```
  apod broker: acting as fryorcraken (gh).
  Scope, each entry at its level (what it allows without asking; each level includes the ones before it):
    gh (this project: fryorcraken/apod) write, gh:logos-co read, gh-project:logos-co write, rad (z2Cj…) write, git-local (/home/…/apod) sign
  The levels in use:
    gh read: pr list, pr view, …; triage: + issue create, …; write: + pr create, …, github push branch, push force, git-sign commit, tag
    gh-project read: project list, …; write: + project item-add, …
  On anything in scope (allow): notify:send
  Approved by the user for this session: gh:logos-co/ecosystem:triage.
  ```

- **Launch warnings:** "ssh:nuc in scope, but role dev allows nothing of ssh" goes (the entry has
  a level now). New ones: an unknown level, or a level on a kind without levels (the entry is
  dropped); an old entry form; a GitHub remote outside `origin`'s fork network.
- git-sign's context line says which entries sign, not "Role X doesn't sign".

## The extension API

Additive: `API_VERSION` stays 1, and extensions without levels work as before (their entries are
in scope, their actions come from `allow`, which old roles translate to).

- `scope_kind(..., levels=[(name, help, [actions])...], default=NAME, setting=True,
  actions=[...], project=fn, implied=bool | fn, levels_of=PREFIX, level=fn)`:
  - `levels` in order, with `default` required; `setting=True` lets `[EXT] default_level` change
    the default. A kind without levels lists its `actions` instead: in scope is allowed.
  - `project(reg) -> [values]`: what the project entry covers for this launch (`reg` has the
    project folder and its remotes); `implied(cfg)`: whether every pod has it (`False` without
    `project`).
  - `levels_of` shares another kind's table (for `entry=False` kinds); `level(sess, value)`
    returns a level name or `None` (out of scope), for kinds with their own `match` (without it, a
    target `match` says is in scope gets the session's default for the kind).
- The existing `bare=True` (an entry written without a prefix, an older form) keeps its meaning;
  the project entry is the prefix *without* a value.
- `level_actions(prefix, level, actions)`: add actions to another extension's level.
- `Request.bind(action, targets)`: check that action against those targets only.
- `allowed(sess, action, target=None)`: with a target, at its level; without, anywhere in scope.
- `sess.scope` keeps its shape (`{prefix: [values]}`, the project entry's values in it);
  `sess.level_of(target)` and `sess.levels` (`{prefix: {value: level}}`) are new.
  `add_scope(target, level=None)` (`None`: the default) raises an entry's level, never lowers it.
  `sess.role` is the bundle's name, or `""`.
- A provider's `targets(cfg, reg)` is replaced by `project=` for kinds that have one (gh, rad,
  git-sign); it keeps working for others.
- `evaluate` returns the same tuple; its reason text changes.

A third-party extension:

```python
from api import Provider, Request, check, level_actions, provider, rejected_msg, scope_kind

scope_kind("chat", provider="chat", help="chat:ROOM (a room on the team's chat server)",
           levels=[("read", "read the room", ["chat:read"]),
                   ("post", "post and edit your messages", ["chat:post", "chat:edit"])],
           default="read",
           project=lambda reg: [Path(reg["project"]).name],   # chat: the room named like the project
           implied=lambda cfg: cfg.get("project_room", False))
level_actions("gh", "triage", ["chat:link-issue"])   # optional: one of its actions on a GitHub repo


def handle(h, sess, method):
    req = Request("chat", f"post in {room}")
    req.actions, req.targets = ["chat:post"], [("chat", room)]   # as today
    ok, ev = check(sess, req)
```

`--scope chat:standup:post` then lets a pod post in `standup` without asking, `chat:general`
(the default, `read`) lets it read there, and `--scope chat::post` posts in the project's room.

## Worked example

Before, the profile has `role = "dev"` and the preset `logos` sets no role:

```sh
apod fryorcraken --scope 'gh:logos-co/*' --scope 'gh-project:logos-co/*' --preset logos
# gh project item-list 18 --owner logos-co
#   waits: not allowed for role dev: gh:project item-list
```

After, the same command line (before or after `apod migrate`, which only rewrites the profile's
other entries, if any):

- `gh:logos-co/*` is `gh:logos-co` with no level: `dev`'s `gh`, `write`, as today.
- `gh-project:logos-co/*` is `gh-project:logos-co` with no level, and `dev` says nothing about
  boards: `gh-project`'s default, `read`.
- `gh project item-list 18 --owner logos-co`: action `gh:project item-list`, target
  `gh-project:logos-co/18`, which is `read`. `gh-project:read` lists it: allowed, no approval.

What the job really wants, run from the checkout:

```sh
cd ~/src/logos-co/flywheels.logos.co
apod fryorcraken --scope gh:logos-co:read --scope gh-project:logos-co:write --preset logos
```

Or in `presets/logos.toml`: `scope = ["gh:logos-co:read", "gh-project:logos-co:write"]`. The
checkout's repository is the implied `gh` project entry at `dev`'s `write`, an exact name, so the
`gh:logos-co:read` pattern doesn't lower it. Then `gh project item-edit` goes through, `git push`
to `flywheels.logos.co` goes through, and a push or `gh pr create` in any other logos-co repo
asks: "gh:pr create needs write on gh:logos-co/rfp, which is read (from gh:logos-co)".

## The changes, in order

Each step keeps the tests passing and the docs that describe it up to date.

1. **Core: levels, beside roles** (`broker/core.py`, `broker/api.py`). `scope_kind`'s new
   arguments, `level_actions` (kept until the kind is declared), `:LEVEL` and the project entry in
   `parse_scope`, `Session.levels` and `level_of`, the precedence (exact, written, highest),
   `none`, kinds without levels, `Request.bind`, `evaluate`'s level path (the rule, bindings,
   targetless requests), `allowed(..., target)`. Roles still allow what they do: an action passes
   if the role or the level allows it. Saved sessions without `levels` read as defaults.
   *Tests* (with a test extension declaring a kind with levels and a project entry): parsing
   (`:LEVEL`, a value with `:`, `KIND::LEVEL`, an unknown level, a level on a kind without
   levels), the precedence, `none` is in scope but allows nothing, an action checked only against
   the kinds that list it, `bind` narrows, targetless requests, implied and written project
   entries, `level_actions` before the kind is declared and to a missing level, `HARD_DENY` and
   `deny` over levels, a saved session from before reloads.
2. **The shipped tables** (`extensions/gh.py`, `github.py`, `rad.py`, `ssh.py`, `git_sign.py`).
   The tables above; `gh-owner:`; `gh:OWNER` as every repository; `gh-search:` by place, without
   levels; the project entries (gh's fork network, through `github.repo_info`; rad's remotes;
   git-sign's folder), replacing `targets`; `level` hooks for `ssh:`, `gh-owner:`,
   `gh-projects-of`, `gh-search-in`; `gh-fork-into` goes.
   *Tests:* every action in today's `roles.toml` is in a level or in this note's "in no level" or
   `allow` lists (a test reads `roles.toml`, so nothing is dropped silently); the level tables in
   `docs/reference.md` match the declared ones, as other doc tests do; gh's project entry with an
   `origin`, a fork remote, an unrelated remote and no `origin`; the `entry=False` kinds.
3. **gh classifier** (`extensions/gh.py`). GraphQL bindings per field; `repo create`, `list` and
   `fork` to `gh-owner:`; `project copy` binding; search targets by place; `--add-project` and
   `--remove-project` titles to `gh-project:` targets; a URL selector replaces the clone's
   repository.
   *Tests* (fake gh): a GraphQL request across two repositories at different levels, item-add with
   an issue URL in a read-only repository, `--add-project` with a known and an unknown title, fork
   into the login and into an owner, searches in a repository, an owner and across GitHub.
4. **Roles to bundles** (`roles.toml`, `broker/core.py`). The bundles; translation of your roles
   (built-in name, `extends`, plain); role approvals as `allow`; `register` sets the defaults in
   the order of question 5; the role-action path in `evaluate` goes.
   *Tests:* each built-in role's bundle; for each built-in role, a set of requests decided as
   before, except the changes listed in Migration, which are asserted as such; user roles of each
   form; a saved role approval still applies; `[gh] default_level` over `role`, `--role` over it.
5. **Profiles, presets and the launch** (`broker/profiles.py`, `apod`, `apod-broker register`).
   `:LEVEL` checked in `scope` lists; presets without `role` (read the old way, with a warning,
   until migrated); `apod` passes remotes as `NAME=URL`; `apod resume` records the launch as
   today. `apod new` asks for a bundle, or none, and offers `:LEVEL` on the entries it adds.
   *Tests* (`ProfileLoaderTest`, `test_apod.py`): a preset's old `role`, levels in a preset's
   scope, the launch's register arguments.
6. **Approvals** (`broker/core.py` `decide`, `admin_call`, `broker/tui.py`). `raise` in events;
   session approvals add exact entries; profile approvals in `grants.json`; `allow ID --profile`
   (`--role` mapped); `grants` and `grants rm`; TUI keys and view 3.
   *Tests:* approve for the session, then the retry passes and the entry is the target's, not the
   pattern's; approve for the profile, then a new launch has it; `--role` still accepted;
   `grants rm`.
7. **What users see** (`broker/core.py`: `describe`, `roles_text`, `roles_plain`, `extension_info`,
   a new `levels_text`; `register`'s warnings; git-sign's context; `apod`'s usage and completion
   `_apod` for `apod broker levels`).
   *Tests:* the reason line, `gh auth status` text, `apod broker levels`, `roles`, `extensions gh`
   and `extensions github`, the new warnings.
8. **`apod migrate`** (`broker/profiles.py`, `apod`). The pass that rewrites the old entry forms,
   presets' roles, role-less profiles, `roles.toml` and role approvals, and records that it ran;
   the broker's reading of old forms keyed on that record; `--layout` copies the `profiles`
   approvals.
   *Tests:* each old form in a profile, a preset and on the command line, before and after the
   record; each built-in role in a preset; a user `roles.toml` of each form; role approvals;
   comments kept; running it twice changes nothing; `migrate --layout` with `grants.json` holding
   both kinds.
9. **Docs.** `docs/guides.md` "Roles and scope" becomes "Scope and levels" (the tables, project
   entries, choosing levels, the settings, the bundles); `docs/reference.md` (`roles.toml`, "Scope
   kinds" with levels and project entries, presets without `role`); `EXTENSIONS.md` (the API above,
   the example); `SECURITY.md` (the checks are per target; the precedence); the `roles.toml` header
   comment.
