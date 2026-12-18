"""A stored credential replaced or forgotten in a run is not answered from the run's memory.

A stored credential is read by a command, once per process. Storing a new
one under the same entry, or forgetting it, drops what was read, so the
next read in the same run answers what the store now holds.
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
)
from core_test_support.runtime.run import holding_runs
from untaped.sdk._run import Run
from untaped.sdk.errors import ConfigError
from untaped.sdk.network._credential_store import reset_test_store, set_test_store

pytestmark = pytest.mark.usefixtures("_isolated_config")

KEY = WizServer(url=HttpUrl("https://wiz.example.com"))


@pytest.fixture(autouse=True)
def _wiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_run: Run) -> Iterator[None]:
    del home_run  # entered first: the composition below becomes this run's
    install_fake_stores(tmp_path, monkeypatch, "pass")
    monkeypatch.delenv("WIZ_TOKEN", raising=False)
    real = set_test_store(None)  # the fake `pass` on PATH: its entries are read by a command
    try:
        with holding_runs():
            compose(make_plugin("wiz", settings=WizProfile))
            yield
    finally:
        reset_test_store(real)


def test_a_token_stored_again_is_the_one_read_next() -> None:
    WIZ_TOKEN.store(KEY, token="first")
    assert WIZ_TOKEN.get(KEY).get_secret_value() == "first"

    WIZ_TOKEN.store(KEY, token="second")

    assert WIZ_TOKEN.get(KEY).get_secret_value() == "second"


def test_a_token_forgotten_then_stored_again_is_the_one_read_next() -> None:
    WIZ_TOKEN.store(KEY, token="first")
    assert WIZ_TOKEN.get(KEY).get_secret_value() == "first"
    WIZ_TOKEN.forget(KEY)
    with pytest.raises(ConfigError):
        WIZ_TOKEN.get(KEY)

    WIZ_TOKEN.store(KEY, token="second")

    assert WIZ_TOKEN.get(KEY).get_secret_value() == "second"
