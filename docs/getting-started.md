# Getting started

## Install

`untaped` needs Python 3.14.1 or newer, [uv](https://docs.astral.sh/uv/) and Git
2.29 or newer (`untaped doctor` checks Git's version).

```bash
uv tool install --compile-bytecode 'untaped[all]'   # or 'untaped[<name>]'
untaped --version
untaped --help
```

Extras combine (`'untaped[github,workspace]'`). Add a third-party plugin with
`uv tool install --compile-bytecode 'untaped[all]' --with <plugin>`.
Re-running `uv tool install` restates the whole set and replaces the old one,
so list every extra, `--with` and `--compile-bytecode` you want, for example
`uv tool install --compile-bytecode 'untaped[github,workspace]' --with acme-untaped`.
Only the `untaped` package ships the command, so
`uv tool install untaped-<name>` does not work: uv finds no executable in a
plugin package. In an environment you manage, `pip install 'untaped[<name>]'`
or `pip install <plugin>` adds to the same environment.

A plugin still being written installs from its folder with `--with-editable`
(repeatable), listed with the rest of the set like any `--with`:

```bash
uv tool install --compile-bytecode 'untaped[all]' --with-editable ~/src/acme-untaped
```

It runs from that folder, so an edit shows on the next command; run the
install again after changing its `pyproject.toml`.

`--compile-bytecode` compiles untaped's Python code while it installs;
without it, the first command compiles it instead and takes several seconds
longer. `uv tool upgrade` keeps it; give it to every `uv tool install`, or set
`UV_COMPILE_BYTECODE=1`. The first command after an install or an upgrade
still reads every installed plugin, which a terminal shows as
`Reading the installed plugins`.

`untaped --install-completion` adds shell completion for the commands
installed now; its `--help` says which files it writes. Run it again after an
upgrade or a plugin change.

`untaped doctor` checks the install and your configuration without network
access. Run it whenever something looks wrong. `--online` also contacts each
configured service and prints the command that fixes each failure.

```bash
untaped doctor
untaped doctor --online
```

## Set up your services

`untaped setup` is one full-screen screen for one profile, in a terminal. The
left lists every settings section: the services (such as `github`)
first, with their status, then `untaped` (untaped's own) and the other
plugins' sections. The right lists the selected section's settings, one row each, with
its value and where it comes from (`profile:work`, `profile:default`,
`default` for the built-in value, or the environment variable that sets it);
under the rows is the focused setting's description, its bounds, its built-in
default and its variable. Enter opens a setting's field and enter writes it,
exactly as `config set` would, with the same error when the value is invalid;
esc closes it unchanged, and an empty field unsets the setting. A secret's
field opens empty, so leaving it empty keeps the secret. Writing back the
value a field opened with changes nothing, so an inherited or default value
stays inherited; `config set` writes it into the profile. `delete` (or
`backspace`) unsets a setting the profile sets, once you answer `y`.

A list of names opens a list editor: enter edits an item or adds one on
`+ add`, `delete` removes one, `m` then up or down moves one, and enter on
`done` (or ctrl-s) writes the whole list, an empty one included. A setting
that holds a command to run is one line, as you would type it in a shell.
A map of known names, such as `untaped.ui.symbols` or `untaped.ui.color_roles`, lists every
name with its value and where it comes from (a profile, a variable, or the
theme): enter edits a value in place (an empty one too), `delete` clears
the profile's own one so the name inherits again, and enter on `done` (or
ctrl-s) writes the names the profile sets. A plugin that owns contracts lists
each ranking of its `extensions` as a row of its own, edited in the list
editor and written as `untaped plugin rank` writes it; its `+ add a ranking`
row takes `CONTRACT METHOD PROVIDER...` as `plugin rank` does. Any other list
or map is one line of JSON, as `config set` takes it.

A service's first row is what it needs set up. Enter opens its form: every
setting the plugin marks as needed (such as its server's URL) and the rest of
what its token is filed under (how the server's certificate is checked, where
empty keeps the default), each in the field its type takes, then, for each of
its secrets (usually one token), how to get it (tabs): store it with your
password store (as `untaped auth login` does), give a command that prints it
(its program a bare name on `PATH` or an absolute path), use an environment
variable, or keep the current one. Tab and shift-tab move between the
form's fields, and enter in a field saves, as ctrl-s and `Save` do; a pane
too short for its fields or rows says how many it hides (`… 2 more`). Each
secret is filed for
the server the form saves, so a server behind a private CA takes its URL, its
CA file and its token in one save; a stored token answers those exact
settings, and the form asks for it again when you change one of them. A
change saved in `default` reaches every profile that inherits the changed
setting: `setup` then names each profile whose stored token it left behind,
with the `auth login` that stores one for it. Saving
checks the service online with what you typed
before anything is written; esc while it checks cancels the save. If the check
fails, the reason is shown under the
form and you can fix the values, or `Save anyway`. What a check said stands
until you write another setting, which may change its answer: the service's
status goes back to what its settings give it, and the next save checks
again. Only the settings you
changed are written, in one write, so a value the profile inherits stays
inherited; if one of them changed in the config file since the form opened,
nothing is written and the form says so. An exported
`UNTAPED_<SECTION>__TOKEN` (for example `UNTAPED_GITHUB__TOKEN`) wins over the
token you type in that check, as it does in `doctor`.

Esc leaves the screen; ctrl-c leaves it too and exits 130. The profile field
is over the list: shift-tab, or up from the list's first row, moves to it, and
it names the profiles there are while you are in it. Naming a new
profile in the profile field shows `default`'s values and creates the profile
on its first write. Afterwards `setup` prints what it wrote (the settings, with
the config file, and where each token went: the password store's entry or the
command to run), then the doctor checks of the services whose connection you
saved, and exits 1 if one fails. A save that fails part-way keeps what it had written (a new
profile, the settings, a stored secret), and those lines say what.

```bash
untaped setup
untaped --profile work setup --only github,git   # these sections only
untaped setup --only untaped                     # untaped's own settings
```

To script the same settings, use `config set` as below.

### Set up with an agent

Any AI coding agent can do the setup with you; untaped calls no model
itself. `untaped setup plan` lists what a profile still needs, with the
command for each step, and marks every step that takes a secret
(`secret: true`), so you can keep your tokens out of the agent's hands. Paste
this into your agent:

```text
Install untaped with `uv tool install --compile-bytecode 'untaped[all]'`,
then install its agent skills with
`untaped skills install --all --target codex` (or `claude`). Read
`untaped docs`, then `untaped docs untaped commands setup plan`, and set up a
profile with me: run the steps without a secret and hand me the
ones with `secret: true`.
```

## Store your tokens

Settings live in `~/.untaped/config.yml`. Write them with `untaped config set`
rather than by hand, so they are validated. Tokens do not belong there:
`untaped auth login` reads one without echo and stores it with this machine's
password store (macOS keychain, Secret Service or `pass`), filed for the
server the settings name.

```bash
untaped config set github.server.url https://github.example.com/api/v3   # GitHub Enterprise Server only
untaped auth login github
```

In scripts, pipe the token in instead:

```bash
printf '%s\n' "$GITHUB_TOKEN" | untaped auth login github
```

More in [Tokens](./configuration.md#tokens).

Check what is set, and that each service accepts its token (`auth login`
stores a token without asking the server):

```bash
untaped config list
untaped auth status
untaped doctor --online
```

The [configuration reference](./reference/config.md) lists every setting,
its default and its environment variable.

## Use profiles for more than one environment

A profile is a named set of settings. `default` is the base, the top level of
`config.yml`; other profiles override it field by field, so a new profile
reads everything from the base until it sets its own value.

```bash
untaped profile create prod
untaped --profile prod config set github.server.url https://github.prod.example.com/api/v3
untaped --profile prod auth login github

untaped profile list
untaped --profile prod github whoami
export UNTAPED_PROFILE=prod
untaped profile current
```

`--profile NAME` picks a profile for one command, anywhere in the command;
`UNTAPED_PROFILE` picks for every command in that shell, and both take a comma
list that stacks in order. Writes go to the base unless `--profile` names one
profile. `profile create NAME --copy-from default` starts a profile from a
snapshot instead: it holds its own copy of the base's settings and no longer
follows the base for them. See [Profiles](./configuration.md#profiles).

## First command in each plugin

Each plugin's guide shows its main workflows and links its full reference:
[workspace](../packages/untaped-workspace/README.md), [github](../packages/untaped-github/README.md),
[recipe](../packages/untaped-recipe/README.md),
[dotfiles](../packages/untaped-dotfiles/README.md), [git](../packages/untaped-git/README.md),
[values](../packages/untaped-values/README.md) and [lint](../packages/untaped-lint/README.md).

```bash
# workspace: a task directory of git worktrees on a shared branch
untaped workspace create demo --repo acme/api
untaped workspace status demo

# github: check the token, then list an org's repos
untaped github whoami
untaped github repos list --org acme --limit 10

# recipe: see installed recipes
untaped recipe list

# dotfiles: subscribe to a repo, then see the packages it offers
untaped dotfiles subscribe https://github.com/acme/dotfiles
untaped dotfiles show
```

## Output and piping

Most commands take `--format table|json|yaml|raw|pipe` and `--columns`:

```bash
untaped github repos list --org acme --format json
untaped github repos list --org acme --format raw --columns full_name
```

- `table` (the usual default) is for people.
- `json` and `yaml` are for scripts and `jq`.
- `raw` prints plain text with no header: the first field of each row, or the
  `--columns` you name separated by tabs. It suits `fzf`, `awk` and `xargs`.
- `pipe` prints records that another `untaped` command reads with `--stdin`.

A table fits the terminal by narrowing its widest columns. A cell that does
not fit is cut with `…`: one word in its middle, so a path keeps its file
name, several words at their end. What a row is read for (an explanation, a
command to run, the place a finding points at) wraps instead, and table output
that does not go to a terminal is neither cut nor wrapped.
`--columns '?'` lists every column and marks the defaults with `*`;
`--columns +url` adds a column, `--columns=-url` removes one, and
`--columns name,url` shows exactly those.

To change the `table` default, set `untaped.ui.format` or export `UNTAPED_FORMAT`:

```bash
untaped config set untaped.ui.format json
```

Only data goes to stdout. Progress, warnings and errors go to stderr, so a
pipe carries only records. `-q`/`--quiet` mutes progress and messages;
warnings, errors, hints, a preview before a prompt, a stream you asked to
watch and output a flag asks for (`--columns ?`) still print.

```bash
# Check out every non-archived repo of a GitHub team into a workspace
untaped github repos list --team acme/platform --format pipe \
  | untaped workspace create demo --stdin

# Pick a repo with fzf and check it out into the workspace
untaped github repos list --org acme --format raw --columns full_name \
  | fzf \
  | untaped workspace add demo --stdin
```

[Output records](./reference/records.md) says which commands read which
records.

## Commands that change things

Commands that delete or replace what you keep, such as `untaped recipe apply`
or `untaped workspace remove`, show a preview and ask before they act; their
help lists `--yes` under "Confirmation". Others, such as
`untaped profile create` or `untaped config set`, don't ask and take
`--dry-run` alone.

- `--dry-run` shows the preview and changes nothing, even with `--yes`.
- `--yes` (`-y`) skips the question. Without a terminal, such commands exit 2
  unless you pass `--yes` or `--dry-run`.
- Answering no exits 1 with `cancelled; no changes made`.

Every command uses the same [exit codes](./reference/exit-codes.md).

## Agent skills

Each plugin ships an agent skill that teaches an AI coding agent to use
it. Install every composed plugin's skill for your agent:

```bash
untaped skills install --all --target all
```

[Agent skills](./skills.md) covers targets, scopes and keeping installed
copies current.
