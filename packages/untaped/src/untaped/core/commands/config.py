"""``untaped config …``: list, get, set, unset, migrate and edit settings.

Key resolution is direct: a fully qualified ``section.key``
selects its schema by ``section``. A renamed key resolves to its new name
with a warning and a retired one is rejected; anything else passes through
to the schema. Bare keys are never implicitly expanded to a plugin section.

The commands call the config use cases; :class:`RootConfigContext` is the
key-resolution rule, built from the run's composition. There is
deliberately no ``config doctor``: config diagnostics live at the root
``doctor`` command, where one broken section cannot block the other rows.
"""

from __future__ import annotations

import shlex
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field

from untaped.core.commands.config_editor import run_config_editor
from untaped.core.commands.config_prompting import resolve_set_value
from untaped.core.commands.notes import print_notes
from untaped.core.commands.records import ConfigMigrationOutcome
from untaped.core.config.models import Setting, SettingEntry, SettingOutcome, setting_entry_row
from untaped.core.config.repository import SettingsFileRepository
from untaped.core.config.use_cases import (
    GetSetting,
    ListAllProfilesSettings,
    ListSettings,
    Note,
    SetSetting,
    UnsetSetting,
)
from untaped.core.settings import CoreSettings
from untaped.runtime.config_file import read_config_dict
from untaped.runtime.profile_resolver import (
    DEFAULT_PROFILE,
    current_pick,
    flag_pick,
    write_target,
)
from untaped.runtime.registry import (
    CompositionResult,
    settings_model,
)
from untaped.runtime.settings import (
    active_settings_layout,
    notify_config_key,
)
from untaped.runtime.stability_help import show_deprecated
from untaped.sdk._confirm import DryRun
from untaped.sdk._emit import echo, emit
from untaped.sdk._keys import key
from untaped.sdk._output import Output
from untaped.sdk._table import default_columns
from untaped.sdk.errors import ConfigError, UsageError
from untaped.sdk.fields import Positional
from untaped.sdk.health.deprecated_keys import (
    NO_KEY_MAPPINGS,
    KeyMappings,
    KeyUse,
    key_mappings,
    notify_use,
)
from untaped.sdk.plugin import Command, Group
from untaped.sdk.projects import current_project
from untaped.sdk.words import command_argv, plural, run_hint, shown_path


@dataclass(frozen=True)
class RootSectionScope:
    """One section's key-resolution scope for the root config command."""

    mappings: KeyMappings = NO_KEY_MAPPINGS
    """The section model's renamed, retired and deprecated keys."""

    fields: frozenset[str] = frozenset()
    """The section model's own field names: a key under one of them is a setting's."""


@dataclass(frozen=True)
class RootConfigContext:
    """Root key-resolution rule.

    A fully qualified ``section.key`` resolves against that section's scope:
    a renamed key becomes its new key (with a warning), a retired key is
    rejected, and so is the name of a credential the section's plugin
    declares (``github.token``, as doctor and its variable spell it), which
    no file holds; bare keys and unknown sections pass through untouched so
    the schema reports them.
    """

    sections: Mapping[str, RootSectionScope]

    def resolve_key(self, key: str) -> str:
        """Map a user key to the concrete config key without implicit expansion."""
        first, rest = _split_first(key)
        if rest is None:
            # Bare keys never expand to a plugin section at the root.
            return key
        scope = self.sections.get(first)
        if scope is None:
            return key
        if rest in scope.mappings.readable:
            target = scope.mappings.readable[rest]
            if not _warned_from_file(first, rest):
                use = KeyUse(rest, target, "renamed", removed_in=scope.mappings.removed_in[rest])
                notify_use(use, section=first, old=key, new=f"{first}.{target}")
            return f"{first}.{target}"
        if rest in scope.mappings.deleted:
            note = scope.mappings.deleted[rest].reason()
            raise ConfigError(
                f"setting not found: {key!r} ({note})",
                category="not_found",
                hint=run_hint(Migrate.spelled()),
            )
        if rest in scope.mappings.retired:
            new = f"{first}.{scope.mappings.migratable[rest]}"
            raise ConfigError(
                f"setting not found: {key!r} (retired; now {new})",
                category="not_found",
                hint=run_hint(Migrate.spelled()),
            )
        if rest not in scope.fields:
            _refuse_credential(first, rest)
        return key


def _refuse_credential(section: str, name: str) -> None:
    """Refuse ``section.name`` when it names a credential ``section``'s plugin declares."""
    from untaped.sdk.network.credentials import declared_credentials  # noqa: PLC0415

    for credential in declared_credentials(section):
        if credential.name == name:
            raise ConfigError(
                f"{credential.qualified} is not a setting: the {credential.label} is never "
                "kept in config.yml",
                category="not_found",
                hint=f"{run_hint(credential.login_line())} to store it",
            )


def _warned_from_file(section: str, old: str) -> bool:
    """Warn about ``old`` as reading ``config.yml`` does, migrate hint included, if one has it.

    Reading the file warns about the same key under the same memory, so a
    command that names an old key the file also has warns once.
    """
    try:
        resolved = active_settings_layout().resolve(read_config_dict())
    except ConfigError:
        return False
    for sections in resolved.uses.values():
        for use in sections.get(section, ()):
            if use.old == old:
                notify_config_key(use, section=section)
                return True
    return False


def _split_first(key: str) -> tuple[str, str | None]:
    first, sep, rest = key.partition(".")
    return first, rest if sep else None


def section_scopes(result: CompositionResult) -> dict[str, RootSectionScope]:
    """Build the root resolution scopes of every composed plugin, core's included."""
    models = {plugin.name: settings_model(plugin) for plugin in result.plugins}
    return {
        name: RootSectionScope(mappings=key_mappings(model), fields=frozenset(model.model_fields))
        for name, model in models.items()
    }


def _context() -> RootConfigContext:
    """The key-resolution rule for this run's composition: core's section and each plugin's."""
    # Lazy: bootstrap is the CLI's root and imports this module.
    from untaped.runtime.bootstrap import composition  # noqa: PLC0415

    return RootConfigContext(sections=section_scopes(composition()))


class List(Command[CoreSettings]):
    """List the settings of every installed plugin and untaped's own, as this run reads them.

    A table lists stable settings, then experimental ones, then deprecated
    ones set somewhere (every one with --deprecated). Secrets show as ***
    unless --show-secrets.

    Examples:
        $ untaped config list
        $ untaped config list --all-profiles -f json
    """

    show_secrets: bool = Field(False, description="Reveal secret values instead of ***.")
    all_profiles: bool = Field(
        False, description="One row per profile and key instead of the resolved view."
    )
    output: Output[Setting]

    def run(self) -> Iterator[Setting]:
        repo = SettingsFileRepository()
        if self.all_profiles:
            entries = ListAllProfilesSettings(repo)(reveal_secrets=self.show_secrets)
        else:
            list_settings = ListSettings(repo)
            entries = list_settings(reveal_secrets=self.show_secrets)
            for error in list_settings.errors.values():
                # The error already names the section (or env var) and file.
                self.ctx.diag.warning(f"{error} (its keys show unvalidated values)")
        fmt = self.output.format
        if fmt == "table" and self.output.requested != ["?"]:
            _emit_split_tables(entries, columns=self.output.requested)
            return
        human = fmt in ("table", "raw")
        yield from (setting_entry_row(entry, human=human) for entry in entries)


_GET_COLUMNS = (key(Setting).key, key(Setting).value, key(Setting).default, key(Setting).source)


class Get(Command[CoreSettings]):
    """Print one setting's value as this run reads it.

    Raw output is the value alone (nothing when unset; a mapping or list as
    JSON); other formats give its default and where it came from.

    Examples:
        $ untaped config get untaped.http.timeout_seconds
        $ untaped config get untaped.http.timeout_seconds -f json
    """

    key: Positional[str] = Field(description="The setting's full key (section.key).")
    show_secrets: bool = Field(False, description="Reveal a secret value instead of ***.")
    output: Output[Setting] = Output(
        format="raw",
        columns=_GET_COLUMNS,
        render={"raw": lambda row: _value(row)},
    )

    def run(self) -> Setting:
        entry = GetSetting(SettingsFileRepository())(
            _context().resolve_key(self.key), reveal_secrets=self.show_secrets
        )
        return setting_entry_row(entry, human=self.output.format in ("table", "raw"))


def _value(row: Setting) -> str | None:
    return None if row.value is None else str(row.value)


_PROJECT = (
    "Write the current project's .untaped/config.yml instead of a profile; "
    "a secret, a command or a setting only the home holds is refused."
)


def _repository(project: bool) -> SettingsFileRepository:
    """The settings file a write changes: the current project's with ``--project``."""
    if not project:
        return SettingsFileRepository()
    if flag_pick():
        raise UsageError(
            "--project writes the project's file, and --profile names a profile; pick one",
            hint="leave out --profile to write the project's .untaped/config.yml",
        )
    here = current_project()
    _refuse_ignored(here.root)
    return SettingsFileRepository(project=here)


def _refuse_ignored(root: Path) -> None:
    """Refuse (exit 4) a write to a project file runs here would ignore."""
    from untaped.runtime.folder_layer import project_config_path, untrusted  # noqa: PLC0415
    from untaped.sdk.projects import recorded_here, recording_hint  # noqa: PLC0415

    file = project_config_path(root)
    reason = recorded_here(root)
    if reason is not None:
        raise ConfigError(
            f"runs here would ignore {shown_path(file)}: {reason}", hint=recording_hint(root)
        )
    why = untrusted(file)
    if why is not None:
        paths = " ".join(str(path) for path in (file, file.parent) if path.exists())
        raise ConfigError(
            f"runs here would ignore {shown_path(file)}: {why}",
            hint=f"make it yours and writable by you alone: `chmod go-w {paths}`",
        )


@contextmanager
def _stranded_logins(key: str, *, checked: bool) -> Iterator[list[str]]:
    """Warn, after the block's write, about each stored credential it left answering nothing.

    The block appends the profile it wrote to. A write to the base also
    names each other profile that inherits the changed key and is left the
    same way. A project's own file is not ``checked``: settings it chose
    get no credential stored at all (:func:`_project_login_notes`).
    """
    from untaped.core.config.stored_logins import (  # noqa: PLC0415
        answers,
        answers_elsewhere,
        left_behind,
        left_behind_elsewhere,
    )

    section = key.partition(".")[0]
    target = write_target()
    before = answers(section, target) if checked else {}
    elsewhere = answers_elsewhere(section, target) if checked else {}
    wrote: list[str] = []
    yield wrote
    if wrote != [target]:
        return
    if before:
        print_notes(left_behind(section, target, before))
    for notes in left_behind_elsewhere(section, elsewhere).values():
        print_notes(notes)


_PICKED_BY = {"env": "UNTAPED_PROFILE", "project": "this project's pick"}


def _pick_notes(repo: SettingsFileRepository, outcome: SettingOutcome) -> tuple[Note, ...]:
    """A line when a write to the base may have been meant for a profile this run picks.

    ``UNTAPED_PROFILE`` and a project pick what a run reads, never where it
    writes, so a plain write changes the base under every profile: the line
    names the command that writes the top pick alone, without the value,
    which may be a secret. A plain unset gets it only while a picked profile
    still sets the key. A write that names its profile, a project's file, a
    dry run and a write that changed nothing get none.
    """
    picks = current_pick()
    if outcome.profile != DEFAULT_PROFILE or not picks:
        return ()
    key = outcome.key
    if outcome.action == "deleted":
        holder = repo.provenance().get(repo.descriptor(key).path)
        if holder not in {pick.name for pick in picks}:
            return ()
        line = shlex.join(command_argv(Unset.spelled(key), profile=str(holder)))
        return (("info", f"to remove it from profile {holder} too, {run_hint(line)}"),)
    if outcome.action != "updated":
        return ()
    names = [pick.name for pick in picks]
    sources = {pick.source for pick in picks}
    by = f" ({_PICKED_BY[sources.pop()]})" if len(sources) == 1 else ""
    whom = f"profile {names[0]}" if len(names) == 1 else f"profiles {', '.join(names)}"
    line = shlex.join(command_argv(Set.spelled(key, "VALUE"), profile=names[-1]))
    return (
        (
            "info",
            f"this wrote the base, which every profile reads, and this run picks {whom}{by}: "
            f"to set it in {names[-1]} alone, {run_hint(line)}",
        ),
    )


def _project_login_notes(repo: SettingsFileRepository, outcome: SettingOutcome) -> tuple[Note, ...]:
    """A warning when a project's file now sets part of what a credential is stored for.

    A credential is never stored, nor read from a variable, for settings a
    project's own file chose, so ``auth login`` is refused from then on: the
    write that causes it says so, and what to do instead.
    """
    from untaped.sdk.network.credentials import (  # noqa: PLC0415 - only after such a write
        declared_credentials,
        key_fields,
        project_file,
    )

    key = outcome.key
    section, _, rest = key.partition(".")
    model = repo.section_model(section)
    if outcome.action != "updated" or model is None:
        return ()
    path = tuple(rest.split("."))
    chosen = {
        key_class
        for field, key_class in key_fields(model)
        if path[: len(field)] == field and len(path) > len(field)
    }
    return tuple(
        (
            "warning",
            f"{project_file(outcome.profile)} now sets {key}, and untaped stores no "
            f"{credential.label} for settings a project's file chose (it uses only one already "
            f"stored for them): to log in here, set {key} in a profile the project picks instead",
        )
        for credential in declared_credentials(section)
        if credential.key in chosen
    )


class Set(Command[CoreSettings]):
    """Set one setting in the profile --profile names, else the base.

    With --project, set it in the current project's .untaped/config.yml,
    which every run inside the project reads above its picked profiles.
    The value is checked against the setting's type before anything is
    written; --prompt asks for it by type, --stdin reads it. A list or a
    map is written as JSON, and one entry of a map can be set by its own key.

    Examples:
        $ untaped config set untaped.http.timeout_seconds 60
        $ printf %s "$URL" | untaped config set PLUGIN.server.url --stdin
        $ untaped config set untaped.http.timeout_seconds 90 --project
        $ untaped config set PLUGIN.KEY '["acme", "globex"]'
        $ untaped config set untaped.ui.symbols '{"success": "OK", "error": "XX"}'
        $ untaped config set untaped.ui.symbols.success OK
    """

    key: Positional[str] = Field(description="The setting's full key (section.key).")
    value: Positional[str | None] = Field(None, description="The new value, checked for its type.")
    stdin: bool = Field(False, description="Read the value from stdin.")
    prompt: bool = Field(False, description="Ask for the value, by the setting's type.")
    project: bool = Field(False, description=_PROJECT)
    dry_run: DryRun
    output: Output[SettingOutcome]

    def run(self) -> SettingOutcome:
        ctx = _context()
        repo = _repository(self.project)
        resolved = ctx.resolve_key(self.key)
        value = resolve_set_value(
            resolved, self.value, stdin=self.stdin, prompt=self.prompt, repo=repo
        )
        _warn_deprecated_setting(ctx, resolved)
        with _stranded_logins(resolved, checked=not (self.project or self.dry_run)) as stranded:
            change = SetSetting(repo)(resolved, value, dry_run=bool(self.dry_run))
            print_notes((*change.notes, *_pick_notes(repo, change.outcome)))
            if self.project:
                print_notes(_project_login_notes(repo, change.outcome))
            stranded.append(change.outcome.profile)
        return change.outcome


class Unset(Command[CoreSettings]):
    """Remove one setting from the profile --profile names, else the base.

    With --project, remove it from the current project's .untaped/config.yml.

    Examples:
        $ untaped config unset untaped.http.timeout_seconds
        $ untaped config unset untaped.http.timeout_seconds --project
    """

    key: Positional[str] = Field(description="The setting's full key (section.key).")
    project: bool = Field(
        False, description="Remove it from the current project's .untaped/config.yml."
    )
    dry_run: DryRun
    output: Output[SettingOutcome]

    def run(self) -> SettingOutcome:
        resolved = _context().resolve_key(self.key)
        with _stranded_logins(resolved, checked=not (self.project or self.dry_run)) as stranded:
            repo = _repository(self.project)
            change = UnsetSetting(repo)(resolved, dry_run=bool(self.dry_run))
            print_notes((*change.notes, *_pick_notes(repo, change.outcome)))
            stranded.append(change.outcome.profile)
        return change.outcome


class Migrate(Command[CoreSettings]):
    """Give renamed and retired keys their new names.

    A key also set under its new name (or a closer old name) in the same
    profile is dropped. A deleted key is removed, and the preview prints
    the value it held so you can carry it over (a secret as ***: read it
    in the file first). Environment variables are not changed.

    Examples:
        $ untaped config migrate --dry-run
        $ untaped config migrate
    """

    dry_run: DryRun
    output: Output[ConfigMigrationOutcome]

    def run(self) -> Iterator[ConfigMigrationOutcome]:
        keys = SettingsFileRepository().migrate_keys(dry_run=bool(self.dry_run))
        rows = [{**row, "action": "planned"} for row in keys] if self.dry_run else keys
        diag = self.ctx.diag
        if not rows:
            diag.info("no renamed, retired or deleted keys in the config")
        else:
            others = _other_readers()
            summary = _migration_summary(keys, past=not self.dry_run)
            if self.dry_run:
                diag.info(f"would {summary}")
            else:
                diag.success(summary)
            if others:
                diag.warning(others)
        yield from (ConfigMigrationOutcome.model_validate(row) for row in rows)


class Edit(Command[CoreSettings]):
    """Open ~/.untaped/config.yml in $VISUAL or $EDITOR; it is checked before it is saved.

    $UNTAPED_HOME moves the file: it is the config.yml of that folder.

    Examples:
        $ untaped config edit
    """

    def run(self) -> None:
        run_config_editor()


class Config(Group):
    """Inspect and change the settings in ~/.untaped/config.yml.

    $UNTAPED_HOME moves the file: it is the config.yml of that folder.
    """

    commands = (List, Get, Set, Unset, Migrate, Edit)


_STABLE_COLUMNS = tuple(column for column in default_columns(Setting) if column != "note")


def _emit_split_tables(entries: list[SettingEntry], *, columns: list[str] | None) -> None:
    """Print the stable settings, then the experimental ones, then the deprecated ones.

    A deprecated setting at its default is left out unless ``--deprecated``;
    set in a file or the environment it is listed, as is every setting read
    through an old spelling (whatever its stability, so the deprecated
    spelling is never missed). Each table has its own columns, so
    ``untaped.ui.hide_empty_columns`` and ``--columns`` apply per table, and only the
    deprecated table carries ``note``.
    """
    stable: list[SettingEntry] = []
    experimental: list[SettingEntry] = []
    deprecated: list[SettingEntry] = []
    for entry in entries:
        if entry.note is not None or (entry.stability == "deprecated" and _shown(entry)):
            deprecated.append(entry)
        elif entry.stability == "experimental":
            experimental.append(entry)
        elif entry.stability == "stable":
            stable.append(entry)
    tables = [
        (None, stable, _STABLE_COLUMNS),
        ("Experimental", experimental, _STABLE_COLUMNS),
        ("Deprecated", deprecated, default_columns(Setting)),
    ]
    present = [table for table in tables if table[1]] or tables[:1]
    for index, (heading, group, table_columns) in enumerate(present):
        if index:
            echo()
        if heading is not None:
            echo(heading)
        emit(
            [setting_entry_row(entry, human=True) for entry in group],
            fmt="table",
            columns=columns,
            table_columns=table_columns,
        )


def _shown(entry: SettingEntry) -> bool:
    """Whether a deprecated setting is listed: set somewhere, or ``--deprecated``."""
    return entry.source.kind in ("project", "profile", "env") or show_deprecated()


def _warn_deprecated_setting(ctx: RootConfigContext, key: str) -> None:
    """Warn that ``key`` is a deprecated setting, as reading it from ``config.yml`` does."""
    section, rest = _split_first(key)
    scope = ctx.sections.get(section)
    if rest is not None and scope is not None and rest in scope.mappings.deprecated:
        setting = scope.mappings.deprecated[rest]
        use = KeyUse(
            rest, rest, "deprecated", message=setting.replacement, removed_in=setting.removed_in
        )
        notify_use(use, section=section, old=key, new=key)


def _other_readers() -> str:
    """Who else may still read the old keys, as one sentence; ``""`` when nobody."""
    from untaped.sdk.storage._refs import others_text  # noqa: PLC0415 - reads refs/ only here

    others = others_text()
    if not others:
        return ""
    return (
        f"other untaped installs here may still read the old keys ({others}): "
        "migrate once every install is upgraded"
    )


def _migration_summary(rows: list[dict[str, str]], *, past: bool) -> str:
    """``rename 2 keys, delete 1``: the counts of each action, nouns first."""
    counts = Counter(row["action"] for row in rows)
    verbs = (("renamed", "rename"), ("dropped", "drop"), ("deleted", "delete"))
    parts = [(done if past else do, counts[done]) for done, do in verbs if counts[done]]
    first, *rest = parts
    return ", ".join(
        [f"{first[0]} {plural(first[1], 'key')}", *(f"{verb} {n}" for verb, n in rest)]
    )


__all__ = ["Config", "RootConfigContext", "RootSectionScope", "section_scopes"]
