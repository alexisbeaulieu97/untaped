"""Logins of a moved home and of a new home where it was never share a password-store entry.

A home's entries are named from its path when the login is filed, so after a
move its rows name entries under its earlier path, which a new home there
would compute again. Stores are fakes on a narrowed ``PATH``
(:mod:`core_test_support.commands.stores`); no test touches a real keychain.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import BaseModel, HttpUrl

from core_test_support.commands.stores import FakeStores, install_fake_stores
from core_test_support.commands.support import compose, make_plugin, root_group, write_config
from untaped.sdk.health import NeedsSetup
from untaped.sdk.network import Credential, CredentialKey
from untaped.sdk.network._credential_store import reset_test_store, set_test_store
from untaped.sdk.network._credential_store import rows as stored_rows
from untaped.sdk.network._token_store import TokenStore
from untaped.sdk.network.auth import clear_token_cache
from untaped.sdk.testing import CliInvoker, CliResult


class SvcServer(CredentialKey):
    url: HttpUrl


class SvcProfile(BaseModel):
    server: Annotated[SvcServer | None, NeedsSetup] = None


SVC = make_plugin("svc", settings=SvcProfile, token=Credential(key=SvcServer))
TOKEN: Credential[SvcServer] = SVC.token  # type: ignore[attr-defined]
KEY = SvcServer(url=HttpUrl("https://svc.example.com"))
CONFIG = "format_version: 2\nsvc: {server: {url: https://svc.example.com}}\n"


@pytest.fixture(autouse=True)
def _real_stores() -> Iterator[None]:
    """The fake ``pass`` on ``PATH``, not the test run's memory store."""
    token = set_test_store(None)
    try:
        yield
    finally:
        reset_test_store(token)


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeStores:
    return install_fake_stores(tmp_path, monkeypatch, "pass")


@pytest.fixture
def user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A user folder whose ``~/.untaped`` is the default home, which this run uses."""
    folder = tmp_path / "user"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.delenv("UNTAPED_HOME", raising=False)
    return folder


def _use(monkeypatch: pytest.MonkeyPatch, home: Path | None) -> None:
    """Run in ``home`` from now on; ``None`` is the default home."""
    if home is None:
        monkeypatch.delenv("UNTAPED_HOME", raising=False)
    else:
        monkeypatch.setenv("UNTAPED_HOME", str(home))
    clear_token_cache()


def _new_home(folder: Path) -> None:
    folder.mkdir(parents=True)
    write_config(folder / "config.yml", CONFIG)
    compose(SVC)


def _auth(*args: str, input: str | None = None) -> CliResult:
    return CliInvoker().invoke(root_group("auth", SVC), list(args), input=input)


def _secret() -> str:
    compose(SVC)
    return TOKEN.get(KEY).get_secret_value()


def _moved_home(user: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home that logged in at the default place, then moved, and a new default home."""
    _new_home(user / ".untaped")
    assert _auth("login", "svc", input="first").exit_code == 0
    moved = user / "moved-home"
    (user / ".untaped").rename(moved)
    _new_home(user / ".untaped")
    return moved


@pytest.mark.usefixtures("stores")
def test_a_login_in_a_new_home_leaves_the_moved_homes_token(
    user: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = _moved_home(user, monkeypatch)

    login = _auth("login", "svc", input="second")

    assert login.exit_code == 0, login.output
    assert _secret() == "second"
    _use(monkeypatch, moved)
    assert _secret() == "first"


@pytest.mark.usefixtures("stores")
def test_forgetting_in_a_new_home_leaves_the_moved_homes_token(
    user: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = _moved_home(user, monkeypatch)
    assert _auth("login", "svc", input="second").exit_code == 0

    forget = _auth("forget", "svc", "--yes")

    assert forget.exit_code == 0, forget.output
    _use(monkeypatch, moved)
    assert _secret() == "first"


def test_a_moved_home_keeps_an_entry_filed_under_its_earlier_path(
    user: Path, monkeypatch: pytest.MonkeyPatch, stores: FakeStores
) -> None:
    # A home at the earlier path may name the entry (a copy, or a login filed
    # before entries were checked); the moved home cannot see its rows.
    moved = _moved_home(user, monkeypatch)
    _use(monkeypatch, moved)
    [row] = stored_rows()

    forget = _auth("forget", "svc", "--yes")

    assert forget.exit_code == 0, forget.output
    assert stored_rows() == []
    assert stores.entries() == {f"untaped/{row.entry}": "first"}
    assert f"kept pass (untaped/{row.entry})" in forget.stderr
    assert f"`pass rm --force untaped/{row.entry}` to delete it" in forget.stderr
    assert "and deleted" not in forget.stderr


def test_a_moved_home_logging_in_again_keeps_the_earlier_entry(
    user: Path, monkeypatch: pytest.MonkeyPatch, stores: FakeStores
) -> None:
    moved = _moved_home(user, monkeypatch)
    _use(monkeypatch, moved)
    [old] = stored_rows()

    login = _auth("login", "svc", input="rotated")

    assert login.exit_code == 0, login.output
    assert _secret() == "rotated"
    [new] = stored_rows()
    assert new.entry != old.entry
    assert stores.entries()[f"untaped/{old.entry}"] == "first"
    assert f"kept pass (untaped/{old.entry})" in login.stderr


def test_a_third_home_finds_a_name_neither_earlier_home_holds(
    user: Path, monkeypatch: pytest.MonkeyPatch, stores: FakeStores
) -> None:
    moved = _moved_home(user, monkeypatch)
    assert _auth("login", "svc", input="second").exit_code == 0
    (user / ".untaped").rename(user / "second-home")
    _new_home(user / ".untaped")

    assert _auth("login", "svc", input="third").exit_code == 0
    assert _auth("login", "svc", input="third, rotated").exit_code == 0

    assert sorted(stores.entries().values()) == ["first", "second", "third, rotated"]
    _use(monkeypatch, moved)
    assert _secret() == "first"
    _use(monkeypatch, user / "second-home")
    assert _secret() == "second"


@pytest.mark.usefixtures("stores")
def test_a_store_holding_every_name_tried_stores_nothing(
    user: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _new_home(user / ".untaped")
    monkeypatch.setattr(TokenStore, "gone", lambda self, entry: False)

    login = _auth("login", "svc", input="token")

    assert login.exit_code != 0
    assert "pass holds an entry under every name tried for this login" in login.stderr
    assert stored_rows() == []
