"""A near spelling is offered only for a slip of the hand, and never replaces what exists."""

from __future__ import annotations

import pytest

from untaped.sdk._near import did_you_mean, near, with_guess


@pytest.mark.parametrize(
    ("word", "names", "like"),
    [
        ("conifg", ["docs", "config", "profile"], ["config"]),
        ("prd", ["default", "prod"], ["prod"]),
        ("githb", ["arc", "github", "kite"], ["github"]),
        ("Prod", ["prod"], ["prod"]),
        ("lsit", ["list", "get"], ["list"]),  # two letters the wrong way round, in a short word
        ("acr", ["arc", "kite"], ["arc"]),
        ("stat", ["stats", "state", "list"], ["stats", "state"]),
    ],
)
def test_a_slip_of_the_hand_gets_its_name(word: str, names: list[str], like: list[str]) -> None:
    assert near(word, names) == like


@pytest.mark.parametrize(
    ("word", "names"),
    [
        ("login", ["plugin"]),
        ("resume", ["remove"]),
        ("remove", ["rename"]),
        ("list", ["links"]),
        ("create", ["rename"]),
        ("bogus", ["columns", "format"]),
        ("prod", ["prod"]),  # a name is never its own guess
    ],
)
def test_an_unrelated_word_gets_no_guess(word: str, names: list[str]) -> None:
    assert near(word, names) == []


def test_the_question_names_one_two_or_more() -> None:
    assert did_you_mean(["a"]) == "did you mean 'a'?"
    assert did_you_mean(["a", "b"]) == "did you mean 'a' or 'b'?"
    assert did_you_mean(["a", "b", "c"]) == "did you mean 'a', 'b' or 'c'?"
    assert did_you_mean(["--online"], quoted=False) == "did you mean --online?"


def test_a_guess_comes_before_what_exists_and_never_replaces_it() -> None:
    assert with_guess("x not found", ["a"], ["a", "b"]) == (
        "x not found; did you mean 'a'? known: a, b"
    )
    assert with_guess("x not found", [], ["a", "b"]) == "x not found; known: a, b"
    assert with_guess("x not found", [], []) == "x not found; known: none"
    assert with_guess("x not found", ["a"]) == "x not found; did you mean 'a'?"
    assert with_guess("x not found", []) == "x not found"
