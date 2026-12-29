# Contributing to apod

Patches are welcome on Radicle (`rad:z2CjA38QDC7c5tgBkPV23UippSCjK`) or GitHub
(<https://github.com/fryorcraken/apod>). This file is for anyone changing apod, people and
agents alike.

## Where things are

| Path                      | What it is                                                                                                                                                                               |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Containerfile`           | The base `apod` image, built by `apod images rebuild`. To run CI's checks in a pod, add zsh and ShellCheck in an image of your own (`docs/guides.md`, Rebuilding).                       |
| `apod`                    | The launcher (bash): identities, mounts, the pod's command line, `apod history`, `apod resume`.                                                                                          |
| `_apod`                   | zsh completion for `apod`.                                                                                                                                                               |
| `apod-broker`, `broker/`  | The broker: `core.py` (sessions, scope and levels, roles, approvals, admin commands), `api.py` (what extensions may import), `gitwire.py`, `tui.py`, `pod-shim` (the pod-side commands). |
| `broker/elevate.py`       | Privileged ssh targets: `[elevate]`, windows and their end, `apod-elevate run`. `broker/sshhost.py`: the host's ssh config and `known_hosts`.                                            |
| `broker/paths.py`         | Where apod's files are (the XDG layout): everything asks it, `apod` through `apod-broker paths --json`.                                                                                  |
| `broker/settings.py`      | Your settings, the same for every identity: each from its environment variable, else `config.toml`, else its default.                                                                    |
| `broker/desktopnotify.py` | The host's desktop notifications: D-Bus on one connection, else `notify-send`.                                                                                                           |
| `broker/images.py`        | The order `apod images rebuild` builds the images in, from their Containerfiles (`apod-broker images-order`).                                                                            |
| `broker/identities.py`    | Reads an identity and its presets (`apod-broker identity`, `apod-broker presets`), the mount guard.                                                                                      |
| `extensions/`             | The shipped broker extensions, one file each.                                                                                                                                            |
| `roles.toml`              | The built-in roles: named sets of default levels.                                                                                                                                        |
| `tests/test_broker.py`    | The broker's tests: a real broker, throwaway apod folders, stub programs; `paths.py`, the identity loader and `gitwire.py`'s pack reader.                                                |
| `tests/test_elevate.py`   | Privileged ssh targets, against a real sshd (skipped without one; `APOD_TEST_SSHD_ROOT` names the folder an openssh-server package is unpacked in). `test_broker.py` runs them too.      |
| `tests/test_apod.py`      | The launcher's tests: a stub `podman` that records the command line, compared with `tests/golden/`.                                                                                      |
| `tools/mdtables.py`       | Aligns the Markdown tables.                                                                                                                                                              |
| `README.md`               | The pitch, install, quick start, concepts, and links to the rest.                                                                                                                        |
| `docs/guides.md`          | How to set each thing up, one section per extension or feature.                                                                                                                          |
| `docs/reference.md`       | Every command and option, `identity.toml` and `config.toml` key, where apod keeps its files, environment variable, and how requests are classified.                                      |
| `EXTENSIONS.md`           | Writing a broker extension: tutorial, API reference, security rules.                                                                                                                     |
| `SECURITY.md`             | The threat model, what apod guarantees, what it doesn't.                                                                                                                                 |

## Checklist

Go through the rows that match your change before you commit. The docs are part of the change:
a feature that the guides describe wrongly is a bug.

| You changed                                                                              | Also update                                                                                                                                                                                                                                                                                           |
| ---------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| An `apod` option or subcommand                                                           | `usage` in `apod`, `_apod` (the subcommand and each of its options must complete; `zsh -n` only checks syntax, so try the completion in a zsh; a name it lists comes from an `apod --list-*` flag), the commands table in `docs/reference.md`, and the README if it's in the quick start or concepts. |
| An identity file (`env`, `mounts`, `image`, ...) or a `[pod]` key                        | The identity files table in `docs/reference.md` (and its Presets section for a `[pod]` key or `scope`), and the guide that covers it.                                                                                                                                                                 |
| An `apod broker` command                                                                 | `USAGE` in `broker/core.py`, the broker commands in `_apod` and `docs/reference.md`.                                                                                                                                                                                                                  |
| An extension's behaviour: when it's on, what the pod gets, its actions or targets        | Its section in `docs/guides.md` (check with `apod broker extensions NAME`, which prints it), "How requests are classified" in `docs/reference.md`, the table in `docs/guides.md#built-in-extensions`, its module docstring, and `SECURITY.md` if what a pod can do changed.                           |
| An extension's `identity.toml` (or `config.toml`) key                                    | The `identity.toml` table in `docs/reference.md`, and its guide's example.                                                                                                                                                                                                                            |
| A new extension                                                                          | `description` and `guide` on its provider, a section in `docs/guides.md`, a row in its built-in table, a line in the README's "Built-in extensions", and tests.                                                                                                                                       |
| A role, or an action's name                                                              | `roles.toml` (its header comment), the role table in "Scope and levels" in `docs/guides.md`, and `docs/reference.md`. Renaming an action or extension: keep the old name working (the provider's `renamed_from`) and say so in the guide.                                                             |
| A scope kind, its levels, or which actions a level holds (`scope_kind`, `level_actions`) | The level lists in "Scope and levels" in `docs/guides.md` and "Scope kinds" in `docs/reference.md` (check with `apod broker scopes KIND`), the extension's guide if it has a level table (Radicle), and `SECURITY.md` if what a pod can do without asking changed.                                    |
| The extension API (`broker/api.py`, `Provider`, what `configure` gets)                   | `EXTENSIONS.md`'s reference; bump `API_VERSION` if an existing extension could break.                                                                                                                                                                                                                 |
| Anything a pod can reach or do                                                           | `SECURITY.md`.                                                                                                                                                                                                                                                                                        |
| An environment variable (`APOD_*`)                                                       | Its table in `docs/reference.md`. A setting of the user's also has a key in `config.toml` (`broker/settings.py`): "Your settings" in `docs/reference.md`, and a new table's name in `EXTENSIONS.md`.                                                                                                  |

Then:

- Search the docs for the old wording (`grep -rn OLD README.md SECURITY.md EXTENSIONS.md docs`):
  the same fact is often stated in more than one place.
- Check that links to headings (`#anchor`) still point somewhere.
- Align the tables, so the files read well without a Markdown renderer:
  `git ls-files '*.md' | xargs python3 tools/mdtables.py`.

## Testing

```sh
python3 tests/test_broker.py            # the broker and its extensions, about three minutes
python3 tests/test_apod.py              # the launcher: podman command lines, the wizard, and
                                        # _apod's --scope completion, in a zsh driven through zsh/zpty (with zsh)
KEEP=1 python3 tests/test_broker.py     # keep the temporary folders to look at the broker's logs
bash -n apod && zsh -n _apod && shellcheck apod
```

GitHub Actions runs all of these on every push and pull request to the GitHub mirror, with Python
3.11 and the newest (`.github/workflows/tests.yml`).

The tests run git with your identity and git config switched off, so in an apod pod they never
ask your broker to sign their commits. The tests put their sockets under `tmp/`:
if the checkout's path is too long for that, `APOD_TEST_TMP=/tmp/x` puts the temporary folders
there (the new layout's sockets are in a short runtime folder anyway). The completion test needs
zsh; in a pod without it, `dnf download zsh` and `rpm2archive` unpack one without root: put its
`usr/bin` first on `PATH` and its folder in `APOD_TEST_ZSH_ROOT`.

Don't test with your real apod folders (`~/.config/apod`, `~/.local/share/apod`,
`~/.local/state/apod`, `$XDG_RUNTIME_DIR/apod`): they hold real tokens and
keys, and the runtime folder is your running broker's. Use throwaway ones under `tmp/`, set with
`APOD_CONFIG_DIR`, `APOD_DATA_DIR`, `APOD_STATE_DIR` and `APOD_RUNTIME_DIR` (a short one: unix
socket paths are limited to 108 bytes), and, for `apod`
itself, a stub `podman` first on `PATH` that records its arguments. The tests do this: they set
their own, and drop yours (`APOD_*_DIR`, `XDG_*_HOME`, `XDG_RUNTIME_DIR`). Changes to mounts, labels, ssh-agent, networking or images also need a check in a
real pod; say which commands you ran.

## Publishing

The repository is on Radicle and mirrored to GitHub. To push to both from a clone with both
remotes (`rad` and `origin`):

```sh
git config alias.sync '!b=$(git branch --show-current); git push rad "$b" && git push origin "$b"'
git sync
```
