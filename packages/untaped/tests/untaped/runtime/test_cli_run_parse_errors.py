"""A command line the parser refuses is said in the house style, and exits 2."""

from __future__ import annotations

import pytest

from untaped.sdk.testing import invoke_root


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (
            ["config", "set", "demo.key", "--", "-q", "--dry-run"],
            "error: unexpected argument after --: '--dry-run'",
        ),
        (["config", "nosuch"], "error: command not found: 'nosuch'; known: list, get, set"),
        (["conifg"], "error: command not found: 'conifg'; did you mean 'config'? known: docs, "),
        (["config", "get", "a", "b"], "error: unexpected argument: 'b'"),
        (["config", "get"], "error: config get: missing KEY\n"),
        (["profile", "rename", "a"], "error: profile rename: missing NEW_NAME\n"),
        # an option written without its value is not a missing item
        (
            ["profile", "create", "x", "--copy-from"],
            "error: profile create: --copy-from requires an argument\n",
        ),
        # what the parser could place nowhere is said first: it is often the item, misspelled
        (["plugin", "new", "demo"], "error: plugin new: missing --fills FILLS\n"),
        (
            ["plugin", "new", "demo", "--fill", "a.b"],
            "error: plugin new: unknown option: --fill; did you mean --fills?\n",
        ),
        (
            ["plugin", "new", "demo", "--fill=a.b"],
            "error: plugin new: unknown option: --fill; did you mean --fills?\n",
        ),
        (
            ["plugin", "new", "demo", "-x", "1"],
            "error: plugin new: unknown option: -x; missing --fills FILLS\n",
        ),
        (
            ["plugin", "new", "demo", "a.b"],
            "error: plugin new: unexpected argument: 'a.b'; missing --fills FILLS\n",
        ),
        (["config", "list", "--columsn", "x"], "error: unknown option: --columsn; did you mean"),
        (["config", "list", "--format", "jsn"], 'error: invalid value "jsn" for --format'),
    ],
)
def test_a_refused_line_reads_as_untaped_errors_do(argv: list[str], said: str) -> None:
    result = invoke_root(argv)

    assert result.exit_code == 2
    assert said in result.stderr
    assert not result.stderr.rstrip().endswith(".")


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (
            ["profile", "remove", "x"],
            "error: command not found: 'remove'; did you mean 'delete'? "
            "known: list, show, current, create, delete, rename\n",
        ),
        (["auth", "logout"], "command not found: 'logout'; did you mean 'forget'? known: login, "),
        (["skills", "uninstall"], "did you mean 'remove'? known: "),
        (["config", "ls"], "did you mean 'list'? known: "),
        (["profile", "new", "x"], "did you mean 'create'? known: "),
        (["profile", "renmae", "x"], "did you mean 'rename'? known: "),
        (["profile", "list", "--colum", "x"], "unknown option: --colum; did you mean --columns?\n"),
        (["doctor", "--verbos"], "error: unknown option: --verbos; did you mean --verbose?\n"),
    ],
)
def test_a_wrong_guess_is_answered_with_what_it_meant(argv: list[str], said: str) -> None:
    result = invoke_root(argv)

    assert result.exit_code == 2
    assert said in result.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ["login"],  # near `plugin`, and no slip of it
        ["profile", "list", "--bogus"],
        ["profile", "delet", "x"],  # a command that takes away is never a spelling fix
    ],
)
def test_an_unrelated_or_dangerous_guess_is_not_offered(argv: list[str]) -> None:
    result = invoke_root(argv)

    assert result.exit_code == 2
    assert "did you mean" not in result.stderr


def test_a_command_not_offered_is_still_listed() -> None:
    result = invoke_root(["profile", "delet", "x"])

    assert "known: list, show, current, create, delete, rename" in result.stderr


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["--verbos", "doctor"], "error: unknown option: --verbos; did you mean --verbose?\n"),
        (["--profil", "x", "doctor"], "error: unknown option: --profil; did you mean --profile?\n"),
        (["config", "--bogus"], "error: unknown option: --bogus\n"),
    ],
)
def test_a_mistyped_root_option_is_an_unknown_option(argv: list[str], said: str) -> None:
    result = invoke_root(argv)

    assert result.exit_code == 2
    assert result.stderr == said


@pytest.mark.parametrize(
    ("argv", "hint"),
    [
        (["help"], "hint: run `untaped --help`"),
        (["help", "config", "get"], "hint: run `untaped config get --help`"),
        (["config", "help"], "hint: run `untaped config --help`"),
        (["version"], "hint: run `untaped --version`"),
        (["nosuch"], "hint: run `untaped --help`"),  # the list of commands was cut
    ],
)
def test_an_unknown_command_ends_with_where_to_look(argv: list[str], hint: str) -> None:
    result = invoke_root(argv)

    assert result.exit_code == 2
    assert result.stderr.splitlines()[-1] == hint


def test_a_list_that_names_every_command_needs_no_hint() -> None:
    result = invoke_root(["config", "nosuch"])

    assert "hint:" not in result.stderr
