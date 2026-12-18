"""Core's own doctor checks: what ``untaped doctor`` says about core's config file.

``Core`` holds each :class:`~untaped.sdk.health.DoctorCheck` as an attribute, so its
row is ``untaped.<attribute>`` in kebab case (``untaped.config-permissions``),
run like any plugin's check, whose result names no id. Each reads
the config file itself when it runs; when the file doesn't load, the ``load
config file`` row fails and these report ``not checked``. Rows doctor derives
for every plugin (settings, state, setup, contracts, caches, skills) live in
:mod:`untaped.core.doctor_rows` and :mod:`untaped.core.doctor_stores`.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from untaped.core.commands.config import Migrate
from untaped.runtime.config_file import read_config_dict
from untaped.runtime.profile_resolver import base_sections, profile_entries
from untaped.runtime.settings import (
    get_settings_model,
    load_settings_section,
    profile_section_models,
    resolve_config_path,
)
from untaped.runtime.settings_layout import home_only_set
from untaped.sdk._schema import walk_settings
from untaped.sdk.errors import ConfigError
from untaped.sdk.health.deprecated_keys import key_mappings, scan_keys
from untaped.sdk.health.doctor import DoctorCheck, DoctorResult, PluginContext
from untaped.sdk.network._token_store import no_store, pass_problem
from untaped.sdk.network.credentials import (
    Credential,
    credential_key,
    declared_credentials,
    folder_chose,
)
from untaped.sdk.words import shown_path

_NOT_CHECKED = "not checked: the config file doesn't load"


def _raw() -> dict[str, Any] | None:
    """The config file's data; ``None`` when it doesn't load (its own row fails)."""
    try:
        return read_config_dict()
    except ConfigError:
        return None


def _config_permissions(ctx: PluginContext) -> DoctorResult:
    """Warn when other users can read or write the config file (it may hold tokens)."""
    del ctx
    path = resolve_config_path()
    if os.name == "nt" or not path.is_file():
        return DoctorResult(ok=True, detail="not checked")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        detail = f"{path} has mode {mode:04o}; restrict it with `chmod 600 {path}`"
        return DoctorResult(ok=True, warn=True, detail=detail)
    return DoctorResult(ok=True, detail=f"mode {mode:04o}")


def _unknown_keys(ctx: PluginContext) -> DoctorResult:
    """Warn about keys no settings model reads: the home's base and profiles, and the project's.

    The top level is the base, so a section there no installed plugin reads
    (``log_level``, an uninstalled plugin's section) is flagged, not moved.
    Inside a project, its ``.untaped/config.yml`` (when this run reads it) is
    checked too, and its keys are named with its path.
    """
    del ctx
    raw = _raw()
    if raw is None:
        return DoctorResult(ok=True, detail=_NOT_CHECKED)
    model = get_settings_model()
    leaves = {d.path for d in walk_settings(model, include_collections=True)}
    # Old keys are the deprecated-keys row's to report; deleted ones are listed below.
    leaves |= {
        (section, *old.split("."))
        for section, section_model in profile_section_models().items()
        for old in (*key_mappings(section_model).migratable, *key_mappings(section_model).deleted)
    }
    prefixes = {path[:depth] for path in leaves for depth in range(1, len(path))}
    unknown: list[str] = []
    for _, data, location in profile_entries(dict(raw)):
        sections = base_sections(data) if not location else data
        _collect_unknown(sections, location, (), leaves, prefixes, unknown)
    deleted = [
        f"{item.section}.{item.old} (profile {item.profile}): {item.message}"
        for item in scan_keys(raw, profile_section_models())
        if item.kind == "deleted"
    ]
    ignored = [f"ignored: {', '.join(unknown)}{_other_readers()}"] if unknown else []
    project = _project_unknown(leaves, prefixes)
    parts = [*ignored, *([project] if project else []), *deleted]
    if not parts:
        return DoctorResult(ok=True, detail="no unknown keys")
    # Never automatic: the migration deletes these keys' values, and prints what it
    # removes, so it is run where its rows are read.
    return DoctorResult(
        ok=True, warn=True, detail="; ".join(parts), fix=Migrate.spelled() if deleted else None
    )


def _project_unknown(leaves: set[tuple[str, ...]], prefixes: set[tuple[str, ...]]) -> str | None:
    """``ignored in <file>: …`` for the keys the project's file sets that nothing reads.

    ``None`` outside a project, when this run does not read its file, or when
    every key is read; a file that doesn't load is the project row's to report.
    """
    from untaped.runtime.folder_layer import folder_layer  # noqa: PLC0415 - read only here

    try:
        layer = folder_layer()
    except ConfigError:
        return None
    if layer is None:
        return None
    unknown: list[str] = []
    _collect_unknown(layer.sections, (), (), leaves, prefixes, unknown)
    return f"ignored in {shown_path(layer.file)}: {', '.join(unknown)}" if unknown else None


def _home_only_in_profiles(ctx: PluginContext) -> DoctorResult:
    """Warn about each named profile that sets a setting only the home's base sets.

    A run that picks such a profile is refused; one nobody picks is only
    read here, so its value is never used.
    """
    del ctx
    raw = _raw()
    if raw is None:
        return DoctorResult(ok=True, detail=_NOT_CHECKED)
    models = profile_section_models()
    found: list[tuple[str, str]] = []
    for name, data, location in profile_entries(dict(raw)):
        if not location:
            continue  # the base is where they belong
        for section, model in models.items():
            section_data = data.get(section)
            if isinstance(section_data, dict):
                found.extend((name, key) for key in home_only_set(section, model, section_data))
    if not found:
        return DoctorResult(ok=True, detail="no profile sets one")
    listed = ", ".join(f"{key} (profile {name})" for name, key in found)
    name, key = found[0]
    return DoctorResult(
        ok=True,
        warn=True,
        detail=f"only the home's base sets {listed}; a run picking that profile is refused",
        fix=f"--profile {name} config unset {key}",
    )


def _token_store(ctx: PluginContext) -> DoctorResult:
    """Fail when a stored credential needs ``pass`` and it cannot work here (no key, no gpg).

    Checked only once a stored credential is in ``pass`` or reads through a
    ``pass`` command, so installing ``pass`` alone fails nothing. With none
    that does, warn when a credential waits for a token and no password
    store on this machine can keep one: ``auth login`` would refuse, so the
    row names the ways that remain. The stores are probed only then.
    """
    del ctx
    from untaped.sdk.network._credential_store import (  # noqa: PLC0415 - reads the index
        rows,
        store_available,
    )

    uses_pass = any(
        row.backend == "pass" or (row.argv and Path(row.argv[0]).name == "pass") for row in rows()
    )
    if not uses_pass:
        waiting = _waiting_for_a_token()
        if not waiting or store_available():
            return DoctorResult(ok=True, detail="no stored credential uses pass")
        return _no_store(waiting)
    if (problem := pass_problem()) is not None:
        return DoctorResult(ok=False, detail=problem)
    return DoctorResult(ok=True, detail="gpg holds a key for the password store")


def _waiting_for_a_token() -> list[Credential[Any]]:
    """The declared credentials this run has a key for and that nothing answers.

    One whose plugin is not set up has no key yet, and one a variable or a
    stored command answers needs no store. Settings that do not load are
    their own rows' failure.
    """
    waiting: list[Credential[Any]] = []
    for credential in declared_credentials():
        try:
            key = credential_key(credential, load_settings_section(credential.plugin))
        except ConfigError:
            continue
        if key is not None and not folder_chose(key) and credential.answer(key) is None:
            waiting.append(credential)
    return waiting


def _no_store(waiting: list[Credential[Any]]) -> DoctorResult:
    """The warning: no password store works here, and each way to give ``waiting`` a token."""
    from untaped.sdk.network._credential_store import secret_variable  # noqa: PLC0415

    message, fix = no_store()
    variables = ", ".join(secret_variable(each) for each in waiting)
    if len(waiting) == 1:
        other = f"give the {waiting[0].label} as a command or in {variables}"
    else:
        labels = ", ".join(each.label for each in waiting)
        other = f"give each of {labels} as a command or in its variable ({variables})"
    ways = f"{fix}, or {other}" if fix else other
    return DoctorResult(
        ok=True,
        warn=True,
        detail=f"{message}; {ways}",
        fix=[*waiting[0].login_argv(), "--token-command", "<COMMAND>"],
    )


CONFIG_PERMISSIONS = DoctorCheck(title="config file permissions", run=_config_permissions)
UNKNOWN_KEYS = DoctorCheck(title="unknown config keys", run=_unknown_keys)
HOME_ONLY_IN_PROFILES = DoctorCheck(title="settings only the base sets", run=_home_only_in_profiles)
TOKEN_STORE = DoctorCheck(title="pass token store", run=_token_store)


def _other_readers() -> str:
    """`` (another untaped here may read them: …)`` when other installs are registered."""
    from untaped.sdk.storage._refs import others_text  # noqa: PLC0415 - reads refs/ only here

    others = others_text()
    return f" (another untaped here may read them: {others})" if others else ""


def _collect_unknown(
    node: Mapping[str, Any],
    location: tuple[str, ...],
    path: tuple[str, ...],
    leaves: set[tuple[str, ...]],
    prefixes: set[tuple[str, ...]],
    unknown: list[str],
) -> None:
    for key, value in node.items():
        child = (*path, str(key))
        if child in leaves:
            continue
        if child in prefixes:
            if isinstance(value, dict):
                _collect_unknown(value, location, child, leaves, prefixes, unknown)
            continue
        unknown.append(".".join((*location, *child)))
