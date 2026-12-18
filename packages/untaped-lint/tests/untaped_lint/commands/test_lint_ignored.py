"""``untaped lint`` says how many findings its ignore lists and markers hid."""

from __future__ import annotations

from pathlib import Path

import pytest

from lint_fake_records import Widget
from lint_fakes import Acme, pipe
from lint_test_support import Result, run
from untaped_lint.settings import LintSettings

WIDGET = pipe(Widget(name="w"))

LINT_YML = """\
version: 1
name: house
linters:
  house:
    rules: .untaped/lint
ignore:
  - house.no-print:src/legacy/**
"""

NO_PRINT = '''\
"""No print() in library code."""

from collections.abc import Iterator

from untaped_lint.api import FileLocation, Finding, Tree, finding, rule, target_of


@rule(severity="error")
def no_print(tree: Tree) -> Iterator[Finding]:
    """No print() in library code."""
    for file in tree.files("src/**/*.py"):
        for number, line in enumerate(file.lines, start=1):
            if "print(" in line:
                yield finding(
                    no_print,
                    target_of(file),
                    "print()",
                    location=FileLocation(path=file.path, line=number),
                )
'''


@pytest.fixture(autouse=True)
def _in_an_empty_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _piped(*args: str, settings: LintSettings | None = None) -> Result:
    return run(
        ["--stdin", *args],
        input=WIDGET,
        providers={"acme": [Acme]},
        settings=() if settings is None else settings,
    )


def _repository(root: Path) -> None:
    files = {
        ".untaped/lint.yml": LINT_YML,
        ".untaped/lint/no_print.py": NO_PRINT,
        "src/legacy/a.py": "print(1)\n",
        "src/b.py": "print(1)  # untaped: allow house.no-print\n",
        "src/c.py": "print(1)\n",
    }
    (root / ".git").mkdir()
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_a_run_that_hid_nothing_says_nothing_of_it() -> None:
    assert "lint: 1 error, 1 warning\n" in _piped().stderr


def test_the_profile_s_list_is_counted() -> None:
    result = _piped(settings=LintSettings(ignore=["acme.wide"]))
    assert "lint: 0 errors, 1 warning, 1 ignored\n" in result.stderr


def test_an_ignore_option_is_counted() -> None:
    result = _piped("--ignore", "acme.wide", "--ignore", "acme.tall:w")
    assert "lint: 0 errors, 0 warnings, 2 ignored\n" in result.stderr


def test_a_finding_two_lists_hide_is_counted_once() -> None:
    result = _piped("--ignore", "acme.wide", settings=LintSettings(ignore=["acme.wide"]))
    assert "lint: 0 errors, 1 warning, 1 ignored\n" in result.stderr


def test_a_finding_select_drops_is_not_ignored() -> None:
    result = _piped("--select", "acme.tall", "--ignore", "acme.wide")
    assert "lint: 0 errors, 1 warning\n" in result.stderr


def test_the_lint_file_s_list_and_a_marker_are_counted(tmp_path: Path) -> None:
    _repository(tmp_path)
    result = run(["-c", "target"])
    assert "lint: 1 error, 0 warnings, 2 ignored\n" in result.stderr
    assert "src/c.py" in result.stdout
    assert "ignored:" not in result.stderr  # where they were hidden is --verbose's


def test_verbose_says_where_each_was_hidden(tmp_path: Path) -> None:
    _repository(tmp_path)
    result = run(["--verbose", "--ignore", "house.no-print:src/c.py"])
    assert "lint: 0 errors, 0 warnings, 3 ignored\n" in result.stderr
    lint_yml = (tmp_path / ".untaped" / "lint.yml").resolve()
    assert (
        f"ignored: 1 by {lint_yml} ignore:, 1 by --ignore, 1 by # untaped: allow" in result.stderr
    )
