"""Core's ``setup`` doctor row and the set rules, read from a plugin's setting marks.

One reading of "set" serves doctor, ``setup plan`` and the online checks: a
value from the active profile, the ``default`` profile it inherits, an
``UNTAPED_*`` variable (a leaf or a JSON object) counts; a blank string does
not, ``[]`` does. A secret's conventional variable is ambient: it counts
only once every other marked field is set. A stored command counts without
running.
"""

from __future__ import annotations

import json
import ssl
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, HttpUrl, SecretStr

from core_test_support.commands.stores import install_fake_stores
from core_test_support.commands.support import (
    FAIL,
    PROBES,
    WIZ_TOKEN,
    ExtProfile,
    WizProfile,
    WizServer,
    make_plugin,
    wiz_api,
    write_config,
)
from untaped.runtime import bootstrap
from untaped.runtime.folder_layer import forget_folder_layer
from untaped.sdk import HttpError, HttpTransportError, Plugin
from untaped.sdk.health import NeedsSetup, OnlineCheck
from untaped.sdk.marks import forget_notices
from untaped.sdk.network import Credential, CredentialKey
from untaped.sdk.network._credential_store import reset_test_store, set_test_store
from untaped.sdk.network.auth import clear_token_cache
from untaped.sdk.testing import (
    CliResult,
    invoke_cli,
    make_project,
    plugin_candidate,
)

pytestmark = pytest.mark.usefixtures("_isolated_config", "home_run")


class CrewProfile(BaseModel):
    """A plugin whose one marked field is a list (section ``crew``)."""

    teams: Annotated[list[str] | None, NeedsSetup] = None


class SoloKey(CredentialKey):
    """A fixed endpoint: the key has no fields."""

    origin = HttpUrl("https://solo.example.com")


class SoloProfile(BaseModel):
    """A plugin whose one need is its credential (section ``solo``)."""


@pytest.fixture(autouse=True)
def _clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No store, no ambient token, a fresh once-per-run warning memory."""
    PROBES.clear()
    FAIL.clear()
    forget_notices()
    install_fake_stores(tmp_path, monkeypatch)
    for name in ("WIZ_TOKEN", "UNTAPED_PROFILE", "UNTAPED_WIZ", "UNTAPED_WIZ__BASE_URL"):
        monkeypatch.delenv(name, raising=False)


#: ``wiz``'s server, as a config line under a profile.
_SERVER = "wiz: {server: {url: https://wiz}}"


def _login(token: str = "t") -> None:
    """Store a ``wiz`` token for ``https://wiz``, as ``auth login wiz`` would."""
    WIZ_TOKEN.store(WizServer(url=HttpUrl("https://wiz")), token=token)


def _wiz() -> type[Plugin]:
    return make_plugin("wiz", settings=WizProfile, api=wiz_api())


def _cli(*args: str, specs: tuple[type[Plugin], ...] | None = None) -> CliResult:
    candidates = tuple(plugin_candidate(spec) for spec in (specs or (_wiz(),)))
    root = bootstrap.build_root_app(candidates=candidates)
    return invoke_cli(root.meta, list(args))


def _doctor(
    *args: str, specs: tuple[type[Plugin], ...] | None = None, exit_code: int = 0
) -> dict[str, dict[str, Any]]:
    result = _cli("doctor", "--format", "json", *args, specs=specs)
    assert result.exit_code == exit_code, result.output
    return {f"{row['check']}:{row['plugin']}": row for row in json.loads(result.stdout)}


def _setup(**kwargs: Any) -> dict[str, Any]:
    plugin = kwargs.pop("plugin", "wiz")
    return _doctor(**kwargs)[f"setup:{plugin}"]


def test_an_unused_plugin_passes_as_not_set_up() -> None:
    row = _setup()
    assert (row["status"], row["title"], row["detail"]) == ("pass", "setup", "not set up")
    assert row["fix"] is None


def test_half_set_warns_naming_what_is_missing_with_its_fix(_isolated_config: Path) -> None:
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    row = _setup()
    assert row["status"] == "warn"
    assert row["detail"] == "1 of 2 set; missing wiz.token"
    assert row["fix"][-3:] == ["auth", "login", "wiz"]


def test_a_missing_token_for_a_server_the_projects_file_chose_names_no_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``auth login`` is refused for settings the file chose: the row says what works instead."""
    root = make_project(tmp_path / "PROJ-1").root
    chosen = root / ".untaped" / "config.yml"
    chosen.write_text(f"{_SERVER}\n", encoding="utf-8")
    chosen.chmod(0o600)
    monkeypatch.chdir(root)
    forget_folder_layer()
    try:
        row = _setup()
        login = _cli("auth", "login", "wiz", "--token-command", "print-token")
    finally:
        forget_folder_layer()
    assert row["status"] == "warn"
    assert row["detail"] == (
        "1 of 2 set; missing wiz.token; project PROJ-1's .untaped/config.yml sets "
        "wiz.server.url, so untaped stores no credential for it: move wiz.server.url from that "
        "file into a profile the project picks, then run `untaped auth login wiz`"
    )
    assert row["fix"] is None
    assert login.exit_code == 4
    assert " ".join(login.stderr.split()) == (
        "error: logging in, but project PROJ-1's .untaped/config.yml sets this wiz token's "
        "wiz.server.url; for settings a project's file chose, untaped stores no credential and "
        "reads no variable (it uses only one already stored for them) "
        "hint: run from outside project PROJ-1, or remove wiz.server.url from its "
        ".untaped/config.yml"
    )


def test_a_missing_key_names_config_set_with_its_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNTAPED_WIZ__TOKEN", "t")
    row = _setup()
    assert row["detail"] == "1 of 2 set; missing wiz.server"
    assert row["fix"][-4:] == ["config", "set", "wiz.server.url", "<URL>"]


@pytest.mark.parametrize(
    ("config", "env", "profile"),
    [
        pytest.param(f"{_SERVER}\n", {}, None, id="profile"),
        pytest.param(f"{_SERVER}\nprofiles:\n  work: {{}}\n", {}, "work", id="default-profile"),
        pytest.param("", {"UNTAPED_WIZ__SERVER__URL": "https://wiz"}, None, id="leaf-variable"),
        pytest.param(
            "",
            {"UNTAPED_WIZ": '{"server": {"url": "https://wiz"}}'},
            None,
            id="json-object-variable",
        ),
    ],
)
def test_a_value_counts_wherever_settings_resolve_it(
    _isolated_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: str,
    env: dict[str, str],
    profile: str | None,
) -> None:
    write_config(_isolated_config, f"format_version: 2\n{config}")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _login()
    args = ("--profile", profile) if profile else ()
    result = _cli(*args, "doctor", "--format", "json")
    row = next(r for r in json.loads(result.stdout) if r["check"] == "setup")
    assert row["status"] == "pass"
    assert row["detail"].startswith("url=https://wiz; token from stored ")


def test_a_token_a_stored_command_prints_is_named_as_a_command(_isolated_config: Path) -> None:
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    key = WizServer(url=HttpUrl("https://wiz"))
    WIZ_TOKEN.store(key, command=[sys.executable, "-c", "print('t')"])

    row = _setup()

    short = WIZ_TOKEN.id(key)[:6]
    assert row["detail"] == f"url=https://wiz; token from a stored command ({short})"


class NamedProfile(BaseModel):
    """A plugin whose one marked field is a string (section ``named``)."""

    name: Annotated[str | None, NeedsSetup] = None


def test_a_blank_string_is_not_set(_isolated_config: Path) -> None:
    named = make_plugin("named", settings=NamedProfile)
    write_config(_isolated_config, "format_version: 2\nnamed: {name: '  '}\n")
    assert _setup(specs=(named,), plugin="named")["detail"] == "not set up"


def test_an_empty_list_is_set(_isolated_config: Path) -> None:
    crew = make_plugin("crew", settings=CrewProfile)
    write_config(_isolated_config, "format_version: 2\ncrew: {teams: []}\n")
    row = _setup(specs=(crew,), plugin="crew")
    assert (row["status"], row["detail"]) == ("pass", "[]")


def test_an_ambient_variable_alone_does_not_set_up_a_plugin_with_other_marks(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WIZ_TOKEN", "ambient")
    assert _setup()["detail"] == "not set up"
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    row = _setup()
    assert (row["status"], row["detail"]) == ("pass", "url=https://wiz; token from $WIZ_TOKEN")


def test_a_token_command_counts_without_running(_isolated_config: Path, tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    WIZ_TOKEN.store(
        WizServer(url=HttpUrl("https://wiz")), command=["/bin/sh", "-c", f"touch {ran}; exit 1"]
    )
    assert _setup()["status"] == "pass"
    assert not ran.exists()


def test_every_marked_field_set_runs_the_online_check(_isolated_config: Path) -> None:
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    _login()
    rows = _doctor("--online")
    assert rows["wiz.api:wiz"]["status"] == "pass"
    assert PROBES == ["probed"]


def test_the_online_check_waits_for_every_marked_field(_isolated_config: Path) -> None:
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    rows = _doctor("--online")
    assert rows["wiz.api:wiz"]["detail"] == "skipped: not set up"
    assert PROBES == []


def test_a_rejected_token_names_auth_login(_isolated_config: Path) -> None:
    FAIL.append(True)
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    _login()
    row = _doctor("--online", exit_code=1)["wiz.api:wiz"]
    assert row["status"] == "fail"
    assert row["fix"][-3:] == ["auth", "login", "wiz"]
    assert row["detail"] == "HTTP 401 from https://wiz/me"


def test_a_rejected_override_variable_is_named_and_no_login_is_the_fix(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``UNTAPED_WIZ__TOKEN`` is read before the stored login, so a login cannot clear the row."""
    FAIL.append(True)
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    _login()
    monkeypatch.setenv("UNTAPED_WIZ__TOKEN", "stale")
    row = _doctor("--online", exit_code=1)["wiz.api:wiz"]
    assert row["detail"] == (
        "HTTP 401 from https://wiz/me; correct or unset $UNTAPED_WIZ__TOKEN: the token came "
        "from it, and it is read before any stored login"
    )
    assert row["fix"] is None


def test_a_rejected_conventional_variable_is_named_with_the_login_as_the_fix(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FAIL.append(True)
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    monkeypatch.setenv("WIZ_TOKEN", "stale")
    row = _doctor("--online", exit_code=1)["wiz.api:wiz"]
    assert row["detail"].startswith(
        "HTTP 401 from https://wiz/me; correct $WIZ_TOKEN, which the token came from, or run "
    )
    assert row["fix"][-3:] == ["auth", "login", "wiz"]


def _reads_the_token() -> str:
    """An online probe that only reads the stored ``wiz`` token."""
    WIZ_TOKEN.get(WizServer(url=HttpUrl("https://wiz"))).get_secret_value()
    return "read"


def _unreadable(_isolated_config: Path) -> type[Plugin]:
    """``wiz`` set up, its stored token read through a command whose program is gone."""
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    WIZ_TOKEN.store(WizServer(url=HttpUrl("https://wiz")), command=["/nonexistent/print-token"])
    return make_plugin("wiz", settings=WizProfile, api=OnlineCheck(probe=_reads_the_token))


def test_an_unreadable_stored_token_names_the_login_as_the_fix(_isolated_config: Path) -> None:
    """Setting the server's URL again, the fix of any other failure, cannot clear the row."""
    spec = _unreadable(_isolated_config)
    row = _doctor("--online", specs=(spec,), exit_code=1)["wiz.api:wiz"]
    assert row["status"] == "fail"
    assert row["detail"].endswith("'/nonexistent/print-token' does not exist")
    assert row["detail"].startswith("the stored wiz token (")
    assert row["fix"][-3:] == ["auth", "login", "wiz"]


def test_a_locked_store_keeps_its_own_way_out_and_names_no_login(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login would meet the same locked store, so the row carries the read error's hint."""
    install_fake_stores(tmp_path, monkeypatch, "pass")
    memory = set_test_store(None)  # the fake `pass`, not the test run's memory store
    try:
        write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
        _login()
        clear_token_cache()  # the login read it back
        monkeypatch.setenv("STUB_MODE", "locked-key")
        spec = make_plugin("wiz", settings=WizProfile, api=OnlineCheck(probe=_reads_the_token))
        row = _doctor("--online", specs=(spec,), exit_code=1)["wiz.api:wiz"]
    finally:
        reset_test_store(memory)
        clear_token_cache()
    assert "the password store is locked" in row["detail"]
    assert "; unlock it from your own terminal by running " in row["detail"]
    assert row["fix"] is None


def test_setup_plan_names_the_login_for_an_unreadable_stored_token(
    _isolated_config: Path,
) -> None:
    spec = _unreadable(_isolated_config)
    result = _cli("setup", "plan", "--online", "--format", "json", specs=(spec,))
    row = {row["step"]: row for row in json.loads(result.stdout)}["wiz.online.api"]
    assert (row["state"], row["secret"]) == ("failed", True)
    assert row["run"][-3:] == ["auth", "login", "wiz"]


#: Profile ``a`` sets ``wiz``'s server; ``b``, picked after it, says nothing about it.
_STACK = "format_version: 2\nprofiles:\n  a: {wiz: {server: {url: https://wiz}}}\n  b: {}\n"


def test_a_missing_tokens_fix_logs_in_under_the_whole_pick(_isolated_config: Path) -> None:
    """The last profile alone reads another server: a login there files the token for it."""
    write_config(_isolated_config, _STACK)
    row = _doctor("--profile", "a,b")["setup:wiz"]
    assert row["detail"] == "1 of 2 set; missing wiz.token"
    assert row["fix"] == ["--profile", "a,b", "auth", "login", "wiz"]


def test_a_rejected_tokens_fix_logs_in_under_the_whole_pick(_isolated_config: Path) -> None:
    FAIL.append(True)
    write_config(_isolated_config, _STACK)
    _login()
    row = _doctor("--online", "--profile", "a,b", exit_code=1)["wiz.api:wiz"]
    assert row["fix"] == ["--profile", "a,b", "auth", "login", "wiz"]


def test_a_fix_that_writes_a_setting_names_the_last_pick(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  a: {}\n  b: {}\n")
    monkeypatch.setenv("UNTAPED_WIZ__TOKEN", "t")
    row = _doctor("--profile", "a,b")["setup:wiz"]
    assert row["fix"] == ["--profile", "b", "config", "set", "wiz.server.url", "<URL>"]


def test_a_plugin_without_a_service_never_warns() -> None:
    result = _cli("doctor", "--format", "json", specs=(make_plugin("ext", settings=ExtProfile),))
    assert "NeedsSetup" not in result.stderr
    assert all(row["check"] != "setup" for row in json.loads(result.stdout))


def _raising(exc: Exception) -> Callable[[], str]:
    def probe() -> str:
        raise exc

    return probe


def _untrusted() -> Exception:
    cause = ssl.SSLCertVerificationError(1, "certificate verify failed")
    cause.verify_code = 20
    try:
        raise HttpTransportError("[SSL] handshake failed for https://wiz") from cause
    except HttpTransportError as exc:
        return exc


@pytest.mark.parametrize(
    ("error", "detail", "fix"),
    [
        (
            _untrusted(),
            "[SSL] handshake failed for https://wiz",
            ["config", "set", "untaped.http.ca_bundle_path", "<PATH>"],
        ),
        (
            HttpTransportError("cannot connect to https://wiz"),
            "cannot connect to https://wiz (wiz.server is url=https://wiz)",
            ["config", "set", "wiz.server.url", "<URL>"],
        ),
        (
            ValueError("unexpected shape"),
            "ValueError: unexpected shape (wiz.server is url=https://wiz)",
            ["config", "set", "wiz.server.url", "<URL>"],
        ),
    ],
)
def test_any_other_failure_names_the_first_marked_setting(
    _isolated_config: Path, error: Exception, detail: str, fix: list[str]
) -> None:
    spec = make_plugin("wiz", settings=WizProfile, api=OnlineCheck(probe=_raising(error)))
    write_config(_isolated_config, f"format_version: 2\n{_SERVER}\n")
    _login()
    row = _doctor("--online", specs=(spec,), exit_code=1)["wiz.api:wiz"]
    assert (row["detail"], row["fix"][-len(fix) :]) == (detail, fix)


def test_a_failure_of_a_plugin_marking_only_its_secret_has_no_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOLO_TOKEN", "t")
    spec = make_plugin(
        "solo",
        settings=SoloProfile,
        token=Credential(key=SoloKey, env=("SOLO_TOKEN",)),
        api=OnlineCheck(probe=_raising(HttpTransportError("down"))),
    )
    rows = _doctor("--online", specs=(spec,), exit_code=1)
    assert rows["setup:solo"]["detail"] == "token from $SOLO_TOKEN"
    assert (rows["solo.api:solo"]["detail"], rows["solo.api:solo"]["fix"]) == ("down", None)


class HookServer(CredentialKey):
    """The server a ``hook`` signing key is for."""

    url: HttpUrl


class HookProfile(BaseModel):
    """A plugin whose one credential is not named ``token`` (section ``hook``)."""

    server: Annotated[HookServer | None, NeedsSetup] = None


def _hook(**checks: Any) -> type[Plugin]:
    """``hook``, holding its ``signing_key`` and ``checks``."""
    return make_plugin(
        "hook",
        settings=HookProfile,
        signing_key=Credential(key=HookServer, env=("HOOK_KEY",)),
        **checks,
    )


def test_a_credential_not_named_token_is_set_by_auth_login_with_its_name(
    _isolated_config: Path,
) -> None:
    write_config(_isolated_config, "format_version: 2\nhook: {server: {url: https://hook}}\n")
    row = _setup(specs=(_hook(),), plugin="hook")
    assert row["detail"] == "1 of 2 set; missing hook.signing_key"
    assert row["fix"][-4:] == ["auth", "login", "hook", "signing_key"]


def _plan_rows(*specs: type[Plugin]) -> dict[str, dict[str, Any]]:
    result = _cli("setup", "plan", "--format", "json", specs=specs)
    assert result.exit_code == 0, result.output
    return {row["step"]: row for row in json.loads(result.stdout)}


class PinProfile(BaseModel):
    """A plugin needing a ``SecretStr`` it does not mark ``Secret`` (section ``pin``)."""

    pin: Annotated[SecretStr | None, NeedsSetup] = None


def test_an_unset_secret_value_takes_a_secret_even_without_a_secret_mark() -> None:
    row = _plan_rows(make_plugin("pin", settings=PinProfile))["pin.pin"]
    assert (row["state"], row["secret"]) == ("todo", True)


def test_a_set_masked_value_is_shown_as_set(_isolated_config: Path) -> None:
    """``setup plan`` says ``set``, not the ``***`` a masked value prints as."""
    write_config(_isolated_config, "format_version: 2\npin: {pin: '1234'}\n")
    row = _plan_rows(make_plugin("pin", settings=PinProfile))["pin.pin"]
    assert (row["state"], row["detail"]) == ("done", "set")


def test_a_failure_line_says_a_masked_value_is_set(_isolated_config: Path) -> None:
    check = OnlineCheck(probe=_raising(HttpTransportError("down")))
    spec = make_plugin("pin", settings=PinProfile, api=check)
    write_config(_isolated_config, "format_version: 2\npin: {pin: '1234'}\n")
    row = _doctor("--online", specs=(spec,), exit_code=1)["pin.api:pin"]
    assert row["detail"] == "down (pin.pin is set)"
    assert "1234" not in json.dumps(row)


def test_a_rejected_credential_not_named_token_names_its_own_auth_login(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejected = HttpError("HTTP 401", status_code=401, url="https://hook/me", system="hook")
    check = OnlineCheck(probe=_raising(rejected))
    write_config(_isolated_config, "format_version: 2\nhook: {server: {url: https://hook}}\n")
    monkeypatch.setenv("HOOK_KEY", "k")
    row = _doctor("--online", specs=(_hook(api=check),), exit_code=1)["hook.api:hook"]
    assert row["fix"][-4:] == ["auth", "login", "hook", "signing_key"]
    assert "correct $HOOK_KEY, which the signing key came from, or run " in row["detail"]
