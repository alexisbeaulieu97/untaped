"""No credential for the server's settings as they are now: what the errors say.

A stored credential answers the exact key it was filed for, so one filed
before the server's URL or certificate check changed answers nothing
afterwards. The errors then name the stored one and what it is for, and a
401 met with no token sent is never called a rejected token.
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
from untaped.runtime.folder_layer import forget_folder_layer
from untaped.runtime.run import child_run
from untaped.sdk import Service
from untaped.sdk._run import Run
from untaped.sdk.errors import HttpError
from untaped.sdk.network.credentials import NoCredential, describe_key
from untaped.sdk.network.http import rejected_token_error
from untaped.sdk.testing import make_project

pytestmark = pytest.mark.usefixtures("_isolated_config")

URL = "https://wiz.example.com"


@pytest.fixture(autouse=True)
def _wiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_run: Run) -> Iterator[None]:
    del home_run  # entered first: the composition below becomes this run's
    install_fake_stores(tmp_path, monkeypatch, "pass")
    monkeypatch.delenv("WIZ_TOKEN", raising=False)
    with holding_runs():
        compose(make_plugin("wiz", settings=WizProfile))
        yield


def _server(path: Path, *, ca: Path | None = None) -> None:
    extra = "" if ca is None else f", verify_tls: '{ca}'"
    write_config(path, f"format_version: 2\nwiz:\n  server: {{url: '{URL}'{extra}}}\n")


def _unauthorized() -> HttpError:
    return HttpError("HTTP 401", status_code=401, url=f"{URL}/me", system="wiz")


def test_a_missing_credential_names_the_one_stored_for_other_settings(
    _isolated_config: Path, tmp_path: Path
) -> None:
    stored = WizServer(url=HttpUrl(URL))
    WIZ_TOKEN.store(stored, token="tok")
    ca = tmp_path / "ca.pem"

    with pytest.raises(NoCredential) as missing:
        WIZ_TOKEN.get(WizServer(url=HttpUrl(URL), verify_tls=ca))

    assert str(missing.value) == f"no wiz token for url={URL} verify_tls={ca}"
    hint = missing.value.hint or ""
    assert hint.startswith("run `untaped auth login wiz`")
    assert WIZ_TOKEN.id(stored)[:6] in hint  # as `auth list` shows it
    assert f"is for url={URL}" in hint and "only the settings it was stored for" in hint


def test_the_stored_key_is_spelled_as_the_missing_one_is() -> None:
    WIZ_TOKEN.store(WizServer(url=HttpUrl(URL), verify_tls=False), token="tok")

    with pytest.raises(NoCredential) as missing:
        WIZ_TOKEN.get(WizServer(url=HttpUrl(URL)))

    assert f"is for url={URL} verify_tls=false," in (missing.value.hint or "")


def test_a_missing_credential_with_nothing_stored_says_nothing_more() -> None:
    with pytest.raises(NoCredential) as missing:
        WIZ_TOKEN.get(WizServer(url=HttpUrl(URL)))

    assert missing.value.hint == "run `untaped auth login wiz`, or set WIZ_TOKEN"


def test_a_401_with_no_token_sent_is_a_missing_token_not_a_rejected_one(
    _isolated_config: Path, tmp_path: Path
) -> None:
    WIZ_TOKEN.store(WizServer(url=HttpUrl(URL)), token="tok")
    ca = tmp_path / "ca.pem"
    _server(_isolated_config, ca=ca)  # the certificate check changed after the login

    error = rejected_token_error(
        Service(WizProfile), "wiz rejected the token (HTTP 401)", cause=_unauthorized()
    )

    assert isinstance(error, NoCredential)
    assert str(error) == f"no wiz token for url={URL} verify_tls={ca}"
    assert "auth login wiz" in (error.hint or "")
    assert error.system == "wiz"
    assert error.details["status"] == 401 and error.details["url"] == f"{URL}/me"


def test_a_401_with_a_token_sent_is_still_a_rejected_token(_isolated_config: Path) -> None:
    WIZ_TOKEN.store(WizServer(url=HttpUrl(URL)), token="tok")
    _server(_isolated_config)

    error = rejected_token_error(
        Service(WizProfile), "wiz rejected the token (HTTP 401)", cause=_unauthorized()
    )

    assert not isinstance(error, NoCredential)
    assert str(error) == "wiz rejected the token (HTTP 401)"
    assert error.hint == "run `untaped auth login wiz`"


def test_a_rejected_tokens_hint_names_the_runs_pick(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Typed without the pick, the login would file the token for the base's server."""
    write_config(
        _isolated_config,
        f"format_version: 2\nprofiles:\n  lab:\n    wiz:\n      server: {{url: '{URL}'}}\n",
    )
    monkeypatch.setenv("UNTAPED_PROFILE", "lab")
    WIZ_TOKEN.store(WizServer(url=HttpUrl(URL)), token="tok")

    error = rejected_token_error(
        Service(WizProfile), "wiz rejected the token (HTTP 401)", cause=_unauthorized()
    )

    assert str(error) == "wiz rejected the token (HTTP 401)"
    assert error.hint == "run `untaped --profile lab auth login wiz`"


def test_a_missing_credential_under_default_says_so_in_a_project_that_picks(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Typed bare in the project, the login would read the project's pick: another server."""
    write_config(
        _isolated_config,
        f"format_version: 2\nwiz: {{server: {{url: '{URL}'}}}}\n"
        "profiles:\n  stage: {wiz: {server: {url: 'https://stage.example.com'}}}\n",
    )
    root = make_project(tmp_path / "P1").root
    picks = root / ".untaped" / "config.yml"
    picks.write_text("profile: stage\n", encoding="utf-8")
    picks.chmod(0o600)
    monkeypatch.chdir(root)
    forget_folder_layer()

    with child_run(profiles="default"), pytest.raises(NoCredential) as missing:  # the base alone
        WIZ_TOKEN.get(WizServer(url=HttpUrl(URL)))
    forget_folder_layer()

    assert str(missing.value) == f"no wiz token for url={URL}"
    assert missing.value.hint == "run `untaped --profile default auth login wiz`, or set WIZ_TOKEN"


def test_a_password_in_the_url_never_shows_in_the_key() -> None:
    key = WizServer(url=HttpUrl("https://bot:s3cret@wiz.example.com"))

    with pytest.raises(NoCredential) as missing:
        WIZ_TOKEN.get(key)

    assert str(missing.value) == "no wiz token for url=https://bot:***@wiz.example.com"
    assert describe_key(key) == "url=https://bot:***@wiz.example.com"
