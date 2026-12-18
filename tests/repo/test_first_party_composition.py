"""The composition root over every first-party plugin: mounts and lazy help.

Moved from core's ``test_bootstrap.py``: these tests compose the installed
first-party plugins, so they need every workspace package (Decision 5).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from core_test_support.commands.support import make_plugin
from untaped.runtime import bootstrap
from untaped.runtime.registry import PluginCandidate
from untaped.runtime.root_options import _root_options
from untaped.runtime.run import entered, start_run
from untaped.runtime.stability_help import mark_of, panel_for
from untaped.sdk import Command
from untaped.sdk.marks import deprecated
from untaped.sdk.testing import CliInvoker, plugin_candidate
from untaped.sdk.words import EXPERIMENTAL_LINE

pytestmark = pytest.mark.usefixtures("fresh_composition")


def test_default_composition_is_the_first_party_plugins(
    first_party_candidates: tuple[PluginCandidate, ...],
) -> None:
    expected = tuple(candidate.name for candidate in first_party_candidates)

    composition = bootstrap.compose_root(candidates=first_party_candidates)

    assert tuple(plugin.name for plugin in composition.plugins) == ("untaped", *expected)
    assert composition.quarantine == ()

    root = bootstrap.build_root_app(candidates=first_party_candidates)
    for name in expected:
        result = CliInvoker().invoke(root.meta, [name, "--help"])
        assert result.exit_code == 0, result.output


def test_root_option_after_a_lazy_plugin_name_is_not_a_command(
    first_party_candidates: tuple[PluginCandidate, ...],
    _isolated_config: Path,
) -> None:
    root = bootstrap.build_root_app(candidates=first_party_candidates)

    result = CliInvoker().invoke(
        root.meta, ["workspace", "--profile", "nope", "create", "J-1", "--empty"]
    )

    assert result.exit_code == 1  # the picked profile is not defined: not found
    assert "Unknown command" not in result.stderr
    assert "'nope'" in result.stderr


def _panels(text: str) -> dict[str, str]:
    """``{panel title: panel text}`` of a rendered ``--help``."""
    panels: dict[str, str] = {}
    title = ""
    for line in text.splitlines():
        if line.startswith("╭"):
            title = line.strip("╭─ ").split(" ─")[0]
            panels[title] = ""
        elif title:
            panels[title] += line + "\n"
    return panels


_GLOBAL_OPTIONS = list(_root_options())


def _rows(panel: str) -> list[str]:
    """The first word of each row of a panel (wrapped continuation lines skipped)."""
    return [
        line[2:].split()[0]
        for line in panel.splitlines()
        if line.startswith("│ ") and line[2:3] != " " and not line.startswith("╰")
    ]


def test_each_root_command_sits_in_exactly_one_panel(
    first_party_candidates: tuple[PluginCandidate, ...],
) -> None:
    root = bootstrap.build_root_app(candidates=first_party_candidates)
    composition = bootstrap.composition()
    plugins = {plugin.name: plugin for plugin in composition.plugins if not plugin.root}
    expected: dict[str, str] = {}
    for name in root:
        if name.startswith("-") or not root[name].show:  # a hidden page sits in no panel
            continue
        composed = plugins.get(name)
        mark = composed.stability if composed is not None else mark_of(root[name])
        if mark is not None:
            expected[name] = panel_for(mark).name
        else:
            expected[name] = "Plugins" if composed is not None else "Commands"

    def placed() -> list[tuple[str, str]]:
        text = CliInvoker().invoke(root.meta, ["--deprecated", "--help"]).stdout
        return sorted(
            (row, title)
            for title, panel in _panels(text).items()
            if title != "Global options"
            for row in _rows(panel)
        )

    fresh = CliInvoker().invoke(root.meta, ["--deprecated", "--help"]).stdout
    assert placed() == sorted(expected.items()), (
        "root help panels are core's to assign: a plugin goes in Plugins (or its "
        "stability panel) through bootstrap._root_panel, every other root command in "
        "Commands unless marked"
    )
    for name in plugins.keys() & expected.keys():  # a plugin with no commands mounts none
        root[name]  # resolve each lazy plugin, as dispatch or completion would
    assert CliInvoker().invoke(root.meta, ["--deprecated", "--help"]).stdout == fresh, (
        "resolving a plugin moved it to another panel; see bootstrap._place"
    )


def test_root_help_lists_core_then_plugins_then_global_options(
    first_party_candidates: tuple[PluginCandidate, ...],
) -> None:
    root = bootstrap.build_root_app(candidates=first_party_candidates)

    panels = _panels(CliInvoker().invoke(root.meta, ["--help"]).stdout)

    assert list(panels) == ["Commands", "Plugins", "Experimental", "Global options"]
    assert {"git", "github", "recipe"} <= set(_rows(panels["Plugins"]))
    assert {"workspace", "dotfiles"} <= set(_rows(panels["Experimental"]))
    assert _rows(panels["Global options"]) == [
        *_GLOBAL_OPTIONS,
        "--help",
        "--version",
        "--install-completion",
    ]


@pytest.mark.parametrize(
    "argv",
    [["config", "list", "--help"], ["github", "repos", "list", "--help"], ["github", "--help"]],
)
def test_global_options_are_one_line_after_the_last_panel_of_every_other_help(
    first_party_candidates: tuple[PluginCandidate, ...], argv: list[str]
) -> None:
    root = bootstrap.build_root_app(candidates=first_party_candidates)

    text = CliInvoker().invoke(root.meta, argv).stdout
    panels = _panels(text)

    assert "Global options" not in panels  # root help lists them in full
    last = text[text.rindex("╰") :].splitlines()[1]
    assert last.startswith("Global options: ") and last.endswith("; see untaped --help.")
    spelled = last.removeprefix("Global options: ").partition(";")[0].split(", ")
    shortest = [min((name, *spec.aliases), key=len) for name, spec in _root_options().items()]
    assert spelled == shortest
    for title, panel in panels.items():
        assert not set(_GLOBAL_OPTIONS) & set(_rows(panel)), title


def test_a_plugin_section_lists_first(
    first_party_candidates: tuple[PluginCandidate, ...],
) -> None:
    root = bootstrap.build_root_app(candidates=first_party_candidates)

    panels = _panels(CliInvoker().invoke(root.meta, ["github", "sweep", "files", "--help"]).stdout)

    assert next(iter(panels)) == "Scope"


def test_the_deprecated_flag_adds_the_deprecated_panel_before_global_options(
    first_party_candidates: tuple[PluginCandidate, ...],
) -> None:
    root = bootstrap.build_root_app(candidates=[*first_party_candidates, _sunset()])

    panels = _panels(CliInvoker().invoke(root.meta, ["--deprecated", "--help"]).stdout)

    assert list(panels) == ["Commands", "Plugins", "Experimental", "Deprecated", "Global options"]
    assert "sunset" in panels["Deprecated"] and "sunset" not in panels["Plugins"]


def test_a_deprecated_command_is_hidden_from_help_and_completion_but_stays_visible(
    first_party_candidates: tuple[PluginCandidate, ...],
) -> None:
    root = bootstrap.build_root_app(candidates=[*first_party_candidates, _sunset()])

    # Hiding it would let the help-tree and stability walks skip it.
    assert root["sunset"].show is not False
    completion = root.generate_completion(shell="bash")
    assert '"sunset"' not in completion
    assert '"config"' in completion
    with entered(start_run()) as run:
        run.set_policy(replace(run.policy, deprecated=True))
        # The same call lists it once the flag is on, so the check above can fail.
        assert '"sunset"' in root.generate_completion(shell="bash")


class Fade(Command):
    """Fade out."""

    def run(self) -> None:
        return None


def _sunset() -> PluginCandidate:
    """A deprecated plugin beside the first-party ones (none of which is deprecated)."""
    return plugin_candidate(make_plugin("sunset", stability=deprecated(), commands=(Fade,)))


@pytest.mark.parametrize(
    "argv",
    [
        ["workspace", "--help"],
        ["workspace", "list", "--help"],
        ["dotfiles", "--help"],
        ["dotfiles", "status", "--help"],
        ["lint", "--help"],
    ],
)
def test_every_experimental_help_ends_with_the_experimental_line(
    first_party_candidates: tuple[PluginCandidate, ...], argv: list[str]
) -> None:
    root = bootstrap.build_root_app(candidates=first_party_candidates)

    result = CliInvoker().invoke(root.meta, argv)

    assert result.exit_code == 0, result.output
    assert _before_footer(result.stdout).endswith(EXPERIMENTAL_LINE)


def _before_footer(text: str) -> str:
    """The help without its last paragraph, the address of its docs page, if it has one."""
    head, footer, _ = text.rpartition("Full documentation: ")
    return (head if footer else text).rstrip()


@pytest.mark.parametrize(
    "argv", [["github", "repos", "list", "--help"], ["github", "whoami", "--help"]]
)
def test_stable_commands_do_not_carry_the_experimental_line(
    first_party_candidates: tuple[PluginCandidate, ...], argv: list[str]
) -> None:
    root = bootstrap.build_root_app(candidates=first_party_candidates)

    assert EXPERIMENTAL_LINE not in CliInvoker().invoke(root.meta, argv).stdout
