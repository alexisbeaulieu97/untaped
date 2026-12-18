"""A setting that names a file untaped reads: a write naming a missing one warns and stands.

A script may set the path before it places the file, so the write is never
refused; its warning says what the read will fail with. An empty value
names no file, wherever it was written.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core_test_support.commands.support import (
    WizProfile,
    compose,
    config_root,
    make_plugin,
    write_config,
    written_profile,
)
from untaped.core.commands.setup_write import write_setting
from untaped.sdk.testing import CliInvoker, CliResult

pytestmark = pytest.mark.usefixtures("_isolated_config")

SERVER = "format_version: 2\nwiz: {server: {url: https://wiz.example.com}}\n"


def _config(*args: str) -> CliResult:
    return CliInvoker().invoke(config_root(make_plugin("wiz", settings=WizProfile)), list(args))


@pytest.fixture
def _server(_isolated_config: Path) -> None:
    write_config(_isolated_config, SERVER)


@pytest.mark.usefixtures("_server")
def test_a_ca_file_that_does_not_exist_is_saved_with_a_warning(
    _isolated_config: Path, tmp_path: Path
) -> None:
    missing = tmp_path / "later" / "ca.pem"

    result = _config("set", "wiz.server.verify_tls", str(missing))

    assert result.exit_code == 0, result.output
    assert f"warning: the CA file {missing} does not exist" in result.stderr
    assert written_profile(_isolated_config, "default")["wiz"]["server"]["verify_tls"] == str(
        missing
    )


@pytest.mark.usefixtures("_server")
@pytest.mark.parametrize("value", ["true", "false", "{ca}"])
def test_a_value_naming_no_missing_file_says_nothing_more(tmp_path: Path, value: str) -> None:
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")

    result = _config("set", "wiz.server.verify_tls", value.format(ca=ca))

    assert result.exit_code == 0, result.output
    assert "warning" not in result.stderr


def test_a_ca_bundle_that_does_not_exist_is_saved_with_doctors_words(
    _isolated_config: Path, tmp_path: Path
) -> None:
    missing = tmp_path / "bundle.pem"

    result = _config("set", "untaped.http.ca_bundle_path", str(missing))

    assert result.exit_code == 0, result.output
    assert (
        f"warning: untaped.http.ca_bundle_path points to a missing file: {missing}" in result.stderr
    )
    assert written_profile(_isolated_config, "default")["untaped"]["http"] == {
        "ca_bundle_path": str(missing)
    }


def test_the_setup_screens_row_write_warns_as_config_set_does(tmp_path: Path) -> None:
    compose()
    missing = tmp_path / "bundle.pem"

    change = write_setting(
        "untaped.http.ca_bundle_path", str(missing), profile="default", expected=None
    )

    assert change.outcome.action == "updated"
    assert ("warning", f"untaped.http.ca_bundle_path points to a missing file: {missing}") in (
        change.notes
    )


def test_an_empty_ca_file_written_by_hand_fails_as_config_set_refuses_it(
    _isolated_config: Path,
) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\nwiz: {server: {url: https://wiz.example.com, verify_tls: ''}}\n",
    )

    result = _config("get", "wiz.server.verify_tls")

    assert result.exit_code != 0
    assert "wiz.server.verify_tls: an empty path names no file" in result.stderr


def test_an_empty_ca_bundle_written_by_hand_fails_as_config_set_refuses_it(
    _isolated_config: Path,
) -> None:
    write_config(_isolated_config, "format_version: 2\nuntaped: {http: {ca_bundle_path: ''}}\n")

    result = _config("get", "untaped.http.ca_bundle_path")
    refused = _config("set", "untaped.http.ca_bundle_path", "")

    assert result.exit_code != 0
    assert "untaped.http.ca_bundle_path: an empty path names no file" in result.stderr
    assert "an empty path names no file" in refused.stderr
