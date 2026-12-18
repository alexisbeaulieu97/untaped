"""Integration tests for the root management surface.

The unified root mounts the management commands beside the plugins,
reachable through the position-independent root-option dispatch, with the
Kite-isolation case (broken Kite values block nothing else) covered end to
end through the real surface.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core_test_support.commands.support import (
    ExtProfile,
    GithubProfile,
    KiteProfile,
    check,
    make_plugin,
    write_config,
)
from core_test_support.runtime.plugin_harness import make_candidate
from untaped.runtime import bootstrap
from untaped.runtime.config_file import read_config_dict
from untaped.runtime.profile_resolver import flag_pick
from untaped.runtime.settings import get_settings
from untaped.sdk.testing import CliInvoker, plugin_candidate

pytestmark = pytest.mark.usefixtures("_isolated_config")

_MANAGEMENT = ("config", "profile", "skills", "doctor", "plugins")


def _root(*specs: object, candidates: object = ()) -> object:
    composed = [plugin_candidate(spec) for spec in specs]  # type: ignore[arg-type]
    return bootstrap.build_root_app(candidates=[*composed, *candidates])  # type: ignore[misc]


def test_default_root_help_lists_only_management() -> None:
    root = _root()
    result = CliInvoker().invoke(root.meta, ["--help"])  # type: ignore[union-attr]
    assert result.exit_code == 0, result.output
    for name in _MANAGEMENT:
        assert name in result.stdout
    for absent in ("workspace", "github", "kite"):
        assert absent not in result.stdout


@pytest.mark.parametrize("argv", [["config"], ["profile"], ["config", "edit"]])
def test_help_names_the_config_file_by_its_default_path(argv: list[str]) -> None:
    """ "The home" alone reads as ``$HOME``: the first line says where the file is."""
    result = CliInvoker().invoke(_root().meta, [*argv, "--help"])  # type: ignore[union-attr]

    assert result.exit_code == 0, result.output
    first = " ".join(result.stdout.split("╭")[0].split())
    assert "~/.untaped/config.yml" in first
    assert "$UNTAPED_HOME" in first
    assert "the home's" not in first


def test_management_commands_dispatch_through_root(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\ngithub:\n  base_url: https://g\n")
    get_settings.cache_clear()
    root = _root(make_plugin("github", settings=GithubProfile))
    for argv in (
        ["config", "get", "github.base_url"],
        ["config", "list"],
        ["profile", "list"],
        ["profile", "current"],
        ["skills", "list"],
        ["doctor"],
        ["plugin", "list"],
    ):
        result = CliInvoker().invoke(root.meta, argv)  # type: ignore[union-attr]
        assert result.exit_code == 0, (argv, result.output)
    assert flag_pick() == ()


def test_root_options_work_around_management_commands(_isolated_config: Path) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\nprofiles:\n  work:\n    github:\n      base_url: https://w\n",
    )
    get_settings.cache_clear()
    root = _root(make_plugin("github", settings=GithubProfile))
    for argv in (
        ["--profile", "work", "config", "get", "github.base_url"],
        ["config", "get", "github.base_url", "--profile", "work"],
    ):
        result = CliInvoker().invoke(root.meta, argv)  # type: ignore[union-attr]
        assert result.exit_code == 0, (argv, result.output)
        assert "https://w" in result.stdout
    assert flag_pick() == ()


def test_kite_isolation_end_to_end(_isolated_config: Path) -> None:
    """Invalid Kite settings block neither listing, repair, nor other rows."""
    write_config(
        _isolated_config,
        "format_version: 2\ngithub:\n  base_url: https://g\nkite:\n  timeout: not-a-number\n",
    )
    get_settings.cache_clear()
    root = _root(
        make_plugin("github", settings=GithubProfile, auth=check(detail="github ok")),
        make_plugin("kite", settings=KiteProfile),
    )
    plugins = CliInvoker().invoke(root.meta, ["plugin", "list", "--format", "json"])  # type: ignore[union-attr]
    assert plugins.exit_code == 0, plugins.output
    assert {row["name"] for row in json.loads(plugins.stdout)} == {"github", "kite", "untaped"}

    doctor = CliInvoker().invoke(root.meta, ["doctor"])  # type: ignore[union-attr]
    assert doctor.exit_code == 1
    assert "timeout" in doctor.stdout
    assert any("github.auth" in line and "✓" in line for line in doctor.stdout.splitlines())

    repair = CliInvoker().invoke(root.meta, ["config", "set", "kite.timeout", "12"])  # type: ignore[union-attr]
    assert repair.exit_code == 0, repair.output

    healed = CliInvoker().invoke(root.meta, ["doctor"])  # type: ignore[union-attr]
    assert healed.exit_code == 0, healed.output


def test_quarantined_provider_lists_and_fails_doctor_only() -> None:
    good = make_candidate(make_plugin("good", skill="Teach agents how to use untaped-good."))
    bad = make_candidate(make_plugin("bad"), error=RuntimeError("broken"))
    root = _root(candidates=(good, bad))

    plugins = CliInvoker().invoke(root.meta, ["plugin", "list", "--format", "json"])  # type: ignore[union-attr]
    assert plugins.exit_code == 0, plugins.output
    rows = {row["name"]: row for row in json.loads(plugins.stdout)}
    assert rows["good"]["status"] == "ready"
    assert rows["bad"]["status"] == "quarantined"

    doctor = CliInvoker().invoke(root.meta, ["doctor"])  # type: ignore[union-attr]
    assert doctor.exit_code == 1

    config = CliInvoker().invoke(root.meta, ["config", "list"])  # type: ignore[union-attr]
    assert config.exit_code == 0, config.output


def test_skills_short_selector_through_root(tmp_path: Path) -> None:
    root = _root(make_plugin("demo", skill="Teach agents how to use untaped-demo."))
    target = tmp_path / "skills"
    result = CliInvoker().invoke(  # type: ignore[union-attr]
        root.meta, ["skills", "install", "demo", "--target-dir", str(target)]
    )
    assert result.exit_code == 0, result.output
    assert (target / "untaped-demo" / "SKILL.md").is_file()


def test_profile_round_trip_through_root() -> None:
    root = _root(make_plugin("ghost", settings=ExtProfile))
    assert CliInvoker().invoke(root.meta, ["profile", "create", "work"]).exit_code == 0  # type: ignore[union-attr]
    argv = ["--profile", "work", "profile", "current"]
    current = CliInvoker().invoke(root.meta, argv)  # type: ignore[union-attr]
    assert current.stdout.strip() == "work"


@pytest.mark.parametrize(
    "argv",
    [
        ["--profile", "prod", "config", "set", "github.base_url", "https://p"],
        ["config", "set", "github.base_url", "https://p", "--profile", "prod"],
    ],
)
def test_config_set_writes_into_the_root_profile(_isolated_config: Path, argv: list[str]) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  prod: {}\n")
    root = _root(make_plugin("github", settings=GithubProfile))
    result = CliInvoker().invoke(root.meta, argv)  # type: ignore[union-attr]
    assert result.exit_code == 0, result.output
    assert "in profile prod" in result.output
    data = read_config_dict(_isolated_config)
    assert data["profiles"]["prod"] == {"github": {"base_url": "https://p"}}
    assert "github" not in data


def test_config_unset_removes_from_the_root_profile(_isolated_config: Path) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\ngithub: {mode: 'on'}\nprofiles:\n  prod:\n    github: {mode: 'on'}\n",
    )
    root = _root(make_plugin("github", settings=GithubProfile))
    argv = ["--profile", "prod", "config", "unset", "github.mode"]
    result = CliInvoker().invoke(root.meta, argv)  # type: ignore[union-attr]
    assert result.exit_code == 0, result.output
    data = read_config_dict(_isolated_config)
    assert data["profiles"]["prod"] == {}
    assert data["github"] == {"mode": "on"}


@pytest.mark.parametrize("verb", [["set", "github.base_url", "x"], ["unset", "github.base_url"]])
def test_target_profile_option_is_gone(_isolated_config: Path, verb: list[str]) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  prod: {}\n")
    root = _root(make_plugin("github", settings=GithubProfile))
    argv = ["config", *verb, "--target-profile", "prod"]
    result = CliInvoker().invoke(root.meta, argv)  # type: ignore[union-attr]
    assert result.exit_code == 2
    assert read_config_dict(_isolated_config)["profiles"] == {"prod": {}}


def test_ctrl_c_at_a_config_prompt_exits_130() -> None:
    from untaped.sdk.testing import ScriptedTerminal, invoke_cli

    result = invoke_cli(
        bootstrap.build_root_app(candidates=()),
        ["config", "set", "untaped.ui.theme", "--prompt"],
        interactive=True,
        prompt_backend=ScriptedTerminal().interrupts(),
    )
    assert result.exit_code == 130
