"""A text's lines, counted as an editor and Python's parser count them."""

from __future__ import annotations

import ast

import pytest

from untaped_lint.domain.lines import line_at, line_starts, split_lines


@pytest.mark.parametrize(
    ("text", "lines"),
    [
        ("", []),
        ("a", ["a"]),
        ("a\n", ["a"]),
        ("a\n\nb", ["a", "", "b"]),
        ("a\r\nb\rc\n", ["a", "b", "c"]),
        ("a\n\n", ["a", ""]),
    ],
)
def test_a_text_breaks_at_the_three_newlines(text: str, lines: list[str]) -> None:
    assert split_lines(text) == lines


@pytest.mark.parametrize("other", list("\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"))
def test_no_other_character_breaks_a_line(other: str) -> None:
    assert split_lines(f"a{other}b\nc\n") == [f"a{other}b", "c"]


def test_a_python_node_s_line_is_the_one_split_here() -> None:
    text = "x = 1\n\x0c\nforbidden()  # marked\n"
    [call] = [node for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Call)]
    assert split_lines(text)[call.lineno - 1] == "forbidden()  # marked"


def test_an_offset_s_line_counts_from_1() -> None:
    text = "ab\r\ncd\re\n"
    starts = line_starts(text)
    assert [line_at(starts, text.index(each)) for each in "abcde"] == [1, 1, 2, 2, 3]
