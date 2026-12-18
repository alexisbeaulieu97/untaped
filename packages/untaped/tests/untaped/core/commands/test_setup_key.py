"""The setup form and a credential's whole key: a server's URL with how its certificate is checked.

A token is filed under its key, every field of it, so the form edits them
together: a server behind a private CA is set up in one save, and a token
kept across a change of the key is never reported as checked.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, Field, HttpUrl

from core_test_support.commands.stores import install_fake_stores
from core_test_support.commands.support import compose, make_plugin, write_config, written_profile
from untaped.core.commands.setup_screen import SetupModel, SetupResult, setup_screen
from untaped.core.commands.setup_state import setup_sections, setup_services
from untaped.runtime.config_file import read_config_dict
from untaped.runtime.settings import active_settings_layout, load_settings_section
from untaped.screen.core import Paste, Screen
from untaped.sdk import Plugin
from untaped.sdk.errors import UntapedError
from untaped.sdk.health import NeedsSetup, OnlineCheck
from untaped.sdk.network import Credential, CredentialKey, TlsVerify
from untaped.sdk.network._token_store import pick_store
from untaped.sdk.testing import drive_screen
from untaped.sdk.testing.screens import ScreenKey

pytestmark = pytest.mark.usefixtures("_isolated_config", "home_run")

URL = "https://lab.example.com"


class LabServer(CredentialKey):
    """A server and how its certificate is checked, as github declares its own."""

    url: HttpUrl
    verify_tls: TlsVerify = True


class LabProfile(BaseModel):
    """Section ``lab``: the server, and a setting the form leaves alone."""

    server: Annotated[LabServer | None, NeedsSetup] = None
    page_size: int = 50


#: What the online check saw: the token, and how the certificate was to be checked.
seen: list[tuple[str, str]] = []
#: The CA file the lab server's certificate needs; a check under anything else fails.
CA: list[bool | Path] = []


def _probe() -> str:
    key = load_settings_section("lab").server
    token = LAB_TOKEN.get(key).get_secret_value()
    if key.verify_tls != CA[0]:
        raise UntapedError("certificate verify failed: unable to get local issuer certificate")
    seen.append((token, str(key.verify_tls)))
    return "authenticated"


LAB = make_plugin(
    "lab",
    settings=LabProfile,
    token=Credential(key=LabServer, env=("LAB_TOKEN",)),
    api=OnlineCheck(probe=_probe),
)
LAB_TOKEN: Credential[LabServer] = LAB.token  # type: ignore[attr-defined]


def _lab() -> type[Plugin]:
    return LAB


@pytest.fixture(autouse=True)
def _reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen.clear()
    CA.clear()
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    CA.append(ca)
    install_fake_stores(tmp_path, monkeypatch, "pass")
    monkeypatch.delenv("LAB_TOKEN", raising=False)


def _build() -> Screen[SetupModel, SetupResult]:
    result = compose(_lab())
    return setup_screen(
        result,
        setup_services(result),
        sections=setup_sections(),
        profile="default",
        store=pick_store(),
        profiles=active_settings_layout().profile_names(read_config_dict()),
        command="untaped setup",
        alternative="untaped setup plan --format json",
    )


def _section(path: Path) -> dict[str, Any]:
    node = written_profile(path, "default").get("lab", {})
    assert isinstance(node, dict)
    return node


def _key(verify_tls: bool | Path = True) -> LabServer:
    return LabServer(url=HttpUrl(URL), verify_tls=verify_tls)


def test_the_form_holds_every_field_of_the_key_and_no_row_repeats_one() -> None:
    run = drive_screen(_build(), ["enter", "enter"])

    names = [name for name, _ in run.model.forms["lab"].fields]
    assert names == ["server.url", "server.verify_tls", "token:source", "buttons"]
    rows = [row.label for row in run.model.panes["lab"].rows]
    assert rows == ["connection", "page_size"]


def test_a_key_field_left_at_its_default_opens_empty_and_says_what_empty_means() -> None:
    form = drive_screen(_build(), ["enter", "enter"]).model.forms["lab"]

    held = dict(form.fields)
    assert held["server.verify_tls"].value == ""
    assert held["server.verify_tls"].placeholder == "true (default)"  # as config writes it
    assert "empty keeps the default" in held["server.verify_tls"].help
    assert held["server.url"].help == ""  # the plugin needs it: empty is refused, not an unset


def test_a_certificate_and_a_token_are_checked_and_saved_in_one_form(
    _isolated_config: Path,
) -> None:
    ca = CA[0]
    keys: list[ScreenKey] = ["enter", "enter", Paste(URL), "tab", Paste(str(ca)), "tab", "tab"]

    run = drive_screen(_build(), [*keys, Paste("tok"), "enter", "esc", "esc"])

    assert seen == [("tok", str(ca))]  # checked under the key that is then saved
    assert _section(_isolated_config) == {"server": {"url": f"{URL}/", "verify_tls": str(ca)}}
    assert LAB_TOKEN.get(_key(ca)).get_secret_value() == "tok"
    assert run.result is not None
    assert run.result.touched == ("lab",)


def test_a_ca_file_that_does_not_exist_yet_is_saved_with_a_warning(
    _isolated_config: Path, tmp_path: Path
) -> None:
    missing = tmp_path / "later" / "ca.pem"
    CA[0] = missing  # the server's check passes: the warning is the write's own
    keys: list[ScreenKey] = ["enter", "enter", Paste(URL), "tab", Paste(str(missing)), "tab"]

    run = drive_screen(_build(), [*keys, "tab", Paste("tok"), "enter", "esc", "esc"])

    assert _section(_isolated_config) == {"server": {"url": f"{URL}/", "verify_tls": str(missing)}}
    assert run.result is not None
    assert ("warning", f"the CA file {missing} does not exist") in run.result.notes


def test_a_key_field_left_empty_is_not_written(_isolated_config: Path) -> None:
    CA[0] = True  # this server needs no CA file
    keys: list[ScreenKey] = ["enter", "enter", Paste(URL), "tab", "tab", "tab"]

    drive_screen(_build(), [*keys, Paste("tok"), "enter", "esc", "esc"])

    assert _section(_isolated_config) == {"server": {"url": f"{URL}/"}}
    assert LAB_TOKEN.get(_key()).get_secret_value() == "tok"


def test_a_save_that_clears_a_setting_says_it_unset_it(_isolated_config: Path) -> None:
    ca = CA[0]
    write_config(
        _isolated_config,
        f"format_version: 2\nlab:\n  server: {{url: '{URL}', verify_tls: '{ca}'}}\n",
    )
    cleared: list[ScreenKey] = ["enter", "enter", "tab", "ctrl-u", "tab", "tab", Paste("tok")]
    anyway: list[ScreenKey] = ["ctrl-s", "tab", "left", "enter", "esc", "esc"]  # the check fails

    run = drive_screen(_build(), [*cleared, *anyway])

    assert "verify_tls" not in _section(_isolated_config)["server"]
    assert run.result is not None
    assert run.result.notes[0] == (
        "success",
        f"unset lab.server.verify_tls in profile default (config: {_isolated_config})",
    )


def _set_up(path: Path) -> None:
    """The lab server saved with a token stored for it, its certificate not yet trusted."""
    write_config(path, f"format_version: 2\nlab:\n  server: {{url: '{URL}'}}\n")
    compose(_lab())  # a credential is filed under its composed plugin's name
    LAB_TOKEN.store(_key(), token="tok")


def test_a_token_kept_across_a_change_of_its_key_is_not_reported_as_checked(
    _isolated_config: Path,
) -> None:
    _set_up(_isolated_config)
    keys: list[ScreenKey] = ["enter", "enter", "tab", Paste(str(CA[0])), "ctrl-s"]

    run = drive_screen(_build(), keys)

    # The stored token answers the old key alone: nothing was checked, so nothing is saved.
    assert seen == []
    assert "verify_tls" not in _section(_isolated_config)["server"]
    form = run.model.forms["lab"]
    assert "enter it again" in form.error
    assert "Save anyway" in run.frame
    assert dict((row.name, row.status) for row in run.model.rows)["lab"] == "failed"


def test_a_token_entered_again_with_the_changed_key_is_checked_and_filed(
    _isolated_config: Path,
) -> None:
    _set_up(_isolated_config)
    ca = CA[0]
    keys: list[ScreenKey] = ["enter", "enter", "tab", Paste(str(ca)), "tab", "right", "tab"]

    run = drive_screen(_build(), [*keys, Paste("tok"), "enter", "esc", "esc"])

    assert seen == [("tok", str(ca))]
    assert LAB_TOKEN.get(_key(ca)).get_secret_value() == "tok"
    assert dict((row.name, row.status) for row in run.model.rows)["lab"] == "ok"


# --- a check answers for the settings it ran under --------------------------------------

#: Fill the form in (URL and token, the certificate check left at its default) and save.
_FILL: list[ScreenKey] = ["enter", "enter", Paste(URL), "tab", "tab", "tab", Paste("tok"), "enter"]
#: From the rows: write another value in the ``page_size`` row, and come back to the first row.
_WRITE_A_ROW: list[ScreenKey] = ["down", "enter", "ctrl-u", Paste("10"), "enter", "up"]


def _status(model: SetupModel) -> str:
    return dict((row.name, row.status) for row in model.rows)["lab"]


def test_a_failed_check_does_not_outlive_a_setting_written_since(_isolated_config: Path) -> None:
    # The server needs the CA file, so the check fails; leave the form and write a row.
    run = drive_screen(_build(), [*_FILL, "esc", *_WRITE_A_ROW, "enter"])

    # The write may have changed the check's answer: the form offers Save, which checks again.
    assert any("Save anyway" in frame for frame in run.frames)
    assert _section(_isolated_config) == {"page_size": 10}
    form = run.model.forms["lab"]
    assert run.model.focus == "form"
    assert form.error == ""
    assert "Save anyway" not in run.frame
    assert run.model.failed == {}
    assert _status(run.model) == "not configured"
    assert dict(form.fields)["server.url"].value == URL  # what was typed stays
    assert seen == []


def test_a_passed_check_does_not_outlive_a_setting_written_since(_isolated_config: Path) -> None:
    CA[0] = True  # this server needs no CA file

    run = drive_screen(_build(), [*_FILL, *_WRITE_A_ROW])

    assert seen == [("tok", "True")]  # checked and saved, its status ok until the row is written
    assert _section(_isolated_config)["page_size"] == 10
    assert _status(run.model) == "configured"


def test_a_row_left_as_it_was_keeps_the_check(_isolated_config: Path) -> None:
    CA[0] = True

    run = drive_screen(_build(), [*_FILL, "down", "enter", "enter", "up"])  # opened, not changed

    assert "page_size" not in _section(_isolated_config)
    assert _status(run.model) == "ok"


# --- a key with a default: a public service, or a server of one's own --------------------

HUB_URL = "https://hub.internal.example.com"


class HubServer(CredentialKey):
    """A server with a public default, as github declares its own."""

    url: HttpUrl = HttpUrl("https://hub.example.com/")
    verify_tls: TlsVerify = True


class HubProfile(BaseModel):
    """Section ``hub``: nothing in it needs setting up; only its token does."""

    server: HubServer = Field(default_factory=HubServer)
    org: str | None = None


def _hub_probe() -> str:
    key = load_settings_section("hub").server
    seen.append((HUB_TOKEN.get(key).get_secret_value(), f"{key.url} {key.verify_tls}"))
    return "authenticated"


HUB = make_plugin(
    "hub",
    settings=HubProfile,
    token=Credential(key=HubServer, env=("HUB_TOKEN",)),
    api=OnlineCheck(probe=_hub_probe),
)
HUB_TOKEN: Credential[HubServer] = HUB.token  # type: ignore[attr-defined]


def _hub() -> Screen[SetupModel, SetupResult]:
    result = compose(HUB)
    return setup_screen(
        result,
        setup_services(result),
        sections=setup_sections(),
        profile="default",
        store=pick_store(),
        profiles=active_settings_layout().profile_names(read_config_dict()),
        command="untaped setup",
        alternative="untaped setup plan --format json",
    )


def test_a_key_no_setting_marks_is_still_edited_with_its_token() -> None:
    run = drive_screen(_hub(), ["enter", "enter"])

    form = run.model.forms["hub"]
    assert [name for name, _ in form.fields] == [
        "server.url",
        "server.verify_tls",
        "token:source",
        "buttons",
    ]
    assert dict(form.fields)["server.url"].placeholder == "https://hub.example.com/ (default)"
    assert [row.label for row in run.model.panes["hub"].rows] == ["connection", "org"]


def test_a_token_alone_is_filed_for_the_default_server(_isolated_config: Path) -> None:
    drive_screen(_hub(), ["enter", "enter", "tab", "tab", "tab", Paste("tok"), "enter", "esc"])

    assert seen == [("tok", "https://hub.example.com/ True")]
    assert "hub" not in written_profile(_isolated_config, "default")
    assert HUB_TOKEN.get(HubServer()).get_secret_value() == "tok"


def test_a_server_of_ones_own_takes_its_url_certificate_and_token_together(
    _isolated_config: Path,
) -> None:
    ca = CA[0]
    keys: list[ScreenKey] = ["enter", "enter", Paste(HUB_URL), "tab", Paste(str(ca)), "tab", "tab"]

    drive_screen(_hub(), [*keys, Paste("tok"), "enter", "esc", "esc"])

    assert seen == [("tok", f"{HUB_URL}/ {ca}")]
    section = written_profile(_isolated_config, "default")["hub"]
    assert section == {"server": {"url": f"{HUB_URL}/", "verify_tls": str(ca)}}
    key = HubServer(url=HttpUrl(HUB_URL), verify_tls=ca)
    assert HUB_TOKEN.get(key).get_secret_value() == "tok"


# --- the base changes under a profile that inherits part of its key --------------------


def _work_inherits_the_certificate_check(path: Path) -> None:
    """The base turns certificate checks off; profile ``work`` has a server of its own."""
    write_config(
        path,
        "format_version: 2\nhub:\n  server: {verify_tls: false}\n"
        f"profiles:\n  work:\n    hub:\n      server: {{url: '{HUB_URL}'}}\n",
    )


#: Clear the base's certificate setting (back to its default), type a token, save, leave the form.
_BASE_KEYS: list[ScreenKey] = ["enter", "enter", "tab", "ctrl-u", "tab", "tab", Paste("tok")]
#: From the list: load another profile in the profile field.
_TO_WORK: list[ScreenKey] = ["shift-tab", "ctrl-u", Paste("work"), "enter"]
_TO_DEFAULT: list[ScreenKey] = ["shift-tab", "ctrl-u", Paste("default"), "enter"]
#: The form of a profile with nothing stored for its key: type a token and save, back to the list.
_TOKEN_KEYS: list[ScreenKey] = ["enter", "enter", "tab", "tab", "tab", Paste("w"), "enter", "esc"]


def _section_of(path: Path) -> dict[str, Any]:
    node = written_profile(path, "default").get("hub", {})
    assert isinstance(node, dict)
    return node


def _warnings(result: SetupResult | None) -> list[str]:
    assert result is not None
    return [text for kind, text in result.notes if kind == "warning"]


def test_saving_the_base_names_each_profile_whose_stored_token_it_left_behind(
    _isolated_config: Path,
) -> None:
    _work_inherits_the_certificate_check(_isolated_config)
    compose(HUB)
    was = HubServer(url=HttpUrl(HUB_URL), verify_tls=False)
    HUB_TOKEN.store(was, token="work-tok")

    run = drive_screen(_hub(), [*_BASE_KEYS, "enter", "esc", "esc"])

    (warning,) = _warnings(run.result)
    assert warning.startswith(f"in profile work, the stored hub token ({HUB_TOKEN.id(was)[:6]})")
    assert f"is for url={HUB_URL} verify_tls=false, not for url={HUB_URL}:" in warning
    assert "run `untaped --profile work auth login hub`" in warning
    # Nothing is carried over: the token stays filed for the settings it was stored for.
    assert HUB_TOKEN.find(HubServer(url=HttpUrl(HUB_URL))) is None
    assert HUB_TOKEN.get(was).get_secret_value() == "work-tok"


def test_a_profile_whose_token_the_base_left_behind_is_not_called_set_up(
    _isolated_config: Path,
) -> None:
    _work_inherits_the_certificate_check(_isolated_config)
    keys = [*_TO_WORK, *_TOKEN_KEYS, *_TO_DEFAULT, *_BASE_KEYS, "enter", "esc", "esc"]

    run = drive_screen(_hub(), keys)

    assert run.result is not None
    assert run.result.profile == "default"
    assert len(_warnings(run.result)) == 1
    assert "in profile work, the stored hub token" in _warnings(run.result)[0]
    assert not any("also set up" in text for _, text in run.result.notes)


def test_a_token_stored_again_for_the_profile_takes_the_warning_back(
    _isolated_config: Path,
) -> None:
    _work_inherits_the_certificate_check(_isolated_config)
    again = [*_TO_WORK, *_TOKEN_KEYS, "esc"]
    keys = [*_TO_WORK, *_TOKEN_KEYS, *_TO_DEFAULT, *_BASE_KEYS, "enter", "esc", *again]

    run = drive_screen(_hub(), keys)

    assert run.result is not None
    assert run.result.profile == "work"
    assert _warnings(run.result) == []
    assert any("also set up hub in profile default" in text for _, text in run.result.notes)
    assert HUB_TOKEN.get(HubServer(url=HttpUrl(HUB_URL))).get_secret_value() == "w"


def test_changing_the_base_back_takes_the_warning_back(_isolated_config: Path) -> None:
    _work_inherits_the_certificate_check(_isolated_config)
    compose(HUB)
    HUB_TOKEN.store(HubServer(url=HttpUrl(HUB_URL), verify_tls=False), token="work-tok")
    # The form again: checks off as before, and the base's token typed for that key (the
    # first tab keeps the one just stored, which is for the key with checks on).
    back: list[ScreenKey] = ["enter", "tab", Paste("false"), "tab", "right", "tab", Paste("tok")]

    run = drive_screen(_hub(), [*_BASE_KEYS, "enter", *back, "enter", "esc", "esc"])

    assert _section_of(_isolated_config) == {"server": {"verify_tls": False}}
    assert _warnings(run.result) == []


def test_a_profile_that_shares_the_base_key_is_answered_by_the_token_just_stored(
    _isolated_config: Path,
) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\nhub:\n  server: {verify_tls: false}\nprofiles:\n  work: {}\n",
    )
    compose(HUB)
    HUB_TOKEN.store(HubServer(verify_tls=False), token="shared")

    # The first tab keeps the stored token; the store's is one step right.
    keys: list[ScreenKey] = ["enter", "enter", "tab", "ctrl-u", "tab", "right", "tab", Paste("tok")]
    run = drive_screen(_hub(), [*keys, "enter", "esc", "esc"])

    assert _warnings(run.result) == []
