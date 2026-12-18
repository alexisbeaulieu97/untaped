"""``resolve``: one precedence, one refusal, every missing name at once; ``terminal_ask``."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from untaped.sdk import UsageError
from untaped.sdk.prompt import PromptChoice
from untaped_values.api import Input, InputError, Vars, resolve, terminal_ask


class _Answers:
    """An ``Ask`` that answers from a dict and records what it was asked."""

    def __init__(self, **answers: object) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str]] = []

    def __call__(self, name: str, spec: Input, *, label: str) -> object:
        self.asked.append((name, label))
        return self.answers[name]


def test_the_first_given_mapping_wins_then_the_default_then_an_answer() -> None:
    specs = {
        "flag": Input(type="int"),
        "file": Input(type="int"),
        "default": Input(type="int", default="3"),
        "asked": Input(type="int"),
    }
    ask = _Answers(asked="4")

    resolved = resolve(
        specs, [{"flag": "1"}, {"flag": "9", "file": "2", "default": "8"}], ask=ask, label="t"
    )

    assert resolved.values == {"flag": 1, "file": 2, "default": 8, "asked": 4}
    assert resolved.asked == ("asked",)
    assert resolved.missing == ()
    assert ask.asked == [("asked", "t")]


def test_the_default_applies_when_nothing_is_given() -> None:
    assert resolve({"n": Input(type="int", default="3")}, []).values == {"n": 3}


def test_a_name_nothing_declares_is_a_usage_error_naming_the_declared_ones() -> None:
    with pytest.raises(UsageError, match=r"^unknown input: typo; declared: a, b$") as caught:
        resolve({"a": Input(), "b": Input(default="x")}, [{"a": "1"}, {"typo": "x"}])
    assert caught.value.exit_code == 2
    with pytest.raises(UsageError, match=r"^unknown inputs: x, y; declared: \(none\)$"):
        resolve({}, [{"y": 1, "x": 2}])


def test_a_name_another_file_in_the_run_declares_is_accepted_and_ignored() -> None:
    resolved = resolve({"a": Input()}, [{"a": "1", "other": "2"}], known=["other"])
    assert resolved.values == {"a": "1"}


def test_without_ask_every_missing_name_is_listed_at_once() -> None:
    specs = {"a": Input(), "b": Input(default="x"), "c": Input()}
    resolved = resolve(specs, [])
    assert resolved.missing == ("a", "c")
    assert resolved.values == {"b": "x"}


def test_nothing_is_asked_when_one_missing_input_cannot_be() -> None:
    ask = _Answers(a="1")
    resolved = resolve({"a": Input(), "labels": Input(type="dict")}, [], ask=ask)
    assert resolved.missing == ("a", "labels")
    assert ask.asked == []


def test_a_list_is_asked_and_its_comma_separated_answer_split() -> None:
    resolved = resolve({"cols": Input(type="list")}, [], ask=_Answers(cols="name, owner"))
    assert resolved.values == {"cols": ["name", "owner"]}
    assert resolved.asked == ("cols",)


def test_an_answer_is_converted_and_a_bad_one_names_the_input() -> None:
    with pytest.raises(InputError, match="input 'n': cannot coerce value to int"):
        resolve({"n": Input(type="int")}, [], ask=_Answers(n="x"))


@dataclass
class _Terminal:
    """Just enough of a terminal for ``terminal_ask``."""

    can_prompt: bool = True
    answer: str = "typed"
    asked: list[tuple[str, str]] = field(default_factory=list)
    typed: list[str] = field(default_factory=list)
    """The next answers, in order; ``answer`` once they run out."""

    def _next(self) -> str:
        return self.typed.pop(0) if self.typed else self.answer

    def text(self, message: str, **_: Any) -> str:
        self.asked.append(("text", message))
        return self._next()

    def secret(self, message: str, **_: Any) -> str:
        self.asked.append(("secret", message))
        return self._next()

    def confirm(self, message: str, **_: Any) -> bool:
        self.asked.append(("confirm", message))
        return True

    def select(self, message: str, choices: Sequence[PromptChoice[Any]], **_: Any) -> Any:
        self.asked.append(("select", message))
        return choices[-1].value


def test_terminal_ask_is_none_without_a_terminal_or_with_non_interactive() -> None:
    assert terminal_ask(_Terminal(can_prompt=False), Vars()) is None  # type: ignore[arg-type]
    assert terminal_ask(_Terminal(), Vars(non_interactive=True)) is None  # type: ignore[arg-type]


def test_terminal_ask_hides_a_secret_and_picks_a_choice() -> None:
    terminal = _Terminal()
    ask = terminal_ask(terminal, Vars())  # type: ignore[arg-type]
    assert ask is not None

    assert ask("owner", Input(description="Owning team."), label="") == "typed"
    assert ask("token", Input(secret=True), label="/work/api") == "typed"
    assert ask("env", Input(type="choice", choices=("dev", "prod")), label="") == "prod"
    assert ask("cols", Input(type="list", description="Columns."), label="") == "typed"
    assert ask("tags", Input(type="list"), label="") == "typed"

    assert terminal.asked == [
        ("text", "owner (Owning team.)"),
        ("secret", "token for /work/api"),
        ("select", "env"),
        ("text", "cols (Columns.; comma-separated)"),
        ("text", "tags (comma-separated)"),
    ]


def test_terminal_ask_asks_again_when_an_answer_does_not_convert(
    capsys: pytest.CaptureFixture[str],
) -> None:
    terminal = _Terminal(typed=["abc", "1.5", "3"])
    ask = terminal_ask(terminal, Vars())  # type: ignore[arg-type]
    assert ask is not None
    resolved = resolve({"count": Input(type="int")}, [], ask=ask, label="src/pkg")
    assert resolved.values == {"count": 3}
    assert terminal.asked == [("text", "count for src/pkg")] * 3
    said = capsys.readouterr().err
    assert said.count("input 'count': cannot coerce value to int") == 2
    assert "abc" not in said  # the answer may be a secret: never repeated


def test_terminal_ask_asks_a_secret_again_without_showing_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    terminal = _Terminal(typed=["hunter2", "7"])
    ask = terminal_ask(terminal, Vars())  # type: ignore[arg-type]
    assert ask is not None
    assert resolve({"pin": Input(type="int", secret=True)}, [], ask=ask).values == {"pin": 7}
    assert terminal.asked == [("secret", "pin")] * 2
    assert "hunter2" not in capsys.readouterr().err


def test_terminal_ask_asks_a_bool_as_a_yes_or_no_question() -> None:
    terminal = _Terminal()
    ask = terminal_ask(terminal, Vars())  # type: ignore[arg-type]
    assert ask is not None
    spec = Input(type="bool", description="Sign commits.")
    assert resolve({"sign": spec}, [], ask=ask, label="git").values == {"sign": True}
    assert terminal.asked == [("confirm", "sign for git (Sign commits.)")]


def test_a_value_given_by_flag_that_does_not_convert_still_fails() -> None:
    terminal = _Terminal()
    ask = terminal_ask(terminal, Vars())  # type: ignore[arg-type]
    with pytest.raises(InputError, match="input 'count': cannot coerce value to int"):
        resolve({"count": Input(type="int")}, [{"count": "abc"}], ask=ask)
    assert terminal.asked == []


def test_a_text_input_given_a_bare_number_or_bool_warns_to_quote_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    specs = {
        "python": Input(type="str"),
        "public": Input(type="str"),
        "token": Input(type="str", secret=True),
        "count": Input(type="int"),
    }

    resolved = resolve(specs, [{"python": 3.1, "public": True, "token": 1.5, "count": 2.0}])

    assert resolved.values == {"python": "3.1", "public": "True", "token": "1.5", "count": 2}
    said = capsys.readouterr().err
    assert (
        "input 'python' is text but was given the number 3.1; quote the value where it "
        "is set to keep its spelling"
    ) in said
    assert "input 'public' is text but was given the boolean True;" in said
    assert "input 'token' is text but was given a number;" in said
    assert "1.5" not in said  # a secret's value is never repeated
    assert "count" not in said
