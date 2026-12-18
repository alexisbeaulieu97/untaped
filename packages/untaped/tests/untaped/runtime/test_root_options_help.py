"""Root options apply wherever they sit, around ``--help`` too; ``--deprecated`` shows more."""

from __future__ import annotations

import pytest
from cyclopts import App
from pydantic import BaseModel, Field

from core_test_support.commands.support import make_plugin
from core_test_support.runtime.run import started_line
from untaped.runtime import bootstrap
from untaped.runtime.registry import PluginCandidate
from untaped.runtime.stability_help import show_deprecated
from untaped.sdk import Command, Plugin
from untaped.sdk._run import is_verbose
from untaped.sdk.marks import deprecated
from untaped.sdk.testing import CliInvoker, plugin_candidate

pytestmark = pytest.mark.usefixtures("fresh_composition")


class Old(Command):
    """Old."""

    stability = deprecated()

    def run(self) -> None:
        return None


class Fade(Command):
    """Fade out."""

    def run(self) -> None:
        return None


def _root() -> App:
    svc = make_plugin("svc", commands=(Old,))
    sunset = make_plugin("sunset", stability=deprecated(), commands=(Fade,))
    return bootstrap.build_root_app(candidates=[plugin_candidate(svc), plugin_candidate(sunset)])


def _help(*argv: str) -> str:
    result = CliInvoker().invoke(_root().meta, list(argv))
    assert result.exit_code == 0, result.output
    return result.stdout


def test_root_help_has_no_deprecated_panel_without_the_flag() -> None:
    assert "Deprecated" not in _help("--help")
    assert "sunset" not in _help("--help")


@pytest.mark.parametrize(
    "argv", [["--deprecated", "--help"], ["--help", "--deprecated"], ["-h", "--deprecated"]]
)
def test_the_flag_adds_the_deprecated_panel_before_or_after_help(argv: list[str]) -> None:
    text = _help(*argv)

    assert "Deprecated" in text
    assert "sunset" in text


@pytest.mark.parametrize(
    "argv", [["svc", "--deprecated", "--help"], ["svc", "--help", "--deprecated"]]
)
def test_the_flag_applies_inside_a_plugin(argv: list[str]) -> None:
    assert "Old." in _help(*argv)
    assert "Old." not in _help("svc", "--help")


@pytest.mark.usefixtures("home_run")
def test_the_pass_applies_a_root_option_after_the_root_s_help_for_its_run() -> None:
    with started_line(["--help", "--verbose"]) as line:
        assert is_verbose()
        assert line.tokens == ["--help"]
    assert not is_verbose()


def test_conflicting_options_around_help_are_still_a_usage_error() -> None:
    result = CliInvoker().invoke(_root().meta, ["--verbose", "--help", "--quiet"])

    assert result.exit_code == 2
    assert "--verbose and --quiet cannot be combined" in result.stderr


class OwningSettings(BaseModel):
    """Nothing to configure."""


class Own(Command):
    """Declare a root option of its own."""

    deprecated: bool = Field(False, description="Own flag.")

    def run(self) -> None:
        return None


class Owning(Plugin):
    """A plugin whose command declares `--deprecated`."""

    settings = OwningSettings
    commands = (Own,)


def test_a_declared_command_naming_a_root_option_is_quarantined() -> None:
    candidate = PluginCandidate(distribution="untaped-owning", name="owning", target=Owning)

    bootstrap.build_root_app(candidates=[candidate])

    (record,) = bootstrap.composition().quarantine
    assert record.name == "owning"
    assert record.detail == (
        "Own.deprecated: --deprecated is a root option, which every command takes "
        "(`untaped --deprecated`); rename the field [root-option]"
    )


def test_the_flag_resets_after_the_run() -> None:
    root = _root()

    assert "Deprecated" in CliInvoker().invoke(root.meta, ["--deprecated", "--help"]).stdout
    assert "Deprecated" not in CliInvoker().invoke(root.meta, ["--help"]).stdout
    assert not show_deprecated()


def test_the_flag_is_a_root_parameter_beside_the_others() -> None:
    text = _help("--help")

    assert "--deprecated" in text
    assert text.index("--profile") < text.index("--deprecated")


def test_a_separator_closing_the_leading_root_options_is_dropped() -> None:
    tokens = ["--profile", "x", "--", "svc", "--verbose"]
    with started_line(tokens) as line:
        assert line.tokens == ["svc", "--verbose"]
    with started_line(["svc", "--", "--verbose"]) as line:
        assert line.tokens == ["svc", "--", "--verbose"]
        assert not is_verbose()


GLOBAL_LINE = "Global options: --profile, -C, -v, -q, --deprecated; see untaped --help."


def test_the_root_help_lists_the_global_options_in_full_with_no_off_default() -> None:
    text = _help("--help")

    assert "╭─ Global options" in text
    assert GLOBAL_LINE not in text
    assert "[default: False]" not in text


@pytest.mark.parametrize("argv", [["svc", "--help"], ["--verbose", "svc", "-h"]])
def test_every_other_help_names_the_global_options_in_one_line(argv: list[str]) -> None:
    text = _help(*argv)

    assert "╭─ Global options" not in text
    assert GLOBAL_LINE in text.splitlines()
    assert text.rstrip().splitlines()[-1].startswith("Full documentation:")
