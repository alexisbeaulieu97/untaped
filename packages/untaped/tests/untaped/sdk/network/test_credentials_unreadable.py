"""A stored credential that cannot be read: what the error says, and whether a login is the fix.

A token command that fails, or a store entry removed outside untaped,
leaves the row in ``auth list`` with nothing behind it: the read error then
names the login that files the credential again. A failure that names its
own way out (a locked store) keeps it.
"""

from __future__ import annotations

import io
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
from untaped.sdk._run import Run
from untaped.sdk.network._credential_store import (
    INDEX,
    CredentialRow,
    reset_test_store,
    set_test_store,
)
from untaped.sdk.network.auth import clear_token_cache
from untaped.sdk.network.credentials import UnreadableCredential

pytestmark = pytest.mark.usefixtures("_isolated_config")

URL = "https://wiz.example.com"
KEY = WizServer(url=HttpUrl(URL))
#: A program that was there at login and is gone: a bare name not on PATH is refused at login.
GONE = "/nonexistent/print-token"


@pytest.fixture(autouse=True)
def _wiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_run: Run) -> Iterator[None]:
    del home_run  # entered first: the composition below becomes this run's
    install_fake_stores(tmp_path, monkeypatch, "pass")
    for name in ("WIZ_TOKEN", "UNTAPED_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    clear_token_cache()
    with holding_runs():
        compose(make_plugin("wiz", settings=WizProfile))
        yield
    clear_token_cache()


@pytest.fixture
def _pass_store() -> Iterator[None]:
    """The fake ``pass`` on ``PATH``, not the test run's memory store."""
    token = set_test_store(None)
    try:
        yield
    finally:
        reset_test_store(token)


def _read_failure() -> UnreadableCredential:
    with pytest.raises(UnreadableCredential) as caught:
        WIZ_TOKEN.get(KEY).get_secret_value()
    return caught.value


def test_a_token_command_that_cannot_run_names_the_login() -> None:
    WIZ_TOKEN.store(KEY, command=[GONE, "show"])

    error = _read_failure()

    short = WIZ_TOKEN.id(KEY)[:6]
    assert str(error) == f"the stored wiz token ({short}): {GONE!r} does not exist"
    assert error.hint == "run `untaped auth login wiz` to store it again"
    assert error.login == ["auth", "login", "wiz"]
    assert error.exit_code == 4


@pytest.mark.usefixtures("_pass_store")
def test_a_store_entry_removed_outside_untaped_names_the_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    WIZ_TOKEN.store(KEY, token="tok")
    clear_token_cache()  # the login read it back
    monkeypatch.setenv("STUB_MODE", "not-in-store")

    error = _read_failure()

    assert str(error).endswith("is not in the password store.")
    assert error.hint == "run `untaped auth login wiz` to store it again"


def test_the_login_it_names_carries_the_runs_pick(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  lab: {}\n")
    WIZ_TOKEN.store(KEY, command=[GONE])
    monkeypatch.setenv("UNTAPED_PROFILE", "lab")

    error = _read_failure()

    assert error.hint == "run `untaped --profile lab auth login wiz` to store it again"
    assert error.login == ["--profile", "lab", "auth", "login", "wiz"]


@pytest.mark.usefixtures("_pass_store")
def test_a_locked_store_keeps_its_own_way_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Logging in again would meet the same locked store: unlocking it is the fix."""
    WIZ_TOKEN.store(KEY, token="tok")
    clear_token_cache()
    monkeypatch.setenv("STUB_MODE", "locked-key")
    # No terminal on stdin or stderr, whatever runs pytest: gpg is told not to ask.
    monkeypatch.setattr("sys.stdin", io.StringIO())
    monkeypatch.setattr("sys.stderr", io.StringIO())

    error = _read_failure()

    assert error.exit_code == 5
    assert error.hint is not None and "unlock it from your own terminal" in error.hint
    assert error.login is None


def test_a_row_that_names_no_command_keeps_its_own_way_out() -> None:
    """Found before anything is read; forgetting the row comes before logging in again."""
    ident = WIZ_TOKEN.id(KEY)
    INDEX.put(CredentialRow(id=ident, plugin="wiz", name="token", backend="command"))

    with pytest.raises(UnreadableCredential) as caught:
        WIZ_TOKEN.get(KEY)

    assert str(caught.value) == f"the stored wiz token ({ident[:6]}) names no command"
    assert f"auth forget --id {ident[:6]}" in (caught.value.hint or "")
    assert caught.value.login is None
