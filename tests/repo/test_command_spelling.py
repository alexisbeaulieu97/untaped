"""Command spellings: loose ones resolve, deprecated ones warn, removed ones are usage errors."""

from __future__ import annotations

import pytest
import respx
from cyclopts import App
from pydantic import BaseModel

from untaped.runtime.bootstrap import build_root_app
from untaped.runtime.registry import PluginCandidate
from untaped.runtime.root_options import canonical_command
from untaped.runtime.stability_marks import deprecated_alias
from untaped.sdk import Command, Group, Plugin
from untaped.sdk.testing import invoke_cli


class List(Command):
    """List the deploy targets."""

    def run(self) -> None:
        """List nothing: only the spelling of the path is under test."""


class DeployTargetsGroup(Group):
    """Deploy targets: a command name of two words."""

    commands = (List,)


class ArcSettings(BaseModel):
    """Nothing to configure."""


class Arc(Plugin):
    """A plugin with a two-word command group."""

    settings = ArcSettings
    commands = (DeployTargetsGroup,)


def _with_arc(first_party: tuple[PluginCandidate, ...]) -> App:
    arc = PluginCandidate(distribution="untaped-arc", name="arc", target=Arc)
    return build_root_app(candidates=(*first_party, arc))


def test_underscore_command_spelling_renders_help_instead_of_crashing(
    first_party_candidates: tuple[PluginCandidate, ...],
) -> None:
    root = _with_arc(first_party_candidates)
    result = invoke_cli(root, ["arc", "deploy_targets", "--help"])

    assert result.exit_code == 0, result.output
    assert "Usage: untaped arc deploy-targets" in result.stdout


def test_canonical_spelling_leaves_arguments_and_options_alone(
    first_party_candidates: tuple[PluginCandidate, ...],
) -> None:
    root = _with_arc(first_party_candidates)
    result = invoke_cli(root, ["arc", "DeployTargets", "list", "--help"])

    assert result.exit_code == 0, result.output
    assert "Usage: untaped arc deploy-targets list" in result.stdout


def _toy_root() -> tuple[App, list[tuple[str, bool]]]:
    calls: list[tuple[str, bool]] = []
    root = App(name="untaped")
    kite = App(name="kite")
    root.command(kite)

    @kite.command(name="whoami")
    def whoami() -> None:
        calls.append(("whoami", False))

    logs = App(name="logs")
    kite.command(logs)

    @logs.default
    def logs_command(*, follow: bool = False) -> None:
        calls.append(("logs", follow))

    deprecated_alias(kite, "me", "whoami")
    return root, calls


def test_deprecated_command_alias_is_rewritten_with_a_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _ = _toy_root()

    assert canonical_command(root, ["kite", "me"])[0] == ["kite", "whoami"]
    assert (
        "warning: `untaped kite me` is deprecated and will be removed in a future major release; "
        "use `untaped kite whoami`"
    ) in capsys.readouterr().err
    assert "me" not in list(root["kite"])  # hidden: never listed in help


#: Spellings removed in a major release, with no deprecated alias left behind.
REMOVED_SPELLINGS = [
    ["alias", "list"],
    ["failed", "--limit", "5"],
    ["github", "search", "code", "TODO", "--repo-stdin"],
    ["github", "search", "repos", "--no-archived"],
    ["github", "repos", "list", "--org", "acme", "--no-archived"],
    ["github", "repos", "list", "--org", "acme", "--archived"],
    ["github", "repos", "list", "--org", "acme", "--archived", "yes"],
    ["github", "sweep", "--org", "acme", "--grep", "x", "-w"],
    ["github", "sweep", "--org", "acme", "--grep", "x", "--sync"],
    ["github", "sweep", "--org", "acme", "--grep", "x", "--no-sync"],
    ["github", "sweep", "--org", "acme", "--grep", "x", "--archived"],
    ["github", "sweep", "--org", "acme", "--grep", "x", "--archived", "yes"],
    ["recipe", "add", "./pack"],
    ["recipe", "sync", "--all"],
    ["recipe", "remove", "acme", "--yes"],
    ["recipe", "hook", "run", "yaml_edit"],
    ["recipe", "backup", "list"],
    ["recipe", "check"],
    ["recipe", "show", "yaml_edit"],
    ["recipe", "new", "pack", "demo"],
    ["recipe", "backups", "show", "latest"],
    ["recipe", "list", "--packs"],
    ["recipe", "list", "--hooks"],
    ["recipe", "init", "pack", "demo"],
    ["recipe", "apply", "r.yml", ".", "--vars", "v.yml"],
    ["recipe", "apply", "r.yml", ".", "--interactive"],
]


@pytest.mark.parametrize("argv", REMOVED_SPELLINGS, ids=" ".join)
def test_removed_spelling_is_a_usage_error_without_an_alias(
    first_party_candidates: tuple[PluginCandidate, ...], argv: list[str]
) -> None:
    root = build_root_app(candidates=first_party_candidates)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, json={})
        result = invoke_cli(root, argv, input="acme/site\n")

    assert result.exit_code == 2, result.output
    assert "deprecated" not in result.stderr
    assert len(route.calls) == 0
