"""``config set`` and ``config unset`` repair a section that is already invalid.

A write is refused for the errors it introduces, never for the ones the
section already had, so a file with two broken keys is repaired one key at a
time, in any order. A write to the base that leaves a named profile invalid
says so, and a project's broken section names the project's file.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel, HttpUrl, model_validator

from core_test_support.commands.support import (
    config_root,
    make_plugin,
    plugin_candidate,
    write_config,
)
from untaped.runtime import bootstrap
from untaped.runtime.config_file import read_config_dict
from untaped.runtime.folder_layer import forget_folder_layer
from untaped.sdk.testing import CliInvoker, CliResult, invoke_cli, make_project

pytestmark = pytest.mark.usefixtures("_isolated_config")


class RepServer(BaseModel):
    url: HttpUrl
    verify_tls: bool = True


class RepProfile(BaseModel):
    """Section ``rep``: a number, and a server whose URL is required once it is set."""

    page_size: int = 200
    server: RepServer | None = None


TWO_BROKEN = "format_version: 2\nrep:\n  page_size: abc\n  server:\n    verify_tls: false\n"


def _config(*args: str) -> CliResult:
    return CliInvoker().invoke(config_root(make_plugin("rep", settings=RepProfile)), list(args))


@pytest.mark.parametrize(
    "steps",
    [
        (("set", "rep.server.url", "https://rep.example.com"), ("set", "rep.page_size", "100")),
        (("set", "rep.page_size", "100"), ("set", "rep.server.url", "https://rep.example.com")),
        (("unset", "rep.page_size"), ("unset", "rep.server.verify_tls")),
        (("unset", "rep.server.verify_tls"), ("unset", "rep.page_size")),
    ],
)
def test_two_broken_keys_are_repaired_one_at_a_time_in_any_order(
    _isolated_config: Path, steps: tuple[tuple[str, ...], ...]
) -> None:
    write_config(_isolated_config, TWO_BROKEN)

    for step in steps:
        result = _config(*step)
        assert result.exit_code == 0, result.output

    assert _config("get", "rep.page_size").exit_code == 0


def test_a_write_is_still_refused_for_the_error_it_introduces(_isolated_config: Path) -> None:
    broken = "format_version: 2\nrep:\n  page_size: abc\n"
    write_config(_isolated_config, broken)

    result = _config("set", "rep.server.verify_tls", "false")

    assert result.exit_code != 0, result.output
    assert "invalid value for 'rep.server.verify_tls': rep.server.url: Field required" in (
        result.stderr
    )
    assert "page_size" not in result.stderr
    assert _isolated_config.read_text() == broken


def test_an_unset_is_still_refused_for_the_error_it_introduces(_isolated_config: Path) -> None:
    broken = (
        "format_version: 2\nrep:\n  page_size: abc\n"
        "  server:\n    url: https://rep.example.com\n    verify_tls: false\n"
    )
    write_config(_isolated_config, broken)

    result = _config("unset", "rep.server.url")

    assert result.exit_code != 0, result.output
    assert (
        "unsetting 'rep.server.url' would leave profile 'default' invalid: "
        "rep.server.url: Field required"
    ) in result.stderr
    assert read_config_dict(_isolated_config)["rep"]["server"]["url"] == "https://rep.example.com"


class Pair(BaseModel):
    low: int = 0
    high: int = 10

    @model_validator(mode="after")
    def _ordered(self) -> Pair:
        if self.low > self.high:
            raise ValueError("low is above high")
        return self


class PairProfile(BaseModel):
    """Section ``par``: a map whose entries each hold two numbers in order."""

    pairs: dict[str, Pair] = {}


def test_a_written_key_is_never_left_invalid_even_as_it_was(_isolated_config: Path) -> None:
    """The file's own broken value, written again differently, is the write's error."""
    broken = "format_version: 2\npar:\n  pairs:\n    a: {low: 5, high: 1}\n"
    write_config(_isolated_config, broken)
    app = config_root(make_plugin("par", settings=PairProfile))

    result = CliInvoker().invoke(app, ["set", "par.pairs", '{"a": {"low": 7, "high": 1}}'])

    assert result.exit_code != 0, result.output
    assert "low is above high" in result.stderr
    assert _isolated_config.read_text() == broken


LAYERED = """\
format_version: 2
rep: {server: {url: https://rep.example.com}}
profiles:
  adds: {rep: {server: {verify_tls: false}}}
  own: {rep: {server: {url: https://own.example.com}}}
  other: {rep: {page_size: 5}}
"""


@pytest.mark.parametrize(
    ("args", "verb"), [((), "leaves"), (("--dry-run",), "would leave")], ids=["run", "dry-run"]
)
def test_unsetting_a_base_key_names_each_profile_it_leaves_invalid(
    _isolated_config: Path, args: tuple[str, ...], verb: str
) -> None:
    write_config(_isolated_config, LAYERED)

    result = _config("unset", "rep.server.url", *args)

    assert result.exit_code == 0, result.output
    warnings = [line for line in result.stderr.splitlines() if line.startswith("warning:")]
    assert warnings == [
        f"warning: unsetting rep.server.url {verb} profile adds invalid: "
        "rep.server.url: Field required"
    ]


def test_a_profile_that_was_already_invalid_is_not_named(_isolated_config: Path) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\nrep: {page_size: 7}\n"
        "profiles:\n  adds: {rep: {server: {verify_tls: false}}}\n",
    )

    result = _config("unset", "rep.page_size")

    assert result.exit_code == 0, result.output
    assert "warning" not in result.stderr


@pytest.mark.usefixtures("home_run")
def test_a_projects_broken_section_names_the_projects_file(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The home's file holds none of it: the mapping missing its URL is the project's."""
    write_config(_isolated_config, "format_version: 2\n")
    root = make_project(tmp_path / "PROJ-1").root
    file = root / ".untaped" / "config.yml"
    file.write_text("rep: {server: {verify_tls: false}}\n", encoding="utf-8")
    file.chmod(0o600)
    monkeypatch.chdir(root)
    forget_folder_layer()
    app = bootstrap.build_root_app(
        candidates=[plugin_candidate(make_plugin("rep", settings=RepProfile))]
    ).meta

    result = invoke_cli(app, ["config", "get", "rep.page_size"])

    forget_folder_layer()
    assert result.exit_code != 0, result.output
    assert f"invalid config section 'rep' in {file}: rep.server.url: Field required" in (
        result.stderr.replace("\n", " ")
    )
