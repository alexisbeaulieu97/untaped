"""``config set`` and ``unset`` say when they leave a stored credential behind.

A stored credential answers the exact server settings it was filed for.
Changing one of them afterwards (the URL, how the certificate is checked)
is two valid steps in an order that strands the login, so the write that
does it says so, with the command that files one for the new settings.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import HttpUrl

from core_test_support.commands.stores import install_fake_stores
from core_test_support.commands.support import (
    WIZ_TOKEN,
    WizProfile,
    WizServer,
    compose,
    config_root,
    make_plugin,
    write_config,
)
from untaped.sdk.testing import CliInvoker

pytestmark = pytest.mark.usefixtures("_isolated_config", "home_run")

URL = "https://wiz.example.com"


@pytest.fixture(autouse=True)
def _stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    monkeypatch.delenv("WIZ_TOKEN", raising=False)


def _logged_in(path: Path) -> str:
    """The server saved and a token stored for it; the stored row's short id."""
    write_config(path, f"format_version: 2\nwiz:\n  server: {{url: '{URL}'}}\n")
    wiz = make_plugin("wiz", settings=WizProfile)
    compose(wiz)
    key = WizServer(url=HttpUrl(URL))
    WIZ_TOKEN.store(key, token="tok")
    return WIZ_TOKEN.id(key)[:6]


def _config(*args: str) -> str:
    app = config_root(make_plugin("wiz", settings=WizProfile))
    result = CliInvoker().invoke(app, list(args))  # type: ignore[arg-type]
    assert result.exit_code == 0, result.output
    return " ".join(result.stderr.split())


def test_changing_the_certificate_check_after_a_login_says_the_login_is_left_behind(
    _isolated_config: Path, tmp_path: Path
) -> None:
    short = _logged_in(_isolated_config)
    ca = tmp_path / "ca.pem"

    said = _config("set", "wiz.server.verify_tls", str(ca))

    assert f"the stored wiz token ({short}) is for url={URL}" in said
    assert f"not for url={URL} verify_tls={ca}" in said
    assert "run `untaped auth login wiz`" in said


def test_changing_the_url_after_a_login_says_so_too(_isolated_config: Path) -> None:
    short = _logged_in(_isolated_config)

    said = _config("set", "wiz.server.url", "https://other.example.com")

    assert f"the stored wiz token ({short}) is for url={URL}" in said
    assert "not for url=https://other.example.com" in said


def test_a_setting_outside_the_key_says_nothing_about_logins(_isolated_config: Path) -> None:
    _logged_in(_isolated_config)

    said = _config("set", "untaped.http.timeout_seconds", "60")

    assert "stored wiz token" not in said


def test_a_dry_run_leaves_nothing_behind_and_says_nothing(
    _isolated_config: Path, tmp_path: Path
) -> None:
    _logged_in(_isolated_config)

    said = _config("set", "wiz.server.verify_tls", str(tmp_path / "ca.pem"), "--dry-run")

    assert "stored wiz token" not in said


def test_a_variable_that_answers_the_new_settings_needs_no_login(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _logged_in(_isolated_config)
    monkeypatch.setenv("WIZ_TOKEN", "from-the-variable")

    said = _config("set", "wiz.server.verify_tls", str(tmp_path / "ca.pem"))

    assert "stored wiz token" not in said


def test_unsetting_back_to_the_settings_of_the_login_says_nothing(
    _isolated_config: Path, tmp_path: Path
) -> None:
    _logged_in(_isolated_config)
    _config("set", "wiz.server.verify_tls", str(tmp_path / "ca.pem"))

    said = _config("unset", "wiz.server.verify_tls")  # the stored login answers again

    assert "stored wiz token" not in said


def _another_profile_logged_in(path: Path, body: str = "{}") -> str:
    """The base's server with a profile ``lab`` over it, logged in as ``lab`` resolves it."""
    write_config(
        path,
        f"format_version: 2\nwiz:\n  server: {{url: '{URL}'}}\n"
        f"profiles:\n  lab:\n    wiz: {body}\n",
    )
    compose(make_plugin("wiz", settings=WizProfile))
    key = WizServer(url=HttpUrl(URL))
    WIZ_TOKEN.store(key, token="tok")
    return WIZ_TOKEN.id(key)[:6]


def test_a_change_to_the_base_names_each_profile_whose_login_it_leaves_behind(
    _isolated_config: Path,
) -> None:
    short = _another_profile_logged_in(_isolated_config)

    said = _config("set", "wiz.server.url", "https://other.example.com")

    assert f"in profile lab, the stored wiz token ({short}) is for url={URL}" in said
    assert "run `untaped --profile lab auth login wiz`" in said


def test_a_profile_with_its_own_value_keeps_its_login_through_a_change_to_the_base(
    _isolated_config: Path,
) -> None:
    _another_profile_logged_in(_isolated_config, f"{{server: {{url: '{URL}'}}}}")

    said = _config("set", "wiz.server.url", "https://other.example.com")

    assert "in profile lab, the stored" not in said


def test_a_change_to_another_profile_says_nothing_about_the_base(_isolated_config: Path) -> None:
    _another_profile_logged_in(_isolated_config)

    said = _config("--profile", "lab", "set", "wiz.server.url", "https://other.example.com")

    assert ", the stored wiz token" not in said  # no other profile is named
    assert said.count("the stored wiz token") == 1
    assert "run `untaped --profile lab auth login wiz`" in said


def test_a_password_in_the_server_url_is_masked_wherever_the_key_is_shown(
    _isolated_config: Path,
) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\nwiz:\n  server: {url: 'https://bot:s3cret@wiz.example.com'}\n",
    )
    compose(make_plugin("wiz", settings=WizProfile))
    WIZ_TOKEN.store(WizServer(url=HttpUrl("https://bot:s3cret@wiz.example.com")), token="tok")
    app = config_root(make_plugin("wiz", settings=WizProfile))

    moved = CliInvoker().invoke(app, ["set", "wiz.server.url", "https://bot:n3w@wiz.example.com"])  # type: ignore[arg-type]
    listed = CliInvoker().invoke(app, ["list", "--format", "json"])  # type: ignore[arg-type]
    got = CliInvoker().invoke(app, ["get", "wiz.server.url"])  # type: ignore[arg-type]
    revealed = CliInvoker().invoke(app, ["get", "wiz.server.url", "--show-secrets"])  # type: ignore[arg-type]

    assert "is for url=https://bot:***@wiz.example.com" in " ".join(moved.stderr.split())
    shown = moved.output + listed.output + got.output
    assert "s3cret" not in shown and "n3w" not in shown
    assert got.stdout.strip() == "https://bot:***@wiz.example.com/"
    assert revealed.stdout.strip() == "https://bot:n3w@wiz.example.com/"
