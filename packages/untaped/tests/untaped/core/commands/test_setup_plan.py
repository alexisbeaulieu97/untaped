"""``untaped setup plan``: a profile's remaining setup steps as rows a script acts on.

Every ``run`` is a complete argv (``--profile`` first, ``<NAME>``
placeholders), every step that takes a secret says ``secret: true``, and
the online rows are the plugins' own online doctor checks.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated, Any

import pytest
import yaml
from pydantic import BaseModel, HttpUrl, SecretStr

from core_test_support.commands.stores import install_fake_stores
from core_test_support.commands.support import (
    FAIL,
    PROBES,
    WIZ_TOKEN,
    WizProfile,
    WizServer,
    make_plugin,
    wiz_api,
    write_config,
)
from untaped.runtime import bootstrap
from untaped.sdk import Plugin, key
from untaped.sdk.health import NeedsSetup, Suggest
from untaped.sdk.health.doctor import DoctorCheck, DoctorResult, PluginContext
from untaped.sdk.network import Credential, CredentialKey
from untaped.sdk.storage import Dir
from untaped.sdk.testing import (
    CliResult,
    ScreenKeys,
    ScriptedTerminal,
    invoke_cli,
    make_project,
    plugin_candidate,
)

pytestmark = pytest.mark.usefixtures("_isolated_config", "home_run")


class HubServer(CredentialKey):
    """The API a ``hub`` token is for."""

    url: HttpUrl = HttpUrl("https://hub.example")


class HubProfile(BaseModel):
    """GitHub-like double: a default URL, ``GH_TOKEN`` and a ``gh`` suggestion (section ``hub``)."""

    server: HubServer = HubServer()


def _hub() -> type[Plugin]:
    """``hub``, whose token is read from ``$GH_TOKEN`` or suggested from ``gh auth token``."""
    token = Credential(
        key=HubServer,
        env=("GH_TOKEN",),
        suggest=Suggest(("gh", "auth", "token"), note="after `gh auth login`"),
    )
    return make_plugin("hub", settings=HubProfile, token=token)


@pytest.fixture(autouse=True)
def _clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No store, no ``gh`` and no ambient token unless a test adds one."""
    PROBES.clear()
    FAIL.clear()
    install_fake_stores(tmp_path, monkeypatch)
    for name in ("WIZ_TOKEN", "GH_TOKEN", "UNTAPED_PROFILE"):
        monkeypatch.delenv(name, raising=False)


def _wiz() -> type[Plugin]:
    return make_plugin("wiz", settings=WizProfile, api=wiz_api())


def _cli(*args: str, specs: tuple[type[Plugin], ...] | None = None) -> CliResult:
    candidates = tuple(plugin_candidate(spec) for spec in (specs or (_wiz(),)))
    root = bootstrap.build_root_app(candidates=candidates)
    return invoke_cli(root.meta, list(args))


def _plan(
    *args: str, profile: str | None = None, specs: tuple[type[Plugin], ...] | None = None
) -> list[dict[str, Any]]:
    root = ["--profile", profile] if profile else []
    result = _cli(*root, "setup", "plan", "--format", "json", *args, specs=specs)
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert isinstance(rows, list)
    return rows


def _step(rows: list[dict[str, Any]], step: str) -> dict[str, Any]:
    return next(row for row in rows if row["step"] == step)


def _configure(path: Path, wiz: str) -> None:
    """Write ``wiz``'s settings to the base; a ``token_command`` becomes a stored login.

    Its program is this interpreter: a login refuses a bare name ``PATH`` does not hold.
    """
    data = yaml.safe_load(wiz)
    command = data.pop("token_command", None)
    write_config(path, f"format_version: 2\nwiz: {json.dumps(data)}\n")
    if command:
        key = WizServer(url=HttpUrl(data["server"]["url"]))
        WIZ_TOKEN.store(key, command=[sys.executable, *command])


class DataProfile(BaseModel):
    """Where ``data`` keeps its files: a folder only the home's base sets."""

    data_dir: Path | None = None


def test_a_profile_setting_what_only_the_base_sets_fails_its_profile_step(
    _isolated_config: Path, tmp_path: Path
) -> None:
    data = make_plugin("data", settings=DataProfile, files=Dir(at=key(DataProfile).data_dir))
    _configure(_isolated_config, '{server: {url: "https://wiz.example"}}')
    with _isolated_config.open("a", encoding="utf-8") as file:
        file.write(f"profiles:\n  work: {{data: {{data_dir: {tmp_path}}}}}\n")

    result = _cli(
        "--profile", "work", "setup", "plan", "--check", "-f", "json", specs=(_wiz(), data)
    )

    step = _step(json.loads(result.stdout), "profile")
    assert result.exit_code != 0
    assert step["state"] == "failed"
    assert "data.data_dir can't be set in profile work" in step["detail"]
    assert step["run"] == ["--profile", "work", "config", "unset", "data.data_dir"]


def test_an_empty_config_lists_every_step_with_its_command() -> None:
    rows = _plan()
    assert [row["step"] for row in rows] == [
        "install",
        "profile",
        "wiz.server",
        "wiz.token",
        "wiz.online.api",
    ]
    assert _step(rows, "profile") == {
        "step": "profile",
        "plugin": "untaped",
        "state": "done",
        "detail": "profile default exists",
        "run": [],
        "secret": False,
    }
    assert _step(rows, "wiz.server") | {"detail": ""} == {
        "step": "wiz.server",
        "plugin": "wiz",
        "state": "todo",
        "detail": "",
        "run": ["--profile", "default", "config", "set", "wiz.server.url", "<URL>"],
        "secret": False,
    }
    token = _step(rows, "wiz.token")
    assert (token["state"], token["secret"]) == ("todo", True)
    assert token["run"] == ["--profile", "default", "auth", "login", "wiz"]
    assert _step(rows, "wiz.online.api")["state"] == "skipped"


def test_the_first_step_registers_this_install() -> None:
    install = _step(_plan(), "install")
    assert (install["state"], install["secret"], install["plugin"]) == ("todo", False, "untaped")
    assert install["run"] == ["--profile", "default", "setup", "register"]
    assert install["detail"].startswith("optional: register this install (")
    assert "delete caches that only older versions of untaped used" in install["detail"]

    assert _cli("setup", "register").exit_code == 0
    install = _step(_plan(), "install")
    assert (install["state"], install["run"]) == ("done", [])
    assert install["detail"].startswith("registered: untaped ")


def test_a_source_tree_cannot_register(monkeypatch: pytest.MonkeyPatch) -> None:
    from untaped.sdk.storage import _refs as refs

    monkeypatch.setattr(refs, "environment", lambda: None)
    install = _step(_plan(), "install")
    assert (install["state"], install["run"]) == ("skipped", [])
    assert "source tree" in install["detail"]


def test_the_token_step_is_auth_login_with_or_without_a_password_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for stores in ((), ("pass",)):
        install_fake_stores(tmp_path, monkeypatch, *stores)
        token = _step(_plan(), "wiz.token")
        assert token["run"] == ["--profile", "default", "auth", "login", "wiz"]
        assert (token["state"], token["secret"]) == ("todo", True)
        assert token["detail"] == "no wiz token for this run's wiz settings"


@pytest.mark.parametrize(
    ("wiz", "env", "detail"),
    [
        ("{server: {url: https://wiz}, token_command: [x]}", {}, "token from stored "),
        ("{server: {url: https://wiz}}", {"WIZ_TOKEN": "e"}, "token from $WIZ_TOKEN"),
    ],
)
def test_a_token_outside_the_config_is_done(
    _isolated_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    wiz: str,
    env: dict[str, str],
    detail: str,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _configure(_isolated_config, wiz)
    rows = _plan()
    assert _step(rows, "wiz.server") | {"run": []} == {
        "step": "wiz.server",
        "plugin": "wiz",
        "state": "done",
        "detail": "url=https://wiz",
        "run": [],
        "secret": False,
    }
    token = _step(rows, "wiz.token")
    assert (token["state"], token["run"]) == ("done", [])
    assert token["detail"].startswith(detail)


def test_no_step_ever_stores_a_token_in_the_config(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for stores in ((), ("pass",)):
        install_fake_stores(tmp_path, monkeypatch, *stores)
        for rows in (_plan(), _plan(profile="work")):
            for row in rows:
                assert not any(arg.endswith(".token") for arg in row["run"]), row


def test_a_missing_profile_is_created_first_and_every_step_targets_it() -> None:
    rows = _plan(profile="work")
    profile = _step(rows, "profile")
    assert profile["state"] == "todo"
    assert profile["run"] == ["profile", "create", "work"]
    assert _step(rows, "wiz.server")["run"][:2] == ["--profile", "work"]
    assert _step(rows, "wiz.online.api")["state"] == "skipped"


def test_invalid_settings_fail_their_service_only(_isolated_config: Path) -> None:
    hub = _hub()
    _configure(_isolated_config, "{server: {url: not a url}}")
    rows = _plan(specs=(_wiz(), hub))
    settings = _step(rows, "wiz.settings")
    assert settings["state"] == "failed"
    assert "wiz settings are invalid" in settings["detail"]
    assert "wiz.server" not in {row["step"] for row in rows}
    assert _step(rows, "hub.token")["state"] == "todo"


def test_only_narrows_and_orders_the_services() -> None:
    hub = _hub()
    rows = _plan("--only", "hub,wiz", specs=(_wiz(), hub))
    # hub marks only its token (its URL has a default), so it has one row
    assert [row["plugin"] for row in rows[2:]] == ["hub", "wiz", "wiz", "wiz"]
    assert {row["plugin"] for row in _plan("--only", "hub", specs=(_wiz(), hub))} == {
        "untaped",
        "hub",
    }


def test_an_unknown_only_name_is_a_usage_error() -> None:
    result = _cli("setup", "plan", "--only", "nope")
    assert result.exit_code == 2
    assert "section not found: 'nope'" in result.stderr


def test_online_runs_the_services_own_online_check(_isolated_config: Path) -> None:
    _configure(_isolated_config, "{server: {url: https://wiz}, token_command: [x]}")
    online = _step(_plan("--online"), "wiz.online.api")
    assert (online["state"], online["detail"], online["run"]) == (
        "done",
        "authenticated as alice",
        [],
    )
    assert PROBES == ["probed"]


def test_a_plain_plan_contacts_no_service(_isolated_config: Path) -> None:
    _configure(_isolated_config, "{server: {url: https://wiz}, token_command: [x]}")
    online = _step(_plan(), "wiz.online.api")
    assert (online["state"], online["detail"]) == ("skipped", "run with --online to check it")
    assert PROBES == []


def test_online_runs_a_both_check_knowing_it_may_contact(_isolated_config: Path) -> None:
    _configure(_isolated_config, "{server: {url: https://wiz}, token_command: [x]}")
    seen: list[bool] = []

    def run(ctx: PluginContext) -> DoctorResult:
        seen.append(ctx.online)
        return DoctorResult(ok=True, detail="online" if ctx.online else "offline")

    wiz = make_plugin(
        "wiz",
        settings=WizProfile,
        version=DoctorCheck(title="wiz version", run=run, network="both"),
    )
    assert _step(_plan(specs=(wiz,)), "wiz.online.version")["state"] == "skipped"
    assert seen == []
    online = _step(_plan("--online", specs=(wiz,)), "wiz.online.version")
    assert (online["state"], online["detail"]) == ("done", "online")
    assert seen == [True]


def test_a_failed_online_check_carries_its_fix(_isolated_config: Path) -> None:
    _configure(_isolated_config, "{server: {url: https://wiz}, token_command: [x]}")
    FAIL.append(True)
    online = _step(_plan("--online"), "wiz.online.api")
    assert (online["state"], online["secret"]) == ("failed", True)
    assert online["run"] == ["--profile", "default", "auth", "login", "wiz"]


def test_online_skips_services_that_are_not_ready() -> None:
    online = _step(_plan("--online"), "wiz.online.api")
    assert online["state"] == "skipped"
    assert PROBES == []


def test_check_exits_3_while_a_step_is_pending(_isolated_config: Path) -> None:
    assert _cli("setup", "plan", "--check", "--format", "json").exit_code == 3
    _configure(_isolated_config, "{server: {url: https://wiz}, token_command: [x]}")
    # an unregistered install is advice, not a pending step: --check answers as before
    assert _step(_plan(), "install")["state"] == "todo"
    assert _cli("setup", "plan", "--check", "--format", "json").exit_code == 0
    assert _cli("setup", "plan", "--check", "--online", "--format", "json").exit_code == 0
    FAIL.append(True)
    assert _cli("setup", "plan", "--check", "--online", "--format", "json").exit_code == 3


def test_running_the_steps_without_a_secret_completes_them(_isolated_config: Path) -> None:
    values = {"<URL>": "https://wiz.example"}
    for row in _plan():
        if row["state"] == "todo" and not row["secret"]:
            argv = [values.get(arg, arg) for arg in row["run"]]
            assert _cli(*argv).exit_code == 0
    assert _step(_plan(), "wiz.server") | {"run": []} == {
        "step": "wiz.server",
        "plugin": "wiz",
        "state": "done",
        "detail": "url=https://wiz.example",
        "run": [],
        "secret": False,
    }


@pytest.mark.parametrize(
    ("wiz", "env", "configured", "rejected"),
    [
        ("{}", {}, False, False),
        ("{server: {url: https://wiz}}", {}, True, False),
        ("{server: {url: https://wiz}, token_command: [x]}", {}, True, False),
        ("{server: {url: https://wiz}, token_command: [x]}", {}, True, True),
        (
            "{}",
            {"UNTAPED_WIZ__SERVER__URL": "https://wiz", "UNTAPED_WIZ__TOKEN_COMMAND": '["x"]'},
            True,
            False,
        ),
    ],
)
def test_plan_setup_screen_and_doctor_agree(
    _isolated_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    wiz: str,
    env: dict[str, str],
    configured: bool,
    rejected: bool,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if rejected:
        FAIL.append(True)
    _configure(_isolated_config, wiz)
    rows = _plan("--online")
    doctor = {
        row["check"]: row
        for row in json.loads(_cli("doctor", "--online", "--format", "json").stdout)
    }
    setup, api = doctor["setup"], doctor["wiz.api"]
    assert (setup["detail"] != "not set up") is configured
    token_done = _step(rows, "wiz.token")["state"] == "done"
    assert token_done is (setup["status"] == "pass" and configured)
    online = _step(rows, "wiz.online.api")
    if token_done:
        assert (online["state"] == "failed") is (api["status"] == "fail")
        assert online["run"] == (api["fix"] or [])
    backend = ScriptedTerminal().screens(ScreenKeys("esc"))
    root = bootstrap.build_root_app(candidates=(plugin_candidate(_wiz()),))
    setup = invoke_cli(
        root.meta, ["setup"], interactive=True, prompt_backend=backend, terminal=True
    )
    assert setup.exit_code == 0, setup.output
    # The screen lists the service as configured exactly when the plan and doctor do.
    row = next(row for row in backend.ran[0].init()[0].rows if row.name == "wiz")
    assert (row.status != "not configured") is configured


def test_an_env_configured_service_completes_the_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNTAPED_WIZ__SERVER__URL", "https://wiz")
    monkeypatch.setenv("WIZ_TOKEN", "t")
    rows = _plan()
    assert _step(rows, "wiz.server")["state"] == "done"
    assert _step(rows, "wiz.token")["state"] == "done"
    assert _cli("setup", "register").exit_code == 0
    assert _cli("setup", "plan", "--online", "--check", "--format", "json").exit_code == 0


@pytest.mark.parametrize(
    ("fix", "secret"),
    [
        (["--profile", "auth", "config", "set", "wiz.server.url", "<URL>"], False),
        (["--profile", "work", "auth", "login", "wiz"], True),
        (["auth", "login", "keyed", "api_key"], True),
    ],
)
def test_whether_a_manual_fix_takes_a_secret_depends_on_its_command(
    _isolated_config: Path, fix: list[str], secret: bool
) -> None:
    def run(_ctx: PluginContext) -> DoctorResult:
        return DoctorResult(id="wiz.api", ok=False, detail="no", fix=fix)

    check = DoctorCheck(title="wiz API reachable", run=run, network="online")
    wiz = make_plugin("wiz", settings=WizProfile, api=check)
    _configure(_isolated_config, "{server: {url: https://wiz}, token_command: [x]}")
    online = _step(_plan("--online", specs=(wiz,)), "wiz.online.api")
    assert (online["state"], online["secret"]) == ("failed", secret)


class PinProfile(BaseModel):
    """A plugin needing a ``SecretStr`` it does not mark ``Secret`` (section ``pin``)."""

    pin: Annotated[SecretStr | None, NeedsSetup] = None


def test_a_failed_check_whose_fix_sets_a_masked_value_takes_a_secret(
    _isolated_config: Path,
) -> None:
    def run(_ctx: PluginContext) -> DoctorResult:
        return DoctorResult(
            id="pin.api", ok=False, detail="rejected", fix="config set pin.pin <PIN>"
        )

    check = DoctorCheck(title="pin API reachable", run=run, network="online")
    pin = make_plugin("pin", settings=PinProfile, api=check)
    write_config(_isolated_config, "format_version: 2\npin: {pin: '1234'}\n")
    online = _step(_plan("--online", specs=(pin,)), "pin.online.api")
    assert (online["state"], online["secret"]) == ("failed", True)


@pytest.mark.parametrize(("automatic", "secret"), [(True, False), (False, True)])
def test_an_online_rows_secret_follows_the_doctor_rows_automatic(
    _isolated_config: Path, automatic: bool, secret: bool
) -> None:
    def run(_ctx: PluginContext) -> DoctorResult:
        return DoctorResult(
            id="wiz.api", ok=False, detail="stale", fix="auth login wiz", automatic=automatic
        )

    check = DoctorCheck(title="wiz API reachable", run=run, network="online")
    wiz = make_plugin("wiz", settings=WizProfile, api=check)
    _configure(_isolated_config, "{server: {url: https://wiz}, token_command: [x]}")
    online = _step(_plan("--online", specs=(wiz,)), "wiz.online.api")
    assert (online["state"], online["secret"]) == ("failed", secret)
    assert online["run"] == ["--profile", "default", "auth", "login", "wiz"]


@pytest.mark.parametrize("spelling", [["--profile", "default"], ["--profile=default"]])
def test_a_fix_that_sets_a_token_takes_a_secret_however_it_names_the_profile(
    _isolated_config: Path, spelling: list[str]
) -> None:
    def run(_ctx: PluginContext) -> DoctorResult:
        return DoctorResult(
            id="wiz.api", ok=False, detail="no", fix=[*spelling, "auth", "login", "wiz"]
        )

    check = DoctorCheck(title="wiz API reachable", run=run, network="online")
    wiz = make_plugin("wiz", settings=WizProfile, api=check)
    _configure(_isolated_config, "{server: {url: https://wiz}, token_command: [x]}")
    online = _step(_plan("--online", specs=(wiz,)), "wiz.online.api")
    assert (online["state"], online["secret"]) == ("failed", True)


_VALUES = {
    "<URL>": "https://wiz.example",
    "<BASE_URL>": "https://wiz.example",
    "<COMMAND>": '["x"]',
    "<PATH>": "/ca.pem",
}


def test_every_run_parses(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    specs = (_wiz(),)
    root = bootstrap.build_root_app(candidates=tuple(plugin_candidate(s) for s in specs))
    runs: list[list[str]] = []
    for stores in ((), ("pass",)):
        install_fake_stores(tmp_path, monkeypatch, *stores)
        for config in (
            "format_version: 2\n",
            "format_version: 2\nwiz: {server: {url: https://w}}\n",
        ):
            write_config(_isolated_config, config)
            runs += [row["run"] for row in _plan(specs=specs) if row["run"]]
            runs += [row["run"] for row in _plan(profile="work", specs=specs) if row["run"]]
    FAIL.append(True)
    write_config(_isolated_config, "format_version: 2\nwiz: {server: {url: https://w}}\n")
    monkeypatch.setenv("WIZ_TOKEN", "t")
    runs += [row["run"] for row in _plan("--online", specs=specs) if row["run"]]
    commands = {tuple(run[2:] if run[0] == "--profile" else run) for run in runs}
    assert {command[0] for command in commands} >= {"auth", "config", "profile", "setup"}
    for command in commands:
        root.parse_args(
            [_VALUES.get(arg, arg) for arg in command],
            exit_on_error=False,
            print_error=False,
            help_on_error=False,
        )


def test_the_table_shows_each_command_line() -> None:
    result = _cli("setup", "plan", "--format", "table")
    assert result.exit_code == 0, result.output
    # No `--profile` flag chose the profile, so the line goes without it.
    assert "untaped config set wiz.server.url '<URL>'" in result.stdout
    assert "--profile" not in result.stdout


@pytest.mark.parametrize("width", ["60", "80", "110"])
def test_a_narrow_table_wraps_the_command_and_never_cuts_it(
    monkeypatch: pytest.MonkeyPatch, width: str
) -> None:
    monkeypatch.setenv("COLUMNS", width)
    result = _cli("setup", "plan", "--format", "table")
    assert result.exit_code == 0, result.output
    lines = [line.split("│")[1:-1] for line in result.stdout.splitlines() if "│" in line]
    header, *body = [[cell.strip() for cell in line] for line in lines]
    commands = "".join(cells[header.index("run")] for cells in body)
    assert "untapedconfigsetwiz.server.url'<URL>'" in commands.replace(" ", "")
    assert "…" not in commands
    assert max(len(line) for line in result.stdout.splitlines()) <= int(width)


def test_raw_prints_each_command_as_the_line_to_type() -> None:
    result = _cli("setup", "plan", "--format", "raw", "--columns", "step,run")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert "wiz.server\tuntaped config set wiz.server.url '<URL>'" in lines
    assert "profile\t" in lines  # a step with nothing to run
    assert "--profile, default" not in result.stdout


def test_raw_without_columns_still_prints_the_steps() -> None:
    result = _cli("setup", "plan", "--format", "raw")
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[:3] == ["install", "profile", "wiz.server"]
    secret = _cli("setup", "plan", "--format", "raw", "--columns", "step,secret")
    assert "wiz.server\tFalse" in secret.stdout.splitlines()


def test_the_table_works_before_the_profile_exists() -> None:
    result = _cli("--profile", "work", "setup", "plan", "--check")
    assert result.exit_code == 3, result.output
    assert "untaped profile create work" in result.stdout
    assert "untaped --profile work config set wiz.server.url '<URL>'" in result.stdout


def test_a_github_style_service_suggests_gh_without_running_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "gh-ran"
    gh = tmp_path / "fake-bin" / "gh"
    gh.write_text(f"#!{sys.executable}\nopen({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    gh.chmod(0o755)
    hub = _hub()
    token = _step(_plan(specs=(hub,)), "hub.token")
    assert "after `gh auth login`, let `gh auth token` print it" in token["detail"]
    assert (
        "untaped --profile default auth login hub --token-command 'gh auth token'"
        in (token["detail"])
    )
    assert not marker.exists()


def test_without_gh_there_is_no_suggestion() -> None:
    hub = _hub()
    assert "gh auth" not in _step(_plan(specs=(hub,)), "hub.token")["detail"]


def test_without_a_service_there_is_nothing_to_plan() -> None:
    result = _cli("setup", "plan", specs=(make_plugin("plain"),))
    assert result.exit_code == 4
    assert "no composed plugin marks settings to set up" in result.stderr


def test_only_naming_no_service_has_nothing_to_plan() -> None:
    result = _cli("setup", "plan", "--only", "untaped")
    assert result.exit_code == 4
    assert "none of the named sections is a plugin with settings to set up" in result.stderr


def test_the_table_draws_each_state_in_its_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    result = _cli("setup", "plan")
    assert result.exit_code == 0, result.output
    assert "\x1b[33mskipped" in result.stdout  # wiz.online.api, a warning


def test_the_plan_describes_the_profile_not_the_project_it_runs_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setup writes profiles, so a project's own values never mark a step done."""
    root = make_project(tmp_path / "PROJ-1").root
    file = root / ".untaped" / "config.yml"
    file.write_text("wiz: {server: {url: https://wiz.example.com}}\n", encoding="utf-8")
    file.chmod(0o600)
    monkeypatch.chdir(root)
    assert _step(_plan(), "wiz.server")["state"] == "todo"


def _plan_warnings(*args: str) -> list[tuple[str, str | None]]:
    """Each warning ``setup plan`` prints, with its hint (stderr is JSON beside JSON rows)."""
    result = _cli(*args, "setup", "plan", "--format", "json")
    assert result.exit_code == 0, result.output
    said = [json.loads(line) for line in result.stderr.splitlines()]
    return [(each["message"], each.get("hint")) for each in said if each["level"] == "warning"]


def test_the_plan_says_which_profile_it_planned_when_a_variable_picks_another(
    _isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``UNTAPED_PROFILE`` picks what runs read, never the profile a plan is for."""
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  work: {}\n")
    monkeypatch.setenv("UNTAPED_PROFILE", "work")

    assert _plan_warnings() == [
        (
            "this plan is for profile default; this run reads profile work ($UNTAPED_PROFILE)",
            "plan that profile with `untaped --profile work setup plan`",
        )
    ]
    assert _plan_warnings("--profile", "work") == []
    assert _plan_warnings("--profile", "default") == []


def test_the_plan_names_the_profile_a_project_picks_and_the_file_it_leaves_out(
    _isolated_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(_isolated_config, "format_version: 2\nprofiles:\n  stage: {}\n")
    root = make_project(tmp_path / "PROJ-1").root
    file = root / ".untaped" / "config.yml"
    file.write_text(
        "profile: stage\nwiz: {server: {url: https://wiz.example.com}}\n", encoding="utf-8"
    )
    file.chmod(0o600)
    monkeypatch.chdir(root)

    assert _plan_warnings() == [
        (
            "this plan is for profile default; this run reads profile stage "
            "(the project's `profile:`) and project PROJ-1's own settings, which no plan covers",
            "plan that profile with `untaped --profile stage setup plan`",
        )
    ]
    assert _plan_warnings("--profile", "stage") == [
        (
            "this plan is for profile stage; this run reads project PROJ-1's own settings, "
            "which no plan covers",
            None,
        )
    ]


def test_a_plan_for_the_profile_the_run_reads_says_nothing(_isolated_config: Path) -> None:
    write_config(_isolated_config, "format_version: 2\n")

    assert _plan_warnings() == []
