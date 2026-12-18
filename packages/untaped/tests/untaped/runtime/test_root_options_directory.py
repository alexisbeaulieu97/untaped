"""``-C DIR`` runs any command as if untaped had been started in ``DIR``, for that run only."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import BaseModel, Field

from untaped.runtime import bootstrap
from untaped.runtime.registry import PluginCandidate
from untaped.runtime.root_options import working_directory_kept
from untaped.sdk import Command, Output, Plugin, Positional, Record
from untaped.sdk.fields import Short
from untaped.sdk.testing import Ran, install

pytestmark = pytest.mark.usefixtures("fresh_composition")


class Place(Record):
    """Where a command ran and what it was handed."""

    cwd: str
    file: str | None = None


class Where(Command):
    """Print the working directory, and FILE as it resolves from there."""

    file: Positional[str | None] = Field(None, description="A path, as typed.")
    output: Output[Place]

    def run(self) -> Iterator[Place]:
        file = None if self.file is None else str(Path(self.file).resolve())
        yield Place(cwd=str(Path.cwd()), file=file)


class HereSettings(BaseModel):
    """Nothing to configure."""


class Here(Plugin):
    """A plugin whose command says where it runs."""

    settings = HereSettings
    commands = (Where,)
    records = (Place,)


@pytest.fixture
def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The directory untaped is started in, holding ``repo/sub``."""
    (tmp_path / "repo" / "sub").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path.resolve()


def _run(*args: str) -> Ran:
    return install(Here).cli([*args, "-f", "json"])


def _cwd(*args: str) -> str:
    ran = _run(*args)
    assert ran.exit == 0, ran.stderr
    (row,) = ran.rows_as(Place)
    return row.cwd


def test_the_command_runs_in_the_directory_named(start: Path) -> None:
    assert _cwd("-C", "repo", "here", "where") == str(start / "repo")


@pytest.mark.parametrize(
    "line",
    [
        ["here", "-C", "repo", "where"],
        ["here", "where", "-C", "repo"],
        ["-C=repo", "here", "where"],
        ["here", "-C=repo", "where"],
        ["here", "where", "-C=repo"],
        # no letter of the value is a short flag: not -v, -q or -h, nor the command's -f
        ["here", "where", "-C=repo/../repo/./"],
    ],
)
def test_it_goes_anywhere_a_global_option_does(start: Path, line: list[str]) -> None:
    assert _cwd(*line) == str(start / "repo")


def test_an_absolute_directory_is_taken_as_it_is(start: Path) -> None:
    assert _cwd("-C", str(start / "repo" / "sub"), "here", "where") == str(start / "repo" / "sub")


def test_a_second_one_is_read_from_the_first(start: Path) -> None:
    assert _cwd("-C", "repo", "-C", "sub", "here", "where") == str(start / "repo" / "sub")


def test_a_path_the_command_is_given_is_read_from_there(start: Path) -> None:
    ran = _run("-C", "repo", "here", "where", "sub/a.txt")
    (row,) = ran.rows_as(Place)
    assert row.file == str(start / "repo" / "sub" / "a.txt")


def test_the_working_directory_is_back_once_the_run_ends(start: Path) -> None:
    _cwd("-C", "repo", "here", "where")
    assert Path.cwd() == start


@pytest.mark.parametrize("missing", ["nowhere", "repo/file.txt"])
def test_a_path_that_is_no_directory_is_a_usage_error(start: Path, missing: str) -> None:
    (start / "repo" / "file.txt").write_text("", encoding="utf-8")
    ran = _run("-C", missing, "here", "where")
    assert ran.exit == 2
    assert f"-C: cannot enter {missing}: " in "".join(ran.stderr)
    assert Path.cwd() == start


def test_an_empty_path_names_no_folder(start: Path) -> None:
    ran = _run("-C", "", "here", "where")
    assert ran.exit == 2
    assert "-C: an empty path names no folder" in "".join(ran.stderr)


def _gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the working directory one that no longer exists, until the test ends."""
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()


def test_a_command_run_in_a_folder_that_is_gone_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gone(tmp_path, monkeypatch)
    ran = _run("here", "where")
    assert ran.exit == 2
    (failure,) = ran.diagnostics
    assert failure.message == "the working directory no longer exists"


def test_a_folder_named_with_it_is_entered_from_one_that_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "repo").mkdir()
    _gone(tmp_path, monkeypatch)
    assert _cwd("-C", str(tmp_path / "repo"), "here", "where") == str(tmp_path.resolve() / "repo")


def test_it_expects_a_value(start: Path) -> None:
    ran = _run("here", "where", "-C")
    assert ran.exit == 2
    assert "-C expects a value" in "".join(ran.stderr)


def test_it_is_written_apart_from_a_cluster_of_short_flags(start: Path) -> None:
    ran = _run("here", "where", "-vC", "repo")
    assert ran.exit == 2
    assert Path.cwd() == start


def test_a_working_directory_that_is_gone_is_not_come_back_to(tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    os.chdir(gone)
    gone.rmdir()
    with working_directory_kept():
        os.chdir(tmp_path)
    assert Path.cwd() == tmp_path.resolve()


def test_a_directory_removed_during_the_run_is_left(start: Path) -> None:
    with working_directory_kept():
        os.chdir(start / "repo" / "sub")
        (start / "repo" / "sub").rmdir()
    assert Path.cwd() == start


@pytest.mark.parametrize("value", ["hq", "vendor", "fixtures"])
def test_a_value_after_the_equals_sign_is_never_read_as_short_flags(
    start: Path, value: str
) -> None:
    (start / value).mkdir()
    assert _cwd("here", "where", f"-C={value}") == str(start / value)


def test_a_start_directory_removed_during_the_run_ends_the_run_as_it_was(start: Path) -> None:
    work = start / "repo" / "sub"
    os.chdir(work)
    with working_directory_kept():
        os.chdir(start)
        work.rmdir()  # what `project remove` does to the folder it was started in
    assert Path.cwd() == start


def test_root_help_lists_it(start: Path) -> None:
    ran = install(Here).cli(["--help"])
    assert "-C" in ran.stdout
    assert "Run as if untaped was started in this directory" in " ".join(ran.stdout.split())


class Clash(Command):
    """Declare ``-C`` for itself."""

    count: Annotated[int, Short("-C")] = Field(0, description="How many.")

    def run(self) -> None:
        return None


class Clashing(Plugin):
    """A plugin whose command takes the root's ``-C``."""

    settings = HereSettings
    commands = (Clash,)


def test_a_command_may_not_take_the_letter_for_itself() -> None:
    candidate = PluginCandidate(distribution="untaped-clashing", name="clashing", target=Clashing)
    bootstrap.build_root_app(candidates=[candidate])
    (record,) = bootstrap.composition().quarantine
    assert "-C is a root option" in record.detail
