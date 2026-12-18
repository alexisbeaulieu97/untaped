"""A word core spells another way is answered with where it lives."""

from __future__ import annotations

import shlex

import pytest

from untaped.core.elsewhere import MOVED, PICKS, hint
from untaped.core.profile.picking import ways
from untaped.sdk.testing import invoke_root


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["login"], "hint: run `untaped auth login`"),
        (["login", "demo", "--key", "token"], "hint: run `untaped auth login demo`"),
        (["logout", "demo"], "hint: run `untaped auth forget demo`"),
    ],
)
def test_a_login_typed_at_the_root_names_the_auth_command(argv: list[str], said: str) -> None:
    result = invoke_root(argv)

    assert result.exit_code == 2
    error, said_last = result.stderr.splitlines()[0], result.stderr.splitlines()[-1]
    assert error.startswith(f"error: command not found: '{argv[0]}'; known:")
    assert said_last == said


@pytest.mark.parametrize("word", sorted(PICKS))
def test_picking_a_profile_by_a_command_says_how_one_is_picked(word: str) -> None:
    result = invoke_root(["profile", word, "lab"])

    assert result.exit_code == 2
    assert result.stderr.splitlines()[-1] == (
        "hint: a profile is picked where a command runs: `--profile lab` for one command, "
        "`export UNTAPED_PROFILE=lab` for a shell, "
        "`untaped --profile lab project init` for a folder"
    )


def test_a_pick_without_a_name_shows_where_the_name_goes() -> None:
    assert "`--profile NAME` for one command" in (hint(("profile",), "use", ["--yes"]) or "")


def test_most_words_live_nowhere_else() -> None:
    assert hint((), "nosuch", []) is None
    assert hint(("config",), "login", []) is None
    assert hint(("auth",), "use", []) is None


@pytest.mark.parametrize("command", [*MOVED.values(), "project init"])
def test_every_command_a_hint_names_exists(command: str) -> None:
    assert command in " ".join((*MOVED.values(), ways("x")))
    assert invoke_root([*shlex.split(command), "--help"]).exit_code == 0
