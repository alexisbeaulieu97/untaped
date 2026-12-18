"""Settings-file adapter wiring schema introspection + YAML I/O + env detection together.

Scope (profile) awareness goes through the settings layout: every write —
including ``http``/``ui``, which are ordinary per-profile settings now — lands
in ``profiles.<target>``, or, for a repository made for a project, at the top
of the project's ``.untaped/config.yml``.
"""

from __future__ import annotations

import copy
import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import yaml
from pydantic import BaseModel, SecretStr, TypeAdapter, ValidationError
from pydantic_core import ErrorDetails, to_jsonable_python

from untaped.core.config.models import OldSpelling, Typed
from untaped.core.config.ports import Update
from untaped.core.settings import NAME, CoreSettings
from untaped.runtime.config_file import (
    mutate_config,
    read_config_dict,
    set_at_path,
    unset_at_path,
)
from untaped.runtime.config_read import load_config_yaml, load_project_config
from untaped.runtime.folder_layer import project_config_path
from untaped.runtime.profile_resolver import (
    DEFAULT_PROFILE,
    profile_entries,
    profile_path,
    write_target,
)
from untaped.runtime.section_models import model_sections
from untaped.runtime.settings import (
    CorePart,
    Settings,
    active_settings_layout,
    get_settings_model,
    load_core_part,
    load_settings_section,
    resolve_config_path,
    section_stabilities,
    validate_core_part,
    validate_settings_section,
)
from untaped.runtime.settings_env import env_var_name, env_var_setting
from untaped.runtime.settings_layout import ResolvedConfig, folder_refusal, profile_refusal
from untaped.runtime.stability_marks import setting_mark
from untaped.runtime.yaml_roundtrip import KeyRename, same_data
from untaped.sdk._keys import map_value_type, model_in
from untaped.sdk._schema import (
    EMPTY_PATH,
    EntryNameError,
    FieldDescriptor,
    find_descriptor,
    walk_settings,
)
from untaped.sdk.errors import ConfigError, validation_issue
from untaped.sdk.health.deprecated_keys import (
    apply_move,
    key_mappings,
    migration_moves,
    old_spellings,
    profile_sections,
    read_spelling,
)
from untaped.sdk.marks import Stability
from untaped.sdk.network.credentials import FOLDER_SOURCE_PREFIX
from untaped.sdk.words import not_found, run_hint

if TYPE_CHECKING:
    from untaped.sdk.projects import Project

SpellingRemoved = Callable[[str], None]
"""Called with each old spelling ``config set``/``unset`` removes (``section.key``)."""


class SettingsFileRepository:
    """Single concrete adapter for everything ``config`` needs.

    Reads and writes validate only the section a key belongs to, so one
    invalid value elsewhere in the file never blocks inspecting or repairing
    the rest of the config through the CLI.
    """

    def __init__(
        self, settings_cls: type[Settings] | None = None, *, project: Project | None = None
    ) -> None:
        self._settings_cls = settings_cls
        self._project = project
        self._descriptors: list[FieldDescriptor] | None = None
        self._walked: dict[tuple[str, ...], FieldDescriptor] = {}
        self._sections: dict[str, Any] = {}
        self._resolved: ResolvedConfig | None = None

    def written_file(self) -> Path:
        """The file a write changes: the project's ``config.yml``, else the home's."""
        if self._project is not None:
            return project_config_path(self._project.root)
        return resolve_config_path()

    def _write_target(
        self, data: dict[str, Any], profile: str | None
    ) -> tuple[dict[str, Any], str]:
        """The mapping a write lands in and its name: the project's file, or a profile's."""
        if self._project is None:
            return active_settings_layout().write_profile(data, profile)
        return data, f"{FOLDER_SOURCE_PREFIX}{self._project.name}"

    def _mutate(self, apply: Callable[[dict[str, Any]], None], *, dry_run: bool) -> None:
        """Apply a mutation to the written file, or to an in-memory copy for a dry run."""
        target = self.written_file()
        load = load_config_yaml if self._project is None else load_project_config
        if dry_run:
            apply(load(target))
        else:
            mutate_config(apply, target, load=load)

    def descriptors(self) -> list[FieldDescriptor]:
        if self._descriptors is None:
            self._descriptors = walk_settings(self._profile_model(), include_collections=True)
            self._walked = {each.path: each for each in self._descriptors}
        return self._descriptors

    def descriptor(self, key: str) -> FieldDescriptor:
        descriptors = self.descriptors()
        try:
            descriptor = find_descriptor(descriptors, key)
        except EntryNameError as exc:
            raise ConfigError(str(exc), category="usage") from exc
        if descriptor is None:
            from untaped.sdk._near import with_guess  # noqa: PLC0415 - errors only

            like, known = _like_and_known(key, [d.key for d in descriptors])
            whole = _plain_map_above(descriptors, key)
            raise ConfigError(
                with_guess(not_found("setting", key), like, known),
                category="not_found",
                hint=None
                if whole is None
                else f"an entry whose name holds a dot is reached only through the map {whole}",
            )
        return descriptor

    def setting_value(self, descriptor: FieldDescriptor) -> Any:
        """Effective (env ⤥ profile ⤥ default) value of one leaf.

        Validates only the leaf's section (a part of core's, for ``untaped.*``);
        raises ``ConfigError`` when it is invalid.
        """
        value = _child(self.holder_value(descriptor), descriptor.path[-1])
        declared = self._declared(descriptor)
        choices = declared.choices
        if value is None and choices is not None and descriptor.path[:-1] == declared.path:
            # An entry a map's declared names give a default (a theme's symbol).
            defaults = choices.defaults
            if defaults is not None:
                value = defaults(self.holder_value(declared)).get(descriptor.path[-1])
        return value

    def holder_value(self, descriptor: FieldDescriptor) -> Any:
        """The validated value that holds one leaf: its section, a model in it, or a map.

        Raises ``ConfigError`` when the leaf's section is invalid.
        """
        part = _core_part(descriptor.path)
        loaded = self.validated_with(descriptor)
        if loaded not in self._sections:
            self._sections[loaded] = (
                load_settings_section(descriptor.path[0], self._settings_cls)
                if part is None
                else load_core_part(part)
            )
        cursor: Any = self._sections[loaded]
        for segment in descriptor.path[len(loaded.split(".")) : -1]:
            cursor = _child(cursor, segment)
        return cursor

    def validated_with(self, descriptor: FieldDescriptor) -> str:
        """What is validated with the leaf: its section, or its part of core's (``untaped.ui``)."""
        depth = 1 if _core_part(descriptor.path) is None else 2
        return ".".join(descriptor.path[:depth])

    def raw_setting_value(self, descriptor: FieldDescriptor) -> Any:
        """Unvalidated effective value of one leaf (env string wins over YAML)."""
        env_value = self.env_value_for(descriptor)
        if env_value is not None:
            return env_value
        cursor: Any = active_settings_layout().effective(self.yaml_dict())
        for segment in descriptor.path:
            if not isinstance(cursor, dict) or segment not in cursor:
                return None
            cursor = cursor[segment]
        return cursor

    def yaml_dict(self) -> dict[str, Any]:
        """The raw, unmerged YAML dict (top-level)."""
        return read_config_dict()

    def provenance(self) -> dict[tuple[str, ...], str]:
        """Map every leaf path that came from YAML to its supplying scope."""
        try:
            return active_settings_layout().provenance(self.yaml_dict())
        except ConfigError:
            return {}

    def profile_names(self) -> list[str]:
        return active_settings_layout().profile_names(self.yaml_dict())

    def profile_data(self, name: str) -> dict[str, Any] | None:
        return active_settings_layout().profile_data(self.yaml_dict(), name)

    def env_var_for(self, descriptor: FieldDescriptor) -> str:
        return env_var_name(descriptor.path)

    def env_value_for(self, descriptor: FieldDescriptor) -> str | None:
        name = self.env_var_supplying(descriptor)
        return None if name is None else os.environ.get(name)

    def env_var_setting(self, path: tuple[str, ...]) -> str | None:
        """The set variable that supplies the leaf at ``path`` (deeper than a field)."""
        return env_var_setting(path)

    def inherited_value(self, descriptor: FieldDescriptor, profile: str) -> Any:
        """``descriptor``'s value as ``profile`` inherits it from the profiles beneath it."""
        return _at_path(
            active_settings_layout().inherited(self.yaml_dict(), profile), descriptor.path
        )

    def env_var_supplying(self, descriptor: FieldDescriptor) -> str | None:
        """The set ``UNTAPED_*`` variable for ``descriptor``: its own, else an old spelling's."""
        found = self._env_spelling(descriptor)
        return None if found is None else found[0]

    def _env_spelling(self, descriptor: FieldDescriptor) -> tuple[str, str | None] | None:
        """The set variable for ``descriptor`` and the old key it spells (``None``: its own)."""
        names: list[tuple[str, str | None]] = [(self.env_var_for(descriptor), None)]
        names += [(env_var_name(old), ".".join(old[1:])) for old in self._read_paths(descriptor)]
        return next((found for found in names if found[0] in os.environ), None)

    def _resolve(self) -> ResolvedConfig:
        """The layered profiles with the old keys they used (read once per repository)."""
        if self._resolved is None:
            try:
                self._resolved = active_settings_layout().resolve(
                    self.yaml_dict(), sections=self._section_models()
                )
            except ConfigError:
                self._resolved = ResolvedConfig({}, {}, {})
        return self._resolved

    def section_model(self, section: str) -> type[BaseModel] | None:
        """The settings model of ``section``, if it is one."""
        return self._section_models().get(section)

    def mark(self, descriptor: FieldDescriptor) -> Stability | None:
        """The effective stability mark of ``descriptor``: its own, else its plugin's.

        A map entry, or a setting inside one, has the map setting's mark.
        """
        return setting_mark(
            self._declared(descriptor).key,
            sections=self._section_models(),
            section_stability=section_stabilities(),
        )

    def _declared(self, descriptor: FieldDescriptor) -> FieldDescriptor:
        """The setting a settings model declares that holds ``descriptor``: it, or its map."""
        self.descriptors()
        walked = self._walked
        for depth in range(len(descriptor.path), 0, -1):
            found = walked.get(descriptor.path[:depth])
            if found is not None:
                return found
        return descriptor

    def deprecated_source(self, descriptor: FieldDescriptor) -> OldSpelling | None:
        """The old key or variable that supplied ``descriptor``'s value, if any.

        The environment wins, as it does for the value; otherwise only the
        profile whose layer won counts.
        """
        section, key = descriptor.path[0], _relative(descriptor)
        model = self.section_model(section)
        env = self._env_spelling(descriptor)
        if env is not None:
            name, old = env
            if old is None or model is None:
                return None
            return OldSpelling(name, key_mappings(model).removed_in.get(old), section)
        if model is None or not key_mappings(model):
            return None
        resolved = self._resolve()
        profile = resolved.provenance.get(descriptor.path)
        for use in resolved.uses.get(profile or "", {}).get(section, ()):
            if use.kind == "renamed" and use.new == key:
                return OldSpelling(f"{section}.{use.old}", use.removed_in, section)
        return None

    def update_value(
        self,
        key: str,
        update: Update,
        *,
        profile: str | None = None,
        dry_run: bool = False,
        on_spelling_removed: SpellingRemoved | None = None,
        on_unchanged: Callable[[str], None] | None = None,
    ) -> str:
        """Read-modify-write ``key`` in the target profile under one config lock.

        ``update(target, current)`` receives the target profile's name and
        the key's raw value in that profile's own data (``None`` when unset),
        and returns the raw string to store (or a :class:`Typed` value, validated
        as Python data) or ``None`` to remove the key. The string is validated
        against the leaf's annotation (lax mode: ``true``/``no`` for bools,
        numbers, literals, paths); string and secret
        fields keep the exact input. Only the key's own section is
        re-validated, so an unrelated invalid section never blocks a repair,
        and only an error the write introduces refuses it: a section that
        was already invalid is repaired one key at a time.
        It runs inside the locked mutation, so a concurrent writer's change is
        never replaced from a stale read; raise from it to abort without
        writing. Returns the target profile name.

        A value stored under an old spelling of the key counts as the key's
        own; writing or removing the key removes every old spelling in the
        target profile, each reported to ``on_spelling_removed``. For an entry
        of a map, those are the map's. Removing a key or entry that isn't set
        (no run reads it from the target, not even as null) leaves what runs
        read alone and removes only its retired spellings, so ``config
        migrate`` can't bring the value back.
        A write that changes nothing in the file, such as a value it already
        holds, is reported to ``on_unchanged``; when no key changes, the file
        is left exactly as it was.
        """
        return self.update_values(
            {key: update},
            profile=profile,
            dry_run=dry_run,
            on_spelling_removed=on_spelling_removed,
            on_unchanged=on_unchanged,
        )

    def update_values(
        self,
        updates: Mapping[str, Update],
        *,
        profile: str | None = None,
        dry_run: bool = False,
        on_spelling_removed: SpellingRemoved | None = None,
        on_unchanged: Callable[[str], None] | None = None,
        plugin_write: bool = False,
    ) -> str:
        """:meth:`update_value` for several keys as one change, under one config lock.

        Every ``update`` runs first, then each key's section is validated with
        all of them in place, so keys that are only valid together (a server's
        URL and its TLS setting) are written together; one refused value or
        one raising ``update`` writes nothing. ``plugin_write`` is a plugin's
        own write: it names no place, so a key no profile may set goes to the
        base instead of being refused, and it was planned for a valid
        section, so any error the section has by now refuses it, not only
        one the write introduces. Each key whose write changed nothing in the file is reported to
        ``on_unchanged``; a removal of nothing is not validated either. Returns
        the profile the other keys land in.
        """
        descriptors = {key: self.descriptor(key) for key in updates}
        typed_in: set[str] = set()  # keys given as text, as ``config set`` takes them
        based = {
            key
            for key, descriptor in descriptors.items()
            if plugin_write and self._project is None and profile_refusal(descriptor)
        }
        resolved: str | None = None

        for key, descriptor in descriptors.items():
            self._check_writable(descriptor, DEFAULT_PROFILE if key in based else profile)

        def _apply(data: dict[str, Any]) -> None:
            nonlocal resolved
            initial = copy.deepcopy(data)
            target_data, written = self._write_target(data, profile)
            resolved = written
            untouched: set[str] = set()
            removed_nothing: set[str] = set()
            targets = {
                key: (data, DEFAULT_PROFILE) if key in based else (target_data, written)
                for key in updates
            }
            for key, update in updates.items():
                descriptor = descriptors[key]
                where, name = targets[key]
                raw_value = update(name, self._own(where, descriptor))
                if isinstance(raw_value, str):
                    typed_in.add(key)
                value = None if raw_value is None else _stored(key, descriptor, raw_value)
                before = copy.deepcopy(data)
                self._write(where, descriptor, value, on_spelling_removed, remove=raw_value is None)
                if same_data(data, before):
                    untouched.add(key)
                    if raw_value is None:
                        removed_nothing.add(key)
                    if on_unchanged is not None:
                        on_unchanged(key)
            for key, descriptor in descriptors.items():
                if key in removed_nothing:
                    continue  # a removal that changed nothing has nothing to validate or blame
                # A key sent to the base is read under the profile the others land in too.
                for reader in dict.fromkeys((targets[key][1], written)):
                    introduced = (
                        self._section_errors(data, descriptor, profile=reader)
                        if plugin_write
                        else self._introduced(
                            initial, data, descriptor, profile=reader, written=descriptors.values()
                        )
                    )
                    if not introduced:
                        continue
                    blamed = _blamed(descriptors, introduced[0]) or key
                    read = "" if reader == targets[key][1] else f" (as profile {reader} reads it)"
                    given = not plugin_write and not read and blamed in typed_in
                    raise _refused(
                        blamed,
                        descriptors.get(blamed, descriptor),
                        introduced[0],
                        read=read,
                        category="usage" if given else "invalid",
                    )
            _keep_empty_profile(data, initial, written)

        self._mutate(_apply, dry_run=dry_run)
        # ``_mutate`` always runs ``_apply``, which sets ``resolved`` from
        # ``_write_target`` (always a name).
        assert resolved is not None
        return resolved

    def coerced(self, key: str, raw_value: str) -> Any:
        """``raw_value`` (as ``config set`` takes it) as the value a write would store."""
        return _coerce_value(key, self.descriptor(key), raw_value)

    def typed(self, key: str, value: object) -> Any:
        """A plugin's own Python ``value`` as the value a write would store."""
        return _typed_value(key, self.descriptor(key), value)

    def own_value(self, key: str, *, profile: str | None = None) -> Any:
        """``key``'s raw value in ``profile``'s own data, as :meth:`update_value` passes it.

        ``profile`` defaults to the one a write targets (the project's file, for
        a repository made for one); ``None`` when the key (or the profile) is
        not set.
        """
        descriptor = self.descriptor(key)
        if self._project is not None and profile is None:
            return self._own(load_project_config(self.written_file()), descriptor)
        name = profile or write_target()
        return self._own(self.profile_data(name) or {}, descriptor)

    def _write(
        self,
        data: dict[str, Any],
        descriptor: FieldDescriptor,
        value: Any,
        report: SpellingRemoved | None,
        *,
        remove: bool,
    ) -> None:
        """Set ``descriptor`` to ``value`` in one profile's ``data``, or remove it.

        Then every old spelling no run reads any more goes, each reported to
        ``report``: the key's own, or for an entry of a map (or a setting
        inside one) the map's, as the map's name now wins over all of them.
        Removing what a run doesn't read (:meth:`_is_set`) leaves what runs
        read alone and removes only the retired spellings, which ``config
        migrate`` would otherwise bring back.
        """
        declared = self._declared(descriptor)
        if remove and not self._is_set(data, descriptor):
            read = self._read_paths(declared)
            retired = [old for old in self._old_paths(declared) if old not in read]
            _remove_spellings(data, retired, report)
            return
        self._carry_old_map(data, descriptor, report)
        if remove:
            unset_at_path(data, descriptor.path, keep=descriptor.entry_depth)
        else:
            set_at_path(data, descriptor.path, value)
        _remove_spellings(data, self._old_paths(declared), report)

    def _carry_old_map(
        self, data: dict[str, Any], descriptor: FieldDescriptor, report: SpellingRemoved | None
    ) -> None:
        """Move a map still under an old spelling to its name before one of its entries changes.

        Otherwise the entry would land under the new name, which wins over the
        old one, and the map's other entries would stop being read. Only the
        spelling the reader reads is carried (:meth:`_holder`).
        """
        declared = self._declared(descriptor)
        if declared.path == descriptor.path:
            return
        holder = self._holder(data, declared)
        if holder is None or holder == declared.path:
            return
        value = _at_path(data, holder)
        unset_at_path(data, holder)
        set_at_path(data, declared.path, value)
        if report is not None:
            report(".".join(holder))

    def _is_set(self, data: dict[str, Any], descriptor: FieldDescriptor) -> bool:
        """Whether a run reads ``descriptor`` from one profile's ``data``, even as null.

        Under its name or an old spelling still read; an entry of a map, in
        the map a run reads (:meth:`_holder`). A retired spelling is no one's.
        """
        declared = self._declared(descriptor)
        holder = self._holder(data, declared)
        if holder is None:
            return False
        return _has(_at_path(data, holder), descriptor.path[len(declared.path) :])

    def _own(self, data: dict[str, Any], descriptor: FieldDescriptor) -> Any:
        """The key's raw value in one profile's ``data``, as a run reads it.

        Read from where its setting is read (:meth:`_holder`); an entry of a
        map, from that map. A spelling the reader ignores or no longer reads is
        no one's value, so it is left out.
        """
        declared = self._declared(descriptor)
        holder = self._holder(data, declared)
        if holder is None:
            return None
        return _at_path(data, (*holder, *descriptor.path[len(declared.path) :]))

    def _holder(self, data: dict[str, Any], declared: FieldDescriptor) -> tuple[str, ...] | None:
        """Where a run reads ``declared`` from in one profile's ``data``; ``None``: nowhere.

        The reader's choice (:func:`read_spelling`): its own name when
        present, even as null, else the first old spelling still read.
        """
        section = declared.path[0]
        model = self.section_model(section)
        if model is None:
            # Outside any settings section: no old spellings, only its own path.
            return declared.path if _has(data, declared.path) else None
        section_data = data.get(section)
        if not isinstance(section_data, Mapping):
            return None
        spelled = read_spelling(model, _relative(declared), section_data)
        return None if spelled is None else (section, *spelled.split("."))

    def unset_value(
        self,
        key: str,
        *,
        profile: str | None = None,
        dry_run: bool = False,
        on_spelling_removed: SpellingRemoved | None = None,
        on_left_invalid: Callable[[str, str], None] | None = None,
    ) -> tuple[bool, str]:
        """Remove ``key`` and its old spellings (only the retired ones, when it isn't set).

        Returns ``(removed, target)``; under ``dry_run`` ``removed`` says
        whether it would be removed and nothing is written. An explicit
        ``profile`` the layout cannot satisfy raises ``ConfigError``.
        Removing a key that isn't set in the resolved scope removes only its
        retired spellings; with none, it is a no-op (``removed=False``). Each
        old spelling removed is reported to ``on_spelling_removed``; for an
        entry of a map, those are the map's.

        A removal that leaves its own profile invalid is refused. One from
        the base that leaves a named profile invalid (it only added to what
        the base held) is written, and each such profile is reported to
        ``on_left_invalid`` with the error it now has: no run picks it by
        this write, and its repair may be the next command.
        """
        descriptor = self.descriptor(key)
        removed = False
        resolved: str | None = None

        def _apply(data: dict[str, Any]) -> None:
            nonlocal removed, resolved
            initial = copy.deepcopy(data)
            target_data, resolved = self._write_target(data, profile)
            before = copy.deepcopy(data)
            self._write(target_data, descriptor, None, on_spelling_removed, remove=True)
            if same_data(data, before):
                _keep_empty_profile(data, initial, resolved)
                return
            removed = True
            # Symmetric with ``update_value``: re-validate the key's section so a
            # removal that would leave the scope in a state pydantic would
            # reject surfaces here (with the offending key in the message),
            # not at next-load with an opaque traceback.
            introduced = self._introduced(
                initial, data, descriptor, profile=resolved, written=(descriptor,)
            )
            if introduced:
                raise ConfigError(
                    f"unsetting {key!r} would leave profile {resolved!r} invalid: "
                    f"{validation_issue(introduced[0])}",
                    category="invalid",
                )
            if on_left_invalid is not None and resolved == DEFAULT_PROFILE:
                for name, issue in self._left_invalid(initial, data, descriptor):
                    on_left_invalid(name, issue)

        self._mutate(_apply, dry_run=dry_run)
        # ``_write_target`` (run inside ``_apply``, before the early return) always
        # sets ``resolved`` to a name.
        assert resolved is not None
        return removed, resolved

    def migrate_keys(self, *, dry_run: bool = False) -> list[dict[str, str]]:
        """Rename every renamed or retired key in every profile, under one lock.

        Returns one row per change (``profile``, ``from``, ``to``, ``action``:
        ``renamed``, ``dropped`` or ``deleted``, and ``detail``: for a delete,
        the value the key held, ``***`` for a secret, and why it went);
        ``dry_run`` writes nothing.
        A section the migration leaves empty is removed. Deprecated settings
        and ``state.yml`` are left alone.
        """
        rows: list[dict[str, str]] = []
        renames: list[KeyRename] = []

        def _apply(data: dict[str, Any]) -> None:
            emptied: list[tuple[str, dict[str, Any]]] = []
            for name, section, model, section_data in profile_sections(
                data, self._section_models()
            ):
                had_keys = bool(section_data)
                for move in migration_moves(model, section_data):
                    if not apply_move(section_data, move):
                        continue
                    deleted = move.action == "deleted"
                    held = "***" if move.secret else _shown(move.value)
                    rows.append(
                        {
                            "profile": name,
                            "from": f"{section}.{move.old}",
                            "to": "" if deleted else f"{section}.{move.to}",
                            "action": move.action,
                            "detail": f"was {held}; {move.note}" if deleted else "",
                        }
                    )
                    if move.action == "renamed":
                        base = (*profile_path(name), section)
                        renames.append(
                            ((*base, *move.old.split(".")), (*base, *move.to.split(".")))
                        )
                if had_keys and not section_data:
                    emptied.append((section, section_data))
            # By identity: a profile's YAML key need not be the string ``name``.
            for _, profile, _ in profile_entries(data) if emptied else ():
                for section, section_data in emptied:
                    if isinstance(profile, dict) and profile.get(section) is section_data:
                        del profile[section]

        if dry_run:
            _apply(read_config_dict())
        else:
            mutate_config(_apply, renames=renames)
        return rows

    def _section_models(self) -> dict[str, type[BaseModel]]:
        return model_sections(self._profile_model())

    def _read_paths(self, descriptor: FieldDescriptor) -> list[tuple[str, ...]]:
        """:meth:`_old_paths` a run still reads (renamed, not retired), closest first."""
        model = self.section_model(descriptor.path[0])
        readable = key_mappings(model).readable if model is not None else {}
        return [old for old in self._old_paths(descriptor) if ".".join(old[1:]) in readable]

    def _old_paths(self, descriptor: FieldDescriptor) -> list[tuple[str, ...]]:
        """Absolute paths of every old spelling of ``descriptor``: read ones first, then closest."""
        section = descriptor.path[0]
        model = self.section_model(section)
        if model is None:
            return []
        return [(section, *old.split(".")) for old in old_spellings(model, _relative(descriptor))]

    def _profile_model(self) -> type[Settings]:
        return self._settings_cls or get_settings_model()

    def _introduced(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
        descriptor: FieldDescriptor,
        *,
        profile: str,
        written: Iterable[FieldDescriptor],
    ) -> list[ErrorDetails]:
        """The errors of ``descriptor``'s section in ``after`` that the write is answerable for.

        Those ``before`` did not have, and any inside a ``written`` key, which
        a write never leaves invalid. A write is refused for these alone: an
        error another key already had is that key's to repair, and refusing
        for it would leave a section with two invalid keys beyond repair
        through the CLI.
        """
        found = self._section_errors(after, descriptor, profile=profile)
        if not found:
            return []
        had = {_same(error) for error in self._section_errors(before, descriptor, profile=profile)}
        paths = [each.path for each in written]
        return [
            error
            for error in found
            if _same(error) not in had
            or any(_same(error)[0][: len(path)] == path for path in paths)
        ]

    def _left_invalid(
        self, before: dict[str, Any], after: dict[str, Any], descriptor: FieldDescriptor
    ) -> list[tuple[str, str]]:
        """Each named profile a write to the base leaves invalid, with its first new error.

        A profile that cannot be read at all (it sets what only the base
        may) is doctor's to report, and is left out.
        """
        left: list[tuple[str, str]] = []
        for name in active_settings_layout().profile_names(after):
            if name == DEFAULT_PROFILE:
                continue
            try:
                introduced = self._introduced(before, after, descriptor, profile=name, written=())
            except ConfigError:
                continue
            if introduced:
                left.append((name, validation_issue(introduced[0])))
        return left

    def _section_errors(
        self, data: dict[str, Any], descriptor: FieldDescriptor, *, profile: str
    ) -> list[ErrorDetails]:
        """Every validation error of ``descriptor``'s section as ``profile`` reads ``data``."""
        try:
            self._validate_section(data, descriptor, profile=profile)
        except ValidationError as exc:
            return exc.errors()
        return []

    def _validate_section(
        self, data: dict[str, Any], descriptor: FieldDescriptor, *, profile: str
    ) -> None:
        """Validate the written key's section as ``profile`` would resolve it.

        Merges from the *target* profile's perspective: otherwise an invalid
        value silently lands in a profile this run doesn't pick and only fails
        when a later run picks it. Env overrides are deliberately ignored:
        the file must be valid on its own. A project's file is validated over
        the home's base and the profiles it picks, as a run inside it reads them.
        """
        layout = active_settings_layout()
        if self._project is not None:
            from untaped.runtime.folder_layer import layer_from  # noqa: PLC0415

            layer = layer_from(self._project.root, data)
            effective = layout.project_effective(read_config_dict(), layer)
        else:
            effective = layout.effective(data, profile=profile)
        written = ".".join(descriptor.path)
        part = _core_part(descriptor.path)
        if part is not None:
            validate_core_part(effective, part, written_key=written)
            return
        validate_settings_section(
            effective, descriptor.path[0], self._profile_model(), written_key=written
        )

    def _check_writable(self, descriptor: FieldDescriptor, profile: str | None) -> None:
        """Refuse (exit 2) writing a setting where it may not be set: a project's file, a profile.

        The key and ``--project`` or ``--profile`` are a combination the
        command line refuses, so it is a usage error. Only writing is
        refused: ``config unset`` still removes such a value.
        """
        if self._project is not None:
            # Its map's refusal too: a project's file is refused the whole map when it reads.
            why = folder_refusal(descriptor) or folder_refusal(self._declared(descriptor))
            if why is not None:
                raise ConfigError(
                    f"{descriptor.key} can't be set in {self.written_file()}: {why}",
                    category="usage",
                    hint="leave out --project to set it in the home's config.yml",
                )
            return
        target = profile or write_target()
        why = None if target == DEFAULT_PROFILE else profile_refusal(descriptor)
        if why is not None:
            raise ConfigError(
                f"{descriptor.key} can't be set in profile {target}: {why}",
                category="usage",
                hint="leave out --profile to set it in the base",
                details={"key": descriptor.key, "profile": target},
            )


def _core_part(path: tuple[str, ...]) -> CorePart | None:
    """The part of core's section ``path`` is in: core's parts are read, and written, apart."""
    if len(path) > 2 and path[0] == NAME and path[1] in CoreSettings.model_fields:
        return cast("CorePart", path[1])
    return None


def _relative(descriptor: FieldDescriptor) -> str:
    """``descriptor``'s key within its section (``sweep.parallel``)."""
    return ".".join(descriptor.path[1:])


#: How many keys a "did you mean" names before they are listed as what exists instead.
_OFFERED = 3


def _like_and_known(key: str, keys: list[str]) -> tuple[list[str], list[str]]:
    """What an unknown ``key`` is answered with: the keys it may have meant, and what exists.

    A group of keys (``github.server``) lists the keys under it. Otherwise the
    guess is a near spelling beside it (``github.server.urll``), else the keys
    that end as it does (``timeout_seconds``, or ``github.url`` within github),
    else a near spelling of the whole key; and what exists is the section's
    keys, or the sections when it names none. Keys that end as it does
    are listed as what exists once they are too many to offer.
    """
    from untaped.sdk._near import near  # noqa: PLC0415 - errors only

    under = [each for each in keys if each.startswith(f"{key}.")]
    if under:
        return [], under
    section = key.partition(".")[0]
    in_section = [each for each in keys if each.partition(".")[0] == section]
    known = in_section or sorted({each.partition(".")[0] for each in keys})
    parent, _, leaf = key.rpartition(".")
    beside = {each.rpartition(".")[2]: each for each in keys if each.rpartition(".")[0] == parent}
    like = [beside[name] for name in near(leaf, beside)]
    if like:
        return like, known
    ending = [each for each in in_section or keys if each.endswith(f".{leaf if parent else key}")]
    if len(ending) > _OFFERED:
        return [], ending
    return ending or near(key, keys), known


def _plain_map_above(descriptors: list[FieldDescriptor], key: str) -> str | None:
    """The deepest map of plain values ``key`` goes past by more than one entry name, if any.

    Past such a map, only an entry whose name holds a dot can be meant.
    """
    parts = key.split(".")
    for depth in range(len(parts) - 2, 0, -1):
        try:
            found = find_descriptor(descriptors, ".".join(parts[:depth]))
        except EntryNameError:
            continue
        value = None if found is None else map_value_type(found.annotation)
        if value is not None and model_in(value) is None:
            return ".".join(parts[:depth])
    return None


def _child(value: Any, name: str) -> Any:
    """``value``'s field or map entry ``name``; ``None`` when it has none."""
    if isinstance(value, Mapping):
        return value.get(name)
    return None if value is None else getattr(value, name, None)


def _at_path(data: Any, path: tuple[str, ...]) -> Any:
    for segment in path:
        data = data.get(segment) if isinstance(data, dict) else None
    return data


def _has(data: Any, path: tuple[str, ...]) -> bool:
    """Whether ``path`` is present in ``data``, even as null."""
    for segment in path:
        if not isinstance(data, dict) or segment not in data:
            return False
        data = data[segment]
    return True


def _keep_empty_profile(data: dict[str, Any], initial: dict[str, Any], name: str) -> None:
    """Leave an empty ``name:`` profile (YAML null) as it was when no write landed in it.

    Choosing where a write lands makes it a mapping to write into; a write
    that left it empty changed nothing there, so the file shouldn't either.
    """
    before, after = initial.get("profiles"), data.get("profiles")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return
    if name in before and before[name] is None and after.get(name) == {}:
        after[name] = None


def _remove_spellings(
    data: dict[str, Any], paths: list[tuple[str, ...]], report: SpellingRemoved | None
) -> bool:
    """Remove every path in ``paths`` present in ``data``; ``True`` when any was."""
    removed = False
    for path in paths:
        if unset_at_path(data, path):
            removed = True
            if report is not None:
                report(".".join(path))
    return removed


def _stored(key: str, descriptor: FieldDescriptor, given: str | Typed) -> Any:
    """What a write stores for ``given``: text as ``config set`` takes it, or a typed value."""
    if isinstance(given, Typed):
        return _typed_value(key, descriptor, given.value)
    return _coerce_value(key, descriptor, given)


def _typed_value(key: str, descriptor: FieldDescriptor, value: object) -> Any:
    """Validate a plugin's own Python ``value`` against the setting's type; return its YAML form.

    A model keeps only the fields its caller set, as :func:`_coerce_value`
    keeps a model typed as text.
    """
    adapter: TypeAdapter[Any] = TypeAdapter(descriptor.annotation)
    try:
        validated = adapter.validate_python(value)
    except ValidationError as exc:
        raise _refused(key, descriptor, exc.errors()[0]) from exc
    return _dumped(adapter, validated, descriptor)


def _refused(
    key: str,
    descriptor: FieldDescriptor,
    error: Mapping[str, Any],
    *,
    read: str = "",
    category: Literal["usage", "invalid"] = "invalid",
) -> ConfigError:
    """The error for a value ``key`` refuses: what is wrong and how to write it.

    A value typed on the command line is a usage error (exit 2, as a value
    out of range is); one a plugin passes, or one another profile reads
    wrong, is ``invalid`` (exit 1).
    """
    from untaped.core.config.value_words import plain_issue  # noqa: PLC0415 - only on a refusal

    return ConfigError(
        f"invalid value for {key!r}{read}: {plain_issue(key, descriptor, error)}",
        category=category,
    )


def _coerce_value(key: str, descriptor: FieldDescriptor, raw_value: str) -> Any:
    """Validate a CLI-supplied string against the leaf type; return its YAML form.

    ``str``/``SecretStr`` fields keep the input verbatim (no YAML parsing, so
    ``p4ss #word`` or ``0123`` survive intact). Mapping and list fields parse
    the input as JSON or YAML and replace the whole value (a map entry
    whose value is a model too, without the defaults it fills). Other types
    validate the raw string in pydantic's lax mode and store the JSON-mode
    dump (e.g. a ``Path`` as a string). For those non-string types the
    literal ``null`` stores ``None``; the section validation in ``update_value``
    rejects it when the field is not optional. (``config unset`` removes a
    key instead.) An empty value for a path is refused: it would be stored as
    ``.``, the folder a command happens to run in.
    """
    if descriptor.annotation in (str, SecretStr):
        return raw_value
    if raw_value == "null":
        return None
    adapter: TypeAdapter[Any] = TypeAdapter(descriptor.annotation)
    try:
        if descriptor.is_collection:
            value = adapter.validate_python(_parse_structured(key, raw_value))
        else:
            value = adapter.validate_strings(raw_value)
    except ValidationError as exc:
        raise _refused(key, descriptor, exc.errors()[0], category="usage") from exc
    if isinstance(value, Path) and not raw_value.strip():
        raise ConfigError(
            f"invalid value for {key!r}: {EMPTY_PATH}",
            category="usage",
            hint=f"to remove the setting, {run_hint(f'config unset {key}')}",
        )
    return _dumped(adapter, value, descriptor)


def _dumped(adapter: TypeAdapter[Any], value: Any, descriptor: FieldDescriptor) -> Any:
    """A validated ``value`` as the file holds it."""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    # A model's defaults stay unwritten, as if the value had been typed into the file;
    # a secret inside is written as given (the JSON dump would mask it).
    dumped = adapter.dump_python(value, exclude_unset=descriptor.is_collection)
    return to_jsonable_python(_revealed(dumped))


def _revealed(value: Any) -> Any:
    """``value`` with every ``SecretStr`` inside it replaced by its secret."""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, dict):
        return {key: _revealed(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_revealed(item) for item in value]
    return value


def _parse_structured(key: str, raw_value: str) -> Any:
    """Parse a mapping/list value given as JSON or YAML (JSON is valid YAML)."""
    try:
        return yaml.safe_load(raw_value)
    except yaml.YAMLError as exc:
        problem = getattr(exc, "problem", None) or "not valid JSON or YAML"
        raise ConfigError(f"invalid value for {key!r}: {problem}", category="usage") from exc


def _shown(value: Any) -> str:
    """A deleted key's value as ``config migrate`` prints it: flow YAML on one line."""
    dumped = yaml.safe_dump(value, default_flow_style=True, width=float("inf"))
    return dumped.removesuffix("\n...\n").strip()


def _same(error: ErrorDetails) -> tuple[tuple[str, ...], str, str]:
    """What makes two validation errors the same one: where, which rule, and its message."""
    return tuple(str(part) for part in error["loc"]), error["type"], error["msg"]


def _blamed(descriptors: Mapping[str, FieldDescriptor], error: ErrorDetails) -> str | None:
    """The written key ``error`` is in (the deepest), ``None`` when none is.

    Keys written together are validated together, so one key's section can
    fail on another written key's value.
    """
    loc = tuple(str(part) for part in error["loc"])
    within = [key for key, each in descriptors.items() if loc[: len(each.path)] == each.path]
    return max(within, key=lambda key: len(descriptors[key].path), default=None)
