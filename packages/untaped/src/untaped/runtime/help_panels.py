"""The help panels core owns, and the order every ``--help`` lists them in.

Core places root commands and global options; a plugin never names one of
these panels for its own commands or options (``reserved-panel``), and keys its
own panels below :data:`PLUGIN_PANEL_KEY_LIMIT` (``unkeyed-panel``), so the
order below holds on every screen:

- Commands: cyclopts' unkeyed default panel, which sorts before any keyed one;
- Plugins (50): every unmarked plugin's root command;
- Experimental (100) and Deprecated (200): marked commands, and Deprecated
  options (250): a command's options marked ``deprecated(...)``, all from
  :mod:`untaped.sdk.marks`, which keeps them because the deprecated panels'
  visibility is the ``--deprecated`` flag's;
- Global options (300): the root options (``--profile``, ``-C``, ``--verbose``,
  ``--quiet``, ``--deprecated``), plus root's own ``--help``, ``--version`` and
  ``--install-completion``. Root help lists them in full; every other screen
  names them in one line that points at it, so a command's own options keep
  the screen.
"""

from __future__ import annotations

from typing import Any

from cyclopts import Group

from untaped.runtime.stability_help import (
    DEPRECATED_GROUP,
    DEPRECATED_OPTIONS,
    EXPERIMENTAL_GROUP,
    selected_path,
)


def _global_options_help(console: Any, options: Any, panel: Any) -> None:
    """The Global options panel: in full on root help, one line pointing at it elsewhere."""
    from cyclopts.help import DefaultFormatter  # noqa: PLC0415 - help only

    path = selected_path()
    if path is None or len(path) == 1:
        DefaultFormatter()(console, options, panel)
        return
    # Each option's shortest spelling, so the line fits 80 columns.
    names = [min(entry.all_options, key=len) for entry in panel.entries if entry.all_options]
    line = f"Global options: {', '.join(names)}; see {path[0]} --help."
    console.print(line, markup=False, highlight=False)


PLUGINS_GROUP = Group("Plugins", sort_key=50)
GLOBAL_OPTIONS_GROUP = Group("Global options", sort_key=300, help_formatter=_global_options_help)
CORE_PANELS = (
    PLUGINS_GROUP,
    EXPERIMENTAL_GROUP,
    DEPRECATED_GROUP,
    DEPRECATED_OPTIONS,
    GLOBAL_OPTIONS_GROUP,
)
RESERVED_PANELS = frozenset(group.name for group in CORE_PANELS)
#: A plugin's own panels take sort keys below this, so they list before core's
#: keyed panels and Global options stays last.
PLUGIN_PANEL_KEY_LIMIT = 100


def is_core_panel(group: object) -> bool:
    """Whether ``group`` is one of core's panels (by identity, not by name)."""
    return any(group is panel for panel in CORE_PANELS)
