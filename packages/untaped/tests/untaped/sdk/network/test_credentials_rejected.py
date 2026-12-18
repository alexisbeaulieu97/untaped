"""A rejected credential: what the error says to do, by where the secret came from.

A stored login is read after ``UNTAPED_<PLUGIN>__<NAME>`` and before the
plugin's own variables. So logging in replaces a rejected stored token or
one from a conventional variable, and does nothing about one the override
variable gave: that error names the variable instead.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import HttpUrl

from core_test_support.commands.stores import install_fake_stores
from core_test_support.commands.support import (
    WIZ_TOKEN,
    WizProfile,
    WizServer,
    compose,
    make_plugin,
    write_config,
)
from core_test_support.runtime.run import holding_runs
from untaped.sdk import Service
from untaped.sdk._run import Run
from untaped.sdk.errors import ConfigError, HttpError
from untaped.sdk.network._credential_store import INDEX
from untaped.sdk.network.http import rejected_token_error

pytestmark = pytest.mark.usefixtures("_isolated_config")

URL = "https://wiz.example.com"


@pytest.fixture(autouse=True)
def _wiz(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_run: Run
) -> Iterator[None]:
    del home_run  # entered first: the composition below becomes this run's
    install_fake_stores(tmp_path, monkeypatch, "pass")
    for name in ("WIZ_TOKEN", "UNTAPED_WIZ", "UNTAPED_WIZ__TOKEN"):
        monkeypatch.delenv(name, raising=False)
    write_config(_isolated_config, f"format_version: 2\nwiz:\n  server: {{url: '{URL}'}}\n")
    with holding_runs():
        compose(make_plugin("wiz", settings=WizProfile))
        yield


def _rejected() -> ConfigError:
    cause = HttpError("HTTP 401", status_code=401, url=f"{URL}/me", system="wiz")
    return rejected_token_error(Service(WizProfile), "wiz rejected the token", cause=cause)


def test_a_rejected_stored_token_says_to_log_in() -> None:
    WIZ_TOKEN.store(WizServer(url=HttpUrl(URL)), token="tok")

    assert _rejected().hint == "run `untaped auth login wiz`"


def test_a_rejected_override_variable_is_named_instead_of_a_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The variable is read before any stored login, so logging in changes nothing."""
    WIZ_TOKEN.store(WizServer(url=HttpUrl(URL)), token="tok")
    monkeypatch.setenv("UNTAPED_WIZ__TOKEN", "stale")

    error = _rejected()

    assert str(error) == "wiz rejected the token"
    assert error.hint == (
        "correct or unset $UNTAPED_WIZ__TOKEN: the token came from it, and it is read before "
        "any stored login"
    )


def test_a_rejected_token_in_the_plugins_json_variable_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("UNTAPED_WIZ", '{"token": "stale"}')

    hint = _rejected().hint or ""

    assert hint.startswith("correct or remove `token` in $UNTAPED_WIZ: the token came from it")
    assert "auth login" not in hint


def test_a_rejected_conventional_variable_is_named_beside_the_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored login is read before it, so either correcting it or logging in works."""
    monkeypatch.setenv("WIZ_TOKEN", "stale")

    assert _rejected().hint == (
        "correct $WIZ_TOKEN, which the token came from, or run `untaped auth login wiz`: "
        "a stored login is read before it"
    )


def test_a_rejection_with_an_unreadable_index_still_says_to_log_in() -> None:
    """Which source answered cannot be told, and the 401 is still the error to show."""
    WIZ_TOKEN.store(WizServer(url=HttpUrl(URL)), token="tok")
    damaged = INDEX.path().read_text().replace("backend: memory", "backend: nowhere")
    INDEX.path().write_text(damaged)

    error = _rejected()

    assert str(error) == "wiz rejected the token"
    assert error.hint == "run `untaped auth login wiz`"
