"""A wrong command word or option is answered by meaning before spelling, and never dangerously."""

from __future__ import annotations

import pytest

from untaped.runtime.wrong_guess import command_guess, listed, option_guess


@pytest.mark.parametrize(
    ("word", "siblings", "like"),
    [
        ("remove", ["list", "create", "delete", "rename"], ["delete"]),
        ("delete", ["create", "archive", "remove"], ["remove"]),
        ("rm", ["add", "remove"], ["remove"]),
        ("uninstall", ["list", "install", "remove"], ["remove"]),
        ("logout", ["login", "list", "forget"], ["forget"]),
        ("unset", ["get", "set", "delete"], ["delete"]),
        ("ls", ["get", "list"], ["list"]),
        ("show", ["list", "get", "set"], ["get"]),
        ("get", ["list", "show"], ["show"]),
        ("new", ["list", "create"], ["create"]),
        ("init", ["list", "add"], ["add"]),
        ("create", ["list", "add", "install"], ["add", "install"]),
        ("refresh", ["list", "sync"], ["sync"]),
        ("update", ["list", "refresh"], ["refresh"]),
        ("launch", ["list", "run"], ["run"]),
        ("whoami", ["ping", "schema"], ["ping"]),
        ("ping", ["whoami", "repos"], ["whoami"]),
        ("Remove", ["delete"], ["delete"]),
    ],
)
def test_a_word_is_answered_with_the_sibling_that_means_the_same(
    word: str, siblings: list[str], like: list[str]
) -> None:
    assert command_guess(word, siblings) == like


def test_meaning_wins_over_a_nearer_spelling() -> None:
    assert command_guess("remove", ["rename", "delete"]) == ["delete"]


def test_a_word_no_sibling_means_falls_back_to_spelling() -> None:
    assert command_guess("conifg", ["docs", "config"]) == ["config"]
    assert command_guess("list", ["links", "search"]) == []
    assert command_guess("create", ["rename", "delete"]) == []
    assert command_guess("login", ["plugin", "config"]) == []


@pytest.mark.parametrize(
    ("word", "destructive"),
    [("resume", "remove"), ("prone", "prune"), ("remov", "remove"), ("delta", "delete")],
)
def test_a_command_that_takes_away_is_never_a_spelling_fix(word: str, destructive: str) -> None:
    assert command_guess(word, ["list", destructive]) == []


def test_a_word_is_never_answered_with_its_opposite() -> None:
    assert command_guess("unarchive", ["archive", "list"]) == []
    assert command_guess("uninstall", ["install", "list"]) == []


@pytest.mark.parametrize(
    ("option", "like"),
    [
        ("--org", ["--organization"]),
        ("--org=Default", ["--organization"]),
        ("--out", ["--out-dir"]),
        ("--verbos", ["--verbose"]),
        ("--columsn", ["--columns"]),
        ("--fo", ["--follow", "--format"]),
        ("--bogus", []),
        ("--o", []),  # too short to go by
        ("-x", []),
        ("--", []),
    ],
)
def test_an_option_is_completed_before_it_is_respelled(option: str, like: list[str]) -> None:
    names = ["--organization", "--out-dir", "--format", "--follow", "--columns", "--verbose", "-f"]
    assert option_guess(option, names) == like


def test_an_option_that_begins_too_many_gets_no_guess() -> None:
    assert option_guess("--out", ["--out-dir", "--output", "--outline"]) == []


def test_a_long_list_of_commands_is_cut() -> None:
    assert listed(["a", "b"]) == (["a", "b"], False)
    names = [f"c{index}" for index in range(9)]
    assert listed(names) == ([*names[:8], "…"], True)
