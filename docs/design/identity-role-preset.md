# Design: identity, role, pod, preset

Status: approved by the user, 2026-12-21; written against master at ca33af7. No identity-level
ceiling, no migration (before the first release).

## Why

The rule written in `broker/profiles.py`, the README, `docs/reference.md#presets` and `SECURITY.md`
is "a profile is *who* acts, a preset is *what the pod runs with*". The code doesn't follow it:

- A preset's `scope` carries authority at any level, so a preset already says what the agent may
  do as you.
- A profile already holds pod shape (`[pod] image`, `ro`, `rw`, `network`).
- A profile's `role`, `allow` and `deny` are a role written ad hoc: they are there because
  `profile.toml` grew out of the per-profile `broker.toml`, not by design.
- A preset can't pick a role, so "project rights, no dev" needs a whole new profile.
- Extension tables have no stated home, so `[display]` and `[nix]` can only go in `profile.toml`
  or `config.toml`.

## The model

Three things have names, each its own file. A preset combines them. Nothing else.

| What         | Is                                                                                                  | Named files                                  |
| ------------ | --------------------------------------------------------------------------------------------------- | -------------------------------------------- |
| **Identity** | Who acts: `[git]`, `[gh] user`, the keys (`[git-sign]`, `[ssh]`, `[rad]`, `[ssh-agent]`), `[token]`, key lifetimes (`[ssh-agent] ttl`), the home (agent login, history), `connectors` and `env_from` (logins). `work`: the GitHub account and the key to the work machine | `identities/NAME.toml` |
| **Role**     | A named set of general rules: `default_level` (per kind), `allow`, `deny`. `dev`, `project`, `ops`  | `roles.toml` (`[roles.NAME]`), as now        |
| **Pod**      | The podman side: image, network, mounts, volumes, environment, and the pod-shaping extensions (`[display]`, `[nix]`). `work`: the work folders and the image with its tooling; `personal`: the personal ones | `pods/NAME.toml` |
| **Preset**   | A predefined combination of command-line arguments: any of the above by name, and specifics on top. Not a fourth kind of setting | `presets/NAME.toml` |

(`pod` here means these settings; the running container is still "the pod".)

`config.toml` holds the user's defaults and the machine's facilities: `[clipboard]`, `[notify]`,
`[keys]`, `[rad] home`, and any launch argument as a default (`identity = "work"`, `role = ...`,
`pod = ...`). `clipboard` and `notify` act on the desktop, so they are the machine's, not an
identity's or a pod's.

### A preset

```toml
# ~/.config/apod/presets/logos-dev.toml
description = "Dev on logos-blockchain, with its library checkouts"
identity = "work"                   # a name: identities/work.toml
role     = "dev"                    # a name: roles.toml
pod      = "basecamp"               # a name: pods/basecamp.toml
scope    = ["gh:logos-co/logos-storage:read", "gh:logos-co/ecosystem:triage"]
allow    = ["nix:store"]            # a rule on top of the role
deny     = ["github:push force"]
```

Every key is optional and any mix is valid. A preset can also set the specifics a name would
carry: its own `allow`, `deny`, `default_level`, and pod keys (`image`, `ro`, `rw`, ...), written
in the preset itself.

**The rule that keeps it a preset: a key can be in a preset only if the command line can give it,
and the command line gives every key a preset has.** `apod -p logos-dev` is `apod` with that
file's arguments in front of the ones typed.

| In a preset                       | On the command line                         |
| --------------------------------- | ------------------------------------------- |
| `identity = "work"`               | `--as work`                                 |
| `role = "dev"`                    | `--role dev`                                |
| `pod = "basecamp"`                | `--pod basecamp`                            |
| `scope = [...]`                   | `--scope ENTRY` (repeatable)                |
| `allow = [...]`, `deny = [...]`   | `--allow ACTION`, `--deny ACTION`           |
| `default_level = { gh = "write" }`| `--level gh=write`                          |
| `image`, `network`, `ro`, `rw`, `volumes`, `env`, `env_from` | `-i`, `--network`, `--ro`, `--rw`, `--volume`, `--env` |
| `[display]`, `[nix]` (in a pod or a preset) | `--enable display`, `--enable nix`, `--set display.size=1280x800` |

`--enable` and `--set` take `display` and `nix`, the extensions that shape a pod; the others
(`gh`, `git-sign`, `ssh`, `rad`, `gh-api`) are an identity's keys and `clipboard`, `notify` the
machine's: `--enable gh` is an error saying where it goes.

## Defaults

Every setting has one source order, strongest first:

1. the command line;
2. the presets (`-p`; several merge, and two that set the same thing differently collide);
3. `config.toml`;
4. the system's default, where there is one.

Within a source, a specific adds to a name: `allow` written next to `role = "dev"` adds to the
role's, and a `deny` of an action beats an `allow` of it (as `deny` does now). Lists (`scope`,
`allow`, `deny`, mounts, variables) add up across sources; single values (`--as`, `--role`,
`--pod`, `-i`) replace. Two presets that set the same thing differently collide, but for the image
(master: the last preset listed wins, with a warning), and that stays.

| Setting    | System default                                                        |
| ---------- | --------------------------------------------------------------------- |
| `identity` | none: a launch with none is refused, saying where one goes (`--as`, a preset, `identity =` in `config.toml`) |
| `role`     | `reader`. Was: no role, so entries without a level got their kind's own default (`gh`: `write`) |
| `pod`      | the built-in one: image `apod`, no extra mounts, display and nix off  |
| `scope`    | the project's entries (the path's `origin`), as now                   |

So `apod [path]` is complete once `config.toml` names an identity. There is no `apod run` and no
`default` preset: `config.toml` is the default. The first word of `apod` is a command or a path,
never an identity.

### Where a level comes from

For an entry of a kind, strongest first: the entry's own level (`gh:acme/widget:read`);
`default_level` written as a specific (`--level`, a preset's, `config.toml`'s `[gh] default_level`,
by the order above); the role's `default_level`; the kind's own default (a kind the role doesn't
name). A specific is more particular than a role wherever each is written; this drops the quirk
that `--role` beat `[gh] default_level` while a configured role lost to it.

### Resume is best effort

`apod resume` relaunches with the arguments the session was launched with. Those name things
(an identity, presets, a pod, a role) that may be gone by now. A name that no longer exists is not
a reason to refuse: resume warns (`apod: identity work no longer exists: using the defaults`) and
carries on as if it hadn't been given, so the defaults above apply: `config.toml`'s identity, the
`reader` role, the built-in pod.

- The one thing a launch can't do without is an identity. If the recorded one is gone and there is
  no default (`identity =` in `config.toml`), resume says so and asks for `--as`, as a plain
  launch with no identity does: it doesn't guess.
- A recorded preset that is gone is dropped, with a warning. So are a recorded pod and role.
  Other recorded arguments (`--scope`, `--ro`, `-i`...) still apply: they name no file.
- Arguments given to `apod resume` come after the recorded ones and win, as now. `--as` replaces a
  recorded identity, which is also the way out of the case above.
- A preset that exists but no longer loads (a syntax error, a key it can't hold) is still an
  error: it's there, and silently ignoring it would launch with other settings than the user wrote.

## Role and scope

They answer different questions:

- **Scope** is *where*: targets (`gh:acme/widget`, `ssh:devbox`, `rad:RID`), each with an optional
  level.
- **Role** is *how much*: the level a target gets when its entry has none (per kind), and actions
  with no target (`nix:store`, `notify:send`) or never allowed (`deny`).

A level is the one place they touch. An entry's own level is the exception to the role's: the
role says "`gh` at `write`", the entry `gh:logos-co/ecosystem:triage` says "except this one".
A role is reusable across projects; a scope is the project.

## The broker

The broker reads the identity's file and `config.toml`, and gets a preset's scope as `--scope-in`.
The launch now carries more, so apod resolves identity, role, pod, presets and the command line
into one result and passes the broker the parts it acts on (the identity's file, the role, the
scope with each entry's file, `allow`, `deny`, `default_level`, the `display` and `nix` tables) in
one JSON argument, `--launch FILE-OR-JSON`, in place of `--scope-in`. The broker merges it where
it merges an identity's `tables` today (`load_config`): `config.toml`, then the launch's.

## Changes

- Rename `profile` to `identity` (a mechanical commit, first): `apod identities`,
  `identities/NAME.toml`, `--identity` in the broker's wire, `apod-broker identity`.
- `broker/profiles.py`: an identity file holds only identity keys, plus `broker`; `[pod]` moves to
  `pods/NAME.toml` (new `load_pod`), and a preset holds the keys above. Errors say where each key
  goes: `not_in_preset`, and the matching ones for an identity and a pod.
- `broker/core.py`: `register` takes `--launch`; `session_defaults` follows "Where a level comes
  from"; the system role is `reader`.
- `apod`: `--as`, `--pod`, `--allow`, `--deny`, `--level`, `--network`, `--volume`, `--env`,
  `--enable`, `--set`; the first word is no longer an identity; `apod new` asks for an identity
  and writes `identity =` in `config.toml` for the first.
- Tests and docs: `README.md` (Term table), `docs/reference.md`, `docs/guides.md`, `SECURITY.md`
  (a preset's authority stated, not implied), `CONTRIBUTING.md`, the Basecamp design notes.
- The mount guard (master: a read-only mount of the config folder is fine but for its profiles and
  presets, whose `[pod.env]` may hold secrets) says `identities/`, `pods/` and `presets/` instead.
  `apod resume -p` (master: replaces the recorded presets) also records `--as`, `--pod` and the
  other new arguments, replaced the same way.
- No migration: files with the old keys fail to load with a message saying where each goes.

## Open

- `broker = false` (a GitHub token, no broker) stays an identity's key: it is how the identity
  authenticates. A role, scope or `--allow` still turns the broker on for the launch.
- "Approve for the identity" grants (`grants.json`) stay keyed by identity: a record of what you
  approved, not configuration.
- Roles stay in `roles.toml` (the built-ins in the checkout, yours merged in) rather than a folder.
- A named scope (`scopes/NAME.toml`) is left out: a scope is the project's part of a preset. It
  can be added if two presets repeat one.
