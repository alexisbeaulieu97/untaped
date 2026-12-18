"""The ``untaped setup`` screen: what each key does and what ends up on disk.

Every case drives the real screen with ``drive_screen`` (commands run
synchronously) or, where timing matters, a ``Runtime`` over a host that holds
its jobs. Config and token stores are the isolated config and the fake
``pass`` / ``secret-tool`` executables, so nothing real is read or written.
"""

from __future__ import annotations

import json
import re
import stat
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import HttpUrl

from core_test_support.commands.stores import FakeStores, install_fake_stores
from core_test_support.commands.support import (
    ENVY_TOKEN,
    FAIL,
    PROBES,
    WIZ_TOKEN,
    EnvProfile,
    EnvyServer,
    WizProfile,
    WizServer,
    compose,
    make_plugin,
    wiz_api,
    write_config,
    written_profile,
)
from core_test_support.screen.support import FakeHost
from untaped.core.commands.setup_connection import token_choices as _token_choices
from untaped.core.commands.setup_screen import SetupModel, SetupResult, setup_screen
from untaped.core.commands.setup_screen_model import CapRow, _check_hint
from untaped.core.commands.setup_state import (
    ServiceState,
    setup_sections,
    setup_services,
)
from untaped.runtime.config_file import read_config_dict
from untaped.runtime.settings import active_settings_layout, get_settings
from untaped.runtime.theme import BUILTIN_THEMES
from untaped.screen.core import Cancel, KeyPress, Paste, Quit, Resize, Screen
from untaped.screen.runtime import Runtime
from untaped.sdk import Plugin
from untaped.sdk._app_context import app_context
from untaped.sdk._run import current_overlay
from untaped.sdk.errors import ConfigError
from untaped.sdk.health import OnlineCheck
from untaped.sdk.network._token_store import pick_store
from untaped.sdk.storage import _refs as refs
from untaped.sdk.testing import MemoryCredentials, ScreenKeys, drive_screen, install
from untaped.sdk.testing.screens import ScreenKey, ScreenRun, rendered_text

pytestmark = pytest.mark.usefixtures("_isolated_config", "home_run")

SECRET = "s3cr3t-t0ken"


@pytest.fixture(autouse=True)
def _reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeStores:
    """No store is usable unless a test installs one; no probe has run."""
    PROBES.clear()
    FAIL.clear()
    return install_fake_stores(tmp_path, monkeypatch)


def _wiz() -> type[Plugin]:
    return make_plugin("wiz", settings=WizProfile, api=wiz_api())


def _envy() -> type[Plugin]:
    return make_plugin("envy", settings=EnvProfile)


def _build(
    *specs: type[Plugin], profile: str = "default", only: list[str] | None = None
) -> Screen[SetupModel, SetupResult]:
    result = compose(*(specs or (_wiz(),)))
    services = setup_services(result, only)
    raw = read_config_dict()
    return setup_screen(
        result,
        services,
        sections=setup_sections(only),
        profile=profile,
        store=pick_store(),
        profiles=active_settings_layout().profile_names(raw),
        command="untaped setup",
        alternative="untaped setup plan --format json",
    )


def _keys(
    url: str | None = None,
    *,
    right: int = 0,
    token: str | None = None,
    command: str | None = None,
    submit: bool = True,
    settings: int = 2,
) -> list[ScreenKey]:
    """List -> rows -> setup form: the URL, past the key's other ``settings`` (``wiz`` has
    how its certificate is checked; ``envy`` has the URL alone), the token tab (``right``
    steps in), its field, then enter."""
    keys: list[ScreenKey] = ["enter", "enter"]
    if url is not None:
        keys += ["ctrl-u", Paste(url)]
    keys += [*(["tab"] * settings), *(["right"] * right)]
    if token is not None:
        keys += ["tab", Paste(token)]
    if command is not None:
        keys += ["tab", Paste(command)]
    return [*keys, "enter"] if submit else keys


def _flat(text: str) -> str:
    """A frame without its box lines and line breaks, so wrapped sentences can be found."""
    return " ".join(re.sub(r"[│╭╮╰╯─━╌]", " ", text).split())


def _wiz_section(path: Path, profile: str = "default") -> dict[str, Any]:
    section = written_profile(path, profile)["wiz"]
    assert isinstance(section, dict)
    return section


def _token_program(tmp_path: Path, *, token: str = "tok", exit_code: int = 0) -> str:
    """An executable that prints ``token`` (or fails), standing in for ``op read ...``."""
    script = tmp_path / "bin" / "print-token"
    script.parent.mkdir(exist_ok=True)
    body = f"import sys\nprint({token!r})\nsys.exit({exit_code})\n"
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def _login(url: str, *, envy: bool = False) -> str | None:
    """The token a run gets for ``url``'s server (``wiz``'s, or ``envy``'s), if any."""
    found = (
        ENVY_TOKEN.find(EnvyServer(url=HttpUrl(url)))
        if envy
        else WIZ_TOKEN.find(WizServer(url=HttpUrl(url)))
    )
    return None if found is None else found.get_secret_value()


def _result(run: ScreenRun[SetupModel, SetupResult]) -> SetupResult:
    assert isinstance(run.outcome, Quit), run.frame
    assert run.result is not None
    return run.result


# --- writes: each token branch writes what the wizard wrote ----------------------


def test_check_passes_then_writes_a_stored_token(
    _isolated_config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    credentials: MemoryCredentials,
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")

    run = drive_screen(_build(), [*_keys("https://wiz", token=" tok "), "esc", "esc"])

    assert _wiz_section(_isolated_config) == {"server": {"url": "https://wiz/"}}
    assert list(credentials.entries.values()) == ["tok"]
    assert _login("https://wiz") == "tok"
    assert PROBES == ["probed"]
    assert run.commands_run == ("probe", "save")
    result = _result(run)
    assert (result.touched, result.interrupted) == (("wiz",), False)
    set_line, stored_line = (text for _, text in result.notes)
    assert set_line == f"set wiz.server.url in profile default (config: {_isolated_config})"
    assert stored_line.startswith("stored the wiz token for url=https://wiz: memory (")


def test_check_passes_then_writes_a_command(_isolated_config: Path, tmp_path: Path) -> None:
    program = _token_program(tmp_path)
    write_config(_isolated_config, "format_version: 2\n")

    # No store is installed: the tabs are Command and Env, so the command is the first.
    run = drive_screen(
        _build(), [*_keys("https://wiz", command=f"{program} --flag 'two words'"), "esc", "esc"]
    )

    assert _wiz_section(_isolated_config) == {"server": {"url": "https://wiz/"}}
    assert _login("https://wiz") == "tok"
    assert run.commands_run == ("prime", "probe", "save")
    assert PROBES == ["probed"]


def test_check_passes_then_writes_the_env_choice(_isolated_config: Path) -> None:
    run = drive_screen(_build(_envy()), [*_keys("https://envy", settings=1, right=1), "esc", "esc"])

    assert read_config_dict(_isolated_config)["envy"] == {"server": {"url": "https://envy/"}}
    assert ("info", "export $ENVY_TOKEN in your shell for untaped envy to use it") in (
        _result(run).notes
    )


def _seed(stores: FakeStores, tmp_path: Path, entries: dict[str, str]) -> None:
    """Entries already in the fake store (and, for ``pass``, their ``.gpg`` files)."""
    stores.state.write_text(json.dumps(entries), encoding="utf-8")
    for key in entries:
        gpg = tmp_path / "password-store" / f"{key}.gpg"
        gpg.parent.mkdir(parents=True, exist_ok=True)
        gpg.write_text("encrypted", encoding="utf-8")


def test_check_passes_then_keeps_the_current_token(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WIZ_TOKEN", "kept")
    write_config(_isolated_config, "format_version: 2\nwiz:\n  server: {url: https://old}\n")

    run = drive_screen(_build(), [*_keys("https://new"), "esc", "esc"])

    assert _wiz_section(_isolated_config) == {"server": {"url": "https://new/"}}
    assert _result(run).touched == ("wiz",)


# --- the check comes first -------------------------------------------------------


def test_check_fails_then_nothing_is_written(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)

    run = drive_screen(_build(), _keys("https://wiz", token="bad"))

    assert run.commands_run == ("probe",)
    assert not _isolated_config.exists()
    assert stores.entries() == {}
    flat = _flat(run.frame)
    assert "HTTP 401 from https://wiz/me" in flat
    assert "Save anyway" in flat and "Cancel" in flat
    assert "failed" in flat  # the status of the plugin


def test_a_failed_check_names_the_variable_that_answered_instead_of_the_typed_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    monkeypatch.setenv("UNTAPED_WIZ__TOKEN", "exported-and-wrong")
    FAIL.append(True)

    # The store's tab is one step right of keeping what the variable gives.
    run = drive_screen(_build(), _keys("https://wiz", right=1, token="typed-and-right"))

    flat = _flat(run.frame)
    assert "HTTP 401" in flat
    assert "$UNTAPED_WIZ__TOKEN is set" in flat and "not the token given here" in flat
    assert "exported-and-wrong" not in flat and "typed-and-right" not in flat


def test_save_anyway_writes(
    _isolated_config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    credentials: MemoryCredentials,
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)

    # After the failed check the focus is on its buttons, on Cancel: Save anyway is left of it.
    run = drive_screen(
        _build(), [*_keys("https://wiz", token="bad"), "left", "enter", "esc", "esc"]
    )

    assert run.commands_run == ("probe", "save")
    assert list(credentials.entries.values()) == ["bad"]
    assert _login("https://wiz") == "bad"
    assert _wiz_section(_isolated_config) == {"server": {"url": "https://wiz/"}}
    assert "saved, check failed" in _flat(run.frames[-2])
    assert _result(run).touched == ("wiz",)


def test_a_failed_check_is_forgotten_when_the_values_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)

    run = drive_screen(_build(), [*_keys("https://wiz", token="bad"), "shift-tab", "x"])

    flat = _flat(run.frame)
    assert "Save anyway" not in flat
    assert "HTTP 401" not in flat
    assert "Save" in flat


def test_cancel_forgets_the_failed_check_and_returns_to_the_rows(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)

    run = drive_screen(_build(), [*_keys("https://wiz", token="bad"), "enter"])

    assert run.model.focus == "section"
    assert run.model.failed == {}
    assert "Save anyway" not in _flat(run.frame)
    assert not _isolated_config.exists()


def test_only_online_probes_run_before_saving(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    offline: list[str] = []
    from untaped.sdk.health.doctor import DoctorCheck, DoctorResult

    def offline_run(_ctx: object) -> DoctorResult:
        offline.append("ran")
        return DoctorResult(id="wiz.offline", ok=True, detail="x")

    spec = make_plugin(
        "wiz",
        settings=WizProfile,
        offline=DoctorCheck(title="offline", run=offline_run),  # type: ignore[arg-type]
        api=wiz_api(),
    )
    install_fake_stores(tmp_path, monkeypatch, "pass")

    drive_screen(_build(spec), _keys("https://wiz", token="tok"))

    assert offline == []
    assert PROBES == ["probed"]


def test_a_check_that_warns_is_not_reported_as_ok(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untaped.sdk.health.doctor import DoctorCheck, DoctorResult

    def warns(_ctx: object) -> DoctorResult:
        return DoctorResult(ok=True, warn=True, detail="the server runs another version")

    spec = make_plugin(
        "wiz",
        settings=WizProfile,
        version=DoctorCheck(title="version", run=warns, network="online"),  # type: ignore[arg-type]
        api=wiz_api(),
    )
    install_fake_stores(tmp_path, monkeypatch, "pass")

    run = drive_screen(_build(spec), _keys("https://wiz", token="tok"))

    assert _wiz_section(_isolated_config) == {"server": {"url": "https://wiz/"}}
    assert dict((row.name, row.status) for row in run.model.rows)["wiz"] == "saved, check warned"
    assert "saved, check warned" in _flat(run.frame)


def test_a_plugin_without_an_online_check_saves_directly(_isolated_config: Path) -> None:
    run = drive_screen(_build(_envy()), [*_keys("https://envy", settings=1, right=1)])

    assert run.commands_run == ("probe", "save")
    assert "saved" in _flat(run.frame)
    assert _wiz_section_for(_isolated_config, "envy") == {"server": {"url": "https://envy/"}}


def _wiz_section_for(path: Path, section: str) -> dict[str, Any]:
    node = read_config_dict(path)[section]
    assert isinstance(node, dict)
    return node


def test_a_failing_token_command_is_the_check_result(
    _isolated_config: Path, tmp_path: Path
) -> None:
    program = _token_program(tmp_path, exit_code=3)

    run = drive_screen(_build(), _keys("https://wiz", command=program))

    assert run.commands_run == ("prime",)  # no probe: the command itself failed
    assert PROBES == []
    assert "exited with status 3" in _flat(run.frame)
    assert "Save anyway" in _flat(run.frame)
    assert not _isolated_config.exists()


def test_a_malformed_token_command_writes_nothing(_isolated_config: Path) -> None:
    run = drive_screen(_build(), _keys("https://wiz", command='pass show "wiz'))

    assert run.commands_run == ()
    assert "invalid wiz token command" in _flat(run.frame)
    assert not _isolated_config.exists()


def test_a_relative_token_command_is_refused_before_anything_is_written(
    _isolated_config: Path,
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    config = _isolated_config.read_bytes()

    run = drive_screen(_build(profile="lab"), _keys("https://wiz", command="./print-token"))

    assert run.commands_run == ()  # neither run nor saved: not even the new profile
    flat = _flat(run.frame)
    assert "the wiz token command: the program './print-token' is a relative path" in flat
    assert "--token-command" not in flat  # an option this screen does not have
    assert "Save anyway" not in flat
    assert _isolated_config.read_bytes() == config


def test_a_token_command_nothing_on_path_answers_is_refused_before_anything_is_written(
    _isolated_config: Path,
) -> None:
    write_config(_isolated_config, "format_version: 2\n")
    config = _isolated_config.read_bytes()

    run = drive_screen(_build(), _keys("https://wiz", command="no-such-untaped-program show"))

    assert run.commands_run == ()
    flat = _flat(run.frame)
    assert "the wiz token command: the program 'no-such-untaped-program' is not found" in flat
    assert "--token-command" not in flat  # an option this screen does not have
    assert _isolated_config.read_bytes() == config


def test_a_token_command_whose_program_does_not_exist_yet_is_saved_with_a_warning(
    tmp_path: Path,
) -> None:
    program = tmp_path / "later" / "print-token"

    # The check runs the program and fails; Save anyway is left of Cancel.
    keys = [*_keys("https://wiz", command=str(program)), "left", "enter", "esc", "esc"]
    run = drive_screen(_build(), keys)

    assert run.commands_run == ("prime", "save")
    warning = (
        f"the wiz token command: the program '{program}' does not exist, so the command "
        "cannot print a token until it does"
    )
    assert ("warning", warning) in _result(run).notes


def test_an_empty_url_and_an_empty_token_are_refused_in_place(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    run = drive_screen(_build(), _keys("", token=""))

    assert run.commands_run == ()
    flat = _flat(run.frame)
    assert "Enter the URL." in flat and "Enter a token." in flat
    assert not _isolated_config.exists()


def test_a_token_typed_after_it_was_asked_for_is_taken(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    keys: list[ScreenKey] = ["enter", "enter", Paste("https://wiz.example.com"), "ctrl-s"]

    asked = drive_screen(_build(), keys)
    drive_screen(_build(), [*keys, Paste("tok"), "enter"])

    assert "Enter a token." in _flat(asked.frame)
    assert _wiz_section(_isolated_config) == {"server": {"url": "https://wiz.example.com/"}}
    assert _login("https://wiz.example.com") == "tok"


def test_the_overlay_never_writes_and_never_changes_get_settings(
    _isolated_config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    credentials: MemoryCredentials,
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    write_config(_isolated_config, "format_version: 2\nwiz:\n  server: {url: https://old}\n")
    config = _isolated_config.read_bytes()
    seen: list[tuple[str | None, str | None]] = []

    def probe() -> str:
        # A cross-section read: it goes through get_settings(), which the overlay bypasses.
        wiz = get_settings().wiz  # type: ignore[attr-defined]
        server = app_context().section("wiz", WizProfile).server
        assert server is not None
        seen.append((str(wiz.server.url), WIZ_TOKEN.get(server).get_secret_value()))
        return "ok"

    spec = make_plugin("wiz", settings=WizProfile, api=OnlineCheck(probe=probe))
    FAIL.clear()
    screen = _build(spec)
    host = FakeHost(threads=True)
    runtime = Runtime(screen, host, theme=BUILTIN_THEMES["default"], size=(100, 30))
    runtime.start()
    for key in _keys("https://new", token="candidate", submit=False):
        runtime.send(_message(key))
    runtime.send(KeyPress("ctrl-s"))
    host.deliver()  # the probe, on a worker thread, saw the candidate values
    assert seen == [("https://new/", "candidate")]
    # The main thread never saw them (the check dropped the cache; it was never filled).
    main = get_settings().wiz  # type: ignore[attr-defined]
    assert (str(main.server.url), WIZ_TOKEN.find(main.server)) == ("https://old/", None)
    assert current_overlay() is None
    host.deliver()  # ... then the write ran, on its own thread
    host.join()

    # The write went through the repository (the cache was dropped by it, not filled).
    assert _wiz_section(_isolated_config) == {"server": {"url": "https://new/"}}
    assert list(credentials.entries.values()) == ["candidate"]
    assert config != _isolated_config.read_bytes()


def _message(key: ScreenKey) -> object:
    return key if isinstance(key, Paste | Resize) else KeyPress(key)


def test_a_failed_check_leaves_the_files_and_the_cache_alone(
    _isolated_config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    credentials: MemoryCredentials,
) -> None:
    stores = install_fake_stores(tmp_path, monkeypatch, "pass")
    write_config(_isolated_config, "format_version: 2\nwiz:\n  server: {url: https://old}\n")
    config = _isolated_config.read_bytes()
    FAIL.append(True)
    screen = _build()  # building tests the store once; nothing after that touches it
    calls = list(stores.calls())

    drive_screen(screen, _keys("https://new", token="bad"))

    assert _isolated_config.read_bytes() == config
    assert stores.entries() == {} and stores.calls() == calls
    assert credentials.entries == {}
    after = get_settings().wiz  # type: ignore[attr-defined]
    assert (str(after.server.url), WIZ_TOKEN.find(after.server)) == ("https://old/", None)


# --- timing: one check at a time, quitting during a save --------------------------


def _held(
    screen: Screen[SetupModel, SetupResult],
) -> tuple[Runtime[SetupModel, SetupResult], FakeHost]:
    host = FakeHost()
    runtime = Runtime(screen, host, theme=BUILTIN_THEMES["default"], size=(100, 30))
    runtime.start()
    return runtime, host


def _send(runtime: Runtime[SetupModel, SetupResult], keys: Sequence[ScreenKey]) -> None:
    for key in keys:
        runtime.send(_message(key))


def test_a_save_while_a_check_runs_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    runtime, host = _held(_build())
    _send(runtime, _keys("https://wiz", token="tok"))
    assert runtime.model.phase == "probing"

    # Another try while the check runs (esc would cancel it): ctrl-s, enter, on Save.
    _send(runtime, ["ctrl-s", "enter", "tab", "enter"])
    runtime.send(KeyPress("ctrl-s"))

    assert host.spawned == ["background"]  # still the one probe
    host.deliver_all()
    assert PROBES == ["probed"]
    assert host.spawned == ["background", "write"]


def test_esc_while_checking_cancels_the_check_and_saves_nothing(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    runtime, host = _held(_build())
    _send(runtime, _keys("https://wiz", token="tok"))
    assert runtime.model.phase == "probing"
    assert "esc cancel check" in rendered_text(runtime.renderable(), 100, 30)

    _send(runtime, ["esc"])
    cancelled = _flat(rendered_text(runtime.renderable(), 100, 30))
    host.deliver_all()  # the check returns after the cancel: it saves nothing

    assert "the check was cancelled; nothing was saved" in cancelled
    assert runtime.model.phase == "idle"
    assert runtime.model.focus == "form"  # still on the values, to change or save again
    statuses = dict((row.name, row.status) for row in runtime.model.rows)
    assert statuses["wiz"] == "not configured"
    assert host.spawned == ["background"]  # the check ran; no write followed it
    assert runtime.model.saved == ()
    assert "wiz" not in written_profile(_isolated_config, "default")


def test_a_cancelled_check_that_returns_late_never_answers_the_next_one(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    runtime, host = _held(_build())
    _send(runtime, _keys("https://wiz", token="tok"))
    _send(runtime, ["esc", "ctrl-s"])  # cancel, then check again
    assert runtime.model.phase == "probing"
    assert host.spawned == ["background", "background"]

    host.run_job()  # the cancelled check passes...
    FAIL.append(True)
    host.run_job()  # ...the one asked for now fails
    host.deliver_all()

    assert host.spawned == ["background", "background"]  # nothing was written
    assert runtime.model.phase == "idle"
    assert "wiz" in runtime.model.failed  # the form offers Save anyway, for this check
    assert "wiz" not in written_profile(_isolated_config, "default")


def test_a_second_form_cannot_start_a_check_while_one_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    runtime, host = _held(_build(_envy(), _wiz()))  # listed by name: envy, then wiz
    _send(runtime, _keys("https://envy", settings=1, token="tok"))
    assert runtime.model.phase == "probing"

    # Out of the form and the rows (shift-tab: esc would cancel the check), down to wiz.
    _send(runtime, ["shift-tab", "shift-tab", "down", *_keys("https://wiz", token="x")])

    assert host.spawned == ["background"]  # the second form never started a check
    assert runtime.model.phase == "probing"
    assert runtime.model.name == "wiz"  # (it is only selected)


def test_a_save_that_lands_while_another_row_is_selected_leaves_the_keys_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    runtime, host = _held(_build())
    _send(runtime, _keys("https://wiz", token="tok"))
    assert runtime.model.phase == "probing"

    # Out of the form and the rows (esc would cancel the check), up to this install.
    _send(runtime, ["shift-tab", "shift-tab", "up"])
    assert runtime.model.name == "this install"
    host.deliver_all()  # the check passes and the save lands

    statuses = dict((row.name, row.status) for row in runtime.model.rows)
    assert statuses["wiz"] == "ok"
    assert runtime.model.focus == "list"  # this install has no rows to be in
    _send(runtime, ["down"])
    assert runtime.model.name == "wiz"


def test_a_save_that_lands_in_its_form_goes_back_to_the_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    runtime, host = _held(_build())
    _send(runtime, _keys("https://wiz", token="tok"))

    host.deliver_all()

    assert runtime.model.name == "wiz"
    assert runtime.model.focus == "section"


@pytest.mark.parametrize("quit_key", ["esc", "ctrl-c"])
def test_quitting_during_a_save_leaves_a_complete_write(
    quit_key: str, _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    program = _token_program(tmp_path)
    runtime, host = _held(_build())
    _send(runtime, _keys("https://new", right=1, command=program))
    for _ in range(2):  # the prime, then the check
        host.run_jobs()
        host.deliver()
    assert runtime.model.phase == "saving"
    assert host.spawned[-1] == "write"  # held: it has not run

    _send(runtime, ["esc", "esc", quit_key])  # out of the form, the rows, then quit
    assert runtime.outcome is None  # the screen waits for the write
    assert host.finishes == 0
    host.run_jobs()
    host.deliver()

    assert isinstance(runtime.outcome, Quit)
    result = runtime.outcome.result
    assert result.touched == ("wiz",)
    assert result.interrupted is (quit_key == "ctrl-c")
    assert _wiz_section(_isolated_config) == {"server": {"url": "https://new/"}}
    assert _login("https://new") == "tok"
    assert host.finishes == 1


def test_a_write_that_fails_while_quitting_is_reported_not_lost(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    monkeypatch.setenv("STUB_MODE", "gpg-roundtrip")
    runtime, host = _held(_build())
    _send(runtime, _keys("https://wiz", token="tok"))
    host.run_jobs()
    host.deliver()
    assert runtime.model.phase == "saving"

    _send(runtime, ["esc", "esc", "esc"])
    host.run_jobs()
    host.deliver()

    assert isinstance(runtime.outcome, Quit)
    result = runtime.outcome.result
    assert result.touched == ()
    assert any(
        kind == "warning" and text.startswith("could not save wiz: gpg decrypt failed")
        for kind, text in result.notes
    )
    assert not _isolated_config.exists()


def test_ctrl_c_while_a_token_command_has_the_terminal_ends_with_what_was_written(
    _isolated_config: Path, tmp_path: Path
) -> None:
    program = _token_program(tmp_path)
    envy = make_plugin("envy", settings=EnvProfile)
    runtime, host = _held(_build(envy, _wiz()))  # listed by name: envy, then wiz
    _send(runtime, _keys("https://envy", settings=1, right=1))  # envy saves: the Env tab
    host.deliver_all()
    assert runtime.model.saved == (("default", "envy"),)
    _send(runtime, ["esc", "down", *_keys("https://wiz", command=program)])
    assert host.spawned[-1] == "suspend"  # held: the command has the terminal

    runtime.send(KeyPress("ctrl-c"))  # the terminal host's message for a SIGINT then

    assert isinstance(runtime.outcome, Quit)
    result = runtime.outcome.result
    assert result.interrupted is True
    assert result.touched == ("envy",)
    assert ("info", "export $ENVY_TOKEN in your shell for untaped envy to use it") in result.notes
    assert "wiz" not in read_config_dict(_isolated_config)


# --- quitting --------------------------------------------------------------------


def test_esc_on_the_list_quits_with_the_touched_set(_isolated_config: Path) -> None:
    run = drive_screen(_build(), ["esc"])

    assert isinstance(run.outcome, Quit)  # never a Cancel
    assert run.result == SetupResult("default", (), (), interrupted=False)


def test_ctrl_c_on_the_list_quits_interrupted(_isolated_config: Path) -> None:
    run = drive_screen(_build(_envy()), [*_keys("https://envy", settings=1, right=1), "ctrl-c"])

    assert not isinstance(run.outcome, Cancel)
    assert _result(run).touched == ("envy",)
    assert _result(run).interrupted is True


def test_ctrl_c_in_a_field_quits_interrupted_too() -> None:
    run = drive_screen(_build(), ["enter", "ctrl-c"])

    assert _result(run).interrupted is True


def test_esc_in_the_form_goes_back_to_the_list_first() -> None:
    run = drive_screen(_build(), ["enter", "esc"])

    assert run.outcome is None
    assert run.model.focus == "list"


# --- profile ---------------------------------------------------------------------


def test_new_profile_is_created_once(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    write_config(_isolated_config, "format_version: 2\n")
    screen = _build(_wiz(), _envy(), profile="prod")  # listed by name: envy, then wiz

    run = drive_screen(
        screen,
        [
            *_keys("https://envy", settings=1, right=2),
            "esc",
            "down",
            *_keys("https://wiz", token="t"),
            "esc",
            "esc",
        ],
    )

    result = _result(run)
    assert result.profile == "prod"
    assert result.touched == ("envy", "wiz")
    assert [text for _, text in result.notes].count("created profile: prod") == 1
    config = read_config_dict(_isolated_config)
    assert "active" not in config
    assert set(config["profiles"]["prod"]) == {"wiz", "envy"}


def test_preflight_failure_writes_nothing(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = install_fake_stores(tmp_path, monkeypatch, "pass")
    monkeypatch.setenv("STUB_MODE", "gpg-roundtrip")
    write_config(_isolated_config, "format_version: 2\n")
    config = _isolated_config.read_bytes()

    run = drive_screen(_build(profile="prod"), _keys("https://wiz", token="tok"))

    assert run.commands_run == ("probe", "save")
    assert "gpg decrypt failed for the pass store" in _flat(run.frame)
    assert stores.entries() == {}
    assert _isolated_config.read_bytes() == config  # not even the profile
    assert run.model.saved == ()
    assert "failed" in _flat(run.frame)


def test_changing_the_profile_reloads_the_forms(_isolated_config: Path) -> None:
    write_config(
        _isolated_config,
        "format_version: 2\nwiz:\n  server: {url: https://default.example}\n"
        "profiles:\n  prod:\n    wiz:\n      server: {url: https://prod.example}\n",
    )

    run = drive_screen(_build(), ["enter", "esc", "shift-tab", "ctrl-u", Paste("prod"), "enter"])

    assert run.commands_run == ("load_profile",)
    assert run.model.current == "prod"
    assert run.model.focus == "list"
    assert "https://default.example" in run.frames[1]
    assert "https://prod.example" in _flat(run.frame)


def test_an_empty_profile_name_is_refused_in_place() -> None:
    run = drive_screen(_build(), ["shift-tab", "ctrl-u", "enter"])

    assert run.commands_run == ()
    assert "Enter a profile name." in run.frame


@pytest.mark.parametrize("name", ["my profile", "-work", "a/b"])
def test_a_name_no_profile_can_have_is_refused_in_place(name: str) -> None:
    run = drive_screen(_build(), ["shift-tab", "ctrl-u", Paste(name), "enter"])

    assert run.commands_run == ()  # nothing is loaded under a name that could never be written
    assert "letters, digits" in _flat(run.frame)
    assert run.model.current == "default" and run.model.focus == "profile"


def test_the_profile_field_completes_existing_profiles(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  production: {}\n")

    run = drive_screen(_build(), ["shift-tab", "ctrl-u", "p"])

    assert "production" in run.frame


def test_open_profile_completions_keep_the_frame_on_screen(_isolated_config: Path) -> None:
    profiles = "".join(f"  p{n}: {{}}\n" for n in range(8))
    write_config(_isolated_config, f"format_version: 2\nprofiles:\n{profiles}")

    run = drive_screen(_build(), ["shift-tab", "ctrl-u", "p"], size=(200, 24))  # header on one line

    lines = run.frame.splitlines()
    assert "p0" in run.frame
    assert len(lines) <= 24
    assert any(line.startswith("╰") and "╯╰" in line for line in lines), run.frame  # both panes
    assert "? help" in lines[-1]


# --- what the screen shows -------------------------------------------------------


def test_a_status_per_state(_isolated_config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNTAPED_READY__TOKEN", "t")
    specs = [
        make_plugin(name, settings=WizProfile) for name in ("ready", "bare", "fresh", "broken")
    ]
    write_config(
        _isolated_config,
        "format_version: 2\nready: {server: {url: https://r}}\n"
        "bare: {server: {url: https://b}}\nbroken: {server: {url: [1, 2]}}\n",
    )

    frame = drive_screen(_build(*specs)).frame

    for name, status in (
        ("ready", "configured"),
        ("bare", "missing token"),
        ("fresh", "not configured"),
        ("broken", "invalid settings"),
    ):
        assert re.search(rf"{name}\s+{status}", frame), frame
    # Those that still need something come first, in the order the services are listed.
    names = [row.name for row in drive_screen(_build(*specs)).model.rows[1:5]]
    assert names == ["bare", "broken", "fresh", "ready"]


def test_progress_statuses_use_the_ellipsis_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    runtime, host = _held(_build())
    _send(runtime, _keys("https://wiz", token="tok"))

    checking = rendered_text(runtime.renderable(), 100, 30)
    host.run_jobs()
    host.deliver()
    saving = rendered_text(runtime.renderable(), 100, 30)

    assert re.search(r"wiz\s+checking…", checking)
    assert re.search(r"wiz\s+saving…", saving)


_UNSET = ServiceState(values={})


def test_tabs_offer_the_same_choices_as_before(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    store = pick_store()
    [wiz] = [each for each in compose(_wiz()).plugins if each.name == "wiz"]

    def offered(state: ServiceState, store: Any = store) -> list[str]:
        return [c.value for c in _token_choices(wiz, state, store)]

    stored = ServiceState(values={}, secret_sources={"token": "stored 1a2b3c4d"})
    assert offered(stored) == ["keep", "store", "command", "env"]
    assert offered(_UNSET) == ["store", "command", "env"]
    assert offered(_UNSET, None) == ["command", "env"]


def test_without_a_store_the_tabs_never_offer_plain_text() -> None:
    run = drive_screen(_build(_envy()), ["enter", "enter", "tab"], size=(110, 32))

    flat = _flat(run.frame)
    assert "Command" in flat and "Env" in flat
    assert "Enter" not in flat.split("Token source", 1)[1].split("Token")[0]


def test_the_tab_labels_name_the_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")

    run = drive_screen(_build(), ["enter", "enter", "tab"])

    assert re.search(r"pass\s+Command\s+Env", run.frame)


# --- secrets never show ----------------------------------------------------------


@pytest.mark.parametrize("branch", ["store", "command"])
def test_token_never_in_a_frame(
    branch: str, _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    keys: list[ScreenKey]
    if branch == "store":
        keys = _keys("https://wiz", token=SECRET)
    else:
        keys = _keys("https://wiz", right=1, command=_token_program(tmp_path, token=SECRET))

    failing = drive_screen(_build(), keys[:-1])  # typed, not submitted
    run = drive_screen(_build(), keys)

    for each in (run, failing):
        assert all(SECRET not in frame for frame in each.frames)
        assert SECRET not in repr(each.model)
    assert SECRET not in repr(run.result)


def test_a_failed_check_never_shows_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)

    run = drive_screen(_build(), _keys("https://wiz", token=SECRET))

    assert all(SECRET not in frame for frame in run.frames)
    assert SECRET not in repr(run.model)  # the candidate is kept for Save anyway


# --- commands --------------------------------------------------------------------


def test_the_command_tab_runs_the_token_command_as_a_suspend_command(tmp_path: Path) -> None:
    program = _token_program(tmp_path)
    runtime, host = _held(_build())

    _send(runtime, _keys("https://wiz", command=program))
    host.run_jobs()
    host.deliver()
    host.run_jobs()
    host.deliver()
    host.run_jobs()
    host.deliver()

    assert host.spawned == ["suspend", "background", "write"]


def test_the_token_command_is_primed_before_the_background_check(tmp_path: Path) -> None:
    program = _token_program(tmp_path, token="primed-value")
    from untaped.sdk.network.auth import clear_token_cache

    clear_token_cache()
    seen: list[str] = []

    def probe() -> str:
        server = app_context().section("wiz", WizProfile).server
        assert server is not None
        seen.append(WIZ_TOKEN.get(server).get_secret_value())  # cached by the suspended command
        return "ok"

    spec = make_plugin("wiz", settings=WizProfile, api=OnlineCheck(probe=probe))

    drive_screen(_build(spec), _keys("https://wiz", command=program))

    assert seen == ["primed-value"]


def test_a_kept_token_that_is_a_stored_command_is_read_with_the_terminal_free(
    _isolated_config: Path, tmp_path: Path
) -> None:
    from untaped.sdk.network._credential_store import store_command
    from untaped.sdk.network.auth import clear_token_cache

    clear_token_cache()
    write_config(_isolated_config, "format_version: 2\nwiz:\n  server: {url: https://wiz}\n")
    compose(_wiz())
    key = WizServer(url=HttpUrl("https://wiz"))
    store_command(WIZ_TOKEN, key, [_token_program(tmp_path, token="from-command")])
    runtime, host = _held(_build())

    _send(runtime, ["enter", "enter", "ctrl-s"])  # the form as it opened: keep the token
    host.run_jobs()
    host.deliver()
    host.run_jobs()

    # The command may ask at the terminal, so it runs before the background check, not in it.
    assert host.spawned[:2] == ["suspend", "background"]


def test_a_kept_stored_command_runs_again_for_each_check(
    _isolated_config: Path, tmp_path: Path
) -> None:
    from untaped.sdk.network._credential_store import store_command
    from untaped.sdk.network.auth import clear_token_cache

    clear_token_cache()
    write_config(_isolated_config, "format_version: 2\nwiz:\n  server: {url: https://wiz}\n")
    held = tmp_path / "held-token"
    held.write_text("expired\n", encoding="utf-8")
    script = tmp_path / "read-token"
    script.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.write(open({str(held)!r}).read())\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    seen: list[str] = []

    def probe() -> str:
        server = app_context().section("wiz", WizProfile).server
        assert server is not None
        seen.append(WIZ_TOKEN.get(server).get_secret_value())
        held.write_text("renewed\n", encoding="utf-8")  # what its owner does between two checks
        return "ok"

    spec = make_plugin("wiz", settings=WizProfile, api=OnlineCheck(probe=probe))
    compose(spec)
    store_command(WIZ_TOKEN, WizServer(url=HttpUrl("https://wiz")), [str(script)])

    # Keep the token, check; open the form again, keep, check.
    drive_screen(_build(spec), ["enter", "enter", "ctrl-s", "enter", "enter", "ctrl-s"])

    assert seen == ["expired", "renewed"]


# --- looks -----------------------------------------------------------------------


@pytest.mark.parametrize("theme", sorted(BUILTIN_THEMES))
def test_every_theme_draws_the_screen(
    theme: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)

    run = drive_screen(
        _build(),
        [*_keys("https://wiz", token="bad"), "tab"],
        theme=BUILTIN_THEMES[theme],
        size=(100, 30),
    )

    assert all(len(line) <= 100 for frame in run.frames for line in frame.splitlines())
    if theme == "plain":
        assert all(frame.isascii() for frame in run.frames)


def test_plain_theme_frames_are_ascii(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")

    run = drive_screen(
        _build(_wiz(), _envy()),
        [*_keys("https://wiz", token="tok"), "down", "enter", "tab", "right", "?"],
        theme=BUILTIN_THEMES["plain"],
    )

    assert all(frame.isascii() for frame in run.frames), run.frame


def test_the_screen_is_usable_on_a_narrow_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")

    run = drive_screen(_build(), ["enter", "tab", Resize(60, 24)], size=(100, 30))

    assert all(len(line) <= 100 for line in run.frames[-1].splitlines())
    assert "Setup" in run.frame and "wiz" in run.frame


@pytest.mark.parametrize("size", [(80, 24), (60, 20), (99, 24)])
def test_below_the_wide_layout_the_pane_in_use_stays_on_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    plugins = [make_plugin(f"extra{n}") for n in range(12)]  # a list taller than its share

    run = drive_screen(_build(_wiz(), *plugins), ["enter", "enter", "tab", "tab"], size=size)

    for frame in run.frames:
        lines = frame.splitlines()
        assert len(lines) <= size[1], frame
        assert "? help" in lines[-1], frame
    assert "config" in run.frames[0].splitlines()[0]  # the header keeps to one line
    assert "connection" in run.frames[1]  # the section's rows
    assert "URL" in run.frames[2]  # the form's first field
    assert "Token source" in run.frames[4]  # and the one tab reached


def test_scripted_keys_run_the_screen_end_to_end(_isolated_config: Path) -> None:
    keys = ScreenKeys(*_keys("https://envy", settings=1, right=1), "esc", "esc")

    run = drive_screen(_build(_envy()), keys)

    assert _result(run).touched == ("envy",)


# --- the profile field and the forms agree ---------------------------------------


_TWO_PROFILES = (
    "format_version: 2\nwiz:\n  server: {url: https://default.example}\n"
    "profiles:\n  prod:\n    wiz:\n      server: {url: https://prod.example}\n"
)


@pytest.mark.parametrize("key", ["tab", "shift-tab"])
def test_leaving_the_profile_field_loads_what_is_typed(_isolated_config: Path, key: str) -> None:
    write_config(_isolated_config, _TWO_PROFILES)

    run = drive_screen(_build(), ["shift-tab", "ctrl-u", Paste("prod"), key])

    assert run.commands_run == ("load_profile",)
    assert run.model.current == "prod"
    assert run.model.profile.value == "prod"
    assert "https://prod.example" in _flat(run.frame)


def test_ctrl_s_in_the_profile_field_loads_it_and_never_saves_to_the_old_profile(
    _isolated_config: Path,
) -> None:
    write_config(_isolated_config, _TWO_PROFILES)
    config = _isolated_config.read_bytes()

    run = drive_screen(_build(_envy()), ["shift-tab", "ctrl-u", Paste("prod"), "ctrl-s"])

    assert run.commands_run == ("load_profile",)
    assert run.model.current == "prod"
    assert run.model.saved == ()
    assert _isolated_config.read_bytes() == config


def test_saving_after_leaving_the_profile_field_writes_the_typed_profile(
    _isolated_config: Path,
) -> None:
    write_config(_isolated_config, _TWO_PROFILES)

    run = drive_screen(
        _build(_envy()),
        [
            "shift-tab",
            "ctrl-u",
            Paste("prod"),
            "tab",
            *_keys("https://envy", settings=1, right=1),
            "esc",
            "esc",
        ],
    )

    assert _result(run).profile == "prod"
    config = read_config_dict(_isolated_config)
    assert config["profiles"]["prod"]["envy"]["server"] == {"url": "https://envy/"}
    assert "envy" not in config


def test_leaving_an_unchanged_or_empty_profile_field_does_not_load() -> None:
    same = drive_screen(_build(), ["shift-tab", "tab"])
    assert (same.commands_run, same.model.focus) == ((), "list")
    stay = drive_screen(_build(), ["shift-tab", "shift-tab"])
    assert (stay.commands_run, stay.model.focus) == ((), "profile")
    # esc closes the completions (the base, ``default``, is always offered) so tab leaves.
    empty = drive_screen(_build(), ["shift-tab", "ctrl-u", "esc", "tab"])
    assert empty.commands_run == () and empty.model.focus == "profile"
    assert "Enter a profile name." in empty.frame


@pytest.mark.parametrize("phase", ["loading", "probing", "saving"])
def test_the_profile_field_cannot_be_edited_while_a_check_a_save_or_a_load_runs(phase: str) -> None:
    screen = _build()
    on_field = drive_screen(screen, ["shift-tab"]).model
    assert on_field.focus == "profile"
    busy = replace(on_field, phase=phase)  # type: ignore[arg-type]

    for message in (KeyPress("x"), Paste("y")):
        assert screen.update(busy, message) == (busy, [])

    # The same messages do edit it when nothing runs.
    typed, _ = screen.update(on_field, KeyPress("x"))
    assert typed.profile.value == "defaultx"


# --- Save anyway is per plugin -----------------------------------------------


def test_save_anyway_survives_another_plugin_saving(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)  # listed by name: envy, then wiz; only wiz has an online check
    keys: list[ScreenKey] = [
        "down",
        *_keys("https://wiz", token="bad"),  # wiz fails its check
        "esc",
        "esc",
        "up",
        *_keys(
            "https://envy", settings=1, right=2
        ),  # envy saves (it has no online check): the Env tab
        "esc",
        "down",
        "enter",
        "enter",  # back in wiz's form, on its buttons
        "left",  # Save anyway
        "enter",
    ]

    run = drive_screen(_build(_envy(), _wiz()), keys)

    assert _wiz_section_for(_isolated_config, "envy")["server"] == {"url": "https://envy/"}
    assert _wiz_section(_isolated_config)["server"] == {"url": "https://wiz/"}
    assert run.model.saved == (("default", "envy"), ("default", "wiz"))
    assert run.model.failed == {}


def test_a_failure_is_kept_for_each_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)

    run = drive_screen(_build(_envy(), _wiz()), ["down", *_keys("https://wiz", token="bad")])

    assert set(run.model.failed) == {"wiz"}
    assert "Save anyway" in _flat(run.frame)


def _pressed_save_anyway(
    model: SetupModel, screen: Screen[SetupModel, SetupResult]
) -> tuple[SetupModel, list[Any]]:
    from untaped.screen.components.buttons import Pressed

    updated, cmds = screen.update(model, Pressed("save_anyway"))
    return updated, list(cmds)


def test_save_anyway_does_nothing_unless_this_plugin_failed_and_nothing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stores(tmp_path, monkeypatch, "pass")
    FAIL.append(True)
    screen = _build(_envy(), _wiz())
    failed = drive_screen(screen, ["down", *_keys("https://wiz", token="bad")]).model
    assert set(failed.failed) == {"wiz"}

    # It writes for the failed plugin ...
    written, cmds = _pressed_save_anyway(failed, screen)
    assert [cmd.name for cmd in cmds] == ["save"] and written.phase == "saving"
    # ... not while a check or a save runs ...
    busy = replace(failed, phase="probing")
    assert _pressed_save_anyway(busy, screen) == (busy, [])
    # ... and not for a plugin that did not fail (a stale button), even though a candidate
    # is pending: here wiz failed, envy is selected.
    other = replace(failed, selected=1)  # row 0 is this install
    assert other.name == "envy" and other.pending is not None and "envy" not in other.failed
    assert _pressed_save_anyway(other, screen) == (other, [])
    nothing = replace(failed, failed={})
    assert nothing.pending is not None
    assert _pressed_save_anyway(nothing, screen) == (nothing, [])


# --- the footer ------------------------------------------------------------------


@pytest.mark.parametrize("width", [100, 80, 60])
def test_the_footer_names_what_the_keys_do_and_keeps_back_and_help(width: int) -> None:
    on_list = drive_screen(_build(), [], size=(width, 30))
    in_rows = drive_screen(_build(), ["enter"], size=(width, 30))
    in_form = drive_screen(_build(), ["enter", "enter"], size=(width, 30))
    in_profile = drive_screen(_build(), ["shift-tab"], size=(width, 30))

    for run in (in_rows, in_form):
        assert run.frame.splitlines()[-1].rstrip().endswith("esc back · ? help"), run.frame
    for run in (on_list, in_profile):  # where esc leaves the screen
        assert run.frame.splitlines()[-1].rstrip().endswith("esc quit · ? help"), run.frame
    if width >= 100:
        assert "enter open" in on_list.frame.splitlines()[-1]
        assert "enter open" in in_rows.frame.splitlines()[-1]  # the connection row
        assert "ctrl-s" not in on_list.frame.splitlines()[-1]  # rows write a field at a time
    if width >= 80:
        assert "ctrl-s save" in in_form.frame.splitlines()[-1]
        assert "enter load" in in_profile.frame.splitlines()[-1]
        assert "ctrl-s" not in in_profile.frame.splitlines()[-1]


def _footer(run: ScreenRun[SetupModel, SetupResult]) -> str:
    return run.frame.splitlines()[-1].rstrip()


def test_a_text_field_of_the_form_names_the_keys_that_move_and_save() -> None:
    in_url = drive_screen(_build(), ["enter", "enter"], size=(120, 30))

    assert _footer(in_url) == (
        "tab next · shift-tab previous · enter save · ctrl-s save · esc back · ? help"
    )


def test_left_and_right_are_named_only_where_they_choose() -> None:
    to_tabs = ["enter", "enter", "tab", "tab"]  # the URL, verify TLS, the token's source tabs
    on_tabs = drive_screen(_build(), to_tabs, size=(120, 30))
    in_command = drive_screen(_build(), [*to_tabs, "tab"], size=(120, 30))
    on_buttons = drive_screen(_build(), [*to_tabs, "tab", "tab"], size=(120, 30))

    assert _footer(on_tabs).startswith("left previous choice · right next choice · tab next · ")
    assert _footer(in_command).startswith("tab next · shift-tab previous · enter save")
    assert _footer(on_buttons).startswith(
        "left previous choice · right next choice · shift-tab previous · enter save · "
    )  # the last field: tab has nowhere to go


def test_enter_on_a_button_is_named_after_the_button() -> None:
    to_cancel = ["enter", "enter", "tab", "tab", "tab", "tab", "right"]

    assert "enter cancel" in _footer(drive_screen(_build(), to_cancel, size=(120, 30)))


def test_the_list_says_how_to_reach_the_profile_field() -> None:
    assert "shift-tab profile" in _footer(drive_screen(_build(), [], size=(100, 30)))


def test_up_from_the_first_row_enters_the_profile_field_and_down_leaves_it() -> None:
    up = drive_screen(_build(), ["up", "up"])  # the cursor opens on the second row
    back = drive_screen(_build(), ["up", "up", "down"])

    assert up.model.focus == "profile"
    assert (back.model.focus, back.model.selected) == ("list", 0)


def test_down_in_the_profile_field_loads_what_is_typed_as_tab_does(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  prod: {}\n")

    run = drive_screen(_build(), ["shift-tab", "ctrl-u", Paste("prod"), "down"])

    assert run.commands_run == ("load_profile",)
    assert (run.model.current, run.model.focus) == ("prod", "list")


def test_the_focused_profile_field_lists_the_profiles_there_are(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  lab: {}\n  prod: {}\n")

    on_list = drive_screen(_build(), [], size=(80, 24))
    in_field = drive_screen(_build(), ["shift-tab"], size=(80, 24))

    assert "profiles: default, lab, prod" not in on_list.frame
    assert "profiles: default, lab, prod" in in_field.frame
    assert len(in_field.frame.splitlines()) <= 24


def test_a_lone_profile_is_not_listed_under_its_field() -> None:
    assert "profiles:" not in drive_screen(_build(), ["shift-tab"]).frame


def test_more_profiles_than_the_field_is_wide_end_in_the_ellipsis(_isolated_config: Path) -> None:
    profiles = "".join(f"  profile-number-{n}: {{}}\n" for n in range(8))
    write_config(_isolated_config, f"format_version: 2\nprofiles:\n{profiles}")

    run = drive_screen(_build(), ["shift-tab"], size=(80, 24))

    listed = next(line for line in run.frame.splitlines() if line.startswith("profiles:"))
    assert listed.rstrip().endswith("…") and len(listed.rstrip()) <= 40
    assert len(run.frame.splitlines()) <= 24


def test_a_form_taller_than_its_pane_says_that_fields_follow() -> None:
    in_url = drive_screen(_build(), ["enter", "enter"], size=(80, 24))
    on_save = drive_screen(_build(), ["enter", "enter", "tab", "tab", "tab", "tab"], size=(80, 24))

    assert re.search(r"… \d more", in_url.frame[in_url.frame.index("wiz connection") :])
    pane = on_save.frame[on_save.frame.index("wiz connection") :]
    assert pane.splitlines()[1].lstrip("│ ").startswith("… ")  # the fields above the buttons
    assert "Save" in pane


# --- every check runs the token command ------------------------------------------


def test_a_retry_runs_the_token_command_again(tmp_path: Path) -> None:
    from untaped.sdk.network.auth import clear_token_cache

    clear_token_cache()
    runs = tmp_path / "runs"
    script = tmp_path / "bin" / "count-token"
    script.parent.mkdir()
    script.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\np = Path({str(runs)!r})\n"
        "p.write_text(p.read_text() + 'x' if p.exists() else 'x')\nprint('tok')\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    FAIL.append(True)  # the first check rejects the token

    # Submit, then submit the same values again (focus is on the command field).
    run = drive_screen(_build(), [*_keys("https://wiz", command=str(script)), "ctrl-s"])

    assert runs.read_text() == "xx"
    assert run.commands_run == ("prime", "probe", "prime", "probe")
    clear_token_cache()


# --- this install ----------------------------------------------------------------


def _about(model: SetupModel) -> str:
    """The text of this install's form."""
    return str(dict(model.forms["this install"].fields)["about"].text)  # type: ignore[attr-defined]


def test_the_first_row_is_this_install_and_the_cursor_starts_on_a_plugin() -> None:
    run = drive_screen(_build(), [], size=(120, 30))
    assert run.model.rows[0] == CapRow("this install", "not registered")
    assert run.model.name == "wiz"


def test_register_on_the_install_row_registers_and_says_so() -> None:
    opened = drive_screen(_build(), ["up", "enter"], size=(120, 30))
    assert "Register" in opened.frame
    about = _about(opened.model)
    assert about.startswith("Optional. Register ")
    assert "delete the caches that only older versions of untaped used" in about
    assert "ctrl-s register" in opened.frame.splitlines()[-1]

    run = drive_screen(_build(), ["up", "enter", "enter", "esc"], size=(120, 30))

    assert refs.this_install() is not None
    assert any(text.startswith("registered this install") for _, text in _result(run).notes)
    after = drive_screen(_build(), ["up", "enter"], size=(120, 30))
    assert after.model.rows[0].status == "registered"
    assert _about(after.model).startswith("Registered: untaped")
    assert "ctrl-s" not in after.frame.splitlines()[-1]


def test_enter_on_the_list_only_opens_the_row() -> None:
    drive_screen(_build(), ["up", "enter", "esc", "esc"], size=(120, 30))
    assert refs.this_install() is None


def test_a_failed_registration_shows_under_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> object:
        raise ConfigError("refs/ is read-only")

    monkeypatch.setattr(refs, "register_this_install", refuse)
    run = drive_screen(_build(), ["up", "enter", "enter"], size=(120, 30))
    assert run.model.rows[0].status == "not registered"
    assert run.model.forms["this install"].error == (
        "could not register this install: refs/ is read-only"
    )


def test_a_source_tree_says_so_and_offers_no_button(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refs, "environment", lambda: None)
    run = drive_screen(_build(), ["up", "enter"], size=(120, 30))
    assert run.model.rows[0].status == "source tree"
    assert "only an installed untaped can be registered" in _about(run.model)
    assert "Register" not in run.frame


def test_a_note_for_another_profile_hints_its_online_doctor() -> None:
    """``default`` goes without saying when the run picks no profile, as in doctor's own lines."""
    with install().running():
        assert _check_hint("prod") == "hint: run `untaped --profile prod doctor --online`"
        assert _check_hint("default") == "hint: run `untaped doctor --online`"
