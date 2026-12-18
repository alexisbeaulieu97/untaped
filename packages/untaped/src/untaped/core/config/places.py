"""The folders a setting places, and the line a write adds when it moves one away from its files.

A ``Dir(at=key(...).field)`` block's folder is that setting's value. A
write that changes it moves nothing: the old folder keeps its files, and
what was made there (a repo store's worktrees, say) keeps pointing at it.
So ``config set`` and ``config unset`` read, before writing, the folder
each such block resolves to, and after writing warn about each one that
moved away from a folder still holding files. The blocks are found through
the composition's declarations, so core never names a plugin's setting.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untaped.sdk.errors import ConfigError
from untaped.sdk.words import shown_path

if TYPE_CHECKING:
    from untaped.core.config.use_cases import Note
    from untaped.sdk.storage.dir import Dir


@dataclass(frozen=True)
class Placed:
    """A ``Dir`` placed by the key a write changes, and the folder it resolved to before."""

    block: Dir
    section: str
    folder: Path | None


def placed_by(key: str) -> tuple[Placed, ...]:
    """Each composed ``Dir`` whose ``at=`` setting is ``key``, with its folder now."""
    from untaped.runtime.bootstrap import composition  # noqa: PLC0415 - bootstrap imports config
    from untaped.sdk.plugin import held_by  # noqa: PLC0415 - read only for a placing key

    try:
        plugins = composition().plugins
    except RuntimeError:  # nothing composed: nothing placed
        return ()
    found = []
    for plugin in plugins:
        for decl in plugin.decl.blocks:
            if decl.at is None or f"{plugin.name}.{decl.at}" != key:
                continue
            block: Any = held_by(plugin.mount.plugins[plugin.name])[decl.attribute]
            if decl.part is not None:
                block = getattr(block, decl.part)
            spelled = block._spelled_as(plugin.name, decl.name)
            found.append(Placed(spelled, plugin.name, _folder(spelled, plugin.name)))
    return tuple(found)


def moved_notes(key: str, before: tuple[Placed, ...]) -> tuple[Note, ...]:
    """A warning for each folder ``key``'s write moved a block away from while it holds files."""
    notes: list[Note] = []
    for placed in before:
        old = placed.folder
        new = _folder(placed.block, placed.section)
        if old is None or new is None or _same(old, new) or not _holds_files(old):
            continue
        notes.append(
            (
                "warning",
                f"{shown_path(old)} still holds files of {placed.section}.{placed.block.name}: "
                f"{key} now names {shown_path(new)}, nothing was moved, and what was made in "
                "the old folder keeps pointing at it; run `untaped doctor` next",
            )
        )
    return tuple(notes)


def _folder(block: Dir, section: str) -> Path | None:
    """The block's folder as the config file and variables place it now, read afresh."""
    from untaped.runtime.settings import get_config_section  # noqa: PLC0415 - settings load late
    from untaped.sdk._keys import SettingKey  # noqa: PLC0415

    assert block.at is not None
    try:
        return block._place_in(get_config_section(section, SettingKey.model_of(block.at)))
    except ConfigError:  # an invalid value places nothing a write could have moved
        return None


def _same(a: Path, b: Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def _holds_files(folder: Path) -> bool:
    try:
        with os.scandir(folder) as entries:
            return any(True for _ in entries)
    except OSError:
        return False
