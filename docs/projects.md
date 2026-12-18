# Projects

A project is a folder untaped knows: its `.untaped/` folder holds
`project.json`. Any folder can be one, except `~` and `~/.untaped` themselves.
Projects are [experimental](./versioning.md#experimental).

```console
$ cd ~/work/PROJ-123 && untaped project init
✓ ~/work/PROJ-123 is a project (id 3f9a1c2b7d10)
$ untaped project init
info: ~/work/PROJ-123 is already a project
$ untaped project list
name       path              state    current
PROJ-123   ~/work/PROJ-123   present  True
```

## What `init` writes

`untaped project init [PATH]` makes the folder (the current one by default)
a project:

- `.untaped/project.json` holds its id, twelve hex digits chosen at random.
  It is created only if it doesn't exist, so two `init`s at once make one
  project.
- `.untaped/.gitignore` keeps `project.json` and `plugins/` at
  `.untaped/`'s top level out of git, and itself
  when `init` creates it; a plugin's committed files, such as `recipe.lock`,
  stay tracked. A repository can share its own `.untaped/` files, such as
  `lint.yml`, never a project's id.
- The home records the project in
  `~/.untaped/plugins/untaped/refs/project-<id>.json`: its folder and the
  folder's filesystem identity.

Projects don't nest: `init` refuses inside another project, and in a folder
that holds one this home records. Run again in a project, `init` changes
nothing, or brings the home's record up to date (below).

## Moves and copies

untaped tells "the same folder" by its filesystem identity, never by its path:
a second spelling, a symlink or a bind mount is the same project.

- **Moved** on one filesystem (`mv`): the folder keeps its identity. Commands
  that only read say it moved; the next command that changes the project
  makes the record follow it, and `untaped project move OLD NEW` does it now.
- **Copied** (`cp -r`): the copy has the original's id but not its identity.
  Commands run there say so, and the next command that changes it (such as
  `untaped project init` there) gives it its own id and no holds; the
  original keeps its own.
- **Can't tell** (moved to another filesystem, or copied while the original's
  drive is away): untaped refuses to guess (exit 4). Say which it was:
  `untaped project move OLD NEW` if it moved, `untaped project init --new-id`
  in a copy.

Nothing is repaired by a command that only reads, such as `project list`, or
under `--dry-run`.

`project list` shows each recorded project's state: `present`, `missing`
(its folder is gone) or `unreadable` (its drive or share isn't there now; it
keeps what it holds). `untaped doctor` warns about a missing project.

## Move, remove and prune

```console
$ untaped project move ~/work/PROJ-200 ~/archive/PROJ-200
plugin     item                 action    detail
untaped    ~/archive/PROJ-200   moved     moved the folder; its reference follows
workspace  github.com/acme/api  repaired  repaired worktree api
$ untaped project remove ~/work/PROJ-123 --dry-run
plugin     item                 action   detail
workspace  github.com/acme/api  planned  deletes worktree api; the repo stays in the repo store for project PROJ-200
workspace  github.com/acme/web  refused  branch PROJ-123: 2 commits never pushed
untaped    ~/work/PROJ-123      planned  deletes .gitignore, project.json; keeps config.yml (yours)
```

- `project move OLD NEW` moves the folder on one filesystem; untaped never
  copies a project, so across filesystems `mv` it yourself and run
  `project move OLD NEW` after. With OLD gone it makes the record follow
  NEW, and adopts NEW (after a confirmation) when it holds no
  `project.json` any more. Each plugin the project holds items of then
  repairs what points into the folder; a repair that fails warns and is
  retried by the next command that changes the project, or by running the
  same move again. When both folders hold the project, the move is refused
  if the record can tell which folder is the original (by its identity, not
  its path); otherwise the move is your answer.
- `project remove [NAME|PATH]` (the current project by default; a PATH
  is the project's own folder, not one inside it) asks each
  plugin how the project lets go of what it holds, shows the plan, and
  applies nothing if one hold is refused (exit 1); `--force ITEM` overrides
  that item's refusal, and forgets a hold whose plugin isn't installed (never
  one whose plugin is broken: fix it instead); naming an item the project
  doesn't hold exits 2. Then
  it deletes only what untaped wrote: `project.json`, `plugins/`, its own
  lock file and an untouched `.gitignore`. `config.yml` and
  your own files stay, and so does the folder unless nothing else is in it.
- `project prune` does the same for every project whose folder is gone, and
  skips the ones it can't read now. A folder moved by hand looks gone too,
  since nothing records where it went: run `project move` for it first, or
  what it holds is released all the same.

All three preview with `--dry-run`; `remove` and `prune` exit 3 under
`--check` when a hold is refused, and confirm (`--yes` without a terminal).

## Settings

A project's `.untaped/config.yml` is a settings layer for every command run
inside it. It may pick the home's profiles with `profile:` (a name or a list)
and set values, in the same sections as the home's file:

```yaml
format_version: 2
profile: [staging, lab-proxy]
github:
  default_org: platform
```

Lowest first, a run reads each setting's default, the home's base, the
project's picks, the project's own values, `UNTAPED_PROFILE`'s picks,
`--profile`'s picks, `UNTAPED_<SECTION>__<FIELD>` variables, then a
command's flags. A pick stacks on the project's with no warning, and
`--profile default` sets the project's picks aside (its values still apply).
`config list` names the layer `project:<name>`; `profile show NAME`,
`config list --all-profiles` and `setup` act on a profile by name and leave it
out: `setup plan` plans the profile `--profile` names, else the base, and warns
when the run reads another profile or a project's own settings.

```console
$ untaped --profile staging project init ~/work/PROJ-123
$ untaped config set github.default_org platform --project
$ untaped config get github.default_org -f json
{"key": "github.default_org", "value": "platform", ..., "source": "project:PROJ-123"}
```

- `project init` with `--profile` or `UNTAPED_PROFILE` records that pick as the
  new project's `profile:`, so the folder keeps the environment it was made in;
  with no pick it writes no `profile:`. A `config.yml` the folder already held
  (`project remove` keeps it) keeps its own `profile:`, and so does a project
  `init` is run in again, each with a warning when that is not the run's pick:
  to change a project's pick, edit `profile:` in its file.
- Only the file of a folder this home records as a project counts: a cloned
  repository's committed `.untaped/` is never read until you run
  `project init` there (until then it is ignored with one warning). It is read
  only when it and `.untaped/` are yours and nobody else can write them (your
  private group may, when the system lists its users); otherwise it is ignored
  with one warning, and `config set --project` refuses to write it. `doctor`
  reports a file it can't read or that sets what it may not, and checks the
  rest without it; its `untaped.unknown-keys` row names the file's keys that
  nothing reads.
- An untaped older than 12.0 ignores the file, `profile:` included, and runs
  against the home's active profile. When the project's `pyproject.toml` pins
  only such versions, `doctor` and every `untaped docs` page warn.
- A project picks profiles and defines none: `profiles:` and `active:` exit 4,
  as do a secret, a command untaped runs, a setting only the home holds (a
  plugin's shared folder, such as `git.store_dir`) and a newer
  `format_version`.
- A profile the home doesn't define is skipped with a warning; the rest
  applies. `profile rename` gives the projects that pick a profile its new
  name, and `profile delete` drops it from them; each warns about a recorded
  project it could not check (a folder moved with `mv`, a file it can't read).
  A relative path is read from the project's folder.
- For a server whose settings the project's file chose, untaped reads no
  credential variable and stores no credential, as `config set --project`
  warns when it writes one; a credential already stored for that
  exact server is used ([Credentials](./credentials.md#projects)). When a
  credential is missing or the server rejects it, the hint names the run's
  pick (`untaped --profile staging auth login github`, or `--profile default`
  when that set the project's picks aside), so it files the credential for
  the same server wherever you run it.

## A plugin's files in `.untaped/`

Every name in `.untaped/` is core's (`project.json`, `config.yml`,
`plugins/`, `.gitignore`, and the lock file beside `config.yml`) or one
plugin's. A plugin names the
files people write, and may commit, through its handle's `committed` in a
run:

```python
from untaped.sdk import plugin_of
from untaped.sdk.projects import checkout_root

lint_file = plugin_of(LintSettings).committed("lint.yml", root=checkout_root(start) or start)
```

The name is the plugin's own: its name (`dotfiles`), `<plugin>.<ext>`
(`lint.yml`), or a path under `<plugin>/` (`lint/house.py`); anything else is
a `ValueError`. `project_at(path)` and `current_project()` find the project a
folder is in (`current_project()` is a usage error, exit 2, outside one).

A plugin's rows for one project go in the project's
`.untaped/plugins/<plugin>/state.yml` through
`StateRows[Row].per_project().of(project)` ([Plugin state](./state.md#a-projects-rows)).

`nearest_pyproject(start)` walks up to the farther of the checkout root and
the project root, as `uv` finds a project from a worktree inside it.

## Holding a plugin's items

A plugin that keeps items for projects (workspace keeps their repos) is
their owner: its plugin class holds a `Dir` with `items=`, which says how a
project lets go of an item and whether a moved project needs repair, and
`items()` is its item store.

```python
from untaped.sdk import Plugin
from untaped.sdk.storage import Dir, LetGo, Refused, ReleaseAsk


def _release(ask: ReleaseAsk[RepoKey]) -> LetGo[RepoKey] | Refused:
    from acme.application.held import plan_release  # noqa: PLC0415

    return plan_release(ask)


class Acme(Plugin):
    repos = Dir(items=RepoKey, release=_release, moved=None)
```

`project.hold(Acme.repos.items(), key)` records a hold before the work that
needs it, and `project.holds(Acme.repos.items())` lists them. `release` gets a
`ReleaseAsk` with the item, the project and every other holder, and returns a
`Refused` (a reason and a hint) or a `LetGo`: a `preview` line and an `apply`
that runs after confirmation on a fresh ask, under the store's lock. `apply`
may do less than the preview (another holder arrived), never more: when the
fresh ask needs more, it returns a `Refused` and the hold stays. `moved` gets
a `MoveAsk` naming where the project was (`moved_from`; after several moves
not yet repaired, one ask per folder, oldest first), or is `None` when nothing
outside the folder points into it. `project.release(Acme.repos.items())` runs
the same steps for the plugin's own commands. `untaped.sdk.testing` has
`make_project(path, holds=...)`, `release_ask`, `move_ask` and `plan_release`
for unit tests.
