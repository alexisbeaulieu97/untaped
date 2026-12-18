"""The inline ``# untaped: allow <rule>`` marker, as the file rules honour it."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from untaped_lint.domain.allow import allows
from untaped_lint.infrastructure.files import allowed_violations, source_files
from untaped_lint.providers.conventions.layering import layering_violations

# Each flagged line allows its own rule or a different one.
_PACKAGE = {
    "__init__.py": '"""Allow demo."""',
    "errors.py": '"""Allow demo errors."""',
    "commands/__init__.py": '"""Allow demo commands."""',
    "commands/a.py": "a = None",
    "commands/b.py": "b = None",
    "api.py": """
        \"\"\"Allow demo api.\"\"\"

        from allowdemo.commands.a import a  # untaped: allow layer
        from allowdemo.commands.b import b  # untaped: allow print
        """,
}


@pytest.fixture
def allowdemo(tmp_path: Path) -> Path:
    """The ``allowdemo`` package's source directory, written under ``tmp_path``."""
    for name, body in _PACKAGE.items():
        path = tmp_path / "allowdemo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(body).lstrip(), encoding="utf-8")
    return tmp_path / "allowdemo"


def test_the_marker_suppresses_only_its_own_layer_violation(allowdemo: Path) -> None:
    files = list(source_files(allowdemo))
    assert layering_violations("allowdemo", allowdemo, files) == [
        "allowdemo/api.py:4::layer::allowdemo.api -> allowdemo.commands.b"
    ]


def test_a_marker_a_rule_honours_is_noted_with_the_violation_it_hid(allowdemo: Path) -> None:
    """The run counts it; the marker for another rule on line 4 hid nothing."""
    with allowed_violations() as allowed:
        layering_violations("allowdemo", allowdemo, list(source_files(allowdemo)))
    assert [(each.path, each.line, each.rule) for each in allowed] == [
        (allowdemo / "api.py", 3, "layer")
    ]


def test_a_marker_on_a_line_that_breaks_nothing_is_not_noted(allowdemo: Path) -> None:
    (allowdemo / "api.py").write_text("import os  # untaped: allow layer\n", encoding="utf-8")
    with allowed_violations() as allowed:
        assert layering_violations("allowdemo", allowdemo, list(source_files(allowdemo))) == []
    assert allowed == []


def test_a_keyed_marker_suppresses_the_rule(tmp_path: Path) -> None:
    source_dir = tmp_path / "allowdemo"
    (source_dir / "commands").mkdir(parents=True)
    (source_dir / "commands" / "run.py").write_text("a = None\n", encoding="utf-8")
    api = source_dir / "api.py"
    api.write_text(
        "from allowdemo.commands.run import a  # untaped: allow lint.layer\n", encoding="utf-8"
    )
    assert layering_violations("allowdemo", source_dir, list(source_files(source_dir))) == []


def test_a_form_feed_above_the_marked_line_does_not_move_the_marker(tmp_path: Path) -> None:
    source_dir = tmp_path / "allowdemo"
    (source_dir / "commands").mkdir(parents=True)
    (source_dir / "commands" / "run.py").write_text("a = None\n", encoding="utf-8")
    (source_dir / "api.py").write_text(
        "x = 1\n\x0c\nfrom allowdemo.commands.run import a  # untaped: allow layer\n",
        encoding="utf-8",
    )
    assert layering_violations("allowdemo", source_dir, list(source_files(source_dir))) == []


def test_a_marker_naming_another_key_allows_nothing() -> None:
    assert not allows(["print('x')  # untaped: allow house.print"], 1, "print")


LINES = [
    "x = 1",
    "data = sys.stdin.read()  # untaped: allow sys-stdin",
    "print(x)  # untaped: allow sys-stdin, print",
    "y = 2  # untaped: allow print",
]


def test_marker_on_the_line_allows_that_rule() -> None:
    assert allows(LINES, 2, "sys-stdin")


def test_comma_list() -> None:
    assert allows(LINES, 3, "print") and allows(LINES, 3, "sys-stdin")


def test_wrong_rule_does_not_allow() -> None:
    assert not allows(LINES, 4, "sys-stdin")


def test_wrong_line_does_not_allow() -> None:
    assert not allows(LINES, 1, "sys-stdin")


def test_a_rule_name_prefix_does_not_allow() -> None:
    assert not allows(["x  # untaped: allow sys-stdin-extra"], 1, "sys-stdin")


def test_a_line_past_the_end_does_not_allow() -> None:
    assert not allows(LINES, 5, "print")


def test_a_rule_named_with_its_key_allows_it() -> None:
    lines = ["x  # untaped: allow lint.error-case, print"]
    assert allows(lines, 1, "error-case") and allows(lines, 1, "print")


def test_a_keyed_name_allows_only_its_own_rule() -> None:
    assert not allows(["x  # untaped: allow lint.error-case"], 1, "print")
