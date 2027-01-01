# apod reference

Every command, file, setting and variable. For how to set things up, see the
[guides](guides.md); for writing broker extensions, [EXTENSIONS.md](../EXTENSIONS.md).

- [Commands](#commands)
- [identity.toml](#identitytoml)
- [Presets](#presets)
- [roles.toml](#rolestoml)
- [Scope kinds](#scope-kinds)
- [How requests are classified](#how-requests-are-classified)
- [Environment variables](#environment-variables)
- [Where apod keeps its files](#where-apod-keeps-its-files)

## Commands

```
apod <identity> [options] [dir] [-- agent args]           run an agent in a pod, in dir (default: the current folder)
apod new [identity]                                       create an identity, step by step (writes identities/NAME.toml)
apod resume [--list|--latest|--claude] [options] [dir]   resume a stopped Claude or opencode session started in dir, options added to its own
apod resume --done [dir]                                 mark sessions started in dir done: resume doesn't offer them again
apod history                                             folders and identities launched, most recent first
apod ps                                                  running pods: identity, session, status, folder
apod vnc [--port [N]] [folder | session]                 a VNC viewer on a pod's display (the display extension): this folder's pod, or the only one, else it asks which; --port, or no viewer: a bridge on 127.0.0.1 and its vnc:// URL
apod identities                                            identities: broker role, GitHub token, Google login
apod presets                                             presets: what each sets, and its description
apod images [list] [--system|--user] [IMAGE]              the images: `apod`, and images/Containerfile.NAME of the config folder
apod images rebuild [--dry-run] [--system|--user] [IMAGE] [-- ARGS]   podman build them, each after the ones it's built on, listing them first (ARGS to podman build)
apod token <identity> [--rm]                              set, replace or remove an identity's GitHub token
apod google-auth <identity>                               sign an identity in to Google for google-docs-mcp
apod selinux [install|remove|status]                     SELinux labelling for broker and ssh-agent pods
apod broker ...                                          the broker (apod gh ... is the same)
```

Options for `apod <identity>`:

| Option                             |                                                                                                                                                                                                                                                                                         |
| ---------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `-a claude\|opencode\|bash`        | The agent (default `claude`); `bash` is a shell in the pod.                                                                                                                                                                                                                             |
| `-n`, `--name NAME`                | A session name: `claude --name` (shown in its picker and terminal title). For opencode, whose command line can't name a session, the pod creates one with this title, then opens it (not with `--session` or `--continue` in the agent's arguments). Ignored, with a warning, for bash. |
| `-p`, `--preset NAME`              | A [preset](#presets) for this run: its pod settings over the identity's `[pod]`, its scope as `--scope`. Comma-separated, repeatable, merged (two that set the same thing differently are an error).                                                                                    |
| `-i`, `--image IMAGE`              | The image, over the presets', the identity's `[pod] image` and `APOD_IMAGE` (default `apod`).                                                                                                                                                                                           |
| `-c`, `--connectors LIST`          | claude.ai connector groups for this run, comma-separated, repeatable; `none` turns off the groups before it. Replaces the identity's `[pod] connectors`. Claude only: ignored, with a warning, for opencode and bash.                                                                   |
| `--ro PATH` (`-m`), `--rw PATH`    | Mount a file or folder for this run, read-only or read-write. Refused when it would expose apod's own files (see [Where apod keeps its files](#where-apod-keeps-its-files)).                                                                                                            |
| `--role ROLE`                      | The broker [role](#rolestoml) for this run: its default levels, over `[NAME] default_level` and the identity's `role`.                                                                                                                                                                  |
| `--scope KIND[:VALUE][:LEVEL]`     | Add an entry to the broker scope for this run ([kinds](#scope-kinds)); repeatable.                                                                                                                                                                                                      |
| `--elevate ssh:[USER@]HOST[=TIME]` | Let this run ask for a [privileged host](guides.md#privileged-hosts-root-for-one-command-or-for-a-while) of `[elevate] targets`; with `=TIME` (`30m`), approve one window on it in advance, from its first login. Repeatable.                                                           |
| `--gh-user ACCOUNT`                | The host `gh` account the broker acts as for this run, over `[gh] user`.                                                                                                                                                                                                                |
| `--no-broker`                      | No broker for this run, even for an identity that uses it.                                                                                                                                                                                                                              |
| `-- ARGS`                          | Anything after `--` goes to the agent (`-- --continue`).                                                                                                                                                                                                                                |

`--role`, `--scope`, `--elevate` and `--gh-user`, and a preset with a scope, use the broker even for an identity with `broker = false`.

`apod resume` takes all of these but `-a` and `-n`, after the ones the session was launched with: `--scope`, `--elevate` (recorded without its time), `--ro`/`--rw`,
`-p` and `-c` add to the session's (`-c` to its identity's connectors too), `--role`, `-i` and `--gh-user` replace them,
and `--no-broker` and the broker options drop each other ([guide](guides.md#history-resume-and-herdr)).

`apod broker` subcommands:

| Command                            |                                                                                                                                                                                                                                                                                                                                   |
| ---------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `apod broker` (`ui`)               | The approval TUI ([guide](guides.md#approving-requests)).                                                                                                                                                                                                                                                                         |
| `log [-f] [-n N]`                  | Recent requests with their decisions, and, for one that went ahead and then failed, how (`BLOCKED by GitHub: CAUSE · fix: COMMAND`); `-f` follows.                                                                                                                                                                                |
| `pending`                          | Requests waiting for approval, and those under "Needs you".                                                                                                                                                                                                                                                                       |
| `allow ID [--session\|--identity]` | Approve a request: once, for the session, or for its identity (saved, for the identity's later launches): each target's own entry, at the level the request needed, and the actions no level holds. Once it's no longer waiting (refused or timed out), only `--session` or `--identity`, so that the agent's retry goes through. |
| `allow ID --for TIME`              | Approve a request about a [privileged host](guides.md#privileged-hosts-root-for-one-command-or-for-a-while) for a limited time (`20m`). `allow ID` alone approves its one command; `--session` and `--identity` are refused.                                                                                                      |
| `windows`                          | The privileged hosts approved for a limited time now, with the time left, and those approved at launch that haven't started.                                                                                                                                                                                                      |
| `revoke ID`                        | End one of those (its ID in `windows`) and close its connections.                                                                                                                                                                                                                                                                 |
| `deny ID`                          | Refuse a waiting request.                                                                                                                                                                                                                                                                                                         |
| `dismiss ID`                       | Take a request off "Needs you" (one GitHub refused for a reason only you can fix; [guide](guides.md#when-github-refuses-what-the-broker-allowed)).                                                                                                                                                                                |
| `sessions`                         | Running sessions: identity, role, scope with each entry's level, approvals.                                                                                                                                                                                                                                                       |
| `roles [NAME]`                     | Each role's default levels, its `allow` and its `deny`. With NAME, also what its levels allow, kind by kind. `--plain`: one line per role, tab-separated (name, description, the actions its levels and `allow` allow), for scripts.                                                                                              |
| `grants [rm IDENTITY ENTRY]`       | Approvals saved for identities: scope entries with their levels, and `allow` actions; `rm` removes one.                                                                                                                                                                                                                           |
| `scopes [KIND]`                    | The scope kinds the loaded extensions provide, with their levels and defaults, and which file each extension loaded from. With KIND, what each of its levels allows.                                                                                                                                                              |
| `extensions [NAME]`                | The loaded extensions, with a line each; with NAME, its guide, its kinds' levels, its actions in other kinds' levels, what's never allowed, its scope kinds.                                                                                                                                                                      |
| `keys`                             | The keys identities and running pods use; loads the missing ones into the broker's agent.                                                                                                                                                                                                                                         |
| `restart`, `stop`                  | Restart or stop the broker. Running pods' sessions come back on restart; reload keys with `keys`.                                                                                                                                                                                                                                 |

## identity.toml

An identity is one file, `identities/NAME.toml` in apod's [config folder](#where-apod-keeps-its-files). An identity's name is letters, digits, `.`, `_` and `-`,
not an apod command, and doesn't end in `.google-credentials`. Put the top-level keys first: a key written
after a `[table]` line belongs to that table (`scope` after `[gh]` would be `gh.scope`), so apod
refuses a `role`, `scope`, `allow`, `deny` or `broker` inside a table. Unknown keys in `[pod]`,
`[git]`, `[token]` and `[ssh-agent]` are errors too, and so are wrong types. `apod-broker identity
--identity NAME` prints what apod reads from an identity, as JSON, whichever format it is in.

```toml
broker = true                  # false: no broker, a GitHub token instead; default true
role   = "reader"
scope  = ["gh:fryorcraken/apod:write", "gh-search:*"]
allow  = ["clipboard:image"]
deny   = []

[pod]
image = "apod"
network = "host"               # optional
ro = ["~/.local/share/apod/worklog", "~/.local/state/apod/history.jsonl"]
rw = ["~/reports/drafts"]
volumes = { "apod-myproj-nix" = "/nix" }
connectors = ["gdoc"]
env_from = ["OPENAI_API_KEY"]  # passed from your environment by name; the file holds no value
[pod.env]
SOME_VAR = "value"

[git]                          # the git identity the pod's commits have
name = "Agent"
email = "agent@example.com"

[gh]                           # an extension's table
user = "fryorcraken"
default_level = { gh-project = "write" }
```

| Key                          |                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ---------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `broker`                     | `false`: no broker for this identity's pods; they use a GitHub token (`[token]`) and can't use the broker's extensions. Default `true`. `--no-broker` does that for one run; `--role`, `--scope` or `--gh-user` turn the broker on for one run.                                                                                                                                                                                                                        |
| `role`                       | A [role](#rolestoml): the default levels of the scope's entries written without one, under `[NAME] default_level` (`--role` over both). Optional: without one, each kind's own default.                                                                                                                                                                                                                                                                                |
| `allow`                      | Actions on anything in scope for this identity's pods, whatever the levels, as `PROVIDER:ACTION` patterns: for those no level holds, `["notify:send", "clipboard:image"]`.                                                                                                                                                                                                                                                                                             |
| `deny`                       | Actions this identity's pods never get, whatever the levels allow: `["github:push force"]`.                                                                                                                                                                                                                                                                                                                                                                            |
| `scope`                      | Scope entries, `KIND[:VALUE][:LEVEL]` ([kinds](#scope-kinds)): `["gh:ORG:read", "ssh:devbox"]`, added to the project entries and `--scope`.                                                                                                                                                                                                                                                                                                                            |
| `[pod] image`                | The image (`-i` overrides; else [your default](#your-settings-configtoml), `[pod] image` in `config.toml`, else `apod`).                                                                                                                                                                                                                                                                                                                                               |
| `[pod] network`              | `host` to share the host's network (Tailscale and DNS included, but also the host's localhost services); otherwise podman's default.                                                                                                                                                                                                                                                                                                                                   |
| `[pod] ro`, `[pod] rw`       | Extra mounts: files or folders, read-only or read-write, at the same path in the pod (`~` is your home). `--ro` and `--rw` override these for the same path. Paths that don't exist are skipped with a warning. Mounts that would expose apod's own files are refused (see [Where apod keeps its files](#where-apod-keeps-its-files)).                                                                                                                                 |
| `[pod] volumes`              | Named podman volumes, `NAME = "/path in the pod"`, e.g. a persistent `/nix` store. Podman fills an empty volume from the image's content at that path.                                                                                                                                                                                                                                                                                                                 |
| `[pod] connectors`           | Default claude.ai connector groups (`-c` replaces them).                                                                                                                                                                                                                                                                                                                                                                                                               |
| `[pod.env]`                  | Environment variables for the pod, `NAME = "value"` (strings). Passed to podman as `-e` options, so the value is exactly what you wrote. Not the git identity: that's `[git]`.                                                                                                                                                                                                                                                                                         |
| `[pod] env_from`             | Names of variables of your environment to pass to the pod, `["API_KEY"]`: apod passes `-e API_KEY`, without a value, and podman reads the value from its own environment, so it's neither in the file (which can go in a dotfiles repository) nor in podman's command line. One that isn't set when you launch is left out, with a warning. Not a name that's in `[pod.env]` too, nor the git identity's. Once passed, the value is in the pod: the agent can read it. |
| `[git] name`, `[git] email`  | The git identity, e.g. for a bot; else your host's global git config (`user.name`, `user.email`). `committer_name` and `committer_email` default to them. apod sets `user.name` and `user.email` in the pod to match, over any `.gitconfig` there; a project's `.git/config` doesn't count, since pods can edit it.                                                                                                                                                    |
| `[token] identity`           | Without the broker: use another identity's GitHub token (the podman secret `gh-<that identity>`, `apod token`). Default: the identity's own.                                                                                                                                                                                                                                                                                                                           |
| `[ssh-agent] key`            | Path to a passphrase-protected private key, served to the pod from a per-run ssh-agent; the pod gets the agent's socket, never the key. Ignored when the broker's ssh extension is on for the pod (`[ssh]` and hosts in scope), which replaces it.                                                                                                                                                                                                                     |
| `[ssh-agent] confirm`        | `true`: confirm every use of that key on the host.                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `[gh] user`                  | The host `gh` account the broker acts as. Required for `gh` and GitHub remotes.                                                                                                                                                                                                                                                                                                                                                                                        |
| `[gh] public`                | `false`: leave `gh:@public` out of the identity's pods' scope, so a public repository outside the scope waits like a private one ([guide](guides.md#public-repositories)). Default `true`; `--scope gh:@public` (or a preset's) puts it back for a launch.                                                                                                                                                                                                             |
| `[git-sign] key`             | The private key pods sign commits and tags with (its `.pub` next to it).                                                                                                                                                                                                                                                                                                                                                                                               |
| `[git-sign] confirm`         | `true`: confirm each signature on the host (needs openssh-askpass).                                                                                                                                                                                                                                                                                                                                                                                                    |
| `[git-sign] auto`            | `false`: don't turn on `commit.gpgsign`/`tag.gpgsign` in the project's own repository, nor in those mounted read-write, even when their level signs (`git commit -S` still signs).                                                                                                                                                                                                                                                                                     |
| `[keys] ttl`                 | How long a key stays unlocked in the broker's agent and in per-run agents: seconds, or `30m`, `4h` (default), `1d`, `1h30m` (from 1 second to 2147483647). Read from `~/.config/apod/config.toml` only, not from an identity. A key type's `ttl` (below) and `APOD_SSH_TTL` override it.                                                                                                                                                                               |
| `[TYPE] ttl`                 | How long keys of one type stay unlocked: `ttl` in `[ssh]`, `[git-sign]`, `[rad]` or `[ssh-agent]`, as `[keys] ttl` takes. In `config.toml`, for every identity's keys of that type; in an identity's `identity.toml`, for its own, over `config.toml`'s. A key used by several gets the shortest. `APOD_SSH_TTL` overrides it.                                                                                                                                         |
| `[ssh] key`, `[ssh] keys`    | The private key (or keys) pods log in with. The ssh extension is on only for a pod with hosts in scope (`scope = ["ssh:NAME"]` or `--scope ssh:NAME`).                                                                                                                                                                                                                                                                                                                 |
| `[ssh] confirm`              | `true`: confirm each login on the host.                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `[elevate] targets`          | [Privileged hosts](guides.md#privileged-hosts-root-for-one-command-or-for-a-while), approved for one command or a limited time only: `["ssh:root@q", "ssh:fatso"]` (`HOST` alone: every user on it). `~/.config/apod/config.toml` only, not an identity.                                                                                                                                                                                                               |
| `[elevate] default`, `max`   | How long a window is when nobody says (`30m`), and at most (`4h`; no more than `24h`): `45s`, `30m`, `1h30m`. `config.toml` only.                                                                                                                                                                                                                                                                                                                                      |
| `[ssh] proxy`                | `false`: the pod connects to hosts itself instead of through the broker (default `true`).                                                                                                                                                                                                                                                                                                                                                                              |
| `[NAME] enabled`             | `false`: the extension NAME is off for the identity's pods, as if it weren't installed (`[rad] enabled = false`).                                                                                                                                                                                                                                                                                                                                                      |
| `[NAME] default_level`       | `{ KIND = "LEVEL" }`: the default level of the extension's kinds, for entries written without one and project entries ([guide](guides.md#defaults)): `[gh] default_level = { gh = "maintain", gh-project = "write" }`. Over the identity's `role`, under `--role`; in `config.toml`, for every identity.                                                                                                                                                               |
| `[rad] autodetect`           | `true`: Radicle is on, and the `rad` project entry (the project's `rad://` remotes) is in every pod's scope. Off by default.                                                                                                                                                                                                                                                                                                                                           |
| `[rad] enabled`              | `true`: Radicle is on, for the `rad:RID` entries in the scope only (and `rad`, the project's remotes, when written there). `false` wins over `autodetect`.                                                                                                                                                                                                                                                                                                             |
| `[rad] home`                 | `RAD_HOME` of the identity pushes land as (default `$RAD_HOME` or `~/.radicle`).                                                                                                                                                                                                                                                                                                                                                                                       |
| `[rad] key`                  | The Radicle signing key (default `home/keys/radicle`).                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `[rad] confirm`              | `true`: confirm each use of the Radicle key.                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `[rad] nid`, `[rad] storage` | The node id and storage folder, when `rad` can't tell (default: `rad self --nid`, `home/storage`).                                                                                                                                                                                                                                                                                                                                                                     |
| `[gh-api] enabled`           | `true`: `https://api.github.com` from the pod goes through the broker, checked and with the account's token ([guide](guides.md#github-api-from-the-pod)). Needs `[gh] user` and `openssl` on the host.                                                                                                                                                                                                                                                                 |
| `[clipboard] enabled`        | `true`: Ctrl+V in the pod pastes images from the host's clipboard, never its text ([guide](guides.md#pasting-images)). Needs `wl-clipboard` or `xclip` on the host.                                                                                                                                                                                                                                                                                                    |
| `[nix] enabled`              | `true`: the pod's `nix` is the host's, with its store read-only and its daemon through the broker, as an untrusted Nix user ([guide](guides.md#nix)). Each connection needs `nix:store` in the identity's `allow`. Needs a multi-user Nix on the host ([setting up the host](guides.md#setting-up-the-host-for-nix)); without one, use a Nix in the image.                                                                                                             |
| `[display] enabled`          | `true`: a Wayland display of the pod's own (headless sway, wayvnc), which you watch and use with `apod vnc` ([guide](guides.md#a-display)). Needs sway and wayvnc in the image.                                                                                                                                                                                                                                                                                        |
| `[display] size`             | The display's size, `WIDTHxHEIGHT` (default `1600x1000`).                                                                                                                                                                                                                                                                                                                                                                                                              |
| `[notify] enabled`           | `true`: pods may send desktop notifications (`apod-notify`).                                                                                                                                                                                                                                                                                                                                                                                                           |
| `[notify] command`           | A command to run for `apod-notify`, called with TITLE TEXT. By default (neither this nor `urgent` set), the broker sends the notification itself, over D-Bus with PyGObject, else with `notify-send -a apod` ([guide](guides.md#notifications)).                                                                                                                                                                                                                       |
| `[notify] urgent`            | Arguments added to the command for `apod-notify --urgent` (default `["-u", "critical"]`). Set without `command`, the command is `notify-send -a apod`.                                                                                                                                                                                                                                                                                                                 |

Extensions read their own `[NAME]` table. The names `pod`, `git`, `token` and `ssh-agent` are the identity's
own, `keys` is `config.toml`'s only (the key lifetime), and `config.toml` in apod's config folder holds the extension tables shared by every identity (key by key within
each table; an identity's own value wins; it has no `role`, `scope`, `allow`, `deny` or `broker`).

### Your settings: `config.toml`

`~/.config/apod/config.toml` also holds settings of yours that are the same for every identity, in
tables of their own. Each is taken from the first that says: the command line's option, if there
is one; its [environment variable](#environment-variables); `config.toml`; the default.

| Key                    |                                                                                                                                                                                                                                                                                        |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `[broker] ask_timeout` | How long a request waits for your approval ([guide](guides.md#approving-requests)): seconds, or a time as `[keys] ttl` takes (`"5m"`); `0` rejects at once. Default `90`. Read when the broker starts: `apod broker restart` applies a change. `APOD_BROKER_ASK_TIMEOUT` overrides it. |
| `[broker] tui_notify`  | How the TUI notifies you: `"osc9"`, `"osc99"`, `"osc777"`, `"bell"` or `"none"`; else guessed from the terminal ([guide](guides.md#approving-requests)). While a TUI with an `osc` one is open, the broker leaves out its own notification. `APOD_BROKER_NOTIFY` overrides it.         |
| `[terminal] herdr`     | `false`: don't show a herdr pane or Herdr app terminal as blocked while a request waits for approval, nor label the app's terminal for [OpenHerdr's chat](guides.md#history-resume-and-herdr). Default `true`. `APOD_HERDR` overrides it (`0`: off, anything else: on).                |
| `[terminal] osc7577`   | `false`: don't report how to resume a Claude session to the terminal (OSC 7577, [resume after a terminal restart](guides.md#history-resume-and-herdr)). Default `true`. `APOD_OSC7577` overrides it, as `APOD_HERDR`.                                                                  |
| `[terminal] pane_env`  | The variables that identify the terminal tab, for `apod resume`: the first one set is the tab's id. Default `["HERDR_PANE_ID", "HC_SCOPE"]`; `[]`: none, resume always asks. `APOD_PANE_ENV` overrides it (names with spaces between).                                                 |
| `[vnc] viewer`         | The viewer `apod vnc` runs, with the socket's path: a program's name or path. Default `vncviewer`. `APOD_VNC_VIEWER` overrides it.                                                                                                                                                     |
| `[vnc] port`           | The port of `apod vnc`'s bridge, from 1024 to 65535. Default `5901`; the next free one when it's taken, unless `--port N` names it. `APOD_VNC_PORT` overrides it, `--port N` both.                                                                                                     |
| `[gdocs] mcp`          | The google-docs-mcp checkout, for `-c google-docs-mcp` and `apod google-auth`. Default `~/src/fryorcraken/google-docs-mcp`. `APOD_GDOCS_MCP` overrides it.                                                                                                                             |
| `[gdocs] scopes`       | Its Google scopes. Default `["docs", "sheets", "slides", "drive"]`. `APOD_GDOCS_SCOPES` overrides it (`docs,sheets`).                                                                                                                                                                  |
| `[pod] image`          | Your default image, for a launch without `-i` where neither a preset nor the identity has one. Default `apod`. `APOD_IMAGE` overrides it. `[pod]` takes nothing else here: mounts, variables and the rest are an identity's or a preset's.                                             |

How long keys stay unlocked is here too: `[keys] ttl`, and `ttl` in a key type's table (above).

An identity's `NAME.toml` can't set these (but its own `[pod] image`): a table of theirs there is ignored,
with a warning. Nor can an extension have the name of one (`broker`, `terminal`, `vnc`, `gdocs`).

A value a setting can't have is said with its file and key (or its variable). A command that needs the
setting stops there: a launch for `[pod] image` or, with google-docs-mcp, `[gdocs]`; `apod vnc` for
`[vnc]`. For the others it's a warning, and the default is used (the bell for `tui_notify`): a broker with
a bad `ask_timeout` starts, and each launch warns until it's fixed.

Next to `NAME.toml`, `identities/NAME.google-credentials.json` is an OAuth client for google-docs-mcp, instead of
the checkout's. The identity's home,
`identities/NAME/home/` in the data folder, is the pod's persistent
`$HOME`: the agent's login, settings and history, and the Google login; every pod of the identity shares it.
Nothing from the config folder is mounted in a pod (but the identity's Google client, read-only, with
google-docs-mcp), so a pod can't change its own `identity.toml`. An empty `NAME.toml` is an identity with the
broker (`broker = true` is the default).

## Presets

A preset is a kind of job any identity can launch with: `presets/NAME.toml` in apod's
[config folder](#where-apod-keeps-its-files), picked with `-p NAME` (`apod work -p logos`). The
identity is *who* acts; a preset is what the pod runs with (an image, mounts, network, volumes,
environment) and, if it says so, the scope it works with, its entries with their levels. So
there's one identity per identity and one preset per kind of job, not an identity for each pair of
them.

```toml
# ~/.config/apod/presets/logos.toml
description = "Logos: triage the issues of two repositories, with their checkouts"   # for apod presets
scope = ["gh:logos-co/ecosystem:triage", "gh:logos-co/rfp:triage"]   # as --scope, for each

[pod]
image = "go"
ro = ["~/src/logos-co"]
rw = ["~/src/logos-co/ecosystem", "~/src/logos-co/rfp"]
```

A preset has an optional `description` and `scope` (above its `[pod]`, as in an identity; its
entries may carry levels), and a `[pod]` table with the keys of an identity's (`image`, `network`,
`ro`, `rw`, `volumes`, `env_from`, `[pod.env]`), checked the same way. Anything else is an error:
who acts (the git identity, the GitHub account, the keys), the identity's `role`, `allow` and
`deny`, `broker` and the extensions' tables (with their `default_level`) are the identity's, and so
are `connectors`, which act as the identity's own Claude and Google logins (the identity's
`[pod] connectors`, or `-c`). A preset's name is letters, digits, `.`, `_` and `-`.

The presets are merged, over the identity, and the command line over them. What several presets
set is added together, whatever the order; two that set the same thing *differently* collide, and
that is an error naming both (`presets logos and rust collide on network: 'a' and 'b'`), not one
winning. The same setting twice (the same read-only mount, the same variable and value) is no
collision. A preset over the identity's own settings is no collision either: that is what it's for.

| Key                     | Merged                                                                                                                                                                                                    |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scope`                 | Added to each other's, the identity's, the project entries and `--scope`; never a collision. An entry in two places keeps the higher level.                                                               |
| `image`, `network`      | Over the identity's; two presets with different networks collide. With different images the last preset listed wins, with a warning. `-i` over all of them.                                               |
| `ro`, `rw`              | Added to the identity's. A path in two presets with different modes collides; in the identity and a preset, the preset's mode wins, and `--ro`/`--rw` over both. The mount guard names the preset's file. |
| `volumes`               | Added; a name at two paths, or a path under two names, in different presets collides. A preset's volume replaces the identity's at the same path.                                                         |
| `[pod.env]`, `env_from` | Added; a variable with two values, or a value in one and `env_from` in another, collides. A preset's replaces the identity's.                                                                             |

A preset's scope is what `--scope` would give: apod passes it to the broker as that (the broker
reads the identity's file, never the presets), so a preset that sets one turns the broker on, as
`--scope` does for a `broker = false` identity, and `--no-broker` with it is an error. A preset
with a `role` is an error: give its entries levels instead. The broker's note to the agent, and
`gh auth status`, say the scope it ended up with, each entry at its level. apod passes the broker
the pod's network, as it does without presets, so a preset's `network = "host"` turns off gh-api
as an identity's would. The pod's home is the
identity's, so an identity's pods share its agent login and history whatever their presets, and the
history records `-p`, so `apod resume` relaunches with the same ones (a `-p` given to `apod resume` replaces them, with a warning, so a resume with `-p` is a launch with those presets alone: the image is the given presets'). `apod presets` lists them
with what each sets (an invalid one says why); `apod ps` shows them beside the identity
(`work -p logos`).

## roles.toml

A role is a named set of default levels: the level of each kind's entries written without one
([defaults](guides.md#defaults)), with actions it allows or denies on anything in scope. The
built-in roles, `reader`, `dev`, `maintainer`, `pm` and `ops` ([what each
sets](guides.md#scope-and-levels)), are in `roles.toml` in the apod checkout, and change when you
update apod; nothing is copied at install. `~/.config/apod/roles.toml` adds to them:

- a role there with a built-in's name is merged into it: its `default_level` over the built-in
  one's, kind by kind, its `allow` and `deny` added, its `description` replacing the built-in
  one's;
- a new name is a new role.

```toml
[roles.NAME]
description = "one line, shown by apod broker roles"
default_level = { gh = "triage", gh-project = "write", rad = "read" }   # the kinds it names; the others keep their default
allow = ["notify:send"]          # PROVIDER:ACTION patterns, on anything in scope
deny = ["github:push force"]     # never allowed, whatever the levels
```

A role has these four keys only: anything else (a list of actions per provider, `extends`) is an
error when the role is used. `allow` and `deny` entries are shell-style patterns (`*` matches
anything, `/` included). A level a kind doesn't have is a warning at launch, and the kind takes
its next default in line. `apod broker roles` shows each role as the broker reads it.

## Scope kinds

Entries are `KIND[:VALUE][:LEVEL]` ([guide](guides.md#scope-and-levels)). The kind alone is its
project entry, what the launch's checkout has of that kind; `KIND::LEVEL` sets its level.

| Entry                                                    | Extension  | Covers                                                                                                                                                                                                                                                                                                                                                                                        |
| -------------------------------------------------------- | ---------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `gh:OWNER/REPO`, `gh:OWNER` (or `gh:OWNER/*`)            | gh, github | A repository, or every repository of OWNER: gh commands, API calls, git fetches and pushes, signing.                                                                                                                                                                                                                                                                                          |
| `gh:@public`                                             | gh, github | Every public repository that no other `gh:` entry covers, and on which the account has no role beyond `pull`, at `read` (always: a level written with it is ignored). In every pod unless `[gh] public = false`; written in a scope, it's in whatever the setting says. Public means GitHub says so to the account (looked up with its role, cached five minutes): not private, not internal. |
| `gh`                                                     | gh, github | The project entry, in every pod: the repository the project's `origin` remote names, and its forks among the project's other remotes (GitHub says which); without an `origin` on GitHub, every GitHub remote of the project. Another GitHub remote gets a launch warning.                                                                                                                     |
| `gh-owner:OWNER`                                         | gh         | The user or organization itself: listing its repositories, creating repositories in it, forking into it.                                                                                                                                                                                                                                                                                      |
| `gh-owner`                                               | gh         | The project entry, in every pod: the account the pod acts as.                                                                                                                                                                                                                                                                                                                                 |
| `gh-project:OWNER/NUMBER`, `gh-project:OWNER`            | gh         | A project board, or every board of OWNER. No project entry.                                                                                                                                                                                                                                                                                                                                   |
| `gh-search:OWNER/REPO`, `gh-search:OWNER`, `gh-search:*` | gh         | `gh search` limited to a repository or an owner; `*`: across GitHub, as the account sees it, private repositories included, and queries with `OR`, `NOT` or parentheses.                                                                                                                                                                                                                      |
| `gh-search`                                              | gh         | The project entry, only when written: searches in the `gh` project entry's repositories.                                                                                                                                                                                                                                                                                                      |
| `rad:RID`                                                | rad        | A Radicle repository.                                                                                                                                                                                                                                                                                                                                                                         |
| `rad`                                                    | rad        | The project entry: the project's `rad://` remotes. In every pod with `[rad] autodetect`.                                                                                                                                                                                                                                                                                                      |
| `ssh:HOST`, `ssh:USER@HOST`                              | ssh        | A host as named in the host's ssh config: as the user that config gives it (its `User`, else your user name), or as USER. No project entry.                                                                                                                                                                                                                                                   |
| `git-local:PATH`                                         | git-sign   | Signing in a repository with no GitHub or Radicle remote, by its folder.                                                                                                                                                                                                                                                                                                                      |
| `git-local`                                              | git-sign   | The project entry, in every pod: the project folder and the repositories under it, when it's a git repository.                                                                                                                                                                                                                                                                                |

Values take shell-style patterns, case-insensitive. Each kind checks its values (`gh:` takes
GitHub's characters only, `rad:` a RID, `ssh:` a host name, `git-local:` an absolute path, `~`
expanded): an entry its kind can't mean, or with a level the kind doesn't have, stops the launch
(exit status 2), naming the file it's in. One saved by an older version (in `grants.json`, or
recorded for `apod resume`) is left out, with a warning, as is an entry of a kind no extension
provides. Forks and repositories the session creates join the scope. `apod broker scopes` lists every kind, your extensions' included. Entries of a
kind whose extension is off for the pod are dropped from its scope.

**Levels.** Each includes the ones before it. `apod broker scopes KIND` prints the same, from the extensions
loaded.

- **`gh`**, default `write` (`[gh] default_level`; `gh:@public` is always at `read`):
  - `read`: github `fetch`, `fetch public`; gh `pr list`, `pr view`, `pr diff`, `pr checks`, `pr status`, `issue list`,
    `issue view`, `issue status`, `run list`, `run view`, `run watch`, `workflow list`,
    `workflow view`, `repo view`, `label list`, `release list`, `release view`, `cache list`,
    `ruleset list`, `ruleset view`, `repo gitignore *`, `repo license *`,
    `api GET /repos/{repo}`, `api GET /repos/{repo}/*`, `api GET /rate_limit`,
    `graphql query repository`, `rateLimit`, `node`, `nodes`;
  - `triage`: gh `issue create`, `issue comment`, `issue edit`, `issue close`, `issue reopen`,
    `pr comment`, `label create`, `label edit`, `api POST /repos/{repo}/issues/*/comments`,
    `api PATCH /repos/{repo}/issues/comments/*`, `graphql mutation addComment`, `updateIssue`,
    `addLabelsToLabelable`, `removeLabelsFromLabelable`;
  - `write`: gh `pr create`, `pr edit`, `pr ready`, `api POST /repos/{repo}/pulls/*/comments`,
    `api POST /repos/{repo}/pulls/*/comments/*/replies`, `graphql mutation
    addPullRequestReviewComment`, `addPullRequestReviewThread`,
    `addPullRequestReviewThreadReply`, `resolveReviewThread`; github `push branch`,
    `push force`; git-sign `commit`, `tag`;
  - `maintain`: gh `pr merge`, `pr review`, `pr close`, `pr reopen`, `pr update-branch`,
    `run rerun`, `run cancel`, `workflow run`, `graphql mutation mergePullRequest`,
    `addPullRequestReview`, `submitPullRequestReview`; github `push default-branch`,
    `push tag`, `push delete`.
- **`gh-owner`**, default `read` (`[gh] default_level`): `read`: gh `repo list`,
  `graphql query organization`, `user`, `repositoryOwner`; `create`: gh `repo create`,
  `repo fork`. `gh:OWNER` at `read` or above also gives `gh-owner:OWNER` `read`.
- **`gh-project`**, default `read` (`[gh] default_level`):
  - `read`: gh `project list`, `project view`, `project item-list`, `project field-list`,
    `graphql query node`, `nodes`;
  - `write`: gh `project item-add`, `project item-edit`, `project item-archive`,
    `project item-create`, `issue edit --add-project`, `issue edit --remove-project`,
    `pr edit --add-project`, `pr edit --remove-project`, `graphql mutation
    addProjectV2ItemById`, `updateProjectV2ItemFieldValue`, `updateProjectV2ItemPosition`,
    `clearProjectV2ItemFieldValue`, `archiveProjectV2Item`, `addProjectV2DraftIssue`;
  - `admin`: gh `project field-create`, `project mark-template`, `project copy`,
    `project link`, `graphql mutation createProjectV2Field`, `updateProjectV2Field`.
- **`gh-search`**, no levels: gh `search issues`, `search prs`, `search code`,
  `search commits`, `search repos`, where it's in scope. A `gh` entry at `read` or above also
  allows them where it reads.
- **`rad`**, default `write` (`[rad] default_level`): `read`: rad `fetch`,
  `issue list`, `issue show`, `patch list`, `patch show`, `patch diff`, `cob show`, `job list`,
  `job show`; `write`: rad `push branch`, `push patch`, `push force`, `issue comment`, `patch
  comment`, git-sign `commit`, `tag`;
  `maintain`: rad `push default-branch`, `push tag`, `push delete`.
- **`ssh`**, no levels: `ssh:connect`, `ssh:login`, to the hosts in scope. (An entry written with
  the former levels, `ssh:HOST:login` or `:connect`, is read as `ssh:HOST`.)
- **`git-local`**, default `sign` (`[git-sign] default_level`): `sign`: git-sign `commit`, `tag`.

In no level, so allowed only by `allow` (or your approval): every gh command not listed above
(`repo edit`, `repo delete`, `release create`, `secret`, `variable`, `gist`, ...),
`gh:pr merge --admin`, `gh:repo create --public`, the other `gh project` commands,
`github:push other-ref`, `rad:push other-ref`, `ssh:connect port`, `git-sign:as other`,
`git-sign:other`, `notify:send`, `notify:urgent`, `clipboard:image`, `nix:store`.

## How requests are classified

The broker turns each request into actions (what it does) and targets (what it touches). An
action is checked against the level of each target whose kind lists it (or of the targets the
extension binds it to); the other targets need only be in scope ([guide](guides.md#scope-and-levels)).

- **gh** (`gh:` actions): commands by their full name, aliases resolved (`pr ls` is `pr list`);
  risky flags as their own actions (`pr merge --admin`). `gh api` by method and path, with the
  repository as `{repo}` and owners as `{owner}` (`api GET /repos/{repo}/pulls/*`). GraphQL
  (`gh api graphql` only) by operation and top-level field (`graphql mutation addComment`), with
  `repository` arguments, `organization`/`user` arguments (as `gh-owner:` targets) and node ids
  (looked up on GitHub) as targets, each field's action checked against its own targets; a
  query or mutation that can't be scoped that way waits for approval. `repo list` and
  `repo create` target the owner (`gh-owner:OWNER`), `repo fork` the source repository and the
  owner it forks into, checked at the latter. `project list`, and where `project copy` copies
  to, are checked against `gh-project:OWNER`. `issue edit` and `pr edit`'s `--add-project` and
  `--remove-project` target the boards with that title among the repository owner's and the
  account's (looked up, cached five minutes); a title found in neither is `unscoped`. `gh search`
  targets its `--repo` and `--owner` values and its query's `repo:`, `org:` and `user:` terms,
  in scope with a `gh-search:` entry that covers them, or a `gh:` entry at `read` or above
  (`gh:OWNER` for an owner); without any, or with `OR`, `NOT` or parentheses in the query, it
  searches across GitHub: `gh-search:*`. Never allowed: `gh auth`,
  `config`, `extension`, `alias`, `ssh-key`, `gpg-key`, `codespace`, `browse`, `repo deploy-key
  add`, and GraphQL subscriptions; `repo set-default`, `run download`, `release download` and
  `gist clone` (they need the pod's files); `pr checkout` and `repo clone` run in the pod
  instead, through git. `secret` and `variable` commands with `--org` target the organization
  (`gh-owner:ORG`), `secret` with `--user` the account; `secret set` and `variable set` also
  target the repositories `--repos` names, or every repository of the organization (`gh:ORG`) for
  `--visibility all` or `private`. `secret set` reaches the broker sealed (the pod's gh encrypts
  the values with the public key it reads through `gh api`, an action of its own): one that
  isn't is refused. Links in titles and bodies aren't targets.
- **gh-api** (`gh:` actions, as for `gh api`): a request to `https://api.github.com` by method
  and path, or GraphQL by top-level field; shown as `METHOD https://api.github.com/... (direct)`.
  It never waits for approval: what the scope's levels don't allow is refused at once.
- **github** and **rad** (git): `fetch` (at every level), `fetch public` (a public GitHub
  repository no other `gh:` entry covers; its target is the repository, at `read` through
  `gh:@public`, so without that entry it waits), and pushes by ref:
  `push branch`, `push default-branch`, `push tag`, `push delete`, `push force` (a branch
  update that isn't a fast-forward, on top of the ref's own action), `push other-ref` (any other
  ref, such as `refs/notes/*`), and for Radicle `push patch` (`HEAD:refs/patches`, push options such as `-o patch.message=...`
  passed on). `--force-with-lease` and `--force` look the same to the broker: the lease is checked
  by git in the pod. For GitHub, the broker reads the commits in the push and asks GitHub about
  the ones it already has; a push it can't show to be a fast-forward counts as a force push. A
  fetch of a GitHub repository outside the scope that GitHub answers 404 for (no such
  repository, or the account can't see it) is refused at once, without asking, and shown as
  `git fetch github.com/OWNER/REPO (not found as LOGIN)`.
- **rad** (the command): by the command's two words, `rad:issue comment`; its target is the
  `--repo` or the folder's `rad://` remote. A command or a flag the broker doesn't know is refused
  at once, without asking.
- **git-sign**: `git-sign:commit`, `git-sign:tag`; `git-sign:as other` when the author, committer or tagger isn't
  the identity's identity; `git-sign:other` for anything that isn't a commit or tag. The target is the
  repository, by the remote the branch pushes to, else its folder (`git-local:`): signing is
  `write` on `gh:` and `rad:`, as pushing is, and `sign` on `git-local:`.
- **ssh**: `ssh:login` to the host whose host key the pod's ssh binds to the agent (OpenSSH
  8.9's `session-bind`, matched against the host's `known_hosts`), every hop of a forwarded agent
  included; `ssh:connect` for the connection through the broker, which follows the host's ssh
  config for the name (`HostName`, `Port`, and `User` unless the entry is `USER@NAME`);
  `ssh:connect port` for a port other than the host's ssh port. `ssh:elevate` for a login to one of
  `[elevate] targets`, or a command there (`apod-elevate run`): in no level, and no `allow` covers
  it; in a `deny`, it's refused without asking.
- **notify**: `notify:send`, `notify:urgent`; no target, and in no level: the identity's `allow`.
- **clipboard**: `clipboard:image` to read an image from the host's clipboard; no target, and in
  no level: the identity's `allow`.
  Listing its image types isn't checked.
- **nix**: `nix:store` for each connection of the pod's Nix to the broker's `nix.sock`; no target,
  and in no level: the identity's `allow`. It never waits: one that isn't allowed is refused at
  once. Logged once per ten minutes while allowed. What the pod's Nix then asks of the daemon
  isn't classified by the broker: Nix's own rules for an untrusted user apply.

## Environment variables

On the host. A setting of yours also has a key in [`config.toml`](#your-settings-configtoml), which its
variable overrides; the others have none, for the reason said:

| Variable                                                                                              | Key in `config.toml`                                             |                                                                                                                                                                                                   |
| ----------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `APOD_BROKER_ASK_TIMEOUT`                                                                             | `[broker] ask_timeout`                                           | How long a request waits for approval (default `90` seconds; `0` rejects at once). Read when the broker starts, with the environment of the launch that starts it.                                |
| `APOD_BROKER_NOTIFY`                                                                                  | `[broker] tui_notify`                                            | How the TUI notifies you: `osc9`, `osc99`, `osc777`, `bell`, `none`.                                                                                                                              |
| `APOD_HERDR`                                                                                          | `[terminal] herdr`                                               | `0`: don't show a herdr pane or Herdr app terminal as blocked while a request waits for approval, nor label the app's terminal for OpenHerdr.                                                     |
| `APOD_OSC7577`                                                                                        | `[terminal] osc7577`                                             | `0`: don't report how to resume a Claude session to the terminal.                                                                                                                                 |
| `APOD_PANE_ENV`                                                                                       | `[terminal] pane_env`                                            | Variables that identify the terminal tab, for `apod resume` (default `HERDR_PANE_ID HC_SCOPE`).                                                                                                   |
| `APOD_VNC_VIEWER`                                                                                     | `[vnc] viewer`                                                   | The viewer `apod vnc` runs (default `vncviewer`).                                                                                                                                                 |
| `APOD_VNC_PORT`                                                                                       | `[vnc] port`                                                     | The port of `apod vnc`'s bridge (default `5901`).                                                                                                                                                 |
| `APOD_GDOCS_MCP`                                                                                      | `[gdocs] mcp`                                                    | The google-docs-mcp checkout (default `~/src/fryorcraken/google-docs-mcp`).                                                                                                                       |
| `APOD_GDOCS_SCOPES`                                                                                   | `[gdocs] scopes`                                                 | Its Google scopes (default `docs,sheets,slides,drive`).                                                                                                                                           |
| `APOD_IMAGE`                                                                                          | `[pod] image`                                                    | The default image (default `apod`).                                                                                                                                                               |
| `APOD_SSH_TTL`                                                                                        | `[keys] ttl`                                                     | How long keys stay in the broker's agent and per-run agents (default `4h`). Overrides every `ttl` (`[keys]`, and each key type's).                                                                |
| `APOD_CONFIG_DIR`, `APOD_DATA_DIR`, `APOD_STATE_DIR`                                                  | none: they say where `config.toml` is, and the rest goes with it | apod's folders, over the XDG variables ([where apod keeps its files](#where-apod-keeps-its-files)).                                                                                               |
| `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`                                                  | none: the system's                                               | Where apod's folders go when `APOD_*_DIR` isn't set (defaults `~/.config`, `~/.local/share`, `~/.local/state`).                                                                                   |
| `APOD_RUNTIME_DIR`, `XDG_RUNTIME_DIR`                                                                 | none: as above                                                   | apod's runtime folder (its sockets): `APOD_RUNTIME_DIR`, else `$XDG_RUNTIME_DIR/apod`, else `$TMPDIR/apod-$UID`.                                                                                  |
| `OSC7577_TOKEN`                                                                                       | none: the terminal's                                             | Set by a terminal that implements OSC 7577; apod reports with it and passes it to nothing it starts.                                                                                              |
| `HERDR_*`, `HC_*`                                                                                     | none: herdr's                                                    | Set by herdr and the Herdr app in their terminals: which pane or terminal apod is in.                                                                                                             |
| `RAD_HOME`                                                                                            | none: Radicle's                                                  | The Radicle home, where an identity doesn't have its own (`[rad] home`).                                                                                                                          |
| `NIX_STORE_DIR`, `NIX_DAEMON_SOCKET_PATH`, `NIX_SSL_CERT_FILE`                                        | none: Nix's                                                      | Where the `nix` extension looks for the host's store (default `/nix/store`), its daemon's socket (default `/nix/var/nix/daemon-socket/socket`) and the certificates; the tests set the first two. |
| `APOD_GH_BIN`, `APOD_GH_GIT_UPSTREAM`, `APOD_GH_API_UPSTREAM`, `APOD_SSH_CONFIG`, `APOD_OSC7577_POLL` | none: for the tests                                              | The `gh` binary, the git server, the API server (`gh-api`) and the ssh config the broker uses; how often apod looks for the session Claude is in, in seconds.                                     |

In the pod, set by apod and its extensions: `APOD_IDENTITY` (the identity), `APOD_BROKER_SOCK` (the broker's
socket), `APOD_DISPLAY_SIZE` (`[display] size`; `APOD_GH_API_PORT`, the port of `gh-api`'s relay, is for the tests), and the
variables from the identity's `[pod.env]` and `[pod] env_from`.

## Where apod keeps its files

apod's files are in four folders, after the XDG Base Directory specification (on macOS too):

| Folder                                                                               | What's in it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| config: `$APOD_CONFIG_DIR`, else `${XDG_CONFIG_HOME:-~/.config}/apod`                | What you write: `config.toml` (the extension tables shared by every identity, and [your settings](#your-settings-configtoml)), `roles.toml` (your roles), `extensions/` (your [broker extensions](../EXTENSIONS.md)), `identities/NAME.toml` (a [identity](#identitytoml)), `identities/NAME.google-credentials.json` (its Google OAuth client), `presets/NAME.toml` (a [preset](#presets)), `images/Containerfile.NAME` (an image `NAME`, built by `apod images rebuild`).                                                                          |
| data: `$APOD_DATA_DIR`, else `${XDG_DATA_HOME:-~/.local/share}/apod`                 | What you'd back up: `identities/NAME/home/` (each identity's home), `worklog/<id>/worklog.md` (each session's [work log](guides.md#work-logs)).                                                                                                                                                                                                                                                                                                                                                                                                      |
| state: `$APOD_STATE_DIR`, else `${XDG_STATE_HOME:-~/.local/state}/apod`              | What the tools write: `history.jsonl` (every launch, for `apod history` and `apod resume`), `broker/` (the broker's state: `log.jsonl`, every request; `broker.log`, its own log; `grants.json`, approvals for identities; `sessions/<id>.json`, each session's saved state), `selinux` (written by `apod selinux install`).                                                                                                                                                                                                                         |
| runtime: `$APOD_RUNTIME_DIR`, else `$XDG_RUNTIME_DIR/apod`, else `$TMPDIR/apod-$UID` | Sockets only, mode 0700 (apod refuses one that isn't yours and private), gone at logout: the broker's `admin.sock` and `agent.sock` (its ssh-agent), `sessions/<id>/` (the folder a pod mounts at `/run/apod-broker`), `display/<id>.sock` (a pod's display, for `apod vnc`), `ssh-NAME-PID.sock` (a per-run ssh-agent). A session's state is in the state folder, so it comes back after a broker restart. A broker whose runtime folder went (at logout, without `loginctl enable-linger`) exits within seconds; the next launch starts a new one. |

`apod broker paths` (`apod-broker paths`) prints where they are (`--json` for scripts).

apod refuses a mount (`[pod] ro`/`rw`, `--ro`, `--rw`) that is, contains or is inside one of
apod's folders or, read-write, the apod checkout, and a read-write mount
of your home folder: they hold the identities' logins and settings and the broker's state. The
exceptions are read-only mounts of the work logs (or one of them), `history.jsonl`, the
broker's `log.jsonl`, the config folder (but its `identities/` and `presets/`, whose `[pod.env]`
may hold secrets: mount what else of it the pod needs) and an identity's Claude transcripts (`identities/<identity>/home/.claude/projects`
in the data folder, or a folder in it), for a pod that reviews them. A path that goes through a symlink in apod's folders is refused, wherever it
leads: pods write there ([SECURITY.md](../SECURITY.md#the-container)).
The project folder, mounted read-write, can't be, contain or be inside one of apod's folders
either: launching in `~` or `~/.config` is refused. It may be the apod checkout.
